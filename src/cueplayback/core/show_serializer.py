"""Save / load ``.cueplay`` JSON show files.

Media paths are stored both absolute and relative to the show file, so a show
folder can be moved between machines (or drive letters) and still resolve.
"""

from __future__ import annotations

import copy
import json
import os
import re
import tempfile
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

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

_PATH_FIELDS = ("media_path", "thumbnail_path", "subtitle_file")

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
    portable = show.portable and base_dir is not None
    cues = []
    for cue in show.cues:
        entry = cue.to_dict()
        for key in _PATH_FIELDS:
            value = entry.get(key)
            if value:
                absolute = str(Path(value).resolve()) if Path(value).is_absolute() else value
                rel = _relative_to(absolute, base_dir) if base_dir else None
                inside = rel is not None and not rel.startswith("../") and rel != ".."
                # Portable: files inside the bundle are stored relative only, so a copied
                # bundle never reaches back to the original media.
                entry[key] = rel if (portable and inside) else absolute
                entry[f"{key}_relative"] = rel
        cues.append(entry)
    return {
        "format": FORMAT_ID,
        "version": FORMAT_VERSION,
        "format_revision": FORMAT_REVISION,
        "app_version": __version__,
        "portable": portable,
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


def _resolve_path(entry: dict[str, Any], key: str, base_dir: Path | None, portable: bool = False) -> str | None:
    absolute = entry.get(key)
    relative = entry.get(f"{key}_relative")
    candidate = (base_dir / relative).resolve() if relative and base_dir is not None else None
    if portable and candidate is not None and candidate.exists():
        return str(candidate)
    if absolute and Path(absolute).is_absolute() and Path(absolute).exists():
        return absolute
    if candidate is not None and candidate.exists():
        return str(candidate)
    if absolute and not Path(absolute).is_absolute() and base_dir is not None:
        return str((base_dir / absolute).resolve())  # missing bundle file: show where it belongs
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

    portable = bool(data.get("portable", False))
    cues: list[Cue] = []
    seen_ids: set[str] = set()
    for i, entry in enumerate(cue_entries, start=1):
        try:
            cue = Cue.from_dict(entry)
        except ValueError as exc:
            raise ShowFileError(f"Cue {i} is invalid: {exc}") from exc
        if cue.media_path or entry.get("media_path_relative"):
            cue.media_path = _resolve_path(entry, "media_path", base_dir, portable)
        if cue.thumbnail_path or entry.get("thumbnail_path_relative"):
            cue.thumbnail_path = _resolve_path(entry, "thumbnail_path", base_dir, portable)
        if cue.subtitle_file or entry.get("subtitle_file_relative"):
            cue.subtitle_file = _resolve_path(entry, "subtitle_file", base_dir, portable)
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
        portable=portable,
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


# --------------------------------------------------------------------------- #
# Portable bundles
# --------------------------------------------------------------------------- #
BUNDLE_MEDIA_DIR = "Media"
BUNDLE_THUMB_DIR = "Media/Thumbnails"
_COPY_CHUNK = 4 * 1024 * 1024


class BundleCancelled(Exception):
    """The operator cancelled a bundle export (the partial bundle is removed)."""


@dataclass
class BundleResult:
    show_path: Path
    copied: list[Path] = field(default_factory=list)  # files written into the bundle
    missing: list[str] = field(default_factory=list)  # referenced files that do not exist
    total_bytes: int = 0


def _safe_name(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    return cleaned or "Show"


def plan_bundle(show: Show) -> tuple[dict[str, str], list[str]]:
    """Map each referenced source file to its bundle-relative path.

    Returns ``({source: "Media/name.ext"}, missing)``. A file used by several cues
    is copied once; different files with the same name get `` (2)``, `` (3)``...
    """
    mapping: dict[str, str] = {}
    taken: set[str] = set()
    missing: list[str] = []
    for cue in show.cues:
        for key in _PATH_FIELDS:
            src = getattr(cue, key)
            if not src:
                continue
            resolved = str(Path(src).resolve())
            if resolved in mapping or resolved in missing:
                continue
            if not Path(resolved).is_file():
                missing.append(resolved)
                continue
            folder = BUNDLE_THUMB_DIR if key == "thumbnail_path" else BUNDLE_MEDIA_DIR
            stem, suffix = Path(resolved).stem, Path(resolved).suffix
            rel, n = f"{folder}/{stem}{suffix}", 2
            while rel.casefold() in taken:
                rel, n = f"{folder}/{stem} ({n}){suffix}", n + 1
            taken.add(rel.casefold())
            mapping[resolved] = rel
    return mapping, missing


def export_bundle(
    show: Show,
    dest_dir: str | Path,
    *,
    name: str | None = None,
    overwrite: bool = False,
    progress: Callable[[int, int, str], None] | None = None,
    cancelled: Callable[[], bool] | None = None,
) -> BundleResult:
    """Write ``dest_dir/<name>/<name>.cueplay`` plus every referenced file under ``Media/``.

    The bundled show stores ``Media/...`` relative paths, so the folder can be
    copied to another machine (any drive / folder) and opened directly. The
    original show is not modified.
    """
    name = _safe_name(name or show.name)
    root = Path(dest_dir) / name
    if root.exists() and any(root.iterdir()) and not overwrite:
        raise ShowFileError(f"{root} already exists and is not empty.")
    mapping, missing = plan_bundle(show)
    total = sum(Path(src).stat().st_size for src in mapping)
    result = BundleResult(root / f"{name}{FILE_EXTENSION}", missing=missing, total_bytes=total)
    done = 0
    target: Path | None = None
    try:
        for src, rel in mapping.items():
            target = root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(src, "rb") as fin, open(target, "wb") as fout:
                while chunk := fin.read(_COPY_CHUNK):
                    if cancelled is not None and cancelled():
                        raise BundleCancelled()
                    fout.write(chunk)
                    done += len(chunk)
                    if progress is not None:
                        progress(done, total, Path(src).name)
            os.utime(target, (Path(src).stat().st_atime, Path(src).stat().st_mtime))
            result.copied.append(target)
            target = None
        bundled = copy.deepcopy(show)
        bundled.name = name
        bundled.portable = True
        for cue in bundled.cues:
            for key in _PATH_FIELDS:
                src = getattr(cue, key)
                if src:
                    rel = mapping.get(str(Path(src).resolve()))
                    if rel is not None:
                        setattr(cue, key, str(root / rel))
        save_show(bundled, result.show_path)
    except BundleCancelled:
        for f in result.copied + ([target] if target is not None else []):
            f.unlink(missing_ok=True)
        raise
    except OSError as exc:
        raise ShowFileError(f"Could not export bundle: {exc}") from exc
    return result
