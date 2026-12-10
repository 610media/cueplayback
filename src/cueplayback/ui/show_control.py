"""Phase 4 UI: show-control settings, keyboard shortcut profiles, bundle export worker."""

from __future__ import annotations

import json
import secrets
import threading
from pathlib import Path
from typing import TYPE_CHECKING, Any

from PySide6.QtCore import QObject, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QGuiApplication, QKeySequence
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QKeySequenceEdit,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSlider,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from cueplayback.core.audio_countdown import MODE_TONE, MODE_VOICE, CountdownSettings
from cueplayback.core.decklink import VIDEO_MODES, DeckLinkBackend, DeckLinkConfig, PixelFormat
from cueplayback.core.show_serializer import BundleCancelled, export_bundle
from cueplayback.core.show_state import build_cues, build_state
from cueplayback.core.shortcut_profiles import COMMANDS, ShortcutProfile, ShortcutProfiles
from cueplayback.core.web_server import ServerSettings

if TYPE_CHECKING:
    from cueplayback.ui.main_window import MainWindow


# --------------------------------------------------------------------------- #
# Machine-level settings (not part of the show: devices and ports differ per laptop)
# --------------------------------------------------------------------------- #
def load_json_setting(settings: QSettings, key: str) -> Any:
    raw = settings.value(key, "")
    try:
        return json.loads(raw) if raw else None
    except (TypeError, ValueError):
        return None


def save_json_setting(settings: QSettings, key: str, value: Any) -> None:
    settings.setValue(key, json.dumps(value))
    settings.sync()


# --------------------------------------------------------------------------- #
# Controller: what the web server / REST API may do to the console
# --------------------------------------------------------------------------- #
class WindowController:
    """Adapts the main window to ``web_server.ShowController``. Runs on the GUI thread."""

    def __init__(self, window: "MainWindow") -> None:
        self.w = window

    def instance_id(self) -> str:
        return self.w.show_doc.instance_slug

    def instance_name(self) -> str:
        return self.w.show_doc.instance_name

    def state(self) -> dict[str, Any]:
        return build_state(self.w.show_doc, self.w.engine)

    def cues(self) -> list[dict[str, Any]]:
        return build_cues(self.w.show_doc)

    def go(self) -> None:
        self.w.go()

    def stop(self) -> None:
        self.w.stop()

    def pause(self) -> None:
        self.w.toggle_pause()

    def panic(self) -> None:
        self.w.panic()

    def go_cue(self, number: int) -> bool:
        cues = self.w.show_doc.cues
        playable = cues.playable_cues()
        if not 1 <= number <= len(playable):
            return False
        self.w.fire_cue(playable[number - 1])
        return True

    def stop_group(self, group_id: int) -> bool:
        if group_id not in {g.id for g in self.w.show_doc.groups}:
            return False
        self.w.engine.stop_group(group_id)
        return True


# --------------------------------------------------------------------------- #
# Show Control settings dialog
# --------------------------------------------------------------------------- #
class ShowControlDialog(QDialog):
    """Web server / REST API, spoken countdown and DeckLink playout settings."""

    applied = Signal()

    TAB_WEB, TAB_COUNTDOWN, TAB_DECKLINK = range(3)

    def __init__(self, window: "MainWindow", tab: int = 0) -> None:
        super().__init__(window)
        self.w = window
        self.setWindowTitle("Show Control")
        self.setMinimumWidth(640)
        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_web(), "Web && API")
        self.tabs.addTab(self._build_countdown(), "Audio Countdown")
        self.tabs.addTab(self._build_decklink(), "DeckLink Playout")
        self.tabs.setCurrentIndex(tab)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Apply
                                   | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._ok)
        buttons.rejected.connect(self.reject)
        buttons.button(QDialogButtonBox.StandardButton.Apply).clicked.connect(self.apply)
        lay = QVBoxLayout(self)
        lay.addWidget(self.tabs)
        lay.addWidget(buttons)

    # ---------------------------------------------------------------- web
    def _build_web(self) -> QWidget:
        s = self.w.web_settings
        page = QWidget()
        form = QFormLayout(page)
        self.web_enabled = QCheckBox("Run the web server (off = no network socket, zero background load)")
        self.web_enabled.setChecked(s.enabled)
        self.web_port = QSpinBox()
        self.web_port.setRange(1024, 65535)
        self.web_port.setValue(s.port)
        self.web_bind = QComboBox()
        self.web_bind.addItem("All network interfaces (stage / FOH devices)", True)
        self.web_bind.addItem("This computer only (127.0.0.1)", False)
        self.web_bind.setCurrentIndex(0 if s.bind_all else 1)
        self.web_control = QCheckBox("Allow remote control (GO / STOP / PAUSE / PANIC via the REST API)")
        self.web_control.setChecked(s.allow_control)
        self.web_key = QLineEdit(s.api_key)
        self.web_key.setPlaceholderText("No key: any device on the network may send commands")
        gen = QPushButton("Generate")
        gen.clicked.connect(lambda: self.web_key.setText(secrets.token_urlsafe(12)))
        key_row = QWidget()
        kl = QHBoxLayout(key_row)
        kl.setContentsMargins(0, 0, 0, 0)
        kl.addWidget(self.web_key, 1)
        kl.addWidget(gen)
        self.web_urls = QLabel()
        self.web_urls.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self.web_urls.setOpenExternalLinks(True)
        self.web_urls.setWordWrap(True)
        copy = QPushButton("Copy Countdown URL")
        copy.clicked.connect(self._copy_url)
        form.addRow(self.web_enabled)
        form.addRow("Port", self.web_port)
        form.addRow("Listen on", self.web_bind)
        form.addRow(self.web_control)
        form.addRow("API key", key_row)
        form.addRow("Instance id", QLabel(f"<code>{self.w.show_doc.instance_slug}</code> "
                                          "(set the instance name in Configure Outputs)"))
        form.addRow("Addresses", self.web_urls)
        form.addRow("", copy)
        note = QLabel("Views (/countdown, /playlist) are read-only. Commands need POST, e.g.\n"
                      "  curl -X POST http://HOST:PORT/api/go   (add -H \"X-API-Key: …\" when a key is set)\n"
                      "Instance-scoped form for Companion: /api/<instance-id>/go")
        note.setObjectName("muted")
        form.addRow(note)
        self._refresh_urls()
        return page

    def _refresh_urls(self) -> None:
        server = self.w.web
        if server is not None and server.listening:
            urls = server.urls("")
            clients = len(server.clients)
            self.web_urls.setText("<br>".join(f'<a href="{u}/countdown">{u}/countdown</a> · '
                                              f'<a href="{u}/playlist">playlist</a>' for u in urls)
                                  + f"<br><i>{clients} browser(s) connected</i>")
        else:
            err = f" — last error: {server.error}" if server is not None and server.error else ""
            self.web_urls.setText(f"<i>Not running{err}</i>")

    def _copy_url(self) -> None:
        server = self.w.web
        if server is not None and server.listening:
            QGuiApplication.clipboard().setText(server.urls("/countdown")[0])

    def web_values(self) -> ServerSettings:
        return ServerSettings(self.web_enabled.isChecked(), self.web_port.value(), bool(self.web_bind.currentData()),
                              self.web_control.isChecked(), self.web_key.text().strip())

    # ---------------------------------------------------------- countdown
    def _build_countdown(self) -> QWidget:
        s = self.w.countdown.settings
        page = QWidget()
        form = QFormLayout(page)
        self.cd_enabled = QCheckBox("Announce remaining time of the cue on air")
        self.cd_enabled.setChecked(s.enabled)
        self.cd_mode = QComboBox()
        self.cd_mode.addItem("Spoken voice (\"one minute … five, four, three, two, one\")", MODE_VOICE)
        self.cd_mode.addItem("Tones (beeps)", MODE_TONE)
        self.cd_mode.setCurrentIndex(max(0, self.cd_mode.findData(s.mode)))
        self.cd_device = QComboBox()
        self.cd_device.addItem("System default (⚠ may be the PGM device)", "")
        for name, desc in self.w.engine.audio_devices():
            if name != "auto":
                self.cd_device.addItem(desc, name)
        if s.audio_device and self.cd_device.findData(s.audio_device) < 0:
            self.cd_device.addItem(f"{s.audio_device} (not connected)", s.audio_device)
        self.cd_device.setCurrentIndex(max(0, self.cd_device.findData(s.audio_device)))
        self.cd_volume = QSlider(Qt.Orientation.Horizontal)
        self.cd_volume.setRange(0, 100)
        self.cd_volume.setValue(round(s.volume * 100))
        self.cd_marks = QLineEdit(", ".join(str(m) for m in s.marks))
        self.cd_marks.setToolTip("Seconds remaining at which to announce, e.g. 60, 30, 10, 5, 4, 3, 2, 1")
        self.cd_loop = QCheckBox("Stay silent on infinitely looping cues")
        self.cd_loop.setChecked(s.skip_looping)
        test = QPushButton("Test on this device")
        test.clicked.connect(self._test_countdown)
        form.addRow(self.cd_enabled)
        form.addRow("Sound", self.cd_mode)
        form.addRow("Cue / comms device", self.cd_device)
        form.addRow("Level", self.cd_volume)
        form.addRow("Announce at (s)", self.cd_marks)
        form.addRow(self.cd_loop)
        form.addRow("", test)
        note = QLabel("Announcements play on their own audio player routed to the device above, never through "
                      "the programme (PGM) decks. Pick a separate interface or headphone output feeding the "
                      "stage manager / intercom.")
        note.setWordWrap(True)
        note.setObjectName("muted")
        form.addRow(note)
        return page

    def countdown_values(self) -> CountdownSettings:
        return CountdownSettings.from_dict({
            "enabled": self.cd_enabled.isChecked(), "mode": self.cd_mode.currentData(),
            "audio_device": self.cd_device.currentData() or "", "volume": self.cd_volume.value() / 100,
            "marks": [p.strip() for p in self.cd_marks.text().replace(";", ",").split(",") if p.strip()],
            "skip_looping": self.cd_loop.isChecked()})

    def _test_countdown(self) -> None:
        """Play one announcement on the chosen device, then restore the saved settings."""
        values = self.countdown_values()
        values.enabled = True
        cd = self.w.countdown
        if not cd.active or cd.settings.to_dict() != values.to_dict():
            cd.apply(values)
        cd.announce(min(values.marks))
        QTimer.singleShot(3000, lambda: cd.settings.to_dict() == values.to_dict() and cd.apply(self.w.countdown_saved))

    # ------------------------------------------------------------ decklink
    def _build_decklink(self) -> QWidget:
        page = QWidget()
        lay = QVBoxLayout(page)
        self.dl_status = QLabel()
        self.dl_status.setWordWrap(True)
        refresh = QPushButton("Rescan")
        refresh.clicked.connect(self._refresh_decklink)
        top = QHBoxLayout()
        top.addWidget(self.dl_status, 1)
        top.addWidget(refresh)
        self.dl_table = QTableWidget(0, 7)
        self.dl_table.setHorizontalHeaderLabels(["Output", "SDI", "Device", "Mode", "Pixel format", "Genlock",
                                                 "Sync start"])
        self.dl_table.verticalHeader().setVisible(False)
        self.dl_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.dl_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        lay.addLayout(top)
        lay.addWidget(self.dl_table, 1)
        note = QLabel("Each enabled output is also played out through the DeckLink card at the chosen mode; "
                      "the screen window stays as a confidence view. 10-bit uses v210. Genlock locks to the "
                      "card's reference input when present. Without a card, outputs simply stay on screen.")
        note.setWordWrap(True)
        note.setObjectName("muted")
        lay.addWidget(note)
        self._refresh_decklink()
        return page

    def _refresh_decklink(self) -> None:
        backend: DeckLinkBackend = self.w.decklink
        status = backend.status()
        self.dl_status.setText(("✔ " if status.available else "ⓘ ") + status.message)
        outs = self.w.show_doc.outputs
        t = self.dl_table
        t.setRowCount(len(outs))
        self._dl_rows = []
        for r, out in enumerate(outs):
            cfg = out.decklink
            name = QTableWidgetItem(out.name)
            name.setFlags(Qt.ItemFlag.ItemIsEnabled)
            en = QCheckBox()
            en.setChecked(cfg.enabled)
            dev = QComboBox()
            dev.addItem("First available", "")
            for d in status.devices:
                dev.addItem(d.name, d.id)
            if cfg.device and dev.findData(cfg.device) < 0:
                dev.addItem(f"{cfg.device} (not connected)", cfg.device)
            dev.setCurrentIndex(max(0, dev.findData(cfg.device)))
            mode = QComboBox()
            for m in VIDEO_MODES:
                mode.addItem(m.label, m.id)
            mode.setCurrentIndex(max(0, mode.findData(cfg.mode)))
            fmt = QComboBox()
            for p in PixelFormat:
                fmt.addItem(p.label, p.value)
            fmt.setCurrentIndex(max(0, fmt.findData(cfg.pixel_format.value)))
            gl = QCheckBox()
            gl.setChecked(cfg.genlock)
            sy = QCheckBox()
            sy.setChecked(cfg.sync_group)
            t.setItem(r, 0, name)
            for c, wdg in enumerate((en, dev, mode, fmt, gl, sy), start=1):
                t.setCellWidget(r, c, wdg)
            self._dl_rows.append((out, en, dev, mode, fmt, gl, sy))

    def decklink_values(self) -> dict[str, DeckLinkConfig]:
        return {out.id: DeckLinkConfig(en.isChecked(), dev.currentData() or "", mode.currentData(),
                                       PixelFormat(fmt.currentData()), gl.isChecked(), sy.isChecked())
                for out, en, dev, mode, fmt, gl, sy in self._dl_rows}

    # ------------------------------------------------------------- apply
    def apply(self) -> None:
        self.w.apply_show_control(self.web_values(), self.countdown_values(), self.decklink_values())
        self._refresh_urls()
        self.applied.emit()

    def _ok(self) -> None:
        self.apply()
        self.accept()


# --------------------------------------------------------------------------- #
# Keyboard shortcut profiles
# --------------------------------------------------------------------------- #
class ShortcutsDialog(QDialog):
    def __init__(self, profiles: ShortcutProfiles, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.profiles = profiles
        self.setWindowTitle("Keyboard Shortcuts")
        self.setMinimumWidth(560)
        self._edits: dict[str, tuple[QKeySequenceEdit, QKeySequenceEdit]] = {}
        self._current: ShortcutProfile | None = None
        self._loading = False
        self._dirty: dict[str, ShortcutProfile] = {}

        self.combo = QComboBox()
        dup = QPushButton("Duplicate…")
        dup.clicked.connect(self._duplicate)
        self.delete_btn = QPushButton("Delete")
        self.delete_btn.clicked.connect(self._delete)
        top = QHBoxLayout()
        top.addWidget(QLabel("Profile"))
        top.addWidget(self.combo, 1)
        top.addWidget(dup)
        top.addWidget(self.delete_btn)

        self.table = QTableWidget(len(COMMANDS), 3)
        self.table.setHorizontalHeaderLabels(["Command", "Key", "Alternate key"])
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        for r, (cmd, (label, _rep, _typing)) in enumerate(COMMANDS.items()):
            item = QTableWidgetItem(label)
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            self.table.setItem(r, 0, item)
            pair = []
            for c in (1, 2):
                e = QKeySequenceEdit()
                e.setMaximumSequenceLength(1)
                e.setClearButtonEnabled(True)
                e.keySequenceChanged.connect(self._edited)
                self.table.setCellWidget(r, c, e)
                pair.append(e)
            self._edits[cmd] = (pair[0], pair[1])
        self.table.setFixedHeight(self.table.horizontalHeader().sizeHint().height() + 34 * len(COMMANDS) + 4)
        for r in range(len(COMMANDS)):
            self.table.setRowHeight(r, 34)
        self.info = QLabel()
        self.info.setWordWrap(True)
        self.info.setObjectName("muted")

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._ok)
        buttons.rejected.connect(self.reject)
        lay = QVBoxLayout(self)
        lay.addLayout(top)
        lay.addWidget(self.table)
        lay.addWidget(self.info)
        lay.addWidget(buttons)
        self._fill_combo(profiles.active_name)
        self.combo.currentIndexChanged.connect(self._load_selected)
        self._load_selected()

    def _fill_combo(self, select: str) -> None:
        self.combo.blockSignals(True)
        self.combo.clear()
        for name in self.profiles.names():
            self.combo.addItem(name + ("  (built-in)" if name in self._builtin_names() else ""), name)
        self.combo.setCurrentIndex(max(0, self.combo.findData(select)))
        self.combo.blockSignals(False)

    @staticmethod
    def _builtin_names() -> set[str]:
        from cueplayback.core.shortcut_profiles import BUILTIN_PROFILES  # noqa: PLC0415

        return set(BUILTIN_PROFILES)

    def _load_selected(self, *_args) -> None:
        name = self.combo.currentData()
        prof = self._dirty.get(name) or self.profiles.get(name)
        self._current = prof
        self._loading = True
        for cmd, (a, b) in self._edits.items():
            keys = prof.bindings.get(cmd, [])
            a.setKeySequence(QKeySequence.fromString(keys[0]) if keys else QKeySequence())
            b.setKeySequence(QKeySequence.fromString(keys[1]) if len(keys) > 1 else QKeySequence())
            a.setEnabled(not prof.builtin)
            b.setEnabled(not prof.builtin)
        self._loading = False
        self.delete_btn.setEnabled(not prof.builtin)
        self._update_info()

    def _edited(self, *_args) -> None:
        if self._loading or self._current is None or self._current.builtin:
            return
        bindings = {}
        for cmd, (a, b) in self._edits.items():
            bindings[cmd] = [e.keySequence().toString(QKeySequence.SequenceFormat.PortableText)
                             for e in (a, b) if not e.keySequence().isEmpty()]
        self._current = ShortcutProfile(self._current.name, bindings)
        self._dirty[self._current.name] = self._current
        self._update_info()

    def _update_info(self) -> None:
        prof = self._current
        if prof is None:
            return
        bits = []
        if prof.builtin:
            bits.append("Built-in profiles are read-only — Duplicate one to customise it.")
        for key, a, b in prof.conflicts():
            bits.append(f"⚠ {key} is assigned to both “{COMMANDS[a][0]}” and “{COMMANDS[b][0]}”.")
        bits.append("PANIC keys work even while typing in a text field; other keys are ignored there.")
        self.info.setText("\n".join(bits))

    def _duplicate(self) -> None:
        src = self._current.name if self._current else self.profiles.active_name
        name, ok = QInputDialog.getText(self, "Duplicate Profile", "New profile name:", text=f"{src} (custom)")
        if not ok:
            return
        name = name.strip()
        try:
            if not name or name in self.profiles.names():
                raise ValueError("Choose a new, unused profile name.")
            base = self._dirty.get(src) or self.profiles.get(src)  # includes unsaved edits
            self.profiles.save_profile(ShortcutProfile(name, base.bindings))
        except ValueError as exc:
            QMessageBox.warning(self, "Duplicate Profile", str(exc))
            return
        self._fill_combo(name)
        self._load_selected()

    def _delete(self) -> None:
        if self._current is None or self._current.builtin:
            return
        self.profiles.delete(self._current.name)
        self._dirty.pop(self._current.name, None)
        self._fill_combo(self.profiles.active_name)
        self._load_selected()

    def _ok(self) -> None:
        for prof in self._dirty.values():
            if prof.conflicts():
                QMessageBox.warning(self, "Keyboard Shortcuts",
                                    f"Profile “{prof.name}” has keys assigned twice. Fix them before saving.")
                return
        for prof in self._dirty.values():
            if prof.name in self.profiles.names():
                self.profiles.save_profile(prof)
        self.profiles.set_active(self.combo.currentData())
        self.accept()


# --------------------------------------------------------------------------- #
# Portable bundle export (background thread: copying never blocks playback UI)
# --------------------------------------------------------------------------- #
class BundleExportWorker(QObject):
    progress = Signal(int, int, str)  # done bytes, total bytes, current file
    finished = Signal(object)  # BundleResult
    failed = Signal(str)
    cancelled = Signal()

    def __init__(self, show: Any, dest_dir: Path, name: str, overwrite: bool = False) -> None:
        super().__init__()
        self._args = (show, dest_dir, name, overwrite)
        self._cancel = threading.Event()
        self._last = -1

    def start(self) -> None:
        threading.Thread(target=self._run, name="bundle-export", daemon=True).start()

    def cancel(self) -> None:
        self._cancel.set()

    def _progress(self, done: int, total: int, name: str) -> None:
        pct = done * 1000 // max(1, total)
        if pct != self._last:  # at most ~1000 signals per export
            self._last = pct
            self.progress.emit(done, total, name)

    def _run(self) -> None:
        show, dest, name, overwrite = self._args
        try:
            result = export_bundle(show, dest, name=name, overwrite=overwrite, progress=self._progress,
                                   cancelled=self._cancel.is_set)
        except BundleCancelled:
            self.cancelled.emit()
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(str(exc))
        else:
            self.finished.emit(result)
