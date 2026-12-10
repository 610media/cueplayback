"""Sequential cue list: table model + drag-and-drop view.

* Drop media files (from Explorer / Finder) anywhere in the list to insert cues.
* Drag rows to re-order them.
* The standby cue (next GO) is marked with ▶ and a yellow row; live cues are green.
"""

from __future__ import annotations

import json
from enum import IntEnum

from PySide6.QtCore import (
    QAbstractTableModel,
    QByteArray,
    QItemSelection,
    QItemSelectionModel,
    QMimeData,
    QModelIndex,
    QPoint,
    Qt,
    Signal,
)
from PySide6.QtGui import QBrush, QColor, QDragEnterEvent, QDragMoveEvent, QDropEvent, QFont, QKeyEvent
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTableView, QWidget

from cueplayback.core.cue_model import Cue, CueList, CueState
from cueplayback.ui import styles

INTERNAL_MIME = "application/x-cueplayback-cue-rows"


class Col(IntEnum):
    NUM = 0
    NAME = 1
    TYPE = 2
    DURATION = 3
    TRIM = 4
    TRANSITION = 5
    FOLLOW = 6


HEADERS = ["#", "Name", "Type", "Duration", "In/Out Trim", "Transition", "Follow Action"]

_LIVE_BG = QColor("#12361f")
_LOADING_BG = QColor("#16304d")
_STANDBY_BG = QColor("#33300c")
_MISSING_FG = QColor("#f87171")
_STANDBY_FG = QColor(styles.STANDBY)
_LIVE_FG = QColor(styles.LIVE)


class CueTableModel(QAbstractTableModel):
    def __init__(self, cues: CueList, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cues = cues
        self._mono = QFont(styles.MONO_FONT)
        self._mono.setStyleHint(QFont.StyleHint.Monospace)
        self._bold = QFont()
        self._bold.setBold(True)

    # ---- data source ------------------------------------------------------ #
    @property
    def cue_list(self) -> CueList:
        return self._cues

    def set_cue_list(self, cues: CueList) -> None:
        self.beginResetModel()
        self._cues = cues
        self.endResetModel()

    def cue_at(self, row: int) -> Cue | None:
        return self._cues[row] if 0 <= row < len(self._cues) else None

    def refresh_all(self) -> None:
        if len(self._cues):
            self.dataChanged.emit(
                self.index(0, 0), self.index(len(self._cues) - 1, len(HEADERS) - 1)
            )

    def refresh_cue(self, cue_id: str) -> None:
        row = self._cues.index_of(cue_id)
        if row >= 0:
            self.dataChanged.emit(self.index(row, 0), self.index(row, len(HEADERS) - 1))

    def insert_cues(self, row: int, cues: list[Cue]) -> list[int]:
        row = max(0, min(row, len(self._cues)))
        if not cues:
            return []
        self.beginInsertRows(QModelIndex(), row, row + len(cues) - 1)
        for offset, cue in enumerate(cues):
            self._cues.insert(row + offset, cue)
        self.endInsertRows()
        return list(range(row, row + len(cues)))

    def remove_rows(self, rows: list[int]) -> list[Cue]:
        removed = []
        for row in sorted(set(rows), reverse=True):
            cue = self.cue_at(row)
            if cue is None:
                continue
            self.beginRemoveRows(QModelIndex(), row, row)
            removed.append(self._cues.remove(cue.id))
            self.endRemoveRows()
        return removed

    def move_rows(self, rows: list[int], to_row: int) -> list[int]:
        self.layoutAboutToBeChanged.emit()
        new_rows = self._cues.move(rows, to_row)
        self.layoutChanged.emit()
        return new_rows

    # ---- Qt model API ----------------------------------------------------- #
    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(self._cues)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: B008
        return 0 if parent.isValid() else len(HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return HEADERS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        cue = self.cue_at(index.row()) if index.isValid() else None
        if cue is None:
            return None
        col = index.column()
        is_standby = index.row() == self._cues.standby_index
        is_live = cue.state in (CueState.PLAYING, CueState.PAUSED, CueState.FADING_OUT)
        is_loading = cue.state is CueState.LOADING

        if role == Qt.ItemDataRole.DisplayRole:
            if col == Col.NUM:
                return f"▶ {index.row() + 1}" if is_standby else str(index.row() + 1)
            if col == Col.NAME:
                return f"⚠ {cue.name}" if cue.media_missing else cue.name
            if col == Col.TYPE:
                return cue.cue_type.label
            if col == Col.DURATION:
                return cue.duration_label()
            if col == Col.TRIM:
                return cue.trim_label()
            if col == Col.TRANSITION:
                return cue.transition.label()
            if col == Col.FOLLOW:
                return cue.follow_action.label
        elif role == Qt.ItemDataRole.BackgroundRole:
            if is_live:
                return QBrush(_LIVE_BG)
            if is_loading:
                return QBrush(_LOADING_BG)
            if is_standby:
                return QBrush(_STANDBY_BG)
        elif role == Qt.ItemDataRole.ForegroundRole:
            if col == Col.NAME and cue.media_missing:
                return QBrush(_MISSING_FG)
            if col == Col.NUM and is_standby:
                return QBrush(_STANDBY_FG)
            if col == Col.NUM and is_live:
                return QBrush(_LIVE_FG)
        elif role == Qt.ItemDataRole.FontRole:
            if col in (Col.DURATION, Col.TRIM):
                return self._mono
            if is_standby or is_live:
                return self._bold
        elif role == Qt.ItemDataRole.TextAlignmentRole:
            if col in (Col.NUM, Col.TYPE, Col.FOLLOW):
                return int(Qt.AlignmentFlag.AlignCenter)
            if col == Col.DURATION:
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        elif role == Qt.ItemDataRole.ToolTipRole:
            if cue.media_path:
                tip = cue.media_path
                if cue.media_missing:
                    tip = f"MISSING MEDIA: {tip}"
                return f"{tip}\n{cue.media.summary()}"
            return cue.cue_type.label
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        base = Qt.ItemFlag.ItemIsDropEnabled
        if index.isValid():
            base |= Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled
        return base

    def supportedDropActions(self) -> Qt.DropAction:
        return Qt.DropAction.MoveAction | Qt.DropAction.CopyAction

    def supportedDragActions(self) -> Qt.DropAction:
        return Qt.DropAction.MoveAction

    def mimeTypes(self) -> list[str]:
        return [INTERNAL_MIME, "text/uri-list"]

    def mimeData(self, indexes: list[QModelIndex]) -> QMimeData:
        rows = sorted({i.row() for i in indexes if i.isValid()})
        mime = QMimeData()
        mime.setData(INTERNAL_MIME, QByteArray(json.dumps(rows).encode("utf-8")))
        return mime

    def canDropMimeData(self, data, action, row, column, parent) -> bool:  # noqa: N802
        return data.hasFormat(INTERNAL_MIME) or data.hasUrls()

    def dropMimeData(self, data, action, row, column, parent) -> bool:  # noqa: N802
        return False  # drops are handled by CueTableView.dropEvent


class CueTableView(QTableView):
    filesDropped = Signal(list, int)  # local paths, insert row
    rowsMoved = Signal(list)  # new row indices of the moved cues
    deleteRequested = Signal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setDragEnabled(True)
        self.setAcceptDrops(True)
        self.viewport().setAcceptDrops(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setDragDropOverwriteMode(False)
        self.setDropIndicatorShown(True)
        self.setAlternatingRowColors(True)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(32)
        self.horizontalHeader().setHighlightSections(False)
        self.horizontalHeader().setStretchLastSection(False)

    def setModel(self, model) -> None:  # noqa: N802
        super().setModel(model)
        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(Col.NAME, QHeaderView.ResizeMode.Stretch)
        widths = {Col.NUM: 56, Col.TYPE: 78, Col.DURATION: 110, Col.TRIM: 210,
                  Col.TRANSITION: 170, Col.FOLLOW: 120}
        for col, width in widths.items():
            self.setColumnWidth(col, width)

    # ---- drag & drop ------------------------------------------------------ #
    def _is_ours(self, event) -> bool:
        md = event.mimeData()
        return (event.source() is self and md.hasFormat(INTERNAL_MIME)) or md.hasUrls()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if not self._is_ours(event):
            event.ignore()
            return
        super().dragEnterEvent(event)
        if event.source() is self:
            event.accept()
        else:
            event.acceptProposedAction()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if not self._is_ours(event):
            event.ignore()
            return
        super().dragMoveEvent(event)  # drop indicator + autoscroll
        if event.source() is self:
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
        else:
            event.acceptProposedAction()

    def _drop_row(self, pos: QPoint) -> int:
        index = self.indexAt(pos)
        model = self.model()
        if not index.isValid():
            return model.rowCount() if model else 0
        rect = self.visualRect(index)
        return index.row() + 1 if pos.y() > rect.center().y() else index.row()

    def dropEvent(self, event: QDropEvent) -> None:
        model = self.model()
        md = event.mimeData()
        row = self._drop_row(event.position().toPoint())
        handled = False
        if event.source() is self and md.hasFormat(INTERNAL_MIME) and isinstance(model, CueTableModel):
            try:
                rows = json.loads(bytes(md.data(INTERNAL_MIME)).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                rows = []
            new_rows = model.move_rows([int(r) for r in rows], row)
            if new_rows:
                self.rowsMoved.emit(new_rows)
            # Report "copy" so Qt does not delete the source rows after a move.
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            handled = True
        elif md.hasUrls():
            paths = [u.toLocalFile() for u in md.urls() if u.isLocalFile()]
            if paths:
                self.filesDropped.emit(paths, row)
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            handled = True
        if not handled:
            event.ignore()
        self.stopAutoScroll()
        self.setState(QAbstractItemView.State.NoState)
        self.viewport().update()

    # ---- keyboard --------------------------------------------------------- #
    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.deleteRequested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def selected_rows(self) -> list[int]:
        sel = self.selectionModel()
        if sel is None:
            return []
        return sorted({i.row() for i in sel.selectedRows()})

    def select_rows(self, rows: list[int]) -> None:
        sel = self.selectionModel()
        model = self.model()
        if sel is None or model is None:
            return
        sel.clearSelection()
        selection = QItemSelection()
        for r in rows:
            selection.select(model.index(r, 0), model.index(r, model.columnCount() - 1))
        sel.select(selection, QItemSelectionModel.SelectionFlag.ClearAndSelect)
        if rows:
            sel.setCurrentIndex(model.index(rows[0], 0), QItemSelectionModel.SelectionFlag.NoUpdate)
            self.scrollTo(model.index(rows[0], 0))
