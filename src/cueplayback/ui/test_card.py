"""Broadcast test card: SMPTE colour bars, alignment grid, crosshair, label and resolution.

The static card is painted once per output size/settings into a QImage (uploaded
as a texture by the compositor). The moving sync bar is drawn per frame on the
GPU by the compositor, so the card costs almost nothing while displayed.
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QImage, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QWidget,
)

from cueplayback.core.cue_model import TestCardSettings
from cueplayback.ui import styles

_75 = 191  # 75 % amplitude
_TOP_BARS = [(_75, _75, _75), (_75, _75, 0), (0, _75, _75), (0, _75, 0), (_75, 0, _75), (_75, 0, 0), (0, 0, _75)]
_MID_BARS = [(0, 0, _75), (19, 19, 19), (_75, 0, _75), (19, 19, 19), (0, _75, _75), (19, 19, 19), (_75, _75, _75)]


def render_test_card(size: QSize, settings: TestCardSettings, output_name: str = "") -> QImage:
    w, h = max(64, size.width()), max(36, size.height())
    img = QImage(w, h, QImage.Format.Format_RGBA8888)
    img.fill(QColor(0, 0, 0))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, False)

    # ---- SMPTE ECR-1-1978 style bars ----------------------------------- #
    bar_w = w / 7
    top_h, mid_h = h * 0.67, h * 0.08
    for i, rgb in enumerate(_TOP_BARS):
        p.fillRect(QRectF(i * bar_w, 0, bar_w + 1, top_h), QColor(*rgb))
    for i, rgb in enumerate(_MID_BARS):
        p.fillRect(QRectF(i * bar_w, top_h, bar_w + 1, mid_h + 1), QColor(*rgb))
    y3 = top_h + mid_h
    low_h = h - y3
    seg = w / 7 * 5 / 4  # -I, white, +Q, black across the first 5 bar widths
    for i, rgb in enumerate([(0, 33, 76), (255, 255, 255), (50, 0, 106), (19, 19, 19)]):
        p.fillRect(QRectF(i * seg, y3, seg + 1, low_h), QColor(*rgb))
    pluge_x = 5 * bar_w
    pluge_w = bar_w / 3
    for i, level in enumerate((9, 19, 29)):  # PLUGE: below black, black, above black
        p.fillRect(QRectF(pluge_x + i * pluge_w, y3, pluge_w + 1, low_h), QColor(level, level, level))
    p.fillRect(QRectF(6 * bar_w, y3, bar_w + 1, low_h), QColor(19, 19, 19))

    line = max(1, round(min(w, h) / 540))
    # ---- alignment grid ---------------------------------------------- #
    if settings.show_grid:
        p.setPen(QPen(QColor(255, 255, 255, 150), line))
        cols, rows = 16, 9
        for c in range(1, cols):
            x = round(c * w / cols)
            p.drawLine(x, 0, x, h)
        for r in range(1, rows):
            y = round(r * h / rows)
            p.drawLine(0, y, w, y)
        # Edge border: every outermost pixel lit, for projector / LED edge alignment.
        p.setPen(QPen(QColor(255, 255, 255), 1))
        p.drawRect(0, 0, w - 1, h - 1)
        # Corner markers
        p.setPen(QPen(QColor(255, 220, 0), line * 3))
        m = min(w, h) * 0.06
        for cx, cy, dx, dy in ((0, 0, 1, 1), (w, 0, -1, 1), (0, h, 1, -1), (w, h, -1, -1)):
            p.drawLine(QPointF(cx, cy + dy * line), QPointF(cx + dx * m, cy + dy * line))
            p.drawLine(QPointF(cx + dx * line, cy), QPointF(cx + dx * line, cy + dy * m))

    # ---- centre crosshair + circle ----------------------------------- #
    cx, cy = w / 2, h / 2
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setPen(QPen(QColor(255, 255, 255), line * 2))
    r = min(w, h) * 0.38
    p.drawEllipse(QPointF(cx, cy), r, r)
    arm = min(w, h) * 0.06
    p.drawLine(QPointF(cx - arm, cy), QPointF(cx + arm, cy))
    p.drawLine(QPointF(cx, cy - arm), QPointF(cx, cy + arm))

    # ---- label / resolution plate ------------------------------------- #
    texts = [settings.label.strip()] if settings.label.strip() else []
    if settings.show_resolution:
        res = f"{w} × {h}"
        texts.append(f"{res}  ·  {output_name}" if output_name else res)
    if texts:
        font = QFont(styles.UI_FONT)
        font.setPixelSize(max(12, int(h * 0.045)))
        font.setBold(True)
        p.setFont(font)
        fm = p.fontMetrics()
        line_h = fm.height()
        box_w = max(fm.horizontalAdvance(t) for t in texts) + line_h
        box_h = line_h * len(texts) + line_h * 0.5
        box = QRectF(cx - box_w / 2, cy + arm * 1.6, box_w, box_h)
        p.fillRect(box, QColor(0, 0, 0, 215))
        p.setPen(QColor(255, 255, 255))
        for i, t in enumerate(texts):
            row = QRectF(box.left(), box.top() + line_h * 0.25 + i * line_h, box.width(), line_h)
            p.drawText(row, Qt.AlignmentFlag.AlignCenter, t)
    p.end()
    return img


class TestCardDialog(QDialog):
    def __init__(self, settings: TestCardSettings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Test Card Settings")
        self.label = QLineEdit(settings.label)
        self.label.setPlaceholderText("e.g. MAIN LED WALL — STAGE LEFT")
        self.grid = QCheckBox("Alignment grid, edge border and corner markers")
        self.grid.setChecked(settings.show_grid)
        self.res = QCheckBox("Show output resolution / display name")
        self.res.setChecked(settings.show_resolution)
        self.sync = QCheckBox("Moving sync bar (checks for dropped frames / tearing)")
        self.sync.setChecked(settings.sync_bar)
        form = QFormLayout(self)
        form.addRow("Output label", self.label)
        form.addRow("", self.grid)
        form.addRow("", self.res)
        form.addRow("", self.sync)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)
        self.resize(460, 0)

    def settings(self) -> TestCardSettings:
        return TestCardSettings(
            label=self.label.text(),
            show_grid=self.grid.isChecked(),
            show_resolution=self.res.isChecked(),
            sync_bar=self.sync.isChecked(),
        )
