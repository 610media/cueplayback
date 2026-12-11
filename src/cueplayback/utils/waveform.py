"""Audio waveform peaks for the timeline scrubber.

FFmpeg decodes the first audio stream to low-rate mono 16-bit PCM (single thread,
below-normal priority, no window). The PCM is reduced while it streams to a coarse
envelope (one peak per 10 ms) and then to ``PEAK_BUCKETS`` peak values in 0..1, so
even an hour-long file never sits in memory. Results are cached on disk as one byte
per bucket, keyed by path + size + mtime, next to the thumbnail cache.

An empty peak list means "no audio" (stills, silent clips, missing audio stream):
the scrub bar then shows a plain level bar. That result is cached too, so a silent
file is never decoded twice.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from array import array
from pathlib import Path

from cueplayback.utils.media_probe import MediaProbeError, find_ffmpeg

PEAK_BUCKETS = 400
SAMPLE_RATE = 4000  # Hz: plenty for a silhouette, ~8 kB/s of PCM
ENVELOPE_HZ = 100  # intermediate envelope resolution (one peak per 10 ms)
CACHE_VERSION = 1
WAVEFORM_TIMEOUT_S = 120
SILENCE_FLOOR = 1.0 / 256  # below this the whole file counts as silent


def waveform_cache_key(path: str | Path, buckets: int = PEAK_BUCKETS) -> str:
    """Stable key: changes when the file is replaced (size / mtime) or the format changes."""
    p = Path(path)
    try:
        st = p.stat()
        stamp = f"{st.st_size}-{int(st.st_mtime)}"
    except OSError:
        stamp = "missing"
    try:
        resolved = p.resolve()
    except OSError:
        resolved = p
    raw = f"{resolved}|{stamp}|{buckets}|v{CACHE_VERSION}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def downsample_peaks(values: list[float] | array, buckets: int = PEAK_BUCKETS) -> list[float]:
    """Max-reduce ``values`` to exactly ``buckets`` entries (stretching if there are fewer)."""
    n = len(values)
    if n == 0 or buckets <= 0:
        return []
    out = []
    for b in range(buckets):
        lo = b * n // buckets
        hi = max(lo + 1, (b + 1) * n // buckets)
        out.append(max(values[lo:hi]))
    return out


def normalise(peaks: list[float]) -> list[float]:
    """Scale so the loudest bucket is 1.0; an (almost) silent list becomes []."""
    top = max(peaks, default=0.0)
    if top < SILENCE_FLOOR:
        return []
    return [min(1.0, v / top) for v in peaks]


class EnvelopeBuilder:
    """Streams signed 16-bit mono PCM into a coarse peak envelope (0..1 per block)."""

    def __init__(self, sample_rate: int = SAMPLE_RATE, envelope_hz: int = ENVELOPE_HZ) -> None:
        self.block = max(1, sample_rate // envelope_hz)
        self.envelope: list[float] = []
        self._carry = b""  # odd trailing byte of the last chunk
        self._pending: array | None = None  # samples short of a whole block

    def feed(self, data: bytes) -> None:
        data = self._carry + data
        usable = len(data) - (len(data) % 2)
        self._carry = data[usable:]
        samples = array("h")
        samples.frombytes(data[:usable])
        if sys.byteorder == "big":
            samples.byteswap()  # s16le from ffmpeg
        if self._pending is not None:
            samples = self._pending + samples
            self._pending = None
        whole = len(samples) - (len(samples) % self.block)
        for i in range(0, whole, self.block):
            chunk = samples[i:i + self.block]
            self.envelope.append(max(max(chunk), -min(chunk)) / 32768.0)
        if whole < len(samples):
            self._pending = samples[whole:]

    def finish(self) -> list[float]:
        if self._pending is not None and len(self._pending):
            self.envelope.append(max(max(self._pending), -min(self._pending)) / 32768.0)
            self._pending = None
        return self.envelope


def peaks_from_pcm(pcm: bytes, buckets: int = PEAK_BUCKETS, sample_rate: int = SAMPLE_RATE) -> list[float]:
    """Normalised peaks of a whole s16le mono buffer ([] when silent or empty)."""
    env = EnvelopeBuilder(sample_rate)
    env.feed(pcm)
    return normalise(downsample_peaks(env.finish(), buckets))


def encode_peaks(peaks: list[float]) -> bytes:
    return bytes(int(round(max(0.0, min(1.0, v)) * 255)) for v in peaks)


def decode_peaks(data: bytes) -> list[float]:
    return [b / 255.0 for b in data]


def read_cached(cache_dir: Path, key: str) -> list[float] | None:
    """Cached peaks, [] for a cached "no audio" result, None when not cached."""
    try:
        return decode_peaks((Path(cache_dir) / f"{key}.wfm").read_bytes())
    except OSError:
        return None


def write_cached(cache_dir: Path, key: str, peaks: list[float]) -> None:
    cache_dir = Path(cache_dir)
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        tmp = cache_dir / f"{key}.wfm.tmp"
        tmp.write_bytes(encode_peaks(peaks))
        tmp.replace(cache_dir / f"{key}.wfm")
    except OSError:
        pass  # a read-only cache only costs a re-decode next time


def extract_peaks(path: str | Path, buckets: int = PEAK_BUCKETS, ffmpeg: str | Path | None = None,
                  cancelled=lambda: False) -> list[float]:
    """Decode ``path``'s first audio stream with FFmpeg and return normalised peaks.

    Returns [] for media without audio. Raises MediaProbeError if FFmpeg is missing
    or fails for another reason.
    """
    exe = ffmpeg or find_ffmpeg()
    if exe is None:
        raise MediaProbeError("ffmpeg not found (needed for audio waveforms)")
    cmd = [str(exe), "-v", "error", "-nostdin", "-threads", "1", "-i", str(path),
           "-map", "0:a:0?", "-vn", "-sn", "-dn", "-ac", "1", "-ar", str(SAMPLE_RATE),
           "-f", "s16le", "-acodec", "pcm_s16le", "-"]
    flags = 0
    if sys.platform.startswith("win"):
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                                creationflags=flags)
    except OSError as exc:
        raise MediaProbeError(f"waveform failed for {path}: {exc}") from exc
    env = EnvelopeBuilder(SAMPLE_RATE)
    try:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(64 * 1024)
            if not chunk:
                break
            env.feed(chunk)
            if cancelled():
                proc.kill()
                raise MediaProbeError("waveform cancelled")
        try:
            _out, err = proc.communicate(timeout=WAVEFORM_TIMEOUT_S)
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            raise MediaProbeError(f"waveform timed out for {path}") from exc
    finally:
        if proc.poll() is None:
            proc.kill()
    envelope = env.finish()
    if proc.returncode != 0 and not envelope:
        msg = (err or b"").decode("utf-8", "replace").strip()[:300]
        if "matches no streams" in msg or "does not contain any stream" in msg or "Output file is empty" in msg \
                or "Output file #0 does not contain any stream" in msg:
            return []
        raise MediaProbeError(f"waveform failed for {path}: {msg}")
    return normalise(downsample_peaks(envelope, buckets))


def peaks_for(path: str | Path, cache_dir: Path, buckets: int = PEAK_BUCKETS, cancelled=lambda: False) -> list[float]:
    """Cached peaks for ``path``, decoding (and caching) them on a miss."""
    key = waveform_cache_key(path, buckets)
    cached = read_cached(cache_dir, key)
    if cached is not None:
        return cached
    peaks = extract_peaks(path, buckets, cancelled=cancelled)
    write_cached(cache_dir, key, peaks)
    return peaks
