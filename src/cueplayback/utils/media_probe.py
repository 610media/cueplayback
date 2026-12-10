"""Media metadata extraction via FFmpeg's ``ffprobe`` (duration, resolution, codecs)."""

from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

from cueplayback.core.cue_model import AudioTrackInfo, MediaMetadata, SubtitleTrackInfo
from cueplayback.utils.paths import find_executable

log = logging.getLogger(__name__)

PROBE_TIMEOUT_S = 15


class MediaProbeError(RuntimeError):
    pass


@lru_cache(maxsize=1)
def find_ffprobe() -> Path | None:
    return find_executable("ffprobe")


def _parse_rate(rate: Any) -> float | None:
    """Parse ffprobe frame rates such as ``"30000/1001"`` or ``"25"``."""
    if not rate or not isinstance(rate, str):
        return None
    try:
        if "/" in rate:
            num, den = rate.split("/", 1)
            den_f = float(den)
            return round(float(num) / den_f, 3) if den_f else None
        value = float(rate)
        return value if value > 0 else None
    except ValueError:
        return None


def _float_or_none(value: Any) -> float | None:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def parse_ffprobe_json(data: dict[str, Any]) -> MediaMetadata:
    """Turn ``ffprobe -print_format json -show_format -show_streams`` output into metadata."""
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    video = next(
        (
            s
            for s in streams
            if s.get("codec_type") == "video"
            and not (s.get("disposition") or {}).get("attached_pic")
        ),
        None,
    )
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = _float_or_none(fmt.get("duration"))
    if duration is None:
        for s in (video, audio):
            if s and _float_or_none(s.get("duration")):
                duration = _float_or_none(s.get("duration"))
                break

    meta = MediaMetadata(duration=duration, has_video=video is not None, has_audio=audio is not None)
    if video:
        meta.width = int(video["width"]) if video.get("width") else None
        meta.height = int(video["height"]) if video.get("height") else None
        meta.fps = _parse_rate(video.get("avg_frame_rate")) or _parse_rate(video.get("r_frame_rate"))
        meta.video_codec = video.get("codec_name")
        profile = video.get("profile")
        if meta.video_codec == "prores" and profile:
            meta.video_codec = f"prores ({profile})"
        meta.pix_fmt = video.get("pix_fmt") or None
        meta.color_space = _clean(video.get("color_space"))
        meta.color_primaries = _clean(video.get("color_primaries"))
        meta.color_transfer = _clean(video.get("color_transfer"))
        meta.color_range = {"tv": "limited", "pc": "full"}.get(video.get("color_range") or "")
    if audio:
        meta.audio_codec = audio.get("codec_name")
        meta.audio_channels = _int_or_none(audio.get("channels"))
        meta.channel_layout = audio.get("channel_layout") or None
        meta.sample_rate = _int_or_none(audio.get("sample_rate"))
    meta.bit_rate = _int_or_none(fmt.get("bit_rate"))
    # Every audio stream, numbered like mpv's audio track ids (1-based, stream order).
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    meta.audio_tracks = [
        AudioTrackInfo(
            index=i,
            codec=s.get("codec_name"),
            channels=_int_or_none(s.get("channels")),
            channel_layout=s.get("channel_layout") or None,
            language=_clean((s.get("tags") or {}).get("language")) if (s.get("tags") or {}).get("language") != "und" else None,
            title=(s.get("tags") or {}).get("title") or None,
        )
        for i, s in enumerate(audio_streams, start=1)
    ]
    # Subtitle streams, numbered like mpv's subtitle track ids (sid).
    sub_streams = [s for s in streams if s.get("codec_type") == "subtitle"]
    meta.subtitle_tracks = [
        SubtitleTrackInfo(
            index=i,
            codec=s.get("codec_name"),
            language=_clean((s.get("tags") or {}).get("language")) if (s.get("tags") or {}).get("language") != "und" else None,
            title=(s.get("tags") or {}).get("title") or None,
            forced=bool((s.get("disposition") or {}).get("forced")),
        )
        for i, s in enumerate(sub_streams, start=1)
    ]
    return meta


def _clean(value: Any) -> str | None:
    return value if value and value not in ("unknown", "reserved") else None


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value) if value not in (None, "", "N/A") else None
    except (TypeError, ValueError):
        return None


def probe_media(path: str | Path, ffprobe: str | Path | None = None) -> MediaMetadata:
    """Probe ``path`` and return its metadata. Raises MediaProbeError on failure."""
    exe = ffprobe or find_ffprobe()
    if exe is None:
        raise MediaProbeError("ffprobe not found (install FFmpeg or place ffprobe in assets/bin)")
    cmd = [
        str(exe), "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform.startswith("win") else 0
    try:
        proc = subprocess.run(
            cmd, capture_output=True, timeout=PROBE_TIMEOUT_S, check=False,
            creationflags=creationflags,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaProbeError(f"ffprobe failed for {path}: {exc}") from exc
    if proc.returncode != 0:
        msg = proc.stderr.decode("utf-8", "replace").strip()
        raise MediaProbeError(f"ffprobe could not read {path}: {msg}")
    try:
        data = json.loads(proc.stdout.decode("utf-8", "replace") or "{}")
    except json.JSONDecodeError as exc:
        raise MediaProbeError(f"ffprobe returned invalid JSON for {path}") from exc
    return parse_ffprobe_json(data)


def probe_media_safe(path: str | Path) -> MediaMetadata | None:
    try:
        return probe_media(path)
    except MediaProbeError as exc:
        log.warning("%s", exc)
        return None


# --------------------------------------------------------------------------- #
# Thumbnails
# --------------------------------------------------------------------------- #
THUMB_W, THUMB_H = 160, 90


@lru_cache(maxsize=1)
def find_ffmpeg() -> Path | None:
    return find_executable("ffmpeg")


def thumbnail_cache_key(path: str | Path, at_seconds: float) -> str:
    """Stable cache key: changes when the file is replaced or the frame time changes."""
    p = Path(path)
    try:
        st = p.stat()
        stamp = f"{st.st_size}-{int(st.st_mtime)}"
    except OSError:
        stamp = "missing"
    raw = f"{p.resolve()}|{stamp}|{at_seconds:.2f}|{THUMB_W}x{THUMB_H}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def generate_thumbnail(
    path: str | Path, out_path: str | Path, at_seconds: float = 0.0, ffmpeg: str | Path | None = None
) -> Path:
    """Write a letterboxed 160x90 JPEG of ``path`` at ``at_seconds`` using FFmpeg.

    Runs single-threaded at below-normal priority so it never competes with playback.
    """
    exe = ffmpeg or find_ffmpeg()
    if exe is None:
        raise MediaProbeError("ffmpeg not found (needed for video thumbnails)")
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    vf = (
        f"scale={THUMB_W}:{THUMB_H}:force_original_aspect_ratio=decrease,"
        f"pad={THUMB_W}:{THUMB_H}:(ow-iw)/2:(oh-ih)/2:color=black"
    )
    cmd = [str(exe), "-v", "error", "-threads", "1"]
    if at_seconds > 0:
        cmd += ["-ss", f"{at_seconds:.3f}"]
    cmd += ["-i", str(path), "-frames:v", "1", "-vf", vf, "-q:v", "5", "-y", str(out_path)]
    flags = 0
    if sys.platform.startswith("win"):
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=PROBE_TIMEOUT_S, check=False, creationflags=flags)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise MediaProbeError(f"thumbnail failed for {path}: {exc}") from exc
    if proc.returncode != 0 or not out_path.exists():
        msg = proc.stderr.decode("utf-8", "replace").strip()[:300]
        raise MediaProbeError(f"thumbnail failed for {path}: {msg}")
    return out_path
