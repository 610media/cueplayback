"""Interactive progress / scrub bar for the cue on air (or the selected cue).

The bar and handle are painted from the mouse position on every move, so they never
wait for libmpv. Seek requests are coalesced: while dragging, a 50 ms timer sends only
the latest target as a fast keyframe seek; release sends one frame-accurate seek.
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPaintEvent
from PySide6.QtWidgets import QSizePolicy, QWidget

from cueplayback.ui import styles

SEEK_COALESCE_MS = 50  # at most one keyframe seek per 50 ms while dragging


class ScrubBar(QWidget):
    seekRequested = Signal(float, bool)  # fraction 0..1, exact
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
        self._coalesce = QTimer(self)
        self._coalesce.setInterval(SEEK_COALESCE_MS)
        self._coalesce.setTimerType(Qt.TimerType.PreciseTimer)
        self._coalesce.timeout.connect(self._send_pending)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setToolTip("Click or drag to scrub")

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(200, 22)

    # ---- state ------------------------------------------------------------ #
    @property
    def dragging(self) -> bool:
        return self._drag_fraction is not None

    @property
    def display_fraction(self) -> float:
        return self._drag_fraction if self._drag_fraction is not None else self._fraction

    def set_progress(self, fraction: float | None) -> None:
        f = 0.0 if fraction is None else max(0.0, min(1.0, fraction))
        if abs(f - self._fraction) > 1e-4:
            self._fraction = f
            if not self.dragging:
                self.update()

    def set_seekable(self, seekable: bool) -> None:
        if seekable != self._seekable:
            self._seekable = seekable
            self.setCursor(Qt.CursorShape.PointingHandCursor if seekable else Qt.CursorShape.ArrowCursor)
            self.update()

    # ---- mouse ------------------------------------------------------------ #
    def _fraction_at(self, x: float) -> float:
        track = self._track_rect()
        return max(0.0, min(1.0, (x - track.left()) / max(1.0, track.width())))

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if not self._seekable or event.button() != Qt.MouseButton.LeftButton:
            return
        f = self._fraction_at(event.position().x())
        self._drag_fraction = f
        self.scrubbingChanged.emit(True)
        self.repaint()  # handle jumps under the cursor before anything else happens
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
    def _track_rect(self) -> QRectF:
        return QRectF(7, self.height() / 2 - 4, self.width() - 14, 8)

    def paintEvent(self, _event: QPaintEvent) -> None:  # noqa: N802
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        track = self._track_rect()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(styles.INPUT))
        p.drawRoundedRect(track, 4, 4)
        f = self.display_fraction
        if f > 0:
            fill = QRectF(track.left(), track.top(), track.width() * f, track.height())
            p.setBrush(QColor(styles.LIVE if self._seekable else "#3f6f4f"))
            p.drawRoundedRect(fill, 4, 4)
        if self._hover is not None and self._seekable and not self.dragging:
            x = track.left() + track.width() * self._hover
            p.setBrush(QColor(255, 255, 255, 90))
            p.drawRect(QRectF(x - 1, track.top() - 3, 2, track.height() + 6))
        if self._seekable:
            x = track.left() + track.width() * f
            p.setBrush(QColor(styles.TEXT))
            p.drawEllipse(QPointF(x, track.center().y()), 7 if self.dragging else 6, 7 if self.dragging else 6)
        p.end()
