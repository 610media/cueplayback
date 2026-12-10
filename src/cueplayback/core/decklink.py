"""Blackmagic DeckLink playout: a modular backend hook with a graceful fallback.

CuePlayback composites each output on the GPU. An output with DeckLink enabled
additionally hands every composited frame to an ``OutputSink``; the sink owns
the card (pixel packing, scheduling, reference/genlock). When DeckLink is not
used, nothing here runs: no readback, no thread, no driver calls.

The card itself is driven by a *bridge* module, ``cueplayback_decklink``, built
against the Blackmagic Desktop Video SDK (the SDK's licence keeps it out of this
repository). The bridge exposes::

    BACKEND_NAME: str
    def list_devices() -> list[dict]          # {"id", "name", "supports_10bit", "has_reference"}
    def open_output(device_id, mode, pixel_format, genlock, sync_group) -> sink
        # sink.push_frame(rgba: bytes, width: int, height: int)
        # sink.reference_locked() -> bool ; sink.close()

Without the bridge, the backend reports whether Desktop Video drivers are
installed and every DeckLink output falls back to the normal screen window.
"""

from __future__ import annotations

import importlib
import logging
import os
import sys
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol

log = logging.getLogger(__name__)

BRIDGE_MODULE = "cueplayback_decklink"


class PixelFormat(str, Enum):
    YUV10 = "10bit_yuv"  # v210: broadcast default
    YUV8 = "8bit_yuv"  # 2vuy
    BGRA8 = "8bit_bgra"

    @property
    def label(self) -> str:
        return {"10bit_yuv": "10-bit YUV 4:2:2 (v210)", "8bit_yuv": "8-bit YUV 4:2:2 (2vuy)",
                "8bit_bgra": "8-bit BGRA"}[self.value]

    @property
    def bits(self) -> int:
        return 10 if self is PixelFormat.YUV10 else 8


@dataclass(frozen=True)
class VideoMode:
    id: str
    width: int
    height: int
    fps: float
    interlaced: bool = False

    @property
    def label(self) -> str:
        return f"{self.height}{'i' if self.interlaced else 'p'}{self.fps:g}" + (
            "" if self.width in (1920, 3840, 1280) else f" ({self.width}×{self.height})")


VIDEO_MODES: tuple[VideoMode, ...] = (
    VideoMode("1080p23.98", 1920, 1080, 23.976), VideoMode("1080p24", 1920, 1080, 24),
    VideoMode("1080p25", 1920, 1080, 25), VideoMode("1080p29.97", 1920, 1080, 29.97),
    VideoMode("1080p30", 1920, 1080, 30), VideoMode("1080p50", 1920, 1080, 50),
    VideoMode("1080p59.94", 1920, 1080, 59.94), VideoMode("1080p60", 1920, 1080, 60),
    VideoMode("1080i50", 1920, 1080, 25, True), VideoMode("1080i59.94", 1920, 1080, 29.97, True),
    VideoMode("720p50", 1280, 720, 50), VideoMode("720p59.94", 1280, 720, 59.94),
    VideoMode("2160p25", 3840, 2160, 25), VideoMode("2160p29.97", 3840, 2160, 29.97),
    VideoMode("2160p50", 3840, 2160, 50), VideoMode("2160p59.94", 3840, 2160, 59.94),
)
_MODES = {m.id: m for m in VIDEO_MODES}
DEFAULT_MODE = "1080p50"


def video_mode(mode_id: str) -> VideoMode:
    return _MODES.get(mode_id, _MODES[DEFAULT_MODE])


@dataclass
class DeckLinkConfig:
    """Per-output DeckLink settings (stored with the output in the show file)."""

    enabled: bool = False
    device: str = ""  # bridge device id
    mode: str = DEFAULT_MODE
    pixel_format: PixelFormat = PixelFormat.YUV10
    genlock: bool = False  # lock output timing to the card's reference input
    sync_group: bool = False  # start in sync with other DeckLink outputs in the group
    keep_window: bool = True  # also keep the screen window (confidence / multiview)

    def to_dict(self) -> dict[str, Any]:
        return {"enabled": self.enabled, "device": self.device, "mode": self.mode,
                "pixel_format": self.pixel_format.value, "genlock": self.genlock,
                "sync_group": self.sync_group, "keep_window": self.keep_window}

    @classmethod
    def from_dict(cls, data: Any) -> "DeckLinkConfig":
        d = data if isinstance(data, dict) else {}
        try:
            fmt = PixelFormat(d.get("pixel_format", PixelFormat.YUV10.value))
        except ValueError:
            fmt = PixelFormat.YUV10
        mode = str(d.get("mode") or DEFAULT_MODE)
        return cls(bool(d.get("enabled", False)), str(d.get("device") or ""),
                   mode if mode in _MODES else DEFAULT_MODE, fmt, bool(d.get("genlock", False)),
                   bool(d.get("sync_group", False)), bool(d.get("keep_window", True)))


@dataclass
class DeckLinkDevice:
    id: str
    name: str
    supports_10bit: bool = True
    has_reference: bool = False


@dataclass
class DeckLinkStatus:
    available: bool  # a bridge is loaded and can open outputs
    drivers_installed: bool
    backend: str
    message: str
    devices: list[DeckLinkDevice] = field(default_factory=list)


class OutputSink(Protocol):
    """Receives composited frames of one output (top row first, RGBA8)."""

    width: int
    height: int

    def push_frame(self, rgba: bytes, width: int, height: int) -> None: ...
    def reference_locked(self) -> bool: ...
    def close(self) -> None: ...


class DeckLinkBackend:
    """Facade over the optional bridge. Safe to construct anywhere; never raises."""

    def __init__(self, bridge: Any = None) -> None:
        self._bridge = bridge
        self._tried = bridge is not None

    def _load(self) -> Any:
        if not self._tried:
            self._tried = True
            try:
                self._bridge = importlib.import_module(BRIDGE_MODULE)
            except ImportError:
                self._bridge = None
            except Exception as exc:  # noqa: BLE001 - a broken bridge must not take the app down
                log.warning("DeckLink bridge failed to load: %s", exc)
                self._bridge = None
        return self._bridge

    def status(self) -> DeckLinkStatus:
        drivers = drivers_installed()
        bridge = self._load()
        if bridge is None:
            msg = ("Blackmagic Desktop Video drivers found, but the DeckLink output bridge "
                   f"({BRIDGE_MODULE}) is not installed." if drivers else
                   "No Blackmagic Desktop Video drivers found. DeckLink outputs fall back to screen windows.")
            return DeckLinkStatus(False, drivers, "none", msg)
        try:
            devices = [DeckLinkDevice(str(d.get("id")), str(d.get("name") or d.get("id")),
                                      bool(d.get("supports_10bit", True)), bool(d.get("has_reference", False)))
                       for d in bridge.list_devices() or [] if d.get("id")]
        except Exception as exc:  # noqa: BLE001
            return DeckLinkStatus(False, drivers, getattr(bridge, "BACKEND_NAME", BRIDGE_MODULE),
                                  f"DeckLink bridge error: {exc}")
        name = getattr(bridge, "BACKEND_NAME", BRIDGE_MODULE)
        if not devices:
            return DeckLinkStatus(False, drivers, name, "No DeckLink device connected.")
        return DeckLinkStatus(True, drivers, name, f"{len(devices)} DeckLink device(s) ready.", devices)

    def open(self, config: DeckLinkConfig) -> OutputSink | None:
        """An open sink, or None (then the output simply stays a screen window)."""
        if not config.enabled:
            return None
        st = self.status()
        if not st.available:
            log.info("DeckLink output not opened: %s", st.message)
            return None
        dev = next((d for d in st.devices if d.id == config.device), st.devices[0])
        fmt = config.pixel_format
        if fmt is PixelFormat.YUV10 and not dev.supports_10bit:
            log.warning("%s has no 10-bit output; using 8-bit YUV", dev.name)
            fmt = PixelFormat.YUV8
        genlock = config.genlock and dev.has_reference
        if config.genlock and not dev.has_reference:
            log.warning("%s has no reference input; genlock ignored", dev.name)
        try:
            return self._bridge.open_output(dev.id, video_mode(config.mode), fmt.value, genlock, config.sync_group)
        except Exception as exc:  # noqa: BLE001
            log.warning("DeckLink output on %s failed: %s", dev.name, exc)
            return None


def drivers_installed() -> bool:
    """Blackmagic Desktop Video's API library is present on this machine."""
    if sys.platform.startswith("win"):
        root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        return any((root / sub / dll).is_file() for sub in ("System32", "SysWOW64")
                   for dll in ("DeckLinkAPI64.dll", "DeckLinkAPI.dll"))
    if sys.platform == "darwin":
        return Path("/Library/Frameworks/DeckLinkAPI.framework").exists()
    return any(Path(p).is_file() for p in ("/usr/lib/libDeckLinkAPI.so", "/usr/lib64/libDeckLinkAPI.so"))
