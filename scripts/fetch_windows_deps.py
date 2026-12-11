"""Download the Windows native binaries for a release build (used by CI).

    python scripts/fetch_windows_deps.py            # latest builds
    MPV_WINBUILD_TAG=20251207 python scripts/fetch_windows_deps.py   # pin a libmpv release

* libmpv-2.dll: the newest ``mpv-dev-x86_64-<date>-git-<hash>.7z`` from
  shinchiro/mpv-winbuild-cmake (x86-64 baseline, not the -v3 variant), unpacked into
  ``assets/bin/``. Pin with ``MPV_WINBUILD_TAG``.
* ffmpeg + ffprobe: the newest release-branch LGPL shared build
  ``ffmpeg-n<X.Y>-latest-win64-lgpl-shared-<X.Y>.zip`` from BtbN/FFmpeg-Builds, unpacked
  into ``build/ffmpeg/bin/`` (pass that to ``build_release.py --ffmpeg-dir``). Pin the
  branch with ``FFMPEG_BRANCH`` (e.g. ``7.1``).

Set ``GITHUB_TOKEN`` to avoid API rate limits. SHA-256 sums of the downloads are printed
and written to ``build/deps.txt`` so a release records exactly what it bundles.
7-Zip (``7z``) must be on PATH (it is on GitHub's Windows runners).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BIN = ROOT / "assets" / "bin"
WORK = ROOT / "build"
MPV_REPO = "shinchiro/mpv-winbuild-cmake"
FFMPEG_REPO = "BtbN/FFmpeg-Builds"
MPV_ASSET = re.compile(r"^mpv-dev-x86_64-\d{8}-git-[0-9a-f]+\.7z$")
FFMPEG_ASSET = re.compile(r"^ffmpeg-n(\d+)\.(\d+)-latest-win64-lgpl-shared-\1\.\2\.zip$")


def api(path: str) -> dict:
    req = urllib.request.Request(f"https://api.github.com/{path}", headers={"Accept": "application/vnd.github+json"})
    token = os.environ.get("GITHUB_TOKEN")
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def download(url: str, target: Path) -> str:
    target.parent.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=600) as r, target.open("wb") as f:
        while chunk := r.read(1 << 20):
            f.write(chunk)
            h.update(chunk)
    print(f"downloaded {target.name} ({target.stat().st_size / 1e6:.1f} MB) sha256 {h.hexdigest()}", flush=True)
    return h.hexdigest()


def fetch_libmpv(record: list[str]) -> None:
    tag = os.environ.get("MPV_WINBUILD_TAG")
    rel = api(f"repos/{MPV_REPO}/releases/" + (f"tags/{tag}" if tag else "latest"))
    assets = [a for a in rel["assets"] if MPV_ASSET.match(a["name"])]
    if not assets:
        raise SystemExit(f"No mpv-dev-x86_64 asset in {MPV_REPO} release {rel.get('tag_name')}")
    asset = assets[0]
    archive = WORK / "downloads" / asset["name"]
    digest = download(asset["browser_download_url"], archive)
    BIN.mkdir(parents=True, exist_ok=True)
    seven = shutil.which("7z") or r"C:\Program Files\7-Zip\7z.exe"
    subprocess.run([seven, "e", "-y", f"-o{BIN}", str(archive), "libmpv-2.dll"], check=True,
                   stdout=subprocess.DEVNULL)
    if not (BIN / "libmpv-2.dll").is_file():
        raise SystemExit("libmpv-2.dll was not in the archive")
    record.append(f"libmpv  {MPV_REPO}@{rel['tag_name']}  {asset['name']}  sha256 {digest}")


def fetch_ffmpeg(record: list[str]) -> Path:
    rel = api(f"repos/{FFMPEG_REPO}/releases/tags/latest")
    branch = os.environ.get("FFMPEG_BRANCH")
    found = []
    for a in rel["assets"]:
        m = FFMPEG_ASSET.match(a["name"])
        if m and (not branch or branch == f"{m.group(1)}.{m.group(2)}"):
            found.append(((int(m.group(1)), int(m.group(2))), a))
    if not found:
        raise SystemExit(f"No win64 LGPL shared ffmpeg build in {FFMPEG_REPO}")
    _, asset = max(found, key=lambda x: x[0])
    archive = WORK / "downloads" / asset["name"]
    digest = download(asset["browser_download_url"], archive)
    out = WORK / "ffmpeg" / "bin"
    shutil.rmtree(out.parent, ignore_errors=True)
    out.mkdir(parents=True)
    with zipfile.ZipFile(archive) as zf:
        for name in zf.namelist():
            parts = Path(name).parts
            if len(parts) == 3 and parts[1] == "bin" and parts[2].lower().endswith((".exe", ".dll")):
                if parts[2].lower() == "ffplay.exe":
                    continue  # not used by CuePlayback
                (out / parts[2]).write_bytes(zf.read(name))
    for exe in ("ffmpeg.exe", "ffprobe.exe"):
        if not (out / exe).is_file():
            raise SystemExit(f"{exe} missing from {asset['name']}")
    record.append(f"ffmpeg  {FFMPEG_REPO}@latest  {asset['name']}  sha256 {digest}")
    return out


def main() -> int:
    if not sys.platform.startswith("win"):
        raise SystemExit("Windows only (macOS builds use Homebrew's mpv and ffmpeg)")
    record: list[str] = []
    fetch_libmpv(record)
    ffmpeg_bin = fetch_ffmpeg(record)
    (WORK / "deps.txt").write_text("\n".join(record) + "\n", encoding="utf-8")
    print("\n".join(record))
    print(f"ffmpeg dir: {ffmpeg_bin}")
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as f:
            f.write(f"ffmpeg_dir={ffmpeg_bin}\n")
    gh_path = os.environ.get("GITHUB_PATH")
    if gh_path:  # later CI steps (the tests) find ffmpeg / ffprobe too
        with open(gh_path, "a", encoding="utf-8") as f:
            f.write(f"{ffmpeg_bin}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
