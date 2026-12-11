"""Keyboard shortcut profiles for the transport keys.

A profile maps commands (``go``, ``stop``, ...) to key sequences written in Qt's
portable text form ("Return", "Shift+Esc", "Ctrl+G"). Built-in profiles are
read-only; custom profiles are stored as JSON in ``QSettings``.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from PySide6.QtCore import QSettings
from PySide6.QtGui import QKeySequence

# command id -> (label, may auto-repeat, works while typing in a text field)
COMMANDS: dict[str, tuple[str, bool, bool]] = {
    "go": ("GO (fire standby cue)", False, False),
    "play_pause": ("Play / Pause", False, False),
    "stop": ("STOP", False, False),
    "panic": ("PANIC / Fade to Black", False, True),
    "previous_cue": ("Previous Cue (standby up)", True, False),
    "next_cue": ("Next Cue (standby down)", True, False),
}

DEFAULT_PROFILE = "Default CuePlayback"
BROADCAST_PROFILE = "Spacebar GO (Broadcast)"

# Built-in profiles renamed since an earlier release: SHA-256 of the old name
# (stripped, casefolded) -> current name. A saved "active profile" setting that
# still holds an old name is migrated on startup, so nobody loses their choice.
# Digests keep retired names out of the source.
LEGACY_PROFILE_DIGESTS: dict[str, str] = {
    "5e2ab09a8604298417efff8b8c0a4e149d6198c5f0fbb5364d8c6e5e3fbcf77c": BROADCAST_PROFILE,  # Phase 4 name
}


def name_digest(name: str) -> str:
    return hashlib.sha256(str(name).strip().casefold().encode("utf-8")).hexdigest()


def migrate_profile_name(name: str) -> str:
    """The current name for name (unchanged unless it is a retired built-in name)."""
    return LEGACY_PROFILE_DIGESTS.get(name_digest(name), name)

BUILTIN_PROFILES: dict[str, dict[str, list[str]]] = {
    DEFAULT_PROFILE: {
        "go": ["Return", "Enter"],
        "play_pause": ["Space"],
        "stop": ["Esc"],
        "panic": ["F12", "Shift+Esc"],
        "previous_cue": ["PgUp"],
        "next_cue": ["PgDown"],
    },
    # Broadcast-style layout: Space fires the standby cue, the arrow keys move the
    # playhead, P pauses. Duplicate it to adjust anything.
    BROADCAST_PROFILE: {
        "go": ["Space"],
        "play_pause": ["P"],
        "stop": ["Esc"],
        "panic": ["F12", "Shift+Esc"],
        "previous_cue": ["Up"],
        "next_cue": ["Down"],
    },
}


def normalise_key(text: str) -> str:
    """Canonical portable text for one key sequence ("" if it does not parse)."""
    seq = QKeySequence.fromString(str(text).strip(), QKeySequence.SequenceFormat.PortableText)
    if seq.isEmpty() or seq.count() != 1:
        return ""
    return seq.toString(QKeySequence.SequenceFormat.PortableText)


@dataclass
class ShortcutProfile:
    name: str
    bindings: dict[str, list[str]] = field(default_factory=dict)
    builtin: bool = False

    def __post_init__(self) -> None:
        clean: dict[str, list[str]] = {}
        for cmd in COMMANDS:
            keys = []
            for k in self.bindings.get(cmd, []) or []:
                n = normalise_key(k)
                if n and n not in keys:
                    keys.append(n)
            clean[cmd] = keys
        self.bindings = clean

    def keymap(self) -> dict[str, str]:
        """key text -> command (first binding wins on a conflict)."""
        out: dict[str, str] = {}
        for cmd, keys in self.bindings.items():
            for k in keys:
                out.setdefault(k, cmd)
        return out

    def command_for(self, key_text: str) -> str | None:
        return self.keymap().get(normalise_key(key_text))

    def conflicts(self) -> list[tuple[str, str, str]]:
        """``(key, command, other_command)`` for keys bound twice."""
        seen: dict[str, str] = {}
        out = []
        for cmd, keys in self.bindings.items():
            for k in keys:
                if k in seen and seen[k] != cmd:
                    out.append((k, seen[k], cmd))
                seen.setdefault(k, cmd)
        return out

    def hint(self, command: str) -> str:
        """Menu hint text, e.g. "Return" or "F12 / Shift+Esc"."""
        keys = self.bindings.get(command) or []
        return " / ".join(QKeySequence.fromString(k).toString(QKeySequence.SequenceFormat.NativeText)
                          for k in keys[:2])

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "bindings": self.bindings}

    @classmethod
    def from_dict(cls, data: Any) -> "ShortcutProfile | None":
        if not isinstance(data, dict) or not str(data.get("name") or "").strip():
            return None
        b = data.get("bindings")
        return cls(str(data["name"]).strip(), b if isinstance(b, dict) else {})


class ShortcutProfiles:
    """All profiles plus the active one, persisted in ``QSettings``."""

    KEY_PROFILES = "shortcuts/profiles"
    KEY_ACTIVE = "shortcuts/active"

    def __init__(self, settings: QSettings | None = None) -> None:
        from cueplayback import __app_name__  # noqa: PLC0415

        self.settings = settings if settings is not None else QSettings(__app_name__, __app_name__)
        self.custom: dict[str, ShortcutProfile] = {}
        raw = self.settings.value(self.KEY_PROFILES, "")
        try:
            for item in json.loads(raw) if raw else []:
                p = ShortcutProfile.from_dict(item)
                if p is not None and p.name not in BUILTIN_PROFILES:
                    self.custom[p.name] = p
        except (TypeError, ValueError):
            pass
        stored = str(self.settings.value(self.KEY_ACTIVE, DEFAULT_PROFILE) or DEFAULT_PROFILE)
        active = stored if stored in self.custom else migrate_profile_name(stored)
        self._active = active if active in self.names() else DEFAULT_PROFILE
        if active != stored and self._active == active:
            self.settings.setValue(self.KEY_ACTIVE, active)  # migrated: persist the new name
            self.settings.sync()

    def names(self) -> list[str]:
        return list(BUILTIN_PROFILES) + sorted(self.custom, key=str.casefold)

    def get(self, name: str) -> ShortcutProfile:
        if name in BUILTIN_PROFILES:
            return ShortcutProfile(name, {k: list(v) for k, v in BUILTIN_PROFILES[name].items()}, builtin=True)
        if name in self.custom:
            p = self.custom[name]
            return ShortcutProfile(p.name, {k: list(v) for k, v in p.bindings.items()})
        raise KeyError(name)

    @property
    def active_name(self) -> str:
        return self._active

    @property
    def active(self) -> ShortcutProfile:
        return self.get(self._active)

    def set_active(self, name: str) -> None:
        if name not in self.names():
            raise KeyError(name)
        self._active = name
        self._save()

    def save_profile(self, profile: ShortcutProfile) -> None:
        if profile.name in BUILTIN_PROFILES:
            raise ValueError(f"'{profile.name}' is built in; duplicate it to customise.")
        self.custom[profile.name] = ShortcutProfile(profile.name, profile.bindings)
        self._save()

    def duplicate(self, source: str, new_name: str) -> ShortcutProfile:
        new_name = new_name.strip()
        if not new_name or new_name in self.names():
            raise ValueError("Choose a new, unused profile name.")
        p = ShortcutProfile(new_name, self.get(source).bindings)
        self.save_profile(p)
        return p

    def delete(self, name: str) -> None:
        if name in BUILTIN_PROFILES:
            raise ValueError("Built-in profiles cannot be deleted.")
        self.custom.pop(name, None)
        if self._active == name:
            self._active = DEFAULT_PROFILE
        self._save()

    def _save(self) -> None:
        self.settings.setValue(self.KEY_PROFILES, json.dumps([p.to_dict() for p in self.custom.values()]))
        self.settings.setValue(self.KEY_ACTIVE, self._active)
        self.settings.sync()
