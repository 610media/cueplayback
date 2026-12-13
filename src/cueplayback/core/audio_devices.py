"""Choosing the mpv ``audio-device`` to use, with a fallback for unplugged devices.

If ``audio-device`` names a device that is not connected (a USB interface that was
unplugged since the show was saved), mpv does not fall back to another output: it opens
no audio output at all and the cue plays silently ("Could not open/initialize audio
device -> no sound"). So the saved device is checked against mpv's
``audio-device-list`` first, and ``auto`` (the system default) is used when it is
missing. The saved choice itself is kept, so the device is used again once it is back.
"""

from __future__ import annotations

import logging
from typing import Any, Iterable

log = logging.getLogger(__name__)

AUTO = "auto"


def device_names(player: Any) -> set[str] | None:
    """Names in ``player``'s ``audio-device-list``, or None if it cannot be read."""
    try:
        raw = player.audio_device_list
    except Exception:  # noqa: BLE001 - mpv errors, player shutting down
        return None
    if not isinstance(raw, (list, tuple)):
        return None
    return {d.get("name") for d in raw if isinstance(d, dict) and d.get("name")}


def resolve_audio_device(wanted: str | None, available: Iterable[str] | None) -> str:
    """The ``audio-device`` value to set: ``wanted`` if it is connected, else ``auto``.

    ``available`` None or empty means the list could not be read: ``wanted`` is used
    as it is rather than second-guessed.
    """
    if not wanted or wanted == AUTO:
        return AUTO
    names = set(available) if available is not None else set()
    if names and wanted not in names:
        log.warning("Audio device %r is not connected; using the system default output", wanted)
        return AUTO
    return wanted
