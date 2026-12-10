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
        t = now - self.t0 - self.delay
        if t <= 0:
            return self.start
        if self.duration <= 0:
            return self.end
        p = min(1.0, t / self.duration)
        return self.start + (self.end - self.start) * p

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
        self.outgoing: list[Deck] = []
        self.load_started = 0.0
        self.pending_seek: float | None = None
        self.stopwatch = Stopwatch()
        self.end_handled = False
        self.lead_sent = False
        self.paused = False
        self._applied: dict[str, Any] = {}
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

    def load(self, cue: Cue, start_fraction: float = 0.0) -> None:
        self.cue = cue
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
        self._set("pause", "no")
        self._set("volume", "0")
        self._set("start", f"{start:.3f}" if start > 0 else "none")
        self._set("end", f"{trim.out_point:.3f}" if trim.out_point else "none")
        self._set("loop-file", loop)
        self._set("vid", "auto" if cue.cue_type.is_visual else "no")
        self._set("image-display-duration", "inf")
        self.sync_params()
        self.player.command("loadfile", cue.media_path, "replace")

    def sync_params(self) -> None:
        """Push live-editable cue parameters (speed / pitch) to mpv when they change."""
        cue = self.cue
        if cue is None:
            return
        self._set_cached("speed", f"{cue.speed:.3f}")
        self._set_cached("audio-pitch-correction", "yes" if cue.pitch_correction else "no")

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
        self._set_cached("volume", f"{100.0 * self.cue.volume * self.gain * master:.1f}")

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


class PlaybackEngine(QObject):
    statusChanged = Signal(object)  # PlaybackStatus
    cueStarted = Signal(str)  # cue id
    cueFinished = Signal(str)  # cue id
    autoContinue = Signal(str)  # cue id whose follow action wants its follow target
    frameDirty = Signal()  # compositor should repaint (transitions in progress)
    errorOccurred = Signal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.mpv_module: ModuleType | None
        self.mpv_module, self.libmpv_status = load_mpv()
        self.decks: list[Deck] = []
        if self.mpv_module is not None:
            try:
                self.decks = [Deck("A", self._create_player()), Deck("B", self._create_player())]
            except Exception as exc:  # noqa: BLE001
                log.exception("Could not create mpv players")
                for deck in self.decks:
                    deck.player.terminate()
                self.decks = []
                self.mpv_module = None
                self.libmpv_status = LibmpvStatus(
                    False, self.libmpv_status.library_path, f"libmpv failed to initialise: {exc}",
                    self.libmpv_status.searched,
                )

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
        self._z = 0
        self._last_status_emit = 0.0

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(ACTIVE_TICK_MS)
        self._timer.timeout.connect(self._tick)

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

    @property
    def available(self) -> bool:
        return bool(self.decks)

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
        if not self.decks:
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
    def go(self, cue: Cue, next_cue: Cue | None = None, start_fraction: float = 0.0) -> bool:
        """Fire ``cue``. ``next_cue`` is its follow target (used to pre-roll transitions)."""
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

        if cue.cue_type is CueType.BLACKOUT:
            t = cue.transition
            for deck in self.decks:
                if deck.active:
                    self._retire(deck, t.effective_fade_in, t.type)
            self._start_hold(cue, FollowAction.STOP if final is FollowAction.LOOP else final, start_fraction)
        elif cue.cue_type is CueType.PAUSE:
            for deck in self.decks:
                deck.set_paused(True)
            self._start_hold(cue, FollowAction.STOP if final is FollowAction.LOOP else final, start_fraction)
        else:
            self._start_media(cue, final, next_cue, start_fraction)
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

    def stop(self) -> None:
        """Take everything out with each cue's Out transition. Press twice for an instant stop."""
        if not self.is_active:
            return
        if all(d.phase in (DeckPhase.FADING_OUT, DeckPhase.IDLE) for d in self.decks) and self._hold is None:
            self.hard_stop()
            return
        self._finish_hold()
        for deck in self.decks:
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
        for deck in self.decks:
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
        """Terminate the mpv cores. Render contexts must already be freed."""
        self._timer.stop()
        for deck in self.decks:
            try:
                deck.player.terminate()
            except Exception:  # noqa: BLE001
                pass
        self.decks = []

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

    def render_decks(self) -> list[Deck]:
        """Decks with a loaded file (mpv must be rendered to keep its video output flowing)."""
        return [d for d in self.decks if d.active and d.render_context is not None]

    def on_render_contexts_recreated(self) -> None:
        for deck in self.decks:
            if deck.active and deck.visual:
                try:
                    deck.player.command("video-reload")
                except Exception:  # noqa: BLE001
                    pass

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
    def _start_media(self, cue: Cue, final: FollowAction, next_cue: Cue | None, start_fraction: float) -> None:
        # Re-use a deck that is still loading (rapid GO presses) so we never cut to black.
        if self._live is not None and self._live.phase is DeckPhase.LOADING:
            incoming = self._live
            outgoing = incoming.outgoing
            if incoming.cue is not None and incoming.cue is not cue:
                self._mark_finished(incoming.cue)
        else:
            incoming = next((d for d in self.decks if d is not self._live), self.decks[0])
            if incoming.active:
                self._stop_deck(incoming)
            outgoing = [d for d in self.decks if d is not incoming and d.active]

        self._z += 1
        incoming.z = self._z
        incoming.follow = final
        incoming.loop_finite = (
            cue.cue_type.is_timed and cue.follow_action is FollowAction.LOOP and cue.loop_count is not None
        )
        incoming.lead_time = 0.0
        if final in (FollowAction.AUTO_CONTINUE, FollowAction.GOTO) and next_cue is not None:
            # Pre-roll so the follow cue's In transition completes exactly at our out point.
            incoming.lead_time = next_cue.transition.effective_fade_in
        try:
            incoming.load(cue, start_fraction)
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

    def _stop_deck(self, deck: Deck) -> None:
        was_active = deck.active
        cue = deck.cue
        deck.stop()
        if was_active and cue is not None:
            self._mark_finished(cue)
        if self._live is deck:
            self._live = None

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
        if not self.decks:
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
                if deck.ready:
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
                deck.sync_params()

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
        if deck.follow in (FollowAction.AUTO_CONTINUE, FollowAction.GOTO):
            near_end = remaining is not None and deck.lead_time > 0 and remaining <= deck.lead_time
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
                self._retire(deck, max(remaining, 0.05), out.out_type)
            elif eof:
                deck.end_handled = True
                self._stop_deck(deck)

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
                st.loop_label = "LOOP âˆž"
            if not st.loading:
                st.elapsed, st.remaining, st.duration, _eof = cur.times()
                st.seekable = cur.phase is DeckPhase.LIVE and st.duration is not None and not math.isinf(st.duration)
        return st

    def _emit_status(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self._last_status_emit >= STATUS_INTERVAL_S:
            self._last_status_emit = now
            self.statusChanged.emit(self.status())
