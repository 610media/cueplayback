"""Sequential cue list: table model + drag-and-drop view, drawn as compact cue cards.

Each cue is one dense two-row card (``CueCardDelegate``): row 1 has the status bar on
the left edge, the cue number badge, the playback-group pill and the bold cue name;
row 2 has the 64x36 thumbnail, the Start (trim In) and TRT timecodes and small
badges for Loop, Auto-Continue / Goto / Link, Transition, Audio / Mute and
Subtitles. Loop, Mute and Subtitles badges are quick toggles (``badgeClicked``).
The card's data comes from ``card_data()``, a pure function that is unit tested.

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
from dataclasses import dataclass, field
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
    QPointF,
    QRect,
    QRectF,
    QSize,
    Qt,
    Signal,
)
from PySide6.QtGui import (
    QBrush,
    QColor,
    QDragEnterEvent,
    QDragMoveEvent,
    QDropEvent,
    QFont,
    QFontMetrics,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHeaderView,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableView,
    QToolTip,
    QWidget,
)

from cueplayback.core.cue_model import (
    Cue,
    CueList,
    CueState,
    CueType,
    FollowAction,
    PlaybackGroup,
    TransitionType,
    format_timecode,
)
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
CARD_ROLE = Qt.ItemDataRole.UserRole + 2  # CueCard for the card delegate
CARD_HEIGHT = 64
SEPARATOR_HEIGHT = 26
TOGGLE_BADGES = ("loop", "audio", "subs")  # badges that toggle the cue when clicked

_TRANSITION_ABBR = {
    TransitionType.CUT: "CUT", TransitionType.CROSSFADE: "XF", TransitionType.FADE: "FTB",
    TransitionType.WIPE_LEFT: "W◀", TransitionType.WIPE_RIGHT: "W▶", TransitionType.DIP_WHITE: "DTW",
}


@dataclass(frozen=True)
class Badge:
    key: str  # loop / follow / link / transition / audio / subs
    text: str
    active: bool
    tip: str
    alert: bool = False  # drawn in red (e.g. muted)


@dataclass(frozen=True)
class CueCard:
    """Everything a cue card shows: a pure binding of a Cue, testable without painting."""

    kind: str  # "cue" or "separator"
    name: str
    number: int | None = None
    status: str = "idle"  # idle / standby / loading / live / paused
    group_id: int = 1
    group_color: str = "#22c55e"
    group_label: str = "1"
    color_tag: str | None = None
    missing: bool = False
    type_label: str = ""
    glyph: str | None = None  # shown instead of a thumbnail for audio / blackout / pause
    start: str = ""
    trt: str = ""
    badges: tuple[Badge, ...] = field(default_factory=tuple)

    def badge(self, key: str) -> Badge | None:
        return next((b for b in self.badges if b.key == key), None)


def _badges(cue: Cue, cues: CueList | None) -> tuple[Badge, ...]:
    out: list[Badge] = []
    fa = cue.follow_action
    if cue.cue_type.is_timed:
        if fa is FollowAction.LOOP:
            count = "∞" if cue.loop_count is None else f"×{cue.loop_count}"
            out.append(Badge("loop", f"LOOP {count}", True, cue.follow_label(cues) + "  (click to turn off)"))
        else:
            out.append(Badge("loop", "LOOP", False, "Click to loop this cue"))
    end = cue.end_action
    if end is FollowAction.AUTO_CONTINUE:
        out.append(Badge("follow", "AUTO →", True, "Auto-continue to the next cue"))
    elif end is FollowAction.GOTO:
        target = cues.get(cue.goto_target) if cues is not None and cue.goto_target else None
        n = cues.number_of(target.id) if target is not None and cues is not None else None
        out.append(Badge("follow", f"GOTO {n}" if n else "GOTO ?", True, cue.follow_label(cues)))
    if cue.link_next:
        out.append(Badge("link", "LINK", True, "Fires together with the next cue"))
    t = cue.transition
    if cue.is_playable and cue.cue_type is not CueType.AUDIO:
        active = t.type is not TransitionType.CUT or t.out_type is not TransitionType.CUT
        out.append(Badge("transition", f"{_TRANSITION_ABBR[t.type]}|{_TRANSITION_ABBR[t.out_type]}", active,
                         f"Transition: {t.label()}"))
    probed_silent = cue.media.has_video and not cue.media.has_audio and not cue.media.audio_tracks
    if cue.cue_type is CueType.AUDIO or (cue.cue_type is CueType.VIDEO and not probed_silent):
        mode, tracks = cue.audio_plan()
        muted = mode == "none" or cue.volume <= 0
        if muted:
            out.append(Badge("audio", "MUTE", True, "Audio muted (click to unmute)", alert=True))
        else:
            label = f"♪{len(tracks)}" if mode == "mix" else "♪"
            vol = f" · {cue.volume * 100:.0f} %" if cue.volume < 1 else ""
            out.append(Badge("audio", label, True, f"Audio on{vol} (click to mute)"))
    if cue.cue_type is CueType.VIDEO and (cue.media.subtitle_tracks or cue.subtitle_file):
        out.append(Badge("subs", "CC", cue.subtitles_enabled,
                         "Subtitles on (click to hide)" if cue.subtitles_enabled else "Subtitles off (click to show)"))
    return tuple(out)


def card_data(cue: Cue, *, number: int | None = None, standby: bool = False, cues: CueList | None = None,
              group: PlaybackGroup | None = None, group_label: str | None = None) -> CueCard:
    """Bind ``cue`` to the fields its card shows."""
    if cue.cue_type is CueType.SEPARATOR:
        return CueCard("separator", cue.name.upper(), color_tag=cue.color_tag)
    if cue.state in (CueState.PLAYING, CueState.FADING_OUT):
        status = "live"
    elif cue.state is CueState.PAUSED:
        status = "paused"
    elif cue.state is CueState.LOADING:
        status = "loading"
    else:
        status = "standby" if standby else "idle"
    group = group or PlaybackGroup(cue.group)
    timed = cue.cue_type.is_timed
    start = format_timecode(cue.trim.in_point) if timed else "—"
    trt = cue.duration_label()
    speed = f" {cue.speed * 100:.0f}%" if cue.speed != 1.0 and timed else ""
    glyph = None if cue.cue_type in (CueType.VIDEO, CueType.IMAGE) or cue.thumbnail_path else _TYPE_GLYPH.get(cue.cue_type)
    return CueCard(
        "cue", cue.name, number=number, status=status, group_id=group.id, group_color=group.color,
        group_label=group_label or str(group.id), color_tag=cue.color_tag, missing=cue.media_missing,
        type_label=cue.cue_type.label + speed, glyph=glyph, start=start, trt=trt, badges=_badges(cue, cues),
    )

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
        if row >= 0:  # the card (painted from column 0) and the classic Thumb cell
            self.dataChanged.emit(self.index(row, 0), self.index(row, Col.THUMB),
                                  [Qt.ItemDataRole.DecorationRole, CARD_ROLE])

    def card(self, row: int) -> CueCard | None:
        cue = self.cue_at(row)
        if cue is None:
            return None
        group = self.group_lookup(cue.group) if self.group_lookup else PlaybackGroup(cue.group)
        return card_data(cue, number=self._numbers.get(cue.id), standby=row == self._cues.standby_index,
                         cues=self._cues, group=group, group_label=self.group_pill(cue)[0])

    def thumbnail(self, row: int) -> QPixmap | None:
        cue = self.cue_at(row)
        return self._thumbs.small(cue) if cue is not None and self._thumbs is not None else None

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
        if role == CARD_ROLE:
            return self.card(index.row())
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
        elif role == Qt.ItemDataRole.ToolTipRole and col == Col.NUM:  # the card's tooltip
            tip = self.group_pill(cue)[2]
            if cue.media_path:
                tip = f"{'MISSING MEDIA: ' if cue.media_missing else ''}{cue.media_path}\n{cue.media.summary()}\n{tip}"
            return f"{tip}\nFollow: {cue.follow_label(self._cues)}"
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


_STATUS_BAR = {"live": QColor(styles.LIVE), "paused": QColor(styles.AMBER), "loading": QColor("#3b82f6"),
               "standby": QColor(styles.STANDBY)}
_STATUS_BG = {"live": QColor("#15331f"), "paused": QColor("#36290c"), "loading": QColor("#152a45"),
              "standby": QColor("#2e2b10")}


def card_layout(rect: QRect, card: CueCard, badge_font: QFont) -> dict:
    """Geometry of one card (shared by painting and badge hit-testing)."""
    r = QRect(rect).adjusted(4, 2, -4, -2)
    x0 = r.left() + 9
    row1 = QRect(x0, r.top() + 3, r.right() - x0 - 6, 18)
    thumb = QRect(x0, row1.bottom() + 4, SMALL_SIZE.width(), SMALL_SIZE.height())
    times = QRect(thumb.right() + 8, thumb.top(), 118, thumb.height())
    fm = QFontMetrics(badge_font)
    badges: list[tuple[Badge, QRect]] = []
    bx, by = times.right() + 6, thumb.top() + 1
    right = r.right() - 6
    for badge in card.badges:
        w = fm.horizontalAdvance(badge.text) + 10
        if bx + w > right and bx > times.right() + 6:  # wrap onto the second badge line
            bx, by = times.right() + 6, by + 18
        if by + 16 > thumb.bottom() + 2 or bx + w > right:
            break  # no room left: the inspector still shows everything
        badges.append((badge, QRect(bx, by, w, 16)))
        bx += w + 4
    return {"card": r, "row1": row1, "thumb": thumb, "times": times, "badges": badges}


class CueCardDelegate(QStyledItemDelegate):
    """Paints a whole row (the span starting at column 0) as one dense cue card."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.name_font = QFont(styles.UI_FONT, 10)
        self.name_font.setBold(True)
        self.num_font = QFont(styles.UI_FONT, 9)
        self.num_font.setBold(True)
        self.small_font = QFont(styles.UI_FONT, 7)
        self.small_font.setBold(True)
        self.badge_font = QFont(styles.UI_FONT, 7)
        self.badge_font.setBold(True)
        self.mono_font = QFont(styles.MONO_FONT, 9)
        self.mono_font.setStyleHint(QFont.StyleHint.Monospace)
        self.sep_font = QFont(styles.UI_FONT, 8)
        self.sep_font.setBold(True)
        self.sep_font.setLetterSpacing(QFont.SpacingType.AbsoluteSpacing, 2)

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:  # noqa: N802
        card = index.data(CARD_ROLE)
        return QSize(300, SEPARATOR_HEIGHT if card is not None and card.kind == "separator" else CARD_HEIGHT)

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        card: CueCard | None = index.data(CARD_ROLE)
        if card is None:
            return
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if card.kind == "separator":
            self._paint_separator(painter, option.rect, card, selected)
        else:
            model = index.model()
            thumb = model.thumbnail(index.row()) if hasattr(model, "thumbnail") else None
            self._paint_card(painter, option.rect, card, selected, thumb)
        painter.restore()

    def _paint_separator(self, p: QPainter, rect: QRect, card: CueCard, selected: bool) -> None:
        r = QRectF(rect.adjusted(4, 3, -4, -3))
        p.setPen(QColor(styles.ACCENT) if selected else Qt.PenStyle.NoPen)
        p.setBrush(_SEPARATOR_BG)
        p.drawRoundedRect(r, 4, 4)
        p.setFont(self.sep_font)
        fm = QFontMetrics(self.sep_font)
        text = fm.elidedText(card.name, Qt.TextElideMode.ElideRight, int(r.width()) - 60)
        tw = fm.horizontalAdvance(text)
        cy = r.center().y()
        color = QColor(card.color_tag) if card.color_tag else _SEPARATOR_FG
        line = QColor(color)
        line.setAlpha(110)
        p.setPen(line)
        p.drawLine(QPointF(r.left() + 10, cy), QPointF(r.center().x() - tw / 2 - 10, cy))
        p.drawLine(QPointF(r.center().x() + tw / 2 + 10, cy), QPointF(r.right() - 10, cy))
        p.setPen(color)
        p.drawText(r, Qt.AlignmentFlag.AlignCenter, text)

    def _paint_card(self, p: QPainter, rect: QRect, card: CueCard, selected: bool, thumb: QPixmap | None) -> None:
        lay = card_layout(rect, card, self.badge_font)
        r: QRect = lay["card"]
        p.setPen(QColor(styles.ACCENT) if selected else QColor(styles.BORDER))
        p.setBrush(_STATUS_BG.get(card.status, QColor(styles.CARD)))
        p.drawRoundedRect(QRectF(r).adjusted(0.5, 0.5, -0.5, -0.5), 5, 5)
        if selected:
            p.fillRect(r.adjusted(1, 1, -1, -1), QColor(59, 130, 246, 38))
        bar = _STATUS_BAR.get(card.status) or (QColor(card.color_tag) if card.color_tag else None)
        if bar is not None:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(bar)
            p.drawRoundedRect(QRectF(r.left() + 1, r.top() + 1, 4, r.height() - 2), 2, 2)

        # Row 1: number badge, group pill, name, type
        row1: QRect = lay["row1"]
        num = QRect(row1.left(), row1.top(), 30, row1.height())
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(_STATUS_BAR.get(card.status, QColor(styles.INPUT)))
        p.drawRoundedRect(QRectF(num), 4, 4)
        p.setFont(self.num_font)
        p.setPen(QColor("#0b0b0b") if card.status in _STATUS_BAR and card.status != "loading" else QColor(styles.TEXT))
        p.drawText(num, Qt.AlignmentFlag.AlignCenter, str(card.number or ""))
        gfm = QFontMetrics(self.small_font)
        pill = QRect(num.right() + 5, row1.top() + 2, max(22, gfm.horizontalAdvance(card.group_label) + 12), 14)
        gc = QColor(card.group_color)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(gc)
        p.drawRoundedRect(QRectF(pill), 7, 7)
        p.setFont(self.small_font)
        p.setPen(QColor("#0b0b0b") if gc.lightnessF() > 0.55 else QColor("#ffffff"))
        p.drawText(pill, Qt.AlignmentFlag.AlignCenter, card.group_label)
        p.setFont(self.badge_font)
        tfm = QFontMetrics(self.badge_font)
        type_w = tfm.horizontalAdvance(card.type_label) + 4
        type_rect = QRect(row1.right() - type_w, row1.top(), type_w, row1.height())
        p.setPen(QColor(styles.TEXT_MUTED))
        p.drawText(type_rect, int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), card.type_label)
        name_rect = QRect(pill.right() + 7, row1.top(), type_rect.left() - pill.right() - 12, row1.height())
        p.setFont(self.name_font)
        name = ("⚠ " + card.name) if card.missing else card.name
        p.setPen(_MISSING_FG if card.missing else QColor(styles.TEXT))
        p.drawText(name_rect, int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
                   QFontMetrics(self.name_font).elidedText(name, Qt.TextElideMode.ElideRight, name_rect.width()))

        # Row 2: thumbnail, Start / TRT, badges
        tr: QRect = lay["thumb"]
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor("#000000"))
        p.drawRoundedRect(QRectF(tr), 3, 3)
        if thumb is not None and not thumb.isNull():
            pw, ph = thumb.width() / thumb.devicePixelRatio(), thumb.height() / thumb.devicePixelRatio()
            p.drawPixmap(QRect(int(tr.left() + (tr.width() - pw) / 2), int(tr.top() + (tr.height() - ph) / 2),
                               int(pw), int(ph)), thumb)
        elif card.glyph:
            p.setPen(QColor(styles.TEXT_MUTED))
            p.setFont(self.name_font)
            p.drawText(tr, Qt.AlignmentFlag.AlignCenter, card.glyph)
        times: QRect = lay["times"]
        half = times.height() // 2
        for i, (cap, val) in enumerate((("IN", card.start), ("TRT", card.trt))):
            line = QRect(times.left(), times.top() + i * half, times.width(), half)
            p.setFont(self.small_font)
            p.setPen(QColor(styles.TEXT_MUTED))
            p.drawText(QRect(line.left(), line.top(), 24, line.height()),
                       int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), cap)
            p.setFont(self.mono_font)
            p.setPen(QColor(styles.TEXT) if i else QColor("#b9c0cb"))
            p.drawText(QRect(line.left() + 26, line.top(), line.width() - 26, line.height()),
                       int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), val)
        p.setFont(self.badge_font)
        for badge, br in lay["badges"]:
            if badge.alert:
                bg, fg, border = QColor("#5a1717"), QColor("#fca5a5"), QColor("#7f1d1d")
            elif badge.active:
                bg, fg, border = QColor("#1f3350"), QColor("#cfe0ff"), QColor("#2c4a75")
            else:
                bg, fg, border = QColor(0, 0, 0, 0), QColor("#6b7380"), QColor(styles.BORDER)
            p.setPen(border)
            p.setBrush(bg)
            p.drawRoundedRect(QRectF(br).adjusted(0.5, 0.5, -0.5, -0.5), 3, 3)
            p.setPen(fg)
            p.drawText(br, Qt.AlignmentFlag.AlignCenter, badge.text)


class CueTableView(QTableView):
    filesDropped = Signal(list, int)  # local paths, insert row
    rowsMoved = Signal(list)  # new row indices of the moved cues
    deleteRequested = Signal()
    badgeClicked = Signal(int, str)  # row, badge key (loop / audio / subs)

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
        self.setObjectName("cueCards")
        self.setAlternatingRowColors(False)
        self.setShowGrid(False)
        self.setWordWrap(False)
        self.setIconSize(SMALL_SIZE)
        self.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setMinimumSectionSize(SEPARATOR_HEIGHT)
        self.verticalHeader().setDefaultSectionSize(CARD_HEIGHT)
        self.horizontalHeader().setVisible(False)  # cards: one full-width span per cue
        self.horizontalHeader().setHighlightSections(False)
        self.horizontalHeader().setStretchLastSection(False)
        self.horizontalHeader().setMinimumSectionSize(0)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.cards = CueCardDelegate(self)
        self.setItemDelegate(self.cards)

    def setModel(self, model) -> None:  # noqa: N802
        super().setModel(model)
        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)  # the span is the full width
        for sig in (model.modelReset, model.rowsInserted, model.rowsRemoved, model.layoutChanged):
            sig.connect(self._update_spans)
        self._update_spans()

    def _update_spans(self, *_args) -> None:
        model = self.model()
        if not isinstance(model, CueTableModel):
            return
        self.clearSpans()
        cols = model.columnCount()
        vh = self.verticalHeader()
        for row in range(model.rowCount()):
            cue = model.cue_at(row)
            self.setSpan(row, 0, 1, cols)  # every row is one card spanning all columns
            separator = cue is not None and cue.cue_type is CueType.SEPARATOR
            height = SEPARATOR_HEIGHT if separator else CARD_HEIGHT
            if vh.sectionSize(row) != height:
                vh.resizeSection(row, height)

    # ---- cue-card badges -------------------------------------------------- #
    def badge_at(self, pos: QPoint) -> tuple[int, Badge] | None:
        """The badge under viewport position ``pos`` as (row, badge), if any."""
        index = self.indexAt(pos)
        model = self.model()
        if not index.isValid() or not isinstance(model, CueTableModel):
            return None
        card = model.card(index.row())
        if card is None or card.kind != "cue":
            return None
        rect = self.visualRect(model.index(index.row(), 0))
        for badge, br in card_layout(rect, card, self.cards.badge_font)["badges"]:
            if br.contains(pos):
                return index.row(), badge
        return None

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton and not event.modifiers():
            hit = self.badge_at(event.position().toPoint())
            if hit is not None and hit[1].key in TOGGLE_BADGES:
                self.badgeClicked.emit(hit[0], hit[1].key)
                event.accept()
                return
        super().mousePressEvent(event)

    def viewportEvent(self, event) -> bool:  # noqa: N802
        if event.type() == event.Type.ToolTip:
            hit = self.badge_at(event.pos())
            if hit is not None:
                QToolTip.showText(event.globalPos(), hit[1].tip, self.viewport())
                return True
        return super().viewportEvent(event)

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
