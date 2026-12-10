"""Lazy, cached 160x90 cue thumbnails generated on a low-priority background pool.

Thumbnails are only requested for rows the table actually paints, so dropping a
large folder never blocks the UI. Video frames come from FFmpeg (single thread,
below-normal priority) and are cached on disk; stills and custom thumbnails are
decoded with Qt's scaled image reader.
"""

from __future__ import annotations

import logging
from pathlib import Path

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThread, QThreadPool, Signal
from PySide6.QtGui import QColor, QImage, QImageReader, QPainter, QPixmap

from cueplayback.core.cue_model import Cue, CueType
from cueplayback.utils.media_probe import (
    THUMB_H,
    THUMB_W,
    MediaProbeError,
    find_ffmpeg,
    generate_thumbnail,
    thumbnail_cache_key,
)
from cueplayback.utils.paths import user_data_dir

log = logging.getLogger(__name__)

SMALL_SIZE = QSize(64, 36)


def _letterbox(img: QImage) -> QImage:
    """Fit ``img`` into a black 160x90 frame."""
    out = QImage(THUMB_W, THUMB_H, QImage.Format.Format_RGB32)
    out.fill(QColor(0, 0, 0))
    if img.isNull():
        return out
    scaled = img.scaled(THUMB_W, THUMB_H, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    p = QPainter(out)
    p.drawImage((THUMB_W - scaled.width()) // 2, (THUMB_H - scaled.height()) // 2, scaled)
    p.end()
    return out


def _read_scaled(path: str) -> QImage:
    reader = QImageReader(path)
    reader.setAutoTransform(True)
    size = reader.size()
    if size.isValid() and (size.width() > THUMB_W * 2 or size.height() > THUMB_H * 2):
        reader.setScaledSize(size.scaled(THUMB_W * 2, THUMB_H * 2, Qt.AspectRatioMode.KeepAspectRatio))
    return _letterbox(reader.read())


def thumbnail_time(cue: Cue) -> float:
    """Pick a representative frame: ~1 s (or 10 %) after the trim in point."""
    dur = cue.trim.effective_duration(cue.media.duration)
    offset = 1.0 if dur is None else min(1.0, dur * 0.1)
    return cue.trim.in_point + offset


class _Signals(QObject):
    done = Signal(str, object, object)  # cue id, key, QImage | None


class _Task(QRunnable):
    def __init__(self, cue_id: str, key: tuple, source: str, kind: str, at: float, cache: Path, signals: _Signals):
        super().__init__()
        self.cue_id, self.key, self.source, self.kind, self.at = cue_id, key, source, kind, at
        self.cache, self.signals = cache, signals

    def run(self) -> None:
        img: QImage | None = None
        try:
            if self.kind == "image":
                img = _read_scaled(self.source)
            else:
                target = self.cache / f"{thumbnail_cache_key(self.source, self.at)}.jpg"
                if not target.exists():
                    generate_thumbnail(self.source, target, self.at)
                img = QImage(str(target))
            if img is not None and img.isNull():
                img = None
        except MediaProbeError as exc:
            log.debug("%s", exc)
        except Exception:  # noqa: BLE001 - never let a worker crash the app
            log.exception("thumbnail worker failed")
        self.signals.done.emit(self.cue_id, self.key, img)


class ThumbnailManager(QObject):
    thumbnailReady = Signal(str)  # cue id

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.cache_dir = user_data_dir() / "thumbnails"
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(2)
        if hasattr(self._pool, "setThreadPriority"):
            self._pool.setThreadPriority(QThread.Priority.LowPriority)
        self._signals = _Signals(self)
        self._signals.done.connect(self._on_done)
        # cue id -> (key, full 160x90 pixmap | None, small pixmap | None)
        self._cache: dict[str, tuple[tuple, QPixmap | None, QPixmap | None]] = {}
        self._pending: set[tuple] = set()

    def _job_for(self, cue: Cue) -> tuple[tuple, str, str, float] | None:
        if cue.thumbnail_path:
            path = cue.thumbnail_path
            try:
                stamp = Path(path).stat().st_mtime
            except OSError:
                stamp = 0
            return ("custom", path, stamp), path, "image", 0.0
        if not cue.media_path or cue.media_missing:
            return None
        if cue.cue_type is CueType.IMAGE:
            return ("image", cue.media_path), cue.media_path, "image", 0.0
        if cue.cue_type is CueType.VIDEO and find_ffmpeg() is not None:
            at = round(thumbnail_time(cue), 2)
            return ("video", cue.media_path, at), cue.media_path, "video", at
        return None

    def _lookup(self, cue: Cue, small: bool) -> QPixmap | None:
        job = self._job_for(cue)
        if job is None:
            return None
        key, source, kind, at = job
        entry = self._cache.get(cue.id)
        if entry is None or entry[0] != key:
            if (cue.id, key) not in self._pending:
                self._pending.add((cue.id, key))
                self._pool.start(_Task(cue.id, key, source, kind, at, self.cache_dir, self._signals))
            return entry[2 if small else 1] if entry else None  # stale image until the new one lands
        return entry[2 if small else 1]

    def small(self, cue: Cue) -> QPixmap | None:
        return self._lookup(cue, small=True)

    def full(self, cue: Cue) -> QPixmap | None:
        return self._lookup(cue, small=False)

    def _on_done(self, cue_id: str, key: tuple, img: QImage | None) -> None:
        self._pending.discard((cue_id, key))
        if img is None:
            self._cache[cue_id] = (key, None, None)
        else:
            full = QPixmap.fromImage(img)
            small = full.scaled(SMALL_SIZE, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
            self._cache[cue_id] = (key, full, small)
        self.thumbnailReady.emit(cue_id)

    def forget(self, cue_id: str) -> None:
        self._cache.pop(cue_id, None)

    def clear(self) -> None:
        self._cache.clear()
