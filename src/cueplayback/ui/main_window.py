"""Operator console: cue list, inspector, transport, confidence preview, output routing."""

from __future__ import annotations

import logging
import time
from pathlib import Path

from PySide6.QtCore import QObject, QPoint, QRunnable, QSize, Qt, QThreadPool, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QAction,
    QCloseEvent,
    QDesktopServices,
    QGuiApplication,
    QImage,
    QKeySequence,
    QPixmap,
    QScreen,
)
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from cueplayback import __app_name__, __org_domain__, __version__
from cueplayback.core.cue_model import (
    MAX_FADE_SECONDS,
    MEDIA_EXTENSIONS,
    Cue,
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
from cueplayback.core.playback_engine import PlaybackEngine, PlaybackStatus
from cueplayback.core.show_serializer import FILE_EXTENSION, FILE_FILTER, ShowFileError, load_show, save_show
from cueplayback.ui import styles
from cueplayback.ui.cue_table import CueTableModel, CueTableView
from cueplayback.ui.output_window import OutputWindow
from cueplayback.utils.media_probe import find_ffprobe, probe_media_safe
from cueplayback.utils.paths import bin_dir, expected_libmpv_name

log = logging.getLogger(__name__)

PREVIEW_FPS = 10
GO_DEBOUNCE_S = 0.25  # swallow key auto-repeat / accidental double GO
MEDIA_FILTER = "Media files (" + " ".join(f"*{e}" for e in sorted(MEDIA_EXTENSIONS)) + ");;All files (*)"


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
        self.signals.probed.emit(self.cue_id, probe_media_safe(self.path))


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


class InspectorPanel(QGroupBox):
    cueEdited = Signal(str)  # cue id

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__("Cue Inspector", parent)
        self._cue: Cue | None = None
        self._loading = False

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

        self.transition_combo = QComboBox()
        for t in TransitionType:
            self.transition_combo.addItem(t.label, t)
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
            self.follow_combo.addItem(fa.label, fa)

        form = QFormLayout(self)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        form.setHorizontalSpacing(12)
        form.setVerticalSpacing(8)
        form.addRow("Name", self.name_edit)
        form.addRow("Type", self.type_label)
        form.addRow("File", self.file_label)
        form.addRow("Media", self.media_label)
        form.addRow("Trim In", self._with_tc(self.trim_in, self.trim_in_tc))
        form.addRow("Trim Out", self._with_tc(self.trim_out, self.trim_out_tc))
        form.addRow("Hold", self.hold)
        form.addRow("Transition", self.transition_combo)
        form.addRow("Fade In", self.fade_in)
        form.addRow("Fade Out", self.fade_out)
        form.addRow("Volume", self._with_label(self.volume, self.volume_label))
        form.addRow("Opacity", self._with_label(self.opacity, self.opacity_label))
        form.addRow("Follow Action", self.follow_combo)

        self.name_edit.editingFinished.connect(self._apply_name)
        self.trim_in.valueChanged.connect(self._apply_trim_in)
        self.trim_out.valueChanged.connect(self._apply_trim_out)
        self.hold.valueChanged.connect(self._apply_hold)
        self.transition_combo.currentIndexChanged.connect(self._apply_transition)
        self.fade_in.valueChanged.connect(self._apply_transition)
        self.fade_out.valueChanged.connect(self._apply_transition)
        self.volume.valueChanged.connect(self._apply_volume)
        self.opacity.valueChanged.connect(self._apply_opacity)
        self.follow_combo.currentIndexChanged.connect(self._apply_follow)
        self.set_cue(None)

    @staticmethod
    def _with_tc(spin: QWidget, label: QLabel) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(spin, 1)
        lay.addWidget(label)
        return w

    @staticmethod
    def _with_label(slider: QSlider, label: QLabel) -> QWidget:
        w = QWidget()
        lay = QHBoxLayout(w)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(slider, 1)
        lay.addWidget(label)
        return w

    @property
    def cue(self) -> Cue | None:
        return self._cue

    def set_cue(self, cue: Cue | None) -> None:
        self._cue = cue
        self._loading = True
        try:
            editors = (
                self.name_edit, self.trim_in, self.trim_out, self.hold, self.transition_combo,
                self.fade_in, self.fade_out, self.volume, self.opacity, self.follow_combo,
            )
            if cue is None:
                for w in editors:
                    w.setEnabled(False)
                self.name_edit.setText("")
                self.type_label.setText("No cue selected")
                self.file_label.setText("—")
                self.media_label.setText("—")
                return
            timed = cue.cue_type in (CueType.VIDEO, CueType.AUDIO)
            self.name_edit.setEnabled(True)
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
                (f"{format_timecode(dur)} · " if dur else "") + cue.media.summary() if cue.is_media else "—"
            )

            max_t = dur if (timed and dur) else 86400.0
            for spin in (self.trim_in, self.trim_out):
                spin.setEnabled(timed)
                spin.setMaximum(max_t)
            self.trim_in.setValue(cue.trim.in_point)
            self.trim_out.setValue(cue.trim.out_point or 0.0)
            self._update_tc_labels()

            self.hold.setEnabled(not timed)
            self.hold.setValue(cue.hold_duration)

            self.transition_combo.setEnabled(cue.cue_type is not CueType.PAUSE)
            self.transition_combo.setCurrentIndex(self.transition_combo.findData(cue.transition.type))
            self.fade_in.setEnabled(cue.cue_type is not CueType.PAUSE)
            self.fade_out.setEnabled(cue.is_media)
            self.fade_in.setValue(cue.transition.fade_in)
            self.fade_out.setValue(cue.transition.fade_out)

            self.volume.setEnabled(timed)
            self.volume.setValue(round(cue.volume * 100))
            self.volume_label.setText(f"{round(cue.volume * 100)}%")
            self.opacity.setEnabled(cue.cue_type.is_visual)
            self.opacity.setValue(round(cue.opacity * 100))
            self.opacity_label.setText(f"{round(cue.opacity * 100)}%")

            self.follow_combo.setEnabled(True)
            self.follow_combo.setCurrentIndex(self.follow_combo.findData(cue.follow_action))
        finally:
            self._loading = False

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

    def _apply_transition(self, *_args) -> None:
        if self._loading or self._cue is None:
            return
        self._cue.transition = Transition(
            self.transition_combo.currentData(), self.fade_in.value(), self.fade_out.value()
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
        if self._loading or self._cue is None:
            return
        self._cue.follow_action = self.follow_combo.currentData()
        self._emit()


# --------------------------------------------------------------------------- #
# Main window
# --------------------------------------------------------------------------- #
class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(__app_name__)
        self.resize(1480, 920)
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

        self.engine = PlaybackEngine(self)
        self.output = OutputWindow(self.engine)

        self._build_actions()
        self._build_menus()
        self._build_ui()
        self._connect_engine()

        self.output.addActions(self._transport_actions)
        self.output.show_windowed()

        self._preview_timer = QTimer(self)
        self._preview_timer.setInterval(1000 // PREVIEW_FPS)
        self._preview_timer.timeout.connect(self._update_preview)
        self._preview_timer.start()

        app = QGuiApplication.instance()
        app.screenAdded.connect(self._rebuild_output_selector)
        app.screenRemoved.connect(self._on_screen_removed)
        self._rebuild_output_selector()

        self._set_show(Show(), None)
        self._on_status(PlaybackStatus())
        if not self.engine.available:
            self.statusBar().showMessage("Playback disabled: libmpv not found — see the banner above.")
        else:
            self.statusBar().showMessage(f"Video engine ready · libmpv: {self.engine.libmpv_status.library_path}", 8000)

    # ================================================================ actions
    def _action(self, text: str, slot, shortcut=None, *, app_wide: bool = False, tip: str = "") -> QAction:
        act = QAction(text, self)
        if shortcut is not None:
            if isinstance(shortcut, (list, tuple)):
                act.setShortcuts([QKeySequence(s) for s in shortcut])
            else:
                act.setShortcut(QKeySequence(shortcut))
        if app_wide:
            act.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        if tip:
            act.setToolTip(tip)
            act.setStatusTip(tip)
        act.triggered.connect(slot)
        return act

    def _build_actions(self) -> None:
        K = QKeySequence.StandardKey
        self.act_new = self._action("&New Show", self.new_show, K.New)
        self.act_open = self._action("&Open Show…", self.open_show_dialog, K.Open)
        self.act_save = self._action("&Save", self.save_show, K.Save)
        self.act_save_as = self._action("Save &As…", self.save_show_as, K.SaveAs)
        self.act_quit = self._action("&Quit", self.close, K.Quit)

        self.act_add_media = self._action("Add &Media…", self.add_media_dialog, "Ctrl+I")
        self.act_add_blackout = self._action("Add &Blackout Cue", self.add_blackout, "Ctrl+B")
        self.act_add_pause = self._action("Add &Pause Cue", self.add_pause, "Ctrl+Shift+P")
        self.act_remove = self._action("&Remove Selected Cues", self.remove_selected)

        self.act_go = self._action("GO", self.go, Qt.Key.Key_Space, app_wide=True, tip="Fire the standby cue (Space)")
        self.act_stop = self._action("STOP", self.stop, Qt.Key.Key_Escape, app_wide=True,
                                     tip="Fade out using the cue's fade-out (Esc). Press twice to cut.")
        self.act_pause = self._action("PAUSE / RESUME", self.toggle_pause, "P", app_wide=True, tip="Pause / resume (P)")
        self.act_prev = self._action("PREVIOUS CUE", self.previous_cue, Qt.Key.Key_PageUp, app_wide=True,
                                     tip="Move standby to previous cue (Page Up)")
        self.act_next = self._action("NEXT CUE", self.next_cue, Qt.Key.Key_PageDown, app_wide=True,
                                     tip="Move standby to next cue (Page Down)")
        self.act_panic = self._action("PANIC / FADE TO BLACK", self.panic, ["F12", "Shift+Esc"], app_wide=True,
                                      tip="Fade output and audio to black (F12). Press twice to cut.")
        self._transport_actions = [self.act_go, self.act_stop, self.act_pause, self.act_prev, self.act_next, self.act_panic]
        self.addActions(self._transport_actions)

        self.act_output_windowed = self._action("Windowed Test Mode", lambda: self._assign_output(None))
        self.act_output_show = self._action("Bring Output Window to Front", self._raise_output)

    def _build_menus(self) -> None:
        mb = self.menuBar()
        m = mb.addMenu("&File")
        for a in (self.act_new, self.act_open, None, self.act_save, self.act_save_as, None, self.act_quit):
            m.addSeparator() if a is None else m.addAction(a)
        m = mb.addMenu("&Edit")
        for a in (self.act_add_media, self.act_add_blackout, self.act_add_pause, None, self.act_remove):
            m.addSeparator() if a is None else m.addAction(a)
        m = mb.addMenu("&Playback")
        for a in (self.act_go, self.act_pause, self.act_stop, None, self.act_prev, self.act_next, None, self.act_panic):
            m.addSeparator() if a is None else m.addAction(a)
        self.output_menu = mb.addMenu("&Output")
        self.output_menu.aboutToShow.connect(self._populate_output_menu)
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

        # ---- cue list toolbar ----
        toolbar = QHBoxLayout()
        title = QLabel("CUE LIST")
        title.setObjectName("sectionTitle")
        toolbar.addWidget(title)
        toolbar.addSpacing(12)
        for text, act in (("＋ Media…", self.act_add_media), ("＋ Blackout", self.act_add_blackout),
                          ("＋ Pause", self.act_add_pause), ("Remove", self.act_remove)):
            btn = QPushButton(text)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.clicked.connect(act.trigger)
            toolbar.addWidget(btn)
        toolbar.addStretch(1)
        self.drop_hint = QLabel("Drag & drop MP4 · MOV · ProRes · HAP · PNG/JPG · WAV/MP3 into the list")
        self.drop_hint.setObjectName("muted")
        toolbar.addWidget(self.drop_hint)

        # ---- cue table ----
        self.table_model = CueTableModel(self.show_doc.cues, self)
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
        left_lay.addWidget(self.table, 1)

        # ---- right column: preview + readouts + inspector ----
        self.inspector = InspectorPanel()
        self.inspector.cueEdited.connect(self._on_cue_edited)
        inspector_scroll = QScrollArea()
        inspector_scroll.setWidgetResizable(True)
        inspector_scroll.setFrameShape(QFrame.Shape.NoFrame)
        inspector_scroll.setWidget(self.inspector)
        right = QSplitter(Qt.Orientation.Vertical)
        right.setChildrenCollapsible(False)
        right.addWidget(self._build_preview_panel())
        right.addWidget(inspector_scroll)
        right.setStretchFactor(0, 1)
        right.setStretchFactor(1, 1)
        right.setSizes([420, 520])

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 2)
        splitter.setSizes([880, 560])
        root.addWidget(splitter, 1)

        root.addWidget(self._build_transport())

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
        hdr.addWidget(QLabel("Output:"))
        self.output_combo = QComboBox()
        self.output_combo.setMinimumWidth(260)
        self.output_combo.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.output_combo.activated.connect(self._on_output_combo)
        hdr.addWidget(self.output_combo)
        show_btn = QPushButton("Show")
        show_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        show_btn.setToolTip("Bring the PGM output window to the front")
        show_btn.clicked.connect(self._raise_output)
        hdr.addWidget(show_btn)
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
        self.progress = QProgressBar()
        self.progress.setRange(0, 1000)
        self.progress.setTextVisible(False)
        grid.addWidget(self.progress, 3, 0, 1, 2)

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
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # Space must always mean GO
            b.setToolTip(act.toolTip())
            b.clicked.connect(act.trigger)
            return b

        self.btn_prev = button(self.act_prev, "◀◀  PREV")
        self.btn_go = button(self.act_go, "GO", "goButton")
        self.btn_pause = button(self.act_pause, "❚❚  PAUSE")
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
        hint = QLabel("Space GO · Esc STOP · P PAUSE · PgUp/PgDn PREV/NEXT · F12 PANIC")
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

    def _on_status(self, st: PlaybackStatus) -> None:
        if st.active:
            self.elapsed_label.setText(format_timecode(st.elapsed or 0.0))
            if st.remaining is None:
                self.remaining_label.setText("∞" if not st.loading else "--:--:--.--")
            else:
                self.remaining_label.setText("-" + format_timecode(st.remaining))
            prog = st.progress
            self.progress.setValue(int((prog or 0.0) * 1000))
            self.now_label.setText(f"{st.cue_type.label.upper()}: {st.cue_name}" if st.cue_type else st.cue_name)
            if st.panic:
                state = "PANIC — FADING TO BLACK"
            elif st.loading:
                state = "LOADING…"
            elif st.paused:
                state = "PAUSED"
            elif st.looping:
                state = "PLAYING · LOOP"
            else:
                state = "PLAYING"
        else:
            self.elapsed_label.setText(format_timecode(0.0))
            self.remaining_label.setText(format_timecode(0.0))
            self.progress.setValue(0)
            self.now_label.setText("—")
            state = "IDLE"
        self.state_label.setText(state)
        self.btn_pause.setText("▶  RESUME" if st.paused else "❚❚  PAUSE")

        rem_state = ""
        if st.active and st.remaining is not None and not st.looping:
            rem_state = "critical" if st.remaining <= 5 else ("warn" if st.remaining <= 10 else "")
        if rem_state != self._remaining_state:
            self._remaining_state = rem_state
            self.remaining_label.setProperty("warn", rem_state == "warn")
            self.remaining_label.setProperty("critical", rem_state == "critical")
            self.remaining_label.style().unpolish(self.remaining_label)
            self.remaining_label.style().polish(self.remaining_label)

    def _on_cue_state_changed(self, cue_id: str) -> None:
        self.table_model.refresh_cue(cue_id)

    def _on_engine_error(self, message: str) -> None:
        self.statusBar().showMessage(message, 10000)
        log.warning(message)

    def _on_auto_continue(self, cue_id: str) -> None:
        nxt = self.show_doc.cues.next_cue_after(cue_id)
        current = self.engine.current_cue
        if nxt is None or current is None or current.id != cue_id:
            return
        self._fire(nxt)

    def _update_preview(self) -> None:
        if not self.engine.available or not self.isVisible():
            return
        img: QImage = self.output.compositor.grab_preview()
        if img.isNull():
            return
        target = self.preview.contentsRect().size()
        pix = QPixmap.fromImage(
            img.scaled(target, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        )
        self.preview.setPixmap(pix)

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

    def _fire(self, cue: Cue) -> None:
        nxt = self.show_doc.cues.next_cue_after(cue.id)
        if self.engine.go(cue, nxt):
            self.show_doc.cues.advance_from(cue.id)
            self._standby_changed()

    def stop(self) -> None:
        self.engine.stop()

    def toggle_pause(self) -> None:
        self.engine.toggle_pause()

    def panic(self) -> None:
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
        cue = self.show_doc.cues.standby_cue
        idx = self.show_doc.cues.standby_index
        self.standby_label.setText(f"NEXT: {idx + 1}. {cue.name}" if cue else "NEXT: — (end of list)")
        if idx >= 0:
            self.table.scrollTo(self.table_model.index(idx, 0))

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
            if cue_type_for_path(p) is None or not Path(p).is_file():
                skipped.append(Path(p).name)
                continue
            cues.append(Cue.from_media(p))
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
        self.table_model.refresh_cue(cue_id)
        if self.inspector.cue is cue:
            self.inspector.set_cue(cue)

    def add_blackout(self) -> None:
        self._insert_simple(Cue.blackout())

    def add_pause(self) -> None:
        self._insert_simple(Cue.pause())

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
        self.table_model.remove_rows(rows)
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
        self.inspector.set_cue(self.table_model.cue_at(rows[0]) if rows else None)

    def _on_cue_edited(self, cue_id: str) -> None:
        self.table_model.refresh_cue(cue_id)
        self._mark_dirty()

    def _table_context_menu(self, pos: QPoint) -> None:
        index = self.table.indexAt(pos)
        menu = QMenu(self)
        if index.isValid():
            row = index.row()
            cue = self.table_model.cue_at(row)
            menu.addAction("Set as Standby", lambda: self._set_standby(row))
            fire = menu.addAction("Fire Now", lambda: cue and self._fire(cue))
            fire.setEnabled(self.engine.available)
            menu.addSeparator()
            menu.addAction(self.act_remove)
            menu.addSeparator()
        menu.addAction(self.act_add_media)
        menu.addAction(self.act_add_blackout)
        menu.addAction(self.act_add_pause)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    # ================================================================= output
    def _screen_label(self, screen: QScreen, number: int) -> str:
        g = screen.geometry()
        primary = " (primary)" if screen is QGuiApplication.primaryScreen() else ""
        return f"Display {number}: {screen.name()} — {g.width()}×{g.height()}{primary}"

    def _rebuild_output_selector(self, *_args) -> None:
        current = self.output.screen_name
        self.output_combo.blockSignals(True)
        self.output_combo.clear()
        self.output_combo.addItem("Windowed (Test Mode)", None)
        for i, screen in enumerate(QGuiApplication.screens(), start=1):
            self.output_combo.addItem(self._screen_label(screen, i), screen.name())
        idx = self.output_combo.findData(current) if current else 0
        self.output_combo.setCurrentIndex(max(0, idx))
        self.output_combo.blockSignals(False)

    def _on_screen_removed(self, screen: QScreen) -> None:
        if self.output.screen_name == screen.name():
            self.output.show_windowed()
            self.statusBar().showMessage(
                f"Output display '{screen.name()}' disconnected — PGM moved to windowed test mode.", 10000
            )
        QTimer.singleShot(0, self._rebuild_output_selector)

    def _on_output_combo(self, index: int) -> None:
        self._assign_output(self.output_combo.itemData(index))

    def _assign_output(self, screen_name: str | None) -> None:
        screen = next((s for s in QGuiApplication.screens() if s.name() == screen_name), None)
        if screen_name is None or screen is None:
            self.output.show_windowed()
        else:
            if len(QGuiApplication.screens()) == 1:
                ok = QMessageBox.question(
                    self, "Fullscreen on operator display?",
                    "Only one display is connected. Sending the PGM output fullscreen will cover "
                    "this console (press Esc twice / F12 still work; use the Output menu to return).\n\n"
                    "Continue?",
                )
                if ok != QMessageBox.StandardButton.Yes:
                    self._rebuild_output_selector()
                    return
            self.output.show_on_screen(screen)
            self.activateWindow()
        if self.show_doc.output_screen != screen_name:
            self.show_doc.output_screen = screen_name if screen else None
            self._mark_dirty()
        self._rebuild_output_selector()

    def _populate_output_menu(self) -> None:
        m = self.output_menu
        m.clear()
        self.act_output_windowed.setCheckable(True)
        self.act_output_windowed.setChecked(self.output.is_windowed)
        m.addAction(self.act_output_windowed)
        m.addSeparator()
        for i, screen in enumerate(QGuiApplication.screens(), start=1):
            act = m.addAction(self._screen_label(screen, i))
            act.setCheckable(True)
            act.setChecked(self.output.screen_name == screen.name())
            act.triggered.connect(lambda _c=False, n=screen.name(): self._assign_output(n))
        m.addSeparator()
        m.addAction(self.act_output_show)

    def _raise_output(self) -> None:
        if self.output.isMinimized():
            self.output.showNormal() if self.output.is_windowed else self.output.showFullScreen()
        self.output.show()
        self.output.raise_()

    # ============================================================ show files
    def _set_show(self, show: Show, path: Path | None) -> None:
        self.engine.hard_stop()
        show.cues.reset_states()
        self.show_doc = show
        self.show_path = path
        self.table_model.set_cue_list(show.cues)
        self.inspector.set_cue(None)
        self._dirty = False
        self._update_title()
        self._standby_changed()
        if show.output_screen:
            if any(s.name() == show.output_screen for s in QGuiApplication.screens()):
                self._assign_output(show.output_screen)
                self._dirty = False
                self._update_title()
            else:
                self.statusBar().showMessage(
                    f"Saved output display '{show.output_screen}' is not connected — using windowed mode.", 8000
                )

    def _mark_dirty(self) -> None:
        if not self._dirty:
            self._dirty = True
            self._update_title()

    def _update_title(self) -> None:
        name = self.show_path.stem if self.show_path else self.show_doc.name
        self.setWindowTitle(f"{name}[*] — {__app_name__}")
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

    def open_show(self, path: Path) -> bool:
        try:
            show = load_show(path)
        except ShowFileError as exc:
            QMessageBox.critical(self, "Could not open show", str(exc))
            return False
        self._set_show(show, path)
        missing = sum(1 for c in show.cues if c.media_missing)
        msg = f"Opened {path.name} — {len(show.cues)} cue(s)."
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

    # ================================================================ closing
    def closeEvent(self, event: QCloseEvent) -> None:
        if not self._confirm_discard():
            event.ignore()
            return
        self._preview_timer.stop()
        self.engine.hard_stop()
        self.output.compositor.release()
        self.engine.shutdown()
        self.output.allow_close()
        self.output.close()
        event.accept()
        QApplication.instance().quit()
