"""Build a standalone CuePlayback release with PyInstaller.

    python scripts/build_release.py                       # this platform, default options
    python scripts/build_release.py --ffmpeg-dir C:/ffmpeg/bin
    python scripts/build_release.py --tag v1.0.0          # CI: fail unless the tag matches the version

Windows produces ``dist/CuePlayback/`` (folder build), ``dist/CuePlayback-Windows-x64.zip``
and, unless ``--no-onefile``, a single-file ``dist/CuePlayback.exe``.
macOS produces ``dist/CuePlayback.app`` and ``dist/CuePlayback-macOS.dmg``.

Native binaries bundled into ``assets/bin`` inside the app:
  * libmpv: ``--mpv-lib`` (default: Windows, the one the app itself would load, e.g.
    assets/bin/libmpv-2.dll; macOS, Homebrew's /opt/homebrew/opt/mpv/lib or /usr/local/opt/mpv/lib).
    On macOS it is bundled as libmpv.dylib and libmpv.2.dylib in Contents/Frameworks/assets/bin
    and Contents/Frameworks, with every dependent dylib copied in and relinked (checked by
    check_mac_bundle)
  * ffmpeg + ffprobe (thumbnails, waveforms, media info): ``--ffmpeg-dir`` (default: next to
    libmpv in assets/bin, else Homebrew's ffmpeg on macOS); ``--no-ffmpeg`` skips them.
    For a *shared* ffmpeg build every DLL in that folder is bundled too.

After building, the app is launched with ``--smoke-test`` from a temporary folder with a
minimal PATH, so it can only work if everything it needs is inside the bundle.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cueplayback import __app_name__, __version__  # noqa: E402

IS_WIN = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
DIST = ROOT / "dist"
WORK = ROOT / "build"
WIN_ZIP = "CuePlayback-Windows-x64.zip"
MAC_DMG = "CuePlayback-macOS.dmg"


def log(msg: str) -> None:
    print(f"[build] {msg}", flush=True)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    log("$ " + " ".join(str(c) for c in cmd))
    return subprocess.run([str(c) for c in cmd], check=True, **kw)


# --------------------------------------------------------------------------- #
# Version
# --------------------------------------------------------------------------- #
def pyproject_version() -> str:
    m = re.search(r'^version\s*=\s*"([^"]+)"', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M)
    return m.group(1) if m else ""


def check_version(tag: str | None) -> None:
    if pyproject_version() != __version__:
        raise SystemExit(f"Version mismatch: pyproject.toml {pyproject_version()} vs __init__ {__version__}")
    if tag:
        tag = tag.removeprefix("refs/tags/")
        if tag != f"v{__version__}":
            raise SystemExit(f"Tag {tag} does not match the app version v{__version__} "
                             "(bump __version__ in src/cueplayback/__init__.py and pyproject.toml)")
    log(f"{__app_name__} {__version__}")


def write_version_file(path: Path) -> Path:
    """Windows VERSIONINFO resource (Explorer > Properties > Details)."""
    nums = [int(x) for x in re.findall(r"\d+", __version__)[:3]] + [0, 0, 0, 0]
    v = tuple(nums[:4])
    path.write_text(f"""# UTF-8
VSVersionInfo(
  ffi=FixedFileInfo(filevers={v}, prodvers={v}, mask=0x3f, flags=0x0, OS=0x40004,
                    fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'CuePlayback'),
      StringStruct('FileDescription', 'CuePlayback live-event media playback'),
      StringStruct('FileVersion', '{__version__}'),
      StringStruct('InternalName', 'CuePlayback'),
      StringStruct('OriginalFilename', 'CuePlayback.exe'),
      StringStruct('ProductName', 'CuePlayback'),
      StringStruct('ProductVersion', '{__version__}'),
      StringStruct('LegalCopyright', 'CuePlayback (cueplayback.net)')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
""", encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Native binaries
# --------------------------------------------------------------------------- #
def brew_prefix(formula: str = "") -> Path | None:
    brew = shutil.which("brew")
    if not brew:
        return None
    out = subprocess.run([brew, "--prefix", *([formula] if formula else [])], capture_output=True, text=True)
    return Path(out.stdout.strip()) if out.returncode == 0 and out.stdout.strip() else None


HOMEBREW_MPV_LIBS = (Path("/opt/homebrew/opt/mpv/lib"), Path("/usr/local/opt/mpv/lib"))
MAC_LIBMPV_NAMES = ("libmpv.dylib", "libmpv.2.dylib")


def homebrew_libmpv() -> Path | None:
    """Homebrew's libmpv (Apple silicon, then Intel prefix, then whatever ``brew --prefix`` says)."""
    folders = list(HOMEBREW_MPV_LIBS)
    prefix = brew_prefix("mpv")
    if prefix:
        folders.append(prefix / "lib")
    for folder in folders:
        for name in MAC_LIBMPV_NAMES:
            if (folder / name).is_file():
                return folder / name
    return None


def find_mpv_lib(explicit: str | None) -> Path:
    if explicit:
        lib = Path(explicit)
    else:
        from cueplayback.utils.paths import find_libmpv  # noqa: PLC0415

        lib = (homebrew_libmpv() or find_libmpv()) if IS_MAC else find_libmpv()
    if lib is None or not lib.is_file():
        hint = "brew install mpv, " if IS_MAC else ""
        raise SystemExit(f"libmpv not found: {hint}put it in assets/bin/ or pass --mpv-lib")
    # Homebrew's libmpv.dylib is a symlink to libmpv.2.dylib: pass the real file. The spec
    # bundles it as both libmpv.dylib and libmpv.2.dylib (see mac_libmpv_copies there).
    return lib.resolve()


def find_ffmpeg_tools(ffmpeg_dir: str | None, mpv_lib: Path) -> list[Path]:
    exe = ".exe" if IS_WIN else ""
    candidates = [Path(ffmpeg_dir)] if ffmpeg_dir else [mpv_lib.parent, ROOT / "assets" / "bin"]
    if not ffmpeg_dir and IS_MAC and brew_prefix("ffmpeg"):
        candidates.append(brew_prefix("ffmpeg") / "bin")
    for folder in candidates:
        tools = [folder / f"ffmpeg{exe}", folder / f"ffprobe{exe}"]
        if all(t.is_file() for t in tools):
            tools = [t.resolve() for t in tools]  # WinGet / Homebrew links -> real files
            if IS_WIN:  # shared builds: avcodec-*.dll etc. next to the exes
                tools += sorted(p.resolve() for p in tools[0].parent.glob("*.dll"))
            return tools
    if ffmpeg_dir:
        raise SystemExit(f"ffmpeg / ffprobe not found in {ffmpeg_dir}")
    raise SystemExit("ffmpeg / ffprobe not found next to libmpv: pass --ffmpeg-dir, or --no-ffmpeg "
                     "to build without thumbnails, waveforms and media info")


# --------------------------------------------------------------------------- #
# PyInstaller
# --------------------------------------------------------------------------- #
def pyinstaller(binaries: list[Path], onefile: bool, distpath: Path, version_file: Path | None) -> None:
    env = dict(os.environ, CUEPLAYBACK_BINARIES=os.pathsep.join(str(b) for b in binaries),
               CUEPLAYBACK_ONEFILE="1" if onefile else "0")
    if version_file:
        env["CUEPLAYBACK_VERSION_FILE"] = str(version_file)
    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--log-level", "WARN",
         "--distpath", distpath, "--workpath", WORK / ("pyi-onefile" if onefile else "pyi"),
         ROOT / "cueplayback.spec"], env=env, cwd=ROOT)


def smoke_test(executable: Path) -> str:
    """Launch the built app from an empty folder with a bare PATH; it must find everything inside."""
    with tempfile.TemporaryDirectory(prefix="cueplayback-smoke-") as tmp:
        report = Path(tmp) / "report.txt"
        if IS_WIN:
            sysroot = os.environ.get("SystemRoot", r"C:\Windows")
            path = os.pathsep.join([str(Path(sysroot) / "System32"), sysroot])
        else:
            path = "/usr/bin:/bin:/usr/sbin:/sbin"
        keep = ("SystemRoot", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA",
                "HOME", "USER", "LOGNAME", "TMPDIR", "DISPLAY", "QT_QPA_PLATFORM", "QT_OPENGL",
                "HOMEDRIVE", "HOMEPATH", "USERNAME", "COMPUTERNAME", "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE")
        env = {k: v for k, v in os.environ.items() if k in keep}
        env.update(PATH=path, CUEPLAYBACK_SMOKE_REPORT=str(report))
        log(f"smoke test: {executable}")
        proc = subprocess.run([str(executable), "--smoke-test"], cwd=tmp, env=env, timeout=180,
                              capture_output=True, text=True)
        text = report.read_text(encoding="utf-8") if report.is_file() else ""
        print(text or proc.stdout + proc.stderr, flush=True)
        if proc.returncode != 0 or "libmpv available: True" not in text:
            raise SystemExit(f"Smoke test failed (exit {proc.returncode})")
        bundle_root = str(executable.resolve().parents[2 if IS_MAC else 0]).lower()
        for line in text.splitlines():
            if "libmpv available" in line and bundle_root not in line.lower() and "_mei" not in line.lower():
                raise SystemExit(f"libmpv was loaded from outside the bundle: {line}")
        return text


# --------------------------------------------------------------------------- #
# Packaging
# --------------------------------------------------------------------------- #
def zip_folder(folder: Path, target: Path) -> None:
    target.unlink(missing_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for f in sorted(folder.rglob("*")):
            if f.is_file():
                zf.write(f, Path(folder.name) / f.relative_to(folder))
    log(f"wrote {target.relative_to(ROOT)} ({target.stat().st_size / 1e6:.1f} MB)")


def check_mac_bundle(app: Path) -> None:
    """The bundle must carry libmpv under both names, in Frameworks/assets/bin and Frameworks,
    and every Mach-O in it must reference only system libraries or files inside the bundle."""
    frameworks = app / "Contents" / "Frameworks"
    missing = [str(d / n) for d in (frameworks / "assets" / "bin", frameworks) for n in MAC_LIBMPV_NAMES
               if not (d / n).is_file()]
    if missing:
        raise SystemExit("libmpv missing from the bundle:\n  " + "\n  ".join(missing))
    bundled = {f.name for f in app.rglob("*")}
    bad = []
    for f in app.rglob("*"):
        if not f.is_file() or f.is_symlink():
            continue
        with f.open("rb") as fh:
            magic = fh.read(4)
        if magic not in (b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe"):
            continue
        out = subprocess.run(["otool", "-L", str(f)], capture_output=True, text=True).stdout
        for line in out.splitlines()[1:]:
            ref = line.strip().split(" (")[0]
            if ref.startswith(("/opt/homebrew", "/usr/local", "/opt/local")):
                bad.append(f"{f.relative_to(app)} -> {ref}")
            elif ref.startswith("@rpath/") and Path(ref).name not in bundled:
                bad.append(f"{f.relative_to(app)} -> {ref} (not in the bundle)")
    if bad:
        raise SystemExit("Bundle still links to libraries outside the app:\n  " + "\n  ".join(bad[:40]))
    log("all Mach-O references are inside the bundle or the system")


def make_dmg(app: Path, target: Path) -> None:
    target.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory(prefix="cueplayback-dmg-") as tmp:
        stage = Path(tmp) / __app_name__
        stage.mkdir()
        run(["ditto", app, stage / app.name])  # keeps symlinks, permissions and signatures
        (stage / "Applications").symlink_to("/Applications")
        run(["hdiutil", "create", "-volname", __app_name__, "-srcfolder", stage, "-ov", "-format", "UDZO",
             "-fs", "HFS+", target])
    log(f"wrote {target.relative_to(ROOT)} ({target.stat().st_size / 1e6:.1f} MB)")


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--tag", help="release tag (e.g. v1.0.0 or refs/tags/v1.0.0): must match the version")
    ap.add_argument("--mpv-lib", help="libmpv to bundle")
    ap.add_argument("--ffmpeg-dir", help="folder with ffmpeg + ffprobe to bundle")
    ap.add_argument("--no-ffmpeg", action="store_true", help="bundle no ffmpeg / ffprobe")
    ap.add_argument("--no-onefile", action="store_true", help="Windows: skip the single-file CuePlayback.exe")
    ap.add_argument("--skip-smoke-test", action="store_true")
    args = ap.parse_args(argv)
    if not (IS_WIN or IS_MAC):
        raise SystemExit("Release builds are made on Windows or macOS")

    check_version(args.tag)
    mpv_lib = find_mpv_lib(args.mpv_lib)
    binaries = [mpv_lib] + ([] if args.no_ffmpeg else find_ffmpeg_tools(args.ffmpeg_dir, mpv_lib))
    for b in binaries:
        log(f"bundling {b.name}  <- {b}")
    WORK.mkdir(exist_ok=True)
    DIST.mkdir(exist_ok=True)

    if IS_WIN:
        version_file = write_version_file(WORK / "version_info.txt")
        pyinstaller(binaries, False, DIST, version_file)
        folder = DIST / __app_name__
        if not args.skip_smoke_test:
            smoke_test(folder / f"{__app_name__}.exe")
        zip_folder(folder, DIST / WIN_ZIP)
        if not args.no_onefile:
            pyinstaller(binaries, True, WORK / "onefile-dist", version_file)
            single = DIST / f"{__app_name__}.exe"
            single.unlink(missing_ok=True)
            shutil.move(str(WORK / "onefile-dist" / f"{__app_name__}.exe"), single)
            log(f"wrote {single.relative_to(ROOT)} ({single.stat().st_size / 1e6:.1f} MB)")
            if not args.skip_smoke_test:
                smoke_test(single)
    else:
        pyinstaller(binaries, False, DIST, None)
        app = DIST / f"{__app_name__}.app"
        check_mac_bundle(app)
        run(["codesign", "--verify", "--deep", "--strict", app])
        if not args.skip_smoke_test:
            smoke_test(app / "Contents" / "MacOS" / __app_name__)
        make_dmg(app, DIST / MAC_DMG)
    log("done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
