"""Phase 3 tests: up to 8 playback groups, Composite / Canvas / Multi-Out routing,
lazy player allocation, linked GO, multi-track audio and .cueplay round-trips.

The engine tests use fake libmpv players (no video hardware needed); the GPU path
is covered by the live diagnostic described in the README.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from cueplayback.core.cue_model import (  # noqa: E402
    GROUP_COLORS,
    MAX_GROUPS,
    MAX_OUTPUTS,
    AudioTrackInfo,
    AudioTrackSetting,
    BlendMode,
    CanvasSlice,
    Crop,
    Cue,
    CueList,
    CueType,
    FollowAction,
    GroupMode,
    MediaMetadata,
    NormRect,
    OutputConfig,
    PixelRect,
    PlaybackGroup,
    Show,
    Transition,
    TransitionType,
)
from cueplayback.core.routing import (  # noqa: E402
    Box,
    GroupFrame,
    LayerSpec,
    Placement,
    auto_slices,
    build_draw_list,
    clip_placement,
    frame_size,
    outputs_showing,
    placements,
    wipe_region,
)
from cueplayback.core.show_serializer import (  # noqa: E402
    FORMAT_REVISION,
    FORMAT_VERSION,
    load_show,
    save_show,
    show_from_dict,
    show_to_dict,
)
from cueplayback.utils.media_probe import parse_ffprobe_json  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def media_cue(name: str = "clip", group: int = 1, duration: float = 10.0, tracks: int = 1, **kw) -> Cue:
    meta = MediaMetadata(duration=duration, width=1920, height=1080, has_video=True, has_audio=tracks > 0,
                         audio_tracks=[AudioTrackInfo(i, "aac", 2, "stereo", None, f"T{i}") for i in range(1, tracks + 1)])
    # The engine refuses missing files; any existing file will do for fake players.
    return Cue(name=name, cue_type=CueType.VIDEO, media_path=__file__, media=meta, group=group, **kw)


def show_with_groups(n: int, mode: GroupMode = GroupMode.COMPOSITE) -> Show:
    show = Show(group_mode=mode)
    for _ in range(n - 1):
        show.add_group()
    return show


# --------------------------------------------------------------------------- #
# Model: groups, outputs, instance
# --------------------------------------------------------------------------- #
def test_default_show_is_single_group_composite_on_main_output():
    show = Show()
    assert [g.id for g in show.groups] == [1]
    assert [o.id for o in show.outputs] == ["main"]
    assert show.group_mode is GroupMode.COMPOSITE
    assert show.instance_name == "CuePlayback"
    cue = media_cue()
    assert cue.group == 1 and cue.output_override is None and not cue.link_next
    assert show.target_output(cue) == "main"


def test_up_to_eight_groups_with_custom_names_and_colours():
    show = show_with_groups(MAX_GROUPS)
    assert [g.id for g in show.groups] == list(range(1, 9))
    assert show.add_group() is None  # 9th group refused
    assert len({g.color for g in show.groups}) == 8
    assert [g.color for g in show.groups] == list(GROUP_COLORS)
    g3 = show.group(3)
    g3.name, g3.color = "PIP Lower Third", "#123456"
    assert show.group(3).name == "PIP Lower Third" and show.group(3).color == "#123456"
    g3.color = "not-a-colour"
    assert g3.color == GROUP_COLORS[2]  # invalid colour falls back to the palette


def test_group_values_are_clamped():
    g = PlaybackGroup(12, opacity=3.0, blend="nonsense")
    assert g.id == MAX_GROUPS and g.opacity == 1.0 and g.blend is BlendMode.NORMAL
    cue = media_cue(group=0)
    assert cue.group == 1
    cue.group = 99
    assert cue.group == MAX_GROUPS
    assert Crop(0.9, -1, 0.1, 0.2).to_list() == [0.45, 0.0, 0.1, 0.2]


def test_removing_groups_and_outputs_repairs_references():
    show = show_with_groups(3, GroupMode.MULTI_OUT)
    out2 = show.add_output("Confidence")
    show.group(2).output_id = out2.id
    show.canvas_slices = [CanvasSlice(out2.id, PixelRect(0, 0, 1920, 1080))]
    a, b = media_cue("a", group=3), media_cue("b", group=2, output_override=out2.id)
    for c in (a, b):
        show.cues.append(c)
    assert show.remove_group(3) and a.group == 1
    assert not show.remove_group(1)  # group 1 always exists
    assert show.remove_output(out2.id)
    assert show.group(2).output_id is None and b.output_override is None and show.canvas_slices == []
    assert not show.remove_output("main")


def test_output_names_ids_and_limit():
    show = Show()
    names = ["Center LED", "DSM Left", "Stage Right"]
    for n in names:
        show.add_output(n)
    assert [o.name for o in show.outputs[1:]] == names
    assert [o.id for o in show.outputs[1:]] == ["out2", "out3", "out4"]
    while show.add_output() is not None:
        pass
    assert len(show.outputs) == MAX_OUTPUTS


def test_instance_name_and_slug():
    show = Show(instance_name="  FOH Playback #2 ")
    assert show.instance_name == "FOH Playback #2"
    assert show.instance_slug == "foh-playback-2"
    show.instance_name = ""
    assert show.instance_name == "CuePlayback" and show.instance_slug == "cueplayback"


def test_target_output_inherit_and_override():
    show = show_with_groups(3, GroupMode.MULTI_OUT)
    imag = show.add_output("Side IMAG")
    show.group(3).output_id = imag.id
    cue = media_cue(group=3)
    assert show.target_output(cue) == imag.id  # inherits the group's output
    cue.output_override = "main"
    assert show.target_output(cue) == "main"  # per-cue override wins
    show.group_mode = GroupMode.COMPOSITE
    cue.output_override = None
    assert show.target_output(cue) == "main"  # composite: the composite output


def test_linked_chain_follows_fire_with_next():
    a, b, c, d = (media_cue(n, group=i) for i, n in enumerate("abcd", start=1))
    a.link_next = b.link_next = True
    cues = CueList([a, b, c, d])
    assert cues.linked_chain(a) == [a, b, c]
    assert cues.linked_chain(c) == [c]


# --------------------------------------------------------------------------- #
# Routing: Composite / Canvas / Multi-Out
# --------------------------------------------------------------------------- #
def test_composite_pip_over_background_draw_order_opacity_blend():
    show = show_with_groups(2)
    bg, pip = show.group(1), show.group(2)
    pip.rect = NormRect(0.65, 0.05, 0.3, 0.3)
    pip.opacity = 0.5
    pip.blend = BlendMode.ADDITIVE
    cues = media_cue("bg", 1), media_cue("pip", 2)
    frames = [GroupFrame(pip, [LayerSpec("P2", cues[1], 1.0)]), GroupFrame(bg, [LayerSpec("P1", cues[0], 1.0)])]
    items = build_draw_list(show, frames, "main", 1920, 1080)
    assert [i.deck for i in items] == ["P1", "P2"]  # background first, PIP on top
    assert items[0].dst == Box(0, 0, 1920, 1080)
    assert items[1].dst.rounded() == (1248, 54, 576, 324)
    assert items[1].alpha == pytest.approx(0.5) and items[1].blend is BlendMode.ADDITIVE
    pip.z, bg.z = 1, 5  # explicit Z-order puts the background above
    assert [i.deck for i in build_draw_list(show, frames, "main", 1920, 1080)] == ["P2", "P1"]


def test_composite_only_on_composite_output_and_cue_override():
    show = show_with_groups(2)
    side = show.add_output("Side")
    cue = media_cue(group=2)
    assert placements(show, show.group(2), cue, side.id, 1280, 720) == []
    show.composite_output = side.id
    assert placements(show, show.group(2), cue, "main", 1920, 1080) == []
    assert len(placements(show, show.group(2), cue, side.id, 1280, 720)) == 1
    cue.output_override = "main"
    assert outputs_showing(show, show.group(2), cue, {}) == ["main"]


def test_canvas_dual_projector_blend_slices():
    show = show_with_groups(2, GroupMode.CANVAS)
    right = show.add_output("Projector R")
    show.outputs[0].name = "Projector L"
    show.canvas_width, show.canvas_height = 3840, 1080
    auto_slices(show)
    assert [(s.output_id, s.rect.to_list()) for s in show.canvas_slices] == [
        ("main", [0, 0, 1920, 1080]), (right.id, [1920, 0, 1920, 1080])]
    cue = media_cue()
    # Group 1 covers the whole canvas: each projector shows its half of the frame.
    left_p = placements(show, show.group(1), cue, "main", 1920, 1080)
    right_p = placements(show, show.group(1), cue, right.id, 1920, 1080)
    assert left_p == [Placement(Box(0, 0, 1920, 1080), Box(0, 0, 0.5, 1))]
    assert right_p == [Placement(Box(0, 0, 1920, 1080), Box(0.5, 0, 0.5, 1))]
    # Group 2 straddles the seam: split across both outputs with matching texture regions.
    show.group(2).canvas_rect = PixelRect(1720, 100, 400, 200)
    lp = placements(show, show.group(2), cue, "main", 1920, 1080)
    rp = placements(show, show.group(2), cue, right.id, 1920, 1080)
    assert lp[0].dst == Box(1720, 100, 200, 200) and lp[0].src == Box(0, 0, 0.5, 1)
    assert rp[0].dst == Box(0, 100, 200, 200) and rp[0].src == Box(0.5, 0, 0.5, 1)


def test_canvas_led_wall_pixel_map_with_scaled_slice():
    show = Show(group_mode=GroupMode.CANVAS, canvas_width=1024, canvas_height=512)
    show.canvas_slices = [CanvasSlice("main", PixelRect(0, 0, 512, 512))]  # shown on a 1080p output
    cue = media_cue()
    (p,) = placements(show, show.group(1), cue, "main", 1920, 1080)
    assert p.dst == Box(0, 0, 1920, 1080) and p.src == Box(0, 0, 0.5, 1)
    # Rendered at the slice's highest density (1920 / 512 = 3.75x) so the output never upscales it
    assert frame_size(show, show.group(1), cue, {"main": (1920, 1080)}) == (3840, 1920)


def test_canvas_without_slices_maps_whole_canvas_to_main():
    show = Show(group_mode=GroupMode.CANVAS)
    assert [(s.output_id, s.rect.to_list()) for s in show.effective_slices()] == [("main", [0, 0, 3840, 1080])]


def test_multi_out_routes_each_group_to_its_display():
    show = show_with_groups(3, GroupMode.MULTI_OUT)
    show.outputs[0].name = "Main LED Wall"
    conf = show.add_output("Stage Confidence")
    imag = show.add_output("Side IMAG")
    show.group(2).output_id, show.group(3).output_id = conf.id, imag.id
    cues = {gid: media_cue(f"g{gid}", gid) for gid in (1, 2, 3)}
    frames = [GroupFrame(show.group(g), [LayerSpec(f"P{g}", cues[g], 1.0)]) for g in (1, 2, 3)]
    for oid, deck in (("main", "P1"), (conf.id, "P2"), (imag.id, "P3")):
        items = build_draw_list(show, frames, oid, 1280, 720)
        assert [i.deck for i in items] == [deck]
        assert items[0].dst == Box(0, 0, 1280, 720)
    cues[3].output_override = conf.id  # per-cue override: G3's cue lands on the confidence monitor
    assert [i.deck for i in build_draw_list(show, frames, conf.id, 1280, 720)] == ["P2", "P3"]
    assert build_draw_list(show, frames, imag.id, 1280, 720) == []


def test_frame_size_follows_target_and_is_clamped():
    show = show_with_groups(2)
    show.group(2).rect = NormRect(0, 0, 0.25, 0.5)
    cue = media_cue(group=2)
    assert frame_size(show, show.group(2), cue, {"main": (3840, 2160)}) == (960, 1080)
    show.group_mode = GroupMode.CANVAS
    show.canvas_width, show.canvas_height = 30000, 1000
    show.canvas_slices = [CanvasSlice("main", PixelRect(0, 0, 1000, 1000))]
    w, h = frame_size(show, show.group(1), cue, {"main": (2000, 2000)})
    assert max(w, h) == 8192


def test_wipe_clip_on_a_canvas_slice():
    p = Placement(Box(0, 0, 1920, 1080), Box(0.5, 0, 0.5, 1))  # right half of the group frame
    clipped = clip_placement(p, wipe_region("left", 0.75))  # 75 % revealed from the left
    assert clipped.src == Box(0.5, 0, 0.25, 1)
    assert clipped.dst == Box(0, 0, 960, 1080)
    assert clip_placement(p, wipe_region("left", 0.4)) is None


def test_white_dip_overlay_uses_group_placement():
    show = show_with_groups(2)
    show.group(2).rect = NormRect(0.5, 0.5, 0.5, 0.5)
    cue = media_cue(group=2)
    frames = [GroupFrame(show.group(2), [], white=0.8, white_cue=cue)]
    (item,) = build_draw_list(show, frames, "main", 1000, 1000)
    assert item.deck is None and item.color == (1.0, 1.0, 1.0) and item.dst == Box(500, 500, 500, 500)


# --------------------------------------------------------------------------- #
# Multi-track audio
# --------------------------------------------------------------------------- #
FFPROBE_MULTITRACK = {
    "format": {"duration": "6.0", "bit_rate": "900000"},
    "streams": [
        {"codec_type": "video", "codec_name": "h264", "width": 1920, "height": 1080, "avg_frame_rate": "25/1"},
        {"codec_type": "audio", "codec_name": "aac", "channels": 2, "channel_layout": "stereo",
         "tags": {"language": "eng", "title": "Stereo Mix"}},
        {"codec_type": "audio", "codec_name": "pcm_s16le", "channels": 1, "channel_layout": "mono",
         "tags": {"language": "und", "title": "Click"}},
        {"codec_type": "audio", "codec_name": "aac", "channels": 1, "tags": {"language": "spa", "title": "Spanish"}},
    ],
}


def test_ffprobe_detects_every_audio_track():
    meta = parse_ffprobe_json(FFPROBE_MULTITRACK)
    assert [t.index for t in meta.audio_tracks] == [1, 2, 3]
    assert [t.label for t in meta.audio_tracks] == [
        "1. Stereo Mix · stereo · eng", "2. Click · mono", "3. Spanish · 1 ch · spa"]
    again = MediaMetadata.from_dict(meta.to_dict())
    assert again.audio_tracks == meta.audio_tracks


def test_audio_plan_default_single_mix_and_none():
    cue = media_cue(tracks=3)
    assert cue.audio_plan() == ("default", []) and cue.audio_graph() == ""
    cue.ensure_track_settings()
    assert [(t.track, t.enabled) for t in cue.audio_tracks] == [(1, True), (2, False), (3, False)]
    cue.audio_tracks[0].gain = 0.5
    assert cue.audio_plan() == ("single", [(1, 0.5)])
    cue.audio_tracks[2].enabled = True
    cue.audio_tracks[2].gain = 1.5
    assert cue.audio_plan() == ("mix", [(1, 0.5), (3, 1.5)])
    assert cue.audio_graph() == "[aid1]volume=0.500[a1];[aid3]volume=1.500[a3];[a1][a3]amix=inputs=2:normalize=0[ao]"
    for t in cue.audio_tracks:
        t.muted = True
    assert cue.audio_plan() == ("none", [])


def test_track_gain_is_clamped_and_duplicates_dropped():
    s = AudioTrackSetting(2, gain=9)
    assert s.gain == 2.0
    cue = media_cue(tracks=2, audio_tracks=[AudioTrackSetting(1), AudioTrackSetting(1, gain=0.1), AudioTrackSetting(2)])
    assert [t.track for t in cue.audio_tracks] == [1, 2]


def test_audio_device_cue_overrides_group():
    show = show_with_groups(2)
    show.group(2).audio_device = "wasapi/{group}"
    cue = media_cue(group=2)
    assert show.audio_device_for(cue) == "wasapi/{group}"
    cue.audio_device = "wasapi/{cue}"
    assert show.audio_device_for(cue) == "wasapi/{cue}"
    assert show.audio_device_for(media_cue(group=1)) is None


# --------------------------------------------------------------------------- #
# Engine with fake libmpv players
# --------------------------------------------------------------------------- #
class FakePlayer:
    created = 0
    terminated = 0

    def __init__(self) -> None:
        FakePlayer.created += 1
        self.commands: list[tuple] = []
        self.audio_device_list = [{"name": "auto", "description": "Autoselect"},
                                  {"name": "wasapi/{a}", "description": "Speakers"},
                                  {"name": "wasapi/{group}", "description": "Group interface"},
                                  {"name": "wasapi/{cue}", "description": "Cue interface"}]

    def register_event_callback(self, fn) -> None:
        self.event_cb = fn

    def observe_property(self, name, fn) -> None:
        pass

    def command(self, *args) -> None:
        self.commands.append(args)

    def command_async(self, *args, callback=None) -> None:
        self.commands.append(args)

    def terminate(self) -> None:
        FakePlayer.terminated += 1

    def sets(self) -> dict[str, str]:
        return {c[1]: c[2] for c in self.commands if c[0] == "set"}

    def __getattr__(self, name):  # live property reads (time_pos, duration, ...)
        if name.startswith("__"):
            raise AttributeError(name)
        return None


@pytest.fixture
def engine(app):
    from cueplayback.core.playback_engine import PlaybackEngine

    eng = PlaybackEngine(player_factory=FakePlayer)
    show = Show()
    eng.configure(show)
    eng.test_show = show
    yield eng
    eng.hard_stop()
    eng.shutdown()


def _ready(engine) -> None:
    """Pretend every loading deck has decoded its first frame, then run one tick."""
    for deck in engine.pool.decks:
        if deck.active:
            deck.ready = True
    for g in list(engine.groups.values()):
        g._tick()


def test_lazy_allocation_one_layer_show_matches_phase2_footprint(engine):
    pool = engine.pool
    assert len(pool.decks) == 2  # the same two players Phase 2 created, no more
    for i in range(6):  # a long single-group show: A/B alternate, nothing else allocated
        engine.go(media_cue(f"c{i}"))
        _ready(engine)
        pool._top_up()
        assert len(pool.decks) <= 3
    assert {d.owner for d in pool.decks} <= {None, 1}
    assert len(engine.groups) == 1


def test_lazy_allocation_grows_with_active_groups_and_releases_when_stopped(engine):
    show = engine.test_show
    for _ in range(3):
        show.add_group()
    pool = engine.pool
    for gid in (1, 2, 3, 4):
        assert engine.go(media_cue(f"g{gid}", group=gid))
        pool._top_up()
    _ready(engine)
    assert sorted(d.owner for d in pool.in_use) == [1, 2, 3, 4]
    assert len(pool.idle) == 1  # exactly one warm spare for the next GO
    assert len(pool.decks) == 5
    engine.hard_stop()  # stopped layers go back to the pool immediately...
    assert pool.in_use == [] and all(not d.active for d in pool.decks)
    pool.trim()  # ...and spare players are released after the grace period
    assert len(pool.decks) == pool.MIN_TOTAL
    assert pool.released_total == 3


def test_group_never_holds_more_than_two_decks(engine):
    for i in range(4):  # rapid GOs in one group during transitions
        engine.go(media_cue(f"x{i}", transition=Transition(TransitionType.CROSSFADE, 2.0, 1.0)))
        _ready(engine)
    assert len(engine.groups[1].decks) <= 2


def test_groups_play_independently_and_stop_individually(engine):
    show = engine.test_show
    show.add_group()
    video, bed = media_cue("video", 1), media_cue("audio bed", 2)
    engine.go(video)
    engine.go(bed)
    _ready(engine)
    assert engine.is_on_air(video.id) and engine.is_on_air(bed.id)
    assert engine.group_of_cue(bed.id) == 2
    assert engine.current_cue is bed  # primary readout = most recently fired group
    engine.stop_group(2)
    engine.stop_group(2)  # second press cuts
    assert engine.is_on_air(video.id) and not engine.is_on_air(bed.id)
    assert engine.current_cue is video
    engine.stop()
    engine.stop()
    assert not engine.is_active


def test_new_cue_in_same_group_replaces_only_that_group(engine):
    engine.test_show.add_group()
    a1, b, a2 = media_cue("a1", 1), media_cue("b", 2), media_cue("a2", 1, transition=Transition(TransitionType.CUT, 0, 0))
    for c in (a1, b, a2):
        engine.go(c)
        _ready(engine)
    assert not engine.is_on_air(a1.id)
    assert engine.is_on_air(a2.id) and engine.is_on_air(b.id)


def test_pause_applies_to_all_groups(engine):
    engine.test_show.add_group()
    engine.go(media_cue("a", 1))
    engine.go(media_cue("b", 2))
    _ready(engine)
    engine.toggle_pause()
    assert all(g.is_paused for g in engine.active_groups()) and engine.is_paused
    engine.toggle_pause()
    assert not any(g.is_paused for g in engine.active_groups())


def test_linked_go_starts_groups_together(engine):
    engine.test_show.add_group()
    video, bed = media_cue("video", 1), media_cue("bed", 2)
    assert engine.go_linked([(video, None, 0.0), (bed, None, 0.0)])
    held = [d for d in engine.pool.decks if d.active]
    assert len(held) == 2 and all(d.hold_start for d in held)
    assert all(d.player.sets()["pause"] == "yes" for d in held)  # loaded paused
    held[0].ready = True
    engine._poll_linked()
    assert engine.link_waiting  # still waiting for the second group
    held[1].ready = True
    engine._poll_linked()
    assert not engine.link_waiting
    assert all(not d.hold_start for d in held)
    assert all(d.player.commands[-1] == ("set", "pause", "no") for d in held)  # released in the same tick
    for g in engine.groups.values():
        g._tick()
    assert all(d.phase.name == "LIVE" for d in held)


def test_cross_group_follow_uses_hand_over(engine):
    engine.test_show.add_group()
    a = media_cue("a", 1, follow_action=FollowAction.AUTO_CONTINUE)
    b = media_cue("b", 2)
    engine.go(a, b)
    deck = next(d for d in engine.pool.decks if d.active)
    assert deck.cross_group and deck.lead_time == 0.0
    same = media_cue("same-group", 1)
    engine.go(media_cue("c", 1, follow_action=FollowAction.AUTO_CONTINUE), same)
    deck = engine.groups[1]._live
    assert not deck.cross_group and deck.lead_time == same.transition.effective_fade_in


def test_deck_audio_routing_and_crop(engine):
    show = engine.test_show
    show.group(1).crop = Crop(0.1, 0, 0.1, 0)
    show.group(1).audio_device = "wasapi/{group}"
    cue = media_cue("mt", tracks=3, audio_tracks=[AudioTrackSetting(1, gain=0.8), AudioTrackSetting(2, False),
                                                  AudioTrackSetting(3, gain=1.2)])
    engine.go(cue)
    deck = next(d for d in engine.pool.decks if d.active)
    sets = deck.player.sets()
    assert sets["lavfi-complex"] == cue.audio_graph() and "amix=inputs=2" in sets["lavfi-complex"]
    assert sets["audio-device"] == "wasapi/{group}"
    assert sets["video-crop"] == "1536x1080+192+0"
    # Switch to one audible track live: graph cleared, aid selected, gain folded into the volume.
    cue.audio_tracks[2].enabled = False
    cue.audio_device = "wasapi/{cue}"
    _ready(engine)
    sets = deck.player.sets()
    assert sets["lavfi-complex"] == "" and sets["aid"] == "1" and sets["audio-device"] == "wasapi/{cue}"
    assert deck.track_gain == pytest.approx(0.8)


def test_engine_lists_audio_devices(engine):
    assert ("wasapi/{a}", "Speakers") in engine.audio_devices()


def test_engine_device_list_is_read_afresh(engine):
    deck = engine.pool.decks[0]
    deck.player.audio_device_list = deck.player.audio_device_list + [{"name": "wasapi/{usb}", "description": "USB"}]
    for other in engine.pool.decks[1:]:
        other.player.audio_device_list = deck.player.audio_device_list
    assert ("wasapi/{usb}", "USB") in engine.audio_devices()  # plugged in after start-up


def test_resolve_audio_device():
    from cueplayback.core.audio_devices import resolve_audio_device

    names = {"auto", "coreaudio/BuiltIn", "coreaudio/USB"}
    assert resolve_audio_device(None, names) == "auto"
    assert resolve_audio_device("", names) == "auto"
    assert resolve_audio_device("auto", names) == "auto"
    assert resolve_audio_device("coreaudio/USB", names) == "coreaudio/USB"
    assert resolve_audio_device("coreaudio/Unplugged", names) == "auto"
    # List unreadable or empty: trust the saved device rather than silence routing.
    assert resolve_audio_device("coreaudio/USB", None) == "coreaudio/USB"
    assert resolve_audio_device("coreaudio/USB", set()) == "coreaudio/USB"


def test_device_names_tolerates_bad_players():
    from cueplayback.core.audio_devices import device_names

    class Broken:
        @property
        def audio_device_list(self):
            raise RuntimeError("mpv shutting down")

    class Odd:
        audio_device_list = None

    assert device_names(Broken()) is None and device_names(Odd()) is None
    assert device_names(FakePlayer()) >= {"auto", "wasapi/{a}"}


def _unplug(engine, name: str) -> None:
    for d in engine.pool.decks:
        d.player.audio_device_list = [x for x in d.player.audio_device_list if x["name"] != name]


def _replug(engine, name: str) -> None:
    for d in engine.pool.decks:
        if all(x["name"] != name for x in d.player.audio_device_list):
            d.player.audio_device_list = d.player.audio_device_list + [{"name": name, "description": name}]


def test_unplugged_group_device_falls_back_to_auto_and_returns(engine):
    show = engine.test_show
    show.group(1).audio_device = "wasapi/{group}"
    _unplug(engine, "wasapi/{group}")
    engine.go(media_cue("a", 1))
    deck = next(d for d in engine.pool.decks if d.active)
    assert deck.player.sets()["audio-device"] == "auto"  # plays on the default, not silently
    assert show.group(1).audio_device == "wasapi/{group}"  # the saved choice is kept
    _ready(engine)
    # Plugged back in: the next cue routes to it again.
    _replug(engine, "wasapi/{group}")
    engine.go(media_cue("b", 1))
    _ready(engine)
    deck = engine.groups[1]._live
    assert deck.player.sets()["audio-device"] == "wasapi/{group}"


def test_unplugged_cue_device_live_edit_falls_back(engine):
    engine.go(media_cue("c", 1))
    _ready(engine)
    deck = engine.groups[1]._live
    cue = deck.cue
    _unplug(engine, "wasapi/{cue}")
    cue.audio_device = "wasapi/{cue}"
    _ready(engine)  # live edit pushed by the tick
    assert deck.player.sets()["audio-device"] == "auto"
    _replug(engine, "wasapi/{cue}")
    cue.audio_device = "wasapi/{a}"
    _ready(engine)
    assert deck.player.sets()["audio-device"] == "wasapi/{a}"


def test_device_fallback_applies_in_all_groups(engine):
    from cueplayback.core.cue_model import MAX_GROUPS

    show = show_with_groups(MAX_GROUPS)
    engine.configure(show)
    for gid in range(1, MAX_GROUPS + 1):
        # Odd groups name a connected interface, even groups one that is unplugged.
        show.group(gid).audio_device = "wasapi/{a}" if gid % 2 else "wasapi/{gone}"
        engine.go(media_cue(f"g{gid}", gid))
    _ready(engine)
    assert len(engine.groups) == MAX_GROUPS
    for gid, g in engine.groups.items():
        assert g._live is not None, gid
        want = "wasapi/{a}" if gid % 2 else "auto"
        assert g._live.player.sets()["audio-device"] == want, gid


def test_frames_carry_group_config_for_the_compositor(engine):
    show = engine.test_show
    show.add_group().opacity = 0.4
    engine.go(media_cue("bg", 1))
    engine.go(media_cue("pip", 2))
    _ready(engine)
    for g in engine.groups.values():
        for d in g.decks:
            d.opacity = 1.0
    frames = {f.group.id: f for f in engine.frames()}
    assert set(frames) == {1, 2} and frames[2].group.opacity == 0.4
    items = build_draw_list(show, list(frames.values()), "main", 1920, 1080)
    assert [i.group_id for i in items] == [1, 2] and items[1].alpha == pytest.approx(0.4)


# --------------------------------------------------------------------------- #
# Serialization
# --------------------------------------------------------------------------- #
def _full_show() -> Show:
    show = show_with_groups(3, GroupMode.CANVAS)
    show.instance_name = "Main Stage Playback"
    show.outputs[0].name = "Center LED"
    left = show.add_output("DSM Left")
    left.screen_name, left.test_card = "KA272 A", True
    show.canvas_width, show.canvas_height = 5760, 1080
    auto_slices(show)
    g2 = show.group(2)
    g2.name, g2.color, g2.opacity, g2.blend, g2.z = "Lower Third", "#abcdef", 0.75, BlendMode.MULTIPLY, 9
    g2.rect, g2.canvas_rect, g2.crop = NormRect(0.1, 0.7, 0.8, 0.2), PixelRect(100, 800, 3000, 200), Crop(0.05, 0, 0, 0.1)
    g2.output_id, g2.audio_device = left.id, "wasapi/{x}"
    show.composite_output = left.id
    cue = media_cue("mt", group=2, tracks=3, output_override=left.id, link_next=True, audio_device="openal",
                    audio_tracks=[AudioTrackSetting(1, True, 0.5, False), AudioTrackSetting(3, True, 1.5, True)])
    for c in (cue, media_cue("next", group=3)):
        show.cues.append(c)
    return show


def test_round_trip_all_phase3_fields(tmp_path):
    show = _full_show()
    path = save_show(show, tmp_path / "phase3")
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    assert raw["version"] == FORMAT_VERSION == 2 and raw["format_revision"] == FORMAT_REVISION == 3
    loaded = load_show(path)
    assert loaded.instance_name == "Main Stage Playback"
    assert loaded.group_mode is GroupMode.CANVAS
    assert [o.to_dict() for o in loaded.outputs] == [o.to_dict() for o in show.outputs]
    assert [g.to_dict() for g in loaded.groups] == [g.to_dict() for g in show.groups]
    assert [s.to_dict() for s in loaded.canvas_slices] == [s.to_dict() for s in show.canvas_slices]
    assert (loaded.canvas_width, loaded.canvas_height, loaded.composite_output) == (5760, 1080, "out2")
    c = loaded.cues[0]
    assert (c.group, c.output_override, c.link_next, c.audio_device) == (2, "out2", True, "openal")
    assert [t.to_dict() for t in c.audio_tracks] == [t.to_dict() for t in show.cues[0].audio_tracks]
    assert [t.label for t in c.media.audio_tracks] == [t.label for t in show.cues[0].media.audio_tracks]
    assert show_to_dict(loaded) == show_to_dict(show)


def test_phase2_file_loads_as_single_group_show():
    old = show_to_dict(Show(name="Phase 2", output_screen="KA272 A"))
    for key in ("instance_name", "group_mode", "groups", "outputs", "canvas", "composite_output"):
        old["show"].pop(key)
    old.pop("format_revision")
    old["cues"] = [{k: v for k, v in media_cue("legacy").to_dict().items()
                    if k not in ("group", "output_override", "link_next", "audio_tracks", "audio_device")}]
    show = show_from_dict(old)
    assert [g.id for g in show.groups] == [1] and [o.id for o in show.outputs] == ["main"]
    assert show.main_output.screen_name == "KA272 A"  # legacy output_screen -> main output
    assert show.group_mode is GroupMode.COMPOSITE and show.instance_name == "CuePlayback"
    cue = show.cues[0]
    assert cue.group == 1 and cue.output_override is None and cue.audio_tracks == [] and not cue.link_next


def test_phase3_file_is_still_readable_by_phase2_rules():
    """Phase 2 builds check only ``version`` (2) and read ``output_screen``."""
    data = show_to_dict(_full_show())
    assert data["version"] == 2 and data["show"]["output_screen"] is None


def test_dangling_references_are_repaired_on_load():
    data = show_to_dict(_full_show())
    data["show"]["outputs"] = [o for o in data["show"]["outputs"] if o["id"] == "main"]  # out2 removed by hand
    data["show"]["groups"] = [g for g in data["show"]["groups"] if g["id"] != 3]
    show = show_from_dict(data)
    assert show.composite_output is None and show.group(2).output_id is None
    assert all(s.output_id == "main" for s in show.canvas_slices)
    assert show.cues[0].output_override is None
    assert show.cues[1].group == 1  # its group no longer exists


# --------------------------------------------------------------------------- #
# UI widgets (offscreen)
# --------------------------------------------------------------------------- #
def test_cue_table_group_pill_and_filter(app):
    from cueplayback.ui.cue_table import GROUP_ROLE, Col, CueTableModel, CueTableView

    show = show_with_groups(2)
    show.add_output("Side")
    a, b = media_cue("a", 1), media_cue("b", 2, output_override="out2", link_next=True)
    for c in (Cue.separator("ACT 1"), a, b):
        show.cues.append(c)
    model = CueTableModel(show.cues, None, None, group_lookup=show.group,
                          output_name=lambda oid: show.output(oid).name if show.output(oid) else None)
    label, color, tip = model.index(2, Col.GROUP).data(GROUP_ROLE)
    assert label == "2 →" and color == show.group(2).color and "Side" in tip
    assert model.index(2, Col.FOLLOW).data().startswith("⛓")
    view = CueTableView()
    view.setModel(model)
    view.apply_group_filter(2)
    assert [view.isRowHidden(r) for r in range(3)] == [False, True, False]  # separators stay
    view.apply_group_filter(None)
    assert not any(view.isRowHidden(r) for r in range(3))


def test_inspector_routing_and_audio_track_editors(app, tmp_path, monkeypatch):
    monkeypatch.setattr("cueplayback.ui.thumbnails.user_data_dir", lambda: tmp_path)
    from cueplayback.ui.main_window import InspectorPanel
    from cueplayback.ui.thumbnails import ThumbnailManager

    show = show_with_groups(3)
    show.add_output("DSM Left")
    cue = media_cue("mt", tracks=3)
    show.cues.append(cue)
    panel = InspectorPanel(ThumbnailManager())
    panel.set_context(show, [("auto", "Autoselect"), ("wasapi/{a}", "Speakers")])
    panel.set_cue(cue, show.cues)
    panel.show()
    assert panel.row_visible(panel.track_table) and panel.track_table.rowCount() == 3
    panel.group_combo.setCurrentIndex(panel.group_combo.findData(3))
    panel.output_combo.setCurrentIndex(panel.output_combo.findData("out2"))
    panel.link_next.setChecked(True)
    panel.device_combo.setCurrentIndex(panel.device_combo.findData("wasapi/{a}"))
    assert (cue.group, cue.output_override, cue.link_next, cue.audio_device) == (3, "out2", True, "wasapi/{a}")
    panel.track_table.cellWidget(2, 0).setChecked(True)  # enable track 3
    panel.track_table.cellWidget(2, 2).setValue(150)
    assert cue.audio_plan() == ("mix", [(1, 1.0), (3, 1.5)])
    panel.close()


def test_output_manager_dialog_applies_settings(app):
    from cueplayback.ui.output_manager import OutputManagerDialog

    show = Show()
    dlg = OutputManagerDialog(show, [("auto", "Autoselect")])
    dlg.instance_edit.setText("FOH Rig")
    dlg.mode_combo.setCurrentIndex(dlg.mode_combo.findData(GroupMode.CANVAS.value))
    dlg._add_output()
    dlg._add_group()
    dlg._auto_split()
    assert show.instance_name == "CuePlayback"  # nothing changes before Apply
    dlg.apply()
    assert show.instance_name == "FOH Rig" and show.instance_slug == "foh-rig"
    assert show.group_mode is GroupMode.CANVAS
    assert [o.id for o in show.outputs] == ["main", "out2"] and len(show.groups) == 2
    assert [s.output_id for s in show.canvas_slices] == ["main", "out2"]
    dlg.close()


def test_output_config_defaults():
    o = OutputConfig("x", "", None, 1)
    assert o.name == "Output" and o.test_card is True
