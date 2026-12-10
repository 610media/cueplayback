"""Program (PGM) output: borderless fullscreen window + libmpv OpenGL compositor.

Each engine deck gets its own ``MpvRenderContext`` that renders into an
off-screen framebuffer; ``paintGL`` then blends the deck textures onto the
widget with per-deck alpha (crossfades / fades to black).
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QCloseEvent, QGuiApplication, QImage, QMatrix4x4, QOpenGLContext, QScreen
from PySide6.QtOpenGL import QOpenGLFramebufferObject, QOpenGLTextureBlitter
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import QVBoxLayout, QWidget

from cueplayback.core.playback_engine import Deck, PlaybackEngine

log = logging.getLogger(__name__)

# OpenGL enums (PySide6 does not export GL constants).
GL_ZERO = 0
GL_ONE = 1
GL_SRC_ALPHA = 0x0302
GL_ONE_MINUS_SRC_ALPHA = 0x0303
GL_BLEND = 0x0BE2
GL_COLOR_BUFFER_BIT = 0x4000
GL_FRAMEBUFFER = 0x8D40


class VideoCompositor(QOpenGLWidget):
    """Renders the engine's decks with libmpv and composites them."""

    _mpvFrameReady = Signal()  # emitted from mpv's render thread -> queued to GUI

    def __init__(self, engine: PlaybackEngine, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.engine = engine
        self._blitter: QOpenGLTextureBlitter | None = None
        self._fbos: dict[str, QOpenGLFramebufferObject] = {}
        self._proc_fn = None  # keep the ctypes callback alive
        self._contexts_created = False
        self._render_error_logged = False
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

        layers = self.engine.draw_layers()
        if not layers or self._blitter is None:
            return
        f.glEnable(GL_BLEND)
        # Blend colour; keep destination alpha opaque so the widget never turns translucent.
        f.glBlendFuncSeparate(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA, GL_ZERO, GL_ONE)
        self._blitter.bind()
        identity = QMatrix4x4()
        for deck, alpha in layers:
            fbo = self._fbos.get(deck.name)
            if fbo is None:
                continue
            self._blitter.setOpacity(alpha)
            self._blitter.blit(fbo.texture(), identity, QOpenGLTextureBlitter.Origin.OriginBottomLeft)
        self._blitter.release()
        f.glDisable(GL_BLEND)

    def _report_swap(self) -> None:
        for deck in self.engine.decks:
            if deck.render_context is not None and deck.active:
                try:
                    deck.render_context.report_swap()
                except Exception:  # noqa: BLE001
                    pass

    def grab_preview(self) -> QImage:
        if not self.isValid() or not self.engine.available:
            return QImage()
        return self.grabFramebuffer()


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
