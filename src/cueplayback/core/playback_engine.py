"""Hardware-accelerated libmpv playback engine with A/B decks.

Two libmpv players ("decks") are rendered off-screen by the output window's
OpenGL compositor (see ``ui.output_window``) and blended according to the
opacities computed here. That gives:

* Crossfades (incoming deck dissolves over the outgoing one),
* Fades through black, fade-in / fade-out per cue,
* Trim in/out (mpv ``start`` / ``end``), seamless file looping (``loop-file``),
* Clean black between non-looping cues (a stopped deck is simply not drawn),
* PANIC / fade-to-black via a master opacity/volume.

Nothing in here touches OpenGL; the engine only drives mpv and timing. All
methods must be called from the Qt GUI thread.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from enum import Enum
from types import ModuleType
from typing import Callable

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

TICK_MS = 15  # engine/fade resolution (~66 Hz)
STATUS_INTERVAL_S = 0.05  # UI readout refresh (~20 Hz)
LOAD_TIMEOUT_S = 15.0
_END_FILE_ERROR = 4  # mpv_end_file_reason MPV_END_FILE_REASON_ERROR


# --------------------------------------------------------------------------- #
# Small timing helpers
# --------------------------------------------------------------------------- #
class Fade:
    """Linear ramp of a value over wall-clock time."""

    __slots__ = ("start", "end", "t0", "duration", "on_done")

    def __init__(
        self, start: float, end: float, duration: float, on_done: Callable[[], None] | None = None
    ) -> None:
        self.start = start
        self.end = end
        self.duration = max(0.0, duration)
        self.t0 = time.monotonic()
        self.on_done = on_done

    def value(self, now: float) -> float:
        if self.duration <= 0:
            return self.end
        p = min(1.0, max(0.0, (now - self.t0) / self.duration))
        return self.start + (self.end - self.start) * p

    def finished(self, now: float) -> bool:
        return self.duration <= 0 or now - self.t0 >= self.duration


class Stopwatch:
    """Pausable elapsed-time counter (stills, blackout and pause cues)."""

    def __init__(self) -> None:
        self._t0 = time.monotonic()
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

    @property
    def progress(self) -> float | None:
        if self.duration and self.elapsed is not None and self.duration > 0:
            return max(0.0, min(1.0, self.elapsed / self.duration))
        return None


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
        self.opacity = 0.0  # visual transition level 0..1
        self.gain = 0.0  # audio transition level 0..1
        self.opacity_fade: Fade | None = None
        self.gain_fade: Fade | None = None
        self.z = 0
        self.follow = FollowAction.STOP
        self.lead_time = 0.0
        self.outgoing: list[Deck] = []
        self.load_started = 0.0
        self.stopwatch = Stopwatch()
        self.end_handled = False
        self.lead_sent = False
        self.paused = False
        self._last_volume: float | None = None
        # Written from the mpv event thread, read on the GUI thread.
        self.ready = False
        self.load_failed = False
        self._file_started = False
        player.register_event_callback(self._on_mpv_event)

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

    def _prop(self, name: str):
        """Read a live mpv *property* (``player[name]`` would read the option instead)."""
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
    def load(self, cue: Cue) -> None:
        self.cue = cue
        self.phase = DeckPhase.LOADING
        self.opacity = 0.0
        self.gain = 0.0
        self.opacity_fade = self.gain_fade = None
        self.end_handled = self.lead_sent = self.paused = False
        self.ready = self.load_failed = self._file_started = False
        self._last_volume = None
        self.load_started = time.monotonic()
        self.stopwatch = Stopwatch()

        is_timed = cue.cue_type in (CueType.VIDEO, CueType.AUDIO)
        trim = cue.trim.clamped(cue.media.duration) if is_timed else Trim()
        self._set("pause", "no")
        self._set("volume", "0")
        self._set("start", f"{trim.in_point:.3f}" if trim.in_point > 0 else "none")
        self._set("end", f"{trim.out_point:.3f}" if trim.out_point else "none")
        self._set("loop-file", "inf" if is_timed and cue.follow_action is FollowAction.LOOP else "no")
        self._set("vid", "auto" if cue.cue_type.is_visual else "no")
        self._set("image-display-duration", "inf")
        self.player.command("loadfile", cue.media_path, "replace")

    def stop(self) -> None:
        if self.phase is not DeckPhase.IDLE:
            try:
                self.player.command("stop")
            except Exception as exc:  # noqa: BLE001
                log.warning("[%s] stop failed: %s", self.name, exc)
        self.phase = DeckPhase.IDLE
        self.opacity = self.gain = 0.0
        self.opacity_fade = self.gain_fade = None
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
        vol = round(100.0 * self.cue.volume * self.gain * master, 1)
        if vol != self._last_volume:
            self._last_volume = vol
            self._set("volume", f"{vol:.1f}")

    # ---- timing ----------------------------------------------------------- #
    def times(self) -> tuple[float | None, float | None, float | None, bool]:
        """Return (elapsed, remaining, duration, eof) for the loaded cue."""
        cue = self.cue
        if cue is None:
            return None, None, None, False
        if cue.cue_type is CueType.IMAGE:
            elapsed = self.stopwatch.elapsed()
            hold = cue.hold_duration if cue.follow_action is not FollowAction.LOOP else 0.0
            if hold > 0:
                return elapsed, max(0.0, hold - elapsed), hold, elapsed >= hold
            return elapsed, None, None, False

        pos = self._prop("time-pos")
        media_dur = self._prop("duration") or cue.media.duration
        if media_dur and not cue.media.duration:  # learn duration when ffprobe was unavailable
            cue.media.duration = float(media_dur)
        trim = cue.trim.clamped(media_dur)
        end = trim.end_point(media_dur)
        eof = bool(self._prop("eof-reached"))
        if pos is None:
            return 0.0, (end - trim.in_point) if end else None, (end - trim.in_point) if end else None, eof
        elapsed = max(0.0, pos - trim.in_point)
        if end is None:
            return elapsed, None, None, eof
        return elapsed, max(0.0, end - pos), max(0.0, end - trim.in_point), eof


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
    autoContinue = Signal(str)  # cue id whose follow action wants the next cue
    frameDirty = Signal()  # compositor should repaint (fades in progress)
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
        self._live: Deck | None = None  # deck holding the most recently fired media cue
        self._current: Deck | _Hold | None = None  # what the readouts follow
        self._hold: _Hold | None = None
        self._paused = False
        self._z = 0
        self._last_status_emit = 0.0

        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(TICK_MS)
        self._timer.timeout.connect(self._tick)
        self._timer.start()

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
    def current_cue(self) -> Cue | None:
        cur = self._current
        if isinstance(cur, Deck):
            return cur.cue if cur.active else None
        if isinstance(cur, _Hold):
            return cur.cue
        return None

    # --------------------------------------------------------------- transport
    def go(self, cue: Cue, next_cue: Cue | None = None) -> bool:
        """Fire ``cue``. ``next_cue`` is used to pre-roll auto-continue crossfades."""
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

        follow = cue.follow_action
        if follow is FollowAction.AUTO_CONTINUE and next_cue is None:
            follow = FollowAction.STOP

        if cue.cue_type is CueType.BLACKOUT:
            for deck in self.decks:
                if deck.active:
                    self._retire(deck, cue.transition.fade_in, fade_visual=True)
            self._start_hold(cue, FollowAction.STOP if follow is FollowAction.LOOP else follow)
        elif cue.cue_type is CueType.PAUSE:
            for deck in self.decks:
                deck.set_paused(True)
            self._start_hold(cue, FollowAction.STOP if follow is FollowAction.LOOP else follow)
        else:
            self._start_media(cue, follow, next_cue)
        self.frameDirty.emit()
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
        self._emit_status(force=True)

    def stop(self) -> None:
        """Fade out everything using each cue's fade-out. Press twice for an instant stop."""
        if not self.is_active:
            return
        if all(d.phase in (DeckPhase.FADING_OUT, DeckPhase.IDLE) for d in self.decks) and self._hold is None:
            self.hard_stop()
            return
        self._finish_hold()
        for deck in self.decks:
            if deck.phase is DeckPhase.LOADING:
                self._stop_deck(deck)
            elif deck.phase is DeckPhase.LIVE:
                fade = deck.cue.transition.fade_out if deck.cue else 0.0
                self._retire(deck, fade, fade_visual=True)
        self.frameDirty.emit()
        self._emit_status(force=True)

    def panic(self, fade_seconds: float = 1.0) -> None:
        """Fade program output + audio to black, then stop all. Second press = instant."""
        if self._master_fade is not None or fade_seconds <= 0:
            self.hard_stop()
            return
        if not self.is_active:
            return
        self._master_fade = Fade(self.master, 0.0, fade_seconds, on_done=self.hard_stop)
        self._emit_status(force=True)

    def hard_stop(self) -> None:
        self._master_fade = None
        self._finish_hold()
        for deck in self.decks:
            self._stop_deck(deck)
        self.master = 1.0
        self._paused = False
        self.frameDirty.emit()
        self._emit_status(force=True)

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
    def draw_layers(self) -> list[tuple[Deck, float]]:
        """Visible decks bottom-to-top with their final alpha."""
        layers = []
        for deck in sorted(self.decks, key=lambda d: d.z):
            if deck.phase in (DeckPhase.LIVE, DeckPhase.FADING_OUT) and deck.visual:
                alpha = deck.opacity * deck.cue.opacity * self.master
                if alpha > 0.001:
                    layers.append((deck, alpha))
        return layers

    def render_decks(self) -> list[Deck]:
        """Decks with a loaded file (mpv must be rendered to keep its video output flowing)."""
        return [d for d in self.decks if d.active and d.render_context is not None]

    def on_render_contexts_recreated(self) -> None:
        """The GL context was rebuilt (e.g. window moved to a new screen mode)."""
        for deck in self.decks:
            if deck.active and deck.visual:
                try:
                    deck.player.command("video-reload")
                except Exception:  # noqa: BLE001
                    pass

    # ---------------------------------------------------------------- internals
    def _start_media(self, cue: Cue, follow: FollowAction, next_cue: Cue | None) -> None:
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
        incoming.follow = follow
        incoming.lead_time = 0.0
        if (
            follow is FollowAction.AUTO_CONTINUE
            and next_cue is not None
            and next_cue.transition.type is TransitionType.CROSSFADE
        ):
            incoming.lead_time = next_cue.transition.effective_fade_in
        try:
            incoming.load(cue)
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
        deck.stopwatch = Stopwatch()
        if self._paused:  # operator paused while loading
            deck.set_paused(True)
        t = cue.transition
        fade = t.effective_fade_in
        outgoing = [d for d in deck.outgoing if d.active and d is not deck]
        deck.outgoing = []

        if fade <= 0:
            deck.opacity = deck.gain = 1.0
            for d in outgoing:
                self._stop_deck(d)
        else:
            deck.opacity_fade = Fade(0.0, 1.0, fade)
            deck.gain_fade = Fade(0.0, 1.0, fade)
            # Crossfade: the outgoing picture stays solid underneath the incoming one
            # (true dissolve, no dip) unless the incoming cue has no picture.
            keep_picture = t.type is TransitionType.CROSSFADE and deck.visual
            for d in outgoing:
                if d.phase is DeckPhase.LOADING:
                    self._stop_deck(d)
                else:
                    self._retire(d, fade, fade_visual=not keep_picture)
        self._safe_state(cue, CueState.PLAYING)
        self.cueStarted.emit(cue.id)

    def _retire(self, deck: Deck, duration: float, *, fade_visual: bool) -> None:
        """Fade a deck's audio (and optionally picture) to zero, then stop it."""
        if not deck.active:
            return
        if deck.phase is DeckPhase.LOADING or duration <= 0:
            self._stop_deck(deck)
            return
        deck.phase = DeckPhase.FADING_OUT
        if deck.cue is not None:
            self._safe_state(deck.cue, CueState.FADING_OUT)
        deck.gain_fade = Fade(deck.gain, 0.0, duration, on_done=lambda d=deck: self._stop_deck(d))
        deck.opacity_fade = Fade(deck.opacity, 0.0, duration) if fade_visual else None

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

    def _start_hold(self, cue: Cue, follow: FollowAction) -> None:
        self._hold = _Hold(cue, Stopwatch(), follow)
        self._safe_state(cue, CueState.PLAYING)
        self._current = self._hold
        self.cueStarted.emit(cue.id)

    def _finish_hold(self) -> None:
        if self._hold is not None:
            hold, self._hold = self._hold, None
            hold.done = True
            self._mark_finished(hold.cue)

    @staticmethod
    def _safe_state(cue: Cue, state: CueState) -> None:
        if cue.can_transition_to(state):
            cue.transition_to(state)
        else:  # recover rather than crash the show
            cue.reset_state()
            if cue.can_transition_to(state):
                cue.transition_to(state)

    # --------------------------------------------------------------------- tick
    def _tick(self) -> None:
        if not self.decks:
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

        for deck in list(self.decks):
            # Loading -> first frame ready
            if deck.phase is DeckPhase.LOADING:
                if deck.load_failed or now - deck.load_started > LOAD_TIMEOUT_S:
                    name = deck.cue.name if deck.cue else "?"
                    self.errorOccurred.emit(f"Could not play '{name}' (unsupported or unreadable file).")
                    self._stop_deck(deck)
                    continue
                if deck.ready:
                    self._begin_transition(deck)
                    dirty = True

            # Fades
            for attr, fade_attr in (("opacity", "opacity_fade"), ("gain", "gain_fade")):
                fade: Fade | None = getattr(deck, fade_attr)
                if fade is not None:
                    setattr(deck, attr, fade.value(now))
                    dirty = True
                    if fade.finished(now):
                        setattr(deck, fade_attr, None)
                        if fade.on_done:
                            fade.on_done()
            deck.apply_volume(self.master)

            # Follow actions for the deck that is live
            if deck.phase is DeckPhase.LIVE and not deck.paused:
                self._check_follow(deck)

        if self._hold is not None and not self._hold.done and not self._paused:
            hold = self._hold
            duration = hold.cue.hold_duration
            if duration > 0 and hold.stopwatch.elapsed() >= duration:
                if hold.follow is FollowAction.AUTO_CONTINUE:
                    hold.done = True  # finished by the next GO
                    self.autoContinue.emit(hold.cue.id)
                else:
                    self._finish_hold()

        if dirty:
            self.frameDirty.emit()
        self._emit_status()

    def _check_follow(self, deck: Deck) -> None:
        cue = deck.cue
        if cue is None:
            return
        _elapsed, remaining, _duration, eof = deck.times()
        follow = deck.follow
        if follow is FollowAction.LOOP:
            return
        if follow is FollowAction.AUTO_CONTINUE:
            near_end = remaining is not None and deck.lead_time > 0 and remaining <= deck.lead_time
            if not deck.lead_sent and (eof or near_end):
                deck.lead_sent = True
                self.autoContinue.emit(cue.id)
            return
        # STOP: fade out so the fade ends exactly at the out point, then black.
        fade_out = cue.transition.fade_out
        if not deck.end_handled:
            if fade_out > 0 and remaining is not None and remaining <= fade_out and not eof:
                deck.end_handled = True
                self._retire(deck, max(remaining, 0.05), fade_visual=True)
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
        elif isinstance(cur, Deck) and cur.active and cur.cue is not None:
            cue = cur.cue
            st.active = True
            st.cue_id, st.cue_name, st.cue_type = cue.id, cue.name, cue.cue_type
            st.loading = cur.phase is DeckPhase.LOADING
            st.looping = cur.follow is FollowAction.LOOP
            if not st.loading:
                st.elapsed, st.remaining, st.duration, _eof = cur.times()
        return st

    def _emit_status(self, force: bool = False) -> None:
        now = time.monotonic()
        if force or now - self._last_status_emit >= STATUS_INTERVAL_S:
            self._last_status_emit = now
            self.statusChanged.emit(self.status())
