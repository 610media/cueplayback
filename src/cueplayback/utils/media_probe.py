"""Media metadata extraction via FFmpeg's ``ffprobe`` (duration, resolution, codecs)."""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any

from cueplayback.core.cue_model import MediaMetadata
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
    if audio:
        meta.audio_codec = audio.get("codec_name")
    return meta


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
