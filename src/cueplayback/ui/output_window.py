"""Program outputs: one borderless window per configured output + its compositor.

The libmpv decks are rendered once by the shared ``RenderHub``; each output's
``VideoCompositor`` only draws textured rectangles from ``routing.build_draw_list``
with a tiny shader that implements per-group opacity and the Normal / Additive /
Multiply blend modes, canvas slicing (sub-rectangles of a group texture) and wipes
(clipped rectangles). An output with nothing on air clears to black and costs
almost nothing.

The operator's confidence monitor is a ``PreviewCompositor``: the same drawing, from
the same GPU textures, into a GL widget in the console. It repaints whenever the
hub has a new frame, exactly like the output it mirrors, so it is as smooth as the
output: no timer, no GPU->CPU readback, no QImage copies.
"""

from __future__ import annotations

import array
import logging
import time

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QCloseEvent,
    QGuiApplication,
    QImage,
    QOpenGLContext,
    QScreen,
    QSurfaceFormat,
    QVector3D,
    QVector4D,
)
from PySide6.QtOpenGL import (
    QOpenGLBuffer,
    QOpenGLFramebufferObject,
    QOpenGLShader,
    QOpenGLShaderProgram,
    QOpenGLTexture,
    QOpenGLVertexArrayObject,
)
from PySide6.QtOpenGLWidgets import QOpenGLWidget
from PySide6.QtWidgets import QVBoxLayout, QWidget

from cueplayback.core.cue_model import MAIN_OUTPUT_ID, BlendMode, TestCardSettings
from cueplayback.core.playback_engine import PlaybackEngine
from cueplayback.core.decklink import OutputSink
from cueplayback.core.routing import Box, DrawItem, build_draw_list
from cueplayback.ui.render_hub import RenderHub
from cueplayback.ui.test_card import render_test_card

log = logging.getLogger(__name__)

# OpenGL enums (PySide6 does not export GL constants).
GL_ZERO = 0
GL_ONE = 1
GL_SRC_COLOR = 0x0300
GL_SRC_ALPHA = 0x0302
GL_ONE_MINUS_SRC_ALPHA = 0x0303
GL_BLEND = 0x0BE2
GL_COLOR_BUFFER_BIT = 0x4000
GL_FRAMEBUFFER = 0x8D40
GL_READ_FRAMEBUFFER = 0x8CA8
GL_DRAW_FRAMEBUFFER = 0x8CA9
GL_LINEAR = 0x2601
GL_TEXTURE_2D = 0x0DE1
GL_TEXTURE0 = 0x84C0
GL_TRIANGLE_STRIP = 0x0005
GL_FLOAT = 0x1406
SYNC_BAR_PERIOD_S = 2.0

MODE_NORMAL, MODE_ADD, MODE_MULTIPLY, MODE_SOLID = 0.0, 1.0, 2.0, 3.0
_BLEND_MODE = {BlendMode.NORMAL: MODE_NORMAL, BlendMode.ADDITIVE: MODE_ADD, BlendMode.MULTIPLY: MODE_MULTIPLY}

_VERT_BODY = """
uniform vec4 u_dst;  // x0, y0, x1, y1 in NDC (y0 = bottom)
uniform vec4 u_uv;   // u0, v0, u1, v1     (v0 = bottom)
void main() {
    UV = mix(u_uv.xy, u_uv.zw, a_pos);
    gl_Position = vec4(mix(u_dst.xy, u_dst.zw, a_pos), 0.0, 1.0);
}
"""
_FRAG_BODY = """
uniform sampler2D u_tex;
uniform float u_alpha;
uniform float u_mode;  // 0 normal, 1 additive, 2 multiply, 3 solid colour
uniform vec3 u_color;
void main() {
    vec4 c = (u_mode > 2.5) ? vec4(u_color, 1.0) : TEX(u_tex, UV);
    if (u_mode < 0.5 || u_mode > 2.5)  OUT = vec4(c.rgb, u_alpha);
    else if (u_mode < 1.5)              OUT = vec4(c.rgb * u_alpha, 1.0);
    else                                OUT = vec4(mix(vec3(1.0), c.rgb, u_alpha), 1.0);
}
"""


def _shader_sources(ctx: QOpenGLContext) -> tuple[str, str]:
    fmt = ctx.format()
    core = fmt.profile() == QSurfaceFormat.OpenGLContextProfile.CoreProfile
    if ctx.isOpenGLES():
        head_v = "#version 100\nattribute vec2 a_pos;\nvarying vec2 UV;\n"
        head_f = ("#version 100\nprecision mediump float;\nvarying vec2 UV;\n"
                  "#define TEX texture2D\n#define OUT gl_FragColor\n")
    elif core:
        head_v = "#version 150\nin vec2 a_pos;\nout vec2 UV;\n"
        head_f = "#version 150\nin vec2 UV;\nout vec4 fragColor;\n#define TEX texture\n#define OUT fragColor\n"
    else:
        head_v = "#version 120\nattribute vec2 a_pos;\nvarying vec2 UV;\n"
        head_f = "#version 120\nvarying vec2 UV;\n#define TEX texture2D\n#define OUT gl_FragColor\n"
    return head_v + _VERT_BODY, head_f + _FRAG_BODY


class VideoCompositor(QOpenGLWidget):
    """Composites the playback groups routed to one output."""

    sizeChanged = Signal(str, int, int)  # output id, pixel width, height

    def __init__(self, engine: PlaybackEngine, hub: RenderHub, output_id: str,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.engine = engine
        self.hub = hub
        self.output_id = output_id
        self.output_name = ""
        self.test_card: TestCardSettings | None = None  # None = off
        self.items_drawn = 0  # for diagnostics
        self._program: QOpenGLShaderProgram | None = None
        self._vbo: QOpenGLBuffer | None = None
        self._vao: QOpenGLVertexArrayObject | None = None
        self._card_tex: QOpenGLTexture | None = None
        self._card_key: tuple | None = None
        self._preview_fbo: QOpenGLFramebufferObject | None = None
        self._gl_error_logged = False
        # Phase 4: broadcast playout (DeckLink). None = no readback at all.
        self.sink: OutputSink | None = None
        self._sink_fbo: QOpenGLFramebufferObject | None = None
        self.sink_frames = 0
        self._card_timer = QTimer(self)  # repaint at display rate only while the sync bar moves
        self._card_timer.setInterval(16)
        self._card_timer.timeout.connect(self.update)
        self.setUpdateBehavior(QOpenGLWidget.UpdateBehavior.NoPartialUpdate)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        hub.framesReady.connect(self.update)
        engine.frameDirty.connect(self.update)

    # ------------------------------------------------------------- GL lifecycle
    def initializeGL(self) -> None:
        ctx = self.context()
        ctx.aboutToBeDestroyed.connect(self._release_gl, Qt.ConnectionType.DirectConnection)
        vert, frag = _shader_sources(ctx)
        prog = QOpenGLShaderProgram(self)
        ok = prog.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Vertex, vert)
        ok = prog.addShaderFromSourceCode(QOpenGLShader.ShaderTypeBit.Fragment, frag) and ok
        prog.bindAttributeLocation("a_pos", 0)
        if not (ok and prog.link()):
            log.error("Compositor shader failed: %s", prog.log())
            self.engine.errorOccurred.emit("Video output shader failed to compile (see log).")
            return
        self._program = prog
        self._vao = QOpenGLVertexArrayObject(self)
        self._vao.create()
        self._vao.bind()
        self._vbo = QOpenGLBuffer(QOpenGLBuffer.Type.VertexBuffer)
        self._vbo.create()
        self._vbo.bind()
        quad = array.array("f", [0.0, 0.0, 1.0, 0.0, 0.0, 1.0, 1.0, 1.0]).tobytes()
        self._vbo.allocate(quad, len(quad))
        prog.bind()
        prog.enableAttributeArray(0)
        prog.setAttributeBuffer(0, GL_FLOAT, 0, 2, 0)
        prog.setUniformValue1i("u_tex", 0)
        prog.release()
        self._vbo.release()
        self._vao.release()

    def _release_gl(self) -> None:
        self.makeCurrent()
        if self._card_tex is not None:
            self._card_tex.destroy()
        self._card_tex = self._card_key = None
        self._preview_fbo = None
        self._sink_fbo = None
        if self._vbo is not None:
            self._vbo.destroy()
        if self._vao is not None:
            self._vao.destroy()
        self._vbo = self._vao = None
        self._program = None
        self.doneCurrent()

    def release(self) -> None:
        if self.context() is not None and self.isValid():
            self._release_gl()

    def resizeGL(self, w: int, h: int) -> None:  # noqa: N802
        dpr = self.devicePixelRatioF()
        self.sizeChanged.emit(self.output_id, max(1, int(self.width() * dpr)), max(1, int(self.height() * dpr)))

    def pixel_size(self) -> tuple[int, int]:
        dpr = self.devicePixelRatioF()
        return max(1, int(self.width() * dpr)), max(1, int(self.height() * dpr))

    # ------------------------------------------------------------------ paint
    def paintGL(self) -> None:
        ctx = QOpenGLContext.currentContext()
        if ctx is None:
            return
        self._paint(ctx)
        if self.sink is not None:
            self._feed_sink(ctx)

    def set_sink(self, sink: "OutputSink | None") -> None:
        """Attach / detach a broadcast output sink (closes the previous one)."""
        old, self.sink = self.sink, sink
        if old is not None and old is not sink:
            try:
                old.close()
            except Exception:  # noqa: BLE001
                log.exception("Closing output sink failed")
        if sink is None:
            self._sink_fbo = None
        self.update()

    def _feed_sink(self, ctx: QOpenGLContext) -> None:
        """Scale the composited frame to the sink's raster on the GPU and hand it over."""
        extra = ctx.extraFunctions()
        sink = self.sink
        w, h = self.pixel_size()
        size = QSize(int(sink.width), int(sink.height))
        try:
            if self._sink_fbo is None or self._sink_fbo.size() != size:
                self._sink_fbo = QOpenGLFramebufferObject(size)
            extra.glBindFramebuffer(GL_READ_FRAMEBUFFER, self.defaultFramebufferObject())
            extra.glBindFramebuffer(GL_DRAW_FRAMEBUFFER, self._sink_fbo.handle())
            extra.glBlitFramebuffer(0, 0, w, h, 0, 0, size.width(), size.height(), GL_COLOR_BUFFER_BIT, GL_LINEAR)
            extra.glBindFramebuffer(GL_FRAMEBUFFER, self.defaultFramebufferObject())
            img = self._sink_fbo.toImage().convertToFormat(QImage.Format.Format_RGBA8888)
            sink.push_frame(bytes(img.constBits()), img.width(), img.height())
            self.sink_frames += 1
        except Exception as exc:  # noqa: BLE001 - a failing card must never stop the screen output
            log.error("Output sink failed, detaching: %s", exc)
            self.sink = None
            self._sink_fbo = None

    def _paint(self, ctx: QOpenGLContext) -> None:
        f = ctx.functions()
        w, h = self.pixel_size()
        f.glBindFramebuffer(GL_FRAMEBUFFER, self.defaultFramebufferObject())
        f.glViewport(0, 0, w, h)
        f.glClearColor(0.0, 0.0, 0.0, 1.0)
        f.glClear(GL_COLOR_BUFFER_BIT)
        self._compose(f, w, h, self.test_card)

    def _compose(self, f, w: int, h: int, card: TestCardSettings | None) -> None:
        """Draw this output's groups (and test card) laid out for a ``w`` x ``h`` output.

        The quads go to whatever viewport is set: the output's own pixels here, the
        (smaller) confidence monitor in ``PreviewCompositor``.
        """
        if self._program is None:
            return
        show = self.engine.show
        items = build_draw_list(show, self.engine.frames(), self.output_id, w, h) if show is not None else []
        self.items_drawn = len(items)
        if not items and card is None:
            return
        f.glEnable(GL_BLEND)
        self._program.bind()
        self._vao.bind()
        f.glActiveTexture(GL_TEXTURE0)
        try:
            for item in items:
                self._draw_item(f, item, w, h)
            if card is not None:
                self._draw_test_card(f, card, w, h)
        finally:
            self._vao.release()
            self._program.release()
            f.glBindTexture(GL_TEXTURE_2D, 0)
            f.glDisable(GL_BLEND)

    def _quad(self, f, dst: Box, uv: tuple[float, float, float, float], w: int, h: int, alpha: float,
              mode: float, color: tuple[float, float, float] = (1.0, 1.0, 1.0)) -> None:
        prog = self._program
        x0, x1 = dst.x / w * 2 - 1, dst.right / w * 2 - 1
        y_bottom, y_top = 1 - dst.bottom / h * 2, 1 - dst.y / h * 2
        prog.setUniformValue("u_dst", QVector4D(x0, y_bottom, x1, y_top))
        prog.setUniformValue("u_uv", QVector4D(*uv))
        prog.setUniformValue1f("u_alpha", float(alpha))
        prog.setUniformValue1f("u_mode", float(mode))
        prog.setUniformValue("u_color", QVector3D(*color))
        # Colour blending per mode; destination alpha always stays opaque.
        if mode == MODE_ADD:
            f.glBlendFuncSeparate(GL_ONE, GL_ONE, GL_ZERO, GL_ONE)
        elif mode == MODE_MULTIPLY:
            f.glBlendFuncSeparate(GL_ZERO, GL_SRC_COLOR, GL_ZERO, GL_ONE)
        else:
            f.glBlendFuncSeparate(GL_SRC_ALPHA, GL_ONE_MINUS_SRC_ALPHA, GL_ZERO, GL_ONE)
        f.glDrawArrays(GL_TRIANGLE_STRIP, 0, 4)

    def _draw_item(self, f, item: DrawItem, w: int, h: int) -> None:
        if item.color is not None:
            self._quad(f, item.dst, (0, 0, 1, 1), w, h, item.alpha, MODE_SOLID, item.color)
            return
        tex = self.hub.texture_for(item.deck)
        if not tex:
            return
        s = item.src  # group-frame fractions, top-left origin -> GL texture coords (bottom-left)
        f.glBindTexture(GL_TEXTURE_2D, tex)
        self._quad(f, item.dst, (s.x, 1 - s.bottom, s.right, 1 - s.y), w, h, item.alpha,
                   _BLEND_MODE.get(item.blend, MODE_NORMAL))

    def _draw_test_card(self, f, card: TestCardSettings, w: int, h: int) -> None:
        key = (w, h, card.label, card.show_grid, card.show_resolution, self.output_name)
        if self._card_tex is None or self._card_key != key:
            if self._card_tex is not None:
                self._card_tex.destroy()
            label = card.label if card.label and card.label != "CuePlayback" else (self.output_name or card.label)
            settings = TestCardSettings(label, card.show_grid, card.show_resolution, card.sync_bar)
            img = render_test_card(QSize(w, h), settings, self.output_name)
            self._card_tex = QOpenGLTexture(img, QOpenGLTexture.MipMapGeneration.DontGenerateMipMaps)
            self._card_tex.setMinMagFilters(QOpenGLTexture.Filter.Linear, QOpenGLTexture.Filter.Linear)
            self._card_key = key
        f.glBindTexture(GL_TEXTURE_2D, self._card_tex.textureId())
        # QImage textures are uploaded top row first: v=0 is the top of the card.
        self._quad(f, Box(0, 0, w, h), (0, 1, 1, 0), w, h, 1.0, MODE_NORMAL)
        if card.sync_bar:  # vertical bar sweeping left->right; judder or tearing = sync problem
            bar_w = max(4, w // 60)
            phase = (time.monotonic() % SYNC_BAR_PERIOD_S) / SYNC_BAR_PERIOD_S
            x = phase * (w + bar_w) - bar_w
            self._quad(f, Box(x, 0, bar_w, h), (0, 0, 1, 1), w, h, 1.0, MODE_SOLID)

    def set_test_card(self, settings: TestCardSettings | None) -> None:
        self.test_card = settings
        if settings is not None and settings.sync_bar:
            self._card_timer.start()
        else:
            self._card_timer.stop()
        self.update()

    def grab_preview(self, max_size: QSize | None = None) -> QImage:
        """Small copy of the last composited frame for the operator's confidence monitor.

        Downscaled on the GPU (one framebuffer blit) before the readback, so only a
        few hundred KB cross the bus.
        """
        if not self.isValid():
            return QImage()
        w, h = self.pixel_size()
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


class PreviewCompositor(VideoCompositor):
    """The console's confidence monitor for one output, drawn on the GPU at display rate.

    It composites the same draw list as the output (laid out at the output's own pixel
    size, so canvases, wipes and blend modes look identical) from the hub's textures,
    scaled into this widget. Like the output, it repaints when mpv signals a new frame
    (``RenderHub.framesReady``, driven by mpv's update callback) or the layout changes
    (``frameDirty``), with the default vsync'd swap interval. It never resizes the hub's
    textures: those stay at the output's resolution.
    """

    def __init__(self, engine: PlaybackEngine, hub: RenderHub, parent: QWidget | None = None) -> None:
        super().__init__(engine, hub, MAIN_OUTPUT_ID, parent)
        self.source: VideoCompositor | None = None
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

    def set_source(self, source: VideoCompositor | None) -> None:
        """Mirror ``source`` (an output window's compositor)."""
        if source is self.source:
            return
        self.source = source
        self.output_id = source.output_id if source is not None else MAIN_OUTPUT_ID
        self.update()

    def source_size(self) -> tuple[int, int]:
        """Pixel size of the mirrored output (its layout and aspect ratio)."""
        return self.source.pixel_size() if self.source is not None else (1920, 1080)

    def resizeGL(self, w: int, h: int) -> None:  # noqa: N802 - never re-size the hub's textures
        pass

    def _paint(self, ctx: QOpenGLContext) -> None:
        f = ctx.functions()
        w, h = self.pixel_size()
        f.glBindFramebuffer(GL_FRAMEBUFFER, self.defaultFramebufferObject())
        f.glViewport(0, 0, w, h)
        f.glClearColor(0.0, 0.0, 0.0, 1.0)
        f.glClear(GL_COLOR_BUFFER_BIT)
        src = self.source
        card = src.test_card if src is not None else None
        if src is not None:
            self.output_name = src.output_name
        # The moving sync bar needs display-rate repaints here too, only while it is shown.
        if card is not None and card.sync_bar:
            if not self._card_timer.isActive():
                self._card_timer.start()
        elif self._card_timer.isActive():
            self._card_timer.stop()
        ow, oh = self.source_size()
        self._compose(f, ow, oh, card)  # output coordinates -> NDC -> this widget's viewport


class OutputWindow(QWidget):
    """One program output: windowed test mode or borderless fullscreen on a display."""

    modeChanged = Signal(str)  # screen name, or "" for windowed

    WINDOWED_SIZE = QSize(960, 540)

    def __init__(self, engine: PlaybackEngine, hub: RenderHub, output_id: str = "main", name: str = "Main Output",
                 instance_name: str = "CuePlayback") -> None:
        super().__init__(None, Qt.WindowType.Window)
        from cueplayback.utils.app_icon import app_icon  # noqa: PLC0415

        self.setWindowIcon(app_icon())  # top-level, so it doesn't inherit the main window's
        self.output_id = output_id
        self.name = name
        self.instance_name = instance_name
        self.setStyleSheet("background: #000;")
        self.setMinimumSize(160, 90)
        self.compositor = VideoCompositor(engine, hub, output_id, self)
        self.compositor.sizeChanged.connect(hub.set_output_size)
        if output_id == MAIN_OUTPUT_ID:  # one vsync reference for mpv's frame timing
            self.compositor.frameSwapped.connect(hub.report_swap)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.compositor)
        self.screen_name: str | None = None
        self._allow_close = False
        self.resize(self.WINDOWED_SIZE)
        self._update_title()

    @property
    def is_windowed(self) -> bool:
        return self.screen_name is None

    def set_names(self, name: str, instance_name: str) -> None:
        self.name, self.instance_name = name, instance_name
        self._update_title()

    def _update_title(self) -> None:
        where = self.screen_name or "Windowed Test Mode"
        self.setWindowTitle(f"{self.instance_name} — {self.name} ({where})")
        self.compositor.output_name = self.name if self.screen_name is None else f"{self.name} · {self.screen_name}"

    def _set_flags(self, flags: Qt.WindowType) -> None:
        if self.windowFlags() != flags:
            visible = self.isVisible()
            self.setWindowFlags(flags)
            if visible:
                self.show()

    def show_windowed(self, index: int = 0) -> None:
        self.screen_name = None
        if self.isFullScreen():
            self.showNormal()
        self._set_flags(Qt.WindowType.Window)
        self._update_title()
        self.unsetCursor()
        primary = QGuiApplication.primaryScreen()
        self.resize(self.WINDOWED_SIZE if index == 0 else QSize(640, 360))
        if primary is not None:
            geo = primary.availableGeometry()
            self.move(geo.right() - self.width() - 40 - 30 * index, geo.top() + 60 + 40 * index)
        self.show()
        self.raise_()
        self.modeChanged.emit("")

    def show_on_screen(self, screen: QScreen) -> None:
        self.screen_name = screen.name()
        if self.isFullScreen():
            self.showNormal()
        self._set_flags(Qt.WindowType.Window | Qt.WindowType.FramelessWindowHint)
        self._update_title()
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
        # A program output must keep rendering: closing just minimises the test window.
        event.ignore()
        self.showMinimized()

