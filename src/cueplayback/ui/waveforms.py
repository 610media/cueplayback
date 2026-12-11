"""Background waveform peaks for the timeline scrubber (one low-priority worker thread).

``WaveformManager.peaks(cue)`` never blocks: it returns the cached peaks, ``[]`` for
media without audio (the scrubber then shows a level bar) or ``None`` while the
peaks are being computed, and emits ``peaksReady(media_path)`` once they land.
Peaks are only requested for the cue actually shown in the scrubber, so loading a
50-cue folder decodes nothing up front.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QThread, QThreadPool, Signal

from cueplayback.core.cue_model import Cue, CueType
from cueplayback.utils.media_probe import MediaProbeError, find_ffmpeg
from cueplayback.utils.paths import user_data_dir
from cueplayback.utils.waveform import PEAK_BUCKETS, peaks_for, read_cached, waveform_cache_key

log = logging.getLogger(__name__)


class _Signals(QObject):
    done = Signal(str, str, object)  # media path, cache key, list[float] | None


class _Task(QRunnable):
    def __init__(self, path: str, key: str, cache: Path, signals: _Signals, stop: threading.Event) -> None:
        super().__init__()
        self.path, self.key, self.cache, self.signals, self.stop = path, key, cache, signals, stop

    def run(self) -> None:
        peaks: list[float] | None = None
        if not self.stop.is_set():
            try:
                peaks = peaks_for(self.path, self.cache, PEAK_BUCKETS, cancelled=self.stop.is_set)
            except MediaProbeError as exc:
                log.debug("%s", exc)
            except Exception:  # noqa: BLE001 - never let a worker crash the app
                log.exception("waveform worker failed")
        try:
            self.signals.done.emit(self.path, self.key, peaks)
        except RuntimeError:
            pass  # manager already destroyed (app shutting down)


def wants_waveform(cue: Cue | None) -> bool:
    """Only timed media with (possibly) an audio stream gets a waveform."""
    if cue is None or not cue.media_path or cue.media_missing:
        return False
    if cue.cue_type not in (CueType.VIDEO, CueType.AUDIO):
        return False
    m = cue.media
    # Probed files without an audio stream are known to be silent; unprobed ones are tried.
    return m.has_audio or not (m.has_video or m.duration)


class WaveformManager(QObject):
    peaksReady = Signal(str)  # media path

    def __init__(self, parent: QObject | None = None, cache_dir: Path | None = None) -> None:
        super().__init__(parent)
        self.cache_dir = Path(cache_dir) if cache_dir is not None else user_data_dir() / "waveforms"
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(1)  # one decode at a time, never competes with playback
        if hasattr(self._pool, "setThreadPriority"):
            self._pool.setThreadPriority(QThread.Priority.LowestPriority)
        self._signals = _Signals(self)
        self._signals.done.connect(self._on_done)
        self._stop = threading.Event()
        self._cache: dict[str, tuple[str, list[float]]] = {}  # path -> (key, peaks)
        self._pending: set[str] = set()  # cache keys being computed
        self._failed: set[str] = set()  # keys that failed: not retried this session
        self.available = find_ffmpeg() is not None

    def peaks(self, cue: Cue | None, start: bool = True) -> list[float] | None:
        """Peaks for ``cue``; with ``start=False`` only cached results, no new decode."""
        if not wants_waveform(cue):
            return []
        path = cue.media_path
        key = waveform_cache_key(path)
        entry = self._cache.get(path)
        if entry is not None and entry[0] == key:
            return entry[1]
        if key in self._failed or not self.available:
            return []
        cached = read_cached(self.cache_dir, key)  # tiny file: 400 bytes
        if cached is not None:
            self._cache[path] = (key, cached)
            return cached
        if start and key not in self._pending:
            self._pending.add(key)
            self._pool.start(_Task(path, key, self.cache_dir, self._signals, self._stop))
        return None

    def _on_done(self, path: str, key: str, peaks: list[float] | None) -> None:
        self._pending.discard(key)
        if peaks is None:
            self._failed.add(key)
            peaks = []
        self._cache[path] = (key, peaks)
        self.peaksReady.emit(path)

    @property
    def busy(self) -> bool:
        return bool(self._pending)

    def wait(self, msecs: int = 30000) -> bool:
        """Block until queued work is done (tests / shutdown only)."""
        return self._pool.waitForDone(msecs)

    def shutdown(self) -> None:
        self._stop.set()
        self._pool.clear()
        self._pool.waitForDone(3000)
