"""Hardware-accelerated libmpv playback engine with A/B decks.

Two libmpv players ("decks") are rendered off-screen by the output window's
OpenGL compositor (see ``ui.output_window``) and blended according to the
layer state computed here. That gives:

* In transitions: Cut, Crossfade/Dissolve, Fade Through Black, Wipe Left/Right,
  Dip to White; independent Out transitions when a cue ends or is stopped,
* Trim in/out, playback speed (with optional pitch correction), seamless loops
  with an optional play count, Goto / Auto-Continue follow actions,
* Smooth scrubbing (keyframe seeks while dragging, exact seek on release),
* Clean black between non-looping cues, PANIC / fade-to-black via a master level.

Efficiency: the engine timer only runs while something is on air or animating
(and slows to 5 Hz while paused); idle mpv cores hold no file and use no CPU.
Nothing in here touches OpenGL. All methods must be called from the GUI thread.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass
from enum import Enum
from types import ModuleType
from typing import Any, Callable

from PySide6.QtCore import QObject, Qt, QTimer, Signal

from cueplayback.core.audio_devices import device_names, resolve_audio_device
from cueplayback.core.cue_model import (
    Cue,
    CueState,
    CueType,
    FollowAction,
    Trim,
    TransitionType,
)
from cueplayback.utils.paths import LibmpvStatus, load_mpv

log = logging.getLogger(__name__)

ACTIVE_TICK_MS = 16  # ~60 Hz while playing or animating
PAUSED_TICK_MS = 200  # paused with nothing animating
STATUS_INTERVAL_S = 1 / 30  # UI readouts/progress at 30 Hz
LOAD_TIMEOUT_S = 15.0
_END_FILE_ERROR = 4  # MPV_END_FILE_REASON_ERROR


# --------------------------------------------------------------------------- #
# Timing helpers
# --------------------------------------------------------------------------- #
OBSERVED_PROPERTIES = ("time-pos", "duration", "eof-reached")
SEEK_SETTLE_S = 0.3


class Fade:
    """Linear ramp of a value over wall-clock time, optionally after a delay."""

    __slots__ = ("start", "end", "t0", "duration", "delay", "on_done")

    def __init__(
        self,
        start: float,
        end: float,
        duration: float,
        on_done: Callable[[], None] | None = None,
        delay: float = 0.0,
    ) -> None:
        self.start = start
        self.end = end
        self.duration = max(0.0, duration)
        self.delay = max(0.0, delay)
        self.t0 = time.monotonic()
        self.on_done = on_done

    def value(self, now: float) -> float:
        # The engine applies value(now) and then drops the fade once finished(now),
        # so a finished fade must report exactly ``end``: same test as finished(),
        # no interpolation rounding. This also makes a cut (duration 0) land on its
        # very first instant instead of being stranded at ``start``.
        if self.finished(now):
            return self.end
        t = now - self.t0 - self.delay
        if t <= 0:
            return self.start
        return self.start + (self.end - self.start) * (t / self.duration)

    def finished(self, now: float) -> bool:
        return now - self.t0 >= self.delay + self.duration


class Stopwatch:
    """Pausable elapsed-time counter (stills, blackout and pause cues)."""

    def __init__(self, elapsed: float = 0.0) -> None:
        self._t0 = time.monotonic() - elapsed
        self._paused_at: float | None = None

    def pause(self) -> None:
        if self._paused_at is None:
            self._paused_at = time.monotonic()

    def resume(self) -> None:
        if self._paused_at is not None:
            self._t0 += time.monotonic() - self._paused_at
            self._paused_at = None

    def elapsed(self) -> float:
        now = self._paused_at if self._paused_at is not None else time.monotonic()
        return now - self._t0

    def set_elapsed(self, seconds: float) -> None:
        now = self._paused_at if self._paused_at is not None else time.monotonic()
        self._t0 = now - max(0.0, seconds)


@dataclass
class PlaybackStatus:
    """Snapshot for the operator UI readouts."""

    active: bool = False
    cue_id: str | None = None
    cue_name: str = ""
    cue_type: CueType | None = None
    elapsed: float | None = None
    remaining: float | None = None
    duration: float | None = None
    paused: bool = False
    loading: bool = False
    looping: bool = False
    panic: bool = False
    seekable: bool = False
    speed: float = 1.0
    loop_label: str = ""

    @property
    def progress(self) -> float | None:
        if self.duration and self.elapsed is not None and self.duration > 0:
            return max(0.0, min(1.0, self.elapsed / self.duration))
        return None


@dataclass
class Layer:
    """One deck to composite: ``clip`` = (anchor side, visible fraction) for wipes."""

    deck: "Deck"
    alpha: float
    clip: tuple[str, float] | None = None


# --------------------------------------------------------------------------- #
# Deck
# --------------------------------------------------------------------------- #
class DeckPhase(Enum):
    IDLE = "idle"
    LOADING = "loading"
    LIVE = "live"
    FADING_OUT = "fading_out"


class Deck:
    """One libmpv player plus its transition state."""

    def __init__(self, name: str, player) -> None:
        self.name = name
        self.player = player
        self.render_context = None  # owned by the OpenGL compositor
        self.cue: Cue | None = None
        self.phase = DeckPhase.IDLE
        self.opacity = 0.0  # alpha, or visible fraction while wiping
        self.gain = 0.0  # audio transition level 0..1
        self.opacity_fade: Fade | None = None
        self.gain_fade: Fade | None = None
        self.wipe_anchor: str | None = None  # "left"/"right" while wiping
        self.z = 0
        self.follow = FollowAction.STOP  # LOOP (infinite) or the final end action
        self.loop_finite = False
        self.plays_done = 0
        self._last_pos: float | None = None
        self.lead_time = 0.0
        self.cross_group = False  # follow target plays in another group: run our own Out
        self.hold_start = False  # linked GO: loaded paused, started in sync by the engine
        self.track_gain = 1.0  # single selected audio track's gain (folded into volume)
        self.owner: int | None = None  # playback group currently using this deck
        self._sub_file: str | None = None  # external subtitle file loaded with the media
        self._ext_sid: str | None = None  # mpv track id of that file once known
        self._auto_sid: str | None = None  # first embedded subtitle track, looked up once per file
        self.outgoing: list[Deck] = []
        self.load_started = 0.0
        self.pending_seek: float | None = None
        self.stopwatch = Stopwatch()
        self.end_handled = False
        self.lead_sent = False
        self.paused = False
        self._applied: dict[str, Any] = {}
        self._device_req: tuple[str | None, str] | None = None  # (requested, used)
        # Written from the mpv event thread, read on the GUI thread.
        self.ready = False
        self.load_failed = False
        self._file_started = False
        # Per-tick properties are *observed*: mpv pushes changes from its event thread,
        # so reading them on the GUI thread never waits behind the decoder (a blocking
        # get_property could stall the UI for hundreds of ms during a hard seek).
        self._observed: dict[str, Any] = {}
        self._observing = False
        self._settle_until = 0.0  # ignore loop wraps / eof briefly after a seek
        player.register_event_callback(self._on_mpv_event)
        if hasattr(player, "observe_property"):
            try:
                for name in OBSERVED_PROPERTIES:
                    player.observe_property(name, self._on_property)
                self._observing = True
            except Exception:  # noqa: BLE001 - fall back to synchronous reads
                log.debug("[%s] property observation unavailable", self.name)

    def _on_property(self, name: str, value) -> None:  # mpv event thread
        self._observed[name] = value

    # ---- mpv event thread ------------------------------------------------- #
    def _on_mpv_event(self, event) -> None:
        try:
            eid = event.event_id.value
        except AttributeError:
            return
        if eid == 6:  # START_FILE
            self._file_started = True
        elif eid == 21 and self._file_started:  # PLAYBACK_RESTART -> first frame ready
            self.ready = True
        elif eid == 7 and self._file_started and not self.ready:  # END_FILE before ready
            try:
                if event.data.reason == _END_FILE_ERROR:
                    self.load_failed = True
            except AttributeError:
                pass

    # ---- mpv helpers ------------------------------------------------------ #
    def _set(self, name: str, value: str) -> None:
        try:
            self.player.command("set", name, value)
        except Exception as exc:  # noqa: BLE001 - mpv raises SystemError-likes
            log.warning("[%s] could not set %s=%s: %s", self.name, name, value, exc)

    def _set_cached(self, name: str, value: str) -> None:
        if self._applied.get(name) != value:
            self._applied[name] = value
            self._set(name, value)

    def prop(self, name: str):
        """Read a live mpv *property* (``player[name]`` would read the option instead)."""
        if self._observing and name in OBSERVED_PROPERTIES:
            return self._observed.get(name)
        try:
            return getattr(self.player, name.replace("-", "_"))
        except Exception:  # noqa: BLE001 - unavailable while loading, etc.
            return None

    @property
    def active(self) -> bool:
        return self.phase is not DeckPhase.IDLE

    @property
    def visual(self) -> bool:
        return self.cue is not None and self.cue.cue_type.is_visual

    # ---- control ---------------------------------------------------------- #
    def media_range(self) -> tuple[float, float | None]:
        """(in point, end point) in media seconds for the loaded timed cue."""
        cue = self.cue
        media_dur = self._media_dur
        if media_dur is None:  # one blocking property read per file, then cached
            media_dur = self.prop("duration")
            if media_dur:
                media_dur = self._media_dur = float(media_dur)
            else:
                media_dur = cue.media.duration if cue else None
        if cue is not None and media_dur and not cue.media.duration:  # learn when ffprobe was unavailable
            cue.media.duration = float(media_dur)
        trim = cue.trim.clamped(media_dur) if cue else Trim()
        return trim.in_point, trim.end_point(media_dur)

    def load(self, cue: Cue, start_fraction: float = 0.0, *, audio_device: str | None = None,
             crop: str = "", hold_start: bool = False) -> None:
        self.cue = cue
        self.hold_start = hold_start
        self.phase = DeckPhase.LOADING
        self.opacity = 0.0
        self.gain = 0.0
        self.opacity_fade = self.gain_fade = None
        self.wipe_anchor = None
        self.end_handled = self.lead_sent = self.paused = False
        self.ready = self.load_failed = self._file_started = False
        self.plays_done = 0
        self._last_pos = None
        self.pending_seek = None
        self._media_dur: float | None = None
        self._observed = {}  # forget the previous file's position / eof
        self._settle_until = 0.0
        self._applied = {}
        self._device_req = None  # re-check the device on every load (it may be back)
        self.load_started = time.monotonic()
        self.stopwatch = Stopwatch()

        timed = cue.cue_type.is_timed
        trim = cue.trim.clamped(cue.media.duration) if timed else Trim()
        start = trim.in_point
        looping = timed and cue.follow_action is FollowAction.LOOP
        if timed and start_fraction > 0:
            end = trim.end_point(cue.media.duration)
            if end is not None:
                offset = trim.in_point + start_fraction * (end - trim.in_point)
                if looping:  # mpv loops back to --start, so keep it at the in point
                    self.pending_seek = offset
                else:
                    start = offset
        elif cue.cue_type is CueType.IMAGE and start_fraction > 0 and cue.hold_duration > 0:
            self.stopwatch = Stopwatch(start_fraction * cue.hold_duration)

        if looping:
            loop = "inf" if cue.loop_count is None else (str(cue.loop_count - 1) if cue.loop_count > 1 else "no")
        else:
            loop = "no"
        self._set("pause", "yes" if hold_start else "no")
        self._set("volume", "0")
        self._set("start", f"{start:.3f}" if start > 0 else "none")
        self._set("end", f"{trim.out_point:.3f}" if trim.out_point else "none")
        self._set("loop-file", loop)
        self._set("vid", "auto" if cue.cue_type.is_visual else "no")
        self._set("image-display-duration", "inf")
        # External subtitles must be attached before the file opens ("append" takes the
        # path literally, so ';' / ':' in Windows paths are safe).
        _sid, ext = cue.subtitle_plan()
        try:
            self.player.command("change-list", "sub-files", "clr", "")
            if ext:
                self.player.command("change-list", "sub-files", "append", ext)
        except Exception as exc:  # noqa: BLE001
            log.warning("[%s] subtitle file not attached: %s", self.name, exc)
        self._sub_file, self._ext_sid, self._auto_sid = ext, None, None
        self.sync_params(audio_device=audio_device, crop=crop)
        self.player.command("loadfile", cue.media_path, "replace")

    def sync_params(self, *, audio_device: str | None = None, crop: str = "") -> None:
        """Push live-editable parameters to mpv; only values that changed are sent."""
        cue = self.cue
        if cue is None:
            return
        self._set_cached("speed", f"{cue.speed:.3f}")
        self._set_cached("audio-pitch-correction", "yes" if cue.pitch_correction else "no")
        if self._device_req is None or self._device_req[0] != audio_device:
            # A device that is not connected would leave the cue silent: use the default.
            self._device_req = (audio_device, resolve_audio_device(audio_device, device_names(self.player)))
        self._set_cached("audio-device", self._device_req[1])
        if cue.cue_type.is_visual:
            self._set_cached("video-crop", crop)
            self._sync_subtitles(cue)
        self._sync_audio_tracks(cue)

    def _sync_subtitles(self, cue: Cue) -> None:
        """Subtitle on/off and track selection (live-editable from the inspector)."""
        sid, ext = cue.subtitle_plan()
        if sid == "external":
            if ext != self._sub_file and self._file_started:
                try:  # file changed while playing: add and select it now
                    self.player.command("sub-add", ext, "select")
                except Exception as exc:  # noqa: BLE001
                    log.warning("[%s] could not add subtitles %s: %s", self.name, ext, exc)
                self._sub_file, self._ext_sid = ext, None
            if self._ext_sid is None and self.ready:
                self._ext_sid = self._external_sub_id() or "auto"
            sid = self._ext_sid or "auto"
        elif sid == "auto" and self.ready:  # not probed (older show): first embedded track, if any
            if self._auto_sid is None:
                subs = [t for t in (self.prop("track-list") or []) if t.get("type") == "sub" and not t.get("external")]
                self._auto_sid = str(subs[0].get("id")) if subs else "auto"
            sid = self._auto_sid
        self._set_cached("sid", sid)
        self._set_cached("sub-visibility", "no" if sid == "no" else "yes")

    def _external_sub_id(self) -> str | None:
        tracks = self.prop("track-list") or []
        ext = [t for t in tracks if t.get("type") == "sub" and t.get("external")]
        return str(ext[-1].get("id")) if ext else None

    def _sync_audio_tracks(self, cue: Cue) -> None:
        """Select / mix the cue's embedded audio tracks.

        One audible track -> ``aid`` (its gain folded into the volume); several ->
        an audio-only ``lavfi-complex`` graph (video selection is untouched).
        """
        mode, tracks = cue.audio_plan()
        self.track_gain = tracks[0][1] if mode == "single" else 1.0
        if mode == "mix":
            self._set_cached("lavfi-complex", cue.audio_graph())
            self._applied.pop("aid", None)  # the graph owns the audio tracks now
            return
        self._set_cached("lavfi-complex", "")
        self._set_cached("aid", {"default": "auto", "none": "no"}.get(mode) or str(tracks[0][0]))

    def stop(self) -> None:
        if self.phase is not DeckPhase.IDLE:
            try:
                self.player.command("stop")
            except Exception as exc:  # noqa: BLE001
                log.warning("[%s] stop failed: %s", self.name, exc)
        self.phase = DeckPhase.IDLE
        self.opacity = self.gain = 0.0
        self.opacity_fade = self.gain_fade = None
        self.wipe_anchor = None
        self.outgoing = []
        self.paused = False
        self.hold_start = False
        self.cross_group = False

    def set_paused(self, paused: bool) -> None:
        if not self.active or self.paused == paused:
            return
        self.paused = paused
        self._set("pause", "yes" if paused else "no")
        if paused:
            self.stopwatch.pause()
        else:
            self.stopwatch.resume()

    def apply_volume(self, master: float) -> None:
        if not self.active or self.cue is None:
            return
        self._set_cached("volume", f"{100.0 * self.cue.volume * self.gain * master * self.track_gain:.1f}")

    def seek_media(self, target: float, exact: bool) -> None:
        """Non-blocking seek: the UI thread never waits for the decoder."""
        self._last_pos = None  # a seek is not a loop wrap
        self._settle_until = time.monotonic() + SEEK_SETTLE_S
        self._observed["eof-reached"] = False
        if self._observing:
            self._observed["time-pos"] = target  # optimistic until mpv reports
        args = ("seek", f"{target:.3f}", "absolute+exact" if exact else "absolute+keyframes")
        try:
            if hasattr(self.player, "command_async"):
                self.player.command_async(*args, callback=self._seek_done)
            else:
                self.player.command(*args)
        except Exception as exc:  # noqa: BLE001 - e.g. not seekable yet
            log.debug("[%s] seek failed: %s", self.name, exc)

    def _seek_done(self, error, _result) -> None:  # runs on mpv's event thread
        if error:
            log.debug("[%s] seek failed: %s", self.name, error)

    # ---- timing ----------------------------------------------------------- #
    def track_loops(self) -> None:
        """Count loop wraps (mpv seeks back to the in point at each loop)."""
        if not (self.loop_finite and self.cue is not None):
            return
        if self.settling:
            self._last_pos = None
            return
        pos = self.prop("time-pos")
        if pos is None:
            return
        last = self._last_pos
        self._last_pos = pos
        if last is not None and pos < last - 0.25:
            self.plays_done += 1

    @property
    def settling(self) -> bool:
        return time.monotonic() < self._settle_until

    @property
    def on_last_play(self) -> bool:
        if not self.loop_finite or self.cue is None or self.cue.loop_count is None:
            return True
        return self.plays_done >= self.cue.loop_count - 1

    def times(self) -> tuple[float | None, float | None, float | None, bool]:
        """Wall-clock (elapsed, remaining, duration, eof) of the current play."""
        cue = self.cue
        if cue is None:
            return None, None, None, False
        if cue.cue_type is CueType.IMAGE:
            elapsed = self.stopwatch.elapsed()
            hold = cue.hold_duration if cue.follow_action is not FollowAction.LOOP else 0.0
            if hold > 0:
                return elapsed, max(0.0, hold - elapsed), hold, elapsed >= hold
            return elapsed, None, None, False

        speed = cue.speed or 1.0
        pos = self.prop("time-pos")
        in_pt, end = self.media_range()
        eof = bool(self.prop("eof-reached"))
        total = (end - in_pt) / speed if end is not None else None
        if pos is None:
            return 0.0, total, total, eof
        elapsed = max(0.0, (pos - in_pt) / speed)
        if end is None:
            return elapsed, None, None, eof
        return elapsed, max(0.0, (end - pos) / speed), total, eof


# --------------------------------------------------------------------------- #
# Engine
# --------------------------------------------------------------------------- #
@dataclass
class _Hold:
    cue: Cue
    stopwatch: Stopwatch
    follow: FollowAction
    done: bool = False


class GroupEngine(QObject):
    """One playback group: the A/B deck transition logic of Phase 2, with decks
    borrowed from the shared ``PlayerPool`` only while they hold a file."""

    statusChanged = Signal(object)  # PlaybackStatus
    cueStarted = Signal(str)  # cue id
    cueFinished = Signal(str)  # cue id
    autoContinue = Signal(str)  # cue id whose follow action wants its follow target
    frameDirty = Signal()  # compositor should repaint (transitions in progress)
    errorOccurred = Signal(str)

    MAX_DECKS = 2  # incoming + outgoing during a transition

    def __init__(self, group_id: int, pool: "PlayerPool", env: Callable[[Cue], dict[str, Any]] | None = None,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.group_id = group_id
        self.pool = pool
        self._env = env or (lambda _cue: {})
        self.decks: list[Deck] = []  # decks this group currently owns

        self.master = 1.0
        self._master_fade: Fade | None = None
        self.white = 0.0  # dip-to-white overlay level
        self._white_fade: Fade | None = None
        self._dip_victims: list[Deck] = []
        self._live: Deck | None = None
        self._current: Deck | _Hold | None = None
        self._hold: _Hold | None = None
        self._paused = False
        self._scrubbing = False
        self._hold_cross = False
        self._z = 0
        self._last_status_emit = 0.0

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(ACTIVE_TICK_MS)
        self._timer.timeout.connect(self._tick)

    @property
    def available(self) -> bool:
        return self.pool.available

    @property
    def libmpv_status(self) -> LibmpvStatus:
        return self.pool.libmpv_status

    @property
    def is_active(self) -> bool:
        return any(d.active for d in self.decks) or (self._hold is not None and not self._hold.done)

    @property
    def is_paused(self) -> bool:
        return self._paused

    @property
    def is_animating(self) -> bool:
        return (
            self._master_fade is not None
            or self._white_fade is not None
            or any(d.opacity_fade or d.gain_fade for d in self.decks)
        )

    @property
    def current_cue(self) -> Cue | None:
        cur = self._current
        if isinstance(cur, Deck):
            return cur.cue if cur.active else None
        if isinstance(cur, _Hold):
            return cur.cue
        return None

    def _wake(self) -> None:
        """(Re)start the engine timer at the rate the current state needs."""
        if not self.pool.available:
            return
        playing = any(d.active and not d.paused for d in self.decks) or (
            self._hold is not None and not self._hold.done and not self._paused
        )
        want = ACTIVE_TICK_MS if (playing or self.is_animating or self._loading()) else PAUSED_TICK_MS
        if self._timer.interval() != want:
            self._timer.setInterval(want)
        if not self._timer.isActive():
            self._timer.start()

    def _loading(self) -> bool:
        return any(d.phase is DeckPhase.LOADING for d in self.decks)

    # --------------------------------------------------------------- transport
    def go(self, cue: Cue, next_cue: Cue | None = None, start_fraction: float = 0.0,
           hold_start: bool = False) -> bool:
        """Fire ``cue``. ``next_cue`` is its follow target (used to pre-roll transitions).

        ``hold_start``: load paused and wait for ``release_held()`` (linked multi-group GO).
        """
        if not cue.is_playable:
            return False
        if not self.available:
            self.errorOccurred.emit(
                "Playback is unavailable: libmpv is not installed. " + self.libmpv_status.error
            )
            return False
        if cue.is_media and (not cue.media_path or cue.media_missing):
            self.errorOccurred.emit(f"Media file for '{cue.name}' is missing: {cue.media_path}")
            return False

        # GO always recovers from a PANIC / previous pause.
        self._master_fade = None
        self.master = 1.0
        self._paused = False
        self._finish_hold()

        final = cue.end_action
        if final in (FollowAction.AUTO_CONTINUE, FollowAction.GOTO) and next_cue is None:
            final = FollowAction.STOP
        self._hold_cross = next_cue is not None and next_cue.group != cue.group

        if cue.cue_type is CueType.BLACKOUT:
            t = cue.transition
            for deck in list(self.decks):
                if deck.active:
                    self._retire(deck, t.effective_fade_in, t.type)
            self._start_hold(cue, FollowAction.STOP if final is FollowAction.LOOP else final, start_fraction)
        elif cue.cue_type is CueType.PAUSE:
            for deck in list(self.decks):
                deck.set_paused(True)
            self._start_hold(cue, FollowAction.STOP if final is FollowAction.LOOP else final, start_fraction)
        else:
            self._start_media(cue, final, next_cue, start_fraction, hold_start)
        self.frameDirty.emit()
        self._wake()
        self._emit_status(force=True)
        return True

    def toggle_pause(self) -> None:
        if not self.is_active:
            return
        self._paused = not self._paused
        for deck in self.decks:
            deck.set_paused(self._paused)
        if self._hold is not None:
            (self._hold.stopwatch.pause if self._paused else self._hold.stopwatch.resume)()
        self._wake()
        self._emit_status(force=True)

    @property
    def all_fading(self) -> bool:
        return all(d.phase in (DeckPhase.FADING_OUT, DeckPhase.IDLE) for d in self.decks) and self._hold is None

    def stop(self, soft_only: bool = False) -> None:
        """Take everything out with each cue's Out transition. Press twice for an instant stop."""
        if not self.is_active:
            return
        if self.all_fading:
            if soft_only:
                return

            self.hard_stop()
            return
        self._finish_hold()
        for deck in list(self.decks):
            if deck.phase is DeckPhase.LOADING:
                self._stop_deck(deck)
            elif deck.phase is DeckPhase.LIVE and deck.cue is not None:
                t = deck.cue.transition
                self._retire(deck, t.effective_fade_out, t.out_type)
        self.frameDirty.emit()
        self._wake()
        self._emit_status(force=True)

    def panic(self, fade_seconds: float = 1.0) -> None:
        """Fade program output + audio to black, then stop all. Second press = instant."""
        if self._master_fade is not None or fade_seconds <= 0:
            self.hard_stop()
            return
        if not self.is_active and self.white <= 0:
            return
        self._master_fade = Fade(self.master, 0.0, fade_seconds, on_done=self.hard_stop)
        self._wake()
        self._emit_status(force=True)

    def hard_stop(self) -> None:
        self._master_fade = None
        self._white_fade = None
        self.white = 0.0
        self._dip_victims = []
        self._finish_hold()
        for deck in list(self.decks):
            self._stop_deck(deck)
        self.master = 1.0
        self._paused = False
        self.frameDirty.emit()
        self._emit_status(force=True)

    @property
    def scrubbing(self) -> bool:
        return self._scrubbing

    def set_scrubbing(self, active: bool) -> None:
        """While the operator drags the scrub bar the engine stops polling mpv
        (no status reads, no end-of-cue checks) so seeks never queue behind reads."""
        if active == self._scrubbing:
            return
        self._scrubbing = active
        cur = self._current
        if isinstance(cur, Deck):
            cur._last_pos = None
        if not active:
            self._emit_status(force=True)

    def seek_fraction(self, fraction: float, exact: bool = True) -> bool:
        """Scrub the cue on air to ``fraction`` (0..1) of its trimmed length."""
        fraction = max(0.0, min(1.0, fraction))
        cur = self._current
        if isinstance(cur, Deck) and cur.phase is DeckPhase.LIVE and cur.cue is not None:
            cue = cur.cue
            if cue.cue_type is CueType.IMAGE:
                if cue.hold_duration <= 0:
                    return False
                cur.stopwatch.set_elapsed(fraction * cue.hold_duration)
            else:
                in_pt, end = cur.media_range()
                if end is None:
                    return False
                target = min(in_pt + fraction * (end - in_pt), max(in_pt, end - 0.04))
                cur.seek_media(target, exact)
            cur.end_handled = cur.lead_sent = False
        elif isinstance(cur, _Hold) and cur is self._hold and cur.cue.hold_duration > 0:
            cur.stopwatch.set_elapsed(fraction * cur.cue.hold_duration)
        else:
            return False
        self._wake()
        if not self._scrubbing:
            self._emit_status(force=True)
        return True

    def shutdown(self) -> None:
        self._timer.stop()

    # ----------------------------------------------------------- compositor API
    def draw_layers(self) -> list[Layer]:
        """Visible decks bottom-to-top with their alpha / wipe clip."""
        layers = []
        for deck in sorted(self.decks, key=lambda d: d.z):
            if deck.phase not in (DeckPhase.LIVE, DeckPhase.FADING_OUT) or not deck.visual:
                continue
            base = deck.cue.opacity * self.master
            if deck.wipe_anchor is not None:
                if deck.opacity > 0.001 and base > 0.001:
                    layers.append(Layer(deck, base, (deck.wipe_anchor, deck.opacity)))
            else:
                alpha = deck.opacity * base
                if alpha > 0.001:
                    layers.append(Layer(deck, alpha))
        return layers

    def white_level(self) -> float:
        return self.white * self.master

    @property
    def live_cue(self) -> Cue | None:
        """The newest cue on air in this group (for placement of overlays)."""
        if self._live is not None and self._live.cue is not None and self._live.active:
            return self._live.cue
        on_air = [d for d in self.decks if d.active and d.cue is not None]
        return max(on_air, key=lambda d: d.z).cue if on_air else None

    def has_cue(self, cue_id: str) -> bool:
        if any(d.active and d.cue is not None and d.cue.id == cue_id for d in self.decks):
            return True
        return self._hold is not None and not self._hold.done and self._hold.cue.id == cue_id

    def held_decks(self) -> list[Deck]:
        return [d for d in self.decks if d.hold_start and d.phase is DeckPhase.LOADING]

    def release_held(self, deck: Deck) -> None:
        """Start a deck that was loaded paused for a linked GO (called in sync by the engine)."""
        if deck not in self.decks or not deck.hold_start:
            return
        deck.hold_start = False
        deck._set("pause", "yes" if self._paused else "no")
        if deck.ready and deck.phase is DeckPhase.LOADING:
            self._begin_transition(deck)
        self.frameDirty.emit()
        self._wake()

    def live_stats(self, cue_id: str | None) -> dict[str, Any] | None:
        """Real-time decoder statistics for ``cue_id`` if it is on a deck."""
        for deck in self.decks:
            if deck.active and deck.cue is not None and deck.cue.id == cue_id:
                vp = deck.prop("video-params") or {}
                ap = deck.prop("audio-params") or {}
                return {
                    "deck": deck.name,
                    "hwdec": deck.prop("hwdec-current") or "",
                    "fps": deck.prop("estimated-vf-fps"),
                    "drops": deck.prop("frame-drop-count") or 0,
                    "decoder_drops": deck.prop("decoder-frame-drop-count") or 0,
                    "pixelformat": vp.get("pixelformat") or vp.get("hw-pixelformat"),
                    "colormatrix": vp.get("colormatrix"),
                    "primaries": vp.get("primaries"),
                    "gamma": vp.get("gamma"),
                    "samplerate": ap.get("samplerate"),
                    "channels": ap.get("channel-count"),
                    "speed": deck.cue.speed,
                    "bitrate": deck.prop("video-bitrate"),
                }
        return None

    # ---------------------------------------------------------------- internals
    def _start_media(self, cue: Cue, final: FollowAction, next_cue: Cue | None, start_fraction: float,
                     hold_start: bool = False) -> None:
        # Re-use a deck that is still loading (rapid GO presses) so we never cut to black.
        if self._live is not None and self._live.phase is DeckPhase.LOADING and self._live in self.decks:
            incoming = self._live
            outgoing = incoming.outgoing
            if incoming.cue is not None and incoming.cue is not cue:
                self._mark_finished(incoming.cue)
        else:
            active = [d for d in self.decks if d.active]
            if len(active) >= self.MAX_DECKS:
                # Third GO during a transition: recycle the deck that is not the live one.
                incoming = next((d for d in active if d is not self._live), active[0])
                self._stop_deck(incoming, release=False)
            else:
                incoming = self.pool.acquire(self.group_id)
                if incoming is None:
                    self.errorOccurred.emit("No free video player (all playback layers are busy).")
                    return
                self.decks.append(incoming)
            outgoing = [d for d in self.decks if d is not incoming and d.active]

        self._z += 1
        incoming.z = self._z
        incoming.follow = final
        incoming.loop_finite = (
            cue.cue_type.is_timed and cue.follow_action is FollowAction.LOOP and cue.loop_count is not None
        )
        incoming.lead_time = 0.0
        incoming.cross_group = False
        if final in (FollowAction.AUTO_CONTINUE, FollowAction.GOTO) and next_cue is not None:
            if next_cue.group != cue.group:
                # The follow cue plays in another group: run our own Out transition and
                # hand over as it starts (that group transitions in on its own).
                incoming.cross_group = True
            else:
                # Pre-roll so the follow cue's In transition completes exactly at our out point.
                incoming.lead_time = next_cue.transition.effective_fade_in
        try:
            incoming.load(cue, start_fraction, hold_start=hold_start, **self._env(cue))
        except Exception as exc:  # noqa: BLE001
            log.exception("loadfile failed")
            self.errorOccurred.emit(f"Could not load '{cue.name}': {exc}")
            self._stop_deck(incoming)
            return
        incoming.outgoing = outgoing
        self._safe_state(cue, CueState.LOADING)
        self._live = incoming
        self._current = incoming

    def _begin_transition(self, deck: Deck) -> None:
        cue = deck.cue
        assert cue is not None
        deck.phase = DeckPhase.LIVE
        if deck.pending_seek is not None:
            deck.seek_media(deck.pending_seek, exact=True)
            deck.pending_seek = None
        if self._paused:  # operator paused while loading
            deck.set_paused(True)
        t = cue.transition
        ttype = t.type
        d = t.effective_fade_in
        outgoing = [o for o in deck.outgoing if o.active and o is not deck]
        deck.outgoing = []
        live_out = [o for o in outgoing if o.phase is not DeckPhase.LOADING]
        for o in outgoing:
            if o.phase is DeckPhase.LOADING:
                self._stop_deck(o)

        if d <= 0:
            deck.opacity = deck.gain = 1.0
            for o in live_out:
                self._stop_deck(o)
        elif ttype is TransitionType.FADE and any(o.visual for o in live_out):
            # Fade through black: outgoing fades out, then the incoming fades up.
            half = d / 2
            for o in live_out:
                self._retire(o, half, TransitionType.FADE)
            deck.opacity_fade = Fade(0.0, 1.0, half, delay=half)
            deck.gain_fade = Fade(0.0, 1.0, half, delay=half)
        elif ttype is TransitionType.DIP_WHITE:
            half = d / 2
            deck.opacity = 0.0
            deck.gain_fade = Fade(0.0, 1.0, d)
            for o in live_out:
                o.phase = DeckPhase.FADING_OUT
                self._safe_state(o.cue, CueState.FADING_OUT)
                o.gain_fade = Fade(o.gain, 0.0, half)
            self._dip(half, live_out, reveal=deck)
        elif ttype.is_wipe:
            deck.wipe_anchor = "right" if ttype is TransitionType.WIPE_LEFT else "left"
            deck.opacity_fade = Fade(0.0, 1.0, d, on_done=lambda dk=deck: setattr(dk, "wipe_anchor", None))
            deck.gain_fade = Fade(0.0, 1.0, d)
            for o in live_out:  # incoming wipes over a held picture (or wipes it off, for audio)
                self._retire(o, d, None if deck.visual else ttype)
        else:  # CROSSFADE (and FADE / anything else with nothing visible underneath)
            deck.opacity_fade = Fade(0.0, 1.0, d)
            deck.gain_fade = Fade(0.0, 1.0, d)
            keep_picture = ttype is TransitionType.CROSSFADE and deck.visual
            for o in live_out:
                self._retire(o, d, None if keep_picture else TransitionType.FADE)
        self._safe_state(cue, CueState.PLAYING)
        self.cueStarted.emit(cue.id)

    def _retire(self, deck: Deck, duration: float, style: TransitionType | None) -> None:
        """Take a deck off air with an Out transition, then stop it.

        ``style=None`` keeps the picture solid (it is being covered by an incoming deck).
        """
        if not deck.active:
            return
        if deck.phase is DeckPhase.LOADING or duration <= 0 or style is TransitionType.CUT:
            self._stop_deck(deck)
            return
        deck.phase = DeckPhase.FADING_OUT
        if deck.cue is not None:
            self._safe_state(deck.cue, CueState.FADING_OUT)
        if style is TransitionType.DIP_WHITE:
            deck.gain_fade = Fade(deck.gain, 0.0, duration / 2)
            deck.opacity_fade = None
            self._dip(duration / 2, [deck], reveal=None)
            return
        deck.gain_fade = Fade(deck.gain, 0.0, duration, on_done=lambda d=deck: self._stop_deck(d))
        if style is None:
            deck.opacity_fade = None
        elif style.is_wipe:  # current alpha becomes the visible fraction (1.0 == full frame)
            deck.wipe_anchor = "left" if style is TransitionType.WIPE_LEFT else "right"
            deck.opacity_fade = Fade(deck.opacity, 0.0, duration)
        else:  # FADE / CROSSFADE to black
            if deck.wipe_anchor is not None:  # finish any wipe as an alpha fade
                deck.wipe_anchor = None
            deck.opacity_fade = Fade(deck.opacity, 0.0, duration)

    def _dip(self, half: float, victims: list[Deck], reveal: Deck | None) -> None:
        """White rises over ``half`` s, victims are cut at full white, then white falls."""
        self._dip_victims = [v for v in self._dip_victims if v.active] + list(victims)

        def at_white() -> None:
            for v in self._dip_victims:
                if v is not reveal and v.active:
                    self._stop_deck(v)
            self._dip_victims = []
            if reveal is not None and reveal.active:
                reveal.opacity = 1.0
            self._white_fade = Fade(1.0, 0.0, half)
            self.frameDirty.emit()

        self._white_fade = Fade(self.white, 1.0, half, on_done=at_white)

    def _stop_deck(self, deck: Deck, release: bool = True) -> None:
        was_active = deck.active
        cue = deck.cue
        deck.stop()
        if was_active and cue is not None:
            self._mark_finished(cue)
        if self._live is deck:
            self._live = None
        if release and deck in self.decks:
            # Back to the pool at once: another group may use it, so drop every reference.
            self.decks.remove(deck)
            self._dip_victims = [v for v in self._dip_victims if v is not deck]
            if self._current is deck:
                self._current = None
            for other in self.decks:
                other.outgoing = [o for o in other.outgoing if o is not deck]
            self.pool.release(deck)

    def _mark_finished(self, cue: Cue) -> None:
        if cue.state is not CueState.FINISHED:
            self._safe_state(cue, CueState.FINISHED)
            self.cueFinished.emit(cue.id)

    def _start_hold(self, cue: Cue, follow: FollowAction, start_fraction: float = 0.0) -> None:
        elapsed = start_fraction * cue.hold_duration if cue.hold_duration > 0 else 0.0
        self._hold = _Hold(cue, Stopwatch(elapsed), follow)
        self._safe_state(cue, CueState.PLAYING)
        self._current = self._hold
        self.cueStarted.emit(cue.id)

    def _finish_hold(self) -> None:
        if self._hold is not None:
            hold, self._hold = self._hold, None
            hold.done = True
            self._mark_finished(hold.cue)

    @staticmethod
    def _safe_state(cue: Cue | None, state: CueState) -> None:
        if cue is None:
            return
        if cue.can_transition_to(state):
            cue.transition_to(state)
        else:  # recover rather than crash the show
            cue.reset_state()
            if cue.can_transition_to(state):
                cue.transition_to(state)

    # --------------------------------------------------------------------- tick
    def _tick(self) -> None:
        if not self.pool.available:
            self._timer.stop()
            return
        now = time.monotonic()
        dirty = False

        if self._master_fade is not None:
            self.master = self._master_fade.value(now)
            dirty = True
            if self._master_fade.finished(now):
                done, self._master_fade = self._master_fade.on_done, None
                if done:
                    done()

        if self._white_fade is not None:
            self.white = self._white_fade.value(now)
            dirty = True
            if self._white_fade.finished(now):
                fade, self._white_fade = self._white_fade, None
                if fade.on_done:
                    fade.on_done()

        for deck in list(self.decks):
            if deck.phase is DeckPhase.LOADING:
                if deck.load_failed or now - deck.load_started > LOAD_TIMEOUT_S:
                    name = deck.cue.name if deck.cue else "?"
                    self.errorOccurred.emit(f"Could not play '{name}' (unsupported or unreadable file).")
                    self._stop_deck(deck)
                    continue
                if deck.ready and not deck.hold_start:
                    self._begin_transition(deck)
                    dirty = True

            for attr, fade_attr in (("opacity", "opacity_fade"), ("gain", "gain_fade")):
                fade: Fade | None = getattr(deck, fade_attr)
                if fade is not None:
                    setattr(deck, attr, fade.value(now))
                    dirty = True
                    if fade.finished(now):
                        setattr(deck, fade_attr, None)
                        if fade.on_done:
                            fade.on_done()
            if deck.active:
                deck.apply_volume(self.master)
                if deck.cue is not None:
                    deck.sync_params(**self._env(deck.cue))

            if deck.phase is DeckPhase.LIVE and not deck.paused and not (self._scrubbing and deck is self._current):
                deck.track_loops()
                self._check_follow(deck)

        if self._hold is not None and not self._hold.done and not self._paused:
            hold = self._hold
            duration = hold.cue.hold_duration
            if duration > 0 and hold.stopwatch.elapsed() >= duration:
                if hold.follow in (FollowAction.AUTO_CONTINUE, FollowAction.GOTO):
                    hold.done = True  # finished by the next GO
                    self.autoContinue.emit(hold.cue.id)
                    if self._hold_cross:  # that GO happens in another group
                        self._finish_hold()
                else:
                    self._finish_hold()

        if dirty:
            self.frameDirty.emit()

        if self.is_active or self.is_animating:
            self._wake()
            if not self._scrubbing:
                self._emit_status()
        else:
            self._timer.stop()  # idle: no polling at all
            self._emit_status(force=True)

    def _check_follow(self, deck: Deck) -> None:
        cue = deck.cue
        if cue is None or deck.follow is FollowAction.LOOP:
            return
        _elapsed, remaining, _duration, eof = deck.times()
        if deck.settling:
            eof = False  # an in-flight pre-seek "eof" must not end the cue
        if not (eof or deck.on_last_play):
            return  # more loop iterations to go
        if deck.follow in (FollowAction.AUTO_CONTINUE, FollowAction.GOTO) and not deck.cross_group:
            # A seek still in flight reports a transient position: never pre-roll on it.
            near_end = (remaining is not None and deck.lead_time > 0 and remaining <= deck.lead_time
                        and not deck.settling)
            if not deck.lead_sent and (eof or near_end):
                deck.lead_sent = True
                self.autoContinue.emit(cue.id)
            return
        # STOP: run the Out transition so it ends exactly at the out point, then black.
        out = cue.transition
        fade_out = out.effective_fade_out
        if not deck.end_handled:
            if fade_out > 0 and remaining is not None and remaining <= fade_out and not eof:
                deck.end_handled = True
                self._hand_over(deck)
                self._retire(deck, max(remaining, 0.05), out.out_type)
            elif eof:
                deck.end_handled = True
                self._hand_over(deck)
                self._stop_deck(deck)

    def _hand_over(self, deck: Deck) -> None:
        """Cross-group follow: fire the follow cue as this one starts going out."""
        if deck.cross_group and not deck.lead_sent and deck.cue is not None:
            deck.lead_sent = True
            self.autoContinue.emit(deck.cue.id)

    # ------------------------------------------------------------------ status
    def status(self) -> PlaybackStatus:
        st = PlaybackStatus(paused=self._paused, panic=self._master_fade is not None)
        cur = self._current
        if isinstance(cur, _Hold) and cur is self._hold:
            cue = cur.cue
            el = cur.stopwatch.elapsed()
            dur = cue.hold_duration or None
            st.active = True
            st.cue_id, st.cue_name, st.cue_type = cue.id, cue.name, cue.cue_type
            st.elapsed = min(el, dur) if dur else el
            st.duration = dur
            st.remaining = max(0.0, dur - el) if dur else None
            st.seekable = dur is not None
        elif isinstance(cur, Deck) and cur.active and cur.cue is not None:
            cue = cur.cue
            st.active = True
            st.cue_id, st.cue_name, st.cue_type = cue.id, cue.name, cue.cue_type
            st.loading = cur.phase is DeckPhase.LOADING
            st.looping = cur.follow is FollowAction.LOOP
            st.speed = cue.speed
            if cur.loop_finite and cue.loop_count:
                st.loop_label = f"PLAY {min(cur.plays_done + 1, cue.loop_count)}/{cue.loop_count}"
            elif st.looping and cue.cue_type.is_timed:
                st.loop_label = "LOOP ∞"
            if not st.loading:
                st.elapsed, st.remaining, st.duration, _eof = cur.times()
                st.seekable = cur.phase is DeckPhase.LIVE and st.duration is not None and not math.isinf(st.duration)
        return st

    def _emit_status(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self._last_status_emit >= STATUS_INTERVAL_S:
            self._last_status_emit = now
            self.statusChanged.emit(self.status())


# --------------------------------------------------------------------------- #
# Player pool (lazy allocation)
# --------------------------------------------------------------------------- #
class PlayerPool(QObject):
    """Creates libmpv players only when a group needs one, and frees spares.

    Idle players hold no file and use no CPU, but each costs memory and a render
    context, so the pool keeps exactly ``MIN_TOTAL`` (2, the Phase 2 footprint) or,
    when more are in use, one spare for the next GO. Extra idle players are
    released ``TRIM_DELAY_MS`` after their group stops.
    """

    deckCreated = Signal(object)  # Deck: create its render context
    deckReleasing = Signal(object)  # Deck: free its render context *now* (player follows)

    MIN_TOTAL = 2
    SPARE = 1
    MAX_PLAYERS = GroupEngine.MAX_DECKS * 8 + 1
    TRIM_DELAY_MS = 3000

    def __init__(self, player_factory: Callable[[], Any] | None, status: LibmpvStatus,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._factory = player_factory
        self.libmpv_status = status
        self.decks: list[Deck] = []
        self._serial = 0
        self.created_total = 0
        self.released_total = 0
        self._trim_timer = QTimer(self)
        self._trim_timer.setSingleShot(True)
        self._trim_timer.setInterval(self.TRIM_DELAY_MS)
        self._trim_timer.timeout.connect(self.trim)

    @property
    def available(self) -> bool:
        return self._factory is not None

    @property
    def idle(self) -> list[Deck]:
        return [d for d in self.decks if d.owner is None and not d.active]

    @property
    def in_use(self) -> list[Deck]:
        return [d for d in self.decks if d.owner is not None]

    def _create(self) -> Deck | None:
        if self._factory is None or len(self.decks) >= self.MAX_PLAYERS:
            return None
        self._serial += 1
        deck = Deck(f"D{self._serial}", self._factory())
        self.decks.append(deck)
        self.created_total += 1
        self.deckCreated.emit(deck)
        return deck

    def warm(self, count: int | None = None) -> None:
        """Create the baseline players (startup: the same two Phase 2 always had)."""
        while len(self.decks) < (self.MIN_TOTAL if count is None else count):
            if self._create() is None:
                break

    def acquire(self, group_id: int) -> Deck | None:
        deck = self.idle[0] if self.idle else self._create()
        if deck is None:
            return None
        deck.owner = group_id
        # Top up a spare after this GO returns, so the next GO is instant too.
        QTimer.singleShot(0, self._top_up)
        return deck

    def release(self, deck: Deck) -> None:
        deck.owner = None
        deck.cue = None
        self._trim_timer.start()

    def _top_up(self) -> None:
        while len(self.idle) < self.SPARE and len(self.decks) < self.MAX_PLAYERS:
            if self._create() is None:
                break

    def trim(self) -> None:
        """Release idle players beyond the baseline + one spare."""
        keep = max(self.MIN_TOTAL - len(self.in_use), self.SPARE)
        for deck in self.idle[keep:]:
            self._destroy(deck)

    def _destroy(self, deck: Deck) -> None:
        self.deckReleasing.emit(deck)  # compositor frees the render context first
        self.decks.remove(deck)
        self.released_total += 1
        try:
            deck.player.terminate()
        except Exception:  # noqa: BLE001
            log.debug("terminate failed for %s", deck.name)

    def shutdown(self) -> None:
        self._trim_timer.stop()
        for deck in list(self.decks):
            self._destroy(deck)


# --------------------------------------------------------------------------- #
# Engine facade: up to 8 playback groups
# --------------------------------------------------------------------------- #
LINK_TIMEOUT_S = 2.0  # linked GO waits at most this long for every group to be ready


class PlaybackEngine(QObject):
    """All playback groups behind the Phase 2 single-engine API.

    ``go()`` fires a cue into its own group (other groups keep playing); transport
    calls without a group (pause, stop, panic) act on every group. Status readouts
    follow the *primary* group: the one fired most recently that is still on air.
    """

    statusChanged = Signal(object)  # PlaybackStatus of the primary group
    groupStatusChanged = Signal(int, object)  # group id, PlaybackStatus
    cueStarted = Signal(str)
    cueFinished = Signal(str)
    autoContinue = Signal(str)
    frameDirty = Signal()
    errorOccurred = Signal(str)

    def __init__(self, parent: QObject | None = None, *, player_factory: Callable[[], Any] | None = None,
                 warm: bool = True) -> None:
        super().__init__(parent)
        self.mpv_module: ModuleType | None = None
        if player_factory is None:
            self.mpv_module, status = load_mpv()
            factory = self._create_player if self.mpv_module is not None else None
        else:  # tests: fake players, no libmpv
            status = LibmpvStatus(True, None, "", [])
            factory = player_factory
        self.pool = PlayerPool(factory, status, self)
        if warm and factory is not None:
            try:
                self.pool.warm()
            except Exception as exc:  # noqa: BLE001
                log.exception("Could not create mpv players")
                self.pool.shutdown()
                self.pool = PlayerPool(None, LibmpvStatus(
                    False, status.library_path, f"libmpv failed to initialise: {exc}", status.searched), self)
                self.mpv_module = None
        self.show: Any = None  # cue_model.Show, set by configure()
        self.groups: dict[int, GroupEngine] = {}
        self._order: list[int] = []  # group ids, most recently fired last
        self._link_pending: list[tuple[GroupEngine, Deck]] = []
        self._link_deferred: list[tuple[Cue, Cue | None]] = []
        self._link_started = 0.0
        self._link_timer = QTimer(self)
        self._link_timer.setInterval(5)
        self._link_timer.timeout.connect(self._poll_linked)

    # ------------------------------------------------------------------ setup
    def _create_player(self):
        mpv = self.mpv_module
        return mpv.MPV(
            vo="libmpv",
            hwdec="auto-safe",
            keep_open="yes",
            idle="yes",
            hr_seek="yes",
            audio_display="no",
            input_default_bindings=False,
            input_vo_keyboard=False,
            loglevel="warn",
            log_handler=self._mpv_log,
        )

    @staticmethod
    def _mpv_log(level: str, prefix: str, text: str) -> None:
        msg = f"mpv[{prefix}] {text.rstrip()}"
        if level in ("fatal", "error"):
            log.error(msg)
        elif level == "warn":
            log.warning(msg)
        else:
            log.debug(msg)

    def configure(self, show: Any) -> None:
        """Use ``show``'s groups / outputs / audio routing (call when a show is loaded)."""
        self.show = show

    def _env(self, cue: Cue) -> dict[str, Any]:
        show = self.show
        if show is None:
            return {}
        group = show.group(cue.group)
        return {
            "audio_device": show.audio_device_for(cue),
            "crop": group.crop.mpv_value(cue.media.width, cue.media.height),
        }

    def group(self, group_id: int) -> GroupEngine:
        """The engine for ``group_id`` (created on first use; it owns no players)."""
        engine = self.groups.get(group_id)
        if engine is None:
            engine = GroupEngine(group_id, self.pool, self._env, self)
            engine.statusChanged.connect(lambda st, gid=group_id: self._on_group_status(gid, st))
            for name in ("cueStarted", "cueFinished", "autoContinue", "frameDirty", "errorOccurred"):
                getattr(engine, name).connect(getattr(self, name).emit)
            self.groups[group_id] = engine
        return engine

    # ------------------------------------------------------------- properties
    @property
    def available(self) -> bool:
        return self.pool.available

    @property
    def libmpv_status(self) -> LibmpvStatus:
        return self.pool.libmpv_status

    @property
    def decks(self) -> list[Deck]:
        return self.pool.decks

    def active_groups(self) -> list[GroupEngine]:
        return [g for g in self.groups.values() if g.is_active]

    @property
    def primary(self) -> GroupEngine | None:
        for gid in reversed(self._order):
            g = self.groups.get(gid)
            if g is not None and g.is_active:
                return g
        active = self.active_groups()
        return active[0] if active else None

    @property
    def is_active(self) -> bool:
        return any(g.is_active for g in self.groups.values())

    @property
    def is_paused(self) -> bool:
        active = self.active_groups()
        return bool(active) and all(g.is_paused for g in active)

    @property
    def is_animating(self) -> bool:
        return any(g.is_animating for g in self.groups.values())

    @property
    def current_cue(self) -> Cue | None:
        g = self.primary
        return g.current_cue if g is not None else None

    @property
    def scrubbing(self) -> bool:
        g = self.primary
        return g.scrubbing if g is not None else False

    def is_on_air(self, cue_id: str) -> bool:
        return any(g.has_cue(cue_id) for g in self.groups.values())

    def is_current(self, cue_id: str) -> bool:
        """``cue_id`` is the current cue of some group (follow actions check this)."""
        return any(g.current_cue is not None and g.current_cue.id == cue_id for g in self.groups.values())

    def audio_devices(self) -> list[tuple[str, str]]:
        """(mpv device name, description) of the system's audio outputs.

        Read afresh each time, so a device plugged in after start-up is offered.
        """
        devices: list[tuple[str, str]] = []
        for deck in list(self.pool.decks):
            try:
                raw = deck.player.audio_device_list or []
            except Exception:  # noqa: BLE001
                continue
            devices = [(d.get("name", ""), d.get("description") or d.get("name", "")) for d in raw if d.get("name")]
            break
        return devices

    def group_of_cue(self, cue_id: str) -> int | None:
        for gid, g in self.groups.items():
            if g.has_cue(cue_id):
                return gid
        return None

    # --------------------------------------------------------------- transport
    def go(self, cue: Cue, next_cue: Cue | None = None, start_fraction: float = 0.0) -> bool:
        if not cue.is_playable:
            return False
        ok = self.group(cue.group).go(cue, next_cue, start_fraction)
        if ok:
            self._touch(cue.group)
        return ok

    def go_linked(self, items: list[tuple[Cue, Cue | None, float]]) -> bool:
        """Fire several cues (usually in different groups) so they start together.

        Media cues are loaded paused; once every one has its first frame decoded
        (or after ``LINK_TIMEOUT_S``) they are all started in the same tick.
        """
        items = [it for it in items if it[0].is_playable]
        if len(items) <= 1:
            return bool(items) and self.go(*items[0])
        self._release_linked()  # a previous linked GO still waiting: start it now
        fired = False
        for cue, nxt, start in items:
            if not cue.is_media:
                self._link_deferred.append((cue, nxt))
                continue
            g = self.group(cue.group)
            if g.go(cue, nxt, start, hold_start=True):
                fired = True
                self._touch(cue.group)
                self._link_pending.extend((g, d) for d in g.held_decks() if (g, d) not in self._link_pending)
        if not self._link_pending:
            self._release_linked()
            return fired or bool(items)
        self._link_started = time.monotonic()
        self._link_timer.start()
        return True

    def _poll_linked(self) -> None:
        pending = [(g, d) for g, d in self._link_pending if d in g.decks and d.hold_start]
        self._link_pending = pending
        ready = all(d.ready or d.load_failed for _g, d in pending)
        if ready or time.monotonic() - self._link_started > LINK_TIMEOUT_S:
            self._release_linked()

    def _release_linked(self) -> None:
        self._link_timer.stop()
        pending, self._link_pending = self._link_pending, []
        deferred, self._link_deferred = self._link_deferred, []
        for g, deck in pending:  # same tick: every group starts its In transition together
            g.release_held(deck)
        for cue, nxt in deferred:
            if self.group(cue.group).go(cue, nxt):
                self._touch(cue.group)

    @property
    def link_waiting(self) -> bool:
        return self._link_timer.isActive()

    def _touch(self, group_id: int) -> None:
        if group_id in self._order:
            self._order.remove(group_id)
        self._order.append(group_id)
        self._emit_primary()

    def toggle_pause(self) -> None:
        """Pause every group on air together (or resume them all)."""
        active = self.active_groups()
        if not active:
            return
        pause = not all(g.is_paused for g in active)
        for g in active:
            if g.is_paused != pause:
                g.toggle_pause()

    def stop(self) -> None:
        """Out transitions on every group; when everything is already going out, cut."""
        active = self.active_groups()
        if not active:
            return
        if all(g.all_fading for g in active):
            self.hard_stop()
            return
        for g in active:
            g.stop(soft_only=True)

    def stop_group(self, group_id: int) -> None:
        g = self.groups.get(group_id)
        if g is not None:
            g.stop()

    def panic(self, fade_seconds: float = 1.0) -> None:
        targets = [g for g in self.groups.values() if g.is_active or g.white > 0]
        if any(g._master_fade is not None for g in targets) or fade_seconds <= 0:
            self.hard_stop()
            return
        for g in targets:
            g.panic(fade_seconds)

    def hard_stop(self) -> None:
        self._link_timer.stop()
        self._link_pending, self._link_deferred = [], []
        for g in self.groups.values():
            g.hard_stop()
        self._emit_primary()

    def set_scrubbing(self, active: bool) -> None:
        g = self.primary
        if g is not None:
            g.set_scrubbing(active)
        elif not active:
            for other in self.groups.values():
                other.set_scrubbing(False)

    def seek_fraction(self, fraction: float, exact: bool = True) -> bool:
        g = self.primary
        return g.seek_fraction(fraction, exact) if g is not None else False

    def shutdown(self) -> None:
        self._link_timer.stop()
        for g in self.groups.values():
            g.shutdown()
        self.pool.shutdown()

    # ------------------------------------------------------------------ status
    def status(self) -> PlaybackStatus:
        g = self.primary
        return g.status() if g is not None else PlaybackStatus()

    def group_status(self, group_id: int) -> PlaybackStatus:
        g = self.groups.get(group_id)
        return g.status() if g is not None else PlaybackStatus()

    def _on_group_status(self, group_id: int, st: PlaybackStatus) -> None:
        self.groupStatusChanged.emit(group_id, st)
        primary = self.primary
        if primary is None or primary.group_id == group_id:
            self.statusChanged.emit(st)

    def _emit_primary(self) -> None:
        self.statusChanged.emit(self.status())

    # ----------------------------------------------------------- compositor API
    def frames(self) -> list[Any]:
        """``routing.GroupFrame`` per group with something visible."""
        from cueplayback.core.routing import GroupFrame, LayerSpec  # noqa: PLC0415

        show = self.show
        frames = []
        for gid, g in self.groups.items():
            layers = [LayerSpec(l.deck.name, l.deck.cue, l.alpha, l.clip)
                      for l in g.draw_layers() if l.deck.cue is not None]
            white = g.white_level()
            if not layers and white <= 0.001:
                continue
            group_cfg = show.group(gid) if show is not None else None
            if group_cfg is None:
                from cueplayback.core.cue_model import PlaybackGroup  # noqa: PLC0415
                group_cfg = PlaybackGroup(gid)
            frames.append(GroupFrame(group_cfg, layers, white, g.live_cue))
        return frames

    def draw_layers(self) -> list[Layer]:
        """All visible decks of every group (Phase 2 compatibility)."""
        out: list[Layer] = []
        for g in self.groups.values():
            out.extend(g.draw_layers())
        return out

    def white_level(self) -> float:
        return max((g.white_level() for g in self.groups.values()), default=0.0)

    def render_decks(self) -> list[Deck]:
        return [d for d in self.pool.decks if d.active and d.render_context is not None]

    def live_stats(self, cue_id: str | None) -> dict[str, Any] | None:
        for g in self.groups.values():
            stats = g.live_stats(cue_id)
            if stats is not None:
                stats["group"] = g.group_id
                return stats
        return None
