"""Outputs → Configure Outputs…: instance name, group mode, outputs, groups, canvas.

The dialog edits a private copy of the show's routing settings; nothing changes
on air until OK / Apply, so the operator can experiment safely mid-show.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox,
    QColorDialog,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from cueplayback.core.cue_model import (
    MAX_GROUPS,
    MAX_OUTPUTS,
    BlendMode,
    CanvasSlice,
    GroupMode,
    OutputConfig,
    PixelRect,
    PlaybackGroup,
    Show,
)
from cueplayback.core.routing import auto_slices

MODE_HELP = {
    GroupMode.COMPOSITE: "All groups are layered on one output (Z-order, opacity, blend, position / scale). "
                         "Use for PIP over a background, lower thirds, or an audio bed beside video.",
    GroupMode.CANVAS: "Groups are placed on one large pixel canvas, which is sliced across outputs "
                      "(e.g. 3840×1080 over two projectors, or an LED wall pixel map).",
    GroupMode.MULTI_OUT: "Each group plays full-frame on its own output "
                         "(e.g. G1 → LED wall, G2 → confidence monitor, G3 → IMAG).",
}


@dataclass
class RoutingSettings:
    """The part of a show the dialog edits."""

    instance_name: str
    group_mode: GroupMode
    composite_output: str | None
    outputs: list[OutputConfig]
    groups: list[PlaybackGroup]
    canvas_width: int
    canvas_height: int
    canvas_slices: list[CanvasSlice] = field(default_factory=list)

    @classmethod
    def from_show(cls, show: Show) -> "RoutingSettings":
        return cls(show.instance_name, show.group_mode, show.composite_output, copy.deepcopy(show.outputs),
                   copy.deepcopy(show.groups), show.canvas_width, show.canvas_height,
                   copy.deepcopy(show.canvas_slices))

    def apply_to(self, show: Show) -> None:
        show.instance_name = self.instance_name
        show.group_mode = self.group_mode
        show.composite_output = self.composite_output
        show.outputs = copy.deepcopy(self.outputs)
        show.groups = copy.deepcopy(self.groups)
        show.canvas_width, show.canvas_height = self.canvas_width, self.canvas_height
        show.canvas_slices = copy.deepcopy(self.canvas_slices)
        show.normalise()


def _spin(lo: int, hi: int, value: int, suffix: str = "") -> QSpinBox:
    s = QSpinBox()
    s.setRange(lo, hi)
    s.setValue(value)
    s.setSuffix(suffix)
    s.setKeyboardTracking(False)
    return s


def _dspin(lo: float, hi: float, value: float, step: float = 0.01, decimals: int = 3) -> QDoubleSpinBox:
    s = QDoubleSpinBox()
    s.setRange(lo, hi)
    s.setDecimals(decimals)
    s.setSingleStep(step)
    s.setValue(value)
    s.setKeyboardTracking(False)
    return s


class OutputManagerDialog(QDialog):
    applied = Signal()  # settings were written to the show

    def __init__(self, show: Show, audio_devices: list[tuple[str, str]] | None = None,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Configure Outputs")
        self.resize(860, 600)
        self.show_doc = show
        self.s = RoutingSettings.from_show(show)
        self.audio_devices = audio_devices or []
        self._loading = False

        tabs = QTabWidget()
        tabs.addTab(self._build_general(), "Instance && Mode")
        tabs.addTab(self._build_outputs(), "Outputs")
        tabs.addTab(self._build_groups(), "Playback Groups")
        tabs.addTab(self._build_canvas(), "Canvas / Mosaic")
        self.tabs = tabs

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Apply
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.Apply).clicked.connect(self.apply)
        lay = QVBoxLayout(self)
        lay.addWidget(tabs, 1)
        lay.addWidget(buttons)
        self._refresh_all()

    # ------------------------------------------------------------- general
    def _build_general(self) -> QWidget:
        w = QWidget()
        form = QFormLayout(w)
        self.instance_edit = QLineEdit(self.s.instance_name)
        self.instance_edit.setPlaceholderText("CuePlayback")
        self.instance_edit.textChanged.connect(self._on_instance)
        self.slug_label = QLabel()
        self.slug_label.setObjectName("muted")
        self.mode_combo = QComboBox()
        for m in GroupMode:
            self.mode_combo.addItem(m.label, m.value)
        self.mode_combo.setCurrentIndex(self.mode_combo.findData(self.s.group_mode.value))
        self.mode_combo.currentIndexChanged.connect(self._on_mode)
        self.mode_help = QLabel()
        self.mode_help.setWordWrap(True)
        self.mode_help.setObjectName("muted")
        self.composite_combo = QComboBox()
        self.composite_combo.currentIndexChanged.connect(self._on_composite_output)
        form.addRow("Instance name", self.instance_edit)
        form.addRow("Network / API id", self.slug_label)
        form.addRow("Playback group mode", self.mode_combo)
        form.addRow("", self.mode_help)
        form.addRow("Composite output", self.composite_combo)
        note = QLabel("The instance name is shown in the window titles and saved in the show. "
                      "The id is reserved for remote control / network identification.")
        note.setWordWrap(True)
        note.setObjectName("muted")
        form.addRow("", note)
        return w

    def _on_instance(self, text: str) -> None:
        self.s.instance_name = text.strip() or "CuePlayback"
        tmp = Show(instance_name=self.s.instance_name)
        self.slug_label.setText(tmp.instance_slug)

    def _on_mode(self) -> None:
        if self._loading:
            return
        self.s.group_mode = GroupMode(self.mode_combo.currentData())
        self._refresh_general()
        self._refresh_group_form()

    def _on_composite_output(self) -> None:
        if not self._loading:
            self.s.composite_output = self.composite_combo.currentData()

    def _refresh_general(self) -> None:
        self._loading = True
        self.mode_help.setText(MODE_HELP[self.s.group_mode])
        self.slug_label.setText(Show(instance_name=self.s.instance_name).instance_slug)
        self.composite_combo.clear()
        for o in self.s.outputs:
            self.composite_combo.addItem(o.name, None if o is self.s.outputs[0] else o.id)
        idx = self.composite_combo.findData(self.s.composite_output) if self.s.composite_output else 0
        self.composite_combo.setCurrentIndex(max(0, idx))
        self.composite_combo.setEnabled(self.s.group_mode is GroupMode.COMPOSITE)
        self._loading = False

    # ------------------------------------------------------------- outputs
    def _build_outputs(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        self.out_table = QTableWidget(0, 3)
        self.out_table.setHorizontalHeaderLabels(["Output name", "Display", "Test card"])
        hdr = self.out_table.horizontalHeader()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.out_table.verticalHeader().setVisible(False)
        self.out_table.itemChanged.connect(self._on_output_name)
        row = QHBoxLayout()
        self.add_out_btn = QPushButton("＋ Add Output")
        self.add_out_btn.clicked.connect(self._add_output)
        self.rm_out_btn = QPushButton("Remove Output")
        self.rm_out_btn.clicked.connect(self._remove_output)
        row.addWidget(self.add_out_btn)
        row.addWidget(self.rm_out_btn)
        row.addStretch(1)
        hint = QLabel("Each output is its own borderless window. \"Windowed\" = floating preview window "
                      "(test mode); choose a display to go fullscreen on it.")
        hint.setWordWrap(True)
        hint.setObjectName("muted")
        lay.addWidget(self.out_table, 1)
        lay.addLayout(row)
        lay.addWidget(hint)
        return w

    def _refresh_outputs(self) -> None:
        self._loading = True
        t = self.out_table
        t.setRowCount(len(self.s.outputs))
        screens = QGuiApplication.screens()
        for r, o in enumerate(self.s.outputs):
            item = QTableWidgetItem(o.name)
            item.setData(Qt.ItemDataRole.UserRole, o.id)
            t.setItem(r, 0, item)
            combo = QComboBox()
            combo.addItem("Windowed (floating preview)", None)
            for i, sc in enumerate(screens, start=1):
                g = sc.geometry()
                combo.addItem(f"Display {i}: {sc.name()} — {g.width()}×{g.height()}", sc.name())
            if o.screen_name and combo.findData(o.screen_name) < 0:
                combo.addItem(f"{o.screen_name} (not connected)", o.screen_name)
            combo.setCurrentIndex(max(0, combo.findData(o.screen_name)) if o.screen_name else 0)
            combo.currentIndexChanged.connect(lambda _i, c=combo, out=o: setattr(out, "screen_name", c.currentData()))
            t.setCellWidget(r, 1, combo)
            chk = QCheckBox()
            chk.setChecked(o.test_card)
            chk.toggled.connect(lambda on, out=o: setattr(out, "test_card", on))
            holder = QWidget()
            hl = QHBoxLayout(holder)
            hl.setContentsMargins(8, 0, 0, 0)
            hl.addWidget(chk)
            t.setCellWidget(r, 2, holder)
        self.add_out_btn.setEnabled(len(self.s.outputs) < MAX_OUTPUTS)
        self._loading = False

    def _on_output_name(self, item: QTableWidgetItem) -> None:
        if self._loading or item.column() != 0:
            return
        out = next((o for o in self.s.outputs if o.id == item.data(Qt.ItemDataRole.UserRole)), None)
        if out is not None:
            out.name = item.text().strip() or out.name
            self._refresh_general()
            self._refresh_group_form()
            self._refresh_slices()

    def _tmp_show(self) -> Show:
        tmp = Show()
        self.s.apply_to(tmp)
        return tmp

    def _add_output(self) -> None:
        tmp = self._tmp_show()
        if tmp.add_output() is not None:
            self.s.outputs = tmp.outputs
            self._refresh_all()

    def _remove_output(self) -> None:
        r = self.out_table.currentRow()
        if r <= 0:
            return  # the main output cannot be removed
        tmp = self._tmp_show()
        tmp.remove_output(self.s.outputs[r].id)
        self.s = RoutingSettings.from_show(tmp)  # groups / slices pointing at it are repaired
        self._refresh_all()

    # -------------------------------------------------------------- groups
    def _build_groups(self) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        left = QVBoxLayout()
        self.group_list = QListWidget()
        self.group_list.setMaximumWidth(220)
        self.group_list.currentRowChanged.connect(lambda _r: self._refresh_group_form())
        self.add_group_btn = QPushButton("＋ Add Group")
        self.add_group_btn.clicked.connect(self._add_group)
        self.rm_group_btn = QPushButton("Remove Group")
        self.rm_group_btn.clicked.connect(self._remove_group)
        left.addWidget(self.group_list, 1)
        left.addWidget(self.add_group_btn)
        left.addWidget(self.rm_group_btn)
        lay.addLayout(left)

        form_w = QWidget()
        f = self.group_form = QFormLayout(form_w)
        self.g_name = QLineEdit()
        self.g_color = QPushButton()
        self.g_color.clicked.connect(self._pick_color)
        self.g_opacity = _dspin(0, 100, 100, 5, 0)
        self.g_opacity.setSuffix(" %")
        self.g_blend = QComboBox()
        for b in BlendMode:
            self.g_blend.addItem(b.value.capitalize(), b.value)
        self.g_z = _spin(0, 99, 0)
        self.g_z.setSpecialValueText("Auto (group number)")
        self.g_output = QComboBox()
        self.g_rect = [_dspin(-2, 2, 0), _dspin(-2, 2, 0), _dspin(0.001, 4, 1), _dspin(0.001, 4, 1)]
        self.g_canvas_full = QCheckBox("Whole canvas")
        self.g_canvas = [_spin(-32768, 32768, 0), _spin(-32768, 32768, 0), _spin(1, 32768, 1920), _spin(1, 32768, 1080)]
        self.g_crop = [_dspin(0, 45, 0, 1, 1) for _ in range(4)]
        for c in self.g_crop:
            c.setSuffix(" %")
        self.g_audio = QComboBox()

        def row(*ws, labels=None) -> QWidget:
            box = QWidget()
            hl = QHBoxLayout(box)
            hl.setContentsMargins(0, 0, 0, 0)
            for i, x in enumerate(ws):
                if labels:
                    hl.addWidget(QLabel(labels[i]))
                hl.addWidget(x)
            return box

        self._rect_row = row(*self.g_rect, labels=["X", "Y", "W", "H"])
        self._canvas_row = row(self.g_canvas_full, *self.g_canvas, labels=["", "X", "Y", "W", "H"])
        self._crop_row = row(*self.g_crop, labels=["L", "T", "R", "B"])
        f.addRow("Name", self.g_name)
        f.addRow("Colour", self.g_color)
        f.addRow("Opacity", self.g_opacity)
        f.addRow("Blend mode", self.g_blend)
        f.addRow("Z-order", self.g_z)
        f.addRow("Output (Multi-Out)", self.g_output)
        f.addRow("Position / scale", self._rect_row)
        f.addRow("Canvas placement (px)", self._canvas_row)
        f.addRow("Source crop", self._crop_row)
        f.addRow("Audio device", self.g_audio)
        self.group_hint = QLabel()
        self.group_hint.setWordWrap(True)
        self.group_hint.setObjectName("muted")
        f.addRow("", self.group_hint)
        lay.addWidget(form_w, 1)

        self.g_name.editingFinished.connect(self._store_group)
        for wdg in (self.g_opacity, self.g_z, *self.g_rect, *self.g_canvas, *self.g_crop):
            wdg.valueChanged.connect(self._store_group)
        for wdg in (self.g_blend, self.g_output, self.g_audio):
            wdg.currentIndexChanged.connect(self._store_group)
        self.g_canvas_full.toggled.connect(self._store_group)
        return w

    def _group(self) -> PlaybackGroup | None:
        r = self.group_list.currentRow()
        return self.s.groups[r] if 0 <= r < len(self.s.groups) else None

    def _refresh_groups(self) -> None:
        current = self.group_list.currentRow()
        self.group_list.blockSignals(True)
        self.group_list.clear()
        for g in self.s.groups:
            item = QListWidgetItem(f"G{g.id}  {g.name}")
            item.setForeground(QColor(g.color))
            self.group_list.addItem(item)
        self.group_list.setCurrentRow(min(max(0, current), len(self.s.groups) - 1))
        self.group_list.blockSignals(False)
        self.add_group_btn.setEnabled(len(self.s.groups) < MAX_GROUPS)
        self._refresh_group_form()

    def _refresh_group_form(self) -> None:
        g = self._group()
        if g is None:
            return
        self._loading = True
        mode = self.s.group_mode
        self.g_name.setText(g.name)
        self.g_color.setText(g.color)
        self.g_color.setStyleSheet(f"background: {g.color}; color: {'#000' if QColor(g.color).lightnessF() > .55 else '#fff'};")
        self.g_opacity.setValue(g.opacity * 100)
        self.g_blend.setCurrentIndex(self.g_blend.findData(g.blend.value))
        self.g_z.setValue(g.z)
        self.g_output.clear()
        for o in self.s.outputs:
            self.g_output.addItem(o.name, None if o is self.s.outputs[0] else o.id)
        self.g_output.setCurrentIndex(max(0, self.g_output.findData(g.output_id)) if g.output_id else 0)
        for spin, v in zip(self.g_rect, g.rect.to_list()):
            spin.setValue(v)
        cr = g.canvas_rect
        self.g_canvas_full.setChecked(cr is None)
        for spin, v in zip(self.g_canvas, (cr or PixelRect(0, 0, self.s.canvas_width, self.s.canvas_height)).to_list()):
            spin.setValue(v)
            spin.setEnabled(cr is not None)
        for spin, v in zip(self.g_crop, g.crop.to_list()):
            spin.setValue(v * 100)
        self.g_audio.clear()
        self.g_audio.addItem("System default", None)
        for name, desc in self.audio_devices:
            if name != "auto":
                self.g_audio.addItem(desc, name)
        if g.audio_device and self.g_audio.findData(g.audio_device) < 0:
            self.g_audio.addItem(f"{g.audio_device} (not found)", g.audio_device)
        self.g_audio.setCurrentIndex(max(0, self.g_audio.findData(g.audio_device)) if g.audio_device else 0)
        self.group_form.setRowVisible(self.g_output, mode is GroupMode.MULTI_OUT)
        self.group_form.setRowVisible(self._rect_row, mode is GroupMode.COMPOSITE)
        self.group_form.setRowVisible(self._canvas_row, mode is GroupMode.CANVAS)
        self.group_form.setRowVisible(self.g_blend, mode is not GroupMode.MULTI_OUT)
        self.group_form.setRowVisible(self.g_z, mode is not GroupMode.MULTI_OUT)
        self.group_hint.setText({
            GroupMode.COMPOSITE: "Position / scale are fractions of the composite output (0,0 = top-left; "
                                 "W/H 1 = full size). Higher Z draws on top.",
            GroupMode.CANVAS: "Pixels on the canvas. The canvas slices (next tab) decide which part each output shows.",
            GroupMode.MULTI_OUT: "The group plays full-frame on this output. Cues can still override their output.",
        }[mode])
        self._loading = False

    def _store_group(self, *_args) -> None:
        g = self._group()
        if self._loading or g is None:
            return
        g.name = self.g_name.text() or f"Group {g.id}"
        g.opacity = self.g_opacity.value() / 100
        g.blend = BlendMode(self.g_blend.currentData())
        g.z = self.g_z.value()
        g.output_id = self.g_output.currentData()
        g.rect = type(g.rect)(*(s.value() for s in self.g_rect))
        if self.g_canvas_full.isChecked():
            g.canvas_rect = None
        else:
            g.canvas_rect = PixelRect(*(s.value() for s in self.g_canvas))
        for spin in self.g_canvas:
            spin.setEnabled(not self.g_canvas_full.isChecked())
        g.crop = type(g.crop)(*(s.value() / 100 for s in self.g_crop))
        g.audio_device = self.g_audio.currentData()
        item = self.group_list.currentItem()
        if item is not None:
            item.setText(f"G{g.id}  {g.name}")

    def _pick_color(self) -> None:
        g = self._group()
        if g is None:
            return
        c = QColorDialog.getColor(QColor(g.color), self, f"Colour for {g.name}")
        if c.isValid():
            g.color = c.name()
            self._refresh_groups()

    def _add_group(self) -> None:
        tmp = self._tmp_show()
        g = tmp.add_group()
        if g is not None:
            self.s.groups = tmp.groups
            self._refresh_groups()
            self.group_list.setCurrentRow(self.s.groups.index(next(x for x in self.s.groups if x.id == g.id)))

    def _remove_group(self) -> None:
        g = self._group()
        if g is None or g.id == 1:
            return
        self.s.groups = [x for x in self.s.groups if x.id != g.id]
        self._refresh_groups()

    # -------------------------------------------------------------- canvas
    def _build_canvas(self) -> QWidget:
        w = QWidget()
        lay = QVBoxLayout(w)
        size = QGroupBox("Canvas size")
        sl = QHBoxLayout(size)
        self.canvas_w = _spin(16, 32768, self.s.canvas_width, " px")
        self.canvas_h = _spin(16, 32768, self.s.canvas_height, " px")
        self.canvas_w.valueChanged.connect(self._on_canvas_size)
        self.canvas_h.valueChanged.connect(self._on_canvas_size)
        sl.addWidget(QLabel("Width"))
        sl.addWidget(self.canvas_w)
        sl.addWidget(QLabel("Height"))
        sl.addWidget(self.canvas_h)
        sl.addStretch(1)
        lay.addWidget(size)
        self.slice_table = QTableWidget(0, 5)
        self.slice_table.setHorizontalHeaderLabels(["Output", "X", "Y", "Width", "Height"])
        self.slice_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.slice_table.verticalHeader().setVisible(False)
        lay.addWidget(QLabel("Slices — the canvas region each output shows full-frame "
                             "(no slices = whole canvas on the main output):"))
        lay.addWidget(self.slice_table, 1)
        row = QHBoxLayout()
        auto = QPushButton("Auto-split Across Outputs")
        auto.setToolTip("Divide the canvas into equal vertical strips, one per output, left to right")
        auto.clicked.connect(self._auto_split)
        add = QPushButton("＋ Add Slice")
        add.clicked.connect(self._add_slice)
        rm = QPushButton("Remove Slice")
        rm.clicked.connect(self._remove_slice)
        for b in (auto, add, rm):
            row.addWidget(b)
        row.addStretch(1)
        lay.addLayout(row)
        return w

    def _on_canvas_size(self) -> None:
        if not self._loading:
            self.s.canvas_width, self.s.canvas_height = self.canvas_w.value(), self.canvas_h.value()

    def _refresh_slices(self) -> None:
        self._loading = True
        self.canvas_w.setValue(self.s.canvas_width)
        self.canvas_h.setValue(self.s.canvas_height)
        t = self.slice_table
        t.setRowCount(len(self.s.canvas_slices))
        for r, sl in enumerate(self.s.canvas_slices):
            combo = QComboBox()
            for o in self.s.outputs:
                combo.addItem(o.name, o.id)
            combo.setCurrentIndex(max(0, combo.findData(sl.output_id)))
            combo.currentIndexChanged.connect(lambda _i, c=combo, s=sl: setattr(s, "output_id", c.currentData()))
            t.setCellWidget(r, 0, combo)
            for c, attr in enumerate(("x", "y", "w", "h"), start=1):
                spin = _spin(-32768 if attr in "xy" else 1, 32768, getattr(sl.rect, attr))
                spin.valueChanged.connect(lambda v, s=sl, a=attr: setattr(s.rect, a, v))
                t.setCellWidget(r, c, spin)
        self._loading = False

    def _auto_split(self) -> None:
        tmp = self._tmp_show()
        auto_slices(tmp)
        self.s.canvas_slices = tmp.canvas_slices
        self._refresh_slices()

    def _add_slice(self) -> None:
        self.s.canvas_slices.append(CanvasSlice(self.s.outputs[0].id,
                                                PixelRect(0, 0, self.s.canvas_width, self.s.canvas_height)))
        self._refresh_slices()

    def _remove_slice(self) -> None:
        r = self.slice_table.currentRow()
        if 0 <= r < len(self.s.canvas_slices):
            del self.s.canvas_slices[r]
            self._refresh_slices()

    # --------------------------------------------------------------- apply
    def _refresh_all(self) -> None:
        self._refresh_general()
        self._refresh_outputs()
        self._refresh_groups()
        self._refresh_slices()

    def apply(self) -> None:
        self.s.apply_to(self.show_doc)
        self.s = RoutingSettings.from_show(self.show_doc)  # keep editing a fresh copy
        self._refresh_all()
        self.applied.emit()

    def accept(self) -> None:
        self.apply()
        super().accept()
