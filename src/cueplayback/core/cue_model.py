"""Show data model: cues, trims, transitions, follow actions, the cue list, and
(Phase 3) playback groups, outputs, canvas mapping and multi-track audio settings.

This module is deliberately free of Qt and libmpv so it can be unit tested
and reused by the serializer, the UI and the playback engine alike.
"""

from __future__ import annotations

import math
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Iterator

from cueplayback.core.decklink import DeckLinkConfig

MIN_FADE_SECONDS = 0.0
MAX_FADE_SECONDS = 10.0
MIN_SPEED = 0.1
MAX_SPEED = 4.0
MAX_LOOP_COUNT = 9999
MAX_GROUPS = 8  # simultaneous playback groups (layers)
MAX_OUTPUTS = 8
MAX_TRACK_GAIN = 2.0  # +6 dB
MAIN_OUTPUT_ID = "main"
GROUP_COLORS = ("#22c55e", "#3b82f6", "#f59e0b", "#ec4899", "#a855f7", "#14b8a6", "#ef4444", "#eab308")


# --------------------------------------------------------------------------- #
# Enumerations
# --------------------------------------------------------------------------- #
class CueType(str, Enum):
    VIDEO = "video"
    AUDIO = "audio"
    IMAGE = "image"
    BLACKOUT = "blackout"
    PAUSE = "pause"
    SEPARATOR = "separator"  # visual section header, skipped during playback

    @property
    def label(self) -> str:
        return {
            CueType.VIDEO: "Video",
            CueType.AUDIO: "Audio",
            CueType.IMAGE: "Still",
            CueType.BLACKOUT: "Blackout",
            CueType.PAUSE: "Pause",
            CueType.SEPARATOR: "Separator",
        }[self]

    @property
    def is_media(self) -> bool:
        return self in (CueType.VIDEO, CueType.AUDIO, CueType.IMAGE)

    @property
    def is_visual(self) -> bool:
        return self in (CueType.VIDEO, CueType.IMAGE)

    @property
    def is_timed(self) -> bool:
        """Has a media timeline (trim, speed, seek, loop count)."""
        return self in (CueType.VIDEO, CueType.AUDIO)

    @property
    def is_playable(self) -> bool:
        return self is not CueType.SEPARATOR


class FollowAction(str, Enum):
    STOP = "stop"
    AUTO_CONTINUE = "auto_continue"
    LOOP = "loop"
    GOTO = "goto"

    @property
    def label(self) -> str:
        return {
            FollowAction.STOP: "Stop",
            FollowAction.AUTO_CONTINUE: "Auto-Continue",
            FollowAction.LOOP: "Loop",
            FollowAction.GOTO: "Goto Cue",
        }[self]


class TransitionType(str, Enum):
    CUT = "cut"
    CROSSFADE = "crossfade"  # dissolve over the outgoing picture
    FADE = "fade"  # fade through black
    WIPE_LEFT = "wipe_left"
    WIPE_RIGHT = "wipe_right"
    DIP_WHITE = "dip_white"

    @property
    def label(self) -> str:
        return {
            TransitionType.CUT: "Cut",
            TransitionType.CROSSFADE: "Crossfade / Dissolve",
            TransitionType.FADE: "Fade Through Black",
            TransitionType.WIPE_LEFT: "Wipe Left",
            TransitionType.WIPE_RIGHT: "Wipe Right",
            TransitionType.DIP_WHITE: "Dip to White",
        }[self]

    @property
    def short(self) -> str:
        return {
            TransitionType.CUT: "Cut",
            TransitionType.CROSSFADE: "X-fade",
            TransitionType.FADE: "Fade",
            TransitionType.WIPE_LEFT: "Wipe ←",
            TransitionType.WIPE_RIGHT: "Wipe →",
            TransitionType.DIP_WHITE: "Dip White",
        }[self]

    @property
    def is_wipe(self) -> bool:
        return self in (TransitionType.WIPE_LEFT, TransitionType.WIPE_RIGHT)


class GroupMode(str, Enum):
    """How playback groups reach the outputs."""

    COMPOSITE = "composite"  # all groups layered on one output (PIP, overlays, audio beds)
    CANVAS = "canvas"  # groups placed on a large pixel canvas that is sliced across outputs
    MULTI_OUT = "multi_out"  # each group (or cue) goes to its own output

    @property
    def label(self) -> str:
        return {
            GroupMode.COMPOSITE: "Composite",
            GroupMode.CANVAS: "Canvas / Mosaic",
            GroupMode.MULTI_OUT: "Multi-Out",
        }[self]


class BlendMode(str, Enum):
    NORMAL = "normal"
    ADDITIVE = "additive"
    MULTIPLY = "multiply"

    @property
    def label(self) -> str:
        return self.value.capitalize()


class CueState(str, Enum):
    IDLE = "idle"
    LOADING = "loading"
    PLAYING = "playing"
    PAUSED = "paused"
    FADING_OUT = "fading_out"
    FINISHED = "finished"


_ALLOWED_TRANSITIONS: dict[CueState, frozenset[CueState]] = {
    CueState.IDLE: frozenset({CueState.LOADING, CueState.PLAYING}),
    CueState.LOADING: frozenset({CueState.PLAYING, CueState.FINISHED, CueState.IDLE}),
    CueState.PLAYING: frozenset(
        {CueState.PAUSED, CueState.FADING_OUT, CueState.FINISHED, CueState.IDLE}
    ),
    CueState.PAUSED: frozenset(
        {CueState.PLAYING, CueState.FADING_OUT, CueState.FINISHED, CueState.IDLE}
    ),
    CueState.FADING_OUT: frozenset({CueState.FINISHED, CueState.IDLE}),
    CueState.FINISHED: frozenset({CueState.IDLE, CueState.LOADING, CueState.PLAYING}),
}


class InvalidStateTransition(ValueError):
    """Raised when a cue is asked to move to a state it cannot reach."""


# --------------------------------------------------------------------------- #
# File type detection
# --------------------------------------------------------------------------- #
VIDEO_EXTENSIONS = frozenset(
    {".mp4", ".m4v", ".mov", ".mkv", ".avi", ".mxf", ".webm", ".mpg", ".mpeg", ".wmv", ".ts"}
)
IMAGE_EXTENSIONS = frozenset(
    {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".gif", ".webp"}
)
AUDIO_EXTENSIONS = frozenset(
    {".wav", ".mp3", ".aif", ".aiff", ".flac", ".m4a", ".aac", ".ogg", ".opus"}
)
MEDIA_EXTENSIONS = VIDEO_EXTENSIONS | IMAGE_EXTENSIONS | AUDIO_EXTENSIONS


def cue_type_for_path(path: str | Path) -> CueType | None:
    """Return the cue type for a media file based on its extension (None if unsupported)."""
    ext = Path(path).suffix.lower()
    if ext in VIDEO_EXTENSIONS:
        return CueType.VIDEO
    if ext in IMAGE_EXTENSIONS:
        return CueType.IMAGE
    if ext in AUDIO_EXTENSIONS:
        return CueType.AUDIO
    return None


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def _to_float(value: Any, default: float) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _opt_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _opt_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def format_timecode(seconds: float | None, *, signed: bool = False) -> str:
    """Format seconds as ``HH:MM:SS.cc`` (centiseconds). None renders as dashes."""
    if seconds is None or not math.isfinite(seconds):
        return "--:--:--.--"
    sign = "-" if seconds < 0 else ("+" if signed else "")
    total_cs = int(round(abs(seconds) * 100))
    cs = total_cs % 100
    total_s = total_cs // 100
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    return f"{sign}{h:02d}:{m:02d}:{s:02d}.{cs:02d}"


def format_tc_frames(seconds: float | None, fps: float | None = None) -> str:
    """Broadcast-style ``HH:MM:SS:FF`` at the media's nominal frame rate (25 when unknown).

    Fractional NTSC rates use their nominal integer rate (29.97 -> 30, non-drop).
    """
    if seconds is None or not math.isfinite(seconds):
        return "--:--:--:--"
    rate = max(1, int(round(fps))) if fps and fps > 0 else 25
    sign = "-" if seconds < 0 else ""
    total = int(abs(seconds) * rate + 1e-6)
    f = total % rate
    total_s = total // rate
    h, rem = divmod(total_s, 3600)
    m, s = divmod(rem, 60)
    return f"{sign}{h:02d}:{m:02d}:{s:02d}:{f:02d}"


CUE_COLOR_TAGS = ("#ef4444", "#f59e0b", "#eab308", "#22c55e", "#14b8a6", "#3b82f6", "#a855f7", "#ec4899")


def parse_timecode(text: str) -> float:
    """Parse ``SS``, ``MM:SS`` or ``HH:MM:SS`` (each optionally with decimals)."""
    text = text.strip()
    if not text:
        raise ValueError("empty timecode")
    negative = text.startswith("-")
    parts = text.lstrip("+-").split(":")
    if len(parts) > 3:
        raise ValueError(f"invalid timecode: {text!r}")
    total = 0.0
    for part in parts:
        if part == "":
            raise ValueError(f"invalid timecode: {text!r}")
        total = total * 60 + float(part)
    return -total if negative else total


# --------------------------------------------------------------------------- #
# Value objects
# --------------------------------------------------------------------------- #
@dataclass
class AudioTrackInfo:
    """One embedded audio stream. ``index`` is mpv's 1-based audio track id (aid)."""

    index: int
    codec: str | None = None
    channels: int | None = None
    channel_layout: str | None = None
    language: str | None = None
    title: str | None = None

    @property
    def label(self) -> str:
        name = self.title or (self.language.upper() if self.language else "") or f"Track {self.index}"
        bits = [f"{self.index}. {name}"]
        if self.channels:
            bits.append(self.channel_layout or f"{self.channels} ch")
        if self.language and self.title:
            bits.append(self.language)
        return " · ".join(bits)

    def to_dict(self) -> dict[str, Any]:
        return {"index": self.index, "codec": self.codec, "channels": self.channels,
                "channel_layout": self.channel_layout, "language": self.language, "title": self.title}

    @classmethod
    def from_dict(cls, data: Any) -> "AudioTrackInfo | None":
        if not isinstance(data, dict):
            return None
        index = _opt_int(data.get("index"))
        if index is None or index < 1:
            return None

        def _s(key: str) -> str | None:
            v = data.get(key)
            return str(v) if v else None

        return cls(index, _s("codec"), _opt_int(data.get("channels")), _s("channel_layout"),
                   _s("language"), _s("title"))


@dataclass
class SubtitleTrackInfo:
    """One embedded subtitle stream. ``index`` is mpv's 1-based subtitle track id (sid)."""

    index: int
    codec: str | None = None
    language: str | None = None
    title: str | None = None
    forced: bool = False

    @property
    def label(self) -> str:
        name = self.title or (self.language.upper() if self.language else "") or f"Subtitle {self.index}"
        bits = [f"{self.index}. {name}"]
        if self.language and self.title:
            bits.append(self.language)
        if self.codec:
            bits.append(self.codec)
        if self.forced:
            bits.append("forced")
        return " · ".join(bits)

    def to_dict(self) -> dict[str, Any]:
        return {"index": self.index, "codec": self.codec, "language": self.language, "title": self.title,
                "forced": self.forced}

    @classmethod
    def from_dict(cls, data: Any) -> "SubtitleTrackInfo | None":
        if not isinstance(data, dict):
            return None
        index = _opt_int(data.get("index"))
        if index is None or index < 1:
            return None

        def _s(key: str) -> str | None:
            v = data.get(key)
            return str(v) if v else None

        return cls(index, _s("codec"), _s("language"), _s("title"), bool(data.get("forced", False)))


SUBTITLE_EXTENSIONS = frozenset({".srt", ".ass", ".ssa", ".vtt", ".sub"})


@dataclass
class MediaMetadata:
    """Technical metadata extracted from a media file (see utils.media_probe)."""

    duration: float | None = None
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    has_video: bool = False
    has_audio: bool = False
    # Phase 2 additions (absent in Phase 1 files -> defaults)
    pix_fmt: str | None = None
    color_space: str | None = None
    color_primaries: str | None = None
    color_transfer: str | None = None
    color_range: str | None = None
    audio_channels: int | None = None
    channel_layout: str | None = None
    sample_rate: int | None = None
    bit_rate: int | None = None
    # Phase 3: every embedded audio stream, in mpv aid order
    audio_tracks: list[AudioTrackInfo] = field(default_factory=list)
    # Phase 4: embedded subtitle streams, in mpv sid order
    subtitle_tracks: list[SubtitleTrackInfo] = field(default_factory=list)

    @property
    def resolution(self) -> str:
        if self.width and self.height:
            return f"{self.width}x{self.height}"
        return ""

    @property
    def color_description(self) -> str:
        bits = [b for b in (self.color_space, self.color_primaries, self.color_transfer) if b]
        text = " / ".join(dict.fromkeys(bits))
        if self.color_range:
            text = f"{text} ({self.color_range} range)" if text else f"{self.color_range} range"
        return text

    @property
    def audio_description(self) -> str:
        if not self.has_audio:
            return ""
        bits = [self.audio_codec or "audio"]
        if self.audio_channels:
            layout = f" ({self.channel_layout})" if self.channel_layout else ""
            bits.append(f"{self.audio_channels} ch{layout}")
        if self.sample_rate:
            bits.append(f"{self.sample_rate / 1000:g} kHz")
        return " · ".join(bits)

    def summary(self) -> str:
        bits = []
        if self.resolution:
            bits.append(self.resolution)
        if self.fps:
            bits.append(f"{self.fps:.3g} fps")
        if self.video_codec:
            bits.append(self.video_codec)
        if self.audio_codec:
            bits.append(f"audio: {self.audio_codec}")
        return " · ".join(bits) if bits else "—"

    def to_dict(self) -> dict[str, Any]:
        return {
            "duration": self.duration,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "video_codec": self.video_codec,
            "audio_codec": self.audio_codec,
            "has_video": self.has_video,
            "has_audio": self.has_audio,
            "pix_fmt": self.pix_fmt,
            "color_space": self.color_space,
            "color_primaries": self.color_primaries,
            "color_transfer": self.color_transfer,
            "color_range": self.color_range,
            "audio_channels": self.audio_channels,
            "channel_layout": self.channel_layout,
            "sample_rate": self.sample_rate,
            "bit_rate": self.bit_rate,
            "audio_tracks": [t.to_dict() for t in self.audio_tracks],
            "subtitle_tracks": [t.to_dict() for t in self.subtitle_tracks],
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "MediaMetadata":
        data = data or {}

        def _s(key: str) -> str | None:
            v = data.get(key)
            return str(v) if v else None

        return cls(
            duration=_opt_float(data.get("duration")),
            width=_opt_int(data.get("width")),
            height=_opt_int(data.get("height")),
            fps=_opt_float(data.get("fps")),
            video_codec=_s("video_codec"),
            audio_codec=_s("audio_codec"),
            has_video=bool(data.get("has_video", False)),
            has_audio=bool(data.get("has_audio", False)),
            pix_fmt=_s("pix_fmt"),
            color_space=_s("color_space"),
            color_primaries=_s("color_primaries"),
            color_transfer=_s("color_transfer"),
            color_range=_s("color_range"),
            audio_channels=_opt_int(data.get("audio_channels")),
            channel_layout=_s("channel_layout"),
            sample_rate=_opt_int(data.get("sample_rate")),
            bit_rate=_opt_int(data.get("bit_rate")),
            audio_tracks=[t for t in (AudioTrackInfo.from_dict(x) for x in (data.get("audio_tracks") or [])
                                      if isinstance(data.get("audio_tracks"), list)) if t],
            subtitle_tracks=[t for t in (SubtitleTrackInfo.from_dict(x) for x in (data.get("subtitle_tracks") or [])
                                         if isinstance(data.get("subtitle_tracks"), list)) if t],
        )


@dataclass
class Trim:
    """In/Out points in seconds. ``out_point=None`` means "play to the end"."""

    in_point: float = 0.0
    out_point: float | None = None

    def __post_init__(self) -> None:
        self.in_point = max(0.0, _to_float(self.in_point, 0.0))
        out = _opt_float(self.out_point)
        self.out_point = out if out is not None and out > 0 else None
        if self.out_point is not None and self.out_point <= self.in_point:
            raise ValueError(
                f"trim out point ({self.out_point}) must be after in point ({self.in_point})"
            )

    @property
    def is_trimmed(self) -> bool:
        return self.in_point > 0 or self.out_point is not None

    def end_point(self, media_duration: float | None) -> float | None:
        if self.out_point is None:
            return media_duration
        if media_duration is not None:
            return min(self.out_point, media_duration)
        return self.out_point

    def effective_duration(self, media_duration: float | None) -> float | None:
        end = self.end_point(media_duration)
        if end is None:
            return None
        return max(0.0, end - self.in_point)

    def clamped(self, media_duration: float | None) -> "Trim":
        """Return a trim guaranteed to be valid for a file of ``media_duration`` seconds."""
        in_pt = self.in_point
        out_pt = self.out_point
        if media_duration is not None and media_duration > 0:
            in_pt = min(in_pt, max(0.0, media_duration - 0.01))
            if out_pt is not None:
                out_pt = min(out_pt, media_duration)
                if out_pt >= media_duration - 1e-6:
                    out_pt = None
        if out_pt is not None and out_pt <= in_pt:
            out_pt = None
        return Trim(in_pt, out_pt)

    def label(self) -> str:
        if not self.is_trimmed:
            return "Full"
        out = format_timecode(self.out_point) if self.out_point is not None else "End"
        return f"{format_timecode(self.in_point)} → {out}"

    def to_dict(self) -> dict[str, Any]:
        return {"in": self.in_point, "out": self.out_point}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "Trim":
        data = data or {}
        in_pt = _to_float(data.get("in", 0.0), 0.0)
        out_pt = _opt_float(data.get("out"))
        try:
            return cls(in_pt, out_pt)
        except ValueError:
            return cls(in_pt, None)


def _transition_type(value: Any, default: TransitionType) -> TransitionType:
    try:
        return TransitionType(value)
    except ValueError:
        return default


@dataclass
class Transition:
    """Independent In and Out transitions. Durations are clamped to 0.0–10.0 s.

    ``type`` is the In transition (how the cue arrives on air); ``out_type`` is how it
    leaves when it ends or is stopped with nothing following it.
    """

    type: TransitionType = TransitionType.CROSSFADE
    fade_in: float = 0.5
    fade_out: float = 0.5
    out_type: TransitionType = TransitionType.FADE

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ("fade_in", "fade_out"):
            value = round(clamp(_to_float(value, 0.0), MIN_FADE_SECONDS, MAX_FADE_SECONDS), 3)
        elif name in ("type", "out_type"):
            value = TransitionType(value)
        super().__setattr__(name, value)

    @property
    def in_type(self) -> TransitionType:
        return self.type

    @property
    def effective_fade_in(self) -> float:
        return 0.0 if self.type is TransitionType.CUT else self.fade_in

    @property
    def effective_fade_out(self) -> float:
        return 0.0 if self.out_type is TransitionType.CUT else self.fade_out

    def label(self) -> str:
        def part(ttype: TransitionType, seconds: float) -> str:
            if ttype is TransitionType.CUT or seconds <= 0:
                return "Cut"
            return f"{ttype.short} {seconds:.1f}s"

        return f"{part(self.type, self.fade_in)} | {part(self.out_type, self.fade_out)}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": self.type.value,
            "fade_in": self.fade_in,
            "fade_out": self.fade_out,
            "out_type": self.out_type.value,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "Transition":
        data = data or {}
        return cls(
            _transition_type(data.get("type", TransitionType.CROSSFADE.value), TransitionType.CROSSFADE),
            data.get("fade_in", 0.5),
            data.get("fade_out", 0.5),
            # Phase 1 files have no out_type: their fade-out always went to black.
            _transition_type(data.get("out_type", TransitionType.FADE.value), TransitionType.FADE),
        )


@dataclass
class TestCardSettings:
    """Broadcast test card options (stored per show)."""

    __test__ = False  # not a pytest test class

    label: str = "CuePlayback"
    show_grid: bool = True
    show_resolution: bool = True
    sync_bar: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "label": self.label,
            "show_grid": self.show_grid,
            "show_resolution": self.show_resolution,
            "sync_bar": self.sync_bar,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "TestCardSettings":
        data = data or {}
        return cls(
            label=str(data.get("label", "CuePlayback")),
            show_grid=bool(data.get("show_grid", True)),
            show_resolution=bool(data.get("show_resolution", True)),
            sync_bar=bool(data.get("sync_bar", True)),
        )


# --------------------------------------------------------------------------- #
# Cue
# --------------------------------------------------------------------------- #
@dataclass
class AudioTrackSetting:
    """Operator choice for one embedded audio track of a cue."""

    track: int  # mpv aid (1-based)
    enabled: bool = True
    gain: float = 1.0  # 0.0 - 2.0 linear
    muted: bool = False

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "gain":
            value = round(clamp(_to_float(value, 1.0), 0.0, MAX_TRACK_GAIN), 3)
        elif name in ("enabled", "muted"):
            value = bool(value)
        elif name == "track":
            value = max(1, int(_opt_int(value) or 1))
        super().__setattr__(name, value)

    @property
    def audible(self) -> bool:
        return self.enabled and not self.muted and self.gain > 0

    def to_dict(self) -> dict[str, Any]:
        return {"track": self.track, "enabled": self.enabled, "gain": self.gain, "muted": self.muted}

    @classmethod
    def from_dict(cls, data: Any) -> "AudioTrackSetting | None":
        if not isinstance(data, dict) or _opt_int(data.get("track")) is None:
            return None
        return cls(data["track"], data.get("enabled", True), data.get("gain", 1.0), data.get("muted", False))


@dataclass
class NormRect:
    """Rectangle in fractions (0..1) of a frame, top-left origin."""

    x: float = 0.0
    y: float = 0.0
    w: float = 1.0
    h: float = 1.0

    def __setattr__(self, name: str, value: Any) -> None:
        default = 1.0 if name in ("w", "h") else 0.0
        value = _to_float(value, default)
        value = clamp(value, 0.001, 4.0) if name in ("w", "h") else clamp(value, -2.0, 2.0)
        super().__setattr__(name, round(value, 5))

    @property
    def is_full(self) -> bool:
        return (self.x, self.y, self.w, self.h) == (0.0, 0.0, 1.0, 1.0)

    def to_list(self) -> list[float]:
        return [self.x, self.y, self.w, self.h]

    @classmethod
    def from_any(cls, data: Any) -> "NormRect":
        if isinstance(data, (list, tuple)) and len(data) == 4:
            return cls(*data)
        return cls()


@dataclass
class PixelRect:
    """Integer pixel rectangle (canvas coordinates), top-left origin."""

    x: int = 0
    y: int = 0
    w: int = 1920
    h: int = 1080

    def __setattr__(self, name: str, value: Any) -> None:
        v = _opt_int(value)
        if name in ("w", "h"):
            v = max(1, min(32768, v if v is not None else 1))
        else:
            v = max(-32768, min(32768, v if v is not None else 0))
        super().__setattr__(name, v)

    def to_list(self) -> list[int]:
        return [self.x, self.y, self.w, self.h]

    @classmethod
    def from_any(cls, data: Any) -> "PixelRect | None":
        if isinstance(data, (list, tuple)) and len(data) == 4:
            return cls(*data)
        return None


@dataclass
class Crop:
    """Source crop in fractions of the video frame (applied by libmpv's video-crop)."""

    left: float = 0.0
    top: float = 0.0
    right: float = 0.0
    bottom: float = 0.0

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, round(clamp(_to_float(value, 0.0), 0.0, 0.45), 4))

    @property
    def is_none(self) -> bool:
        return not (self.left or self.top or self.right or self.bottom)

    def mpv_value(self, width: int | None, height: int | None) -> str:
        """``WxH+X+Y`` for mpv's ``video-crop`` (empty = no crop)."""
        if self.is_none or not width or not height:
            return ""
        x, y = round(width * self.left), round(height * self.top)
        w = max(2, round(width * (1 - self.left - self.right)))
        h = max(2, round(height * (1 - self.top - self.bottom)))
        return f"{w}x{h}+{x}+{y}"

    def to_list(self) -> list[float]:
        return [self.left, self.top, self.right, self.bottom]

    @classmethod
    def from_any(cls, data: Any) -> "Crop":
        if isinstance(data, (list, tuple)) and len(data) == 4:
            return cls(*data)
        return cls()


def _new_id() -> str:
    return uuid.uuid4().hex


@dataclass
class Cue:
    name: str
    cue_type: CueType
    media_path: str | None = None
    media: MediaMetadata = field(default_factory=MediaMetadata)
    trim: Trim = field(default_factory=Trim)
    transition: Transition = field(default_factory=Transition)
    # Seconds a still/blackout/pause cue lasts before its follow action; 0 = hold until GO.
    hold_duration: float = 0.0
    volume: float = 1.0  # 0.0–1.0
    opacity: float = 1.0  # 0.0–1.0
    follow_action: FollowAction = FollowAction.STOP
    notes: str = ""
    id: str = field(default_factory=_new_id)
    # Phase 2
    speed: float = 1.0  # 0.1–4.0 (10 %–400 %)
    pitch_correction: bool = True
    loop_count: int | None = None  # plays when follow is LOOP; None = infinite
    loop_then: FollowAction = FollowAction.STOP  # after a finite loop count
    goto_target: str | None = None  # cue id for GOTO follow actions
    thumbnail_path: str | None = None  # custom thumbnail image
    # Phase 3
    group: int = 1  # playback group 1..MAX_GROUPS
    output_override: str | None = None  # output id; None = inherit from the group
    link_next: bool = False  # GO also fires the next playable cue, started in sync
    audio_tracks: list[AudioTrackSetting] = field(default_factory=list)  # [] = default track
    audio_device: str | None = None  # mpv audio-device name; None = group / system default
    # Phase 4
    subtitles_enabled: bool = False
    subtitle_track: int | None = None  # embedded sid; None = first / default track
    subtitle_file: str | None = None  # external .srt / .ass (takes precedence over embedded)
    # Phase 5 (console redesign): operator colour tag shown on the cue card
    color_tag: str | None = None
    state: CueState = field(default=CueState.IDLE, compare=False, repr=False)

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ("volume", "opacity"):
            value = clamp(_to_float(value, 1.0), 0.0, 1.0)
        elif name == "hold_duration":
            value = max(0.0, _to_float(value, 0.0))
        elif name == "speed":
            value = round(clamp(_to_float(value, 1.0), MIN_SPEED, MAX_SPEED), 3)
        elif name == "pitch_correction":
            value = bool(value)
        elif name == "loop_count":
            count = _opt_int(value)
            value = int(clamp(count, 1, MAX_LOOP_COUNT)) if count is not None and count >= 1 else None
        elif name == "loop_then":
            value = FollowAction(value)
            if value is FollowAction.LOOP:
                value = FollowAction.STOP
        elif name in ("goto_target", "thumbnail_path", "output_override", "audio_device", "subtitle_file"):
            value = str(value) if value else None
        elif name == "group":
            value = int(clamp(_opt_int(value) or 1, 1, MAX_GROUPS))
        elif name == "color_tag":
            text = str(value).strip() if value else ""
            value = text.lower() if len(text) == 7 and text.startswith("#") and all(
                c in "0123456789abcdefABCDEF" for c in text[1:]) else None
        elif name in ("link_next", "subtitles_enabled"):
            value = bool(value)
        elif name == "subtitle_track":
            track = _opt_int(value)
            value = track if track is not None and track >= 1 else None
        elif name == "audio_tracks":
            value = _normalise_tracks(value)
        elif name == "cue_type":
            value = CueType(value)
        elif name == "follow_action":
            value = FollowAction(value)
        elif name == "state":
            value = CueState(value)
        elif name == "name":
            value = str(value).strip() or "Untitled"
        super().__setattr__(name, value)

    # ---- factories -------------------------------------------------------- #
    @classmethod
    def from_media(cls, path: str | Path, media: MediaMetadata | None = None) -> "Cue":
        path = Path(path)
        ctype = cue_type_for_path(path)
        if ctype is None:
            raise ValueError(f"Unsupported media type: {path.suffix or path.name}")
        cue = cls(name=path.stem, cue_type=ctype, media_path=str(path))
        if media is not None:
            cue.media = media
        if ctype is CueType.AUDIO:
            cue.transition = Transition(TransitionType.FADE, 0.0, 1.0)
        return cue

    @classmethod
    def blackout(cls, fade: float = 1.0, name: str = "Blackout") -> "Cue":
        return cls(
            name=name,
            cue_type=CueType.BLACKOUT,
            transition=Transition(TransitionType.FADE, fade, 0.0),
        )

    @classmethod
    def pause(cls, duration: float = 0.0, name: str = "Pause") -> "Cue":
        cue = cls(
            name=name,
            cue_type=CueType.PAUSE,
            transition=Transition(TransitionType.CUT, 0.0, 0.0),
            hold_duration=duration,
        )
        if duration > 0:
            cue.follow_action = FollowAction.AUTO_CONTINUE
        return cue

    @classmethod
    def separator(cls, name: str = "SECTION") -> "Cue":
        return cls(
            name=name,
            cue_type=CueType.SEPARATOR,
            transition=Transition(TransitionType.CUT, 0.0, 0.0, TransitionType.CUT),
        )

    # ---- derived properties ---------------------------------------------- #
    @property
    def is_media(self) -> bool:
        return self.cue_type.is_media

    @property
    def is_playable(self) -> bool:
        return self.cue_type.is_playable

    @property
    def media_missing(self) -> bool:
        return bool(self.media_path) and not Path(self.media_path).exists()

    @property
    def is_infinite_loop(self) -> bool:
        return self.follow_action is FollowAction.LOOP and self.loop_count is None

    @property
    def end_action(self) -> FollowAction:
        """What happens once the cue (including all finite loops) has finished."""
        if self.follow_action is FollowAction.LOOP:
            return FollowAction.LOOP if self.loop_count is None else self.loop_then
        return self.follow_action

    @property
    def duration(self) -> float | None:
        """Wall-clock duration of one play in seconds (None = indefinite / unknown)."""
        if self.cue_type.is_timed:
            d = self.trim.effective_duration(self.media.duration)
            return None if d is None else d / self.speed
        if self.cue_type is CueType.SEPARATOR:
            return None
        return self.hold_duration if self.hold_duration > 0 else None

    def duration_label(self) -> str:
        if self.cue_type is CueType.SEPARATOR:
            return ""
        d = self.duration
        if d is None:
            return "—" if self.cue_type.is_timed else "∞ Hold"
        return format_timecode(d)

    def trim_label(self) -> str:
        if not self.cue_type.is_timed:
            return "—"
        return self.trim.label()

    def follow_label(self, cues: "CueList | None" = None) -> str:
        fa = self.follow_action
        if fa is FollowAction.LOOP:
            if self.loop_count is None:
                return "Loop ∞"
            then = self.loop_then
            if then is FollowAction.GOTO:
                return f"Loop ×{self.loop_count} → {self._goto_label(cues)}"
            return f"Loop ×{self.loop_count} → {then.label}"
        if fa is FollowAction.GOTO:
            return f"Goto {self._goto_label(cues)}"
        return fa.label

    def _goto_label(self, cues: "CueList | None") -> str:
        if cues is None or not self.goto_target:
            return "?"
        target = cues.get(self.goto_target)
        if target is None:
            return "(missing)"
        number = cues.number_of(target.id)
        return f"#{number} {target.name}" if number else target.name

    # ---- audio ------------------------------------------------------------ #
    def track_setting(self, track: int) -> AudioTrackSetting | None:
        return next((t for t in self.audio_tracks if t.track == track), None)

    def audio_plan(self) -> tuple[str, list[tuple[int, float]]]:
        """How mpv should play this cue's audio.

        Returns ``(mode, [(aid, gain), ...])`` where mode is:
        ``"default"`` (no per-track settings: mpv picks the default track),
        ``"none"`` (every track disabled or muted), ``"single"`` (one audible track:
        selected with ``aid``, gain folded into the volume) or ``"mix"`` (several audible
        tracks mixed by an audio-only lavfi-complex graph; video is unaffected).
        """
        if not self.audio_tracks:
            return "default", []
        audible = [(t.track, t.gain) for t in sorted(self.audio_tracks, key=lambda t: t.track) if t.audible]
        if not audible:
            return "none", []
        return ("single" if len(audible) == 1 else "mix"), audible

    def audio_graph(self) -> str:
        """The lavfi-complex graph for ``audio_plan() == "mix"`` (else empty)."""
        mode, tracks = self.audio_plan()
        if mode != "mix":
            return ""
        chains = [f"[aid{aid}]volume={gain:.3f}[a{aid}]" for aid, gain in tracks]
        inputs = "".join(f"[a{aid}]" for aid, _ in tracks)
        return ";".join(chains) + f";{inputs}amix=inputs={len(tracks)}:normalize=0[ao]"

    def ensure_track_settings(self) -> None:
        """Create one setting per detected track (first enabled) if none exist yet."""
        if self.audio_tracks or len(self.media.audio_tracks) < 1:
            return
        self.audio_tracks = [AudioTrackSetting(t.index, enabled=(i == 0))
                             for i, t in enumerate(self.media.audio_tracks)]

    # ---- subtitles -------------------------------------------------------- #
    def subtitle_plan(self) -> tuple[str, str | None]:
        """``(sid, external_file)`` for libmpv.

        ``sid`` is ``"no"`` (off), ``"auto"`` (default embedded track), a track
        number, or ``"external"`` when ``external_file`` should be loaded and shown.
        """
        if not self.subtitles_enabled or not self.cue_type.is_visual:
            return "no", None
        if self.subtitle_file:
            return "external", self.subtitle_file
        if self.subtitle_track is not None:
            return str(self.subtitle_track), None
        # mpv's "auto" skips tracks without a default / forced flag: pick the first one.
        if self.media.subtitle_tracks:
            return str(self.media.subtitle_tracks[0].index), None
        return "auto", None

    # ---- state machine ---------------------------------------------------- #
    def can_transition_to(self, new_state: CueState) -> bool:
        return new_state is self.state or new_state in _ALLOWED_TRANSITIONS[self.state]

    def transition_to(self, new_state: CueState | str) -> None:
        new_state = CueState(new_state)
        if new_state is self.state:
            return
        if new_state not in _ALLOWED_TRANSITIONS[self.state]:
            raise InvalidStateTransition(
                f"Cue {self.name!r}: cannot go from {self.state.value} to {new_state.value}"
            )
        self.state = new_state

    def reset_state(self) -> None:
        self.state = CueState.IDLE

    # ---- serialization ---------------------------------------------------- #
    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "type": self.cue_type.value,
            "media_path": self.media_path,
            "media": self.media.to_dict(),
            "trim": self.trim.to_dict(),
            "transition": self.transition.to_dict(),
            "hold_duration": self.hold_duration,
            "volume": self.volume,
            "opacity": self.opacity,
            "follow_action": self.follow_action.value,
            "notes": self.notes,
            "speed": self.speed,
            "pitch_correction": self.pitch_correction,
            "loop_count": self.loop_count,
            "loop_then": self.loop_then.value,
            "goto_target": self.goto_target,
            "thumbnail_path": self.thumbnail_path,
            "group": self.group,
            "output_override": self.output_override,
            "link_next": self.link_next,
            "audio_tracks": [t.to_dict() for t in self.audio_tracks],
            "audio_device": self.audio_device,
            "subtitles_enabled": self.subtitles_enabled,
            "subtitle_track": self.subtitle_track,
            "subtitle_file": self.subtitle_file,
            "color_tag": self.color_tag,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Cue":
        if not isinstance(data, dict):
            raise ValueError("cue entry must be an object")
        try:
            ctype = CueType(data["type"])
        except (KeyError, ValueError) as exc:
            raise ValueError(f"cue has invalid type: {data.get('type')!r}") from exc

        def _follow(key: str) -> FollowAction:
            try:
                return FollowAction(data.get(key, FollowAction.STOP.value))
            except ValueError:
                return FollowAction.STOP

        return cls(
            name=data.get("name") or "Untitled",
            cue_type=ctype,
            media_path=data.get("media_path") or None,
            media=MediaMetadata.from_dict(data.get("media")),
            trim=Trim.from_dict(data.get("trim")),
            transition=Transition.from_dict(data.get("transition")),
            hold_duration=data.get("hold_duration", 0.0),
            volume=data.get("volume", 1.0),
            opacity=data.get("opacity", 1.0),
            follow_action=_follow("follow_action"),
            notes=str(data.get("notes", "")),
            id=str(data.get("id") or _new_id()),
            speed=data.get("speed", 1.0),
            pitch_correction=data.get("pitch_correction", True),
            loop_count=data.get("loop_count"),
            loop_then=_follow("loop_then"),
            goto_target=data.get("goto_target"),
            thumbnail_path=data.get("thumbnail_path"),
            group=data.get("group", 1),
            output_override=data.get("output_override"),
            link_next=data.get("link_next", False),
            audio_tracks=data.get("audio_tracks") or [],
            audio_device=data.get("audio_device"),
            subtitles_enabled=data.get("subtitles_enabled", False),
            subtitle_track=data.get("subtitle_track"),
            subtitle_file=data.get("subtitle_file"),
            color_tag=data.get("color_tag"),
        )


def _normalise_tracks(value: Any) -> list[AudioTrackSetting]:
    out: dict[int, AudioTrackSetting] = {}
    for item in value or []:
        setting = item if isinstance(item, AudioTrackSetting) else AudioTrackSetting.from_dict(item)
        if setting is not None:
            out[setting.track] = setting  # one setting per track
    return [out[k] for k in sorted(out)]


# --------------------------------------------------------------------------- #
# Cue list (playlist) with a standby playhead
# --------------------------------------------------------------------------- #
class CueList:
    """Ordered cues plus the *standby* playhead (the cue the next GO will fire).

    The playhead is tracked by cue id so it survives re-ordering, and it never
    rests on a separator: separators are skipped automatically.
    """

    def __init__(self, cues: Iterable[Cue] | None = None) -> None:
        self._cues: list[Cue] = list(cues or [])
        self._standby_id: str | None = None
        self.set_standby(0)

    # ---- container protocol ---------------------------------------------- #
    def __len__(self) -> int:
        return len(self._cues)

    def __iter__(self) -> Iterator[Cue]:
        return iter(self._cues)

    def __getitem__(self, index: int) -> Cue:
        return self._cues[index]

    @property
    def cues(self) -> tuple[Cue, ...]:
        return tuple(self._cues)

    def index_of(self, cue_id: str | None) -> int:
        for i, cue in enumerate(self._cues):
            if cue.id == cue_id:
                return i
        return -1

    def get(self, cue_id: str | None) -> Cue | None:
        i = self.index_of(cue_id)
        return self._cues[i] if i >= 0 else None

    def playable_cues(self) -> list[Cue]:
        return [c for c in self._cues if c.is_playable]

    def number_of(self, cue_id: str | None) -> int | None:
        """1-based number among playable cues (separators are not numbered)."""
        n = 0
        for cue in self._cues:
            if cue.is_playable:
                n += 1
            if cue.id == cue_id:
                return n if cue.is_playable else None
        return None

    def _playable_from(self, index: int, step: int = 1) -> int:
        i = index
        while 0 <= i < len(self._cues):
            if self._cues[i].is_playable:
                return i
            i += step
        return -1

    # ---- standby playhead ------------------------------------------------- #
    @property
    def standby_index(self) -> int:
        return self.index_of(self._standby_id)

    @property
    def standby_cue(self) -> Cue | None:
        return self.get(self._standby_id)

    def set_standby(self, index: int) -> Cue | None:
        """Put the first playable cue at or after ``index`` on standby."""
        j = self._playable_from(index) if 0 <= index < len(self._cues) else -1
        self._standby_id = self._cues[j].id if j >= 0 else None
        return self.standby_cue

    def advance_from(self, cue_id: str) -> Cue | None:
        """After firing ``cue_id``, put the following cue on standby (None at end of list)."""
        i = self.index_of(cue_id)
        return self.set_standby(i + 1 if i >= 0 else -1)

    def next_cue_after(self, cue_id: str | None) -> Cue | None:
        i = self.index_of(cue_id)
        if i < 0:
            return None
        j = self._playable_from(i + 1)
        return self._cues[j] if j >= 0 else None

    def follow_target(self, cue: Cue) -> Cue | None:
        """The cue that ``cue``'s follow action will fire when it ends (None = stop)."""
        action = cue.end_action
        if action is FollowAction.AUTO_CONTINUE:
            return self.next_cue_after(cue.id)
        if action is FollowAction.GOTO:
            target = self.get(cue.goto_target)
            return target if target is not None and target.is_playable else None
        return None

    def step_standby(self, delta: int) -> Cue | None:
        """Move the playhead by ``delta`` playable cues without firing anything (PREV/NEXT)."""
        if not self.playable_cues():
            return None
        i = self.standby_index
        if i < 0:
            i = len(self._cues) if delta < 0 else -1
        step = 1 if delta > 0 else -1
        for _ in range(abs(delta)):
            j = self._playable_from(i + step, step)
            if j < 0:
                break
            i = j
        if not 0 <= i < len(self._cues):  # nothing to move to: stay at the nearest end
            i = self._playable_from(len(self._cues) - 1, -1) if delta < 0 else self._playable_from(0)
        self._standby_id = self._cues[i].id
        return self.standby_cue

    # ---- editing ---------------------------------------------------------- #
    def append(self, cue: Cue) -> int:
        return self.insert(len(self._cues), cue)

    def insert(self, index: int, cue: Cue) -> int:
        if self.index_of(cue.id) >= 0:
            raise ValueError(f"cue {cue.id} already in list")
        had_playable = any(c.is_playable for c in self._cues)
        index = int(clamp(index, 0, len(self._cues)))
        self._cues.insert(index, cue)
        if self._standby_id is None and not had_playable and cue.is_playable:
            self._standby_id = cue.id
        return index

    def remove(self, cue_id: str) -> Cue:
        i = self.index_of(cue_id)
        if i < 0:
            raise KeyError(cue_id)
        cue = self._cues.pop(i)
        if cue_id == self._standby_id:
            self.set_standby(i)
        return cue

    def clear(self) -> None:
        self._cues.clear()
        self._standby_id = None

    def move(self, rows: Iterable[int], to_row: int) -> list[int]:
        """Move the cues at ``rows`` so they sit before ``to_row`` (an index in the
        *current* list; ``len(self)`` means the end). Returns their new indices."""
        rows = sorted({r for r in rows if 0 <= r < len(self._cues)})
        if not rows:
            return []
        to_row = int(clamp(to_row, 0, len(self._cues)))
        moving = [self._cues[r] for r in rows]
        insert_at = to_row - sum(1 for r in rows if r < to_row)
        row_set = set(rows)
        remaining = [c for i, c in enumerate(self._cues) if i not in row_set]
        self._cues = remaining[:insert_at] + moving + remaining[insert_at:]
        return list(range(insert_at, insert_at + len(moving)))

    def reset_states(self) -> None:
        for cue in self._cues:
            cue.reset_state()

    def linked_chain(self, cue: Cue) -> list[Cue]:
        """``cue`` plus every following playable cue it is linked to ("fire with next")."""
        chain = [cue]
        current = cue
        while current.link_next and len(chain) < MAX_GROUPS * 4:
            nxt = self.next_cue_after(current.id)
            if nxt is None or nxt in chain:
                break
            chain.append(nxt)
            current = nxt
        return chain

    def prune_goto_targets(self) -> int:
        """Clear goto targets that point at missing cues. Returns how many were cleared."""
        ids = {c.id for c in self._cues}
        cleared = 0
        for cue in self._cues:
            if cue.goto_target and cue.goto_target not in ids:
                cue.goto_target = None
                cleared += 1
        return cleared


# --------------------------------------------------------------------------- #
# Playback groups, outputs and canvas mapping (Phase 3)
# --------------------------------------------------------------------------- #
@dataclass
class PlaybackGroup:
    """An independent playback layer with its own A/B decks and transitions."""

    id: int = 1
    name: str = ""
    color: str = ""
    opacity: float = 1.0
    blend: BlendMode = BlendMode.NORMAL
    z: int = 0  # stacking order in Composite / Canvas (higher = on top); 0 -> group number
    rect: NormRect = field(default_factory=NormRect)  # Composite: position/scale on the output
    canvas_rect: PixelRect | None = None  # Canvas: placement on the canvas (None = whole canvas)
    crop: Crop = field(default_factory=Crop)  # source crop (all modes)
    output_id: str | None = None  # Multi-Out target (None = main output)
    audio_device: str | None = None  # default audio device for this group's cues

    def __post_init__(self) -> None:
        if not self.name:
            self.name = f"Group {self.id}"
        if not self.color:
            self.color = GROUP_COLORS[(self.id - 1) % len(GROUP_COLORS)]

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "id":
            value = int(clamp(_opt_int(value) or 1, 1, MAX_GROUPS))
        elif name == "opacity":
            value = clamp(_to_float(value, 1.0), 0.0, 1.0)
        elif name == "blend":
            try:
                value = BlendMode(value)
            except ValueError:
                value = BlendMode.NORMAL
        elif name == "z":
            value = int(_opt_int(value) or 0)
        elif name in ("output_id", "audio_device"):
            value = str(value) if value else None
        elif name == "name":
            value = str(value).strip() if value else ""
        elif name == "color":
            if not (value and str(value).startswith("#")):
                gid = self.__dict__.get("id")  # invalid colour: the group's palette colour
                value = GROUP_COLORS[(gid - 1) % len(GROUP_COLORS)] if gid else ""
            value = str(value)
        super().__setattr__(name, value)

    @property
    def stack_order(self) -> int:
        return self.z if self.z else self.id

    @property
    def short(self) -> str:
        return f"G{self.id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "color": self.color, "opacity": self.opacity,
            "blend": self.blend.value, "z": self.z, "rect": self.rect.to_list(),
            "canvas_rect": self.canvas_rect.to_list() if self.canvas_rect else None,
            "crop": self.crop.to_list(), "output_id": self.output_id, "audio_device": self.audio_device,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "PlaybackGroup | None":
        if not isinstance(data, dict) or _opt_int(data.get("id")) is None:
            return None
        return cls(
            id=data["id"], name=data.get("name") or "", color=data.get("color") or "",
            opacity=data.get("opacity", 1.0), blend=data.get("blend", "normal"), z=data.get("z", 0),
            rect=NormRect.from_any(data.get("rect")), canvas_rect=PixelRect.from_any(data.get("canvas_rect")),
            crop=Crop.from_any(data.get("crop")), output_id=data.get("output_id"),
            audio_device=data.get("audio_device"),
        )


@dataclass
class OutputConfig:
    """A logical video output: one borderless window on a display (or windowed)."""

    id: str = MAIN_OUTPUT_ID
    name: str = "Main Output"
    screen_name: str | None = None  # QScreen name; None = windowed test mode
    test_card: bool = False
    decklink: DeckLinkConfig = field(default_factory=DeckLinkConfig)  # Phase 4 SDI playout

    def __setattr__(self, name: str, value: Any) -> None:
        if name in ("id", "name"):
            value = str(value).strip() or ("main" if name == "id" else "Output")
        elif name == "screen_name":
            value = str(value) if value else None
        elif name == "test_card":
            value = bool(value)
        elif name == "decklink" and not isinstance(value, DeckLinkConfig):
            value = DeckLinkConfig.from_dict(value)
        super().__setattr__(name, value)

    def to_dict(self) -> dict[str, Any]:
        d = {"id": self.id, "name": self.name, "screen_name": self.screen_name, "test_card": self.test_card}
        if self.decklink.enabled or self.decklink.device:
            d["decklink"] = self.decklink.to_dict()
        return d

    @classmethod
    def from_dict(cls, data: Any) -> "OutputConfig | None":
        if not isinstance(data, dict) or not data.get("id"):
            return None
        return cls(data["id"], data.get("name") or "Output", data.get("screen_name"), data.get("test_card", False),
                   DeckLinkConfig.from_dict(data.get("decklink")))


@dataclass
class CanvasSlice:
    """The canvas region (pixels) shown full-frame on one output."""

    output_id: str = MAIN_OUTPUT_ID
    rect: PixelRect = field(default_factory=PixelRect)

    def to_dict(self) -> dict[str, Any]:
        return {"output_id": self.output_id, "rect": self.rect.to_list()}

    @classmethod
    def from_dict(cls, data: Any) -> "CanvasSlice | None":
        if not isinstance(data, dict) or not data.get("output_id"):
            return None
        rect = PixelRect.from_any(data.get("rect"))
        return cls(str(data["output_id"]), rect) if rect else None


# --------------------------------------------------------------------------- #
# Show (document)
# --------------------------------------------------------------------------- #
@dataclass
class Show:
    name: str = "Untitled Show"
    cues: CueList = field(default_factory=CueList)
    panic_fade: float = 1.0  # seconds for PANIC / FADE TO BLACK
    output_screen: str | None = None  # main output's display (kept for Phase 1/2 files)
    notes: str = ""
    test_card: TestCardSettings = field(default_factory=TestCardSettings)
    # Phase 3
    instance_name: str = "CuePlayback"
    group_mode: GroupMode = GroupMode.COMPOSITE
    groups: list[PlaybackGroup] = field(default_factory=lambda: [PlaybackGroup(1)])
    outputs: list[OutputConfig] = field(default_factory=lambda: [OutputConfig()])
    canvas_width: int = 3840
    canvas_height: int = 1080
    canvas_slices: list[CanvasSlice] = field(default_factory=list)  # [] = whole canvas -> main output
    composite_output: str | None = None  # Composite target (None = main output)
    # Phase 4: a portable bundle stores files inside its folder as relative paths only
    portable: bool = False

    def __post_init__(self) -> None:
        if self.output_screen and self.main_output.screen_name is None:
            self.main_output.screen_name = self.output_screen
        self.normalise()

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "panic_fade":
            value = clamp(_to_float(value, 1.0), MIN_FADE_SECONDS, MAX_FADE_SECONDS)
        elif name == "group_mode":
            try:
                value = GroupMode(value)
            except ValueError:
                value = GroupMode.COMPOSITE
        elif name in ("canvas_width", "canvas_height"):
            value = max(16, min(32768, _opt_int(value) or 1920))
        elif name == "instance_name":
            value = str(value).strip() or "CuePlayback"
        elif name == "composite_output":
            value = str(value) if value else None
        super().__setattr__(name, value)

    # ---- lookups ---------------------------------------------------------- #
    @property
    def main_output(self) -> OutputConfig:
        return self.outputs[0]

    def output(self, output_id: str | None) -> OutputConfig | None:
        return next((o for o in self.outputs if o.id == output_id), None)

    def group(self, group_id: int) -> PlaybackGroup:
        """The group with ``group_id``; undefined ids fall back to group 1."""
        found = next((g for g in self.groups if g.id == group_id), None)
        return found if found is not None else self.groups[0]

    def has_group(self, group_id: int) -> bool:
        return any(g.id == group_id for g in self.groups)

    def add_group(self) -> PlaybackGroup | None:
        used = {g.id for g in self.groups}
        free = next((i for i in range(1, MAX_GROUPS + 1) if i not in used), None)
        if free is None:
            return None
        g = PlaybackGroup(free)
        self.groups.append(g)
        self.groups.sort(key=lambda x: x.id)
        return g

    def add_output(self, name: str = "") -> OutputConfig | None:
        if len(self.outputs) >= MAX_OUTPUTS:
            return None
        used = {o.id for o in self.outputs}
        n = 2
        while f"out{n}" in used:
            n += 1
        out = OutputConfig(f"out{n}", name or f"Output {n}")
        self.outputs.append(out)
        return out

    def group_output_id(self, group: PlaybackGroup) -> str:
        return group.output_id if self.output(group.output_id) else self.main_output.id

    @property
    def composite_output_id(self) -> str:
        return self.composite_output if self.output(self.composite_output) else self.main_output.id

    def target_output(self, cue: Cue) -> str:
        """Output a cue lands on outside Canvas mode (override > group / composite target)."""
        if self.output(cue.output_override):
            return cue.output_override  # type: ignore[return-value]
        if self.group_mode is GroupMode.MULTI_OUT:
            return self.group_output_id(self.group(cue.group))
        return self.composite_output_id

    def effective_slices(self) -> list[CanvasSlice]:
        valid = [sl for sl in self.canvas_slices if self.output(sl.output_id)]
        if valid:
            return valid
        return [CanvasSlice(self.main_output.id, PixelRect(0, 0, self.canvas_width, self.canvas_height))]

    def audio_device_for(self, cue: Cue) -> str | None:
        return cue.audio_device or self.group(cue.group).audio_device

    @property
    def instance_slug(self) -> str:
        """Stable identifier for network/API use (lowercase, dash separated)."""
        slug = "".join(ch.lower() if ch.isalnum() else "-" for ch in self.instance_name)
        return "-".join(part for part in slug.split("-") if part) or "cueplayback"

    # ---- consistency ------------------------------------------------------ #
    def normalise(self) -> None:
        """Repair references after edits or loading a hand-edited file."""
        if not self.outputs:
            self.outputs = [OutputConfig()]
        seen_out: set[str] = set()
        outs = []
        for o in self.outputs[:MAX_OUTPUTS]:
            if o.id not in seen_out:
                seen_out.add(o.id)
                outs.append(o)
        self.outputs = outs
        groups: dict[int, PlaybackGroup] = {}
        for g in self.groups:
            groups.setdefault(g.id, g)
        if 1 not in groups:
            groups[1] = PlaybackGroup(1)
        self.groups = [groups[k] for k in sorted(groups)][:MAX_GROUPS]
        for g in self.groups:
            if g.output_id and g.output_id not in seen_out:
                g.output_id = None
        if self.composite_output and self.composite_output not in seen_out:
            self.composite_output = None
        self.canvas_slices = [sl for sl in self.canvas_slices if sl.output_id in seen_out]
        valid_groups = {g.id for g in self.groups}
        for cue in self.cues:
            if cue.group not in valid_groups:
                cue.group = 1
            if cue.output_override and cue.output_override not in seen_out:
                cue.output_override = None
        self.output_screen = self.main_output.screen_name

    def remove_output(self, output_id: str) -> bool:
        if output_id == self.main_output.id or self.output(output_id) is None:
            return False
        self.outputs = [o for o in self.outputs if o.id != output_id]
        self.normalise()
        return True

    def remove_group(self, group_id: int) -> bool:
        if group_id == 1 or not self.has_group(group_id):
            return False
        self.groups = [g for g in self.groups if g.id != group_id]
        self.normalise()  # its cues move to group 1
        return True
