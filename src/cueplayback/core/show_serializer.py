"""Save / load ``.cueplay`` JSON show files.

Media paths are stored both absolute and relative to the show file, so a show
folder can be moved between machines (or drive letters) and still resolve.
"""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from pathlib import Path
from typing import Any

from cueplayback import __version__
from cueplayback.core.cue_model import (
    CanvasSlice,
    Cue,
    CueList,
    OutputConfig,
    PlaybackGroup,
    Show,
    TestCardSettings,
)

_PATH_FIELDS = ("media_path", "thumbnail_path")

FILE_EXTENSION = ".cueplay"
FILE_FILTER = f"CuePlayback Show (*{FILE_EXTENSION})"
FORMAT_ID = "cueplayback-show"
FORMAT_VERSION = 2  # v2 (Phase 2) adds speed, loops, goto, in/out transitions,
#                     separators, thumbnails and test card settings. v1 files still load.
FORMAT_REVISION = 3  # Phase 3 data (groups, outputs, canvas, multi-track audio) is
#                      *additive* to v2: a Phase 2 build still opens these files and
#                      simply plays every cue in one group on the main output.


class ShowFileError(Exception):
    """Raised for unreadable, corrupt or incompatible show files."""


def _relative_to(media: str, base_dir: Path) -> str | None:
    try:
        return Path(os.path.relpath(media, base_dir)).as_posix()
    except ValueError:  # different drive on Windows
        return None


def show_to_dict(show: Show, show_path: str | Path | None = None) -> dict[str, Any]:
    base_dir = Path(show_path).resolve().parent if show_path else None
    cues = []
    for cue in show.cues:
        entry = cue.to_dict()
        for key in _PATH_FIELDS:
            value = entry.get(key)
            if value:
                absolute = str(Path(value).resolve()) if Path(value).is_absolute() else value
                entry[key] = absolute
                entry[f"{key}_relative"] = _relative_to(absolute, base_dir) if base_dir else None
        cues.append(entry)
    return {
        "format": FORMAT_ID,
        "version": FORMAT_VERSION,
        "format_revision": FORMAT_REVISION,
        "app_version": __version__,
        "show": {
            "name": show.name,
            "panic_fade": show.panic_fade,
            "output_screen": show.main_output.screen_name,
            "notes": show.notes,
            "standby_index": show.cues.standby_index,
            "test_card": show.test_card.to_dict(),
            "instance_name": show.instance_name,
            "group_mode": show.group_mode.value,
            "groups": [g.to_dict() for g in show.groups],
            "outputs": [o.to_dict() for o in show.outputs],
            "canvas": {
                "width": show.canvas_width,
                "height": show.canvas_height,
                "slices": [sl.to_dict() for sl in show.canvas_slices],
            },
            "composite_output": show.composite_output,
        },
        "cues": cues,
    }


def _resolve_path(entry: dict[str, Any], key: str, base_dir: Path | None) -> str | None:
    absolute = entry.get(key)
    relative = entry.get(f"{key}_relative")
    if absolute and Path(absolute).exists():
        return absolute
    if relative and base_dir is not None:
        candidate = (base_dir / relative).resolve()
        if candidate.exists():
            return str(candidate)
    return absolute or None  # keep the original path; the UI flags it as missing


def show_from_dict(data: Any, show_path: str | Path | None = None) -> Show:
    if not isinstance(data, dict) or data.get("format") != FORMAT_ID:
        raise ShowFileError("Not a CuePlayback show file.")
    version = data.get("version")
    if not isinstance(version, int) or version < 1:
        raise ShowFileError("Show file has no valid format version.")
    if version > FORMAT_VERSION:
        raise ShowFileError(
            f"This show was saved by a newer CuePlayback (format v{version}); "
            f"this version reads up to v{FORMAT_VERSION}."
        )
    base_dir = Path(show_path).resolve().parent if show_path else None
    meta = data.get("show") or {}
    cue_entries = data.get("cues") or []
    if not isinstance(cue_entries, list):
        raise ShowFileError("Show file 'cues' must be a list.")

    cues: list[Cue] = []
    seen_ids: set[str] = set()
    for i, entry in enumerate(cue_entries, start=1):
        try:
            cue = Cue.from_dict(entry)
        except ValueError as exc:
            raise ShowFileError(f"Cue {i} is invalid: {exc}") from exc
        if cue.media_path or entry.get("media_path_relative"):
            cue.media_path = _resolve_path(entry, "media_path", base_dir)
        if cue.thumbnail_path or entry.get("thumbnail_path_relative"):
            cue.thumbnail_path = _resolve_path(entry, "thumbnail_path", base_dir)
        if cue.id in seen_ids:  # duplicated ids (hand-edited file) -> regenerate
            cue.id = uuid.uuid4().hex
        seen_ids.add(cue.id)
        cues.append(cue)

    cue_list = CueList(cues)
    cue_list.prune_goto_targets()
    standby = meta.get("standby_index", 0)
    if isinstance(standby, int):
        cue_list.set_standby(standby)
    def _objects(key: str, factory) -> list:
        raw = meta.get(key)
        return [obj for obj in (factory(x) for x in raw) if obj is not None] if isinstance(raw, list) else []

    canvas = meta.get("canvas") if isinstance(meta.get("canvas"), dict) else {}
    groups = _objects("groups", PlaybackGroup.from_dict) or [PlaybackGroup(1)]
    outputs = _objects("outputs", OutputConfig.from_dict) or [OutputConfig()]
    slices = [sl for sl in (CanvasSlice.from_dict(x) for x in (canvas.get("slices") or [])
                            if isinstance(canvas.get("slices"), list)) if sl is not None]
    return Show(
        name=str(meta.get("name") or (Path(show_path).stem if show_path else "Untitled Show")),
        cues=cue_list,
        panic_fade=meta.get("panic_fade", 1.0),
        output_screen=meta.get("output_screen") or None,
        notes=str(meta.get("notes", "")),
        test_card=TestCardSettings.from_dict(meta.get("test_card")),
        instance_name=meta.get("instance_name") or "CuePlayback",
        group_mode=meta.get("group_mode") or "composite",
        groups=groups,
        outputs=outputs,
        canvas_width=canvas.get("width", 3840),
        canvas_height=canvas.get("height", 1080),
        canvas_slices=slices,
        composite_output=meta.get("composite_output"),
    )


def save_show(show: Show, path: str | Path) -> Path:
    """Atomically write ``show`` to ``path`` (the .cueplay suffix is added if missing)."""
    path = Path(path)
    if path.suffix.lower() != FILE_EXTENSION:
        path = path.with_name(path.name + FILE_EXTENSION)
    payload = json.dumps(show_to_dict(show, path), indent=2, ensure_ascii=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cueplay-", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
            fh.write("\n")
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise ShowFileError(f"Could not save show: {exc}") from exc
    return path


def load_show(path: str | Path) -> Show:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ShowFileError(f"Could not open {path}: {exc}") from exc
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ShowFileError(f"{path.name} is not valid JSON (line {exc.lineno}).") from exc
    return show_from_dict(data, path)
