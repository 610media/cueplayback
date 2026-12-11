"""CuePlayback entry point.

Run with ``python -m cueplayback`` (after ``pip install -e .``), the ``cueplayback``
GUI script, or directly: ``python src/cueplayback/main.py [show.cueplay | media…]``.

Options:
  --smoke-test           build the UI, report status, quit after ~2 s (CI / launch check).
                         Exits 1 if libmpv could not be loaded. Set CUEPLAYBACK_SMOKE_REPORT
                         to a file path to get the report there too (a windowed exe has no stdout).
  --no-single-instance   allow a second copy to run

Packaged builds log to ``<user data>/logs/cueplayback.log`` (they have no console).
"""

from __future__ import annotations

import getpass
import hashlib
import json
import logging
import os
import sys
from pathlib import Path

if __package__ in (None, ""):  # executed as a script: make "cueplayback" importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from PySide6.QtCore import QByteArray, QEvent, QObject, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QSurfaceFormat  # noqa: E402
from PySide6.QtNetwork import QLocalServer, QLocalSocket  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cueplayback import __app_name__, __org_domain__, __version__  # noqa: E402

log = logging.getLogger("cueplayback")


class SingleInstanceGuard(QObject):
    """Allow one CuePlayback per user; later launches forward their file args."""

    messageReceived = Signal(list)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        try:
            user = getpass.getuser()
        except Exception:  # noqa: BLE001
            user = "user"
        digest = hashlib.sha1(f"{__org_domain__}:{user}".encode()).hexdigest()[:12]
        self.name = f"cueplayback-{digest}"
        self._server: QLocalServer | None = None

    def forward_to_running(self, args: list[str]) -> bool:
        """Return True if another instance received ``args`` (so we should exit)."""
        sock = QLocalSocket()
        sock.connectToServer(self.name)
        if not sock.waitForConnected(300):
            return False
        sock.write(QByteArray(json.dumps(args).encode("utf-8")))
        sock.waitForBytesWritten(1000)
        sock.disconnectFromServer()
        return True

    def listen(self) -> None:
        QLocalServer.removeServer(self.name)  # clear a stale socket after a crash
        self._server = QLocalServer(self)
        self._server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
        if not self._server.listen(self.name):
            log.warning("Single-instance server failed: %s", self._server.errorString())
            return
        self._server.newConnection.connect(self._on_connection)

    def _on_connection(self) -> None:
        while self._server and self._server.hasPendingConnections():
            conn = self._server.nextPendingConnection()
            conn.waitForReadyRead(1000)
            try:
                args = json.loads(bytes(conn.readAll()).decode("utf-8") or "[]")
            except ValueError:
                args = []
            conn.disconnectFromServer()
            self.messageReceived.emit([str(a) for a in args])


LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def _configure_logging() -> None:
    from cueplayback.utils.paths import is_frozen, log_dir  # noqa: PLC0415

    level = logging.DEBUG if os.environ.get("CUEPLAYBACK_DEBUG") else logging.INFO
    handlers: list[logging.Handler] = []
    if sys.stderr is not None:  # a windowed (packaged) app has no console at all
        handlers.append(logging.StreamHandler())
    if is_frozen() or sys.stderr is None:
        from logging.handlers import RotatingFileHandler  # noqa: PLC0415

        try:
            folder = log_dir()
            folder.mkdir(parents=True, exist_ok=True)
            handlers.append(RotatingFileHandler(folder / "cueplayback.log", maxBytes=2_000_000, backupCount=3,
                                                encoding="utf-8"))
        except OSError:
            pass
    logging.basicConfig(level=level, format=LOG_FORMAT, handlers=handlers or [logging.NullHandler()], force=True)


class FileOpenFilter(QObject):
    """macOS delivers double-clicked / dropped-on-Dock files as ``QEvent.FileOpen``, not argv."""

    fileOpened = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.pending: list[str] = []  # arrived before the window existed

    def eventFilter(self, obj, event) -> bool:  # noqa: N802
        if event.type() == QEvent.Type.FileOpen:
            path = event.file()
            if path:
                self.pending.append(path)
                self.fileOpened.emit(path)
            return True
        return False


def _file_args(argv: list[str]) -> list[str]:
    """Paths from the command line (skips options and macOS's old ``-psn_…`` launch argument)."""
    return [str(Path(a).resolve()) for a in argv[1:] if a and not a.startswith("-")]


def _configure_opengl() -> None:
    fmt = QSurfaceFormat.defaultFormat()
    fmt.setSwapInterval(1)  # vsync: tear-free output
    fmt.setDepthBufferSize(0)
    fmt.setStencilBufferSize(0)
    if sys.platform == "darwin":  # macOS defaults to legacy GL 2.1; mpv wants a core context
        fmt.setVersion(3, 2)
        fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
    QSurfaceFormat.setDefaultFormat(fmt)


def _set_windows_app_id() -> None:
    """Give the process its own taskbar identity on Windows, so the taskbar shows the
    CuePlayback icon (and groups its windows) rather than python.exe's when run from source."""
    if not sys.platform.startswith("win"):
        return
    try:
        import ctypes  # noqa: PLC0415

        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(f"{__org_domain__}.{__app_name__}")
    except (AttributeError, OSError):
        log.debug("Could not set the AppUserModelID", exc_info=True)


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv if argv is None else argv)
    smoke_test = "--smoke-test" in argv
    single = "--no-single-instance" not in argv and not smoke_test
    file_args = _file_args(argv)

    _configure_logging()
    _configure_opengl()
    _set_windows_app_id()
    QApplication.setAttribute(Qt.ApplicationAttribute.AA_ShareOpenGLContexts)
    app = QApplication(argv)
    app.setApplicationName(__app_name__)
    app.setApplicationVersion(__version__)
    app.setOrganizationName(__app_name__)
    app.setOrganizationDomain(__org_domain__)
    from cueplayback.utils.app_icon import app_icon  # noqa: PLC0415

    app.setWindowIcon(app_icon())  # title bars, taskbar / dock, every dialog
    file_open = FileOpenFilter(app)
    app.installEventFilter(file_open)
    log.info("%s %s starting (%s)", __app_name__, __version__, "packaged" if getattr(sys, "frozen", False) else "source")

    guard = SingleInstanceGuard(app)
    if single and guard.forward_to_running(file_args):
        log.info("CuePlayback is already running; forwarded %d file(s).", len(file_args))
        return 0

    # libmpv requires the C numeric locale; Qt may have changed it.
    import locale  # noqa: PLC0415

    locale.setlocale(locale.LC_NUMERIC, "C")

    from cueplayback.ui.main_window import MainWindow  # noqa: PLC0415
    from cueplayback.ui.styles import apply_dark_theme  # noqa: PLC0415

    apply_dark_theme(app)
    window = MainWindow()

    if single:
        guard.listen()

        def _activate(paths: list[str]) -> None:
            window.setWindowState(window.windowState() & ~Qt.WindowState.WindowMinimized)
            window.show()
            window.raise_()
            window.activateWindow()
            if paths:
                window.open_paths(paths)

        guard.messageReceived.connect(_activate)

    window.show()
    if file_args:
        QTimer.singleShot(0, lambda: window.open_paths(file_args))
    # macOS file association: files opened before the window existed, then any later ones.
    early = list(file_open.pending)
    if early:
        QTimer.singleShot(0, lambda: window.open_paths(early))
    file_open.fileOpened.connect(lambda path: window.open_paths([path]))

    if smoke_test:
        def _report_and_quit() -> None:
            from cueplayback.utils.app_icon import app_icon as _icon  # noqa: PLC0415
            from cueplayback.utils.media_probe import find_ffmpeg, find_ffprobe  # noqa: PLC0415

            st = window.engine.libmpv_status
            lines = [
                f"[smoke-test] {__app_name__} {__version__} UI constructed OK "
                f"({'packaged' if getattr(sys, 'frozen', False) else 'source'})",
                f"[smoke-test] libmpv available: {st.available} ({st.library_path or st.error})",
                f"[smoke-test] output window visible: {window.output.isVisible()}, "
                f"GL valid: {window.output.compositor.isValid()}",
                f"[smoke-test] ffprobe: {find_ffprobe()}  ffmpeg: {find_ffmpeg()}",
                f"[smoke-test] icon sizes: {sorted(s.width() for s in _icon().availableSizes())}",
            ]
            for line in lines:
                print(line)
                log.info(line)
            report = os.environ.get("CUEPLAYBACK_SMOKE_REPORT")
            if report:
                Path(report).write_text("\n".join(lines) + "\n", encoding="utf-8")
            window._dirty = False  # never prompt in smoke test
            window.close()
            app.exit(0 if st.available else 1)

        QTimer.singleShot(2000, _report_and_quit)

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
