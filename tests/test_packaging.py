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
    assert set(jobs) == {"tag", "build-windows", "build-macos", "release", "release-macos"}
    assert "runs-on: windows-latest" in jobs["build-windows"]
    code = "\n".join(ln.split("#", 1)[0] for ln in wf.splitlines())
    assert "macos-latest" not in code  # its pool timed out queued jobs: arm64 is pinned
    # One native build per Mac CPU, each on a runner of that architecture.
    mac = jobs["build-macos"]
    assert "runs-on: ${{ matrix.runner }}\n" in mac and "fail-fast: false" in mac
    assert "- arch: arm64\n            runner: macos-15\n            libs: homebrew\n" in mac
    assert "- arch: x86_64\n            runner: macos-15-intel\n            libs: conda-forge\n" in mac
    assert 'test "$(uname -m)" = "${{ matrix.arch }}"' in mac  # the runner really is that CPU
    assert "python -m pytest" in mac
    assert 'build_release.py --arch "${{ matrix.arch }}"' in mac
    assert '--mpv-lib "$MPV_LIB" --ffmpeg-dir "$FFMPEG_BIN"' in mac  # whichever source installed them


def _mac_step(mac: str, name: str) -> str:
    return mac.split(f"- name: {name}", 1)[1].split("\n      - ", 1)[0]


def test_macos_libraries_are_checked_for_the_runner_architecture():
    mac = workflow_jobs((ROOT / ".github" / "workflows" / "build-release.yml").read_text(encoding="utf-8"))["build-macos"]
    step = _mac_step(mac, "libmpv and ffmpeg are ${{ matrix.arch }}")
    assert "if:" not in step.split("run:", 1)[0]  # both sources, every architecture
    assert 'test -f "$MPV_LIB"' in step and '"$FFMPEG_BIN/ffprobe"' in step
    assert 'for f in "$MPV_LIB" "$FFMPEG_BIN/ffmpeg" "$FFMPEG_BIN/ffprobe"; do' in step
    assert 'file "$real"' in step and 'test "$(lipo -archs "$real")" = "${{ matrix.arch }}"' in step
    # It runs after either install step and before the tests and the build.
    order = [mac.index(f"- name: {n}") for n in ("Install mpv (libmpv + ffmpeg) with Homebrew",
                                                  "Install prebuilt mpv (libmpv + ffmpeg) from conda-forge",
                                                  "libmpv and ffmpeg are ${{ matrix.arch }}", "Run tests",
                                                  "Build CuePlayback.app and DMG")]
    assert order == sorted(order)


def test_intel_mac_uses_prebuilt_conda_forge_libraries():
    """Homebrew has no Intel bottles any more (it compiled ffmpeg and timed out): the x86_64
    build takes prebuilt osx-64 mpv + ffmpeg from conda-forge, and only that build does."""
    mac = workflow_jobs((ROOT / ".github" / "workflows" / "build-release.yml").read_text(encoding="utf-8"))["build-macos"]
    conda = _mac_step(mac, "Install prebuilt mpv (libmpv + ffmpeg) from conda-forge")
    assert "if: ${{ matrix.libs == 'conda-forge' }}" in conda and "timeout-minutes: 10" in conda
    # The static binary straight from GitHub releases: no API lookup, no archive to unpack.
    url = "https://github.com/mamba-org/micromamba-releases/releases/latest/download/micromamba-osx-64"
    assert f'curl -fsSL --retry 3 {url} -o "$MM"' in conda and 'chmod +x "$MM"' in conda
    assert "micro.mamba.pm" not in conda and "tar " not in conda
    # Newest osx-64 build of mpv (no version pin), conda-forge only, all output in the log.
    assert ('"$MM" create -y -v -p "$ENV_DIR" --platform osx-64 -c conda-forge --override-channels '
            'mpv ffmpeg </dev/null 2>&1 || status=$?') in conda
    assert "--quiet" not in conda and "MPV_CONDA_VERSION" not in mac and "mpv=" not in conda
    # If micromamba fails, the runner image's Miniconda, still conda-forge only.
    assert '"$CONDA/bin/conda" create -y -p "$ENV_DIR" -c conda-forge --override-channels mpv ffmpeg' in conda
    assert "::error::micromamba failed" in conda and "exit 1" in conda
    # deps.txt from conda's per-package records, not `micromamba list --json`.
    assert 'python - "$ENV_DIR/conda-meta" > deps.txt' in conda and "list --json" not in conda
    assert 'MPV_LIB="$ENV_DIR/lib/libmpv.dylib"' in conda and '[ -e "$MPV_LIB" ] || MPV_LIB="$ENV_DIR/lib/libmpv.2.dylib"' in conda
    assert 'echo "MPV_LIB=$MPV_LIB"' in conda and 'echo "FFMPEG_BIN=$ENV_DIR/bin"' in conda
    assert 'echo "MPV_PREFIX=$ENV_DIR"' in conda and "> deps.txt" in conda
    assert "brew " not in conda
    brew = _mac_step(mac, "Install mpv (libmpv + ffmpeg) with Homebrew")
    assert "if: ${{ matrix.libs == 'homebrew' }}" in brew
    assert 'echo "MPV_LIB=$(brew --prefix mpv)/lib/libmpv.dylib"' in brew


def test_macos_build_proves_libmpv_loads_from_the_app():
    mac = workflow_jobs((ROOT / ".github" / "workflows" / "build-release.yml").read_text(encoding="utf-8"))["build-macos"]
    step = mac.split("- name: libmpv loads from inside the app only", 1)[1].split("- uses:", 1)[0]
    assert "env -i" in step and "DYLD_PRINT_LIBRARIES=1" in step and "--smoke-test" in step
    assert "CuePlayback.app/Contents/Frameworks/assets/bin/libmpv" in step
    assert 'grep -E "(/opt/homebrew|/usr/local|/opt/local)/" dyld.txt' in step and "exit 1" in step
    assert 'grep -F "$MPV_PREFIX/" dyld.txt' in step  # nor from the conda-forge env / Homebrew prefix
    assert 'shasum -a 256 -c "SHA256SUMS-macOS-${{ matrix.arch }}.txt"' in step
    upload = mac.split("actions/upload-artifact", 1)[1]
    assert "name: CuePlayback-macOS-${{ matrix.arch }}\n" in upload
    for f in ("CuePlayback-macOS-${{ matrix.arch }}.dmg", "SHA256SUMS-macOS-${{ matrix.arch }}.txt"):
        assert f"dist/{f}" in upload, f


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
    step = _mac_step(mac, "Install mpv (libmpv + ffmpeg) with Homebrew")
    assert "timeout-minutes: 12" in step


def test_macos_outage_never_blocks_the_windows_release():
    jobs = workflow_jobs((ROOT / ".github" / "workflows" / "build-release.yml").read_text(encoding="utf-8"))
    win, mac = jobs["release"], jobs["release-macos"]

    # The Windows release waits only for the Windows build...
    assert "needs: [tag, build-windows]\n" in win and "build-macos" not in win
    assert "!cancelled()" in win and "needs.build-windows.result == 'success'" in win
    assert "startsWith(needs.tag.outputs.tag, 'v')" in win
    # ...and the DMG is added to that same release only when the macOS build succeeds
    # (a re-run of build-macos re-runs this dependent job too).
    assert "needs: [tag, build-macos, release]" in mac and "needs.release.result == 'success'" in mac
    # One leg per architecture; a leg publishes only if its own build produced an artifact, so a
    # failed Intel build never holds back the Apple Silicon DMG (or the other way round).
    assert "arch: [arm64, x86_64]" in mac and "fail-fast: false" in mac
    assert "needs.build-macos.result != 'skipped'" in mac
    assert "name: CuePlayback-macOS-${{ matrix.arch }}\n" in mac and "continue-on-error: true" in mac
    assert mac.count("if: ${{ steps.download.outcome == 'success' }}") == 2

    mac_files = ["CuePlayback-macOS-${{ matrix.arch }}.dmg", "SHA256SUMS-macOS-${{ matrix.arch }}.txt"]
    for body, files in ((win, ["CuePlayback-Windows-x64.zip", "CuePlayback.exe", "SHA256SUMS-Windows.txt"]),
                        (mac, mac_files)):
        assert "contents: write" in body
        # Third-party action with write access: pinned to a full commit, updating in place.
        assert re.search(r"uses: softprops/action-gh-release@[0-9a-f]{40}  # v2\.", body)
        assert "tag_name: ${{ needs.tag.outputs.tag }}" in body and "overwrite_files: true" in body
        assert "fail_on_unmatched_files: true" in body
        for f in files:
            assert f"artifacts/{f}" in body, f
    assert "CuePlayback-macOS" not in win and "CuePlayback.exe" not in mac
    assert "CuePlayback-macOS.dmg" not in mac  # no architecture-less DMG any more


def test_release_can_be_rerun_for_an_existing_tag():
    """"Run workflow" with a tag rebuilds that tag's code and updates its release, so a
    platform that failed can ship without a new version number."""
    wf = (ROOT / ".github" / "workflows" / "build-release.yml").read_text(encoding="utf-8")
    head = wf.split("\njobs:\n", 1)[0]
    assert "workflow_dispatch:\n    inputs:\n      tag:\n" in head
    assert "required: false" in head and "type: string" in head
    # A manual run for a tag shares the tag's queue (never cancelling it).
    assert "group: build-release-${{ inputs.tag && format('refs/tags/{0}', inputs.tag) || github.ref }}" in head
    assert "cancel-in-progress: false" in head
    jobs = workflow_jobs(wf)
    tag = jobs["tag"]
    assert "INPUT_TAG: ${{ inputs.tag }}" in tag  # via env, never spliced into the script
    assert '"$GITHUB_EVENT_NAME" = "workflow_dispatch" ] && [ -n "$INPUT_TAG" ]' in tag
    assert '"$GITHUB_REF_TYPE" = "tag" ]; then\n            TAG="$GITHUB_REF_NAME"' in tag
    assert 'git ls-remote --exit-code --tags "$REPO_URL" "refs/tags/$TAG"' in tag  # it must exist
    assert "^v[0-9]+" in tag and 'echo "ref=refs/tags/$TAG"' in tag
    for name in ("build-windows", "build-macos"):
        body = jobs[name]
        assert "needs: [tag]" in body, name
        assert "uses: actions/checkout@v4\n        with:\n          ref: ${{ needs.tag.outputs.ref }}\n" in body, name
        assert "RELEASE_TAG: ${{ needs.tag.outputs.tag }}" in body, name
        assert "GITHUB_REF_TYPE" not in body and "GITHUB_REF_NAME" not in body, name
    assert "if ($env:RELEASE_TAG) { @('--tag', $env:RELEASE_TAG) }" in jobs["build-windows"]
    assert 'if [ -n "$RELEASE_TAG" ]; then TAG_ARGS=(--tag "$RELEASE_TAG"); fi' in jobs["build-macos"]
    assert "github.ref_name" not in jobs["release"] + jobs["release-macos"]


def test_tests_workflow_avoids_the_macos_latest_queue():
    wf = (ROOT / ".github" / "workflows" / "tests.yml").read_text(encoding="utf-8")
    code = "\n".join(ln.split("#", 1)[0] for ln in wf.splitlines())
    assert "os: [windows-latest, macos-15]" in code and "macos-latest" not in code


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
    assert build_release.HOMEBREW_MPV_LIBS == {"arm64": Path("/opt/homebrew/opt/mpv/lib"),
                                               "x86_64": Path("/usr/local/opt/mpv/lib")}


# --------------------------------------------------------------------------- #
# macOS architectures
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("machine, arch", [("arm64", "arm64"), ("aarch64", "arm64"),
                                           ("x86_64", "x86_64"), ("AMD64", "x86_64")])
def test_host_mac_arch(machine, arch):
    assert build_release.host_mac_arch(machine) == arch


def test_host_mac_arch_rejects_unknown_cpu():
    with pytest.raises(SystemExit):
        build_release.host_mac_arch("ppc")


@pytest.mark.parametrize("arch", ["arm64", "x86_64"])
def test_mac_release_file_names(arch):
    assert build_release.mac_dmg_name(arch) == f"CuePlayback-macOS-{arch}.dmg"
    assert build_release.mac_sums_name(arch) == f"SHA256SUMS-macOS-{arch}.txt"


def test_homebrew_is_picked_by_architecture(monkeypatch):
    """An arm64 build never takes Intel Homebrew's libmpv from /usr/local, and vice versa."""
    seen = []
    monkeypatch.setattr(build_release, "brew_prefix", lambda formula="": None)
    # as_posix(): these are macOS paths, but the test also runs on Windows, where str()
    # would give "\\opt\\homebrew\\...".
    monkeypatch.setattr(Path, "is_dir", lambda self: seen.append(self.as_posix()) or False)
    assert build_release.homebrew_libmpv("arm64") is None and seen == ["/opt/homebrew/opt/mpv"]
    seen.clear()
    assert build_release.homebrew_libmpv("x86_64") is None and seen == ["/usr/local/opt/mpv"]
    # `brew` on PATH belonging to the other architecture's Homebrew is ignored.
    monkeypatch.setattr(build_release, "brew_prefix", lambda formula="": Path("/opt/homebrew/opt/mpv"))
    monkeypatch.setattr(Path, "is_dir", lambda self: self.as_posix() == "/opt/homebrew/opt/mpv")
    assert build_release.homebrew_formula_dir("mpv", "x86_64") is None
    assert build_release.homebrew_formula_dir("mpv", "arm64") == Path("/opt/homebrew/opt/mpv")


def test_build_refuses_a_foreign_architecture(monkeypatch):
    monkeypatch.setattr(build_release, "IS_MAC", True)
    monkeypatch.setattr(build_release, "IS_WIN", False)
    monkeypatch.setattr(build_release, "check_version", lambda tag: None)
    other = {"arm64": "x86_64", "x86_64": "arm64"}
    monkeypatch.setattr(build_release, "host_mac_arch", lambda machine=None: "arm64")
    with pytest.raises(SystemExit, match="Cannot build x86_64 with this arm64 Python"):
        build_release.main(["--arch", other["arm64"]])


def _fake_macho(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\xcf\xfa\xed\xfe" + b"\0" * 28)
    return path


@pytest.mark.parametrize("arch", ["arm64", "x86_64"])
def test_check_mac_arch(monkeypatch, tmp_path, arch):
    app = tmp_path / "CuePlayback.app"
    fw = app / "Contents" / "Frameworks"
    files = [_fake_macho(fw / "assets" / "bin" / "libmpv.dylib"), _fake_macho(fw / "libavcodec.63.dylib"),
             _fake_macho(app / "Contents" / "MacOS" / "CuePlayback")]
    (fw / "base_library.zip").write_bytes(b"PK")  # not Mach-O: ignored
    archs = {str(f): {arch} for f in files}
    monkeypatch.setattr(build_release, "macho_archs",
                        lambda p: archs.get(str(p)) if str(p) in archs else None)
    build_release.check_mac_arch(app, arch)

    other = "x86_64" if arch == "arm64" else "arm64"
    archs[str(files[1])] = {other}  # a Homebrew dylib of the wrong CPU slipped in
    with pytest.raises(SystemExit, match="libavcodec"):
        build_release.check_mac_arch(app, arch)
    archs[str(files[1])] = {"arm64", "x86_64"}  # universal: not thinned to the target
    with pytest.raises(SystemExit, match="libavcodec"):
        build_release.check_mac_arch(app, arch)
    archs[str(files[1])] = {arch}
    archs[str(files[0])] = {other}
    with pytest.raises(SystemExit, match="not a .* libmpv"):
        build_release.check_mac_arch(app, arch)


def test_checksum_file_format(tmp_path):
    import hashlib

    dmg = tmp_path / "CuePlayback-macOS-arm64.dmg"
    dmg.write_bytes(b"dmg bytes")
    sums = tmp_path / "SHA256SUMS-macOS-arm64.txt"
    build_release.write_checksums([dmg], sums)
    assert sums.read_text() == f"{hashlib.sha256(b'dmg bytes').hexdigest()}  CuePlayback-macOS-arm64.dmg\n"


def test_spec_targets_one_mac_architecture():
    spec = (ROOT / "cueplayback.spec").read_text(encoding="utf-8")
    assert 'os.environ.get("CUEPLAYBACK_MAC_ARCH")' in spec
    assert "target_arch=MAC_ARCH" in spec
    assert '"LSArchitecturePriority": [MAC_ARCH]' in spec
    assert 'MAC_ARCH not in ("arm64", "x86_64")' in spec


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
