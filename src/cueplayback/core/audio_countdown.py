"""Spoken / tone countdown announcements on a dedicated cue / comms audio device.

The announcer is fed the engine's status updates (already 30 Hz while playing),
so it owns no timer. While disabled it owns nothing at all: the dedicated audio
player is created on enable and destroyed on disable.

Announcements play through their *own* libmpv instance with ``audio-device`` set
to the comms output (stage manager / intercom feed), never through PGM decks.

Voice clips are rendered once with the operating system's speech engine
(Windows SAPI via PowerShell ``System.Speech``) into the user data folder; until
they exist, or where no speech engine is available, tones are used instead.
"""

from __future__ import annotations

import logging
import math
import struct
import subprocess
import sys
import threading
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QObject, Signal

from cueplayback.core.audio_devices import device_names, resolve_audio_device
from cueplayback.utils.paths import load_mpv, user_data_dir

log = logging.getLogger(__name__)

DEFAULT_MARKS = (60, 30, 10, 5, 4, 3, 2, 1)
MODE_VOICE = "voice"
MODE_TONE = "tone"
SAMPLE_RATE = 48000
MAX_JUMP_S = 1.5  # a bigger drop in "remaining" is a seek / cue change, not playback

_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight",
          9: "nine", 10: "ten", 15: "fifteen", 20: "twenty", 30: "thirty seconds", 45: "forty five seconds",
          60: "one minute", 90: "ninety seconds", 120: "two minutes", 300: "five minutes"}


def phrase_for(mark: int) -> str:
    """Text spoken for ``mark`` seconds remaining."""
    if mark in _WORDS:
        return _WORDS[mark]
    if mark % 60 == 0:
        return f"{mark // 60} minutes"
    return f"{mark} seconds" if mark > 10 else str(mark)


@dataclass
class CountdownSettings:
    enabled: bool = False
    mode: str = MODE_VOICE
    audio_device: str = ""  # mpv audio-device name; "" = system default (warned in the UI)
    volume: float = 1.0
    marks: tuple[int, ...] = DEFAULT_MARKS
    skip_looping: bool = True  # infinite loops have no meaningful countdown

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "mode": self.mode, "audio_device": self.audio_device,
                "volume": self.volume, "marks": list(self.marks), "skip_looping": self.skip_looping}

    @classmethod
    def from_dict(cls, data: Any) -> "CountdownSettings":
        d = data if isinstance(data, dict) else {}
        marks = []
        for m in d.get("marks") or DEFAULT_MARKS:
            try:
                if 1 <= int(m) <= 3600:
                    marks.append(int(m))
            except (TypeError, ValueError):
                pass
        try:
            volume = max(0.0, min(1.0, float(d.get("volume", 1.0))))
        except (TypeError, ValueError):
            volume = 1.0
        mode = d.get("mode") if d.get("mode") in (MODE_VOICE, MODE_TONE) else MODE_VOICE
        return cls(bool(d.get("enabled", False)), mode, str(d.get("audio_device") or ""), volume,
                   tuple(sorted(set(marks), reverse=True)) or DEFAULT_MARKS, bool(d.get("skip_looping", True)))


@dataclass
class _Track:
    cue_id: str | None = None
    remaining: float | None = None
    fired: set[int] = field(default_factory=set)


class CountdownScheduler:
    """Pure timing logic: which mark (if any) was just crossed. No Qt, no audio."""

    def __init__(self, marks: tuple[int, ...] = DEFAULT_MARKS) -> None:
        self.marks = tuple(sorted(set(marks), reverse=True))
        self._t = _Track()

    def reset(self) -> None:
        self._t = _Track()

    def update(self, cue_id: str | None, remaining: float | None, playing: bool) -> int | None:
        t = self._t
        if cue_id != t.cue_id:  # new cue: arm, but never announce on the first sample
            self._t = _Track(cue_id, remaining)
            return None
        prev, t.remaining = t.remaining, remaining
        if not playing or prev is None or remaining is None:
            return None
        if remaining > prev + 0.25:  # seek backwards / loop restart: re-arm the marks above
            t.fired = {m for m in t.fired if m > remaining}
            return None
        if prev - remaining > MAX_JUMP_S:  # seek forwards: stay silent for skipped marks
            t.fired.update(m for m in self.marks if remaining < m <= prev)
            return None
        crossed = [m for m in self.marks if remaining < m <= prev and m not in t.fired]
        if not crossed:
            return None
        t.fired.update(crossed)
        return min(crossed)


# ----------------------------------------------------------------- clips
def tone_wav(path: Path, mark: int) -> Path:
    """Beeps: short high pip for 5..1, a double pip for bigger marks. 16-bit mono WAV."""
    freq, beeps = (1000.0, 1) if mark <= 5 else (750.0, 2)
    if mark >= 60:
        beeps = 3
    on, off = 0.12, 0.08
    frames = bytearray()
    for b in range(beeps):
        n = int(SAMPLE_RATE * on)
        for i in range(n):
            env = min(1.0, i / 240, (n - i) / 240)  # 5 ms ramps: no clicks
            frames += struct.pack("<h", int(0.5 * 32767 * env * math.sin(2 * math.pi * freq * i / SAMPLE_RATE)))
        if b < beeps - 1:
            frames += b"\x00\x00" * int(SAMPLE_RATE * off)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(bytes(frames))
    return path


_PS_VOICE = r"""
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.Rate = 1
foreach ($line in [IO.File]::ReadAllLines($args[0])) {
  $parts = $line.Split("`t"); $s.SetOutputToWaveFile($parts[0]); $s.Speak($parts[1])
}
$s.Dispose()
"""


def render_voice_clips(folder: Path, marks: tuple[int, ...]) -> bool:
    """Render one WAV per mark with Windows SAPI. Returns False where unavailable."""
    if not sys.platform.startswith("win"):
        return False
    folder.mkdir(parents=True, exist_ok=True)
    todo = [m for m in marks if not (folder / f"voice_{m}.wav").is_file()]
    if not todo:
        return True
    jobs = folder / "jobs.txt"
    jobs.write_text("\n".join(f"{folder / f'voice_{m}.wav'}\t{phrase_for(m)}" for m in todo), encoding="utf-8")
    script = folder / "render.ps1"
    script.write_text(_PS_VOICE, encoding="utf-8")
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-File", str(script), str(jobs)], check=True, timeout=60, capture_output=True,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Speech engine unavailable, using tones: %s", exc)
        return False
    return all((folder / f"voice_{m}.wav").is_file() for m in marks)


class AudioCountdown(QObject):
    """Announces remaining time of the on-air cue on the comms device."""

    announced = Signal(int)  # mark, for the status bar / tests
    voiceReady = Signal(bool)

    def __init__(self, parent: QObject | None = None, *, player_factory: Callable[[], Any] | None = None,
                 clip_dir: Path | None = None) -> None:
        super().__init__(parent)
        self.settings = CountdownSettings()
        self.scheduler = CountdownScheduler(self.settings.marks)
        self._factory = player_factory
        self._player: Any = None
        self.clip_dir = clip_dir or (user_data_dir() / "countdown")
        self._voice_ok = False
        self.voiceReady.connect(self._on_voice_ready)

    # --------------------------------------------------------------- config
    def apply(self, settings: CountdownSettings) -> None:
        old = self.settings
        self.settings = settings
        self.scheduler = CountdownScheduler(settings.marks)
        if not settings.enabled:
            self._close_player()
            return
        for m in settings.marks:
            if not (self.clip_dir / f"tone_{m}.wav").is_file():
                tone_wav(self.clip_dir / f"tone_{m}.wav", m)
        if settings.mode == MODE_VOICE and (not self._voice_ok or old.marks != settings.marks):
            marks = settings.marks
            threading.Thread(target=lambda: self.voiceReady.emit(render_voice_clips(self.clip_dir, marks)),
                             name="countdown-voice", daemon=True).start()
        if self._player is None:
            self._open_player()
        self._configure_player()

    def _on_voice_ready(self, ok: bool) -> None:
        self._voice_ok = ok

    @property
    def active(self) -> bool:
        return self.settings.enabled and self._player is not None

    # --------------------------------------------------------------- player
    def _open_player(self) -> None:
        try:
            if self._factory is not None:
                self._player = self._factory()
            else:
                mpv, status = load_mpv()
                if mpv is None:
                    log.warning("Audio countdown unavailable: %s", status.message)
                    return
                self._player = mpv.MPV(vid="no", video="no", idle="yes", audio_display="no",
                                       input_default_bindings=False, loglevel="warn",
                                       audio_client_name="CuePlayback countdown")
        except Exception as exc:  # noqa: BLE001
            log.warning("Audio countdown player failed: %s", exc)
            self._player = None

    def _configure_player(self) -> None:
        if self._player is None:
            return
        try:
            device = resolve_audio_device(self.settings.audio_device, device_names(self._player))
            self._player.command("set", "audio-device", device)
            self._player.command("set", "volume", str(round(self.settings.volume * 100)))
        except Exception as exc:  # noqa: BLE001
            log.warning("Audio countdown device: %s", exc)

    def _close_player(self) -> None:
        player, self._player = self._player, None
        if player is not None:
            try:
                player.terminate()
            except Exception:  # noqa: BLE001
                pass

    def shutdown(self) -> None:
        self._close_player()

    # --------------------------------------------------------------- feed
    def feed(self, status: Any) -> None:
        """Engine status (PlaybackStatus). Cheap: a few comparisons per call."""
        if self._player is None:
            return
        looping = bool(getattr(status, "looping", False)) and self.settings.skip_looping
        playing = bool(status.active) and not status.paused and not status.loading and not looping
        mark = self.scheduler.update(status.cue_id if status.active else None, status.remaining, playing)
        if mark is not None:
            self.announce(mark)

    def clip_for(self, mark: int) -> Path:
        voice = self.clip_dir / f"voice_{mark}.wav"
        if self.settings.mode == MODE_VOICE and self._voice_ok and voice.is_file():
            return voice
        tone = self.clip_dir / f"tone_{mark}.wav"
        return tone if tone.is_file() else tone_wav(tone, mark)

    def announce(self, mark: int) -> None:
        if self._player is None:
            return
        try:
            self._player.command("loadfile", str(self.clip_for(mark)), "replace")
        except Exception as exc:  # noqa: BLE001
            log.warning("Countdown announcement failed: %s", exc)
            return
        self.announced.emit(mark)
