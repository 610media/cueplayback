"""Unit tests for the cue model, playhead logic, media probing parser and show files."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from cueplayback.core.cue_model import (
    MAX_FADE_SECONDS,
    Cue,
    CueList,
    CueState,
    CueType,
    FollowAction,
    InvalidStateTransition,
    MediaMetadata,
    Show,
    Transition,
    TransitionType,
    Trim,
    cue_type_for_path,
    format_timecode,
    parse_timecode,
)
from cueplayback.core.show_serializer import (
    FORMAT_ID,
    ShowFileError,
    load_show,
    save_show,
    show_from_dict,
    show_to_dict,
)
from cueplayback.utils.media_probe import parse_ffprobe_json


def make_list(n: int = 4) -> CueList:
    return CueList(Cue(name=f"Cue {i + 1}", cue_type=CueType.VIDEO, media_path=f"v{i}.mp4") for i in range(n))


# --------------------------------------------------------------------------- #
# File types & timecode
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("clip.MP4", CueType.VIDEO), ("prores.mov", CueType.VIDEO), ("hap.mov", CueType.VIDEO),
        ("logo.png", CueType.IMAGE), ("slide.JPG", CueType.IMAGE),
        ("walkin.wav", CueType.AUDIO), ("sting.mp3", CueType.AUDIO),
        ("notes.txt", None), ("noext", None),
    ],
)
def test_cue_type_for_path(name, expected):
    assert cue_type_for_path(name) is expected


def test_format_timecode():
    assert format_timecode(0) == "00:00:00.00"
    assert format_timecode(3723.456) == "01:02:03.46"
    assert format_timecode(-1.5) == "-00:00:01.50"
    assert format_timecode(None) == "--:--:--.--"
    assert format_timecode(float("inf")) == "--:--:--.--"


def test_parse_timecode_roundtrip():
    assert parse_timecode("90") == 90
    assert parse_timecode("1:30.5") == 90.5
    assert parse_timecode("01:02:03.46") == pytest.approx(3723.46)
    assert parse_timecode(format_timecode(754.25)) == pytest.approx(754.25)
    with pytest.raises(ValueError):
        parse_timecode("1:2:3:4")
    with pytest.raises(ValueError):
        parse_timecode("")


# --------------------------------------------------------------------------- #
# Trim / transition / cue values
# --------------------------------------------------------------------------- #
def test_trim_effective_duration_and_validation():
    assert Trim().effective_duration(60.0) == 60.0
    assert Trim(5.0, 20.0).effective_duration(60.0) == 15.0
    assert Trim(5.0).effective_duration(60.0) == 55.0
    assert Trim(5.0, 90.0).effective_duration(60.0) == 55.0  # out clamped to media end
    assert Trim(5.0).effective_duration(None) is None
    assert Trim(-3, 0).in_point == 0.0 and Trim(-3, 0).out_point is None
    with pytest.raises(ValueError):
        Trim(10.0, 5.0)


def test_trim_clamped_to_media():
    t = Trim(70.0, 80.0).clamped(60.0)
    assert t.in_point < 60.0 and t.out_point is None
    assert Trim(2.0, 60.0).clamped(60.0).out_point is None  # out at the very end == no out
    assert Trim(2.0, 30.0).clamped(60.0) == Trim(2.0, 30.0)
    assert Trim(2.0, 30.0).label() == "00:00:02.00 → 00:00:30.00"
    assert Trim().label() == "Full"


def test_transition_fades_are_clamped():
    t = Transition(TransitionType.FADE, fade_in=-2, fade_out=25)
    assert t.fade_in == 0.0
    assert t.fade_out == MAX_FADE_SECONDS
    t.fade_in = 3.14159
    assert t.fade_in == pytest.approx(3.142)
    assert Transition(TransitionType.CUT, 2.0, 0.0).effective_fade_in == 0.0
    assert Transition("crossfade", 1.0, 1.0).type is TransitionType.CROSSFADE


def test_cue_value_clamping_and_factories():
    cue = Cue.from_media("/shows/Opener.mov")
    assert cue.name == "Opener" and cue.cue_type is CueType.VIDEO
    cue.volume = 1.7
    cue.opacity = -1
    assert cue.volume == 1.0 and cue.opacity == 0.0
    cue.name = "   "
    assert cue.name == "Untitled"
    with pytest.raises(ValueError):
        Cue.from_media("readme.txt")

    blackout = Cue.blackout(2.0)
    assert blackout.cue_type is CueType.BLACKOUT and blackout.transition.fade_in == 2.0
    assert blackout.duration is None and blackout.duration_label() == "∞ Hold"

    pause = Cue.pause(5.0)
    assert pause.follow_action is FollowAction.AUTO_CONTINUE and pause.duration == 5.0


def test_cue_duration_uses_trim():
    cue = Cue.from_media("a.mp4", MediaMetadata(duration=120.0, has_video=True))
    cue.trim = Trim(10.0, 40.0)
    assert cue.duration == 30.0
    assert cue.duration_label() == "00:00:30.00"


# --------------------------------------------------------------------------- #
# State machine
# --------------------------------------------------------------------------- #
def test_valid_state_transitions():
    cue = Cue.from_media("a.mp4")
    assert cue.state is CueState.IDLE
    for state in (CueState.LOADING, CueState.PLAYING, CueState.PAUSED, CueState.PLAYING,
                  CueState.FADING_OUT, CueState.FINISHED, CueState.LOADING):
        cue.transition_to(state)
        assert cue.state is state
    cue.reset_state()
    assert cue.state is CueState.IDLE


def test_invalid_state_transitions_raise():
    cue = Cue.from_media("a.mp4")
    with pytest.raises(InvalidStateTransition):
        cue.transition_to(CueState.PAUSED)  # can't pause something that never started
    cue.transition_to(CueState.PLAYING)
    cue.transition_to(CueState.FADING_OUT)
    with pytest.raises(InvalidStateTransition):
        cue.transition_to(CueState.PLAYING)  # fading out cannot jump back on air
    cue.transition_to(CueState.FADING_OUT)  # same-state is a no-op
    assert not cue.can_transition_to(CueState.PAUSED)


# --------------------------------------------------------------------------- #
# Cue list / playhead
# --------------------------------------------------------------------------- #
def test_standby_advance_and_end_of_list():
    cl = make_list(3)
    assert cl.standby_index == 0
    first = cl.standby_cue
    assert cl.advance_from(first.id) is cl[1]
    cl.advance_from(cl[1].id)
    assert cl.standby_index == 2
    assert cl.advance_from(cl[2].id) is None
    assert cl.standby_index == -1 and cl.standby_cue is None
    assert cl.next_cue_after(cl[2].id) is None
    assert cl.next_cue_after(cl[0].id) is cl[1]


def test_step_standby_prev_next_clamps():
    cl = make_list(3)
    cl.step_standby(-1)
    assert cl.standby_index == 0
    cl.step_standby(+5)
    assert cl.standby_index == 2
    cl.set_standby(-1)  # end of list
    cl.step_standby(-1)
    assert cl.standby_index == 2
    assert CueList().step_standby(1) is None


def test_standby_follows_cue_through_moves_and_removal():
    cl = make_list(4)
    target = cl[2]
    cl.set_standby(2)
    new_rows = cl.move([2], 0)
    assert new_rows == [0] and cl[0] is target and cl.standby_cue is target
    cl.remove(target.id)
    assert cl.standby_index == 0  # falls to the cue that took its place
    cl.remove(cl[-1].id)
    assert len(cl) == 2


def test_move_multiple_rows():
    cl = make_list(5)
    names = lambda: [c.name for c in cl]  # noqa: E731
    assert cl.move([0, 1], 4) == [2, 3]
    assert names() == ["Cue 3", "Cue 4", "Cue 1", "Cue 2", "Cue 5"]
    assert cl.move([4], 0) == [0]
    assert names()[0] == "Cue 5"
    assert cl.move([], 2) == []
    with pytest.raises(ValueError):
        cl.insert(0, cl[0])  # duplicates rejected


# --------------------------------------------------------------------------- #
# Serialization
# --------------------------------------------------------------------------- #
def _sample_show(media_dir: Path) -> Show:
    video = media_dir / "intro.mp4"
    still = media_dir / "logo.png"
    video.write_bytes(b"\0")
    still.write_bytes(b"\0")
    cue1 = Cue.from_media(video, MediaMetadata(duration=42.0, width=1920, height=1080, fps=29.97,
                                               video_codec="h264", has_video=True, has_audio=True))
    cue1.trim = Trim(1.5, 30.0)
    cue1.transition = Transition(TransitionType.CROSSFADE, 2.0, 1.0)
    cue1.follow_action = FollowAction.AUTO_CONTINUE
    cue1.volume = 0.8
    cue2 = Cue.from_media(still)
    cue2.hold_duration = 10
    cue2.follow_action = FollowAction.LOOP
    show = Show(name="Gala", cues=CueList([cue1, cue2, Cue.blackout(3.0), Cue.pause(4.0)]), panic_fade=2.5)
    show.cues.set_standby(1)
    return show


def test_cue_dict_roundtrip():
    show = _sample_show_in_memory()
    for cue in show.cues:
        clone = Cue.from_dict(cue.to_dict())
        assert clone == cue


def _sample_show_in_memory() -> Show:
    c = Cue(name="X", cue_type=CueType.AUDIO, media_path="x.wav", trim=Trim(0.5, 9.0),
            transition=Transition(TransitionType.FADE, 0.0, 3.0), volume=0.5,
            follow_action=FollowAction.STOP, notes="walk-in")
    return Show(cues=CueList([c, Cue.blackout(), Cue.pause(2)]))


def test_save_and_load_show_roundtrip(tmp_path: Path):
    show = _sample_show(tmp_path)
    written = save_show(show, tmp_path / "gala")  # suffix added automatically
    assert written.suffix == ".cueplay" and written.exists()
    data = json.loads(written.read_text(encoding="utf-8"))
    assert data["format"] == FORMAT_ID and len(data["cues"]) == 4
    assert data["cues"][0]["media_path_relative"] == "intro.mp4"

    loaded = load_show(written)
    assert loaded.name == "Gala"
    assert loaded.panic_fade == 2.5
    assert loaded.cues.standby_index == 1
    assert [c.to_dict() for c in loaded.cues] == [c.to_dict() for c in show.cues]
    assert all(c.state is CueState.IDLE for c in loaded.cues)


def test_relative_media_paths_survive_moving_show_folder(tmp_path: Path):
    original = tmp_path / "orig"
    original.mkdir()
    show = _sample_show(original)
    data = show_to_dict(show, original / "show.cueplay")

    moved = tmp_path / "moved"
    original.rename(moved)  # absolute paths are now stale
    loaded = show_from_dict(data, moved / "show.cueplay")
    assert Path(loaded.cues[0].media_path) == (moved / "intro.mp4").resolve()
    assert not loaded.cues[0].media_missing


def test_missing_media_is_flagged_not_fatal(tmp_path: Path):
    show = _sample_show(tmp_path)
    path = save_show(show, tmp_path / "s.cueplay")
    (tmp_path / "intro.mp4").unlink()
    loaded = load_show(path)
    assert loaded.cues[0].media_missing


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        json.dumps({"format": "something-else", "version": 1}),
        json.dumps({"format": FORMAT_ID}),
        json.dumps({"format": FORMAT_ID, "version": 999, "cues": []}),
        json.dumps({"format": FORMAT_ID, "version": 1, "cues": [{"type": "hologram"}]}),
    ],
)
def test_invalid_show_files_raise(tmp_path: Path, payload: str):
    path = tmp_path / "bad.cueplay"
    path.write_text(payload, encoding="utf-8")
    with pytest.raises(ShowFileError):
        load_show(path)


def test_lenient_cue_fields_are_sanitised():
    data = {
        "format": FORMAT_ID, "version": 1,
        "cues": [
            {"id": "dup", "type": "video", "name": "a", "trim": {"in": 10, "out": 5},
             "transition": {"type": "warp", "fade_in": 99}, "follow_action": "explode", "volume": "loud"},
            {"id": "dup", "type": "blackout", "name": "b"},
        ],
    }
    show = show_from_dict(data)
    a, b = show.cues
    assert a.trim.out_point is None  # invalid out dropped
    assert a.transition.type is TransitionType.CROSSFADE and a.transition.fade_in == MAX_FADE_SECONDS
    assert a.follow_action is FollowAction.STOP and a.volume == 1.0
    assert a.id != b.id  # duplicate ids regenerated


# --------------------------------------------------------------------------- #
# ffprobe parsing
# --------------------------------------------------------------------------- #
def test_parse_ffprobe_json():
    meta = parse_ffprobe_json({
        "streams": [
            {"codec_type": "video", "codec_name": "prores", "profile": "HQ", "width": 3840,
             "height": 2160, "avg_frame_rate": "30000/1001"},
            {"codec_type": "audio", "codec_name": "pcm_s24le"},
            {"codec_type": "video", "codec_name": "mjpeg", "disposition": {"attached_pic": 1}},
        ],
        "format": {"duration": "12.345"},
    })
    assert meta.duration == pytest.approx(12.345)
    assert meta.resolution == "3840x2160"
    assert meta.fps == pytest.approx(29.97)
    assert meta.video_codec == "prores (HQ)" and meta.audio_codec == "pcm_s24le"
    assert meta.has_video and meta.has_audio
    assert MediaMetadata.from_dict(meta.to_dict()) == meta

    audio_only = parse_ffprobe_json({"streams": [{"codec_type": "audio", "codec_name": "mp3"}],
                                     "format": {"duration": "N/A"}})
    assert audio_only.duration is None and not audio_only.has_video
