"""Shared libmpv render hub: every deck is rendered exactly once per new frame.

One offscreen OpenGL context (shared with all output windows through Qt's global
share context) owns the mpv render contexts. Each deck renders into its own
framebuffer texture at the size its group needs (see ``routing.frame_size``); the
output compositors then just sample those textures, so a group shown on several
outputs (a canvas spanning two projectors, the same layer on a confidence monitor)
is decoded and scaled only once.

Render contexts follow the ``PlayerPool``: created when a player is created, freed
before it is terminated. Nothing is rendered for idle decks, so an idle pool costs
no GPU time.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QCoreApplication, QObject, QSize, Qt, Signal
from PySide6.QtGui import QOffscreenSurface, QOpenGLContext, QSurfaceFormat
from PySide6.QtOpenGL import QOpenGLFramebufferObject

from cueplayback.core.playback_engine import Deck, PlaybackEngine
from cueplayback.core.routing import DEFAULT_OUTPUT_SIZE, frame_size

log = logging.getLogger(__name__)

# Output windows sample the hub's textures, so every GL context must share with
# Qt's global share context. This must be set before the QApplication exists.
if QCoreApplication.instance() is None:
    QCoreApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)

GL_FRAMEBUFFER = 0x8D40
GL_COLOR_BUFFER_BIT = 0x4000


class RenderHub(QObject):
    framesReady = Signal()  # at least one deck has a new frame: outputs should repaint
    _mpvUpdate = Signal()  # from mpv's render thread -> queued to the GUI thread

    def __init__(self, engine: PlaybackEngine, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.engine = engine
        self.output_sizes: dict[str, tuple[int, int]] = {}
        self._fbos: dict[str, QOpenGLFramebufferObject] = {}
        self._proc_fn = None
        self._render_error_logged = False
        self._force = False  # re-render current frames (e.g. an output was resized)
        self.frames_rendered = 0
        self.ok = False

        share = QOpenGLContext.globalShareContext()
        if share is None:
            log.error("No global OpenGL share context (AA_ShareOpenGLContexts not set before QApplication)")
        self._ctx = QOpenGLContext(self)
        if share is not None:
            self._ctx.setShareContext(share)
        self._ctx.setFormat(share.format() if share is not None else QSurfaceFormat.defaultFormat())
        self._surface = QOffscreenSurface()
        if self._ctx.create():
            self._surface.setFormat(self._ctx.format())
            self._surface.create()
            self.ok = self._surface.isValid()
        if not self.ok:
            log.error("Render hub: could not create the shared OpenGL context")
            engine.errorOccurred.emit("Video output could not start: OpenGL context unavailable.")

        self._mpvUpdate.connect(self._render, Qt.ConnectionType.QueuedConnection)
        engine.pool.deckCreated.connect(self._on_deck_created)
        engine.pool.deckReleasing.connect(self._on_deck_releasing)
        for deck in list(engine.pool.decks):
            self._on_deck_created(deck)

    # ----------------------------------------------------------------- context
    def _make_current(self) -> bool:
        return self.ok and self._ctx.makeCurrent(self._surface)

    @staticmethod
    def _get_proc_address(_ctx, name: bytes) -> int:
        glctx = QOpenGLContext.currentContext()
        if glctx is None:
            return 0
        try:
            return int(glctx.getProcAddress(name) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _on_deck_created(self, deck: Deck) -> None:
        mpv = self.engine.mpv_module
        if mpv is None or not self._make_current():
            return
        try:
            if self._proc_fn is None:
                self._proc_fn = mpv.MpvGlGetProcAddressFn(self._get_proc_address)
            rc = mpv.MpvRenderContext(deck.player, "opengl", opengl_init_params={"get_proc_address": self._proc_fn})
            rc.update_cb = self._on_mpv_update
            deck.render_context = rc
        except Exception as exc:  # noqa: BLE001
            log.exception("mpv render context creation failed")
            self.engine.errorOccurred.emit(f"Video output could not start (OpenGL): {exc}")
        finally:
            self._ctx.doneCurrent()

    def _on_mpv_update(self) -> None:
        """mpv render thread: a new frame is ready (queued to the GUI thread)."""
        try:
            self._mpvUpdate.emit()
        except RuntimeError:  # hub already deleted during shutdown
            pass

    def _on_deck_releasing(self, deck: Deck) -> None:
        rc = deck.render_context
        deck.render_context = None
        if not self._make_current():
            return
        try:
            if rc is not None:
                rc.update_cb = None
                rc.free()
            self._fbos.pop(deck.name, None)
        except Exception:  # noqa: BLE001
            log.exception("Freeing mpv render context failed")
        finally:
            self._ctx.doneCurrent()

    def release(self) -> None:
        """Free every render context (before the engine terminates mpv)."""
        for deck in list(self.engine.pool.decks):
            self._on_deck_releasing(deck)
        self._fbos.clear()

    # ------------------------------------------------------------------ render
    def target_size(self, deck: Deck) -> QSize:
        show = self.engine.show
        if show is None or deck.cue is None:
            return QSize(*DEFAULT_OUTPUT_SIZE)
        group = show.group(deck.owner or deck.cue.group)
        w, h = frame_size(show, group, deck.cue, self.output_sizes)
        return QSize(w, h)

    def _render(self) -> None:
        """Render decks whose mpv core has a new frame (coalesced per event-loop pass)."""
        decks = [d for d in self.engine.pool.decks if d.render_context is not None]
        if not decks or not self._make_current():
            return
        rendered = False
        force, self._force = self._force, False
        f = self._ctx.functions()
        try:
            for deck in decks:
                rc = deck.render_context
                try:
                    if not rc.update() and not (force and deck.active):
                        continue
                    if not (deck.active and deck.visual):
                        rc.render(opengl_fbo={"w": 16, "h": 16, "fbo": self._scratch().handle()}, flip_y=True,
                                  block_for_target_time=False)
                        continue
                    size = self.target_size(deck)
                    fbo = self._fbos.get(deck.name)
                    if fbo is None or fbo.size() != size:
                        fbo = QOpenGLFramebufferObject(size)
                        self._fbos[deck.name] = fbo
                    # Never wait for the frame's display time here: this runs on the GUI
                    # thread for every deck (the outputs present at vsync themselves).
                    rc.render(flip_y=True, opengl_fbo={"w": size.width(), "h": size.height(), "fbo": fbo.handle()},
                              block_for_target_time=False)
                    rendered = True
                    self.frames_rendered += 1
                except Exception:  # noqa: BLE001
                    if not self._render_error_logged:
                        self._render_error_logged = True
                        log.exception("mpv render failed")
            f.glBindFramebuffer(GL_FRAMEBUFFER, 0)
            f.glFlush()  # make the textures visible to the output contexts
        finally:
            self._ctx.doneCurrent()
        if rendered:
            self.framesReady.emit()

    def report_swap(self) -> None:
        """The main output presented a frame (vsync): feeds mpv's frame timing / drop stats."""
        for deck in list(self.engine.pool.decks):
            rc = deck.render_context
            if rc is not None and deck.active:
                try:
                    rc.report_swap()
                except Exception:  # noqa: BLE001
                    pass

    def _scratch(self) -> QOpenGLFramebufferObject:
        fbo = self._fbos.get("__scratch__")
        if fbo is None:
            fbo = self._fbos["__scratch__"] = QOpenGLFramebufferObject(QSize(16, 16))
        return fbo

    def texture_for(self, deck_name: str | None) -> int:
        fbo = self._fbos.get(deck_name) if deck_name else None
        return fbo.texture() if fbo is not None else 0

    def set_output_size(self, output_id: str, width: int, height: int) -> None:
        if self.output_sizes.get(output_id) != (width, height):
            self.output_sizes[output_id] = (width, height)
            self._force = True
            self._mpvUpdate.emit()  # re-render at the new size

    def forget_output(self, output_id: str) -> None:
        self.output_sizes.pop(output_id, None)
