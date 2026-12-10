"""Operator console: cue list, inspector, transport, confidence preview, output routing."""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

from PySide6.QtCore import QEvent, QKeyCombination, QObject, QPoint, QRunnable, QSettings, QSize, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QDesktopServices,
    QGuiApplication,
    QImage,
    QKeyEvent,
    QKeySequence,
    QPixmap,
    QScreen,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressDialog,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from cueplayback import __app_name__, __org_domain__, __version__
from cueplayback.core.cue_model import (
    IMAGE_EXTENSIONS,
    MAX_FADE_SECONDS,
    MAX_LOOP_COUNT,
    MAX_SPEED,
    MAX_TRACK_GAIN,
    MEDIA_EXTENSIONS,
    MIN_SPEED,
    Cue,
    CueList,
    CueType,
    FollowAction,
    MediaMetadata,
    Show,
    Transition,
    TransitionType,
    Trim,
    cue_type_for_path,
    format_timecode,
)
from cueplayback.core.cue_model import SUBTITLE_EXTENSIONS, AudioTrackSetting
from cueplayback.core.audio_countdown import AudioCountdown, CountdownSettings
from cueplayback.core.decklink import DeckLinkBackend
from cueplayback.core.playback_engine import PlaybackEngine, PlaybackStatus
from cueplayback.core.show_serializer import (
    FILE_EXTENSION,
    FILE_FILTER,
    ShowFileError,
    load_show,
    plan_bundle,
    save_show,
)
from cueplayback.core.shortcut_profiles import COMMANDS, ShortcutProfiles
from cueplayback.core.web_server import ServerSettings, ShowControlServer
from cueplayback.ui import styles
from cueplayback.ui.cue_table import CueTableModel, CueTableView, external_drop_action, local_paths
from cueplayback.ui.group_strip import GroupStrip
from cueplayback.ui.media_info_panel import MediaInfoPanel
from cueplayback.ui.output_manager import OutputManagerDialog
from cueplayback.ui.output_window import OutputWindow
from cueplayback.ui.render_hub import RenderHub
from cueplayback.ui.scrub_bar import ScrubBar
from cueplayback.ui.show_control import (
    BundleExportWorker,
    ShortcutsDialog,
    ShowControlDialog,
    WindowController,
    load_json_setting,
    save_json_setting,
)
from cueplayback.ui.test_card import TestCardDialog
from cueplayback.ui.thumbnails import ThumbnailManager
from cueplayback.utils.media_probe import find_ffprobe, probe_media_safe
from cueplayback.utils.paths import bin_dir, expected_libmpv_name

log = logging.getLogger(__name__)

PREVIEW_FPS = 10
PREVIEW_PAUSED_INTERVAL_S = 0.5  # paused & nothing animating: 2 fps is plenty
GO_DEBOUNCE_S = 0.25  # swallow accidental double GO
MEDIA_FILTER = "Media files (" + " ".join(f"*{e}" for e in sorted(MEDIA_EXTENSIONS)) + ");;All files (*)"
IMAGE_FILTER = "Images (" + " ".join(f"*{e}" for e in sorted(IMAGE_EXTENSIONS)) + ")"
TEXT_INPUTS = (QLineEdit, QAbstractSpinBox, QTextEdit, QPlainTextEdit)
SUBTITLE_FILTER = "Subtitles (" + " ".join(f"*{e}" for e in sorted(SUBTITLE_EXTENSIONS)) + ");;All files (*)"
KEY_WEB = "showControl/web"
KEY_COUNTDOWN = "showControl/countdown"


def is_elevated() -> bool:
    """True when running as Administrator on Windows (UIPI then blocks Explorer drops)."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes  # noqa: PLC0415

        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        return False


# --------------------------------------------------------------------------- #
# Recent show files
# --------------------------------------------------------------------------- #
class RecentFiles:
    """Most-recently-used .cueplay paths in QSettings (newest first, no duplicates)."""

    KEY = "recentShows"
    MAX = 10

    def __init__(self, settings: QSettings | None = None) -> None:
        self.settings = settings if settings is not None else QSettings(__app_name__, __app_name__)

    @staticmethod
    def _norm(path: str | Path) -> str:
        return str(Path(path).resolve())

    def paths(self) -> list[str]:
        raw = self.settings.value(self.KEY, [])
        if isinstance(raw, str):  # QSettings returns a bare string for one-item lists
            raw = [raw]
        out: list[str] = []
        for item in raw or []:
            if item and str(item) not in out:
                out.append(str(item))
        return out[: self.MAX]

    def _store(self, paths: list[str]) -> None:
        self.settings.setValue(self.KEY, paths[: self.MAX])
        self.settings.sync()

    def add(self, path: str | Path) -> None:
        new = self._norm(path)
        key = new.casefold() if sys.platform == "win32" else new
        rest = [p for p in self.paths() if (p.casefold() if sys.platform == "win32" else p) != key]
        self._store([new, *rest])

    def remove(self, path: str | Path) -> None:
        target = self._norm(path)
        self._store([p for p in self.paths() if p != target and p != str(path)])

    def prune_missing(self) -> list[str]:
        """Drop paths whose file no longer exists; returns the ones removed."""
        paths = self.paths()
        missing = [p for p in paths if not Path(p).is_file()]
        if missing:
            self._store([p for p in paths if p not in missing])
        return missing

    def clear(self) -> None:
        self._store([])


# --------------------------------------------------------------------------- #
# Background media probing
# --------------------------------------------------------------------------- #
class _ProbeSignals(QObject):
    probed = Signal(str, object)  # cue id, MediaMetadata | None


class _ProbeTask(QRunnable):
    def __init__(self, cue_id: str, path: str, signals: _ProbeSignals) -> None:
        super().__init__()
        self.cue_id, self.path, self.signals = cue_id, path, signals

    def run(self) -> None:
        meta = probe_media_safe(self.path)
        try:
            self.signals.probed.emit(self.cue_id, meta)
        except RuntimeError:  # window closed while ffprobe was running
            pass


# --------------------------------------------------------------------------- #
# Transport keys
# --------------------------------------------------------------------------- #
class TransportKeyFilter(QObject):
    """Application-wide transport keys that never leak into focused widgets.

    Space must not "click" a focused button or toggle a checkbox, and must still
    type a space in text fields. A QAction shortcut cannot guarantee both, so the
    keys are routed here before any widget sees them.
    """

    def __init__(self, window: "MainWindow") -> None:
        super().__init__(window)
        self.window = window

    def _typing(self) -> bool:
        w = QApplication.focusWidget()
        if isinstance(w, TEXT_INPUTS):
            return True
        return isinstance(w, QComboBox) and w.isEditable()

    def eventFilter(self, obj: QObject, event: QEvent) -> bool:  # noqa: N802
        if event.type() != QEvent.Type.KeyPress:
            return False
        if QApplication.activeModalWidget() is not None or QApplication.activePopupWidget() is not None:
            return False
        active = QApplication.activeWindow()
        if active is not self.window and active not in self.window.outputs.values():
            return False
        ev: QKeyEvent = event  # type: ignore[assignment]
        command = self.command_for(ev.key(), ev.modifiers())
        if command is None:
            return False
        _label, repeats, while_typing = COMMANDS[command]
        if not while_typing and self._typing():
            return False  # e.g. Space must still type a space in the cue name field
        if not ev.isAutoRepeat() or repeats:
            getattr(self.window, command)()
        return True  # consumed: focused buttons / table never see it

    def command_for(self, key: int, modifiers) -> str | None:
        """Active shortcut profile lookup (keypad Enter and Return stay distinct keys)."""
        if key in (Qt.Key.Key_Shift, Qt.Key.Key_Control, Qt.Key.Key_Alt, Qt.Key.Key_Meta, Qt.Key.Key_unknown):
            return None
        mods = Qt.KeyboardModifier(modifiers) & ~Qt.KeyboardModifier.KeypadModifier
        text = QKeySequence(QKeyCombination(mods, Qt.Key(key))).toString(QKeySequence.SequenceFormat.PortableText)
        return self.window.keymap.get(text)


# --------------------------------------------------------------------------- #
# Inspector
# --------------------------------------------------------------------------- #
def _seconds_spin(maximum: float, special: str | None = None, step: float = 0.1) -> QDoubleSpinBox:
    spin = QDoubleSpinBox()
    spin.setDecimals(2)
    spin.setRange(0.0, maximum)
    spin.setSingleStep(step)
    spin.setSuffix(" s")
    spin.setKeyboardTracking(False)
    spin.setAccelerated(True)
    if special:
        spin.setSpecialValueText(special)
    return spin


def _row(*widgets: QWidget, stretch_first: bool = True) -> QWidget:
    w = QWidget()
    lay = QHBoxLayout(w)
    lay.setContentsMargins(0, 0, 0, 0)
    for i, child in enumerate(widgets):
        lay.addWidget(child, 1 if (i == 0 and stretch_first) else 0)
    return w


class InspectorPanel(QWidget):
    cueEdited = Signal(str)  # cue id
    thumbnailRequested = Signal(str)  # cue id: operator wants to pick a custom thumbnail
    revealRequested = Signal(object, object)  # (top widget, bottom widget) to scroll into view
    scrollToTopRequested = Signal()

    def __init__(self, thumbs: ThumbnailManager, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._cue: Cue | None = None
        self._cues: CueList | None = None
        self._loading = False
        self._thumbs = thumbs
        thumbs.thumbnailReady.connect(self._on_thumb)

        self.thumb = QLabel()
        self.thumb.setFixedSize(160, 90)
        self.thumb.setObjectName("previewScreen")
        self.thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb.setToolTip("Right-click a cue (or use the button) to set a custom thumbnail")
        self.thumb_btn = QPushButton("Custom Thumbnail…")
        self.thumb_btn.clicked.connect(lambda: self._cue and self.thumbnailRequested.emit(self._cue.id))

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("Cue name")
        self.type_label = QLabel("—")
        self.file_label = QLabel("—")
        self.file_label.setObjectName("muted")
        self.file_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.media_label = QLabel("—")
        self.media_label.setObjectName("muted")

        self.trim_in = _seconds_spin(86400.0, step=0.04)
        self.trim_out = _seconds_spin(86400.0, special="End of media", step=0.04)
        self.trim_in_tc = QLabel(format_timecode(0))
        self.trim_out_tc = QLabel("")
        for lbl in (self.trim_in_tc, self.trim_out_tc):
            lbl.setObjectName("muted")
            lbl.setFont(styles.mono_font(9, bold=False))
        self.hold = _seconds_spin(86400.0, special="∞  Hold until GO", step=0.5)

        self.speed = QDoubleSpinBox()
        self.speed.setRange(MIN_SPEED * 100, MAX_SPEED * 100)
        self.speed.setDecimals(0)
        self.speed.setSingleStep(5)
        self.speed.setSuffix(" %")
        self.speed.setKeyboardTracking(False)
        self.pitch = QCheckBox("Pitch correction")
        self.pitch.setFocusPolicy(Qt.FocusPolicy.TabFocus)

        self.in_type = QComboBox()
        self.out_type = QComboBox()
        for combo in (self.in_type, self.out_type):
            for t in TransitionType:
                combo.addItem(t.label, t.value)
        self.fade_in = _seconds_spin(MAX_FADE_SECONDS)
        self.fade_out = _seconds_spin(MAX_FADE_SECONDS)

        self.volume = QSlider(Qt.Orientation.Horizontal)
        self.volume.setRange(0, 100)
        self.volume_label = QLabel("100%")
        self.opacity = QSlider(Qt.Orientation.Horizontal)
        self.opacity.setRange(0, 100)
        self.opacity_label = QLabel("100%")
        for lbl in (self.volume_label, self.opacity_label):
            lbl.setMinimumWidth(42)
            lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        self.follow_combo = QComboBox()
        for fa in FollowAction:
            self.follow_combo.addItem(fa.label, fa.value)
        self.loop_count = QSpinBox()
        self.loop_count.setRange(0, MAX_LOOP_COUNT)
        self.loop_count.setSpecialValueText("∞  Infinite")
        self.loop_count.setSuffix(" plays")
        self.loop_count.setKeyboardTracking(False)
        self.loop_then = QComboBox()
        for fa in (FollowAction.STOP, FollowAction.AUTO_CONTINUE, FollowAction.GOTO):
            self.loop_then.addItem(fa.label, fa.value)
        self.goto_combo = QComboBox()

        # Phase 3: playback group, output routing, linked GO, audio tracks
        self._show: Show | None = None
        self._devices: list[tuple[str, str]] = []
        self.group_combo = QComboBox()
        self.group_combo.setToolTip("Playback group (layer) this cue plays in; other groups keep playing")
        self.output_combo = QComboBox()
        self.output_combo.setToolTip("Inherit the group's output, or send this cue to a specific output")
        self.link_next = QCheckBox("Fire with next cue")
        self.link_next.setToolTip("GO fires this cue and the next one together, started in sync "
                                  "(e.g. video in G1 + audio bed in G2)")
        self.link_next.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.track_table = QTableWidget(0, 4)
        self.track_table.setHorizontalHeaderLabels(["On", "Audio track", "Gain", "Mute"])
        hdr = self.track_table.horizontalHeader()
        hdr.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        for c in (0, 2, 3):
            hdr.setSectionResizeMode(c, QHeaderView.ResizeMode.ResizeToContents)
        self.track_table.verticalHeader().setVisible(False)
        self.track_table.setSelectionMode(QTableWidget.SelectionMode.NoSelection)
        self.track_table.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.device_combo = QComboBox()
        self.device_combo.setToolTip("System audio output for this cue (default: the group's device)")
        # Phase 4: subtitles (embedded tracks or an external .srt / .ass file)
        self.subs_on = QCheckBox("Show")
        self.subs_on.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.subs_combo = QComboBox()
        self.subs_combo.setToolTip("Embedded subtitle track, or an external subtitle file")
        self.subs_file_btn = QPushButton("File…")
        self.subs_file_btn.setToolTip("Load an external .srt / .ass subtitle file for this cue")
        self.subs_file_btn.clicked.connect(self._choose_subtitle_file)

        form = self.form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(8)
        form.addRow(_row(self.thumb, self.thumb_btn, stretch_first=False))
        form.addRow("Name", self.name_edit)
        form.addRow("Type", self.type_label)
        form.addRow("File", self.file_label)
        form.addRow("Media", self.media_label)
        form.addRow("Trim In", _row(self.trim_in, self.trim_in_tc))
        form.addRow("Trim Out", _row(self.trim_out, self.trim_out_tc))
        form.addRow("Hold", self.hold)
        form.addRow("Speed", _row(self.speed, self.pitch))
        form.addRow("In Transition", _row(self.in_type, self.fade_in))
        form.addRow("Out Transition", _row(self.out_type, self.fade_out))
        form.addRow("Volume", _row(self.volume, self.volume_label))
        form.addRow("Opacity", _row(self.opacity, self.opacity_label))
        form.addRow("Follow Action", self.follow_combo)
        form.addRow("Play Count", self.loop_count)
        form.addRow("Then", self.loop_then)
        form.addRow("Goto Cue", self.goto_combo)
        form.addRow("Group", _row(self.group_combo, self.link_next))
        form.addRow("Output", self.output_combo)
        form.addRow("Audio Tracks", self.track_table)
        form.addRow("Audio Device", self.device_combo)
        form.addRow("Subtitles", _row(self.subs_combo, self.subs_on, self.subs_file_btn))
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.addLayout(form)
        outer.addStretch(1)

        self.name_edit.editingFinished.connect(self._apply_name)
        self.trim_in.valueChanged.connect(self._apply_trim_in)
        self.trim_out.valueChanged.connect(self._apply_trim_out)
        self.hold.valueChanged.connect(self._apply_hold)
        self.speed.valueChanged.connect(self._apply_speed)
        self.pitch.toggled.connect(self._apply_speed)
        for w in (self.in_type, self.out_type):
            w.currentIndexChanged.connect(self._apply_transition)
        self.fade_in.valueChanged.connect(self._apply_transition)
        self.fade_out.valueChanged.connect(self._apply_transition)
        self.volume.valueChanged.connect(self._apply_volume)
        self.opacity.valueChanged.connect(self._apply_opacity)
        self.follow_combo.currentIndexChanged.connect(self._apply_follow)
        self.loop_count.valueChanged.connect(self._apply_follow)
        self.loop_then.currentIndexChanged.connect(self._apply_follow)
        self.goto_combo.currentIndexChanged.connect(self._apply_follow)
        self.group_combo.currentIndexChanged.connect(self._apply_routing)
        self.output_combo.currentIndexChanged.connect(self._apply_routing)
        self.link_next.toggled.connect(self._apply_routing)
        self.device_combo.currentIndexChanged.connect(self._apply_routing)
        self.subs_on.toggled.connect(self._apply_subtitles)
        self.subs_combo.currentIndexChanged.connect(self._apply_subtitles)
        self.set_cue(None, None)

    @property
    def cue(self) -> Cue | None:
        return self._cue

    def set_context(self, show: Show, devices: list[tuple[str, str]]) -> None:
        """Groups / outputs / audio devices offered by the routing editors."""
        self._show = show
        self._devices = devices
        self.set_cue(self._cue, self._cues)

    # Combos store enum *values*: Qt turns str-enums into plain strings, so an
    # ``is FollowAction.GOTO`` check on raw currentData() would never match.
    def _follow(self) -> FollowAction:
        return FollowAction(self.follow_combo.currentData() or FollowAction.STOP.value)

    def _then(self) -> FollowAction:
        return FollowAction(self.loop_then.currentData() or FollowAction.STOP.value)

    def _rows(self, mapping: dict[QWidget, bool]) -> None:
        for field, visible in mapping.items():
            # Rows built with _row() wrap the editor in a container widget.
            container = field.parentWidget()
            target = container if container is not None and container is not self else field
            self.form.setRowVisible(target, visible)

    def _on_thumb(self, cue_id: str) -> None:
        if self._cue is not None and self._cue.id == cue_id:
            self._refresh_thumb()

    def _refresh_thumb(self) -> None:
        cue = self._cue
        pix = self._thumbs.full(cue) if cue is not None else None
        if pix is not None:
            self.thumb.setPixmap(pix)
        else:
            self.thumb.clear()
            glyph = {"audio": "♪", "blackout": "■ BLACK", "pause": "❚❚ PAUSE"}
            self.thumb.setText(glyph.get(cue.cue_type.value, "") if cue else "")

    def set_cue(self, cue: Cue | None, cues: CueList | None) -> None:
        if cue is not self._cue:
            self.scrollToTopRequested.emit()  # a new cue always starts at Thumbnail/Name/Type
        self._cue = cue
        self._cues = cues
        self._loading = True
        try:
            self._populate(cue)
        finally:
            self._loading = False

    def _populate(self, cue: Cue | None) -> None:
        editors = (
            self.name_edit, self.trim_in, self.trim_out, self.hold, self.speed, self.pitch, self.in_type,
            self.out_type, self.fade_in, self.fade_out, self.volume, self.opacity, self.follow_combo,
            self.loop_count, self.loop_then, self.goto_combo, self.thumb_btn,
            self.group_combo, self.output_combo, self.link_next, self.track_table, self.device_combo,
            self.subs_on, self.subs_combo, self.subs_file_btn,
        )
        for w in editors:
            w.setEnabled(cue is not None)
        self._refresh_thumb()
        if cue is None:
            self.name_edit.setText("")
            self.type_label.setText("No cue selected")
            self.file_label.setText("—")
            self.media_label.setText("—")
            self._update_visibility()
            return
        timed = cue.cue_type.is_timed
        self.name_edit.setText(cue.name)
        self.type_label.setText(cue.cue_type.label)
        if cue.media_path:
            missing = "  ⚠ MISSING" if cue.media_missing else ""
            self.file_label.setText(f"{Path(cue.media_path).name}{missing}")
            self.file_label.setToolTip(cue.media_path)
        else:
            self.file_label.setText("—")
            self.file_label.setToolTip("")
        dur = cue.media.duration
        self.media_label.setText(
            ((f"{format_timecode(dur)} · " if dur else "") + cue.media.summary()) if cue.is_media else "—"
        )
        max_t = dur if (timed and dur) else 86400.0
        for spin in (self.trim_in, self.trim_out):
            spin.setMaximum(max_t)
        self.trim_in.setValue(cue.trim.in_point)
        self.trim_out.setValue(cue.trim.out_point or 0.0)
        self._update_tc_labels()
        self.hold.setValue(cue.hold_duration)
        self.speed.setValue(cue.speed * 100)
        self.pitch.setChecked(cue.pitch_correction)
        t = cue.transition
        self.in_type.setCurrentIndex(self.in_type.findData(t.type.value))
        self.out_type.setCurrentIndex(self.out_type.findData(t.out_type.value))
        self.fade_in.setValue(t.fade_in)
        self.fade_out.setValue(t.fade_out)
        self.volume.setValue(round(cue.volume * 100))
        self.volume_label.setText(f"{round(cue.volume * 100)}%")
        self.opacity.setValue(round(cue.opacity * 100))
        self.opacity_label.setText(f"{round(cue.opacity * 100)}%")
        self.follow_combo.setCurrentIndex(self.follow_combo.findData(cue.follow_action.value))
        self.loop_count.setValue(cue.loop_count or 0)
        self.loop_then.setCurrentIndex(self.loop_then.findData(cue.loop_then.value))
        self._populate_goto(cue)
        self._populate_routing(cue)
        self._update_visibility()

    def _populate_routing(self, cue: Cue) -> None:
        show = self._show
        self.group_combo.clear()
        self.output_combo.clear()
        groups = show.groups if show is not None else []
        for g in groups:
            self.group_combo.addItem(f"G{g.id} · {g.name}", g.id)
        if self.group_combo.findData(cue.group) < 0:
            self.group_combo.addItem(f"G{cue.group}", cue.group)
        self.group_combo.setCurrentIndex(self.group_combo.findData(cue.group))
        self.output_combo.addItem("Inherit from group", None)
        for o in (show.outputs if show is not None else []):
            self.output_combo.addItem(f"→ {o.name}", o.id)
        idx = self.output_combo.findData(cue.output_override) if cue.output_override else 0
        self.output_combo.setCurrentIndex(max(0, idx))
        self.link_next.setChecked(cue.link_next)
        self.device_combo.clear()
        self.device_combo.addItem("Group default", None)
        for name, desc in self._devices:
            if name != "auto":
                self.device_combo.addItem(desc, name)
        if cue.audio_device and self.device_combo.findData(cue.audio_device) < 0:
            self.device_combo.addItem(f"{cue.audio_device} (not found)", cue.audio_device)
        self.device_combo.setCurrentIndex(max(0, self.device_combo.findData(cue.audio_device)) if cue.audio_device else 0)
        self._populate_tracks(cue)
        self._populate_subtitles(cue)

    def _populate_subtitles(self, cue: Cue) -> None:
        c = self.subs_combo
        c.clear()
        c.addItem("Default embedded track", None)
        for info in cue.media.subtitle_tracks:
            c.addItem(info.label, info.index)
        if cue.subtitle_track is not None and c.findData(cue.subtitle_track) < 0:
            c.addItem(f"Track {cue.subtitle_track} (not in file)", cue.subtitle_track)
        if cue.subtitle_file:
            missing = "" if Path(cue.subtitle_file).exists() else "  ⚠ MISSING"
            c.addItem(f"File: {Path(cue.subtitle_file).name}{missing}", "file")
            c.setItemData(c.count() - 1, cue.subtitle_file, Qt.ItemDataRole.ToolTipRole)
            c.setCurrentIndex(c.count() - 1)
        else:
            c.setCurrentIndex(max(0, c.findData(cue.subtitle_track)) if cue.subtitle_track is not None else 0)
        self.subs_on.setChecked(cue.subtitles_enabled)

    def _apply_subtitles(self, *_args) -> None:
        if self._loading or self._cue is None:
            return
        cue = self._cue
        data = self.subs_combo.currentData()
        cue.subtitles_enabled = self.subs_on.isChecked()
        if data == "file":
            pass  # keep the external file
        else:
            if cue.subtitle_file:  # picked an embedded track: drop the file
                cue.subtitle_file = None
                self._loading = True
                try:
                    self._populate_subtitles(cue)
                finally:
                    self._loading = False
            cue.subtitle_track = data
        self._emit()

    def _choose_subtitle_file(self) -> None:
        cue = self._cue
        if cue is None:
            return
        start = str(Path(cue.subtitle_file or cue.media_path or "").parent) if (cue.subtitle_file or cue.media_path) else ""
        path, _ = QFileDialog.getOpenFileName(self, "Subtitle File", start, SUBTITLE_FILTER)
        if not path:
            return
        cue.subtitle_file = path
        cue.subtitles_enabled = True
        self._loading = True
        try:
            self._populate_subtitles(cue)
        finally:
            self._loading = False
        self._emit()

    def _populate_tracks(self, cue: Cue) -> None:
        tracks = cue.media.audio_tracks
        t = self.track_table
        t.setRowCount(len(tracks))
        for r, info in enumerate(tracks):
            setting = cue.track_setting(info.index)
            if setting is None:  # no per-track settings yet: mpv's default (first) track plays
                setting = AudioTrackSetting(info.index, enabled=(not cue.audio_tracks and r == 0))
            on = QCheckBox()
            on.setChecked(setting.enabled)
            on.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            mute = QCheckBox()
            mute.setChecked(setting.muted)
            mute.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            gain = QDoubleSpinBox()
            gain.setRange(0, MAX_TRACK_GAIN * 100)
            gain.setDecimals(0)
            gain.setSingleStep(5)
            gain.setSuffix(" %")
            gain.setKeyboardTracking(False)
            gain.setValue(setting.gain * 100)
            label = QTableWidgetItem(info.label)
            label.setFlags(Qt.ItemFlag.ItemIsEnabled)
            t.setCellWidget(r, 0, on)
            t.setItem(r, 1, label)
            t.setCellWidget(r, 2, gain)
            t.setCellWidget(r, 3, mute)
            for w in (on, mute):
                w.toggled.connect(self._apply_tracks)
            gain.valueChanged.connect(self._apply_tracks)
        t.setFixedHeight(min(6, max(1, len(tracks))) * 30 + t.horizontalHeader().sizeHint().height() + 4)

    def _apply_tracks(self, *_args) -> None:
        if self._loading or self._cue is None:
            return
        cue = self._cue
        settings = []
        for r, info in enumerate(cue.media.audio_tracks):
            on, gain, mute = (self.track_table.cellWidget(r, c) for c in (0, 2, 3))
            settings.append(AudioTrackSetting(info.index, on.isChecked(), gain.value() / 100, mute.isChecked()))
        cue.audio_tracks = settings
        self._emit()

    def _apply_routing(self, *_args) -> None:
        if self._loading or self._cue is None:
            return
        cue = self._cue
        if self.group_combo.currentData() is not None:
            cue.group = int(self.group_combo.currentData())
        cue.output_override = self.output_combo.currentData()
        cue.link_next = self.link_next.isChecked()
        cue.audio_device = self.device_combo.currentData()
        self._emit()

    def _populate_goto(self, cue: Cue) -> None:
        self.goto_combo.clear()
        self.goto_combo.addItem("— choose a cue —", None)
        if self._cues is not None:
            for target in self._cues.playable_cues():
                n = self._cues.number_of(target.id)
                suffix = "  (this cue)" if target is cue else ""
                self.goto_combo.addItem(f"{n}. {target.name}{suffix}", target.id)
        idx = self.goto_combo.findData(cue.goto_target) if cue.goto_target else 0
        self.goto_combo.setCurrentIndex(max(0, idx))

    def _update_visibility(self) -> None:
        cue = self._cue
        sep = cue is not None and cue.cue_type is CueType.SEPARATOR
        timed = cue is not None and cue.cue_type.is_timed
        media = cue is not None and cue.is_media
        playable = cue is not None and not sep
        follow = self._follow()
        loop_rows = timed and follow is FollowAction.LOOP
        finite = loop_rows and self.loop_count.value() > 0
        goto = playable and (follow is FollowAction.GOTO or (finite and self._then() is FollowAction.GOTO))
        self._rows({
            self.thumb: playable,
            self.file_label: media,
            self.media_label: media,
            self.trim_in: timed,
            self.trim_out: timed,
            self.hold: playable and not timed,
            self.speed: timed,
            self.in_type: playable and cue.cue_type is not CueType.PAUSE if cue else False,
            self.out_type: media,
            self.volume: timed,
            self.opacity: cue is not None and cue.cue_type.is_visual,
            self.follow_combo: playable,
            self.loop_count: loop_rows,
            self.loop_then: finite,
            self.goto_combo: goto,
            self.group_combo: playable,
            self.output_combo: cue is not None and cue.cue_type.is_visual and not sep,
            self.track_table: timed and media and len(cue.media.audio_tracks) > 0,
            self.device_combo: timed and media,
            self.subs_combo: timed and media and cue.cue_type.is_visual,
        })

    def _update_tc_labels(self) -> None:
        self.trim_in_tc.setText(format_timecode(self.trim_in.value()))
        out = self.trim_out.value()
        self.trim_out_tc.setText(format_timecode(out) if out > 0 else "")

    def _emit(self) -> None:
        if self._cue is not None:
            self.cueEdited.emit(self._cue.id)

    # ---- appliers --------------------------------------------------------- #
    def _apply_name(self) -> None:
        if self._loading or self._cue is None:
            return
        if self.name_edit.text().strip() != self._cue.name:
            self._cue.name = self.name_edit.text()
            self.name_edit.setText(self._cue.name)
            self._emit()

    def _apply_trim_in(self, value: float) -> None:
        if self._loading or self._cue is None:
            return
        out = self._cue.trim.out_point
        if out is not None and out <= value:
            out = None  # in moved past out -> play to end
            self._loading = True
            self.trim_out.setValue(0.0)
            self._loading = False
        self._cue.trim = Trim(value, out)
        self._update_tc_labels()
        self._emit()

    def _apply_trim_out(self, value: float) -> None:
        if self._loading or self._cue is None:
            return
        in_pt = self._cue.trim.in_point
        if 0 < value <= in_pt:
            value = min(in_pt + 0.1, self.trim_out.maximum())
            self._loading = True
            self.trim_out.setValue(value)
            self._loading = False
        self._cue.trim = Trim(in_pt, value if value > in_pt else None)
        self._update_tc_labels()
        self._emit()

    def _apply_hold(self, value: float) -> None:
        if self._loading or self._cue is None:
            return
        self._cue.hold_duration = value
        self._emit()

    def _apply_speed(self, *_args) -> None:
        if self._loading or self._cue is None:
            return
        self._cue.speed = self.speed.value() / 100.0
        self._cue.pitch_correction = self.pitch.isChecked()
        self._emit()

    def _apply_transition(self, *_args) -> None:
        if self._loading or self._cue is None:
            return
        self._cue.transition = Transition(
            TransitionType(self.in_type.currentData()), self.fade_in.value(), self.fade_out.value(),
            TransitionType(self.out_type.currentData()),
        )
        self._emit()

    def _apply_volume(self, value: int) -> None:
        self.volume_label.setText(f"{value}%")
        if self._loading or self._cue is None:
            return
        self._cue.volume = value / 100.0
        self._emit()

    def _apply_opacity(self, value: int) -> None:
        self.opacity_label.setText(f"{value}%")
        if self._loading or self._cue is None:
            return
        self._cue.opacity = value / 100.0
        self._emit()

    def _apply_follow(self, *_args) -> None:
        self._update_visibility()
        if self._loading or self._cue is None:
            return
        shown = [w for w in (self.loop_count, self.loop_then, self.goto_combo) if self.form.isRowVisible(w)]
        if shown:
            self.revealRequested.emit(self.follow_combo, shown[-1])
        cue = self._cue
        cue.follow_action = self._follow()
        cue.loop_count = self.loop_count.value() or None
        cue.loop_then = self._then()
        cue.goto_target = self.goto_combo.currentData()
        self._emit()


# --------------------------------------------------------------------------- #
# Main window
# --------------------------------------------------------------------------- #
class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(__app_name__)
        self.resize(1520, 940)
        self.setMinimumSize(1100, 700)

        self.show_doc = Show()
        self.show_path: Path | None = None
        self._dirty = False
        self._last_go = 0.0
        self._probe_signals = _ProbeSignals(self)
        self._probe_signals.probed.connect(self._on_probed)
        self._pool = QThreadPool.globalInstance()
        self._ffprobe_warned = False
        self._remaining_state = ""
        self._armed: tuple[str, float] | None = None  # (cue id, fraction) when scrubbing an idle cue
        self._scrubbing = False
        self._scrub_duration: float | None = None
        self._last_seek = 0.0
        self._last_preview = 0.0
        self._preview_idle_done = False
        self._last_status = PlaybackStatus()
        self.recent = RecentFiles()
        # Phase 4: show control. Everything here is idle until the operator enables it.
        self.app_settings = QSettings(__app_name__, __app_name__)
        self.shortcuts = ShortcutProfiles(self.app_settings)
        self.keymap: dict[str, str] = self.shortcuts.active.keymap()
        self.web_settings = ServerSettings.from_dict(load_json_setting(self.app_settings, KEY_WEB))
        self.web: ShowControlServer | None = None
        self.controller = WindowController(self)
        self.countdown_saved = CountdownSettings.from_dict(load_json_setting(self.app_settings, KEY_COUNTDOWN))
        self.decklink = DeckLinkBackend()
        self.countdown = AudioCountdown(self)
        self._bundle_worker: BundleExportWorker | None = None

        self.engine = PlaybackEngine(self)
        self.hub = RenderHub(self.engine, self)
        self.outputs: dict[str, OutputWindow] = {}  # output id -> window (created per show)
        self._preview_id = self.show_doc.main_output.id
        self.thumbs = ThumbnailManager(self)

        self._build_actions()
        self._build_menus()
        self._build_ui()
        self._connect_engine()
        self._apply_shortcut_hints()

        # Files dropped anywhere on the console (toolbar, headers, preview, inspector)
        # are appended to the cue list; the table itself inserts at the drop row.
        self.setAcceptDrops(True)
        self._keys = TransportKeyFilter(self)
        QApplication.instance().installEventFilter(self._keys)

        self._preview_timer = QTimer(self)
        self._preview_timer.setInterval(1000 // PREVIEW_FPS)
        self._preview_timer.timeout.connect(self._update_preview)
        self._preview_timer.start()
        self._info_timer = QTimer(self)
        self._info_timer.setInterval(500)
        self._info_timer.timeout.connect(self._update_media_info)

        app = QGuiApplication.instance()
        app.screenAdded.connect(self._rebuild_output_selector)
        app.screenRemoved.connect(self._on_screen_removed)
        self._rebuild_output_selector()

        self._set_show(Show(), None)
        self._on_status(PlaybackStatus())
        if self.countdown_saved.enabled:
            self.countdown.apply(self.countdown_saved)
        if self.web_settings.enabled:
            self._start_web(quiet=True)
        if is_elevated():
            log.warning("Running elevated: Windows blocks drag & drop from non-elevated Explorer")
            self.drop_hint.setText("⚠ Running as Administrator — Windows blocks drag & drop from Explorer. "
                                   "Restart CuePlayback normally, or use ＋ Media.")
            self.drop_hint.setStyleSheet(f"color: {styles.WARN};")
        if not self.engine.available:
            self.statusBar().showMessage("Playback disabled: libmpv not found — see the banner above.")
        else:
            self.statusBar().showMessage(f"Video engine ready · libmpv: {self.engine.libmpv_status.library_path}", 8000)

    @property
    def output(self) -> OutputWindow:
        """The main output window (Phase 1/2 API)."""
        win = self.outputs.get(self.show_doc.main_output.id)
        return win if win is not None else next(iter(self.outputs.values()))

    @property
    def preview_output(self) -> OutputWindow:
        return self.outputs.get(self._preview_id) or self.output

    # ================================================================ actions
    def _action(self, text: str, slot, key_hint: str = "", *, shortcut=None, tip: str = "") -> QAction:
        # Transport keys are handled by TransportKeyFilter; the hint is only shown in menus.
        act = QAction(f"{text}\t{key_hint}" if key_hint else text, self)
        if shortcut is not None:
            act.setShortcut(shortcut)
        if tip:
            act.setToolTip(tip)
            act.setStatusTip(tip)
        act.triggered.connect(slot)
        return act

    def _build_actions(self) -> None:
        from PySide6.QtGui import QKeySequence  # noqa: PLC0415

        K = QKeySequence.StandardKey
        self.act_new = self._action("&New Show", self.new_show, shortcut=K.New)
        self.act_open = self._action("&Open Show…", self.open_show_dialog, shortcut=K.Open)
        self.act_save = self._action("&Save", self.save_show, shortcut=K.Save)
        self.act_save_as = self._action("Save &As…", self.save_show_as, shortcut=K.SaveAs)
        self.act_quit = self._action("&Quit", self.close, shortcut=K.Quit)

        self.act_add_media = self._action("Add &Media…", self.add_media_dialog, shortcut="Ctrl+I")
        self.act_add_blackout = self._action("Add &Blackout Cue", self.add_blackout, shortcut="Ctrl+B")
        self.act_add_pause = self._action("Add &Pause Cue", self.add_pause, shortcut="Ctrl+Shift+P")
        self.act_add_separator = self._action("Add &Separator / Section…", self.add_separator, shortcut="Ctrl+Shift+S")
        self.act_remove = self._action("&Remove Selected Cues", self.remove_selected, "Del")

        self.act_go = self._action("GO (fire standby cue)", self.go, "Enter",
                                   tip="Fire the standby cue (Enter)")
        self.act_play_pause = self._action("Play / Pause", self.play_pause, "Space",
                                           tip="Pause/resume the cue on air, or play the selected cue (Space)")
        self.act_stop = self._action("STOP", self.stop, "Esc",
                                     tip="Take the cue out with its Out transition (Esc). Press twice to cut.")
        self.act_prev = self._action("Previous Cue", self.previous_cue, "PgUp",
                                     tip="Move standby to the previous cue (Page Up)")
        self.act_next = self._action("Next Cue", self.next_cue, "PgDn",
                                     tip="Move standby to the next cue (Page Down)")
        self.act_panic = self._action("PANIC / Fade to Black", self.panic, "F12",
                                      tip="Fade output and audio to black (F12 / Shift+Esc). Press twice to cut.")

        self.act_output_show = self._action("Bring Output Windows to Front", self._raise_output)
        self.act_configure_outputs = self._action("&Configure Outputs…", self.configure_outputs,
                                                  shortcut="Ctrl+Shift+O")
        self.act_test_card = self._action("Show &Test Card on All Outputs", self.toggle_test_card, shortcut="Ctrl+T")
        self.act_test_card.setCheckable(True)
        self.act_test_card_settings = self._action("Test Card &Settings…", self.edit_test_card)

        # Phase 4
        self.act_export_bundle = self._action("Export &Portable Bundle…", self.export_bundle_dialog,
                                              tip="Copy the show and all its media into one self-contained folder")
        self.act_web = self._action("&Web Server (Countdown · Playlist · REST API)", self.toggle_web_server,
                                    shortcut="Ctrl+Shift+W")
        self.act_web.setCheckable(True)
        self.act_copy_url = self._action("Copy Countdown URL", self.copy_countdown_url)
        self.act_countdown = self._action("Spoken / Tone &Audio Countdown", self.toggle_audio_countdown)
        self.act_countdown.setCheckable(True)
        self.act_show_control = self._action("Show Control &Settings…", lambda: self.show_control_dialog(0))
        self.act_decklink = self._action("Blackmagic &DeckLink Playout…", lambda: self.show_control_dialog(2))
        self.act_shortcuts = self._action("&Keyboard Shortcuts…", self.shortcuts_dialog)

    def _build_menus(self) -> None:
        mb = self.menuBar()

        def fill(menu: QMenu, items) -> None:
            for a in items:
                if a is None:
                    menu.addSeparator()
                else:
                    menu.addAction(a)

        file_menu = mb.addMenu("&File")
        fill(file_menu, (self.act_new, self.act_open))
        self.recent_menu = file_menu.addMenu("Open &Recent")
        self.recent_menu.aboutToShow.connect(self._populate_recent_menu)
        fill(file_menu, (None, self.act_save, self.act_save_as, None, self.act_export_bundle, None, self.act_quit))
        fill(mb.addMenu("&Edit"), (self.act_add_media, self.act_add_blackout, self.act_add_pause,
                                   self.act_add_separator, None, self.act_remove))
        fill(mb.addMenu("&Playback"), (self.act_go, self.act_play_pause, self.act_stop, None,
                                       self.act_prev, self.act_next, None, self.act_panic))
        self.output_menu = mb.addMenu("&Outputs")
        self.output_menu.aboutToShow.connect(self._populate_output_menu)
        sc = mb.addMenu("Show &Control")
        sc.aboutToShow.connect(self._sync_show_control_actions)
        fill(sc, (self.act_web, self.act_copy_url, None, self.act_countdown, None, self.act_show_control,
                  self.act_decklink, None, self.act_shortcuts))
        m = mb.addMenu("&Help")
        m.addAction(self._action("Video Engine (libmpv) Setup…", self.show_libmpv_help))
        m.addAction(self._action(f"About {__app_name__}", self.show_about))

    # ===================================================================== UI
    def _build_ui(self) -> None:
        central = QWidget()
        central.setObjectName("centralWidget")
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 8, 10, 10)
        root.setSpacing(8)
        self.setCentralWidget(central)

        self.banner = self._build_banner()
        root.addWidget(self.banner)
        self.banner.setVisible(not self.engine.available)

        toolbar = QHBoxLayout()
        title = QLabel("CUE LIST")
        title.setObjectName("sectionTitle")
        toolbar.addWidget(title)
        toolbar.addSpacing(12)
        for text, act in (("＋ Media…", self.act_add_media), ("＋ Blackout", self.act_add_blackout),
                          ("＋ Pause", self.act_add_pause), ("＋ Separator", self.act_add_separator),
                          ("Remove", self.act_remove)):
            btn = QPushButton(text)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.clicked.connect(act.trigger)
            toolbar.addWidget(btn)
        toolbar.addStretch(1)
        self.web_btn = QPushButton("🌐 Web")
        self.web_btn.setCheckable(True)
        self.web_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.web_btn.setToolTip("Browser countdown / playlist views and REST API on the local network (Ctrl+Shift+W)")
        self.web_btn.clicked.connect(self.toggle_web_server)
        toolbar.addWidget(self.web_btn)
        toolbar.addSpacing(8)
        self.drop_hint = QLabel("Drag & drop MP4 · MOV · ProRes · HAP · PNG/JPG · WAV/MP3")
        self.drop_hint.setObjectName("muted")
        toolbar.addWidget(self.drop_hint)

        self.table_model = CueTableModel(self.show_doc.cues, self.thumbs, self)
        self.table = CueTableView()
        self.table.setModel(self.table_model)
        self.table.filesDropped.connect(self._on_files_dropped)
        self.table.rowsMoved.connect(self._on_rows_moved)
        self.table.deleteRequested.connect(self.remove_selected)
        self.table.doubleClicked.connect(lambda idx: self._set_standby(idx.row()))
        self.table.customContextMenuRequested.connect(self._table_context_menu)
        self.table.selectionModel().selectionChanged.connect(self._on_selection_changed)

        left = QWidget()
        left_lay = QVBoxLayout(left)
        left_lay.setContentsMargins(0, 0, 0, 0)
        left_lay.addLayout(toolbar)
        self.web_status = QLabel("")
        self.web_status.setObjectName("muted")
        self.statusBar().addPermanentWidget(self.web_status)
        self.group_strip = GroupStrip()
        self.group_strip.stopRequested.connect(self.engine.stop_group)
        self.group_strip.filterChanged.connect(self.table.apply_group_filter)
        left_lay.addWidget(self.group_strip)
        left_lay.addWidget(self.table, 1)

        self.inspector = InspectorPanel(self.thumbs)
        self.inspector.cueEdited.connect(self._on_cue_edited)
        self.inspector.thumbnailRequested.connect(self._choose_thumbnail)
        inspector_scroll = QScrollArea()
        inspector_scroll.setWidgetResizable(True)
        inspector_scroll.setFrameShape(QFrame.Shape.NoFrame)
        inspector_scroll.setWidget(self.inspector)
        self._inspector_scroll = inspector_scroll
        self.inspector.revealRequested.connect(self._reveal_inspector_rows)
        self.inspector.scrollToTopRequested.connect(lambda: inspector_scroll.verticalScrollBar().setValue(0))
        self.media_info = MediaInfoPanel()
        info_scroll = QScrollArea()
        info_scroll.setWidgetResizable(True)
        info_scroll.setFrameShape(QFrame.Shape.NoFrame)
        info_scroll.setWidget(self.media_info)
        self.tabs = QTabWidget()
        self.tabs.addTab(inspector_scroll, "Cue Inspector")
        self.tabs.addTab(info_scroll, "Media Info")
        self.tabs.currentChanged.connect(self._on_tab_changed)
        self._info_scroll = info_scroll

        right = QSplitter(Qt.Orientation.Vertical)
        right.setChildrenCollapsible(False)
        right.addWidget(self._build_preview_panel())
        right.addWidget(self.tabs)
        right.setStretchFactor(0, 1)
        right.setStretchFactor(1, 1)
        right.setSizes([440, 520])

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([900, 580])
        root.addWidget(splitter, 1)
        root.addWidget(self._build_transport())

    def _reveal_inspector_rows(self, top: QWidget, bottom: QWidget) -> None:
        """Scroll newly shown Play Count / Then / Goto rows fully into view."""
        def reveal() -> None:
            self.inspector.layout().activate()  # rows were just un-hidden: settle geometry first
            self._inspector_scroll.ensureWidgetVisible(top, 0, 16)
            self._inspector_scroll.ensureWidgetVisible(bottom, 0, 16)  # the new rows win if both can't fit
        QTimer.singleShot(0, reveal)

    def _build_banner(self) -> QFrame:
        frame = QFrame()
        frame.setObjectName("banner")
        lay = QHBoxLayout(frame)
        lay.setContentsMargins(14, 10, 14, 10)
        status = self.engine.libmpv_status
        text = QLabel(
            f"<b>Video engine not installed — playback is disabled.</b> {status.error}<br>"
            f"Place <code>{expected_libmpv_name()}</code> in <code>{bin_dir()}</code> and restart "
            "CuePlayback. See <i>Help → Video Engine (libmpv) Setup</i> for download details."
        )
        text.setWordWrap(True)
        text.setTextFormat(Qt.TextFormat.RichText)
        lay.addWidget(text, 1)
        open_btn = QPushButton("Open assets/bin Folder")
        open_btn.clicked.connect(self._open_bin_dir)
        help_btn = QPushButton("Setup Help…")
        help_btn.clicked.connect(self.show_libmpv_help)
        dismiss = QPushButton("Dismiss")
        dismiss.clicked.connect(frame.hide)
        for b in (open_btn, help_btn, dismiss):
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            lay.addWidget(b)
        return frame

    def _build_preview_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("panel")
        grid = QGridLayout(panel)
        grid.setContentsMargins(10, 10, 10, 10)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(6)

        hdr = QHBoxLayout()
        t = QLabel("PROGRAM PREVIEW")
        t.setObjectName("sectionTitle")
        hdr.addWidget(t)
        hdr.addStretch(1)
        self.preview_combo = QComboBox()
        self.preview_combo.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.preview_combo.setToolTip("Output shown in this confidence monitor")
        self.preview_combo.activated.connect(self._on_preview_combo)
        hdr.addWidget(self.preview_combo)
        hdr.addWidget(QLabel("on"))
        self.output_combo = QComboBox()
        self.output_combo.setMinimumWidth(200)
        self.output_combo.setToolTip("Display the previewed output is sent to")
        self.output_combo.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.output_combo.activated.connect(self._on_output_combo)
        hdr.addWidget(self.output_combo)
        self.card_btn = QPushButton("Test Card")
        self.card_btn.setCheckable(True)
        self.card_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.card_btn.setToolTip("Show the broadcast test card on every output (Ctrl+T)")
        self.card_btn.clicked.connect(self.toggle_test_card)
        hdr.addWidget(self.card_btn)
        show_btn = QPushButton("Show")
        show_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        show_btn.setToolTip("Bring the output windows to the front")
        show_btn.clicked.connect(self._raise_output)
        hdr.addWidget(show_btn)
        cfg_btn = QPushButton("Outputs…")
        cfg_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        cfg_btn.setToolTip("Configure outputs, playback groups and canvas mapping (Ctrl+Shift+O)")
        cfg_btn.clicked.connect(self.configure_outputs)
        hdr.addWidget(cfg_btn)
        grid.addLayout(hdr, 0, 0, 1, 2)

        self.preview = QLabel()
        self.preview.setObjectName("previewScreen")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setMinimumSize(QSize(320, 180))
        self.preview.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        if not self.engine.available:
            self.preview.setText("NO VIDEO ENGINE\nlibmpv not found")
        grid.addWidget(self.preview, 1, 0, 1, 2)

        def readout(caption: str, name: str) -> tuple[QWidget, QLabel]:
            w = QWidget()
            lay = QVBoxLayout(w)
            lay.setContentsMargins(0, 0, 0, 0)
            lay.setSpacing(0)
            cap = QLabel(caption)
            cap.setObjectName("sectionTitle")
            val = QLabel("00:00:00.00")
            val.setObjectName(name)
            val.setFont(styles.mono_font(30))
            lay.addWidget(cap)
            lay.addWidget(val)
            return w, val

        w_el, self.elapsed_label = readout("ELAPSED", "timecodeElapsed")
        w_rem, self.remaining_label = readout("REMAINING", "timecodeRemaining")
        grid.addWidget(w_el, 2, 0)
        grid.addWidget(w_rem, 2, 1, alignment=Qt.AlignmentFlag.AlignRight)
        self.scrub = ScrubBar()
        self.scrub.seekRequested.connect(self._on_scrub)
        self.scrub.scrubbingChanged.connect(self._on_scrubbing_changed)
        self.scrub.dragMoved.connect(self._on_scrub_drag)
        grid.addWidget(self.scrub, 3, 0, 1, 2)

        self.now_label = QLabel("—")
        self.now_label.setObjectName("nowPlaying")
        self.state_label = QLabel("IDLE")
        self.state_label.setObjectName("muted")
        self.standby_label = QLabel("NEXT: —")
        self.standby_label.setObjectName("standbyLabel")
        grid.addWidget(self.now_label, 4, 0)
        grid.addWidget(self.state_label, 4, 1, alignment=Qt.AlignmentFlag.AlignRight)
        grid.addWidget(self.standby_label, 5, 0, 1, 2)
        grid.setRowStretch(1, 1)
        return panel

    def _build_transport(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("panel")
        lay = QHBoxLayout(bar)
        lay.setContentsMargins(10, 10, 10, 10)
        lay.setSpacing(8)

        def button(act: QAction, text: str, name: str = "transportButton") -> QPushButton:
            b = QPushButton(text)
            b.setObjectName(name)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # keyboard transport never "clicks" a button
            b.setToolTip(act.toolTip())
            b.clicked.connect(act.trigger)
            return b

        self.btn_prev = button(self.act_prev, "◀◀  PREV")
        self.btn_go = button(self.act_go, "GO", "goButton")
        self.btn_pause = button(self.act_play_pause, "▶ ❚❚  PLAY / PAUSE")
        self.btn_stop = button(self.act_stop, "■  STOP")
        self.btn_next = button(self.act_next, "NEXT  ▶▶")
        self.btn_panic = button(self.act_panic, "PANIC / FADE TO BLACK", "panicButton")
        lay.addWidget(self.btn_prev)
        lay.addWidget(self.btn_go, 2)
        lay.addWidget(self.btn_pause, 1)
        lay.addWidget(self.btn_stop, 1)
        lay.addWidget(self.btn_next)
        lay.addSpacing(24)
        lay.addWidget(self.btn_panic, 1)
        hint = self.key_hint = QLabel()
        hint.setObjectName("muted")
        hint.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        outer = QWidget()
        v = QVBoxLayout(outer)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(4)
        v.addWidget(bar)
        v.addWidget(hint)
        return outer

    # ============================================================ engine glue
    def _connect_engine(self) -> None:
        e = self.engine
        e.statusChanged.connect(self._on_status)
        e.cueStarted.connect(self._on_cue_state_changed)
        e.cueFinished.connect(self._on_cue_state_changed)
        e.autoContinue.connect(self._on_auto_continue)
        e.errorOccurred.connect(self._on_engine_error)
        e.groupStatusChanged.connect(self.group_strip.set_status)

    def _set_text(self, label: QLabel, text: str) -> None:
        if label.text() != text:
            label.setText(text)

    def _selected_cue(self) -> Cue | None:
        rows = self.table.selected_rows()
        cue = self.table_model.cue_at(rows[0]) if rows else None
        if cue is not None and not cue.is_playable:
            nxt = self.show_doc.cues.next_cue_after(cue.id)
            return nxt
        return cue

    def _on_status(self, st: PlaybackStatus) -> None:
        self._last_status = st
        self.countdown.feed(st)  # no-op unless enabled
        if self.web is not None:
            self.web.notify_state()  # coalesced; free when no browser is connected
        if st.active:
            if self.scrub.dragging and st.duration:  # follow the hand, not the decoder
                el = self.scrub.display_fraction * st.duration
                self._set_text(self.elapsed_label, format_timecode(el))
                self._set_text(self.remaining_label, "-" + format_timecode(st.duration - el))
            else:
                self._set_text(self.elapsed_label, format_timecode(st.elapsed or 0.0))
                if st.remaining is None:
                    self._set_text(self.remaining_label, "∞" if not st.loading else "--:--:--.--")
                else:
                    self._set_text(self.remaining_label, "-" + format_timecode(st.remaining))
                self.scrub.set_progress(st.progress)
            self.scrub.set_seekable(st.seekable)
            label = f"{st.cue_type.label.upper()}: {st.cue_name}" if st.cue_type else st.cue_name
            self._set_text(self.now_label, label)
            if st.panic:
                state = "PANIC — FADING TO BLACK"
            elif st.loading:
                state = "LOADING…"
            elif st.paused:
                state = "PAUSED"
            else:
                state = "PLAYING"
            extras = [x for x in (st.loop_label, f"{st.speed * 100:.0f}%" if st.speed != 1.0 else "") if x]
            if extras and not st.panic:
                state += " · " + " · ".join(extras)
        else:
            self._show_idle_position()
            self._set_text(self.now_label, "—")
            state = "IDLE"
        self._set_text(self.state_label, state)
        self._set_text(self.btn_pause, "▶  RESUME" if st.paused else "▶ ❚❚  PLAY / PAUSE")

        rem_state = ""
        if st.active and st.remaining is not None and not st.looping:
            rem_state = "critical" if st.remaining <= 5 else ("warn" if st.remaining <= 10 else "")
        if rem_state != self._remaining_state:
            self._remaining_state = rem_state
            self.remaining_label.setProperty("warn", rem_state == "warn")
            self.remaining_label.setProperty("critical", rem_state == "critical")
            self.remaining_label.style().unpolish(self.remaining_label)
            self.remaining_label.style().polish(self.remaining_label)

    def _show_idle_position(self) -> None:
        """Idle: the bar scrubs the selected cue to choose where it will start."""
        cue = self._selected_cue()
        dur = cue.duration if cue is not None else None
        frac = self._armed[1] if (self._armed and cue is not None and self._armed[0] == cue.id) else 0.0
        if self.scrub.dragging:
            frac = self.scrub.display_fraction
        if dur:
            self._set_text(self.elapsed_label, format_timecode(frac * dur))
            self._set_text(self.remaining_label, "-" + format_timecode((1 - frac) * dur))
        else:
            self._set_text(self.elapsed_label, format_timecode(0.0))
            self._set_text(self.remaining_label, format_timecode(0.0))
        self.scrub.set_seekable(bool(dur) and self.engine.available)
        self.scrub.set_progress(frac)

    def _on_scrub(self, fraction: float, exact: bool) -> None:
        self._last_seek = time.monotonic()
        if self._last_status.active:
            self.engine.seek_fraction(fraction, exact)
        else:
            cue = self._selected_cue()
            if cue is not None:
                self._armed = (cue.id, fraction) if fraction > 0 else None
                self._on_status(self._last_status)
                if exact and fraction > 0:
                    self.statusBar().showMessage(
                        f"'{cue.name}' will start at {format_timecode(fraction * (cue.duration or 0))} "
                        "— press Space to play it.", 5000)

    def _on_scrubbing_changed(self, active: bool) -> None:
        self._scrubbing = active
        if active:
            # Freeze the length once at press: the readouts then come from the cursor
            # alone, with no libmpv property reads while dragging.
            if self._last_status.active:
                self._scrub_duration = self._last_status.duration
            else:
                cue = self._selected_cue()
                self._scrub_duration = cue.duration if cue is not None else None
            if self._last_status.active:
                self.engine.set_scrubbing(True)
        else:
            self.engine.set_scrubbing(False)  # emits a fresh status after the exact seek
            if not self._last_status.active:
                self._on_status(self._last_status)

    def _on_scrub_drag(self, fraction: float) -> None:
        dur = self._scrub_duration
        if not dur:
            return
        el = fraction * dur
        self._set_text(self.elapsed_label, format_timecode(el))
        self._set_text(self.remaining_label, "-" + format_timecode(max(0.0, dur - el)))

    def _on_cue_state_changed(self, cue_id: str) -> None:
        self._web_cues_changed()
        self.table_model.refresh_cue(cue_id)

    def _on_engine_error(self, message: str) -> None:
        self.statusBar().showMessage(message, 10000)
        log.warning(message)

    def _on_auto_continue(self, cue_id: str) -> None:
        cue = self.show_doc.cues.get(cue_id)
        if cue is None or not self.engine.is_current(cue_id):
            return
        target = self.show_doc.cues.follow_target(cue)
        if target is not None:
            self._fire(target)

    # ---------------------------------------------------------------- preview
    def _update_preview(self) -> None:
        if not self.isVisible() or self.isMinimized():
            return
        eng = self.engine
        card = self.preview_output.compositor.test_card is not None
        busy = eng.is_active or eng.is_animating or card
        now = time.monotonic()
        if not busy:
            if self._preview_idle_done:
                return  # nothing changes on air: no GPU readback at all
            self._preview_idle_done = True  # one last grab so the monitor shows black
        else:
            self._preview_idle_done = False
            recently_seeked = now - self._last_seek < 0.6
            if eng.is_paused and not eng.is_animating and not card and not recently_seeked:
                if now - self._last_preview < PREVIEW_PAUSED_INTERVAL_S:
                    return
        self._last_preview = now
        target = self.preview.contentsRect().size()
        dpr = self.preview.devicePixelRatioF()
        img: QImage = self.preview_output.compositor.grab_preview(QSize(int(target.width() * dpr), int(target.height() * dpr)))
        if img.isNull():
            return
        if img.width() > target.width() * dpr + 1 or img.height() > target.height() * dpr + 1:
            img = img.scaled(target * dpr, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation)
        pix = QPixmap.fromImage(img)
        pix.setDevicePixelRatio(dpr)
        self.preview.setPixmap(pix)

    def _on_tab_changed(self, index: int) -> None:
        if self.tabs.widget(index) is self._info_scroll:
            self._update_media_info()
            self._info_timer.start()
        else:
            self._info_timer.stop()

    def _update_media_info(self) -> None:
        current = self.engine.current_cue
        cue = current if current is not None else self._selected_cue()
        rows = self.table.selected_rows()
        selected = self.table_model.cue_at(rows[0]) if rows else None
        if selected is not None and selected.is_playable and current is None:
            cue = selected
        stats = self.engine.live_stats(cue.id) if cue is not None else None
        self.media_info.update_info(cue, stats, on_air=cue is not None and cue is current)

    # ============================================================== transport
    def go(self) -> None:
        now = time.monotonic()
        if now - self._last_go < GO_DEBOUNCE_S:
            return
        self._last_go = now
        cue = self.show_doc.cues.standby_cue
        if cue is None:
            self.statusBar().showMessage("End of cue list — nothing on standby.", 4000)
            return
        self._fire(cue)

    def play_pause(self) -> None:
        """Space: pause/resume what is on air, otherwise play the selected (or standby) cue."""
        if self.engine.is_active:
            self.engine.toggle_pause()
            return
        cue = self._selected_cue() or self.show_doc.cues.standby_cue
        if cue is None:
            self.statusBar().showMessage("Nothing selected to play.", 3000)
            return
        now = time.monotonic()
        if now - self._last_go < GO_DEBOUNCE_S:
            return
        self._last_go = now
        self._fire(cue)

    def fire_cue(self, cue: Cue) -> None:
        """Fire a specific cue (REST ``/api/cue/{n}/go``); standby moves past it."""
        self._fire(cue)

    def _fire(self, cue: Cue) -> None:
        if not cue.is_playable:
            return
        cues = self.show_doc.cues
        start = self._armed[1] if self._armed and self._armed[0] == cue.id else 0.0
        chain = cues.linked_chain(cue)
        if len(chain) > 1:  # "Fire with next": start every linked cue in sync
            items = [(c, cues.follow_target(c), start if c is cue else 0.0) for c in chain]
            ok = self.engine.go_linked(items)
        else:
            ok = self.engine.go(cue, cues.follow_target(cue), start_fraction=start)
        if ok:
            self._armed = None
            cues.advance_from(chain[-1].id)
            self._standby_changed()

    def stop(self) -> None:
        self.engine.stop()

    def toggle_pause(self) -> None:
        self.engine.toggle_pause()

    def panic(self) -> None:
        if self._any_test_card():
            self.toggle_test_card(False)
        self.engine.panic(self.show_doc.panic_fade)

    def previous_cue(self) -> None:
        self.show_doc.cues.step_standby(-1)
        self._standby_changed()

    def next_cue(self) -> None:
        self.show_doc.cues.step_standby(+1)
        self._standby_changed()

    def _set_standby(self, row: int) -> None:
        self.show_doc.cues.set_standby(row)
        self._standby_changed()

    def _standby_changed(self) -> None:
        self.table_model.refresh_all()
        cues = self.show_doc.cues
        cue = cues.standby_cue
        idx = cues.standby_index
        self._set_text(self.standby_label, f"NEXT: {cues.number_of(cue.id)}. {cue.name}" if cue else "NEXT: — (end of list)")
        if idx >= 0:
            self.table.scrollTo(self.table_model.index(idx, 0))
        self.table.apply_group_filter(self.group_strip.filter.currentData())  # rows may have changed
        self._web_cues_changed()

    # ============================================================== cue edits
    def _selected_insert_row(self) -> int:
        rows = self.table.selected_rows()
        return rows[-1] + 1 if rows else len(self.show_doc.cues)

    def add_media_dialog(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, "Add Media", "", MEDIA_FILTER)
        if paths:
            self.add_media(paths, self._selected_insert_row())

    def add_media(self, paths: list[str], row: int) -> None:
        cues, skipped = [], []
        for p in paths:
            if Path(p).is_dir():  # a dropped folder: add its media (sorted), one level deep
                p_list = sorted(str(c) for c in Path(p).iterdir() if cue_type_for_path(c) and c.is_file())
            else:
                p_list = [p]
            for item in p_list:
                if cue_type_for_path(item) is None or not Path(item).is_file():
                    skipped.append(Path(item).name)
                    continue
                cues.append(Cue.from_media(item))
        if not cues:
            if skipped:
                self.statusBar().showMessage(f"Unsupported file(s): {', '.join(skipped[:5])}", 6000)
            return
        new_rows = self.table_model.insert_cues(row, cues)
        self.table.select_rows(new_rows)
        self._mark_dirty()
        self._standby_changed()
        if find_ffprobe() is None:
            if not self._ffprobe_warned:
                self._ffprobe_warned = True
                QMessageBox.information(
                    self, "ffprobe not found",
                    "FFmpeg's ffprobe was not found, so durations and resolutions can't be read "
                    "until a cue is played.\n\nInstall FFmpeg (it must be on PATH) or copy "
                    f"ffprobe into:\n{bin_dir()}",
                )
        else:
            for cue in cues:
                self._pool.start(_ProbeTask(cue.id, cue.media_path, self._probe_signals))
        msg = f"Added {len(cues)} cue(s)."
        if skipped:
            msg += f" Skipped unsupported: {', '.join(skipped[:5])}"
        self.statusBar().showMessage(msg, 5000)

    def _on_probed(self, cue_id: str, meta: MediaMetadata | None) -> None:
        cue = self.show_doc.cues.get(cue_id)
        if cue is None or meta is None:
            return
        cue.media = meta
        cue.trim = cue.trim.clamped(meta.duration)
        if cue.cue_type is CueType.VIDEO and not meta.has_video and meta.has_audio:
            cue.cue_type = CueType.AUDIO
        if len(meta.audio_tracks) > 1:
            cue.ensure_track_settings()  # multi-track file: explicit per-track choices
        self.table_model.refresh_cue(cue_id)
        if self.inspector.cue is cue:
            self.inspector.set_cue(cue, self.show_doc.cues)

    def add_blackout(self) -> None:
        self._insert_simple(Cue.blackout())

    def add_pause(self) -> None:
        self._insert_simple(Cue.pause())

    def add_separator(self) -> None:
        name, ok = QInputDialog.getText(self, "Add Separator", "Section name:", text="ACT 1")
        if ok:
            self._insert_simple(Cue.separator(name.strip() or "SECTION"))

    def _insert_simple(self, cue: Cue) -> None:
        rows = self.table_model.insert_cues(self._selected_insert_row(), [cue])
        self.table.select_rows(rows)
        self._mark_dirty()
        self._standby_changed()

    def remove_selected(self) -> None:
        rows = self.table.selected_rows()
        if not rows:
            return
        live = self.engine.current_cue
        if live is not None and any(self.table_model.cue_at(r) is live for r in rows):
            self.statusBar().showMessage("Removed a cue that is still on air; it keeps playing until stopped.", 5000)
        for cue in self.table_model.remove_rows(rows):
            self.thumbs.forget(cue.id)
        self.show_doc.cues.prune_goto_targets()
        self._mark_dirty()
        self._standby_changed()
        self._on_selection_changed()

    def _on_files_dropped(self, paths: list[str], row: int) -> None:
        shows = [p for p in paths if p.lower().endswith(FILE_EXTENSION)]
        media = [p for p in paths if not p.lower().endswith(FILE_EXTENSION)]
        if media:
            self.add_media(media, row)
        if shows and self._confirm_discard():
            self.open_show(Path(shows[0]))

    def _on_rows_moved(self, new_rows: list[int]) -> None:
        self.table.select_rows(new_rows)
        self._mark_dirty()
        self._standby_changed()

    def _on_selection_changed(self, *_args) -> None:
        rows = self.table.selected_rows()
        cue = self.table_model.cue_at(rows[0]) if rows else None
        self.inspector.set_cue(cue, self.show_doc.cues)
        if self._armed and (cue is None or cue.id != self._armed[0]):
            self._armed = None
        if not self._last_status.active:
            self._on_status(self._last_status)
        if self._info_timer.isActive():
            self._update_media_info()

    def _on_cue_edited(self, cue_id: str) -> None:
        self.table_model.refresh_all()  # names/numbers may appear in other rows' Goto labels
        self._mark_dirty()
        cue = self.show_doc.cues.get(cue_id)
        if cue is not None and cue.cue_type is CueType.SEPARATOR:
            self._standby_changed()

    def _choose_thumbnail(self, cue_id: str) -> None:
        cue = self.show_doc.cues.get(cue_id)
        if cue is None:
            return
        start = str(Path(cue.media_path).parent) if cue.media_path else ""
        path, _ = QFileDialog.getOpenFileName(self, f"Custom Thumbnail for '{cue.name}'", start, IMAGE_FILTER)
        if path:
            cue.thumbnail_path = path
            self._thumbnail_changed(cue)

    def _clear_thumbnail(self, cue: Cue) -> None:
        cue.thumbnail_path = None
        self._thumbnail_changed(cue)

    def _thumbnail_changed(self, cue: Cue) -> None:
        self.table_model.refresh_cue(cue.id)
        if self.inspector.cue is cue:
            self.inspector.set_cue(cue, self.show_doc.cues)
        self._mark_dirty()

    def _table_context_menu(self, pos: QPoint) -> None:
        index = self.table.indexAt(pos)
        menu = QMenu(self)
        if index.isValid():
            row = index.row()
            cue = self.table_model.cue_at(row)
            if cue is not None and cue.is_playable:
                menu.addAction("Set as Standby", lambda: self._set_standby(row))
                fire = menu.addAction("Play Now", lambda: self._fire(cue))
                fire.setEnabled(self.engine.available)
                menu.addSeparator()
                menu.addAction("Set Custom Thumbnail…", lambda: self._choose_thumbnail(cue.id))
                clear = menu.addAction("Clear Custom Thumbnail", lambda: self._clear_thumbnail(cue))
                clear.setEnabled(bool(cue.thumbnail_path))
                menu.addSeparator()
            menu.addAction(self.act_remove)
            menu.addSeparator()
        menu.addAction(self.act_add_media)
        menu.addAction(self.act_add_blackout)
        menu.addAction(self.act_add_pause)
        menu.addAction(self.act_add_separator)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    # ================================================================= output
    def _screen_label(self, screen: QScreen, number: int) -> str:
        g = screen.geometry()
        primary = " (primary)" if screen is QGuiApplication.primaryScreen() else ""
        return f"Display {number}: {screen.name()} — {g.width()}×{g.height()}{primary}"

    def _rebuild_output_selector(self, *_args) -> None:
        self.preview_combo.blockSignals(True)
        self.preview_combo.clear()
        for o in self.show_doc.outputs:
            self.preview_combo.addItem(o.name, o.id)
        self.preview_combo.setCurrentIndex(max(0, self.preview_combo.findData(self._preview_id)))
        self.preview_combo.setVisible(len(self.show_doc.outputs) > 1)
        self.preview_combo.blockSignals(False)
        current = self.preview_output.screen_name if self.outputs else None
        self.output_combo.blockSignals(True)
        self.output_combo.clear()
        self.output_combo.addItem("Windowed (Test Mode)", None)
        for i, screen in enumerate(QGuiApplication.screens(), start=1):
            self.output_combo.addItem(self._screen_label(screen, i), screen.name())
        idx = self.output_combo.findData(current) if current else 0
        self.output_combo.setCurrentIndex(max(0, idx))
        self.output_combo.blockSignals(False)

    def _on_preview_combo(self, index: int) -> None:
        self._preview_id = self.preview_combo.itemData(index) or self.show_doc.main_output.id
        self._preview_idle_done = False
        self._rebuild_output_selector()

    def _on_screen_removed(self, screen: QScreen) -> None:
        for win in self.outputs.values():
            if win.screen_name == screen.name():
                win.show_windowed(list(self.outputs).index(win.output_id))
                self.statusBar().showMessage(
                    f"Display '{screen.name()}' disconnected — '{win.name}' moved to windowed test mode.", 10000
                )
        QTimer.singleShot(0, self._rebuild_output_selector)

    def _on_output_combo(self, index: int) -> None:
        self._assign_output(self.output_combo.itemData(index), self._preview_id)

    def _assign_output(self, screen_name: str | None, output_id: str | None = None) -> None:
        """Send an output (default: the main one) to a display, or windowed."""
        cfg = self.show_doc.output(output_id) or self.show_doc.main_output
        win = self.outputs.get(cfg.id)
        if win is None:
            return
        screen = next((s for s in QGuiApplication.screens() if s.name() == screen_name), None)
        if screen_name is None or screen is None:
            win.show_windowed(list(self.outputs).index(cfg.id))
        else:
            if len(QGuiApplication.screens()) == 1:
                ok = QMessageBox.question(
                    self, "Fullscreen on operator display?",
                    "Only one display is connected. Sending an output fullscreen will cover "
                    "this console (Esc twice / F12 still work; use the Outputs menu to return).\n\n"
                    "Continue?",
                )
                if ok != QMessageBox.StandardButton.Yes:
                    self._rebuild_output_selector()
                    return
            other = next((w for w in self.outputs.values() if w is not win and w.screen_name == screen.name()), None)
            if other is not None:  # one fullscreen output per display: the other goes windowed
                other.show_windowed(list(self.outputs).index(other.output_id))
                oc = self.show_doc.output(other.output_id)
                if oc is not None:
                    oc.screen_name = None
            win.show_on_screen(screen)
            self.activateWindow()
        new = screen_name if screen else None
        if cfg.screen_name != new:
            cfg.screen_name = new
            self.show_doc.normalise()
            self._mark_dirty()
        self._rebuild_output_selector()

    def _sync_outputs(self, warn_missing: bool = False) -> None:
        """Create / rename / place / remove output windows to match the show."""
        show = self.show_doc
        wanted = [o.id for o in show.outputs]
        for oid in [k for k in self.outputs if k not in wanted]:
            win = self.outputs.pop(oid)
            win.compositor.set_test_card(None)
            win.compositor.release()
            self.hub.forget_output(oid)
            win.allow_close()
            win.close()
            win.deleteLater()
        missing = []
        for index, cfg in enumerate(show.outputs):
            win = self.outputs.get(cfg.id)
            if win is None:
                win = OutputWindow(self.engine, self.hub, cfg.id, cfg.name, show.instance_name)
                self.outputs[cfg.id] = win
            win.set_names(cfg.name, show.instance_name)
            screen = next((s for s in QGuiApplication.screens() if s.name() == cfg.screen_name), None)
            if cfg.screen_name and screen is None:
                missing.append(f"{cfg.name} ({cfg.screen_name})")
            if screen is not None and len(QGuiApplication.screens()) > 1:
                if win.screen_name != screen.name() or not win.isVisible():
                    win.show_on_screen(screen)
            elif not win.is_windowed or not win.isVisible():
                win.show_windowed(index)
            card = show.test_card if cfg.test_card else None
            if (win.compositor.test_card is None) != (card is None):
                win.compositor.set_test_card(card)
        # Keep the dict in show order (main first).
        self.outputs = {oid: self.outputs[oid] for oid in wanted}
        if self._preview_id not in self.outputs:
            self._preview_id = show.main_output.id
        self._sync_card_buttons()
        self._rebuild_output_selector()
        self.activateWindow()
        if missing and warn_missing:
            self.statusBar().showMessage(
                "Saved display not connected — using windowed mode for: " + ", ".join(missing), 8000)

    def _populate_output_menu(self) -> None:
        m = self.output_menu
        m.clear()
        m.addAction(self.act_configure_outputs)
        m.addSeparator()
        screens = QGuiApplication.screens()
        for cfg in self.show_doc.outputs:
            win = self.outputs.get(cfg.id)
            if win is None:
                continue
            sub = m.addMenu(f"{cfg.name}  —  {win.screen_name or 'Windowed'}")
            windowed = sub.addAction("Windowed Test Mode")
            windowed.setCheckable(True)
            windowed.setChecked(win.is_windowed)
            windowed.triggered.connect(lambda _c=False, oid=cfg.id: self._assign_output(None, oid))
            sub.addSeparator()
            for i, screen in enumerate(screens, start=1):
                act = sub.addAction(self._screen_label(screen, i))
                act.setCheckable(True)
                act.setChecked(win.screen_name == screen.name())
                act.triggered.connect(lambda _c=False, n=screen.name(), oid=cfg.id: self._assign_output(n, oid))
            sub.addSeparator()
            card = sub.addAction("Test Card")
            card.setCheckable(True)
            card.setChecked(win.compositor.test_card is not None)
            card.triggered.connect(lambda on, oid=cfg.id: self.set_output_test_card(oid, on))
        m.addSeparator()
        m.addAction(self.act_test_card)
        m.addAction(self.act_test_card_settings)
        m.addSeparator()
        m.addAction(self.act_output_show)

    def _raise_output(self) -> None:
        for win in self.outputs.values():
            if win.isMinimized():
                if win.is_windowed:
                    win.showNormal()
                else:
                    win.showFullScreen()
            win.show()
            win.raise_()

    def _any_test_card(self) -> bool:
        return any(w.compositor.test_card is not None for w in self.outputs.values())

    def _sync_card_buttons(self) -> None:
        on = self._any_test_card()
        self.card_btn.setChecked(on)
        self.act_test_card.setChecked(on)
        self._preview_idle_done = False

    def set_output_test_card(self, output_id: str, on: bool) -> None:
        cfg = self.show_doc.output(output_id)
        win = self.outputs.get(output_id)
        if cfg is None or win is None:
            return
        cfg.test_card = on
        win.compositor.set_test_card(self.show_doc.test_card if on else None)
        self._sync_card_buttons()

    def toggle_test_card(self, checked: bool | None = None) -> None:
        # Button/action signals pass their new checked state; None means "toggle".
        on = (not self._any_test_card()) if checked is None else bool(checked)
        for oid in list(self.outputs):
            self.set_output_test_card(oid, on)
        self.statusBar().showMessage("Test card ON — every output shows its test card." if on else "Test cards off.", 4000)

    def edit_test_card(self) -> None:
        dlg = TestCardDialog(self.show_doc.test_card, self)
        if dlg.exec():
            self.show_doc.test_card = dlg.settings()
            self._mark_dirty()
            for win in self.outputs.values():
                if win.compositor.test_card is not None:
                    win.compositor.set_test_card(self.show_doc.test_card)

    def configure_outputs(self) -> None:
        dlg = OutputManagerDialog(self.show_doc, self.engine.audio_devices(), self)
        dlg.applied.connect(self._on_routing_applied)
        dlg.exec()

    def _on_routing_applied(self) -> None:
        self._mark_dirty()
        self._refresh_routing()
        self._sync_outputs()
        self.engine.frameDirty.emit()  # layouts changed: recomposite now
        self._sync_decklink()
        self.statusBar().showMessage(
            f"Outputs updated — {len(self.show_doc.outputs)} output(s), {len(self.show_doc.groups)} group(s), "
            f"{self.show_doc.group_mode.label} mode.", 6000)

    def _refresh_routing(self) -> None:
        """Push the show's groups / outputs to the engine, table, strip and inspector."""
        show = self.show_doc
        self.engine.configure(show)
        self.table_model.group_lookup = show.group
        self.table_model.output_name = lambda oid: (show.output(oid).name if show.output(oid) else None)
        self.table_model.refresh_all()
        self.group_strip.set_groups(show.groups)
        for gid in show.groups:
            self.group_strip.set_status(gid.id, self.engine.group_status(gid.id))
        self.inspector.set_context(show, self.engine.audio_devices())
        self._update_title()

    # ============================================================ show files
    def _set_show(self, show: Show, path: Path | None) -> None:
        self.engine.hard_stop()
        show.cues.reset_states()
        self.show_doc = show
        self.show_path = path
        self._armed = None
        self.thumbs.clear()
        self.table_model.set_cue_list(show.cues)
        self.inspector.set_cue(None, show.cues)
        self._dirty = False
        self._refresh_routing()
        self._standby_changed()
        self._sync_outputs(warn_missing=True)
        self._sync_decklink()

    def _mark_dirty(self) -> None:
        self._web_cues_changed()
        if not self._dirty:
            self._dirty = True
            self._update_title()

    def _update_title(self) -> None:
        name = self.show_path.stem if self.show_path else self.show_doc.name
        instance = self.show_doc.instance_name
        suffix = __app_name__ if instance == __app_name__ else f"{instance} ({__app_name__})"
        self.setWindowTitle(f"{name}[*] — {suffix}")
        self.setWindowModified(self._dirty)

    def _confirm_discard(self) -> bool:
        if not self._dirty:
            return True
        res = QMessageBox.warning(
            self, "Unsaved changes", "The current show has unsaved changes. Save them first?",
            QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
        )
        if res == QMessageBox.StandardButton.Save:
            return self.save_show()
        return res == QMessageBox.StandardButton.Discard

    def new_show(self) -> None:
        if self._confirm_discard():
            self._set_show(Show(), None)

    def open_show_dialog(self) -> None:
        if not self._confirm_discard():
            return
        start = str(self.show_path.parent) if self.show_path else ""
        path, _ = QFileDialog.getOpenFileName(self, "Open Show", start, FILE_FILTER)
        if path:
            self.open_show(Path(path))

    def _populate_recent_menu(self) -> None:
        m = self.recent_menu
        m.clear()
        self.recent.prune_missing()  # moved / deleted shows drop off the list
        paths = self.recent.paths()
        for i, p in enumerate(paths, start=1):
            label = f"&{i % 10}  {Path(p).name}" if i <= 10 else Path(p).name
            act = m.addAction(label)
            act.setToolTip(p)
            act.setStatusTip(p)
            act.triggered.connect(lambda _c=False, path=p: self.open_recent(path))
        if not paths:
            empty = m.addAction("(No recent shows)")
            empty.setEnabled(False)
        m.addSeparator()
        clear = m.addAction("Clear Recent", self.clear_recent)
        clear.setEnabled(bool(paths))

    def open_recent(self, path: str) -> None:
        if not Path(path).is_file():
            self.recent.remove(path)
            QMessageBox.warning(self, "Show not found", f"This show no longer exists and was removed from the list:\n{path}")
            return
        if self._confirm_discard():
            self.open_show(Path(path))

    def clear_recent(self) -> None:
        self.recent.clear()
        self.statusBar().showMessage("Recent shows cleared.", 3000)

    def open_show(self, path: Path) -> bool:
        try:
            show = load_show(path)
        except ShowFileError as exc:
            QMessageBox.critical(self, "Could not open show", str(exc))
            return False
        self._set_show(show, path)
        self.recent.add(path)
        playable = len(show.cues.playable_cues())
        missing = sum(1 for c in show.cues if c.media_missing)
        msg = f"Opened {path.name} — {playable} cue(s)."
        if missing:
            msg += f" ⚠ {missing} media file(s) missing."
        self.statusBar().showMessage(msg, 8000)
        return True

    def save_show(self) -> bool:
        if self.show_path is None:
            return self.save_show_as()
        return self._write_show(self.show_path)

    def save_show_as(self) -> bool:
        start = str(self.show_path) if self.show_path else f"{self.show_doc.name}{FILE_EXTENSION}"
        path, _ = QFileDialog.getSaveFileName(self, "Save Show As", start, FILE_FILTER)
        if not path:
            return False
        return self._write_show(Path(path))

    def _write_show(self, path: Path) -> bool:
        if self.show_path is None or path != self.show_path:
            self.show_doc.name = path.stem
        try:
            written = save_show(self.show_doc, path)
        except ShowFileError as exc:
            QMessageBox.critical(self, "Could not save show", str(exc))
            return False
        self.show_path = written
        self.recent.add(written)
        self._dirty = False
        self._update_title()
        self.statusBar().showMessage(f"Saved {written}", 5000)
        return True

    def open_paths(self, paths: list[str]) -> None:
        """Files passed on the command line or forwarded by a second instance."""
        shows = [p for p in paths if p.lower().endswith(FILE_EXTENSION)]
        media = [p for p in paths if p and not p.lower().endswith(FILE_EXTENSION)]
        if shows and self._confirm_discard():
            self.open_show(Path(shows[0]))
        if media:
            self.add_media(media, len(self.show_doc.cues))

    # ================================================================= dialogs
    def _open_bin_dir(self) -> None:
        d = bin_dir()
        d.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(d)))

    def show_libmpv_help(self) -> None:
        st = self.engine.libmpv_status
        state = (
            f"✔ libmpv loaded from:\n{st.library_path}"
            if st.available else f"✘ {st.error}\n\n{st.help_text()}"
        )
        box = QMessageBox(self)
        box.setWindowTitle("Video Engine (libmpv) Setup")
        box.setIcon(QMessageBox.Icon.Information if st.available else QMessageBox.Icon.Warning)
        box.setText(state)
        box.setDetailedText("Searched:\n" + "\n".join(str(p) for p in st.searched))
        open_btn = box.addButton("Open assets/bin Folder", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        if box.clickedButton() is open_btn:
            self._open_bin_dir()

    def show_about(self) -> None:
        QMessageBox.about(
            self, f"About {__app_name__}",
            f"<h3>{__app_name__} {__version__}</h3>"
            f"<p>Live-event media &amp; video cue playback.<br>{__org_domain__}</p>"
            "<p>Playback powered by libmpv. UI by Qt (PySide6).</p>",
        )

    # ============================================================ drag & drop
    def dragEnterEvent(self, event) -> None:  # noqa: N802
        if local_paths(event.mimeData()):
            event.setDropAction(external_drop_action(event))
            event.accept()
        else:
            event.ignore()

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        self.dragEnterEvent(event)

    def dropEvent(self, event) -> None:  # noqa: N802
        paths = local_paths(event.mimeData())
        if not paths:
            event.ignore()
            return
        event.setDropAction(external_drop_action(event))  # never "move": Explorer would delete the files
        event.accept()
        self._on_files_dropped(paths, len(self.show_doc.cues))

    # ========================================================= show control
    def _web_cues_changed(self) -> None:
        if self.web is not None:
            self.web.notify_cues()
            self.web.notify_state()

    def _sync_show_control_actions(self) -> None:
        running = self.web is not None and self.web.listening
        self.act_web.setChecked(running)
        self.act_copy_url.setEnabled(running)
        self.act_countdown.setChecked(self.countdown.active)

    def _start_web(self, quiet: bool = False) -> bool:
        self._stop_web()
        server = ShowControlServer(self.controller, self.web_settings, self)
        if not server.start():
            msg = f"Web server could not start on port {self.web_settings.port}: {server.error}"
            self.statusBar().showMessage(msg, 10000)
            if not quiet:
                QMessageBox.warning(self, "Web Server", msg + "\n\nChoose another port in Show Control Settings.")
            server.deleteLater()
            self._update_web_ui()
            return False
        server.clientsChanged.connect(lambda _n: self._update_web_ui())
        server.commandReceived.connect(lambda path: self.statusBar().showMessage(f"Remote command: {path}", 3000))
        self.web = server
        self._update_web_ui()
        self.statusBar().showMessage(f"Web server on {server.urls('/countdown')[0]}", 8000)
        return True

    def _stop_web(self) -> None:
        if self.web is not None:
            self.web.stop()
            self.web.deleteLater()
            self.web = None
        self._update_web_ui()

    def _update_web_ui(self) -> None:
        running = self.web is not None and self.web.listening
        self.web_btn.blockSignals(True)
        self.web_btn.setChecked(running)
        self.web_btn.blockSignals(False)
        if running:
            n = len(self.web.clients)
            self.web_status.setText(f"🌐 :{self.web.port} · {n} viewer{'s' if n != 1 else ''}")
            self.web_status.setToolTip("\n".join(self.web.urls("/countdown")))
        else:
            self.web_status.setText("")

    def toggle_web_server(self, checked: bool | None = None) -> None:
        want = (self.web is None) if checked is None or not isinstance(checked, bool) else checked
        self.web_settings.enabled = want
        save_json_setting(self.app_settings, KEY_WEB, self.web_settings.to_dict())
        if want:
            self._start_web()
        else:
            self._stop_web()
            self.statusBar().showMessage("Web server stopped.", 4000)

    def copy_countdown_url(self) -> None:
        if self.web is not None and self.web.listening:
            url = self.web.urls("/countdown")[0]
            QGuiApplication.clipboard().setText(url)
            self.statusBar().showMessage(f"Copied {url}", 4000)

    def toggle_audio_countdown(self, checked: bool | None = None) -> None:
        settings = CountdownSettings.from_dict(self.countdown_saved.to_dict())
        settings.enabled = (not self.countdown.active) if not isinstance(checked, bool) else checked
        self._apply_countdown(settings)
        if settings.enabled and not settings.audio_device:
            self.statusBar().showMessage("Audio countdown uses the system default device — choose a separate "
                                         "cue / comms output in Show Control Settings.", 8000)

    def _apply_countdown(self, settings: CountdownSettings) -> None:
        self.countdown_saved = settings
        save_json_setting(self.app_settings, KEY_COUNTDOWN, settings.to_dict())
        self.countdown.apply(settings)

    def show_control_dialog(self, tab: int = 0) -> None:
        ShowControlDialog(self, tab).exec()

    def apply_show_control(self, web: ServerSettings, countdown: CountdownSettings, decklink: dict) -> None:
        restart = web.to_dict() != self.web_settings.to_dict() or (web.enabled and self.web is None)
        self.web_settings = web
        save_json_setting(self.app_settings, KEY_WEB, web.to_dict())
        if not web.enabled:
            self._stop_web()
        elif restart:
            self._start_web()
        else:
            self.web.settings = self.web.handler.settings = web
        if countdown.to_dict() != self.countdown_saved.to_dict() or countdown.enabled != self.countdown.active:
            self._apply_countdown(countdown)
        changed = False
        for out in self.show_doc.outputs:
            cfg = decklink.get(out.id)
            if cfg is not None and cfg.to_dict() != out.decklink.to_dict():
                out.decklink = cfg
                changed = True
        if changed:
            self._mark_dirty()
            self._sync_decklink()

    def _sync_decklink(self) -> None:
        """Attach / detach DeckLink sinks. No-op (no driver calls) while nothing is enabled."""
        for oid, win in self.outputs.items():
            out = self.show_doc.output(oid)
            cfg = out.decklink if out is not None else None
            if cfg is None or not cfg.enabled:
                if win.compositor.sink is not None:
                    win.compositor.set_sink(None)
                continue
            key = tuple(sorted(cfg.to_dict().items()))
            if win.compositor.sink is not None and getattr(win, "_decklink_key", None) == key:
                continue
            sink = self.decklink.open(cfg)
            win._decklink_key = key if sink is not None else None
            win.compositor.set_sink(sink)
            if sink is None:
                self.statusBar().showMessage(f"{out.name}: DeckLink unavailable — {self.decklink.status().message}",
                                             8000)

    # ------------------------------------------------------------ shortcuts
    def shortcuts_dialog(self) -> None:
        dlg = ShortcutsDialog(self.shortcuts, self)
        if dlg.exec():
            self.reload_shortcuts()
            self.statusBar().showMessage(f"Keyboard profile: {self.shortcuts.active_name}", 5000)

    def reload_shortcuts(self) -> None:
        self.keymap = self.shortcuts.active.keymap()
        self._apply_shortcut_hints()

    def _apply_shortcut_hints(self) -> None:
        prof = self.shortcuts.active
        for cmd, act in (("go", self.act_go), ("play_pause", self.act_play_pause), ("stop", self.act_stop),
                         ("previous_cue", self.act_prev), ("next_cue", self.act_next), ("panic", self.act_panic)):
            base = act.text().split("\t")[0]
            hint = prof.hint(cmd)
            act.setText(f"{base}\t{hint}" if hint else base)
        bits = [f"{prof.hint(c)} {label}" for c, label in (("go", "GO"), ("play_pause", "PLAY/PAUSE"), ("stop", "STOP"),
                                                           ("previous_cue", "PREV"), ("next_cue", "NEXT"),
                                                           ("panic", "PANIC")) if prof.hint(c)]
        self.key_hint.setText(" · ".join(bits) + f"   [{prof.name}]")

    # ------------------------------------------------------------ bundles
    def export_bundle_dialog(self) -> None:
        if self._bundle_worker is not None:
            return
        show = self.show_doc
        mapping, missing = plan_bundle(show)
        if not mapping:
            QMessageBox.information(self, "Export Portable Bundle", "This show references no media files.")
            return
        name = self.show_path.stem if self.show_path else show.name
        name, ok = QInputDialog.getText(self, "Export Portable Bundle", "Bundle (folder) name:", text=name)
        if not ok or not name.strip():
            return
        start = str(self.show_path.parent) if self.show_path else ""
        dest = QFileDialog.getExistingDirectory(self, "Export Bundle Into Folder", start)
        if not dest:
            return
        if missing:
            res = QMessageBox.warning(
                self, "Export Portable Bundle",
                f"{len(missing)} referenced file(s) are missing and will not be included:\n\n"
                + "\n".join(Path(m).name for m in missing[:10]) + ("\n…" if len(missing) > 10 else ""),
                QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
            if res != QMessageBox.StandardButton.Ok:
                return
        if self.engine.is_active:
            self.statusBar().showMessage("Exporting while on air: copying runs in the background.", 6000)
        import copy  # noqa: PLC0415

        worker = BundleExportWorker(copy.deepcopy(show), Path(dest), name.strip())
        target = Path(dest) / name.strip()
        if target.exists() and any(target.iterdir()):
            QMessageBox.warning(self, "Export Portable Bundle", f"{target} already exists and is not empty.")
            return
        dlg = QProgressDialog("Copying media…", "Cancel", 0, 1000, self)
        dlg.setWindowTitle("Export Portable Bundle")
        dlg.setMinimumDuration(0)
        dlg.setWindowModality(Qt.WindowModality.WindowModal)
        dlg.canceled.connect(worker.cancel)

        def progress(done: int, total: int, fname: str) -> None:
            dlg.setValue(int(done * 1000 / max(1, total)))
            dlg.setLabelText(f"Copying {fname}\n{done / 1e6:,.0f} of {total / 1e6:,.0f} MB")

        def finished(result) -> None:
            dlg.reset()
            self._bundle_worker = None
            extra = f"\n\n{len(result.missing)} missing file(s) were skipped." if result.missing else ""
            QMessageBox.information(self, "Export Portable Bundle",
                                    f"Bundle written:\n{result.show_path}\n\n{len(result.copied)} file(s), "
                                    f"{result.total_bytes / 1e6:,.1f} MB.{extra}")

        def failed(message: str) -> None:
            dlg.reset()
            self._bundle_worker = None
            QMessageBox.critical(self, "Export Portable Bundle", message)

        def cancelled() -> None:
            dlg.reset()
            self._bundle_worker = None
            self.statusBar().showMessage("Bundle export cancelled; partial files removed.", 6000)

        worker.progress.connect(progress, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(finished, Qt.ConnectionType.QueuedConnection)
        worker.failed.connect(failed, Qt.ConnectionType.QueuedConnection)
        worker.cancelled.connect(cancelled, Qt.ConnectionType.QueuedConnection)
        self._bundle_worker = worker
        worker.start()

    # ================================================================ closing
    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802
        if not self._confirm_discard():
            event.ignore()
            return
        QApplication.instance().removeEventFilter(self._keys)
        if self._bundle_worker is not None:
            self._bundle_worker.cancel()
        self._stop_web()
        self.countdown.shutdown()
        for win in self.outputs.values():
            win.compositor.set_sink(None)
        self._preview_timer.stop()
        self._info_timer.stop()
        self.engine.hard_stop()
        for win in self.outputs.values():
            win.compositor.set_test_card(None)
            win.compositor.release()
        self.hub.release()  # render contexts must go before mpv is terminated
        self.engine.shutdown()
        for win in self.outputs.values():
            win.allow_close()
            win.close()
        event.accept()
        QApplication.instance().quit()
