"""CuePlayback entry point.

Run with ``python -m cueplayback`` (after ``pip install -e .``), the ``cueplayback``
GUI script, or directly: ``python src/cueplayback/main.py [show.cueplay | media…]``.

Options:
  --smoke-test           build the UI, report status, quit after ~2 s (CI / launch check)
  --no-single-instance   allow a second copy to run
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

from PySide6.QtCore import QByteArray, QObject, Qt, QTimer, Signal  # noqa: E402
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


def _configure_logging() -> None:
    level = logging.DEBUG if os.environ.get("CUEPLAYBACK_DEBUG") else logging.INFO
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")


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
    file_args = [a for a in argv[1:] if not a.startswith("--")]
    file_args = [str(Path(a).resolve()) for a in file_args]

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

    if smoke_test:
        def _report_and_quit() -> None:
            st = window.engine.libmpv_status
            print(f"[smoke-test] {__app_name__} {__version__} UI constructed OK")
            print(f"[smoke-test] libmpv available: {st.available} ({st.library_path or st.error})")
            print(f"[smoke-test] output window visible: {window.output.isVisible()}, "
                  f"GL valid: {window.output.compositor.isValid()}")
            window._dirty = False  # never prompt in smoke test
            window.close()

        QTimer.singleShot(2000, _report_and_quit)

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
