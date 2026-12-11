"""Phase 2 model tests: speed, loop counts, goto, in/out transitions, separators,
thumbnails, test card settings and .cueplay v2 serialization (with v1 compatibility)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cueplayback.core.cue_model import (
    MAX_SPEED,
    MIN_SPEED,
    Cue,
    CueList,
    CueType,
    FollowAction,
    MediaMetadata,
    Show,
    TestCardSettings,
    Transition,
    TransitionType,
    Trim,
)
from cueplayback.core import playback_engine
from cueplayback.core.playback_engine import Fade, Stopwatch
from cueplayback.core.show_serializer import FORMAT_ID, FORMAT_VERSION, load_show, save_show, show_from_dict
from cueplayback.utils.media_probe import parse_ffprobe_json, thumbnail_cache_key


def video(name: str, **kw) -> Cue:
    return Cue(name=name, cue_type=CueType.VIDEO, media_path=f"{name}.mp4", **kw)


# --------------------------------------------------------------------------- #
# Speed / loops / goto fields
# --------------------------------------------------------------------------- #
def test_speed_is_clamped_and_scales_duration():
    cue = video("a", media=MediaMetadata(duration=60.0))
    assert cue.speed == 1.0 and cue.pitch_correction is True
    cue.speed = 2.0
    assert cue.duration == 30.0
    cue.speed = 0.5
    assert cue.duration == 120.0
    cue.speed = 99
    assert cue.speed == MAX_SPEED
    cue.speed = 0
    assert cue.speed == MIN_SPEED
    cue.speed = "fast"
    assert cue.speed == 1.0


def test_loop_count_normalisation_and_end_action():
    cue = video("a")
    cue.follow_action = FollowAction.LOOP
    assert cue.loop_count is None and cue.is_infinite_loop
    assert cue.end_action is FollowAction.LOOP
    cue.loop_count = 3
    assert not cue.is_infinite_loop and cue.end_action is FollowAction.STOP
    cue.loop_then = FollowAction.AUTO_CONTINUE
    assert cue.end_action is FollowAction.AUTO_CONTINUE
    cue.loop_then = FollowAction.LOOP  # nonsensical -> stop
    assert cue.loop_then is FollowAction.STOP
    for bad in (0, -2, None, "x"):
        cue.loop_count = bad
        assert cue.loop_count is None
    cue.loop_count = 10**9
    assert cue.loop_count == 9999


def test_follow_labels():
    a, b = video("a"), video("b")
    cl = CueList([a, b])
    a.follow_action = FollowAction.GOTO
    a.goto_target = b.id
    assert a.follow_label(cl) == "Goto #2 b"
    a.goto_target = "nope"
    assert a.follow_label(cl) == "Goto (missing)"
    a.follow_action = FollowAction.LOOP
    assert a.follow_label(cl) == "Loop ∞"
    a.loop_count = 2
    a.loop_then = FollowAction.AUTO_CONTINUE
    assert a.follow_label(cl) == "Loop ×2 → Auto-Continue"


# --------------------------------------------------------------------------- #
# Transitions
# --------------------------------------------------------------------------- #
def test_independent_in_out_transitions():
    t = Transition(TransitionType.WIPE_LEFT, 1.0, 2.0, TransitionType.DIP_WHITE)
    assert t.in_type is TransitionType.WIPE_LEFT and t.out_type is TransitionType.DIP_WHITE
    assert t.effective_fade_in == 1.0 and t.effective_fade_out == 2.0
    assert t.label() == "Wipe ← 1.0s | Dip White 2.0s"
    t.out_type = TransitionType.CUT
    assert t.effective_fade_out == 0.0 and t.label().endswith("| Cut")
    assert Transition.from_dict(t.to_dict()) == t
    assert TransitionType.WIPE_RIGHT.is_wipe and not TransitionType.FADE.is_wipe
    assert TransitionType.FADE.label == "Fade Through Black"
    assert TransitionType.CROSSFADE.label == "Crossfade / Dissolve"


def test_phase1_transition_dict_defaults_out_to_fade_black():
    t = Transition.from_dict({"type": "crossfade", "fade_in": 1.5, "fade_out": 0.75})
    assert t.type is TransitionType.CROSSFADE
    assert t.out_type is TransitionType.FADE and t.fade_out == 0.75
    bad = Transition.from_dict({"type": "cut", "out_type": "spiral"})
    assert bad.out_type is TransitionType.FADE


# --------------------------------------------------------------------------- #
# Separators & follow targets
# --------------------------------------------------------------------------- #
def make_sectioned() -> CueList:
    return CueList([
        Cue.separator("WALK-IN"), video("v1"), video("v2"),
        Cue.separator("ACT 1"), video("v3"), Cue.separator("END"),
    ])


def test_separators_are_skipped_by_the_playhead():
    cl = make_sectioned()
    assert cl.standby_cue.name == "v1"  # leading separator skipped
    v2 = cl[2]
    assert cl.advance_from(v2.id).name == "v3"
    assert cl.next_cue_after(v2.id).name == "v3"
    assert cl.advance_from(cl[4].id) is None  # trailing separator is not a cue
    cl.set_standby(3)  # landing on a separator moves to the next playable cue
    assert cl.standby_cue.name == "v3"
    cl.step_standby(-1)
    assert cl.standby_cue.name == "v2"
    cl.step_standby(+5)
    assert cl.standby_cue.name == "v3"
    assert [c.name for c in cl.playable_cues()] == ["v1", "v2", "v3"]
    assert [cl.number_of(c.id) for c in cl] == [None, 1, 2, None, 3, None]


def test_separator_cue_properties():
    sep = Cue.separator("ACT 2")
    assert not sep.is_playable and sep.duration is None and sep.duration_label() == ""
    assert sep.trim_label() == "—"
    only_seps = CueList([Cue.separator(), Cue.separator()])
    assert only_seps.standby_cue is None and only_seps.step_standby(1) is None


def test_follow_target_resolution():
    a, b, c = video("a"), video("b"), video("c")
    cl = CueList([a, Cue.separator("X"), b, c])
    assert cl.follow_target(a) is None  # STOP
    a.follow_action = FollowAction.AUTO_CONTINUE
    assert cl.follow_target(a) is b  # skips the separator
    a.follow_action = FollowAction.GOTO
    a.goto_target = c.id
    assert cl.follow_target(a) is c
    a.goto_target = cl[1].id  # a separator is never a goto target
    assert cl.follow_target(a) is None
    a.follow_action = FollowAction.LOOP
    assert cl.follow_target(a) is None  # infinite loop
    a.loop_count = 2
    a.loop_then = FollowAction.GOTO
    a.goto_target = c.id
    assert cl.follow_target(a) is c
    a.loop_then = FollowAction.AUTO_CONTINUE
    assert cl.follow_target(a) is b
    assert cl.follow_target(c) is None


def test_prune_goto_targets():
    a, b = video("a"), video("b")
    a.goto_target = b.id
    cl = CueList([a, b])
    cl.remove(b.id)
    assert cl.prune_goto_targets() == 1 and a.goto_target is None


# --------------------------------------------------------------------------- #
# Serialization
# --------------------------------------------------------------------------- #
def test_v2_roundtrip_with_all_phase2_fields(tmp_path: Path):
    media = tmp_path / "clip.mp4"
    thumb = tmp_path / "thumbs" / "poster.png"
    media.write_bytes(b"\0")
    thumb.parent.mkdir()
    thumb.write_bytes(b"\0")
    a = Cue.from_media(media)
    a.speed = 1.5
    a.pitch_correction = False
    a.follow_action = FollowAction.LOOP
    a.loop_count = 3
    a.loop_then = FollowAction.GOTO
    a.thumbnail_path = str(thumb)
    a.transition = Transition(TransitionType.WIPE_RIGHT, 2.0, 1.0, TransitionType.DIP_WHITE)
    b = Cue.blackout()
    a.goto_target = b.id
    show = Show(name="Gala", cues=CueList([Cue.separator("ACT 1"), a, b]),
                test_card=TestCardSettings(label="LED WALL L", show_grid=False, sync_bar=False))

    path = save_show(show, tmp_path / "gala.cueplay")
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["version"] == FORMAT_VERSION == 2
    assert data["cues"][1]["thumbnail_path_relative"] == "thumbs/poster.png"

    loaded = load_show(path)
    assert [c.to_dict() for c in loaded.cues] == [c.to_dict() for c in show.cues]
    assert loaded.cues[0].cue_type is CueType.SEPARATOR
    assert loaded.cues.standby_cue.id == a.id
    assert loaded.test_card == show.test_card
    la = loaded.cues[1]
    assert (la.speed, la.pitch_correction, la.loop_count, la.loop_then) == (1.5, False, 3, FollowAction.GOTO)
    assert loaded.cues.follow_target(la).id == b.id


def test_thumbnail_paths_follow_a_moved_show_folder(tmp_path: Path):
    orig = tmp_path / "orig"
    orig.mkdir()
    (orig / "poster.jpg").write_bytes(b"\0")
    cue = Cue.blackout()
    cue.thumbnail_path = str(orig / "poster.jpg")
    path = save_show(Show(cues=CueList([cue])), orig / "s.cueplay")
    moved = tmp_path / "moved"
    orig.rename(moved)
    loaded = load_show(moved / path.name)
    assert Path(loaded.cues[0].thumbnail_path) == (moved / "poster.jpg").resolve()


def test_phase1_show_file_loads_with_defaults():
    v1 = {
        "format": FORMAT_ID, "version": 1, "app_version": "0.1.0",
        "show": {"name": "Old", "panic_fade": 1.0, "standby_index": 0},
        "cues": [{
            "id": "abc", "name": "Opener", "type": "video", "media_path": "x.mp4",
            "media": {"duration": 10.0, "width": 1920, "height": 1080},
            "trim": {"in": 1.0, "out": 9.0},
            "transition": {"type": "fade", "fade_in": 1.0, "fade_out": 2.0},
            "hold_duration": 0.0, "volume": 0.9, "opacity": 1.0, "follow_action": "loop", "notes": "",
        }],
    }
    show = show_from_dict(v1)
    cue = show.cues[0]
    assert cue.speed == 1.0 and cue.pitch_correction and cue.loop_count is None
    assert cue.loop_then is FollowAction.STOP and cue.goto_target is None and cue.thumbnail_path is None
    assert cue.transition.type is TransitionType.FADE and cue.transition.out_type is TransitionType.FADE
    assert cue.is_infinite_loop
    assert show.test_card == TestCardSettings()
    assert cue.media.color_space is None and cue.media.sample_rate is None


def test_dangling_goto_is_cleared_on_load():
    data = {"format": FORMAT_ID, "version": 2, "cues": [
        {"id": "a", "type": "blackout", "name": "a", "follow_action": "goto", "goto_target": "ghost"},
    ]}
    assert show_from_dict(data).cues[0].goto_target is None


# --------------------------------------------------------------------------- #
# Media info & thumbnails
# --------------------------------------------------------------------------- #
def test_ffprobe_colour_and_audio_details():
    meta = parse_ffprobe_json({
        "streams": [
            {"codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 2160,
             "avg_frame_rate": "50/1", "pix_fmt": "yuv420p10le", "color_space": "bt2020nc",
             "color_primaries": "bt2020", "color_transfer": "smpte2084", "color_range": "tv"},
            {"codec_type": "audio", "codec_name": "pcm_s24le", "channels": 6,
             "channel_layout": "5.1", "sample_rate": "48000"},
        ],
        "format": {"duration": "60.0", "bit_rate": "45000000"},
    })
    assert meta.pix_fmt == "yuv420p10le"
    assert meta.color_description == "bt2020nc / bt2020 / smpte2084 (limited range)"
    assert (meta.audio_channels, meta.channel_layout, meta.sample_rate) == (6, "5.1", 48000)
    assert meta.audio_description == "pcm_s24le · 6 ch (5.1) · 48 kHz"
    assert meta.bit_rate == 45_000_000
    assert MediaMetadata.from_dict(meta.to_dict()) == meta
    unknown = parse_ffprobe_json({"streams": [{"codec_type": "video", "color_space": "unknown"}]})
    assert unknown.color_space is None and unknown.color_description == ""


def test_thumbnail_cache_key_tracks_file_and_frame(tmp_path: Path):
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"a")
    k1 = thumbnail_cache_key(f, 1.0)
    assert k1 == thumbnail_cache_key(f, 1.0)
    assert k1 != thumbnail_cache_key(f, 2.0)
    f.write_bytes(b"bigger file")  # replaced media -> new thumbnail
    assert k1 != thumbnail_cache_key(f, 1.0)


# --------------------------------------------------------------------------- #
# Engine timing helpers (pure Python, no libmpv needed)
# --------------------------------------------------------------------------- #
# These never read the real clock: Fade.value()/finished() take synthetic ``now``
# timestamps, and the engine's ``time.monotonic`` is swapped for a manual clock so
# Fade.t0 and Stopwatch are exact. Live timing flaked on slow / coarse-clock CI.
class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(playback_engine, "time", fake)
    return fake


def test_fade_with_delay(clock):
    fade = Fade(0.0, 1.0, 1.0, delay=0.5)
    t0 = fade.t0
    assert t0 == 1000.0  # created from the fake clock, not the wall clock
    assert fade.value(t0 - 1.0) == 0.0  # before start
    assert fade.value(t0 + 0.25) == 0.0  # still inside the delay
    assert fade.value(t0 + 0.5) == 0.0  # delay just ended, ramp not started
    assert fade.value(t0 + 0.75) == pytest.approx(0.25)
    assert fade.value(t0 + 1.0) == pytest.approx(0.5)
    assert fade.value(t0 + 1.5) == 1.0
    assert fade.value(t0 + 2.0) == 1.0  # clamped after the end
    assert not fade.finished(t0 + 1.4) and fade.finished(t0 + 1.5)


def test_fade_zero_duration_jumps_to_end(clock):
    fade = Fade(0.3, 0.0, 0.0)
    t0 = fade.t0
    assert fade.value(t0 - 0.001) == 0.3  # not started yet
    assert fade.value(t0) == 0.0  # a cut is already at its end on its first instant
    assert fade.value(t0 + 0.001) == 0.0
    assert fade.value(t0 + 10.0) == 0.0
    assert fade.finished(t0)


def test_fade_zero_duration_with_delay_holds_then_cuts(clock):
    fade = Fade(0.3, 0.0, 0.0, delay=0.5)
    t0 = fade.t0
    assert fade.value(t0 + 0.49) == 0.3
    assert fade.value(t0 + 0.5) == 0.0  # same instant finished() turns True
    assert fade.value(t0 + 0.51) == 0.0
    assert not fade.finished(t0 + 0.49) and fade.finished(t0 + 0.5)


@pytest.mark.parametrize("duration", [0.0, 0.5])
@pytest.mark.parametrize("delay", [0.0, 0.25])
def test_finished_fade_always_reports_its_end_value(clock, duration, delay):
    # The engine applies value(now) and then drops the fade once finished(now):
    # whatever value() says at that instant is where the level stays.
    fade = Fade(0.2, 0.9, duration, delay=delay)
    end_instant = fade.t0 + delay + duration
    assert fade.finished(end_instant)
    assert fade.value(end_instant) == 0.9


def test_fade_down_and_negative_inputs_clamp(clock):
    fade = Fade(1.0, 0.0, 2.0, delay=-1.0)  # negative delay is treated as none
    t0 = fade.t0
    assert fade.delay == 0.0
    assert fade.value(t0 + 0.5) == pytest.approx(0.75)
    assert fade.value(t0 + 1.0) == pytest.approx(0.5)
    assert fade.value(t0 + 3.0) == 0.0
    assert Fade(0.0, 1.0, -5.0).duration == 0.0


def test_stopwatch_seek_and_pause(clock):
    sw = Stopwatch(5.0)
    assert sw.elapsed() == 5.0
    clock.advance(1.5)
    assert sw.elapsed() == 6.5
    sw.pause()
    clock.advance(10.0)  # paused: time doesn't count
    assert sw.elapsed() == 6.5
    sw.set_elapsed(2.0)
    assert sw.elapsed() == 2.0
    sw.resume()
    assert sw.elapsed() == 2.0
    clock.advance(0.25)
    assert sw.elapsed() == 2.25
    sw.set_elapsed(-3.0)  # clamped to zero
    assert sw.elapsed() == 0.0
