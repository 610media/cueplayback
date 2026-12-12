"""PyInstaller-safe resource resolution and native libmpv / ffprobe discovery.

Search order for native binaries:
  1. ``assets/bin/`` in the source tree (local development)
  2. the PyInstaller bundle: on macOS ``CuePlayback.app/Contents/Frameworks/assets/bin`` and
     ``Contents/Frameworks``; elsewhere ``sys._MEIPASS``, ``_MEIPASS/assets/bin`` and the folder
     containing the frozen executable
  3. common system locations (Homebrew on macOS) and every directory on ``PATH``
"""

from __future__ import annotations

import ctypes
import logging
import os
import shutil
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform.startswith("win")
IS_MACOS = sys.platform == "darwin"


# --------------------------------------------------------------------------- #
# Base directories
# --------------------------------------------------------------------------- #
def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False)) or hasattr(sys, "_MEIPASS")


def project_root() -> Path:
    """Source checkout root (…/CuePlayback Media Player). Meaningless when frozen."""
    return Path(__file__).resolve().parents[3]


def bundle_dir() -> Path:
    """Directory that holds bundled resources (``_MEIPASS`` when frozen)."""
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass)
    return project_root()


def assets_dir() -> Path:
    return bundle_dir() / "assets"


def bin_dir() -> Path:
    """Where developers drop libmpv-2.dll / libmpv.dylib (and optionally ffprobe)."""
    return assets_dir() / "bin"


def resource_path(relative: str | os.PathLike[str]) -> Path:
    """Resolve a resource path relative to the bundle/project root."""
    return bundle_dir() / Path(relative)


def user_data_dir() -> Path:
    if IS_WINDOWS:
        base = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    elif IS_MACOS:
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "CuePlayback"


def log_dir() -> Path:
    """Where packaged builds write ``cueplayback.log`` (they have no console)."""
    return user_data_dir() / "logs"


def mac_app_frameworks_dirs() -> list[Path]:
    """``Contents/Frameworks/assets/bin`` and ``Contents/Frameworks`` of a frozen ``.app``.

    Both hold libmpv (as libmpv.dylib and libmpv.2.dylib); ``scripts/build_release.py``
    and ``cueplayback.spec`` put it in both places.
    """
    if not (IS_MACOS and is_frozen()):
        return []
    macos = Path(sys.executable).resolve().parent  # …/CuePlayback.app/Contents/MacOS
    if macos.name != "MacOS" or macos.parent.name != "Contents":
        return []  # a onedir build run outside an .app
    frameworks = macos.parent / "Frameworks"
    return [frameworks / "assets" / "bin", frameworks]


def _candidate_dirs() -> list[Path]:
    dirs: list[Path] = mac_app_frameworks_dirs() + [bin_dir()]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs += [Path(meipass), Path(meipass) / "assets" / "bin"]
    if is_frozen():
        exe_dir = Path(sys.executable).resolve().parent
        dirs += [exe_dir, exe_dir / "assets" / "bin"]
        if IS_MACOS:  # …/CuePlayback.app/Contents/MacOS -> Contents/Frameworks
            dirs.append(exe_dir.parent / "Frameworks")
    if IS_MACOS:
        dirs += [Path("/opt/homebrew/lib"), Path("/usr/local/lib")]
    for entry in os.environ.get("PATH", "").split(os.pathsep):
        if entry and os.path.isabs(entry):
            dirs.append(Path(entry))
    # De-duplicate, keep order.
    seen: set[str] = set()
    unique: list[Path] = []
    for d in dirs:
        key = os.path.normcase(str(d))
        if key not in seen:
            seen.add(key)
            unique.append(d)
    return unique


# --------------------------------------------------------------------------- #
# libmpv
# --------------------------------------------------------------------------- #
def libmpv_filenames() -> list[str]:
    if IS_WINDOWS:
        return ["libmpv-2.dll", "mpv-2.dll", "mpv-1.dll"]
    if IS_MACOS:
        return ["libmpv.dylib", "libmpv.2.dylib"]
    return ["libmpv.so.2", "libmpv.so", "libmpv.so.1"]


def expected_libmpv_name() -> str:
    return libmpv_filenames()[0]


def find_libmpv() -> Path | None:
    for directory in _candidate_dirs():
        for name in libmpv_filenames():
            candidate = directory / name
            if candidate.is_file():
                return candidate
    return None


@dataclass
class LibmpvStatus:
    available: bool
    library_path: Path | None = None
    error: str = ""
    searched: list[Path] = field(default_factory=list)

    def help_text(self) -> str:
        name = expected_libmpv_name()
        if IS_WINDOWS:
            how = (
                "Download a 64-bit libmpv development build (e.g. 'mpv-dev-x86_64-*.7z' from the "
                "shinchiro mpv-winbuild-cmake releases), extract libmpv-2.dll and copy it to:"
            )
        elif IS_MACOS:
            how = (
                "Install mpv with Homebrew ('brew install mpv') or copy libmpv.dylib "
                "(plus its dependent dylibs) to:"
            )
        else:
            how = "Install your distribution's libmpv package or copy libmpv.so to:"
        return f"{how}\n\n    {bin_dir()}\n\nExpected file name: {name}. Then restart CuePlayback."


def _prepare_library_search(lib: Path) -> None:
    directory = str(lib.parent)
    os.environ["PATH"] = directory + os.pathsep + os.environ.get("PATH", "")
    if IS_WINDOWS and hasattr(os, "add_dll_directory"):
        try:
            os.add_dll_directory(directory)
        except OSError:  # pragma: no cover - directory vanished
            pass
    elif IS_MACOS:
        # Only DYLD_LIBRARY_PATH: setting DYLD_FALLBACK_LIBRARY_PATH would replace ctypes'
        # default fallback list, which PyInstaller extends with Contents/Frameworks.
        os.environ["DYLD_LIBRARY_PATH"] = directory + os.pathsep + os.environ.get("DYLD_LIBRARY_PATH", "")
        # Pre-loading the exact file makes its @rpath dependencies resolve from the bundle.
        try:
            ctypes.CDLL(str(lib), mode=ctypes.RTLD_GLOBAL)
        except OSError as exc:  # pragma: no cover - platform specific
            log.warning("Pre-loading %s failed: %s", lib, exc)
    else:
        os.environ["LD_LIBRARY_PATH"] = directory + os.pathsep + os.environ.get("LD_LIBRARY_PATH", "")


# Every name python-mpv passes to find_library, on any platform.
_LIBMPV_LOOKUP_NAMES = {"mpv", "libmpv", "mpv-1.dll", "mpv-2.dll", "libmpv-2.dll",
                        "libmpv.dylib", "libmpv.2.dylib", "libmpv.so", "libmpv.so.1", "libmpv.so.2"}


@contextmanager
def _find_library_returns(lib: Path) -> Iterator[None]:
    """Make python-mpv bind to ``lib`` instead of searching for it.

    On macOS and Linux python-mpv calls ``ctypes.util.find_library("mpv")``, which only knows
    the unversioned name (libmpv.dylib) and the system search paths: it misses a bundled
    libmpv.2.dylib ("Cannot find libmpv in the usual places") or picks a different copy
    than the one found here. ``ctypes.util.find_library`` stays the fallback for other names.
    """
    import ctypes.util  # noqa: PLC0415

    original = ctypes.util.find_library

    def find_library(name: str) -> str | None:
        if name.lower() in _LIBMPV_LOOKUP_NAMES:
            return str(lib)
        return original(name)

    ctypes.util.find_library = find_library
    try:
        yield
    finally:
        ctypes.util.find_library = original


_mpv_module: ModuleType | None = None
_mpv_status: LibmpvStatus | None = None


def load_mpv() -> tuple[ModuleType | None, LibmpvStatus]:
    """Locate libmpv, make it loadable, and import python-mpv. Never raises.

    The result is cached: python-mpv can only bind to one library per process.
    """
    global _mpv_module, _mpv_status
    if _mpv_status is not None:
        return _mpv_module, _mpv_status

    searched = _candidate_dirs()
    lib = find_libmpv()
    if lib is None:
        _mpv_status = LibmpvStatus(
            False, None, f"{expected_libmpv_name()} was not found.", searched
        )
        return None, _mpv_status

    _prepare_library_search(lib)
    try:
        with _find_library_returns(lib):
            import mpv  # noqa: PLC0415 - must be imported after PATH/DLL setup
    except (OSError, ImportError, AttributeError) as exc:
        _mpv_status = LibmpvStatus(
            False, lib, f"Found {lib.name} but it could not be loaded: {exc}", searched
        )
        log.error("libmpv load failure: %s", exc)
        return None, _mpv_status

    _mpv_module = mpv
    _mpv_status = LibmpvStatus(True, lib, "", searched)
    log.info("Using libmpv from %s", lib)
    return _mpv_module, _mpv_status


# --------------------------------------------------------------------------- #
# Helper executables (ffprobe)
# --------------------------------------------------------------------------- #
def find_executable(name: str) -> Path | None:
    """Find a helper executable, preferring bundled copies over PATH."""
    exe = f"{name}.exe" if IS_WINDOWS else name
    for directory in _candidate_dirs()[:5]:
        candidate = directory / exe
        if candidate.is_file():
            return candidate
    found = shutil.which(name)
    if not found and IS_MACOS:
        for directory in ("/opt/homebrew/bin", "/usr/local/bin"):
            candidate = Path(directory) / name
            if candidate.is_file():
                return candidate
    return Path(found) if found else None
