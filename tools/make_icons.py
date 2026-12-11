"""Regenerate ``assets/icons/`` from the Illustrator artwork ``cueplayback-icon.ai``.

    python tools/make_icons.py            # render and write every icon file
    python tools/make_icons.py --check    # exit 1 if any file is missing or out of date

The ``.ai`` is the single source of truth. It is rendered once at 4096 px through
QtPdf (the PDF-compatible page Illustrator embeds), trimmed to the artwork's
visible bounds, centred on a transparent square and downscaled to every size.

Outputs: ``cueplayback-<size>.png`` (16 to 1024), ``cueplayback.png`` (512),
``cueplayback.ico`` (16 to 256, Windows), ``cueplayback.icns`` (16 to 1024 incl.
@2x, macOS), ``cueplayback.svg`` (SVG wrapper around the 512 px render) and
``cueplayback.source.sha256`` (the artwork digest the files were built from).

``--check`` compares that digest with the current ``.ai`` and makes sure each
PNG has the right size and matches a fresh render to within a small tolerance:
PDF rasterisers may differ by a level here and there between machines.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QGuiApplication, QImage  # noqa: E402

from cueplayback.utils import app_icon  # noqa: E402

SOURCE = ROOT / app_icon.SOURCE_NAME
OUT = ROOT / "assets" / "icons"
DIGEST_FILE = "cueplayback.source.sha256"
MAX_MEAN_DIFF = 1.0  # mean absolute channel difference (0..255) allowed by --check
MAX_PIXEL_DIFF = 48  # worst single channel difference allowed by --check


def build() -> dict[str, bytes]:
    imgs = app_icon.render_sizes(app_icon.ICON_SIZES, SOURCE)
    pngs = {s: app_icon.png_bytes(img) for s, img in imgs.items()}
    files = {f"cueplayback-{s}.png": d for s, d in pngs.items()}
    files["cueplayback.png"] = pngs[512]
    files["cueplayback.ico"] = app_icon.ico_bytes(pngs)
    files["cueplayback.icns"] = app_icon.icns_bytes(pngs)
    files["cueplayback.svg"] = app_icon.svg_wrapping(pngs[app_icon.SVG_RASTER_SIZE],
                                                     app_icon.SVG_RASTER_SIZE).encode("utf-8")
    files[DIGEST_FILE] = (app_icon.source_digest(SOURCE) + f"  {app_icon.SOURCE_NAME}\n").encode("ascii")
    return files


def image_diff(a: QImage, b: QImage) -> tuple[float, int]:
    """(mean, max) absolute channel difference of two same-size images."""
    a = a.convertToFormat(QImage.Format.Format_ARGB32)
    b = b.convertToFormat(QImage.Format.Format_ARGB32)
    da = bytes(a.constBits())[: a.bytesPerLine() * a.height()]
    db = bytes(b.constBits())[: b.bytesPerLine() * b.height()]
    diffs = [abs(x - y) for x, y in zip(da, db)]
    return (sum(diffs) / len(diffs) if diffs else 0.0), (max(diffs) if diffs else 0)


def check() -> list[str]:
    problems = []
    digest = (OUT / DIGEST_FILE).read_text(encoding="ascii").split()[0] if (OUT / DIGEST_FILE).is_file() else ""
    if digest != app_icon.source_digest(SOURCE):
        problems.append(f"{app_icon.SOURCE_NAME} changed since the icons were generated")
    fresh = app_icon.render_sizes(app_icon.ICON_SIZES, SOURCE)
    for size, img in fresh.items():
        f = OUT / f"cueplayback-{size}.png"
        disk = QImage(str(f))
        if disk.isNull():
            problems.append(f"missing: assets/icons/{f.name}")
            continue
        if disk.width() != size or disk.height() != size:
            problems.append(f"wrong size: assets/icons/{f.name} is {disk.width()}x{disk.height()}")
            continue
        mean, worst = image_diff(disk, img)
        if mean > MAX_MEAN_DIFF or worst > MAX_PIXEL_DIFF:
            problems.append(f"stale: assets/icons/{f.name} (mean diff {mean:.2f}, max {worst})")
    # The containers must hold exactly the PNGs on disk.
    pngs = {s: (OUT / f"cueplayback-{s}.png").read_bytes() for s in app_icon.ICON_SIZES
            if (OUT / f"cueplayback-{s}.png").is_file()}
    if len(pngs) == len(app_icon.ICON_SIZES):
        expect = {
            "cueplayback.png": pngs[512],
            "cueplayback.ico": app_icon.ico_bytes(pngs),
            "cueplayback.icns": app_icon.icns_bytes(pngs),
            "cueplayback.svg": app_icon.svg_wrapping(pngs[app_icon.SVG_RASTER_SIZE],
                                                     app_icon.SVG_RASTER_SIZE).encode("utf-8"),
        }
        for name, data in expect.items():
            if not (OUT / name).is_file() or (OUT / name).read_bytes() != data:
                problems.append(f"stale: assets/icons/{name}")
    return problems


def main(argv: list[str]) -> int:
    _app = QGuiApplication.instance() or QGuiApplication([])
    if not SOURCE.is_file():
        print(f"missing artwork: {SOURCE}")
        return 1
    if "--check" in argv:
        problems = check()
        for p in problems:
            print(p)
        return 1 if problems else 0
    OUT.mkdir(parents=True, exist_ok=True)
    for name, data in build().items():
        (OUT / name).write_bytes(data)
        print(f"wrote assets/icons/{name} ({len(data):,} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
