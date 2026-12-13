"""Phase 4 tests: REST API + WebSocket state, portable bundles, shortcut profiles,
subtitles, spoken / tone countdown and the DeckLink backend hook.

Engine tests use fake libmpv players; the live path (real libmpv, sockets, audio
device, GPU readback) is covered by the Phase 4 live diagnostic in the README.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEventLoop, QSettings, Qt, QTimer, QUrl  # noqa: E402
from PySide6.QtWebSockets import QWebSocket  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cueplayback.core.audio_countdown import (  # noqa: E402
    DEFAULT_MARKS,
    AudioCountdown,
    CountdownScheduler,
    CountdownSettings,
    phrase_for,
    tone_wav,
)
from cueplayback.core.cue_model import (  # noqa: E402
    AudioTrackInfo,
    Cue,
    CueType,
    MediaMetadata,
    OutputConfig,
    Show,
    SubtitleTrackInfo,
)
from cueplayback.core.decklink import DeckLinkBackend, DeckLinkConfig, PixelFormat, video_mode  # noqa: E402
from cueplayback.core.routing import decklink_outputs  # noqa: E402
from cueplayback.core.show_serializer import (  # noqa: E402
    BundleCancelled,
    export_bundle,
    load_show,
    plan_bundle,
    save_show,
    show_from_dict,
    show_to_dict,
)
from cueplayback.core.show_state import build_cues, build_state  # noqa: E402
from cueplayback.core.shortcut_profiles import (  # noqa: E402
    DEFAULT_PROFILE,
    BROADCAST_PROFILE,
    ShortcutProfile,
    ShortcutProfiles,
)
from cueplayback.core.web_server import (  # noqa: E402
    RequestHandler,
    ServerSettings,
    ShowControlServer,
    host_allowed,
    origin_allowed,
)
from cueplayback.utils.media_probe import parse_ffprobe_json  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def wait(seconds: float) -> None:
    loop = QEventLoop()
    QTimer.singleShot(int(seconds * 1000), loop.quit)
    loop.exec()


def media_cue(name: str = "clip", path: str | Path = __file__, duration: float = 10.0, **kw) -> Cue:
    meta = MediaMetadata(duration=duration, width=1920, height=1080, has_video=True, has_audio=True,
                         audio_tracks=[AudioTrackInfo(1, "aac", 2, "stereo")])
    return Cue(name=name, cue_type=CueType.VIDEO, media_path=str(path), media=meta, **kw)


# --------------------------------------------------------------------------- #
# REST API (request handler, no sockets)
# --------------------------------------------------------------------------- #
class RecordingController:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def instance_id(self) -> str:
        return "foh-rig"

    def instance_name(self) -> str:
        return "FOH Rig"

    def state(self) -> dict:
        return {"active": bool(self.calls), "last": self.calls[-1] if self.calls else None}

    def cues(self) -> list:
        return [{"id": "a", "number": 1, "name": "Walk-in"}]

    def go(self) -> None:
        self.calls.append("go")

    def stop(self) -> None:
        self.calls.append("stop")

    def pause(self) -> None:
        self.calls.append("pause")

    def panic(self) -> None:
        self.calls.append("panic")

    def go_cue(self, number: int) -> bool:
        self.calls.append(f"cue {number}")
        return number in (1, 2)

    def stop_group(self, group_id: int) -> bool:
        self.calls.append(f"group {group_id}")
        return group_id == 1


HOST = {"Host": "192.168.1.20:8770"}


@pytest.fixture
def api():
    ctl = RecordingController()
    return ctl, RequestHandler(ctl, ServerSettings(enabled=True))


def test_server_is_off_by_default_and_settings_round_trip():
    s = ServerSettings()
    assert not s.enabled and s.port == 8770 and s.allow_control and s.api_key == ""
    back = ServerSettings.from_dict(ServerSettings(True, 9000, False, False, "k").to_dict())
    assert back.to_dict() == {"enabled": True, "port": 9000, "bind_all": False, "allow_control": False, "api_key": "k"}
    assert ServerSettings.from_dict({"port": "nope"}).port == 8770
    assert ServerSettings.from_dict({"port": 70000}).port == 8770
    assert ServerSettings.from_dict(None).enabled is False


def test_status_cues_instance_and_views(api):
    ctl, h = api
    r = h.handle("GET", "/api/status", HOST)
    assert r.status == 200 and r.payload() == {"active": False, "last": None}
    assert h.handle("GET", "/api/cues", HOST).payload()["cues"][0]["name"] == "Walk-in"
    assert h.handle("GET", "/api", HOST).payload() == {"id": "foh-rig", "name": "FOH Rig", "control": True}
    for path, title in (("/countdown", b"<title>Countdown"), ("/playlist", b"<title>Playlist")):
        r = h.handle("GET", path, HOST)
        assert r.status == 200 and r.content_type.startswith("text/html") and title in r.body
    assert b"foh-rig" in h.handle("GET", "/", HOST).body
    assert h.handle("GET", "/nope", HOST).status == 404
    assert ctl.calls == []  # reads never act


@pytest.mark.parametrize("command", ["go", "stop", "pause", "panic"])
def test_transport_commands_need_post(api, command):
    ctl, h = api
    get = h.handle("GET", f"/api/{command}", HOST)
    assert get.status == 405 and get.headers["Allow"] == "POST" and ctl.calls == []
    r = h.handle("POST", f"/api/{command}", HOST)
    assert r.status == 200 and r.payload()["ok"] and r.payload()["action"] == command
    assert r.payload()["status"]["last"] == command  # response carries the new state
    assert ctl.calls == [command]


def test_cue_and_group_endpoints(api):
    ctl, h = api
    assert h.handle("POST", "/api/cue/2/go", HOST).payload()["action"] == "cue 2 go"
    assert h.handle("POST", "/api/cue/7/go", HOST).status == 404
    assert h.handle("POST", "/api/cue/abc/go", HOST).status == 400
    assert h.handle("POST", "/api/group/1/stop", HOST).status == 200
    assert h.handle("POST", "/api/group/5/stop", HOST).status == 404
    assert h.handle("POST", "/api/group/x/stop", HOST).status == 404
    assert h.handle("DELETE", "/api/go", HOST).status == 405
    assert ctl.calls == ["cue 2", "cue 7", "group 1", "group 5"]


def test_instance_scoped_paths(api):
    ctl, h = api
    assert h.handle("POST", "/api/foh-rig/go", HOST).status == 200
    assert h.handle("POST", "/api/FOH-RIG/cue/1/go", HOST).status == 200  # case-insensitive id
    assert h.handle("GET", "/api/foh-rig/status", HOST).status == 200
    wrong = h.handle("POST", "/api/stage-left/go", HOST)
    assert wrong.status == 404 and wrong.payload()["instance"] == "foh-rig"
    assert ctl.calls == ["go", "cue 1"]


def test_control_can_be_disabled_or_key_protected():
    ctl = RecordingController()
    h = RequestHandler(ctl, ServerSettings(enabled=True, allow_control=False))
    assert h.handle("POST", "/api/go", HOST).status == 403
    assert h.handle("GET", "/api/status", HOST).status == 200  # views and status stay available
    h = RequestHandler(ctl, ServerSettings(enabled=True, api_key="s3cret"))
    assert h.handle("POST", "/api/go", HOST).status == 401
    assert h.handle("POST", "/api/go", {**HOST, "X-API-Key": "wrong"}).status == 401
    assert h.handle("POST", "/api/go", {**HOST, "X-API-Key": "s3cret"}).status == 200
    assert h.handle("POST", "/api/stop?key=s3cret", HOST).status == 200
    assert ctl.calls == ["go", "stop"]


def test_cross_site_and_rebinding_requests_are_refused(api):
    ctl, h = api
    evil = {**HOST, "Origin": "http://evil.example"}
    assert h.handle("POST", "/api/go", evil).status == 403
    assert h.handle("POST", "/api/go", {**HOST, "Origin": "http://192.168.1.20:8770"}).status == 200  # own page
    assert h.handle("POST", "/api/go", {"Host": "attacker.example:8770"}).status == 403
    assert ctl.calls == ["go"]
    assert host_allowed("10.0.0.5:8770") and host_allowed("[::1]:8770") and host_allowed("localhost:8770")
    assert host_allowed("rig-pc:8770", {"rig-pc"}) and not host_allowed("rig-pc.evil.com", {"rig-pc"})
    assert origin_allowed(None, "x") and not origin_allowed("http://a:1", "b:1")


# --------------------------------------------------------------------------- #
# State payloads from a (fake-player) engine
# --------------------------------------------------------------------------- #
class FakePlayer:
    def __init__(self) -> None:
        self.commands: list[tuple] = []
        self.audio_device_list = [{"name": "auto", "description": "Autoselect"},
                                  {"name": "wasapi/{com}", "description": "Comms"}]
        self.terminated = False

    def register_event_callback(self, fn) -> None:
        self.event_cb = fn

    def observe_property(self, name, fn) -> None:
        pass

    def command(self, *args) -> None:
        self.commands.append(args)

    def command_async(self, *args, callback=None) -> None:
        self.commands.append(args)

    def terminate(self) -> None:
        self.terminated = True

    def sets(self) -> dict:
        return {c[1]: c[2] for c in self.commands if c[0] == "set"}

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return None


@pytest.fixture
def engine(app):
    from cueplayback.core.playback_engine import PlaybackEngine

    eng = PlaybackEngine(player_factory=FakePlayer)
    yield eng
    eng.hard_stop()
    eng.shutdown()


def _ready(engine) -> None:
    for deck in engine.pool.decks:
        if deck.active:
            deck.ready = True
    for g in list(engine.groups.values()):
        g._tick()


def _sheet_show() -> Show:
    show = Show(name="Gala", instance_name="FOH Rig")
    show.add_group()
    cues = show.cues
    cues.append(Cue.separator("ACT ONE"))
    cues.append(media_cue("Opener"))
    cues.append(media_cue("Bed", group=2))
    cues.append(media_cue("Closer"))
    return show


def test_websocket_state_payload_idle_and_on_air(engine):
    show = _sheet_show()
    engine.configure(show)
    idle = build_state(show, engine)
    assert idle["instance"] == {"id": "foh-rig", "name": "FOH Rig"}
    assert idle["active"] is False and idle["cue"] is None and idle["state_label"] == "Idle"
    assert idle["next"]["name"] == "Opener" and idle["next"]["number"] == 1
    assert [g["id"] for g in idle["groups"]] == [1, 2] and idle["on_air"] == []

    sep, opener, bed, closer = list(show.cues)
    engine.go(opener, closer)
    engine.go(bed)
    show.cues.advance_from(bed.id)
    _ready(engine)
    st = build_state(show, engine)
    assert st["active"] and st["state_label"] == "Playing"
    assert st["cue"]["name"] == "Bed" and st["cue"]["number"] == 2 and st["cue"]["group"] == 2  # primary group
    assert set(st["on_air"]) == {opener.id, bed.id}
    assert st["next"]["name"] == "Closer" and st["standby_id"] == closer.id
    assert {g["id"]: g["active"] for g in st["groups"]} == {1: True, 2: True}
    json.dumps(st)  # must be JSON-serialisable as is


def test_cue_sheet_payload_numbers_like_the_console():
    show = _sheet_show()
    sheet = build_cues(show)
    assert [(c["number"], c["name"], c["separator"]) for c in sheet] == [
        (None, "ACT ONE", True), (1, "Opener", False), (2, "Bed", False), (3, "Closer", False)]
    assert sheet[2]["group"] == 2 and sheet[2]["group_color"].startswith("#")
    assert sheet[1]["duration"] == 10.0


def test_live_server_http_and_websocket(app):
    ctl = RecordingController()
    server = ShowControlServer(ctl, ServerSettings(enabled=True, port=0, bind_all=False))
    assert server.start() and server.listening and server.port > 0
    base = f"http://127.0.0.1:{server.port}"

    def fetch(method, path):
        out = {}

        def run():
            req = urllib.request.Request(base + path, method=method, data=b"" if method == "POST" else None)
            try:
                with urllib.request.urlopen(req, timeout=3) as r:
                    out["r"] = (r.status, json.loads(r.read()))
            except urllib.error.HTTPError as e:
                out["r"] = (e.code, None)

        t = threading.Thread(target=run)
        t.start()
        while t.is_alive():
            wait(0.01)
        return out["r"]

    try:
        assert fetch("GET", "/api/status") == (200, {"active": False, "last": None})
        msgs: list[dict] = []
        ws = QWebSocket()
        ws.textMessageReceived.connect(lambda text: msgs.append(json.loads(text)))
        ws.open(QUrl(f"ws://127.0.0.1:{server.port}/ws"))
        t0 = time.monotonic()
        while len(msgs) < 2 and time.monotonic() - t0 < 3:
            wait(0.02)
        assert [m["type"] for m in msgs] == ["cues", "state"] and len(server.clients) == 1
        status, body = fetch("POST", "/api/go")
        assert status == 200 and body["action"] == "go" and ctl.calls == ["go"]
        msgs.clear()
        for _ in range(20):  # a burst of changes is coalesced into one push
            server.notify_state()
        wait(0.3)
        assert [m["type"] for m in msgs] == ["state"] and msgs[0]["last"] == "go"
        server.notify_cues()
        wait(0.3)
        assert [m["type"] for m in msgs[1:]] == ["cues", "state"]
        ws.close()
        wait(0.2)
        assert server.clients == []
    finally:
        server.stop()
    assert not server.listening


def test_no_push_work_without_viewers(app):
    server = ShowControlServer(RecordingController(), ServerSettings(enabled=True))
    server.notify_state()
    server.notify_cues()
    assert not server._push.isActive()  # nobody connected: nothing scheduled, nothing serialised


# --------------------------------------------------------------------------- #
# Portable bundles
# --------------------------------------------------------------------------- #
def _media_tree(tmp_path: Path) -> dict[str, Path]:
    a, b = tmp_path / "shoot" / "day1", tmp_path / "shoot" / "day2"
    a.mkdir(parents=True)
    b.mkdir(parents=True)
    files = {"intro": a / "intro.mp4", "intro2": b / "intro.mp4", "loop": a / "loop.mov",
             "thumb": a / "intro.png", "subs": a / "intro.srt"}
    for i, p in enumerate(files.values()):
        p.write_bytes(bytes([i]) * (1000 + i))
    return files


def _bundle_show(files: dict[str, Path]) -> Show:
    show = Show(name="Tour")
    c1 = media_cue("Intro", files["intro"], thumbnail_path=str(files["thumb"]), subtitle_file=str(files["subs"]),
                   subtitles_enabled=True)
    c2 = media_cue("Intro (alt)", files["intro2"])  # same file name, different folder
    c3 = media_cue("Loop", files["loop"])
    c4 = media_cue("Loop again", files["loop"])  # same file used twice
    for c in (c1, c2, c3, c4):
        show.cues.append(c)
    return show


def test_bundle_plan_copies_each_file_once_and_renames_clashes(tmp_path):
    files = _media_tree(tmp_path)
    mapping, missing = plan_bundle(_bundle_show(files))
    assert missing == []
    assert mapping[str(files["intro"].resolve())] == "Media/intro.mp4"
    assert mapping[str(files["intro2"].resolve())] == "Media/intro (2).mp4"
    assert mapping[str(files["thumb"].resolve())] == "Media/Thumbnails/intro.png"
    assert mapping[str(files["subs"].resolve())] == "Media/intro.srt"
    assert len(mapping) == 5  # loop.mov once


def test_export_bundle_rewrites_relative_paths_and_survives_a_move(tmp_path):
    files = _media_tree(tmp_path)
    show = _bundle_show(files)
    progress = []
    res = export_bundle(show, tmp_path / "out", progress=lambda d, t, n: progress.append((d, t)))
    root = tmp_path / "out" / "Tour"
    assert res.show_path == root / "Tour.cueplay" and len(res.copied) == 5 and not res.missing
    assert progress[-1][0] == progress[-1][1] == res.total_bytes
    raw = json.loads(res.show_path.read_text(encoding="utf-8"))
    assert raw["portable"] is True
    assert [c["media_path"] for c in raw["cues"]] == ["Media/intro.mp4", "Media/intro (2).mp4",
                                                     "Media/loop.mov", "Media/loop.mov"]
    assert raw["cues"][0]["thumbnail_path"] == "Media/Thumbnails/intro.png"
    assert raw["cues"][0]["subtitle_file"] == "Media/intro.srt"
    # the original show is untouched
    assert show.cues.playable_cues()[0].media_path == str(files["intro"])
    # move the bundle to "another laptop" (and delete the originals)
    moved = tmp_path / "elsewhere" / "Tour copy"
    shutil.copytree(root, moved)
    shutil.rmtree(tmp_path / "shoot")
    reopened = load_show(moved / "Tour.cueplay")
    c1 = reopened.cues.playable_cues()[0]
    assert Path(c1.media_path) == (moved / "Media" / "intro.mp4").resolve()
    assert Path(c1.thumbnail_path).is_file() and Path(c1.subtitle_file).is_file()
    assert reopened.portable and all(not c.media_missing for c in reopened.cues)


def test_bundle_copy_never_points_back_at_the_original_bundle(tmp_path):
    files = _media_tree(tmp_path)
    res = export_bundle(_bundle_show(files), tmp_path / "out")
    copy = tmp_path / "copy"
    shutil.copytree(res.show_path.parent, copy)  # the original bundle still exists
    reopened = load_show(copy / "Tour.cueplay")
    assert all(str(copy.resolve()) in c.media_path for c in reopened.cues)
    # saving the opened bundle keeps it portable
    save_show(reopened, copy / "Tour.cueplay")
    assert json.loads((copy / "Tour.cueplay").read_text(encoding="utf-8"))["cues"][0]["media_path"] == "Media/intro.mp4"


def test_bundle_reports_missing_files_and_refuses_non_empty_target(tmp_path):
    files = _media_tree(tmp_path)
    show = _bundle_show(files)
    files["loop"].unlink()
    res = export_bundle(show, tmp_path / "out")
    assert res.missing == [str(files["loop"].resolve())] and len(res.copied) == 4
    with pytest.raises(Exception, match="not empty"):
        export_bundle(show, tmp_path / "out")
    assert export_bundle(show, tmp_path / "out", overwrite=True).show_path.is_file()


def test_bundle_cancel_removes_partial_files(tmp_path):
    files = _media_tree(tmp_path)
    calls = {"n": 0}

    def cancelled():
        calls["n"] += 1
        return calls["n"] > 2

    with pytest.raises(BundleCancelled):
        export_bundle(_bundle_show(files), tmp_path / "out", cancelled=cancelled)
    left = [p for p in (tmp_path / "out").rglob("*") if p.is_file()]
    assert left == []


def test_phase3_files_still_resolve_absolute_paths_first(tmp_path):
    media = tmp_path / "m.mp4"
    media.write_bytes(b"x")
    show = Show()
    show.cues.append(media_cue("A", media))
    path = save_show(show, tmp_path / "shows" / "a.cueplay")
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["portable"] is False and raw["cues"][0]["media_path"] == str(media.resolve())
    assert load_show(path).cues.playable_cues()[0].media_path == str(media.resolve())


# --------------------------------------------------------------------------- #
# Keyboard shortcut profiles
# --------------------------------------------------------------------------- #
@pytest.fixture
def ini(tmp_path, app):
    return QSettings(str(tmp_path / "keys.ini"), QSettings.Format.IniFormat)


def test_default_profile_matches_phase2_keys(ini):
    profiles = ShortcutProfiles(ini)
    assert profiles.active_name == DEFAULT_PROFILE
    p = profiles.active
    assert p.command_for("Return") == "go" and p.command_for("Enter") == "go"
    assert p.command_for("Space") == "play_pause" and p.command_for("Esc") == "stop"
    assert p.command_for("F12") == "panic" and p.command_for("Shift+Esc") == "panic"
    assert p.command_for("PgUp") == "previous_cue" and p.command_for("PgDown") == "next_cue"
    assert p.command_for("Ctrl+Q") is None and p.conflicts() == []


def test_switching_to_spacebar_go_broadcast_and_persistence(ini):
    profiles = ShortcutProfiles(ini)
    profiles.set_active(BROADCAST_PROFILE)
    assert profiles.active.command_for("Space") == "go" and profiles.active.command_for("Down") == "next_cue"
    again = ShortcutProfiles(ini)  # e.g. next launch
    assert again.active_name == BROADCAST_PROFILE and again.active.command_for("Space") == "go"
    with pytest.raises(KeyError):
        again.set_active("No Such Profile")


def test_retired_builtin_profile_name_migrates_on_startup(ini, monkeypatch):
    from cueplayback.core import shortcut_profiles as sp

    assert set(sp.LEGACY_PROFILE_DIGESTS.values()) == {BROADCAST_PROFILE}
    monkeypatch.setitem(sp.LEGACY_PROFILE_DIGESTS, sp.name_digest("Old Layout"), BROADCAST_PROFILE)
    ini.setValue(ShortcutProfiles.KEY_ACTIVE, "  old layout ")  # case / spacing as an old build saved it
    profiles = ShortcutProfiles(ini)
    assert profiles.active_name == BROADCAST_PROFILE and profiles.active.command_for("Space") == "go"
    assert ini.value(ShortcutProfiles.KEY_ACTIVE) == BROADCAST_PROFILE  # persisted: migrates once
    assert sp.migrate_profile_name("FOH Operator") == "FOH Operator"
    ini.setValue(ShortcutProfiles.KEY_PROFILES, '[{"name": "Old Layout", "bindings": {"go": ["G"]}}]')
    ini.setValue(ShortcutProfiles.KEY_ACTIVE, "Old Layout")  # a custom profile of that name wins
    assert ShortcutProfiles(ini).active_name == "Old Layout"


def test_custom_profiles_duplicate_edit_delete(ini):
    profiles = ShortcutProfiles(ini)
    with pytest.raises(ValueError):
        profiles.save_profile(ShortcutProfile(DEFAULT_PROFILE, {}))  # built-ins are read-only
    with pytest.raises(ValueError):
        profiles.delete(BROADCAST_PROFILE)
    custom = profiles.duplicate(DEFAULT_PROFILE, "FOH Operator")
    custom.bindings["go"] = ["G", "Return"]
    custom.bindings["play_pause"] = ["ctrl+p"]  # normalised to portable text
    profiles.save_profile(ShortcutProfile(custom.name, custom.bindings))
    profiles.set_active("FOH Operator")
    reloaded = ShortcutProfiles(ini)
    assert reloaded.names() == [DEFAULT_PROFILE, BROADCAST_PROFILE, "FOH Operator"]
    p = reloaded.active
    assert p.command_for("G") == "go" and p.command_for("Ctrl+P") == "play_pause" and p.command_for("Space") is None
    with pytest.raises(ValueError):
        reloaded.duplicate(DEFAULT_PROFILE, "FOH Operator")  # name taken
    reloaded.delete("FOH Operator")
    assert reloaded.active_name == DEFAULT_PROFILE and ShortcutProfiles(ini).names()[-1] == BROADCAST_PROFILE


def test_conflicts_and_bad_keys():
    p = ShortcutProfile("x", {"go": ["Space", "not a key!!"], "play_pause": ["Space"], "stop": ["Esc", "Esc"]})
    assert p.bindings["stop"] == ["Esc"] and "not a key!!" not in p.bindings["go"]
    assert p.conflicts() == [("Space", "go", "play_pause")]
    assert p.command_for("Space") == "go"  # first binding wins until fixed


def test_key_filter_uses_the_active_profile(app):
    from cueplayback.ui.main_window import TransportKeyFilter

    class W:
        keymap = ShortcutProfile("t", {"go": ["Return", "Enter"], "panic": ["Shift+Esc"],
                                       "next_cue": ["Down"]}).keymap()

    f = TransportKeyFilter.__new__(TransportKeyFilter)
    f.window = W()
    K, M = Qt.Key, Qt.KeyboardModifier
    assert f.command_for(K.Key_Return, M.NoModifier) == "go"
    assert f.command_for(K.Key_Enter, M.KeypadModifier) == "go"  # keypad Enter
    assert f.command_for(K.Key_Escape, M.ShiftModifier) == "panic"
    assert f.command_for(K.Key_Escape, M.NoModifier) is None
    assert f.command_for(K.Key_Down, M.KeypadModifier) == "next_cue"
    assert f.command_for(K.Key_Shift, M.ShiftModifier) is None
    W.keymap = ShortcutProfile("m", {"go": ["Space"]}).keymap()  # profile switched
    assert f.command_for(K.Key_Space, M.NoModifier) == "go"


# --------------------------------------------------------------------------- #
# Subtitles
# --------------------------------------------------------------------------- #
def test_subtitle_plan():
    cue = media_cue()
    assert cue.subtitle_plan() == ("no", None)  # off by default
    cue.subtitles_enabled = True
    assert cue.subtitle_plan() == ("auto", None)
    cue.media.subtitle_tracks = [SubtitleTrackInfo(1, "subrip", "eng"), SubtitleTrackInfo(2, "ass", "fra", "French")]
    assert cue.subtitle_plan() == ("1", None)  # first embedded track (mpv's auto skips unflagged tracks)
    cue.subtitle_track = 2
    assert cue.subtitle_plan() == ("2", None)
    cue.subtitle_file = "C:/subs/show.ass"
    assert cue.subtitle_plan() == ("external", "C:/subs/show.ass")  # file wins
    cue.subtitle_track = 0
    assert cue.subtitle_track is None
    audio = Cue("a", CueType.AUDIO, subtitles_enabled=True, subtitle_file="x.srt")
    assert audio.subtitle_plan() == ("no", None)
    assert SubtitleTrackInfo(2, "ass", "fra", "French", True).label == "2. French · fra · ass · forced"


def test_subtitle_settings_round_trip_with_relative_file(tmp_path):
    media, subs = tmp_path / "v.mkv", tmp_path / "subs" / "v.srt"
    subs.parent.mkdir()
    media.write_bytes(b"v")
    subs.write_text("1\n", encoding="utf-8")
    show = Show()
    cue = media_cue("V", media, subtitles_enabled=True, subtitle_track=2, subtitle_file=str(subs))
    cue.media.subtitle_tracks = [SubtitleTrackInfo(1, "subrip", "eng", "English")]
    show.cues.append(cue)
    data = show_to_dict(show, tmp_path / "s.cueplay")
    entry = data["cues"][0]
    assert entry["subtitle_file_relative"] == "subs/v.srt"
    back = show_from_dict(json.loads(json.dumps(data)), tmp_path / "s.cueplay").cues.playable_cues()[0]
    assert back.subtitles_enabled and back.subtitle_track == 2 and Path(back.subtitle_file) == subs.resolve()
    assert back.media.subtitle_tracks[0].title == "English"
    old = dict(entry)  # a Phase 3 file has none of the keys
    for k in ("subtitles_enabled", "subtitle_track", "subtitle_file", "subtitle_file_relative"):
        old.pop(k)
    legacy = Cue.from_dict(old)
    assert not legacy.subtitles_enabled and legacy.subtitle_file is None


def test_probe_lists_subtitle_streams():
    meta = parse_ffprobe_json({"format": {"duration": "5"}, "streams": [
        {"codec_type": "video", "codec_name": "h264", "width": 640, "height": 360},
        {"codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "eng", "title": "English"}},
        {"codec_type": "subtitle", "codec_name": "ass", "tags": {"language": "und"}, "disposition": {"forced": 1}},
    ]})
    assert [(t.index, t.codec, t.language, t.forced) for t in meta.subtitle_tracks] == [
        (1, "subrip", "eng", False), (2, "ass", None, True)]


def test_deck_attaches_external_subtitles_and_selects_tracks(engine):
    show = Show()
    engine.configure(show)
    cue = media_cue("Sub", subtitles_enabled=True, subtitle_file="C:/subs/a.ass")
    show.cues.append(cue)
    engine.go(cue)
    deck = next(d for d in engine.pool.decks if d.cue is cue)
    cmds = deck.player.commands
    assert ("change-list", "sub-files", "clr", "") in cmds
    assert ("change-list", "sub-files", "append", "C:/subs/a.ass") in cmds
    attach = cmds.index(("change-list", "sub-files", "append", "C:/subs/a.ass"))
    assert attach < next(i for i, c in enumerate(cmds) if c[0] == "loadfile")  # before the file opens
    cue.subtitles_enabled = False
    _ready(engine)
    assert deck.player.sets()["sid"] == "no" and deck.player.sets()["sub-visibility"] == "no"
    cue.subtitles_enabled, cue.subtitle_file, cue.subtitle_track = True, None, 3
    _ready(engine)
    assert deck.player.sets()["sid"] == "3" and deck.player.sets()["sub-visibility"] == "yes"


def test_plain_cue_clears_subtitles_left_by_the_previous_cue(engine):
    show = Show()
    engine.configure(show)
    a = media_cue("A", subtitles_enabled=True, subtitle_file="C:/s.srt")
    b = media_cue("B")
    show.cues.append(a)
    show.cues.append(b)
    engine.go(a)
    _ready(engine)
    engine.go(b)
    deck_b = next(d for d in engine.pool.decks if d.cue is b)
    cmds = deck_b.player.commands
    last_clr = max(i for i, c in enumerate(cmds) if c[:3] == ("change-list", "sub-files", "clr"))
    assert not any(c[:3] == ("change-list", "sub-files", "append") for c in cmds[last_clr:])
    assert deck_b.player.sets().get("sid") == "no"


# --------------------------------------------------------------------------- #
# Spoken / tone countdown
# --------------------------------------------------------------------------- #
def _run(sched: CountdownScheduler, cue: str, start: float, end: float, step: float = 1 / 30,
         playing: bool = True) -> list[int]:
    out, r = [], start
    sched.update(cue, r, playing)
    while r > end:
        r = max(end, r - step)
        m = sched.update(cue, r, playing)
        if m is not None:
            out.append(m)
    return out


def test_countdown_announces_each_mark_once():
    s = CountdownScheduler()
    assert _run(s, "a", 75, 0) == [60, 30, 10, 5, 4, 3, 2, 1]
    assert s.update("a", 0.0, True) is None


def test_countdown_never_announces_on_cue_start_or_while_paused():
    s = CountdownScheduler()
    assert s.update("a", 4.5, True) is None  # cue starts with 4.5 s left: silent at first sample
    assert _run(s, "a", 4.5, 0) == [4, 3, 2, 1]
    s = CountdownScheduler()
    assert _run(s, "b", 12, 0, playing=False) == []


def test_countdown_seek_forward_is_silent_and_seek_back_rearms():
    s = CountdownScheduler()
    _run(s, "a", 40, 35)
    assert s.update("a", 7.0, True) is None  # jumped over 30 and 10: no burst of announcements
    assert _run(s, "a", 7.0, 4.5) == [5]
    s.update("a", 40.0, True)  # seek back
    assert _run(s, "a", 40.0, 29) == [30]
    s.update("b", 20.0, True)  # new cue resets
    assert _run(s, "b", 20.0, 9.5) == [10]


def test_countdown_settings_validation():
    s = CountdownSettings.from_dict({"enabled": True, "mode": "bogus", "marks": [5, "x", 0, 30, 5], "volume": 9})
    assert s.enabled and s.mode == "voice" and s.marks == (30, 5) and s.volume == 1.0
    assert CountdownSettings.from_dict(None).enabled is False and CountdownSettings().marks == DEFAULT_MARKS
    assert phrase_for(60) == "one minute" and phrase_for(30) == "thirty seconds" and phrase_for(3) == "three"


def test_tone_clips_are_valid_wavs(tmp_path):
    p = tone_wav(tmp_path / "t.wav", 5)
    with wave.open(str(p)) as w:
        assert w.getnchannels() == 1 and w.getframerate() == 48000 and 0.1 < w.getnframes() / 48000 < 0.2
    with wave.open(str(tone_wav(tmp_path / "t60.wav", 60))) as w:
        assert w.getnframes() / 48000 > 0.5  # three pips for a minute mark


def test_audio_countdown_uses_its_own_player_on_the_comms_device(app, tmp_path):
    players: list[FakePlayer] = []

    def factory():
        players.append(FakePlayer())
        return players[-1]

    cd = AudioCountdown(player_factory=factory, clip_dir=tmp_path)
    from cueplayback.core.playback_engine import PlaybackStatus

    status = PlaybackStatus(active=True, cue_id="c", remaining=6.0)
    cd.feed(status)
    assert players == [] and not cd.active  # disabled: no player, feed is a no-op
    cd.apply(CountdownSettings(True, "tone", "wasapi/{com}", 0.5, (5, 1)))
    assert cd.active and len(players) == 1
    p = players[0]
    assert ("set", "audio-device", "wasapi/{com}") in p.commands and ("set", "volume", "50") in p.commands
    # The comms interface unplugged: announcements fall back to the default output.
    p.audio_device_list = [{"name": "auto", "description": "Autoselect"}]
    cd.apply(CountdownSettings(True, "tone", "wasapi/{com}", 0.6, (5, 1)))
    assert p.commands[-2:] == [("set", "audio-device", "auto"), ("set", "volume", "60")]
    p.audio_device_list.append({"name": "wasapi/{com}", "description": "Comms"})
    cd.apply(CountdownSettings(True, "tone", "wasapi/{com}", 0.5, (5, 1)))
    assert ("set", "audio-device", "wasapi/{com}") == p.commands[-2]
    heard = []
    cd.announced.connect(heard.append)
    for r in (6.0, 5.5, 4.9, 1.2, 0.9):  # 4.9 -> 1.2 is a seek (silent); 1.2 -> 0.9 crosses "1"
        status.remaining = r
        cd.feed(status)
    assert heard == [5, 1]
    loads = [c for c in p.commands if c[0] == "loadfile"]
    assert loads and loads[0][1].endswith("tone_5.wav") and Path(loads[0][1]).is_file()
    status.looping = True  # infinite loop: stays silent
    cd.scheduler.reset()
    for r in (6.0, 4.9):
        status.remaining = r
        cd.feed(status)
    assert heard == [5, 1]  # nothing new
    cd.apply(CountdownSettings(False))
    assert not cd.active and p.terminated


# --------------------------------------------------------------------------- #
# DeckLink backend hook
# --------------------------------------------------------------------------- #
def test_decklink_config_is_stored_with_the_output_only_when_used():
    out = OutputConfig("main", "Main")
    assert "decklink" not in out.to_dict()
    out.decklink = {"enabled": True, "device": "dl-1", "mode": "1080i50", "pixel_format": "10bit_yuv", "genlock": True}
    back = OutputConfig.from_dict(json.loads(json.dumps(out.to_dict())))
    assert back.decklink == DeckLinkConfig(True, "dl-1", "1080i50", PixelFormat.YUV10, True, False, True)
    bad = DeckLinkConfig.from_dict({"mode": "999p", "pixel_format": "12bit"})
    assert bad.mode == "1080p50" and bad.pixel_format is PixelFormat.YUV10
    assert video_mode("2160p50").width == 3840 and video_mode("1080i59.94").interlaced
    show = Show()
    show.add_output()
    show.outputs[1].decklink = DeckLinkConfig(enabled=True)
    assert [oid for oid, _cfg in decklink_outputs(show)] == [show.outputs[1].id]


def test_decklink_falls_back_gracefully_without_bridge(monkeypatch):
    monkeypatch.setattr("cueplayback.core.decklink.drivers_installed", lambda: False)
    backend = DeckLinkBackend()
    st = backend.status()
    assert not st.available and st.backend == "none" and "fall back" in st.message
    assert backend.open(DeckLinkConfig(enabled=True)) is None
    assert backend.open(DeckLinkConfig(enabled=False)) is None


class FakeBridge:
    BACKEND_NAME = "fake-sdk"

    def __init__(self, devices, fail=False):
        self.devices, self.fail, self.opened = devices, fail, []

    def list_devices(self):
        if self.fail:
            raise OSError("driver crashed")
        return self.devices

    def open_output(self, device_id, mode, pixel_format, genlock, sync_group):
        self.opened.append((device_id, mode.id, pixel_format, genlock, sync_group))
        return object()


def test_decklink_bridge_negotiates_format_and_genlock():
    bridge = FakeBridge([{"id": "dl-1", "name": "DeckLink Mini Monitor", "supports_10bit": False},
                         {"id": "dl-2", "name": "DeckLink 8K Pro", "has_reference": True}])
    backend = DeckLinkBackend(bridge)
    st = backend.status()
    assert st.available and [d.name for d in st.devices] == ["DeckLink Mini Monitor", "DeckLink 8K Pro"]
    assert backend.open(DeckLinkConfig(True, "dl-1", "1080p25", PixelFormat.YUV10, genlock=True)) is not None
    assert backend.open(DeckLinkConfig(True, "dl-2", "2160p50", PixelFormat.YUV10, True, True)) is not None
    assert bridge.opened == [("dl-1", "1080p25", "8bit_yuv", False, False),  # no 10-bit, no reference
                             ("dl-2", "2160p50", "10bit_yuv", True, True)]
    broken = DeckLinkBackend(FakeBridge([], fail=True))
    assert not broken.status().available and broken.open(DeckLinkConfig(enabled=True)) is None
    assert not DeckLinkBackend(FakeBridge([])).status().available  # bridge but no card connected


# --------------------------------------------------------------------------- #
# Show Control menu actions open their dialogs (regression: urls() raised on
# "all interfaces", so the dialog failed while being built and nothing appeared)
# --------------------------------------------------------------------------- #
def test_server_urls_list_lan_addresses_when_bound_to_all_interfaces(app):
    server = ShowControlServer(RecordingController(), ServerSettings(enabled=True, port=0, bind_all=True))
    assert server.start()
    try:
        urls = server.urls("/countdown")
        assert urls and all(u.startswith("http://") and u.endswith(f":{server.port}/countdown") for u in urls)
        assert not any(u.startswith("http://127.") for u in urls[:-1])
    finally:
        server.stop()


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    from cueplayback.ui import show_control
    from cueplayback.ui.main_window import MainWindow

    opened: list[tuple[object, int]] = []

    def fake_exec(dlg):  # record instead of blocking in a modal loop
        opened.append((dlg, dlg.tabs.currentIndex()))
        return 0

    monkeypatch.setattr(show_control.ShowControlDialog, "exec", fake_exec)
    from cueplayback.ui import main_window

    ini = str(tmp_path / "app.ini")  # every QSettings the window opens (shortcuts, recent, web): never the user's
    monkeypatch.setattr(main_window, "QSettings", lambda *_a, **_k: QSettings(ini, QSettings.Format.IniFormat))
    w = MainWindow()
    w.opened = opened
    yield w
    w._stop_web()
    w.countdown.shutdown()
    w._dirty = False
    w.close()


@pytest.mark.parametrize("web_on", [False, True], ids=["web-off", "web-on-all-interfaces"])
def test_show_control_menu_actions_open_their_dialogs(window, web_on):
    from cueplayback.ui.show_control import ShowControlDialog

    if web_on:
        window.apply_show_control(ServerSettings(True, 0, True, True, ""), window.countdown_saved, {})
        assert window.web is not None and window.web.listening
    window.act_show_control.trigger()
    window.act_decklink.trigger()
    assert [type(d) for d, _tab in window.opened] == [ShowControlDialog, ShowControlDialog]
    assert [tab for _d, tab in window.opened] == [ShowControlDialog.TAB_WEB, ShowControlDialog.TAB_DECKLINK]
    settings_dlg, decklink_dlg = (d for d, _tab in window.opened)
    if web_on:
        assert "/countdown" in settings_dlg.web_urls.text()
        assert window.web_status.text().startswith("🌐")
    assert decklink_dlg.dl_table.rowCount() == len(window.show_doc.outputs)
    assert decklink_dlg.dl_status.text()  # fallback message without a card

