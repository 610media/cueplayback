# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for CuePlayback (Windows .exe / macOS .app).

Usually run through ``scripts/build_release.py``, which picks the native binaries
and passes them in with environment variables:

  CUEPLAYBACK_BINARIES   os.pathsep-separated files bundled into ``assets/bin``:
                         libmpv (libmpv-2.dll / libmpv.2.dylib) plus ffmpeg / ffprobe
                         and, for shared ffmpeg builds, their DLLs.
                         Default: every file in the repo's assets/bin/.
  CUEPLAYBACK_ONEFILE    "1" for a single self-extracting CuePlayback.exe (Windows only).
  CUEPLAYBACK_MAC_ARCH   macOS target: "arm64" (Apple Silicon) or "x86_64" (Intel). Default:
                         this Mac's CPU. Sets PyInstaller's target_arch (one native architecture,
                         universal libraries are thinned) and LSArchitecturePriority.
  CUEPLAYBACK_VERSION_FILE  Windows version resource (written by build_release.py).

Run it directly with:  pyinstaller --noconfirm cueplayback.spec
"""

import os
import platform
import shutil
import sys
from pathlib import Path

ROOT = Path(SPECPATH).resolve()  # noqa: F821 - provided by PyInstaller
sys.path.insert(0, str(ROOT / "src"))
from cueplayback import __app_name__, __org_domain__, __version__  # noqa: E402

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
ONEFILE = IS_WIN and os.environ.get("CUEPLAYBACK_ONEFILE") == "1"
BUNDLE_ID = "net.cueplayback.app"
MAC_ARCH = None
if IS_MAC:
    MAC_ARCH = os.environ.get("CUEPLAYBACK_MAC_ARCH") or (
        "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64")
    if MAC_ARCH not in ("arm64", "x86_64"):
        raise SystemExit(f"CUEPLAYBACK_MAC_ARCH must be arm64 or x86_64, not {MAC_ARCH!r}")
ICONS = ROOT / "assets" / "icons"

raw = os.environ.get("CUEPLAYBACK_BINARIES", "")
if raw:
    native = [Path(p) for p in raw.split(os.pathsep) if p]
else:
    native = [p for p in (ROOT / "assets" / "bin").glob("*") if p.is_file()]
missing = [str(p) for p in native if not p.is_file()]
if missing:
    raise SystemExit(f"Native binaries not found: {missing}")
if not any(p.name.lower().startswith(("libmpv", "mpv-")) for p in native):  # see is_mpv
    raise SystemExit("No libmpv in the bundle list: the app could not play anything. "
                     "Put libmpv-2.dll / libmpv.dylib in assets/bin/ or pass CUEPLAYBACK_BINARIES.")


def mac_libmpv_copies(libs):
    """libmpv under both of its names, for Contents/Frameworks/assets/bin and Contents/Frameworks.

    Homebrew ships libmpv.2.dylib plus a libmpv.dylib symlink; python-mpv asks ctypes for
    "libmpv.dylib" while the dylib's install name is libmpv.2.dylib, so the bundle carries real
    copies of both. PyInstaller follows each copy's dependencies (libav*, libplacebo, …),
    copies them into Contents/Frameworks and rewrites their /opt/homebrew and @rpath
    references to point inside the app; build_release.py checks that nothing points outside.
    """
    stage = ROOT / "build" / "libmpv-stage"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    out = []
    for lib in libs:
        real = lib.resolve()
        for name in ("libmpv.dylib", "libmpv.2.dylib"):
            copy = stage / name
            shutil.copy2(real, copy)
            copy.chmod(0o755)  # Homebrew installs it read-only; PyInstaller rewrites it in place
            out += [(str(copy), "assets/bin"), (str(copy), ".")]
        break  # one libmpv is enough
    return out


# Loaded by name at run time: utils/paths.py looks in Contents/Frameworks/assets/bin and
# Contents/Frameworks (macOS) or <bundle>/assets/bin first.
is_mpv = lambda p: p.name.lower().startswith(("libmpv", "mpv-"))  # noqa: E731
if IS_MAC:
    binaries = mac_libmpv_copies([p for p in native if is_mpv(p)])
    binaries += [(str(p), "assets/bin") for p in native if not is_mpv(p)]
else:
    binaries = [(str(p), "assets/bin") for p in native]
datas = [(str(p), "assets/icons") for p in sorted(ICONS.glob("*")) if p.is_file()]

a = Analysis(  # noqa: F821
    [str(ROOT / "src" / "cueplayback" / "main.py")],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=["mpv", "PySide6.QtPdf", "PySide6.QtSvg"],  # imported lazily
    excludes=[
        "tkinter", "pytest", "_pytest",
        # Large Qt modules CuePlayback never uses (PySide6's hooks follow imports,
        # this only guards against an accidental import pulling them in).
        "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.QtWebEngineQuick",
        "PySide6.Qt3DCore", "PySide6.QtQuick3D", "PySide6.QtCharts", "PySide6.QtDataVisualization",
        "PySide6.QtGraphs", "PySide6.QtMultimedia", "PySide6.QtDesigner", "PySide6.QtLocation",
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)  # noqa: F821

exe_icon = str(ICONS / ("cueplayback.ico" if IS_WIN else "cueplayback.icns"))
version_file = os.environ.get("CUEPLAYBACK_VERSION_FILE") if IS_WIN else None
common = dict(
    name=__app_name__,
    debug=False,
    strip=False,
    upx=False,  # UPX breaks Qt plugins and trips antivirus heuristics
    console=False,  # windowed: logs go to <user data>/logs/cueplayback.log
    disable_windowed_traceback=False,
    icon=exe_icon,
    version=version_file,
    codesign_identity=None,  # ad-hoc signing on macOS; see README for Developer ID
    entitlements_file=None,
    argv_emulation=False,  # main.py handles QEvent.FileOpen itself
    target_arch=MAC_ARCH,  # macOS: one native architecture per app (arm64 or x86_64)
)

if ONEFILE:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], runtime_tmpdir=None, **common)  # noqa: F821
else:
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, **common)  # noqa: F821
    coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name=__app_name__)  # noqa: F821
    if IS_MAC:
        app = BUNDLE(  # noqa: F821
            coll,
            name=f"{__app_name__}.app",
            icon=exe_icon,
            bundle_identifier=BUNDLE_ID,
            version=__version__,
            info_plist={
                "CFBundleName": __app_name__,
                "CFBundleDisplayName": __app_name__,
                "CFBundleShortVersionString": __version__,
                "CFBundleVersion": __version__,
                "CFBundleIdentifier": BUNDLE_ID,
                "LSMinimumSystemVersion": "12.0",
                # Native build for exactly one CPU: arm64 (Apple Silicon) or x86_64 (Intel).
                "LSArchitecturePriority": [MAC_ARCH],
                "LSApplicationCategoryType": "public.app-category.video",
                "NSHighResolutionCapable": True,
                "NSRequiresAquaSystemAppearance": False,  # follows Dark Mode
                "NSHumanReadableCopyright": f"© CuePlayback ({__org_domain__})",
                # The web confidence monitor listens on the local network.
                "NSLocalNetworkUsageDescription":
                    "CuePlayback serves countdown and playlist views to devices on your network.",
                # .cueplay show files: double-click opens them in CuePlayback.
                "UTExportedTypeDeclarations": [{
                    "UTTypeIdentifier": "net.cueplayback.show",
                    "UTTypeDescription": "CuePlayback Show",
                    "UTTypeConformsTo": ["public.json", "public.data"],
                    "UTTypeIconFile": "cueplayback.icns",
                    "UTTypeTagSpecification": {"public.filename-extension": ["cueplay"],
                                               "public.mime-type": ["application/x-cueplayback-show"]},
                }],
                "CFBundleDocumentTypes": [{
                    "CFBundleTypeName": "CuePlayback Show",
                    "CFBundleTypeRole": "Editor",
                    "LSHandlerRank": "Owner",
                    "LSItemContentTypes": ["net.cueplayback.show"],
                    "CFBundleTypeIconFile": "cueplayback.icns",
                }],
            },
        )
