"""Operator console strip: one tile per playback group (status + stop) and a cue filter."""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from cueplayback.core.cue_model import PlaybackGroup, format_timecode
from cueplayback.core.playback_engine import PlaybackStatus


class GroupTile(QFrame):
    stopRequested = Signal(int)

    def __init__(self, group: PlaybackGroup, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.group_id = group.id
        self.setObjectName("groupTile")
        self.setFixedHeight(46)
        self.setMinimumWidth(150)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 6, 0)
        lay.setSpacing(6)
        self.bar = QFrame()
        self.bar.setFixedWidth(6)
        lay.addWidget(self.bar)
        text = QVBoxLayout()
        text.setSpacing(0)
        text.setContentsMargins(0, 3, 0, 3)
        self.title = QLabel()
        self.title.setStyleSheet("font-weight: 600;")
        self.detail = QLabel("idle")
        self.detail.setObjectName("muted")
        text.addWidget(self.title)
        text.addWidget(self.detail)
        lay.addLayout(text, 1)
        self.stop_btn = QPushButton("■")
        self.stop_btn.setFixedSize(28, 28)
        self.stop_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.stop_btn.setToolTip("Stop this group (Out transition; press again to cut)")
        self.stop_btn.clicked.connect(lambda: self.stopRequested.emit(self.group_id))
        lay.addWidget(self.stop_btn)
        self.set_group(group)
        self.set_status(PlaybackStatus())

    def set_group(self, group: PlaybackGroup) -> None:
        self.title.setText(f"G{group.id} · {group.name}")
        self.bar.setStyleSheet(f"background: {group.color}; border-radius: 3px;")
        self._color = QColor(group.color)

    def set_status(self, st: PlaybackStatus) -> None:
        if not st.active:
            text = "idle"
        else:
            state = "LOADING" if st.loading else ("PAUSED" if st.paused else "")
            rem = "∞" if st.remaining is None else "-" + format_timecode(st.remaining)
            text = " · ".join(x for x in (st.cue_name, rem, state) if x)
        if self.detail.text() != text:
            self.detail.setText(text)
        self.stop_btn.setEnabled(st.active)
        c = self._color
        bg = f"rgba({c.red()},{c.green()},{c.blue()},0.18)" if st.active else "transparent"
        sheet = f"#groupTile {{ background: {bg}; border: 1px solid rgba(255,255,255,0.08); border-radius: 4px; }}"
        if self.styleSheet() != sheet:
            self.setStyleSheet(sheet)


class GroupStrip(QWidget):
    """Shown when the show has more than one playback group."""

    stopRequested = Signal(int)
    filterChanged = Signal(object)  # group id or None

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.tiles: dict[int, GroupTile] = {}
        lay = self._lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        self.filter = QComboBox()
        self.filter.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.filter.setToolTip("Show only the cues of one playback group")
        self.filter.currentIndexChanged.connect(lambda _i: self.filterChanged.emit(self.filter.currentData()))
        self._tiles_lay = QHBoxLayout()
        self._tiles_lay.setSpacing(6)
        lbl = QLabel("GROUPS")
        lbl.setObjectName("sectionTitle")
        lay.addWidget(lbl)
        lay.addLayout(self._tiles_lay, 1)
        lay.addWidget(QLabel("Filter:"))
        lay.addWidget(self.filter)

    def set_groups(self, groups: list[PlaybackGroup]) -> None:
        for tile in self.tiles.values():
            tile.deleteLater()
        self.tiles.clear()
        for g in groups:
            tile = GroupTile(g, self)
            tile.stopRequested.connect(self.stopRequested.emit)
            self._tiles_lay.addWidget(tile, 1)
            self.tiles[g.id] = tile
        current = self.filter.currentData()
        self.filter.blockSignals(True)
        self.filter.clear()
        self.filter.addItem("All groups", None)
        for g in groups:
            self.filter.addItem(f"G{g.id} {g.name}", g.id)
        idx = self.filter.findData(current) if current is not None else 0
        self.filter.setCurrentIndex(max(0, idx))
        self.filter.blockSignals(False)
        if idx < 0 and current is not None:
            self.filterChanged.emit(None)
        self.setVisible(len(groups) > 1)

    def set_status(self, group_id: int, st: PlaybackStatus) -> None:
        tile = self.tiles.get(group_id)
        if tile is not None:
            tile.set_status(st)
