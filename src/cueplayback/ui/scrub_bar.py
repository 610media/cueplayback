"""Timeline ruler + audio waveform scrubber for the cue on air (or the selected cue).

Layout, top to bottom: a time ruler with tick marks, then the track showing the
cue's audio waveform silhouette (or a plain level bar for stills / silent clips).
The trimmed-away head and tail of the media are shaded with In / Out handles, the
played part of the waveform is tinted, and a white playhead follows the cursor.

Fractions in the public API (``set_progress``, ``seekRequested``, ``dragMoved``) are
relative to the *playable* (trimmed) range, exactly as before; ``set_media_window``
says where that range sits inside the whole file so the ruler shows media time.

The playhead is painted from the mouse position on every move, so it never waits for
libmpv. Seek requests are coalesced: while dragging, a 50 ms timer sends only the
latest target as a fast keyframe seek; release sends one frame-accurate seek. The
waveform is rendered once into a cached pixmap, so a repaint is two blits and a few
lines even at 60 fps.
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QFont, QMouseEvent, QPainter, QPainterPath, QPaintEvent, QPen, QPixmap
from PySide6.QtWidgets import QSizePolicy, QWidget

from cueplayback.ui import styles

SEEK_COALESCE_MS = 50  # at most one keyframe seek per 50 ms while dragging
RULER_H = 15
_TICK_STEPS = (0.5, 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200)

_WAVE = QColor("#5b6b80")
_WAVE_PLAYED = QColor("#8fb8ff")
_LEVEL = QColor("#3a4350")
_LEVEL_PLAYED = QColor(styles.ACCENT)
_PLAYHEAD = QColor("#ffffff")
_TRIM_SHADE = QColor(0, 0, 0, 150)
_TRIM_HANDLE = QColor(styles.STANDBY)


def ruler_label(seconds: float, step: float) -> str:
    s = max(0.0, seconds)
    h, rem = divmod(int(s), 3600)
    m, sec = divmod(rem, 60)
    if step < 1:
        return f"{m}:{sec:02d}.{int(round((s - int(s)) * 10)) % 10}" if not h else f"{h}:{m:02d}:{sec:02d}"
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def tick_step(duration: float, width: float, min_px: float = 70.0) -> float:
    """Smallest 'nice' major tick step that keeps labels at least ``min_px`` apart."""
    if duration <= 0 or width <= 0:
        return 0.0
    for step in _TICK_STEPS:
        if width * step / duration >= min_px:
            return step
    return _TICK_STEPS[-1]


class ScrubBar(QWidget):
    seekRequested = Signal(float, bool)  # fraction 0..1 of the playable range, exact
    scrubbingChanged = Signal(bool)
    hoverFractionChanged = Signal(float)  # -1 when the mouse leaves
    dragMoved = Signal(float)  # every mouse move while dragging: drive the readouts instantly

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._fraction = 0.0
        self._drag_fraction: float | None = None
        self._hover: float | None = None
        self._seekable = False
        self._pending: float | None = None
        self._peaks: list[float] | None = []  # None = still computing, [] = level bar
        self._window = (0.0, 1.0)  # playable range inside the whole media (fractions)
        self._duration = 0.0  # whole media length in seconds (0 = unknown: no ruler labels)
        self._wave_cache: tuple[QPixmap, QPixmap] | None = None
        self._wave_key: tuple | None = None
        self._static: QPixmap | None = None  # everything that doesn't move with the playhead
        self._static_key: tuple | None = None
        self._ruler_font = QFont(styles.MONO_FONT, 7)
        self._coalesce = QTimer(self)
        self._coalesce.setInterval(SEEK_COALESCE_MS)
        self._coalesce.setTimerType(Qt.TimerType.PreciseTimer)
        self._coalesce.timeout.connect(self._send_pending)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumHeight(22)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setToolTip("Click or drag to scrub")

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(400, 78)

    # ---- state ------------------------------------------------------------ #
    @property
    def dragging(self) -> bool:
        return self._drag_fraction is not None

    @property
    def display_fraction(self) -> float:
        return self._drag_fraction if self._drag_fraction is not None else self._fraction

    @property
    def peaks(self) -> list[float] | None:
        return self._peaks

    @property
    def media_window(self) -> tuple[float, float]:
        return self._window

    # Playhead: 2 px line plus a triangle of radius <= 5, antialiased.
    HEAD_PAD = 7

    def set_progress(self, fraction: float | None) -> None:
        f = 0.0 if fraction is None else max(0.0, min(1.0, fraction))
        if abs(f - self._fraction) > 1e-4:
            old, self._fraction = self._fraction, f
            if not self.dragging:
                # Called on every playback tick: repaint only the strip the playhead and the
                # played tint moved through, not the whole bar (ruler and waveform are cached).
                self.update(self.head_span(old, f))

    def head_span(self, a: float, b: float) -> QRect:
        """Pixels that change when the playhead moves from fraction ``a`` to ``b``."""
        xa, xb = self._playable_x(a), self._playable_x(b)
        pad = self.HEAD_PAD
        return QRectF(min(xa, xb) - pad, 0, abs(xb - xa) + 2 * pad, self.height()).toAlignedRect() \
            .intersected(self.rect())

    def set_seekable(self, seekable: bool) -> None:
        if seekable != self._seekable:
            self._seekable = seekable
            self.setCursor(Qt.CursorShape.PointingHandCursor if seekable else Qt.CursorShape.ArrowCursor)
            self.update()

    def set_peaks(self, peaks: list[float] | None) -> None:
        """Waveform peaks (0..1); [] shows a level bar, None a 'computing' bar."""
        if peaks is not self._peaks and peaks != self._peaks:
            self._peaks = list(peaks) if peaks is not None else None
            self._wave_key = None
            self.update()

    def set_media_window(self, start: float, end: float) -> None:
        """Where the playable (trimmed) range lies inside the whole media, as fractions."""
        start = max(0.0, min(1.0, start))
        end = max(start + 1e-6, min(1.0, end))
        if (start, end) != self._window:
            self._window = (start, end)
            self.update()

    def set_duration(self, seconds: float | None) -> None:
        d = float(seconds) if seconds and seconds > 0 else 0.0
        if d != self._duration:
            self._duration = d
            self.update()

    def set_timeline(self, duration: float | None, in_point: float = 0.0, out_point: float | None = None,
                     peaks: list[float] | None = []) -> None:  # noqa: B006 - [] is never mutated
        """Convenience: media length, trim points (seconds) and peaks in one call."""
        self.set_duration(duration)
        if duration and duration > 0:
            end = out_point if out_point is not None else duration
            self.set_media_window(in_point / duration, min(duration, end) / duration)
        else:
            self.set_media_window(0.0, 1.0)
        self.set_peaks(peaks)

    # ---- geometry --------------------------------------------------------- #
    def _ruler_h(self) -> float:
        return RULER_H if self.height() >= 48 else 0.0

    def _track_rect(self) -> QRectF:
        top = self._ruler_h() + 2
        return QRectF(7, top, max(1.0, self.width() - 14), max(4.0, self.height() - top - 3))

    def _media_x(self, media_fraction: float) -> float:
        track = self._track_rect()
        return track.left() + track.width() * media_fraction

    def _playable_x(self, fraction: float) -> float:
        start, end = self._window
        return self._media_x(start + (end - start) * fraction)

    def _fraction_at(self, x: float) -> float:
        track = self._track_rect()
        media = (x - track.left()) / max(1.0, track.width())
        start, end = self._window
        return max(0.0, min(1.0, (media - start) / max(1e-6, end - start)))

    # ---- mouse ------------------------------------------------------------ #
    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self._seekable or event.button() != Qt.MouseButton.LeftButton:
            return
        f = self._fraction_at(event.position().x())
        self._drag_fraction = f
        self.scrubbingChanged.emit(True)
        self.repaint()  # playhead jumps under the cursor before anything else happens
        self.dragMoved.emit(f)
        self._pending = None
        self.seekRequested.emit(f, False)  # first seek goes out immediately
        self._coalesce.start()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        f = self._fraction_at(event.position().x())
        if self.dragging:
            if f != self._drag_fraction:
                self._drag_fraction = f
                self._pending = f  # sent by the coalesce timer
                self.repaint()
                self.dragMoved.emit(f)
            return
        if self._seekable:
            self._hover = f
            self.hoverFractionChanged.emit(f)
        self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self.dragging:
            return
        f = self._fraction_at(event.position().x())
        self._coalesce.stop()
        self._pending = None
        self._fraction = f
        self._drag_fraction = None
        self.seekRequested.emit(f, True)  # exact, frame-accurate final position
        self.scrubbingChanged.emit(False)
        self.update()

    def leaveEvent(self, _event) -> None:  # noqa: N802
        self._hover = None
        self.hoverFractionChanged.emit(-1.0)
        self.update()

    def _send_pending(self) -> None:
        if self._pending is not None and self.dragging:
            f, self._pending = self._pending, None
            self.seekRequested.emit(f, False)

    # ---- paint ------------------------------------------------------------ #
    def _wave_pixmaps(self, track: QRectF) -> tuple[QPixmap, QPixmap]:
        """(unplayed, played) mirrored waveform silhouettes, cached per size + peaks."""
        dpr = self.devicePixelRatioF()
        key = (int(track.width()), int(track.height()), dpr, id(self._peaks))
        if self._wave_key == key and self._wave_cache is not None:
            return self._wave_cache
        w, h = track.width(), track.height()
        mid = h / 2
        peaks = self._peaks or []
        n = len(peaks)
        path = QPainterPath()
        path.moveTo(0, mid)
        for i, v in enumerate(peaks):
            path.lineTo(w * (i + 0.5) / n, mid - max(0.5, v * (mid - 1)))
        path.lineTo(w, mid)
        for i in range(n - 1, -1, -1):
            path.lineTo(w * (i + 0.5) / n, mid + max(0.5, peaks[i] * (mid - 1)))
        path.closeSubpath()
        out = []
        for color in (_WAVE, _WAVE_PLAYED):
            pix = QPixmap(max(1, int(w * dpr)), max(1, int(h * dpr)))
            pix.setDevicePixelRatio(dpr)
            pix.fill(Qt.GlobalColor.transparent)
            if n:
                wp = QPainter(pix)
                wp.setRenderHint(QPainter.RenderHint.Antialiasing)
                wp.setPen(Qt.PenStyle.NoPen)
                wp.setBrush(color)
                wp.drawPath(path)
                wp.end()
            out.append(pix)
        self._wave_cache, self._wave_key = (out[0], out[1]), key
        return self._wave_cache

    def _paint_ruler(self, p: QPainter, track: QRectF) -> None:
        rh = self._ruler_h()
        if rh <= 0:
            return
        p.setPen(QColor(styles.BORDER))
        p.drawLine(QPointF(0, rh + 0.5), QPointF(self.width(), rh + 0.5))
        if self._duration <= 0:
            return
        step = tick_step(self._duration, track.width())
        if step <= 0:
            return
        minor = step / 5 if track.width() * (step / 5) / self._duration >= 6 else 0
        p.setFont(self._ruler_font)
        p.setPen(QPen(QColor("#4a5260"), 1))
        if minor:
            t = 0.0
            while t <= self._duration + 1e-6:
                x = round(self._media_x(t / self._duration)) + 0.5
                p.drawLine(QPointF(x, rh - 3), QPointF(x, rh))
                t += minor
        t = 0.0
        while t <= self._duration + 1e-6:
            x = round(self._media_x(t / self._duration)) + 0.5
            p.setPen(QColor("#6b7380"))
            p.drawLine(QPointF(x, rh - 7), QPointF(x, rh))
            label = ruler_label(t, step)
            p.setPen(QColor(styles.TEXT_MUTED))
            p.drawText(QRectF(x + 3, 0, 80, rh - 2), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), label)
            t += step

    def _static_layer(self, track: QRectF) -> QPixmap:
        """Ruler, track well, unplayed waveform / level bar and trim shading: cached."""
        dpr = self.devicePixelRatioF()
        key = (self.width(), self.height(), dpr, self._duration, self._window, id(self._peaks),
               self._peaks is None)
        if self._static_key == key and self._static is not None:
            return self._static
        pix = QPixmap(max(1, int(self.width() * dpr)), max(1, int(self.height() * dpr)))
        pix.setDevicePixelRatio(dpr)
        p = QPainter(pix)
        p.fillRect(QRectF(0, 0, self.width(), self.height()), QColor(styles.RECESSED))
        self._paint_ruler(p, track)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(styles.INPUT))
        p.drawRoundedRect(track, 3, 3)
        start_x, end_x = self._media_x(self._window[0]), self._media_x(self._window[1])
        if self._peaks:
            p.drawPixmap(track.topLeft(), self._wave_pixmaps(track)[0])
        else:  # level bar: stills, silent clips, or peaks still being computed (dimmer)
            bar = self._level_rect(track, start_x, end_x)
            p.setBrush(_LEVEL if self._peaks is not None else QColor("#2c323b"))
            p.drawRoundedRect(bar, bar.height() / 2, bar.height() / 2)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        if self._window[0] > 0:
            p.fillRect(QRectF(track.left(), track.top(), start_x - track.left(), track.height()), _TRIM_SHADE)
        if self._window[1] < 1:
            p.fillRect(QRectF(end_x, track.top(), track.right() - end_x, track.height()), _TRIM_SHADE)
        if self._window != (0.0, 1.0):
            p.setPen(QPen(_TRIM_HANDLE, 2))
            for x, d in ((start_x, 1), (end_x, -1)):
                p.drawLine(QPointF(x, track.top()), QPointF(x, track.bottom()))
                p.drawLine(QPointF(x, track.top() + 1), QPointF(x + 5 * d, track.top() + 1))
                p.drawLine(QPointF(x, track.bottom() - 1), QPointF(x + 5 * d, track.bottom() - 1))
        p.end()
        self._static, self._static_key = pix, key
        return pix

    @staticmethod
    def _level_rect(track: QRectF, start_x: float, end_x: float) -> QRectF:
        bar_h = min(8.0, track.height())
        return QRectF(start_x, track.center().y() - bar_h / 2, max(0.0, end_x - start_x), bar_h)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802
        p = QPainter(self)
        track = self._track_rect()
        p.drawPixmap(0, 0, self._static_layer(track))
        f = self.display_fraction
        head_x = self._playable_x(f)
        start_x, end_x = self._media_x(self._window[0]), self._media_x(self._window[1])
        if f > 0 and self._seekable:  # played part, tinted (only inside the playable window)
            if self._peaks:
                p.save()
                p.setClipRect(QRectF(start_x, track.top(), max(0.0, head_x - start_x), track.height()))
                p.drawPixmap(track.topLeft(), self._wave_pixmaps(track)[1])
                p.restore()
            else:
                bar = self._level_rect(track, start_x, end_x)
                played = QRectF(start_x, bar.top(), max(0.0, head_x - start_x), bar.height())
                p.setRenderHint(QPainter.RenderHint.Antialiasing)
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(_LEVEL_PLAYED)
                p.drawRoundedRect(played, bar.height() / 2, bar.height() / 2)
        if self._hover is not None and self._seekable and not self.dragging:
            x = self._playable_x(self._hover)
            p.fillRect(QRectF(x - 0.5, track.top(), 1, track.height()), QColor(255, 255, 255, 90))
        if self._seekable or f > 0:
            p.fillRect(QRectF(head_x - 1, track.top() - 2, 2, track.height() + 4), _PLAYHEAD)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(styles.ACCENT) if self.dragging else _PLAYHEAD)
            r = 5 if self.dragging else 4
            tri = QPainterPath()
            top = track.top() - 2
            tri.moveTo(head_x - r, top - r)
            tri.lineTo(head_x + r, top - r)
            tri.lineTo(head_x, top + 1)
            tri.closeSubpath()
            p.drawPath(tri)
        p.end()
