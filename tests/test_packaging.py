"""Phase 6 packaging: PyInstaller spec, release script, CI workflow and frozen-app behaviour."""

from __future__ import annotations

import logging
import os
import re
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QObject  # noqa: E402
from PySide6.QtGui import QFileOpenEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cueplayback import __version__  # noqa: E402
from cueplayback import main as app_main  # noqa: E402
from cueplayback.utils import paths  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import build_release  # noqa: E402
import fetch_windows_deps  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


# --------------------------------------------------------------------------- #
# Spec / metadata
# --------------------------------------------------------------------------- #
def test_spec_bundles_icons_libmpv_and_mac_metadata():
    spec = (ROOT / "cueplayback.spec").read_text(encoding="utf-8")
    assert 'BUNDLE_ID = "net.cueplayback.app"' in spec and "bundle_identifier=BUNDLE_ID" in spec
    assert '"cueplayback.ico" if IS_WIN else "cueplayback.icns"' in spec
    assert '(str(p), "assets/icons")' in spec and '(str(p), "assets/bin")' in spec
    assert "No libmpv in the bundle list" in spec  # refuses to build a player that can't play
    for key in ("CFBundleDocumentTypes", "UTExportedTypeDeclarations", '"cueplay"', "net.cueplayback.show",
                "CFBundleShortVersionString", "NSHighResolutionCapable"):
        assert key in spec, key
    assert "console=False" in spec and "upx=False" in spec and "argv_emulation=False" in spec
    for icon in ("cueplayback.ico", "cueplayback.icns"):
        assert (ROOT / "assets" / "icons" / icon).is_file()


def test_build_output_is_gitignored():
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "build/" in ignored and "dist/" in ignored and "assets/bin/" in ignored


def test_versions_agree_and_tag_is_checked():
    assert build_release.pyproject_version() == __version__
    build_release.check_version(f"v{__version__}")
    build_release.check_version(f"refs/tags/v{__version__}")
    build_release.check_version(None)
    with pytest.raises(SystemExit):
        build_release.check_version("v0.0.1")


def test_windows_version_resource(tmp_path):
    text = build_release.write_version_file(tmp_path / "v.txt").read_text(encoding="utf-8")
    nums = tuple(int(x) for x in __version__.split(".")[:3]) + (0,)
    assert f"filevers={nums}" in text and f"StringStruct('ProductVersion', '{__version__}')" in text
    assert "StringStruct('OriginalFilename', 'CuePlayback.exe')" in text


def test_dependency_asset_patterns():
    names = ["mpv-dev-aarch64-20261210-git-afd386480c.7z", "mpv-dev-x86_64-v3-20261210-git-afd386480c.7z",
             "mpv-dev-x86_64-20261210-git-afd386480c.7z", "mpv-x86_64-20261210-git-afd386480c.7z"]
    assert [n for n in names if fetch_windows_deps.MPV_ASSET.match(n)] == ["mpv-dev-x86_64-20261210-git-afd386480c.7z"]
    ff = ["ffmpeg-n8.1-latest-win64-lgpl-shared-8.1.zip", "ffmpeg-n9.1-latest-win64-gpl-shared-9.1.zip",
          "ffmpeg-n9.1-latest-win64-lgpl-9.1.zip", "ffmpeg-master-latest-win64-lgpl-shared.zip",
          "ffmpeg-n9.1-latest-win64-lgpl-shared-9.1.zip", "ffmpeg-n9.1-latest-winarm64-lgpl-shared-9.1.zip"]
    assert [n for n in ff if fetch_windows_deps.FFMPEG_ASSET.match(n)] == [
        "ffmpeg-n8.1-latest-win64-lgpl-shared-8.1.zip", "ffmpeg-n9.1-latest-win64-lgpl-shared-9.1.zip"]


def workflow_jobs(text: str) -> dict[str, str]:
    """Split the workflow's ``jobs:`` section into {job id: job body} (2-space job keys)."""
    jobs = text.split("\njobs:\n", 1)[1]
    parts = re.split(r"^  ([A-Za-z0-9_-]+):\n", jobs, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2]))


def test_release_workflow_shape():
    wf = (ROOT / ".github" / "workflows" / "build-release.yml").read_text(encoding="utf-8")
    for needle in ('tags: ["v*"]', "workflow_dispatch:", "brew install mpv", "python -m pytest",
                   "scripts/fetch_windows_deps.py", "scripts/build_release.py"):
        assert needle in wf, needle
    assert "secrets." in wf and wf.count("secrets.") == wf.count("secrets.GITHUB_TOKEN")  # no other secrets

    jobs = workflow_jobs(wf)
    assert set(jobs) == {"build-windows", "build-macos", "release", "release-macos"}
    assert "runs-on: windows-latest" in jobs["build-windows"]
    # Intel image: the hosted arm64 pools time out in the queue; Rosetta 2 runs it on Apple Silicon.
    assert "runs-on: macos-15-intel\n" in jobs["build-macos"]


def test_macos_homebrew_cannot_stall_the_build():
    mac = workflow_jobs((ROOT / ".github" / "workflows" / "build-release.yml").read_text(encoding="utf-8"))["build-macos"]
    assert "    timeout-minutes: 20\n" in mac  # job cap, not the old 60
    for var in ("NONINTERACTIVE", "HOMEBREW_NO_AUTO_UPDATE", "HOMEBREW_NO_INSTALL_CLEANUP",
                "HOMEBREW_NO_INSTALLED_DEPENDENTS_CHECK", "HOMEBREW_NO_ANALYTICS"):
        assert f'      {var}: "1"\n' in mac, var
    assert "brew install --overwrite mpv </dev/null" in mac  # link conflicts in /usr/local, no stdin
    commands = [ln for ln in mac.splitlines() if "brew " in ln and not ln.lstrip().startswith("#")]
    assert any("brew link --overwrite" in ln for ln in commands)
    assert not any("--force" in ln for ln in commands)  # keg-only formulae stay unlinked
    step = mac.split("- name: Install mpv", 1)[1].split("- name:", 1)[0]
    assert "timeout-minutes: 12" in step
    assert 'test -f "$MPV_LIB"' in step and '"$FFMPEG_BIN/ffprobe"' in step


def test_macos_outage_never_blocks_the_windows_release():
    jobs = workflow_jobs((ROOT / ".github" / "workflows" / "build-release.yml").read_text(encoding="utf-8"))
    win, mac = jobs["release"], jobs["release-macos"]

    # The Windows release waits only for the Windows build...
    assert "needs: [build-windows]\n" in win and "build-macos" not in win
    assert "!cancelled()" in win and "needs.build-windows.result == 'success'" in win
    assert "github.ref_type == 'tag'" in win and "startsWith(github.ref_name, 'v')" in win
    # ...and the DMG is added to that same release only when the macOS build succeeds
    # (a re-run of build-macos re-runs this dependent job too).
    assert "needs: [build-macos, release]" in mac
    assert "needs.build-macos.result == 'success'" in mac and "needs.release.result == 'success'" in mac

    for body, files in ((win, ["CuePlayback-Windows-x64.zip", "CuePlayback.exe", "SHA256SUMS-Windows.txt"]),
                        (mac, ["CuePlayback-macOS.dmg", "SHA256SUMS-macOS.txt"])):
        assert "contents: write" in body
        # Third-party action with write access: pinned to a full commit, updating in place.
        assert re.search(r"uses: softprops/action-gh-release@[0-9a-f]{40}  # v2\.", body)
        assert "tag_name: ${{ github.ref_name }}" in body and "overwrite_files: true" in body
        assert "fail_on_unmatched_files: true" in body
        for f in files:
            assert f"artifacts/{f}" in body, f
    assert "CuePlayback-macOS.dmg" not in win and "CuePlayback.exe" not in mac


# --------------------------------------------------------------------------- #
# Frozen path resolution
# --------------------------------------------------------------------------- #
def test_frozen_bundle_paths(monkeypatch, tmp_path):
    meipass = tmp_path / "CuePlayback" / "_internal"
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "CuePlayback" / "CuePlayback.exe"))
    assert paths.is_frozen()
    assert paths.bundle_dir() == meipass
    assert paths.assets_dir() == meipass / "assets" and paths.bin_dir() == meipass / "assets" / "bin"
    dirs = paths._candidate_dirs()
    assert dirs[0] == meipass / "assets" / "bin"  # bundled libmpv / ffmpeg win over PATH
    assert (tmp_path / "CuePlayback").resolve() in [d.resolve() for d in dirs[:5]]  # folder of the exe
    (meipass / "assets" / "bin").mkdir(parents=True)
    exe = "ffprobe.exe" if paths.IS_WINDOWS else "ffprobe"
    (meipass / "assets" / "bin" / exe).write_bytes(b"")
    assert paths.find_executable("ffprobe") == meipass / "assets" / "bin" / exe


def test_mac_app_frameworks_folder_is_searched(monkeypatch, tmp_path):
    macos = tmp_path / "CuePlayback.app" / "Contents" / "MacOS"
    monkeypatch.setattr(sys, "_MEIPASS", str(macos.parent / "Frameworks"), raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(macos / "CuePlayback"))
    monkeypatch.setattr(paths, "IS_MACOS", True)
    monkeypatch.setattr(paths, "IS_WINDOWS", False)
    dirs = [d.resolve() for d in paths._candidate_dirs()]
    frameworks = (macos.parent / "Frameworks").resolve()
    assert dirs[:2] == [frameworks / "assets" / "bin", frameworks]  # before Homebrew / PATH
    assert "libmpv.2.dylib" in paths.libmpv_filenames()  # the name Homebrew's real file has
    # Only libmpv.2.dylib in assets/bin (an older bundle): still found, not "not installed".
    (frameworks / "assets" / "bin").mkdir(parents=True)
    (frameworks / "assets" / "bin" / "libmpv.2.dylib").write_bytes(b"")
    assert paths.find_libmpv() == frameworks / "assets" / "bin" / "libmpv.2.dylib"
    (frameworks / "libmpv.dylib").write_bytes(b"")
    assert paths.find_libmpv() == frameworks / "assets" / "bin" / "libmpv.2.dylib"


def test_python_mpv_binds_to_the_found_library(tmp_path):
    """python-mpv's ctypes.util.find_library("mpv") must return the exact file found, even
    when only libmpv.2.dylib exists (the "Cannot find libmpv in the usual places" bug)."""
    import ctypes.util

    lib = tmp_path / "libmpv.2.dylib"
    original = ctypes.util.find_library
    with paths._find_library_returns(lib):
        assert ctypes.util.find_library("mpv") == str(lib)
        assert ctypes.util.find_library("libmpv-2.dll") == str(lib)
        assert ctypes.util.find_library("c") == original("c")  # other names fall through
    assert ctypes.util.find_library is original


def test_spec_bundles_both_libmpv_names_on_macos():
    spec = (ROOT / "cueplayback.spec").read_text(encoding="utf-8")
    assert '("libmpv.dylib", "libmpv.2.dylib")' in spec
    assert '(str(copy), "assets/bin"), (str(copy), ".")' in spec  # Frameworks/assets/bin + Frameworks
    assert build_release.MAC_LIBMPV_NAMES == ("libmpv.dylib", "libmpv.2.dylib")
    assert build_release.HOMEBREW_MPV_LIBS[0] == Path("/opt/homebrew/opt/mpv/lib")


def test_user_cache_locations(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "IS_WINDOWS", True)
    monkeypatch.setattr(paths, "IS_MACOS", False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    assert paths.user_data_dir() == tmp_path / "Roaming" / "CuePlayback"
    assert paths.log_dir() == tmp_path / "Roaming" / "CuePlayback" / "logs"
    monkeypatch.setattr(paths, "IS_WINDOWS", False)
    monkeypatch.setattr(paths, "IS_MACOS", True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert paths.user_data_dir() == tmp_path / "Library" / "Application Support" / "CuePlayback"


# --------------------------------------------------------------------------- #
# Frozen-app startup behaviour
# --------------------------------------------------------------------------- #
def test_packaged_app_logs_to_file_without_console(monkeypatch, tmp_path):
    root = logging.getLogger()
    saved = root.handlers[:], root.level
    monkeypatch.setattr(sys, "stderr", None)  # a windowed exe has no console
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(paths, "log_dir", lambda: tmp_path / "logs")
    try:
        app_main._configure_logging()
        logging.getLogger("cueplayback").info("hello from the packaged app")
        for h in root.handlers:
            h.flush()
        assert "hello from the packaged app" in (tmp_path / "logs" / "cueplayback.log").read_text(encoding="utf-8")
        assert not any(type(h) is logging.StreamHandler for h in root.handlers)
    finally:
        for h in root.handlers:
            h.close()
        root.handlers[:] = saved[0]
        root.setLevel(saved[1])


def test_file_args_skip_options_and_mac_psn(tmp_path):
    show = tmp_path / "Gala.cueplay"
    args = app_main._file_args(["CuePlayback", "-psn_0_12345", "--no-single-instance", str(show)])
    assert args == [str(show.resolve())]


def test_mac_file_open_events_are_collected(app):
    f = app_main.FileOpenFilter()
    seen = []
    f.fileOpened.connect(seen.append)
    target = QObject()
    assert f.eventFilter(target, QFileOpenEvent("/Shows/Gala.cueplay"))
    assert f.pending == ["/Shows/Gala.cueplay"] and seen == ["/Shows/Gala.cueplay"]
    assert not f.eventFilter(target, QEvent(QEvent.Type.Show))
