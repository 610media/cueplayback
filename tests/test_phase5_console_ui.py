"""Phase 5 console redesign: waveform peaks + cache, cue-card bindings, timeline scrubber,
frame timecodes and the three-column main window.

Headless (offscreen Qt). Tests that decode audio need ffmpeg and are skipped without it.
"""

from __future__ import annotations

import math
import os
import shutil
import struct
import time
import wave
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QEventLoop, QPoint, QPointF, QSettings, Qt, QTimer  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cueplayback.core.cue_model import (  # noqa: E402
    AudioTrackInfo,
    AudioTrackSetting,
    Cue,
    CueList,
    CueState,
    CueType,
    FollowAction,
    MediaMetadata,
    PlaybackGroup,
    SubtitleTrackInfo,
    Transition,
    TransitionType,
    Trim,
    format_tc_frames,
)
from cueplayback.core.playback_engine import PlaybackStatus  # noqa: E402
from cueplayback.utils import waveform as wf  # noqa: E402

HAS_FFMPEG = shutil.which("ffmpeg") is not None


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def wait(seconds: float) -> None:
    loop = QEventLoop()
    QTimer.singleShot(int(seconds * 1000), loop.quit)
    loop.exec()


def write_wav(path: Path, segments: list[tuple[float, float]], rate: int = 8000) -> Path:
    """Mono 16-bit WAV from (seconds, amplitude 0..1) segments of a 440 Hz tone."""
    frames = bytearray()
    n = 0
    for seconds, amp in segments:
        for _ in range(int(seconds * rate)):
            frames += struct.pack("<h", int(amp * 32000 * math.sin(2 * math.pi * 440 * n / rate)))
            n += 1
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))
    return path


def pcm(samples: list[int]) -> bytes:
    return struct.pack(f"<{len(samples)}h", *samples)


def video_cue(name: str = "clip", **media) -> Cue:
    meta = dict(duration=10.0, width=1920, height=1080, fps=25.0, has_video=True, has_audio=True)
    meta.update(media)
    cue = Cue(name, CueType.VIDEO, media_path=None, media=MediaMetadata(**meta))
    return cue


# --------------------------------------------------------------------------- #
# Waveform peaks: pure functions
# --------------------------------------------------------------------------- #
def test_downsample_peaks_is_a_max_reduction_to_exact_bucket_count():
    values = [0.1, 0.9, 0.2, 0.3, 0.8, 0.05]
    assert wf.downsample_peaks(values, 3) == [0.9, 0.3, 0.8]
    assert len(wf.downsample_peaks(list(range(1000)), 400)) == 400
    assert wf.downsample_peaks([0.5, 1.0], 4) == [0.5, 0.5, 1.0, 1.0]  # fewer values: stretched
    assert wf.downsample_peaks([], 400) == []


def test_normalise_scales_to_loudest_and_treats_silence_as_no_audio():
    assert wf.normalise([0.25, 0.5]) == [0.5, 1.0]
    assert wf.normalise([0.0, 0.001, 0.0]) == []  # below the silence floor: level bar
    assert wf.normalise([]) == []


def test_envelope_builder_is_independent_of_chunking():
    samples = [int(30000 * math.sin(i / 7)) * (1 if i < 3000 else 0) for i in range(5001)]
    data = pcm(samples)
    whole = wf.EnvelopeBuilder(4000)
    whole.feed(data)
    chunked = wf.EnvelopeBuilder(4000)
    for i in range(0, len(data), 333):  # odd sizes split samples across chunks
        chunked.feed(data[i:i + 333])
    assert chunked.finish() == whole.finish()
    env = whole.envelope
    assert len(env) == math.ceil(5001 / 40)
    assert max(env[:70]) > 0.85 and max(env[80:]) == 0.0  # loud first 0.75 s, then silence


def test_peaks_from_pcm_shape_and_silence():
    loud_then_quiet = [int(32000 * math.sin(i / 3)) for i in range(4000)] + \
                      [int(8000 * math.sin(i / 3)) for i in range(4000)]
    peaks = wf.peaks_from_pcm(pcm(loud_then_quiet), buckets=40)
    assert len(peaks) == 40 and max(peaks) == pytest.approx(1.0)
    assert min(peaks[:19]) > 0.9 and max(peaks[21:]) < 0.3
    assert wf.peaks_from_pcm(pcm([0] * 8000)) == []


def test_peak_quantisation_round_trip():
    peaks = [0.0, 0.25, 0.5, 1.0, 1.7, -0.2]
    decoded = wf.decode_peaks(wf.encode_peaks(peaks))
    assert decoded == pytest.approx([0.0, 0.25, 0.5, 1.0, 1.0, 0.0], abs=1 / 255)


def test_cache_key_tracks_file_identity(tmp_path):
    f = tmp_path / "a.wav"
    f.write_bytes(b"x" * 10)
    k1 = wf.waveform_cache_key(f)
    assert wf.waveform_cache_key(f) == k1
    f.write_bytes(b"x" * 11)  # replaced file: new size
    assert wf.waveform_cache_key(f) != k1
    assert wf.waveform_cache_key(f, buckets=100) != wf.waveform_cache_key(f)
    assert wf.waveform_cache_key(tmp_path / "missing.wav") != k1


def test_disk_cache_round_trip_including_no_audio(tmp_path):
    cache = tmp_path / "waveforms"
    assert wf.read_cached(cache, "k") is None
    wf.write_cached(cache, "k", [0.0, 0.5, 1.0])
    assert wf.read_cached(cache, "k") == pytest.approx([0.0, 0.5, 1.0], abs=1 / 255)
    wf.write_cached(cache, "silent", [])
    assert wf.read_cached(cache, "silent") == []  # cached "no audio" is not "not cached"
    assert (cache / "k.wfm").stat().st_size == 3


def test_peaks_for_decodes_once_then_reads_the_cache(tmp_path, monkeypatch):
    media = tmp_path / "m.wav"
    media.write_bytes(b"RIFF")
    calls = []
    monkeypatch.setattr(wf, "extract_peaks", lambda path, buckets, cancelled: calls.append(path) or [0.2, 1.0])
    assert wf.peaks_for(media, tmp_path / "c", 2) == [0.2, 1.0]
    assert wf.peaks_for(media, tmp_path / "c", 2) == pytest.approx([0.2, 1.0], abs=1 / 255)
    assert len(calls) == 1


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_extract_peaks_with_ffmpeg(tmp_path):
    tone = write_wav(tmp_path / "tone.wav", [(1.0, 0.9), (1.0, 0.0)])
    peaks = wf.extract_peaks(tone)
    assert len(peaks) == wf.PEAK_BUCKETS
    assert min(peaks[20:180]) > 0.8 and max(peaks[220:380]) < 0.05  # tone, then silence
    assert wf.extract_peaks(write_wav(tmp_path / "silent.wav", [(1.0, 0.0)])) == []


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_extract_peaks_returns_empty_for_media_without_audio(tmp_path, app):
    from PySide6.QtGui import QColor, QImage

    img = QImage(64, 36, QImage.Format.Format_RGB32)
    img.fill(QColor("red"))
    still = tmp_path / "still.png"
    img.save(str(still))
    assert wf.extract_peaks(still) == []


# --------------------------------------------------------------------------- #
# Waveform manager (background thread + cache)
# --------------------------------------------------------------------------- #
def test_wants_waveform_only_for_timed_media_that_may_have_audio():
    from cueplayback.ui.waveforms import wants_waveform

    cue = video_cue()
    assert not wants_waveform(cue)  # no media path
    cue.media_path = __file__
    assert wants_waveform(cue)
    silent = video_cue(has_audio=False)
    silent.media_path = __file__
    assert not wants_waveform(silent)  # probed: no audio stream
    unprobed = Cue("x", CueType.AUDIO, media_path=__file__)
    assert wants_waveform(unprobed)
    assert not wants_waveform(Cue.blackout())
    assert not wants_waveform(None)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_waveform_manager_computes_in_background_and_caches(app, tmp_path):
    from cueplayback.ui.waveforms import WaveformManager

    media = write_wav(tmp_path / "bed.wav", [(0.5, 0.8), (0.5, 0.2)])
    cue = Cue("bed", CueType.AUDIO, media_path=str(media))
    mgr = WaveformManager(cache_dir=tmp_path / "cache")
    ready = []
    mgr.peaksReady.connect(ready.append)
    t = time.perf_counter()
    assert mgr.peaks(cue) is None  # never blocks: computing
    assert time.perf_counter() - t < 0.05
    assert mgr.peaks(cue) is None and mgr.busy  # no duplicate job
    deadline = time.monotonic() + 10
    while not ready and time.monotonic() < deadline:
        wait(0.02)
    assert ready == [str(media)]
    peaks = mgr.peaks(cue)
    assert len(peaks) == wf.PEAK_BUCKETS and max(peaks) == pytest.approx(1.0, abs=1 / 255)
    assert not mgr.busy
    mgr.shutdown()

    fresh = WaveformManager(cache_dir=tmp_path / "cache")  # new session: straight from disk
    assert fresh.peaks(cue) == pytest.approx(peaks, abs=1 / 255) and not fresh.busy
    fresh.shutdown()


def test_waveform_manager_start_false_never_queues(app, tmp_path):
    from cueplayback.ui.waveforms import WaveformManager

    cue = Cue("bed", CueType.AUDIO, media_path=__file__)
    mgr = WaveformManager(cache_dir=tmp_path)
    mgr.available = True
    assert mgr.peaks(cue, start=False) is None and not mgr.busy
    assert mgr.peaks(Cue.blackout()) == []
    mgr.shutdown()


# --------------------------------------------------------------------------- #
# Cue card bindings
# --------------------------------------------------------------------------- #
def test_card_data_core_fields():
    from cueplayback.ui.cue_table import card_data

    cue = video_cue("Opener")
    cue.trim = Trim(2.0, 8.0)
    cue.speed = 2.0
    cue.color_tag = "#EC4899"
    card = card_data(cue, number=3, group=PlaybackGroup(2))
    assert (card.kind, card.name, card.number, card.group_id, card.group_label) == ("cue", "Opener", 3, 2, "2")
    assert card.start == "00:00:02.00" and card.trt == "00:00:03.00"  # 6 s at 200 %
    assert card.type_label == "Video 200%" and card.color_tag == "#ec4899"
    assert card.glyph is None and not card.missing


@pytest.mark.parametrize("state,standby,expected", [
    (CueState.PLAYING, False, "live"), (CueState.FADING_OUT, False, "live"), (CueState.PAUSED, False, "paused"),
    (CueState.LOADING, False, "loading"), (CueState.IDLE, True, "standby"), (CueState.IDLE, False, "idle"),
])
def test_card_status(state, standby, expected):
    from cueplayback.ui.cue_table import card_data

    cue = video_cue()
    cue.state = state
    assert card_data(cue, standby=standby).status == expected


def test_card_badges_follow_actions_and_transitions():
    from cueplayback.ui.cue_table import card_data

    a, b = video_cue("a"), video_cue("b")
    cues = CueList([a, b])
    assert card_data(a, cues=cues).badge("loop").active is False
    a.follow_action = FollowAction.LOOP
    assert card_data(a, cues=cues).badge("loop").text == "LOOP ∞"
    a.loop_count, a.loop_then, a.goto_target = 3, FollowAction.GOTO, b.id
    card = card_data(a, cues=cues)
    assert card.badge("loop").text == "LOOP ×3" and card.badge("follow").text == "GOTO 2"
    a.follow_action, a.link_next = FollowAction.AUTO_CONTINUE, True
    card = card_data(a, cues=cues)
    assert card.badge("loop").active is False and card.badge("follow").text == "AUTO →" and card.badge("link")
    a.transition = Transition(TransitionType.CUT, 0.0, 0.0, TransitionType.CUT)
    assert card_data(a, cues=cues).badge("transition").text == "CUT|CUT"
    assert card_data(a, cues=cues).badge("transition").active is False
    a.transition = Transition(TransitionType.DIP_WHITE, 1.0, 0.5, TransitionType.WIPE_RIGHT)
    assert card_data(a, cues=cues).badge("transition").text == "DTW|W▶"


def test_card_audio_and_subtitle_badges():
    from cueplayback.ui.cue_table import card_data

    cue = video_cue(audio_tracks=[AudioTrackInfo(1, "aac", 2), AudioTrackInfo(2, "aac", 2)])
    assert card_data(cue).badge("audio").text == "♪" and not card_data(cue).badge("audio").alert
    cue.audio_tracks = [AudioTrackSetting(1), AudioTrackSetting(2)]
    assert card_data(cue).badge("audio").text == "♪2"  # two tracks mixed
    cue.audio_tracks = [AudioTrackSetting(1, muted=True), AudioTrackSetting(2, muted=True)]
    assert card_data(cue).badge("audio").text == "MUTE" and card_data(cue).badge("audio").alert
    cue.audio_tracks = []
    cue.volume = 0.0
    assert card_data(cue).badge("audio").alert
    assert card_data(video_cue(has_audio=False)).badge("audio") is None  # silent file: no badge
    assert card_data(cue).badge("subs") is None  # no subtitles to show
    cue.media.subtitle_tracks = [SubtitleTrackInfo(1, "subrip", "eng")]
    assert card_data(cue).badge("subs").active is False
    cue.subtitles_enabled = True
    assert card_data(cue).badge("subs").active is True


def test_card_for_non_media_cues():
    from cueplayback.ui.cue_table import card_data

    black = card_data(Cue.blackout())
    assert black.glyph == "■" and black.start == "—" and black.trt == "∞ Hold" and black.badge("loop") is None
    sep = card_data(Cue.separator("Act two"))
    assert sep.kind == "separator" and sep.name == "ACT TWO"
    missing = video_cue()
    missing.media_path = "Z:/definitely/not/here.mov"
    assert card_data(missing).missing


def test_model_card_role_and_view_badge_clicks(app):
    from cueplayback.ui.cue_table import CARD_HEIGHT, CARD_ROLE, SEPARATOR_HEIGHT, CueTableModel, CueTableView

    a, b = video_cue("a"), video_cue("b")
    cues = CueList([Cue.separator("top"), a, b])
    cues.set_standby(1)
    model = CueTableModel(cues, group_lookup=lambda gid: PlaybackGroup(gid), output_name=lambda _o: "Stage")
    a.output_override = "out2"
    card = model.index(1, 0).data(CARD_ROLE)
    assert card.number == 1 and card.status == "standby" and card.group_label == "1 →"
    view = CueTableView()
    view.setModel(model)
    view.resize(420, 300)
    view.show()
    app.processEvents()
    assert view.rowHeight(0) == SEPARATOR_HEIGHT and view.rowHeight(1) == CARD_HEIGHT
    assert view.horizontalHeader().isHidden()
    assert view.visualRect(model.index(1, 2)) == view.visualRect(model.index(1, 0))  # one span per card
    clicks = []
    view.badgeClicked.connect(lambda row, key: clicks.append((row, key)))
    from cueplayback.ui.cue_table import card_layout

    rects = dict((bd.key, r) for bd, r in card_layout(view.visualRect(model.index(2, 0)), model.card(2),
                                                       view.cards.badge_font)["badges"])
    assert "loop" in rects and "transition" in rects
    for key in ("loop", "transition"):
        pos = QPointF(rects[key].center())
        ev = QMouseEvent(QEvent.Type.MouseButtonPress, pos, view.viewport().mapToGlobal(pos),
                         Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(view.viewport(), ev)
    assert clicks == [(2, "loop")]  # transition is an indicator, not a toggle
    assert view.badge_at(QPoint(5, 5)) is None
    view.close()


# --------------------------------------------------------------------------- #
# Timeline scrubber
# --------------------------------------------------------------------------- #
def test_scrubber_maps_cursor_inside_the_trim_window(app):
    from cueplayback.ui.scrub_bar import ScrubBar

    bar = ScrubBar()
    bar.resize(414, 78)
    bar.set_timeline(10.0, 2.0, 8.0, peaks=[0.5] * 400)
    assert bar.media_window == pytest.approx((0.2, 0.8))
    track = bar._track_rect()
    at = lambda media_frac: track.left() + track.width() * media_frac  # noqa: E731
    assert bar._fraction_at(at(0.2)) == pytest.approx(0.0)
    assert bar._fraction_at(at(0.5)) == pytest.approx(0.5)
    assert bar._fraction_at(at(0.8)) == pytest.approx(1.0)
    assert bar._fraction_at(at(0.05)) == 0.0 and bar._fraction_at(at(0.95)) == 1.0  # clamped to the trim
    assert bar._playable_x(0.5) == pytest.approx(at(0.5))
    bar.set_timeline(None)
    assert bar.media_window == (0.0, 1.0) and bar.peaks == []


def test_scrubber_paints_waveform_level_bar_and_pending_states(app):
    from cueplayback.ui.scrub_bar import ScrubBar

    bar = ScrubBar()
    bar.resize(400, 78)
    bar.set_seekable(True)
    bar.set_progress(0.4)
    for peaks in ([abs(math.sin(i / 9)) for i in range(400)], [], None):
        bar.set_timeline(30.0, 3.0, None, peaks=peaks)
        img = bar.grab().toImage()
        assert not img.isNull()
    first = bar._static_layer(bar._track_rect())
    bar.set_progress(0.6)
    assert bar._static_layer(bar._track_rect()) is first  # the playhead never rebuilds the static layer


def test_ruler_ticks_and_labels():
    from cueplayback.ui.scrub_bar import ruler_label, tick_step

    assert tick_step(10.0, 700) == 1
    assert tick_step(3600.0, 700) == 600
    assert tick_step(0, 700) == 0.0
    assert ruler_label(65, 5) == "1:05" and ruler_label(3725, 60) == "1:02:05"


# --------------------------------------------------------------------------- #
# Model additions
# --------------------------------------------------------------------------- #
def test_format_tc_frames():
    assert format_tc_frames(0, 25) == "00:00:00:00"
    assert format_tc_frames(3723.5, 25) == "01:02:03:12"
    assert format_tc_frames(1.0 - 1 / 30, 29.97) == "00:00:00:29"  # nominal 30, non-drop
    assert format_tc_frames(-1.04, 25) == "-00:00:01:01"
    assert format_tc_frames(2.0, None) == "00:00:02:00"
    assert format_tc_frames(None) == "--:--:--:--" and format_tc_frames(float("inf")) == "--:--:--:--"


def test_color_tag_validation_and_round_trip():
    cue = video_cue()
    cue.color_tag = "#AbCdEf"
    assert cue.color_tag == "#abcdef"
    for bad in ("red", "#12345", "#gggggg", "", None):
        cue.color_tag = bad
        assert cue.color_tag is None
    cue.color_tag = "#22c55e"
    assert Cue.from_dict(cue.to_dict()).color_tag == "#22c55e"
    data = cue.to_dict()
    data.pop("color_tag")
    assert Cue.from_dict(data).color_tag is None  # Phase 1-4 files


# --------------------------------------------------------------------------- #
# Main window
# --------------------------------------------------------------------------- #
@pytest.fixture
def window(app, tmp_path, monkeypatch):
    from cueplayback.ui import main_window
    from cueplayback.ui.main_window import MainWindow

    ini = str(tmp_path / "app.ini")
    monkeypatch.setattr(main_window, "QSettings", lambda *_a, **_k: QSettings(ini, QSettings.Format.IniFormat))
    monkeypatch.setattr("cueplayback.ui.thumbnails.user_data_dir", lambda: tmp_path)
    w = MainWindow()
    w.waveforms.cache_dir = tmp_path / "waveforms"
    yield w
    w._stop_web()
    w.countdown.shutdown()
    w._dirty = False
    w.close()


def _add(w, cues: list[Cue]) -> None:
    for c in cues:
        w.show_doc.cues.append(c)
    w.table_model.set_cue_list(w.show_doc.cues)
    w._standby_changed()


def test_three_column_layout_keeps_every_phase_widget(window, app):
    w = window
    w.resize(1520, 940)
    w.show()
    wait(0.05)
    assert w.columns.count() == 3
    left, center, right = (s / sum(w.columns.sizes()) for s in w.columns.sizes())
    assert center > left > right and center == pytest.approx(0.48, abs=0.06)  # ~28 / 48 / 24
    assert not hasattr(w, "tabs")  # Media Info is a section now, not a tab
    for name in ("btn_go", "btn_pause", "btn_stop", "btn_prev", "btn_next", "btn_panic", "btn_loop", "btn_follow",
                 "jump_edit", "web_btn", "group_strip", "table", "preview_combo", "output_combo", "card_btn",
                 "elapsed_label", "remaining_label", "preview", "hw_badge", "scrub", "now_label", "state_label",
                 "standby_label", "key_hint", "drop_hint", "inspector", "media_info", "web_status"):
        assert getattr(w, name) is not None, name
    assert w.btn_panic.objectName() == "panicButton" and w.btn_go.objectName() == "goButton"
    assert not hasattr(w.inspector, "thumb")  # no thumbnail box in the inspector
    assert list(w.inspector.sections) == ["general", "timing", "transitions", "audio", "subtitles", "geometry"]
    assert not w.media_section.expanded and not w._info_timer.isActive()  # collapsed by default: no polling


def test_inspector_sections_hide_when_empty_and_persist(window, tmp_path):
    w = window
    cue = video_cue()
    _add(w, [cue, Cue.separator("act")])
    w.table.select_rows([0])
    assert w.inspector.sections["audio"].isVisibleTo(w.inspector)
    w.table.select_rows([1])  # a separator has no audio / timing to edit
    assert not w.inspector.sections["audio"].isVisibleTo(w.inspector)
    assert not w.inspector.sections["timing"].isVisibleTo(w.inspector)
    w.inspector.sections["transitions"].set_expanded(False)
    w.media_section.set_expanded(True)
    assert w._info_timer.isActive()
    saved = QSettings(str(tmp_path / "app.ini"), QSettings.Format.IniFormat).value("ui/inspectorSections")
    assert '"transitions": false' in saved and '"media": true' in saved
    w.media_section.set_expanded(False)
    assert not w._info_timer.isActive()


def test_color_tag_editor_and_badge_toggles(window):
    w = window
    cue = video_cue()
    cue.media.subtitle_tracks = [SubtitleTrackInfo(1, "subrip", "eng")]
    _add(w, [cue])
    w.table.select_rows([0])
    pink = next(b for b in w.inspector.color_buttons if b.property("tag") == "#ec4899")
    pink.click()
    assert cue.color_tag == "#ec4899" and w._dirty
    w._on_badge_clicked(0, "loop")
    assert cue.follow_action is FollowAction.LOOP and cue.loop_count is None
    assert w.inspector.follow_combo.currentData() == FollowAction.LOOP.value  # inspector refreshed
    assert w.btn_loop.isChecked()
    w._on_badge_clicked(0, "loop")
    assert cue.follow_action is FollowAction.STOP and not w.btn_loop.isChecked()
    w._on_badge_clicked(0, "audio")
    assert cue.volume == 0.0
    w._on_badge_clicked(0, "audio")
    assert cue.volume == 1.0
    cue.audio_tracks = [AudioTrackSetting(1), AudioTrackSetting(2)]
    w._on_badge_clicked(0, "audio")
    assert all(t.muted for t in cue.audio_tracks)
    w._on_badge_clicked(0, "subs")
    assert cue.subtitles_enabled


def test_transport_loop_auto_and_jump(window):
    w = window
    a, b, c = video_cue("a"), video_cue("b"), Cue.blackout()
    _add(w, [a, b, c])
    w.table.select_rows([1])
    w.btn_follow.click()
    assert b.follow_action is FollowAction.AUTO_CONTINUE and w.btn_follow.isChecked()
    w.btn_loop.click()
    assert b.follow_action is FollowAction.LOOP and w.btn_loop.isChecked() and not w.btn_follow.isChecked()
    w.table.select_rows([2])
    assert not w.btn_loop.isEnabled()  # a blackout can't loop
    w.jump_edit.setText("2")
    w._jump_to_number()
    assert w.show_doc.cues.standby_index == 1 and w.jump_edit.text() == ""
    w.jump_edit.setText("#3")
    w._jump_to_number()
    assert w.show_doc.cues.standby_index == 2


def test_play_pause_vector_glyph_geometry():
    from cueplayback.ui.main_window import PlayPauseButton

    for w, h in ((150, 40), (80, 34), (60, 60)):
        tri, bars = PlayPauseButton.glyph_geometry(w, h)
        top, bottom = tri[0][1], tri[2][1]
        assert all(by == pytest.approx(top) and bh == pytest.approx(bottom - top) for _x, by, _w, bh in bars)
        assert tri[1][0] < bars[0][0] < bars[1][0]  # triangle, then bar, then bar
        gap = bars[0][0] - tri[1][0]
        assert 0 < gap <= (bottom - top) * 0.25  # tight spacing
        left, right = tri[0][0], bars[1][0] + bars[1][2]
        assert abs(left - (w - right)) < 1e-6 and abs(top - (h - bottom)) < 1e-6  # centred
        assert 0 <= left and right <= w


def test_play_pause_button_colours_follow_transport_state(window):
    from PySide6.QtGui import QColor, QImage

    from cueplayback.ui.main_window import PlayPauseButton

    w = window
    btn = w.btn_pause
    assert isinstance(btn, PlayPauseButton) and btn.text() == ""  # no text glyphs any more
    btn.ensurePolished()  # the fixture window is never shown
    btn.setFixedSize(120, 44)

    def painted() -> tuple[str, str]:
        tri, bars = PlayPauseButton.glyph_geometry(btn.width(), btn.height())
        tri_px = (int((tri[0][0] + tri[1][0]) / 2), int(tri[1][1]))  # inside the triangle
        bar_px = (int(bars[0][0] + bars[0][2] / 2), int(bars[0][1] + bars[0][3] / 2))  # inside bar 1
        img = QImage(btn.size(), QImage.Format.Format_ARGB32)
        img.fill(0)
        btn.render(img)
        return img.pixelColor(*tri_px).name(), img.pixelColor(*bar_px).name()

    def status(**kw) -> PlaybackStatus:
        return PlaybackStatus(cue_name="x", elapsed=1.0, duration=5.0, **kw)

    cases = [
        (status(active=False), "idle", "#e5e7eb", "#e5e7eb", "Play / Pause"),
        (status(active=True, paused=False), "playing", "#22c55e", "#6b7280", "Play / Pause"),
        (status(active=True, paused=True), "paused", "#6b7280", "#f59e0b", "Resume"),
        (status(active=False), "idle", "#e5e7eb", "#e5e7eb", "Play / Pause"),  # stopped again
    ]
    for st, state, tri_hex, bar_hex, name in cases:
        w._on_status(st)
        assert btn.state == state and btn.accessibleName() == name
        assert tuple(c.name() for c in btn.glyph_colors()) == (tri_hex, bar_hex)
        assert painted() == (tri_hex, bar_hex)  # exactly what reaches the screen
    assert PlayPauseButton.COLORS["playing"][0] == QColor("#22C55E")
    btn.setEnabled(False)
    assert btn.glyph_colors()[0] == btn.glyph_colors()[1]  # disabled: both muted
    btn.setEnabled(True)
    with pytest.raises(ValueError):
        btn.set_state("rewinding")


def test_standby_label_is_compact_and_elides(window):
    from cueplayback.ui.main_window import standby_text

    assert standby_text(None, None, False) == "STANDBY: Ready"
    assert standby_text(None, None, True) == "NEXT: End of List"
    assert standby_text(4, "Walk-in", True) == "NEXT: 4. Walk-in"
    w = window
    lbl = w.standby_label
    w._standby_changed()
    assert lbl.full_text() == "STANDBY: Ready"
    long_name = "Keynote walk-in loop with sponsor reel and countdown"
    _add(w, [video_cue("a"), video_cue(long_name)])
    w._set_standby(1)
    assert lbl.full_text() == f"NEXT: 2. {long_name}"
    w._set_standby(-1)
    assert lbl.full_text() == "NEXT: End of List"


def test_elided_label_fits_narrow_column(app):
    from cueplayback.ui.main_window import ElidedLabel

    full = "NEXT: 2. Keynote walk-in loop with sponsor reel and countdown"
    lbl = ElidedLabel(full)
    lbl.resize(120, 24)
    lbl.show()
    app.processEvents()
    assert lbl.text().endswith("…") and lbl.text().startswith("NEXT: 2.") and lbl.toolTip() == full
    assert lbl.fontMetrics().horizontalAdvance(lbl.text()) <= 120
    lbl.resize(2000, 24)
    app.processEvents()
    assert lbl.text() == full and lbl.toolTip() == ""
    lbl.close()


def test_launch_focus_leaves_transport_keys_live(window, app):
    w = window
    assert w.jump_edit.focusPolicy() == Qt.FocusPolicy.ClickFocus  # never focused by Tab / at launch
    w.show()
    app.processEvents()
    assert w.focusWidget() is w.table
    w.hide()


def test_frame_readouts_and_remaining_thresholds(window):
    w = window
    cue = video_cue(fps=25.0)
    _add(w, [cue])
    w.table.select_rows([0])

    def status(remaining):
        return PlaybackStatus(active=True, cue_id=cue.id, cue_name="a", cue_type=CueType.VIDEO, elapsed=10 - remaining,
                              remaining=remaining, duration=10.0, seekable=True)

    w._on_status(status(40.0))
    assert w.remaining_label.text() == "-00:00:40:00" and not w.remaining_label.property("warn")
    w._on_status(status(25.5))
    assert w.remaining_label.text() == "-00:00:25:12"
    assert w.remaining_label.property("warn") and not w.remaining_label.property("critical")
    w._on_status(status(9.0))
    assert w.remaining_label.property("critical") and not w.remaining_label.property("warn")
    assert w.state_label.property("state") == "live"


def test_timeline_follows_selected_cue_trim(window):
    w = window
    cue = video_cue()
    cue.trim = Trim(2.0, 6.0)
    _add(w, [cue, Cue.blackout()])
    w.table.select_rows([0])
    w._on_status(PlaybackStatus())
    assert w.scrub.media_window == pytest.approx((0.2, 0.6))
    cue.trim = Trim(1.0, None)
    w._on_cue_edited(cue.id)
    assert w.scrub.media_window == pytest.approx((0.1, 1.0))
    w.table.select_rows([1])
    w._on_status(PlaybackStatus())
    assert w.scrub.media_window == (0.0, 1.0) and w.scrub.peaks == []  # level bar for a still


def test_live_polling_stays_off_mpv_while_loading_or_seeking(window, monkeypatch):
    w = window
    calls = []
    monkeypatch.setattr(w.engine, "live_stats", lambda cid: calls.append(cid) or {})
    w._last_status = PlaybackStatus(active=True, loading=True)
    w._update_hw_badge()
    w._update_media_info()
    assert calls == []
    w._last_status = PlaybackStatus()
    w._last_load = 0.0
    w._last_seek = time.monotonic()
    w._update_media_info()
    assert calls == []


# --------------------------------------------------------------------------- #
# Confidence monitor: GPU, display rate; high-frequency readouts repaint locally
# --------------------------------------------------------------------------- #
def test_preview_is_a_gpu_monitor_of_the_output_not_a_polled_readback(window):
    from cueplayback.ui import main_window
    from cueplayback.ui.output_window import PreviewCompositor, VideoCompositor

    w = window
    # No fixed-rate grab timer, no QImage readback path left in the console.
    assert not hasattr(w, "_preview_timer") and not hasattr(w, "_update_preview")
    assert not hasattr(main_window, "PREVIEW_FPS")
    if w.monitor is None:  # offscreen test platform without a video engine / OpenGL
        assert w.preview is w.stage.screen and w.stage.screen.text()
        return
    assert isinstance(w.monitor, PreviewCompositor) and w.preview is w.monitor
    assert w.monitor.source is w.preview_output.compositor
    assert isinstance(w.monitor.source, VideoCompositor)


def test_preview_compositor_mirrors_its_source(app):
    from cueplayback.core.playback_engine import PlaybackEngine
    from cueplayback.ui.output_window import PreviewCompositor
    from cueplayback.ui.render_hub import RenderHub

    engine = PlaybackEngine()
    hub = RenderHub(engine)
    mon = PreviewCompositor(engine, hub)
    sizes = []
    mon.sizeChanged.connect(lambda *a: sizes.append(a))
    assert mon.source is None and mon.output_id == "main" and mon.source_size() == (1920, 1080)

    class Source:  # stand-in for an output window's VideoCompositor
        output_id, output_name, test_card = "side", "Side Screen", None

        def pixel_size(self):
            return (1280, 1024)

    src = Source()
    mon.set_source(src)
    assert mon.output_id == "side" and mon.source_size() == (1280, 1024)
    mon.resizeGL(300, 200)  # the monitor never asks the hub for textures at its own size
    assert sizes == [] and "side" not in hub.output_sizes
    mon.set_source(None)
    assert mon.output_id == "main"
    # Repaints are driven by new mpv frames / layout changes, like the output itself.
    assert hub.receivers("2framesReady()") >= 1 and engine.receivers("2frameDirty()") >= 1


@pytest.mark.parametrize("aspect, expect", [((1920, 1080), (698, 393)), ((1080, 1920), (221, 393)),
                                            ((1280, 1024), (491, 393))])
def test_preview_stage_letterboxes_to_the_output_aspect(app, aspect, expect):
    from PySide6.QtWidgets import QWidget

    from cueplayback.ui.main_window import PreviewStage

    stage = PreviewStage()
    stage.resize(700, 395)
    monitor = QWidget()
    stage.set_monitor(monitor)
    stage.set_aspect(*aspect)
    r = stage.monitor_rect()
    assert (r.width(), r.height()) == expect
    assert stage.rect().adjusted(1, 1, -1, -1).contains(r)  # inside the 1 px border
    assert monitor.geometry() == r and stage.screen.isHidden()


def test_playback_ticks_repaint_only_the_readouts_and_the_playhead(window, app):
    """Status updates must never invalidate the preview stage, nor make the window repaint
    the column behind the timecodes; the scrubber repaints just the playhead strip."""
    from PySide6.QtCore import QObject

    w = window
    w.resize(1520, 940)
    w.show()
    wait(0.2)
    w._on_status(PlaybackStatus(active=True, cue_name="Clip", duration=60.0, seekable=True,
                                elapsed=1.0, remaining=59.0))
    wait(0.1)
    painted: dict[str, list] = {}

    class Spy(QObject):
        def eventFilter(self, obj, event):  # noqa: N802
            if event.type() == QEvent.Type.Paint:
                painted.setdefault(obj.objectName() or type(obj).__name__, []).append(event.rect())
            return False

    spy = Spy()
    app.installEventFilter(spy)
    try:
        for i in range(30):
            el = 1.0 + (i + 1) / 30
            w._on_status(PlaybackStatus(active=True, cue_name="Clip", duration=60.0, seekable=True,
                                        elapsed=el, remaining=60.0 - el))
            app.processEvents()
    finally:
        app.removeEventFilter(spy)
    assert set(painted) <= {"ScrubBar", "timecodeElapsed", "timecodeRemaining"}, sorted(painted)
    assert painted.get("timecodeElapsed") and painted.get("ScrubBar")
    assert all(r.width() <= 2 * w.scrub.HEAD_PAD + 4 for r in painted["ScrubBar"])  # not the whole bar
