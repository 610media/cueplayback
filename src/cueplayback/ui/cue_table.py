"""Sequential cue list: table model + drag-and-drop view.

* Drop media files (from Explorer / Finder) anywhere in the list to insert cues.
* Drag rows to re-order them.
* The standby cue (next GO) is marked with ▶ and a yellow row; live cues are green.
* Separator rows span the table as section headers and are skipped in playback.
* Thumbnails load lazily (only for painted rows) on a background pool.
* The Group column shows each cue's playback group as a coloured pill
  (``→`` marks a per-cue output override, ⛓ in Follow = fires with the next cue).
"""

from __future__ import annotations

import json
from enum import IntEnum
from typing import Callable

from PySide6.QtCore import (
    QAbstractTableModel,
    QByteArray,
    QItemSelection,
    QItemSelectionModel,
    QMimeData,
    QModelIndex,
    QPoint,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import QBrush, QColor, QDragEnterEvent, QDragMoveEvent, QDropEvent, QFont, QKeyEvent, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QWidget,
)

from cueplayback.core.cue_model import Cue, CueList, CueState, CueType, PlaybackGroup
from cueplayback.ui import styles
from cueplayback.ui.thumbnails import SMALL_SIZE, ThumbnailManager

INTERNAL_MIME = "application/x-cueplayback-cue-rows"


def local_paths(md: QMimeData | None) -> list[str]:
    """Local file/folder paths carried by a drag (Explorer, Finder, desktop...)."""
    if md is None or not md.hasUrls():
        return []
    return [u.toLocalFile() for u in md.urls() if u.isLocalFile() and u.toLocalFile()]


def has_local_files(md: QMimeData | None) -> bool:
    return bool(local_paths(md))


def external_drop_action(event) -> Qt.DropAction:
    """The action to report for a file drop from another app.

    Never MOVE: Explorer deletes the source files after a "move" drop. Explorer
    offers Copy|Move|Link (Shift proposes Move); some sources (search results,
    shortcuts, cloud placeholders) offer only Link, which is fine since we only
    read the path.
    """
    possible = event.possibleActions()
    if possible & Qt.DropAction.CopyAction:
        return Qt.DropAction.CopyAction
    if possible & Qt.DropAction.LinkAction:
        return Qt.DropAction.LinkAction
    return Qt.DropAction.CopyAction


class Col(IntEnum):
    NUM = 0
    GROUP = 1
    THUMB = 2
    NAME = 3
    TYPE = 4
    DURATION = 5
    TRIM = 6
    TRANSITION = 7
    FOLLOW = 8


HEADERS = ["#", "Grp", "", "Name", "Type", "Duration", "In/Out Trim", "Transition (In | Out)", "Follow Action"]
GROUP_ROLE = Qt.ItemDataRole.UserRole + 1  # (label, colour hex, tooltip) for the pill delegate

_LIVE_BG = QColor("#12361f")
_LOADING_BG = QColor("#16304d")
_STANDBY_BG = QColor("#33300c")
_SEPARATOR_BG = QColor("#2a2418")
_MISSING_FG = QColor("#f87171")
_STANDBY_FG = QColor(styles.STANDBY)
_LIVE_FG = QColor(styles.LIVE)
_SEPARATOR_FG = QColor(styles.WARN)
_TYPE_GLYPH = {CueType.AUDIO: "♪", CueType.BLACKOUT: "■", CueType.PAUSE: "❚❚"}


class CueTableModel(QAbstractTableModel):
    def __init__(self, cues: CueList, thumbs: ThumbnailManager | None = None, parent: QWidget | None = None,
                 group_lookup: Callable[[int], PlaybackGroup] | None = None,
                 output_name: Callable[[str], str | None] | None = None) -> None:
        super().__init__(parent)
        self._cues = cues
        self._thumbs = thumbs
        self.group_lookup = group_lookup
        self.output_name = output_name or (lambda _oid: None)
        self._numbers: dict[str, int] = {}
        self._mono = QFont(styles.MONO_FONT)
        self._mono.setStyleHint(QFont.StyleHint.Monospace)
        self._bold = QFont()
        self._bold.setBold(True)
        self._sep_font = QFont()
        self._sep_font.setBold(True)
        self._sep_font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 2)
        if thumbs is not None:
            thumbs.thumbnailReady.connect(self._on_thumb)
        self._renumber()

    # ---- data source ------------------------------------------------------ #
    @property
    def cue_list(self) -> CueList:
        return self._cues

    def _renumber(self) -> None:
        self._numbers.clear()
        n = 0
        for cue in self._cues:
            if cue.is_playable:
                n += 1
                self._numbers[cue.id] = n

    def number_of(self, cue: Cue) -> int | None:
        return self._numbers.get(cue.id)

    def set_cue_list(self, cues: CueList) -> None:
        self.beginResetModel()
        self._cues = cues
        self._renumber()
        self.endResetModel()

    def cue_at(self, row: int) -> Cue | None:
        return self._cues[row] if 0 <= row < len(self._cues) else None

    def refresh_all(self) -> None:
        self._renumber()
        if len(self._cues):
            self.dataChanged.emit(
                self.index(0, 0), self.index(len(self._cues) - 1, len(HEADERS) - 1)
            )

    def refresh_cue(self, cue_id: str) -> None:
        row = self._cues.index_of(cue_id)
        if row >= 0:
            self.dataChanged.emit(self.index(row, 0), self.index(row, len(HEADERS) - 1))

    def _on_thumb(self, cue_id: str) -> None:
        row = self._cues.index_of(cue_id)
        if row >= 0:
            idx = self.index(row, Col.THUMB)
            self.dataChanged.emit(idx, idx, [Qt.ItemDataRole.DecorationRole])

    def insert_cues(self, row: int, cues: list[Cue]) -> list[int]:
        row = max(0, min(row, len(self._cues)))
        if not cues:
            return []
        self.beginInsertRows(QModelIndex(), row, row + len(cues) - 1)
        for offset, cue in enumerate(cues):
            self._cues.insert(row + offset, cue)
        self._renumber()
        self.endInsertRows()
        self.refresh_all()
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
        self.refresh_all()
        return removed

    def move_rows(self, rows: list[int], to_row: int) -> list[int]:
        self.layoutAboutToBeChanged.emit()
        new_rows = self._cues.move(rows, to_row)
        self._renumber()
        self.layoutChanged.emit()
        return new_rows

    # ---- Qt model API ----------------------------------------------------- #
    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: B008, N802
        return 0 if parent.isValid() else len(self._cues)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:  # noqa: B008, N802
        return 0 if parent.isValid() else len(HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int = Qt.ItemDataRole.DisplayRole):  # noqa: N802
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return HEADERS[section]
        return None

    def _separator_data(self, cue: Cue, col: int, role: int):
        if role == Qt.ItemDataRole.DisplayRole and col == Col.NUM:
            return f"———   {cue.name.upper()}   ———"
        if role == Qt.ItemDataRole.BackgroundRole:
            return QBrush(_SEPARATOR_BG)
        if role == Qt.ItemDataRole.ForegroundRole:
            return QBrush(_SEPARATOR_FG)
        if role == Qt.ItemDataRole.FontRole:
            return self._sep_font
        if role == Qt.ItemDataRole.TextAlignmentRole:
            return int(Qt.AlignmentFlag.AlignCenter)
        if role == Qt.ItemDataRole.ToolTipRole:
            return "Section separator (skipped during playback)"
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        cue = self.cue_at(index.row()) if index.isValid() else None
        if cue is None:
            return None
        col = index.column()
        if cue.cue_type is CueType.SEPARATOR:
            return self._separator_data(cue, col, role)
        is_standby = index.row() == self._cues.standby_index
        is_live = cue.state in (CueState.PLAYING, CueState.PAUSED, CueState.FADING_OUT)
        is_loading = cue.state is CueState.LOADING

        if role == Qt.ItemDataRole.DisplayRole:
            if col == Col.NUM:
                n = self._numbers.get(cue.id, 0)
                return f"▶ {n}" if is_standby else str(n)
            if col == Col.THUMB:
                if cue.thumbnail_path or cue.cue_type in (CueType.VIDEO, CueType.IMAGE):
                    return None
                return _TYPE_GLYPH.get(cue.cue_type)
            if col == Col.NAME:
                return f"⚠ {cue.name}" if cue.media_missing else cue.name
            if col == Col.TYPE:
                speed = f" {cue.speed * 100:.0f}%" if cue.speed != 1.0 and cue.cue_type.is_timed else ""
                return cue.cue_type.label + speed
            if col == Col.DURATION:
                return cue.duration_label()
            if col == Col.TRIM:
                return cue.trim_label()
            if col == Col.TRANSITION:
                return cue.transition.label()
            if col == Col.FOLLOW:
                label = cue.follow_label(self._cues)
                return f"⛓ {label}" if cue.link_next else label
            if col == Col.GROUP:
                return None  # painted by GroupPillDelegate
        elif role == Qt.ItemDataRole.DecorationRole and col == Col.THUMB and self._thumbs is not None:
            return self._thumbs.small(cue)
        elif role == GROUP_ROLE and col == Col.GROUP:
            return self.group_pill(cue)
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
            if col == Col.THUMB:
                return QBrush(QColor(styles.TEXT_MUTED))
        elif role == Qt.ItemDataRole.FontRole:
            if col in (Col.DURATION, Col.TRIM):
                return self._mono
            if is_standby or is_live:
                return self._bold
        elif role == Qt.ItemDataRole.TextAlignmentRole:
            if col in (Col.NUM, Col.THUMB, Col.TYPE, Col.FOLLOW):
                return int(Qt.AlignmentFlag.AlignCenter)
            if col == Col.DURATION:
                return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            return int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        elif role == Qt.ItemDataRole.ToolTipRole and col == Col.GROUP:
            return self.group_pill(cue)[2]
        elif role == Qt.ItemDataRole.ToolTipRole:
            if cue.media_path:
                tip = cue.media_path
                if cue.media_missing:
                    tip = f"MISSING MEDIA: {tip}"
                return f"{tip}\n{cue.media.summary()}"
            return cue.cue_type.label
        return None

    def group_pill(self, cue: Cue) -> tuple[str, str, str]:
        group = self.group_lookup(cue.group) if self.group_lookup else PlaybackGroup(cue.group)
        label = str(group.id)
        tip = f"Playback group {group.id}: {group.name}"
        if cue.output_override:
            name = self.output_name(cue.output_override) or cue.output_override
            label += " →"
            tip += f"\nOutput override: {name}"
        if cue.link_next:
            tip += "\nFires together with the next cue (linked)"
        return label, group.color, tip

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        base = Qt.ItemFlag.ItemIsDropEnabled
        if index.isValid():
            base |= Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsDragEnabled
        return base

    def supportedDropActions(self) -> Qt.DropAction:  # noqa: N802
        return Qt.DropAction.MoveAction | Qt.DropAction.CopyAction | Qt.DropAction.LinkAction

    def supportedDragActions(self) -> Qt.DropAction:  # noqa: N802
        return Qt.DropAction.MoveAction

    def mimeTypes(self) -> list[str]:  # noqa: N802
        return [INTERNAL_MIME, "text/uri-list"]

    def mimeData(self, indexes: list[QModelIndex]) -> QMimeData:  # noqa: N802
        rows = sorted({i.row() for i in indexes if i.isValid()})
        mime = QMimeData()
        mime.setData(INTERNAL_MIME, QByteArray(json.dumps(rows).encode("utf-8")))
        return mime

    def canDropMimeData(self, data, action, row, column, parent) -> bool:  # noqa: N802
        return data.hasFormat(INTERNAL_MIME) or has_local_files(data)

    def dropMimeData(self, data, action, row, column, parent) -> bool:  # noqa: N802
        return False  # drops are handled by CueTableView.dropEvent


class GroupPillDelegate(QStyledItemDelegate):
    """Rounded group-colour pill with the group number."""

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        data = index.data(GROUP_ROLE)
        if not data:
            super().paint(painter, option, index)
            return
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        opt.text = ""
        style = opt.widget.style() if opt.widget else None
        if style is not None:
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, opt, painter, opt.widget)
        label, color, _tip = data
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = option.rect.adjusted(6, 0, -6, 0)
        h = min(20, r.height() - 6)
        pill = r.adjusted(0, (r.height() - h) // 2, 0, -(r.height() - h) // 2)
        c = QColor(color)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(c)
        painter.drawRoundedRect(pill, h / 2, h / 2)
        painter.setPen(QColor("#0b0b0b") if c.lightnessF() > 0.55 else QColor("#ffffff"))
        font = painter.font()
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(pill, Qt.AlignmentFlag.AlignCenter, label)
        painter.restore()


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
        self.setIconSize(SMALL_SIZE)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setDefaultSectionSize(SMALL_SIZE.height() + 6)
        self.horizontalHeader().setHighlightSections(False)
        self.horizontalHeader().setStretchLastSection(False)
        self._pill = GroupPillDelegate(self)
        self.setItemDelegateForColumn(Col.GROUP, self._pill)

    def setModel(self, model) -> None:  # noqa: N802
        super().setModel(model)
        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(Col.NAME, QHeaderView.ResizeMode.Stretch)
        widths = {Col.NUM: 52, Col.GROUP: 52, Col.THUMB: SMALL_SIZE.width() + 10, Col.TYPE: 92, Col.DURATION: 110,
                  Col.TRIM: 200, Col.TRANSITION: 170, Col.FOLLOW: 150}
        for col, width in widths.items():
            self.setColumnWidth(col, width)
        header.setSectionResizeMode(Col.THUMB, QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(Col.GROUP, QHeaderView.ResizeMode.Fixed)
        for sig in (model.modelReset, model.rowsInserted, model.rowsRemoved, model.layoutChanged):
            sig.connect(self._update_spans)
        self._update_spans()

    def _update_spans(self, *_args) -> None:
        model = self.model()
        if not isinstance(model, CueTableModel):
            return
        self.clearSpans()
        cols = model.columnCount()
        for row in range(model.rowCount()):
            cue = model.cue_at(row)
            if cue is not None and cue.cue_type is CueType.SEPARATOR:
                self.setSpan(row, 0, 1, cols)

    # ---- drag & drop ------------------------------------------------------ #
    # Two kinds of drag are accepted and never confused:
    #   * internal: rows dragged from this view (our private mime type, source is self)
    #   * external: local files from Explorer / Finder (text/uri-list), always "add"
    # Both are decided here rather than by QAbstractItemView, whose item-flag and
    # drop-indicator rules can refuse a file drag over some rows or the empty area.
    def _is_internal(self, event) -> bool:
        return event.source() is self and event.mimeData().hasFormat(INTERNAL_MIME)

    def _is_external(self, event) -> bool:
        return event.source() is not self and has_local_files(event.mimeData())

    def _accept(self, event) -> None:
        if self._is_internal(event):
            event.setDropAction(Qt.DropAction.MoveAction)
            event.accept()
        else:
            event.setDropAction(external_drop_action(event))
            event.accept()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if not (self._is_internal(event) or self._is_external(event)):
            event.ignore()
            return
        if self._is_internal(event):
            super().dragEnterEvent(event)  # sets the dragging state for the drop indicator
        self._accept(event)

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:  # noqa: N802
        if not (self._is_internal(event) or self._is_external(event)):
            event.ignore()
            return
        super().dragMoveEvent(event)  # drop indicator line + autoscroll near the edges
        self._accept(event)  # ...but the verdict is ours: rows *and* empty space accept

    def _drop_row(self, pos: QPoint) -> int:
        index = self.indexAt(pos)
        model = self.model()
        if not index.isValid():
            return model.rowCount() if model else 0  # empty space below the rows: append
        rect = self.visualRect(index)
        return index.row() + 1 if pos.y() > rect.center().y() else index.row()

    def handle_drop(self, md: QMimeData, pos: QPoint, internal: bool) -> bool:
        """Apply a drop at viewport position ``pos``. Returns True if it was used."""
        model = self.model()
        row = self._drop_row(pos)
        if internal and md.hasFormat(INTERNAL_MIME) and isinstance(model, CueTableModel):
            try:
                rows = json.loads(bytes(md.data(INTERNAL_MIME)).decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                rows = []
            new_rows = model.move_rows([int(r) for r in rows], row)
            if new_rows:
                self.rowsMoved.emit(new_rows)
            return True
        paths = local_paths(md)
        if paths:
            self.filesDropped.emit(paths, row)
            return True
        return False

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        internal = self._is_internal(event)
        if self.handle_drop(event.mimeData(), event.position().toPoint(), internal):
            # Report "copy" (never "move") so neither Qt nor Explorer deletes the source.
            event.setDropAction(Qt.DropAction.CopyAction if internal else external_drop_action(event))
            event.accept()
        else:
            event.ignore()
        self.stopAutoScroll()
        self.setState(QAbstractItemView.State.NoState)
        self.viewport().update()

    # ---- keyboard --------------------------------------------------------- #
    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.deleteRequested.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def apply_group_filter(self, group_id: int | None) -> None:
        """Show only cues of ``group_id`` (separators stay as section context); None = all."""
        model = self.model()
        if not isinstance(model, CueTableModel):
            return
        for row in range(model.rowCount()):
            cue = model.cue_at(row)
            hide = (group_id is not None and cue is not None and cue.is_playable and cue.group != group_id)
            self.setRowHidden(row, hide)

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

    def sizeHint(self) -> QSize:  # noqa: N802
        return QSize(900, 400)
