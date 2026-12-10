"""Program (PGM) output: borderless fullscreen window + libmpv OpenGL compositor.

Each engine deck gets its own ``MpvRenderContext`` that renders into an
off-screen framebuffer; ``paintGL`` then blends the deck textures onto the
widget with per-deck alpha (crossfades / fades to black).
"""

from __future__ import annotations

import logging
import time

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QCloseEvent, QColor, QGuiApplication, QImage, QMatrix4x4, QOpenGLContext, QScreen
from PySide6.QtOpenGL import QOpenGLFramebufferObject, QOpenGLTexture, QOpenGLTextureBlitter
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import QVBoxLayout, QWidget

from cueplayback.core.cue_model import TestCardSettings
from cueplayback.core.playback_engine import Deck, PlaybackEngine
from cueplayback.ui.test_card import render_test_card

log = logging.getLogger(__name__)

# OpenGL enums (PySide6 does not export GL constants).
GL_ZERO = 0
GL_ONE = 1
GL_SRC_ALPHA = 0x0302
GL_ONE_MINUS_SRC_ALPHA = 0x0303
GL_BLEND = 0x0BE2
GL_COLOR_BUFFER_BIT = 0x4000
GL_FRAMEBUFFER = 0x8D40
GL_SCISSOR_TEST = 0x0C11
GL_READ_FRAMEBUFFER = 0x8CA8
GL_DRAW_FRAMEBUFFER = 0x8CA9
GL_LINEAR = 0x2601
SYNC_BAR_PERIOD_S = 2.0


class VideoCompositor(QOpenGLWidget):
    """Renders the engine's decks with libmpv and composites them."""

    _mpvFrameReady = Signal()  # emitted from mpv's render thread -> queued to GUI

    def __init__(self, engine: PlaybackEngine, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.engine = engine
        self._blitter: QOpenGLTextureBlitter | None = None
        self._fbos: dict[str, QOpenGLFramebufferObject] = {}
        self._preview_fbo: QOpenGLFramebufferObject | None = None
        self._proc_fn = None  # keep the ctypes callback alive
        self._contexts_created = False
        self._render_error_logged = False
        self._white_tex: QOpenGLTexture | None = None
        self._card_tex: QOpenGLTexture | None = None
        self._card_key: tuple | None = None
        self.test_card: TestCardSettings | None = None  # None = off
        self.output_name = ""
        self._card_timer = QTimer(self)  # repaint at display rate only while the sync bar moves
        self._card_timer.setInterval(16)
        self._card_timer.timeout.connect(self.update)
        self.setUpdateBehavior(QOpenGLWidget.UpdateBehavior.NoPartialUpdate)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self._mpvFrameReady.connect(self.update, Qt.ConnectionType.QueuedConnection)
        engine.frameDirty.connect(self.update)
        self.frameSwapped.connect(self._report_swap)

    # ------------------------------------------------------------- GL lifecycle
    def initializeGL(self) -> None:
        self.context().aboutToBeDestroyed.connect(
            self._release_gl, Qt.ConnectionType.DirectConnection
        )
        self._blitter = QOpenGLTextureBlitter()
        if not self._blitter.create():
            log.error("QOpenGLTextureBlitter could not be created")
            self._blitter = None
        if self.engine.available:
            self._create_render_contexts()

    @staticmethod
    def _get_proc_address(_ctx, name: bytes) -> int:
        glctx = QOpenGLContext.currentContext()
        if glctx is None:
            return 0
        try:
            return int(glctx.getProcAddress(name) or 0)
        except Exception:  # noqa: BLE001
            return 0

    def _create_render_contexts(self) -> None:
        mpv = self.engine.mpv_module
        if self._proc_fn is None:
            self._proc_fn = mpv.MpvGlGetProcAddressFn(self._get_proc_address)
        for deck in self.engine.decks:
            try:
                rc = mpv.MpvRenderContext(
                    deck.player, "opengl",
                    opengl_init_params={"get_proc_address": self._proc_fn},
                )
            except Exception as exc:  # noqa: BLE001
                log.exception("mpv render context creation failed")
                self.engine.errorOccurred.emit(f"Video output could not start (OpenGL): {exc}")
                continue
            rc.update_cb = self._mpvFrameReady.emit
            deck.render_context = rc
        if self._contexts_created:
            self.engine.on_render_contexts_recreated()
        self._contexts_created = True

    def _release_gl(self) -> None:
        """Free mpv render contexts and GL objects (GL context must be current)."""
        self.makeCurrent()
        for deck in self.engine.decks:
            rc = deck.render_context
            if rc is not None:
                deck.render_context = None
                try:
                    rc.update_cb = None
                    rc.free()
                except Exception:  # noqa: BLE001
                    log.exception("Freeing mpv render context failed")
        self._fbos.clear()
        self._preview_fbo = None
        for tex in (self._white_tex, self._card_tex):
            if tex is not None:
                tex.destroy()
        self._white_tex = self._card_tex = None
        self._card_key = None
        if self._blitter is not None:
            self._blitter.destroy()
            self._blitter = None
        self.doneCurrent()

    def release(self) -> None:
        """Call before the engine terminates mpv."""
        if self.context() is not None and self.isValid():
            self._release_gl()

    # ------------------------------------------------------------------ paint
    def _fbo_for(self, deck: Deck, w: int, h: int) -> QOpenGLFramebufferObject:
        fbo = self._fbos.get(deck.name)
        if fbo is None or fbo.width() != w or fbo.height() != h:
            fbo = QOpenGLFramebufferObject(QSize(w, h))
            self._fbos[deck.name] = fbo
        return fbo

    def paintGL(self) -> None:
        ctx = QOpenGLContext.currentContext()
        if ctx is None:
            return
        f = ctx.functions()
        dpr = self.devicePixelRatioF()
        w = max(1, int(self.width() * dpr))
        h = max(1, int(self.height() * dpr))

        for deck in self.engine.render_decks():
            fbo = self._fbo_for(deck, w, h)
            try:
                deck.render_context.render(
                    flip_y=True, opengl_fbo={"w": w, "h": h, "fbo": fbo.handle()}
                )
            except Exception:  # noqa: BLE001
                if not self._render_error_logged:
                    self._render_error_logged = True
                    log.exception("mpv render failed")

        f.glBindFramebuffer(GL_FRAMEBUFFER, self.defaultFramebufferObject())
        f.glViewport(0, 0, w, h)
        f.glClearColor(0.0, 0.0, 0.0, 1.0)
        f.glClear(GL_COLOR_BUFFER_BIT)

        if self._blitter is None:
            return
        layers = self.engine.draw_layers()
        white = self.engine.white_level()
        card = self.test_card
        if not layers and white <= 0.001 and card is None:
            return
        f.glEnable(GL_BLEND)
        # Blend colour; keep destination alpha opaque so the widget never turns translucent.
        f.glBlendFuncSeparate(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA, GL_ZERO, GL_ONE)
        self._blitter.bind()
        identity = QMatrix4x4()
        bottom_left = QOpenGLTextureBlitter.Origin.OriginBottomLeft
        for layer in layers:
            fbo = self._fbos.get(layer.deck.name)
            if fbo is None:
                continue
            if layer.clip is not None:  # wipe: draw only the visible slice
                anchor, frac = layer.clip
                vis = max(0, min(w, round(w * frac)))
                if vis <= 0:
                    continue
                x = 0 if anchor == "left" else w - vis
                f.glEnable(GL_SCISSOR_TEST)
                f.glScissor(x, 0, vis, h)
            self._blitter.setOpacity(layer.alpha)
            self._blitter.blit(fbo.texture(), identity, bottom_left)
            if layer.clip is not None:
                f.glDisable(GL_SCISSOR_TEST)
        if white > 0.001:
            self._blitter.setOpacity(white)
            self._blitter.blit(self._white_texture().textureId(), identity, bottom_left)
        if card is not None:
            self._draw_test_card(f, card, w, h, identity)
        self._blitter.release()
        f.glDisable(GL_BLEND)

    def _white_texture(self) -> QOpenGLTexture:
        if self._white_tex is None:
            img = QImage(4, 4, QImage.Format.Format_RGBA8888)
            img.fill(QColor(255, 255, 255))
            self._white_tex = QOpenGLTexture(img, QOpenGLTexture.MipMapGeneration.DontGenerateMipMaps)
        return self._white_tex

    def _draw_test_card(self, f, card: TestCardSettings, w: int, h: int, identity: QMatrix4x4) -> None:
        key = (w, h, card.label, card.show_grid, card.show_resolution, self.output_name)
        if self._card_tex is None or self._card_key != key:
            if self._card_tex is not None:
                self._card_tex.destroy()
            img = render_test_card(QSize(w, h), card, self.output_name)
            self._card_tex = QOpenGLTexture(img, QOpenGLTexture.MipMapGeneration.DontGenerateMipMaps)
            self._card_tex.setMinMagFilters(QOpenGLTexture.Filter.Linear, QOpenGLTexture.Filter.Linear)
            self._card_key = key
        self._blitter.setOpacity(1.0)
        self._blitter.blit(self._card_tex.textureId(), identity, QOpenGLTextureBlitter.Origin.OriginTopLeft)
        if card.sync_bar:  # vertical bar sweeping left->right; judder or tearing = sync problem
            bar_w = max(4, w // 60)
            phase = (time.monotonic() % SYNC_BAR_PERIOD_S) / SYNC_BAR_PERIOD_S
            x = int(phase * (w + bar_w)) - bar_w
            f.glEnable(GL_SCISSOR_TEST)
            f.glScissor(max(0, x), 0, max(0, min(bar_w, w - x, bar_w + x)), h)
            self._blitter.blit(self._white_texture().textureId(), identity, QOpenGLTextureBlitter.Origin.OriginBottomLeft)
            f.glDisable(GL_SCISSOR_TEST)

    def set_test_card(self, settings: TestCardSettings | None) -> None:
        self.test_card = settings
        if settings is not None and settings.sync_bar:
            self._card_timer.start()
        else:
            self._card_timer.stop()
        self.update()

    def _report_swap(self) -> None:
        for deck in self.engine.decks:
            if deck.render_context is not None and deck.active:
                try:
                    deck.render_context.report_swap()
                except Exception:  # noqa: BLE001
                    pass

    def grab_preview(self, max_size: QSize | None = None) -> QImage:
        """Small copy of the last composited frame for the operator's confidence monitor.

        The frame is downscaled on the GPU (one framebuffer blit) before reading back,
        so only a few hundred KB cross the bus instead of a full-resolution re-render
        plus readback (``grabFramebuffer``), which stalled the UI thread for 40-70 ms
        with 1080p output.
        """
        if not self.isValid():
            return QImage()
        dpr = self.devicePixelRatioF()
        w, h = max(1, int(self.width() * dpr)), max(1, int(self.height() * dpr))
        target = QSize(w, h)
        if max_size is not None and max_size.isValid() and (max_size.width() < w or max_size.height() < h):
            target = target.scaled(max_size, Qt.AspectRatioMode.KeepAspectRatio)
        target = target.expandedTo(QSize(16, 9))
        self.makeCurrent()
        try:
            ctx = QOpenGLContext.currentContext()
            extra = ctx.extraFunctions() if ctx is not None else None
            if extra is None:
                return self.grabFramebuffer()
            fbo = self._preview_fbo
            if fbo is None or fbo.size() != target:
                fbo = self._preview_fbo = QOpenGLFramebufferObject(target)
            extra.glBindFramebuffer(GL_READ_FRAMEBUFFER, self.defaultFramebufferObject())
            extra.glBindFramebuffer(GL_DRAW_FRAMEBUFFER, fbo.handle())
            extra.glBlitFramebuffer(0, 0, w, h, 0, 0, target.width(), target.height(),
                                    GL_COLOR_BUFFER_BIT, GL_LINEAR)
            extra.glBindFramebuffer(GL_FRAMEBUFFER, self.defaultFramebufferObject())
            return fbo.toImage()
        finally:
            self.doneCurrent()


class OutputWindow(QWidget):
    """Top-level PGM window: windowed test mode or borderless fullscreen on a display."""

    modeChanged = Signal(str)  # screen name, or "" for windowed

    WINDOWED_SIZE = QSize(960, 540)

    def __init__(self, engine: PlaybackEngine) -> None:
        super().__init__(None, Qt.WindowType.Window)
        self.setWindowTitle("CuePlayback — Program Output (Windowed Test Mode)")
        self.setStyleSheet("background: #000;")
        self.setMinimumSize(320, 180)
        self.compositor = VideoCompositor(engine, self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.compositor)
        self.screen_name: str | None = None
        self._allow_close = False
        self.resize(self.WINDOWED_SIZE)

    @property
    def is_windowed(self) -> bool:
        return self.screen_name is None

    def _set_flags(self, flags: Qt.WindowType) -> None:
        if self.windowFlags() != flags:
            visible = self.isVisible()
            self.setWindowFlags(flags)
            if visible:
                self.show()

    def show_windowed(self) -> None:
        self.screen_name = None
        self.compositor.output_name = "Windowed test mode"
        if self.isFullScreen():
            self.showNormal()
        self._set_flags(Qt.WindowType.Window)
        self.setWindowTitle("CuePlayback — Program Output (Windowed Test Mode)")
        self.unsetCursor()
        primary = QGuiApplication.primaryScreen()
        self.resize(self.WINDOWED_SIZE)
        if primary is not None:
            geo = primary.availableGeometry()
            self.move(geo.right() - self.width() - 40, geo.top() + 60)
        self.show()
        self.raise_()
        self.modeChanged.emit("")

    def show_on_screen(self, screen: QScreen) -> None:
        self.screen_name = screen.name()
        self.compositor.output_name = screen.name()
        if self.isFullScreen():
            self.showNormal()
        self._set_flags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self.setWindowTitle(f"CuePlayback — Program Output ({screen.name()})")
        self.setScreen(screen)
        self.setGeometry(screen.geometry())
        self.showFullScreen()
        handle = self.windowHandle()
        if handle is not None:
            handle.setScreen(screen)
        self.setGeometry(screen.geometry())
        self.setCursor(Qt.CursorShape.BlankCursor)
        self.modeChanged.emit(screen.name())

    def allow_close(self) -> None:
        self._allow_close = True

    def closeEvent(self, event: QCloseEvent) -> None:
        if self._allow_close:
            event.accept()
            return
        # The PGM output must keep rendering: closing just minimises the test window.
        event.ignore()
        self.showMinimized()
