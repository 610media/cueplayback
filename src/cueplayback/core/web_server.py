"""Local HTTP + WebSocket server: browser countdown / playlist views and a REST API.

* Off by default. While stopped, nothing exists: no socket, no timer, no thread.
* Runs on the Qt event loop (QTcpServer + QWebSocketServer); requests are tiny
  and handled in microseconds, so playback frame pacing is unaffected.
* State is pushed to WebSocket clients only while some are connected, coalesced
  to at most ``PUSH_HZ`` per second; the countdown page interpolates in between.

Security (it is a show-control surface on a production network):
* Command endpoints need ``POST`` and can be disabled entirely or protected
  with an API key (``X-API-Key`` header or ``?key=``).
* Browser cross-site requests are refused: a request carrying an ``Origin``
  header must come from this server's own host, and the ``Host`` header must be
  an IP address, ``localhost`` or this machine's name (blocks DNS rebinding).
"""

from __future__ import annotations

import html
import json
import logging
import re
import socket
from dataclasses import dataclass, field
from typing import Any, Protocol
from urllib.parse import parse_qs, urlsplit

from PySide6.QtCore import QObject, QTimer, Signal
from PySide6.QtNetwork import QAbstractSocket, QHostAddress, QHostInfo, QNetworkInterface, QTcpServer, QTcpSocket
from PySide6.QtWebSockets import QWebSocket, QWebSocketServer

from cueplayback.core.web_assets import COUNTDOWN_HTML, INDEX_HTML, PLAYLIST_HTML

log = logging.getLogger(__name__)

DEFAULT_PORT = 8770
PUSH_HZ = 10
MAX_HEADER_BYTES = 16 * 1024
MAX_BODY_BYTES = 64 * 1024


class ShowController(Protocol):
    """What the server needs from the application (implemented by the main window)."""

    def instance_id(self) -> str: ...
    def instance_name(self) -> str: ...
    def state(self) -> dict[str, Any]: ...
    def cues(self) -> list[dict[str, Any]]: ...
    def go(self) -> None: ...
    def stop(self) -> None: ...
    def pause(self) -> None: ...
    def panic(self) -> None: ...
    def go_cue(self, number: int) -> bool: ...
    def stop_group(self, group_id: int) -> bool: ...


@dataclass
class ServerSettings:
    enabled: bool = False
    port: int = DEFAULT_PORT
    bind_all: bool = True  # False = this computer only (127.0.0.1)
    allow_control: bool = True  # REST commands (GO / STOP / ...); views are always read-only
    api_key: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "port": self.port, "bind_all": self.bind_all,
                "allow_control": self.allow_control, "api_key": self.api_key}

    @classmethod
    def from_dict(cls, data: Any) -> "ServerSettings":
        d = data if isinstance(data, dict) else {}
        try:
            port = int(d.get("port", DEFAULT_PORT))
        except (TypeError, ValueError):
            port = DEFAULT_PORT
        return cls(bool(d.get("enabled", False)), port if 1 <= port <= 65535 else DEFAULT_PORT,
                   bool(d.get("bind_all", True)), bool(d.get("allow_control", True)), str(d.get("api_key") or ""))


@dataclass
class Response:
    status: int
    body: bytes
    content_type: str = "application/json; charset=utf-8"
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def json(cls, status: int, payload: Any) -> "Response":
        return cls(status, json.dumps(payload, ensure_ascii=False).encode("utf-8"))

    @classmethod
    def html(cls, text: str) -> "Response":
        return cls(200, text.encode("utf-8"), "text/html; charset=utf-8")

    def with_allow(self, methods: str) -> "Response":
        self.headers["Allow"] = methods
        return self

    def payload(self) -> Any:
        return json.loads(self.body.decode("utf-8"))


REASONS = {200: "OK", 204: "No Content", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden",
           404: "Not Found", 405: "Method Not Allowed", 409: "Conflict", 413: "Payload Too Large"}

_COMMANDS = {"go", "stop", "pause", "panic"}
_ENDPOINTS = _COMMANDS | {"status", "cues", "cue", "group", "instance"}


def _local_names() -> set[str]:
    names = {"localhost"}
    for n in (QHostInfo.localHostName(), socket.gethostname()):
        if n:
            names.update({n.lower(), f"{n.lower()}.local"})
    return names


def host_allowed(host_header: str | None, local_names: set[str] | None = None) -> bool:
    """Host must be an IP literal, localhost or this machine's name (anti DNS-rebinding)."""
    if not host_header:
        return True  # HTTP/1.0 tools
    host = host_header.strip().lower()
    if host.startswith("["):  # [ipv6]:port
        return "]" in host
    host = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if re.fullmatch(r"[0-9.]+", host) or ":" in host:
        return True
    return host in (local_names if local_names is not None else _local_names())


def origin_allowed(origin: str | None, host_header: str | None) -> bool:
    """Browsers send Origin on cross-site requests: only our own pages may call the API."""
    if not origin:
        return True  # curl, Companion, Stream Deck plugins, ...
    try:
        return urlsplit(origin).netloc.lower() == (host_header or "").strip().lower()
    except ValueError:
        return False


class RequestHandler:
    """Pure request -> response logic (no sockets), shared by the server and the tests."""

    def __init__(self, controller: ShowController, settings: ServerSettings) -> None:
        self.controller = controller
        self.settings = settings

    def handle(self, method: str, target: str, headers: dict[str, str] | None = None) -> Response:
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        if not host_allowed(headers.get("host")):
            return Response.json(403, {"error": "host not allowed"})
        if not origin_allowed(headers.get("origin"), headers.get("host")):
            return Response.json(403, {"error": "cross-site request refused"})
        url = urlsplit(target)
        path = url.path.rstrip("/") or "/"
        query = parse_qs(url.query)
        method = method.upper()

        if path in ("/", "/index.html"):
            page = INDEX_HTML.replace("__NAME__", html.escape(self.controller.instance_name()))
            return Response.html(page.replace("__ID__", html.escape(self.controller.instance_id())))
        if path == "/countdown":
            return Response.html(COUNTDOWN_HTML)
        if path == "/playlist":
            return Response.html(PLAYLIST_HTML)
        if not path.startswith("/api"):
            return Response.json(404, {"error": "not found"})

        parts = [p for p in path.split("/")[2:] if p]
        if parts and parts[0] not in _ENDPOINTS:  # instance-scoped: /api/<instance-id>/...
            if parts[0].lower() != self.controller.instance_id().lower():
                return Response.json(404, {"error": f"unknown instance '{parts[0]}'",
                                           "instance": self.controller.instance_id()})
            parts = parts[1:]
        if not parts:
            parts = ["instance"]

        if method in ("GET", "HEAD"):
            if parts == ["status"]:
                return Response.json(200, self.controller.state())
            if parts == ["cues"]:
                return Response.json(200, {"cues": self.controller.cues()})
            if parts == ["instance"]:
                return Response.json(200, {"id": self.controller.instance_id(),
                                           "name": self.controller.instance_name(),
                                           "control": self.settings.allow_control})
            if parts[0] in _COMMANDS or parts[0] in ("cue", "group"):
                return Response.json(405, {"error": "use POST for commands"}).with_allow("POST")
            return Response.json(404, {"error": "not found"})
        if method != "POST":
            return Response.json(405, {"error": "method not allowed"}).with_allow("GET, POST")

        # ---- commands
        if not self.settings.allow_control:
            return Response.json(403, {"error": "remote control is disabled in CuePlayback"})
        if self.settings.api_key:
            key = headers.get("x-api-key") or (query.get("key") or [""])[0]
            if key != self.settings.api_key:
                return Response.json(401, {"error": "missing or wrong API key"})
        c = self.controller
        if len(parts) == 1 and parts[0] in _COMMANDS:
            getattr(c, parts[0])()
            return self._ok(parts[0])
        if len(parts) == 3 and parts[0] == "cue" and parts[2] == "go":
            n = _int(parts[1])
            if n is None:
                return Response.json(400, {"error": "cue number must be an integer"})
            if not c.go_cue(n):
                return Response.json(404, {"error": f"no playable cue #{n}"})
            return self._ok(f"cue {n} go")
        if len(parts) == 3 and parts[0] == "group" and parts[2] == "stop":
            gid = _int(parts[1])
            if gid is None or not c.stop_group(gid):
                return Response.json(404, {"error": f"no playback group {parts[1]}"})
            return self._ok(f"group {gid} stop")
        return Response.json(404, {"error": "not found"})

    def _ok(self, action: str) -> Response:
        return Response.json(200, {"ok": True, "action": action, "status": self.controller.state()})


def _int(text: str) -> int | None:
    try:
        return int(text)
    except ValueError:
        return None


def _parse_head(raw: bytes) -> tuple[str, str, dict[str, str]] | None:
    try:
        text = raw.decode("iso-8859-1")
        lines = text.split("\r\n")
        method, target, _version = lines[0].split(" ", 2)
    except ValueError:
        return None
    headers = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    return method, target, headers


class ShowControlServer(QObject):
    """The running server. Create it only when the operator enables it."""

    clientsChanged = Signal(int)  # connected WebSocket clients
    commandReceived = Signal(str)  # e.g. "go" (for the operator's status bar)

    def __init__(self, controller: ShowController, settings: ServerSettings, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.controller = controller
        self.settings = settings
        self.handler = RequestHandler(controller, settings)
        self._tcp = QTcpServer(self)
        self._tcp.newConnection.connect(self._on_tcp_connection)
        self._ws = QWebSocketServer("CuePlayback", QWebSocketServer.SslMode.NonSecureMode, self)
        self._ws.newConnection.connect(self._on_ws_connection)
        self.clients: list[QWebSocket] = []
        self._pending: dict[QTcpSocket, bytearray] = {}
        self._push = QTimer(self)
        self._push.setSingleShot(True)
        self._push.setInterval(1000 // PUSH_HZ)
        self._push.timeout.connect(self._push_state)
        self._cues_dirty = False
        self.error = ""

    # ----------------------------------------------------------- lifecycle
    def start(self) -> bool:
        address = QHostAddress(QHostAddress.SpecialAddress.Any if self.settings.bind_all
                               else QHostAddress.SpecialAddress.LocalHost)
        if not self._tcp.listen(address, self.settings.port):
            self.error = self._tcp.errorString()
            log.warning("Web server could not listen on port %s: %s", self.settings.port, self.error)
            return False
        self.error = ""
        log.info("Web server listening on port %s", self.port)
        return True

    def stop(self) -> None:
        self._push.stop()
        for ws in list(self.clients):
            try:
                ws.disconnected.disconnect()  # no callbacks into a server being torn down
            except (RuntimeError, TypeError):
                pass
            ws.abort()
            ws.deleteLater()
        self.clients.clear()
        for sock in list(self._pending):
            sock.abort()
        self._pending.clear()
        self._tcp.close()
        self._ws.close()

    @property
    def listening(self) -> bool:
        return self._tcp.isListening()

    @property
    def port(self) -> int:
        return self._tcp.serverPort()

    def urls(self, path: str = "/countdown") -> list[str]:
        if not self.settings.bind_all:
            return [f"http://127.0.0.1:{self.port}{path}"]
        out = []
        ipv4 = QAbstractSocket.NetworkLayerProtocol.IPv4Protocol  # the enum lives on QAbstractSocket
        for addr in QNetworkInterface.allAddresses():
            if addr.protocol() == ipv4 and not addr.isLoopback() and not addr.isLinkLocal():
                out.append(f"http://{addr.toString()}:{self.port}{path}")
        return out or [f"http://127.0.0.1:{self.port}{path}"]

    # ----------------------------------------------------------- HTTP
    def _on_tcp_connection(self) -> None:
        while self._tcp.hasPendingConnections():
            sock = self._tcp.nextPendingConnection()
            self._pending[sock] = bytearray()
            sock.readyRead.connect(lambda s=sock: self._on_ready(s))
            sock.disconnected.connect(lambda s=sock: self._drop(s))

    def _drop(self, sock: QTcpSocket) -> None:
        self._pending.pop(sock, None)
        sock.deleteLater()

    def _on_ready(self, sock: QTcpSocket) -> None:
        if sock not in self._pending:
            return
        peek = bytes(sock.peek(MAX_HEADER_BYTES + 1).data())
        end = peek.find(b"\r\n\r\n")
        if end < 0:
            if len(peek) > MAX_HEADER_BYTES:
                self._reply(sock, Response.json(413, {"error": "headers too large"}))
            return
        head = _parse_head(peek[:end])
        if head is None:
            self._reply(sock, Response.json(400, {"error": "bad request"}))
            return
        method, target, headers = head
        if urlsplit(target).path == "/ws" and "websocket" in headers.get("upgrade", "").lower():
            ok = host_allowed(headers.get("host")) and origin_allowed(headers.get("origin"), headers.get("host"))
            if not ok:
                self._reply(sock, Response.json(403, {"error": "cross-site WebSocket refused"}))
                return
            self._pending.pop(sock, None)
            sock.readyRead.disconnect()
            sock.disconnected.disconnect()
            self._ws.handleConnection(sock)  # the handshake bytes are still unread (peeked)
            return
        length = int(headers.get("content-length", "0") or 0)
        if length > MAX_BODY_BYTES:
            self._reply(sock, Response.json(413, {"error": "body too large"}))
            return
        if len(peek) < end + 4 + length and sock.bytesAvailable() < end + 4 + length:
            return  # wait for the body (ignored, but must be consumed)
        sock.read(end + 4 + length)
        resp = self.handler.handle(method, target, headers)
        if method.upper() == "POST" and resp.status == 200:
            self.commandReceived.emit(urlsplit(target).path)
        self._reply(sock, resp, head_only=method.upper() == "HEAD")

    def _reply(self, sock: QTcpSocket, resp: Response, head_only: bool = False) -> None:
        lines = [f"HTTP/1.1 {resp.status} {REASONS.get(resp.status, 'OK')}",
                 f"Content-Type: {resp.content_type}", f"Content-Length: {len(resp.body)}",
                 "Cache-Control: no-store", "Connection: close", "X-Content-Type-Options: nosniff"]
        lines += [f"{k}: {v}" for k, v in resp.headers.items()]
        data = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + (b"" if head_only else resp.body)
        self._pending.pop(sock, None)
        sock.write(data)
        sock.disconnectFromHost()

    # ----------------------------------------------------------- WebSocket
    def _on_ws_connection(self) -> None:
        while self._ws.hasPendingConnections():
            ws = self._ws.nextPendingConnection()
            self.clients.append(ws)
            ws.disconnected.connect(lambda w=ws: self._on_ws_closed(w))
            ws.sendTextMessage(json.dumps({"type": "cues", "cues": self.controller.cues()}, ensure_ascii=False))
            ws.sendTextMessage(json.dumps(self._state_message(), ensure_ascii=False))
            self.clientsChanged.emit(len(self.clients))

    def _on_ws_closed(self, ws: QWebSocket) -> None:
        if ws in self.clients:
            self.clients.remove(ws)
            self.clientsChanged.emit(len(self.clients))
        try:
            ws.deleteLater()
        except RuntimeError:  # already gone with its parent
            pass

    def _state_message(self) -> dict[str, Any]:
        msg = {"type": "state"}
        msg.update(self.controller.state())
        return msg

    def notify_state(self) -> None:
        """Something changed on air: push soon (coalesced; free when nobody listens)."""
        if self.clients and not self._push.isActive():
            self._push.start()

    def notify_cues(self) -> None:
        if self.clients:
            self._cues_dirty = True
            if not self._push.isActive():
                self._push.start()

    def _push_state(self) -> None:
        if not self.clients:
            return
        frames = []
        if self._cues_dirty:
            self._cues_dirty = False
            frames.append(json.dumps({"type": "cues", "cues": self.controller.cues()}, ensure_ascii=False))
        frames.append(json.dumps(self._state_message(), ensure_ascii=False))
        for ws in list(self.clients):
            for text in frames:
                ws.sendTextMessage(text)

