"""The CuePlayback app icon.

Single source of truth: the Illustrator artwork ``cueplayback-icon.ai`` in the
project root. Modern ``.ai`` files carry a PDF-compatible page, which Qt's own
PDF engine (QtPdf, part of PySide6) renders, so no extra tools are needed.

``tools/make_icons.py`` renders the artwork once at high resolution, trims it to
its visible bounds, centres it on a transparent square and writes every size to
``assets/icons/`` (PNGs, a multi-size ``.ico``, an ``.icns`` with @2x entries and
an SVG wrapper). At run time the app only loads those PNGs, so a frozen build
does not need the ``.ai`` file. If the PNGs are missing (e.g. a fresh checkout
before running the tool) the icon is rendered straight from the ``.ai``.
"""

from __future__ import annotations

import base64
import hashlib
import struct
from pathlib import Path

SOURCE_NAME = "cueplayback-icon.ai"
ICON_SIZES = (16, 24, 32, 48, 64, 128, 256, 512, 1024)
MASTER_SIZE = 1024
SUPERSAMPLE = 4  # render the artwork at 4096 px, then downscale: smooth edges at every size
FAVICON_SIZE = 128  # raster embedded in the favicon SVG (tabs show 16 to 64 px)
SVG_RASTER_SIZE = 512  # raster embedded in assets/icons/cueplayback.svg
ALPHA_TRIM = 1  # pixels with alpha at or below this count as empty when trimming


# --------------------------------------------------------------------------- #
# Locations
# --------------------------------------------------------------------------- #
def source_path() -> Path:
    from cueplayback.utils.paths import bundle_dir  # noqa: PLC0415

    return bundle_dir() / SOURCE_NAME


def icon_dir() -> Path:
    from cueplayback.utils.paths import assets_dir  # noqa: PLC0415

    return assets_dir() / "icons"


def source_digest(path: Path | None = None) -> str:
    """SHA-256 of the artwork file (recorded next to the generated icons)."""
    return hashlib.sha256(Path(path or source_path()).read_bytes()).hexdigest()


# --------------------------------------------------------------------------- #
# Rendering (needs a QGuiApplication)
# --------------------------------------------------------------------------- #
def render_source(px: int, path: Path | None = None):
    """Render page 1 of the ``.ai`` to a transparent ``px`` x ``px`` ``QImage``."""
    from PySide6.QtCore import QSize  # noqa: PLC0415
    from PySide6.QtGui import QImage  # noqa: PLC0415
    from PySide6.QtPdf import QPdfDocument  # noqa: PLC0415

    src = Path(path or source_path())
    doc = QPdfDocument()
    if doc.load(str(src)) != QPdfDocument.Error.None_ or doc.pageCount() < 1:
        raise OSError(f"Cannot read the icon artwork {src} (save it with 'Create PDF Compatible File' on)")
    page = doc.pagePointSize(0)
    scale = px / max(page.width(), page.height())
    img = doc.render(0, QSize(round(page.width() * scale), round(page.height() * scale)))
    doc.close()
    if img.isNull():
        raise OSError(f"Rendering {src} failed")
    return img.convertToFormat(QImage.Format.Format_ARGB32)


def alpha_bounds(img) -> tuple[int, int, int, int]:
    """(left, top, right, bottom) inclusive bounds of the visible pixels."""
    w, h = img.width(), img.height()
    bits = img.constBits()
    row_bytes = img.bytesPerLine()
    data = bytes(bits)[: row_bytes * h]

    def row_has(y: int) -> bool:
        row = data[y * row_bytes: y * row_bytes + w * 4]
        return any(a > ALPHA_TRIM for a in row[3::4])  # ARGB32 is BGRA in memory

    def col_has(x: int, top: int, bottom: int) -> bool:
        return any(data[y * row_bytes + x * 4 + 3] > ALPHA_TRIM for y in range(top, bottom + 1))

    rows = [y for y in range(h) if row_has(y)]
    if not rows:
        return 0, 0, w - 1, h - 1
    top, bottom = rows[0], rows[-1]
    left = next(x for x in range(w) if col_has(x, top, bottom))
    right = next(x for x in range(w - 1, -1, -1) if col_has(x, top, bottom))
    return left, top, right, bottom


def trim_square(img):
    """Crop to the visible bounds and centre them on a transparent square."""
    from PySide6.QtCore import QPoint, QRect, Qt  # noqa: PLC0415
    from PySide6.QtGui import QImage, QPainter  # noqa: PLC0415

    left, top, right, bottom = alpha_bounds(img)
    w, h = right - left + 1, bottom - top + 1
    side = max(w, h)
    out = QImage(side, side, QImage.Format.Format_ARGB32)
    out.fill(Qt.GlobalColor.transparent)
    p = QPainter(out)
    p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
    p.drawImage(QPoint((side - w) // 2, (side - h) // 2), img, QRect(left, top, w, h))
    p.end()
    return out


def downscale(img, size: int):
    """High-quality downscale: halve repeatedly, then one smooth final step."""
    from PySide6.QtCore import Qt  # noqa: PLC0415

    smooth = Qt.TransformationMode.SmoothTransformation
    while img.width() >= size * 2:
        img = img.scaled(img.width() // 2, img.height() // 2, Qt.AspectRatioMode.IgnoreAspectRatio, smooth)
    if img.width() != size:
        img = img.scaled(size, size, Qt.AspectRatioMode.IgnoreAspectRatio, smooth)
    return img


def render_sizes(sizes=ICON_SIZES, path: Path | None = None) -> dict:
    """size -> ``QImage`` for every size, all from one supersampled, trimmed master."""
    master = trim_square(render_source(MASTER_SIZE * SUPERSAMPLE, path))
    return {s: downscale(master, s) for s in sizes}


def png_bytes(img) -> bytes:
    from PySide6.QtCore import QBuffer, QByteArray, QIODevice  # noqa: PLC0415

    data = QByteArray()
    buf = QBuffer(data)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(data)


# --------------------------------------------------------------------------- #
# The app icon
# --------------------------------------------------------------------------- #
_ICON = None


def app_icon():
    """The application ``QIcon``: the generated PNGs, else rendered from the artwork."""
    global _ICON
    if _ICON is not None:
        return _ICON
    from PySide6.QtGui import QIcon, QPixmap  # noqa: PLC0415

    icon = QIcon()
    folder = icon_dir()
    missing = []
    for size in ICON_SIZES:
        pm = QPixmap(str(folder / f"cueplayback-{size}.png"))
        if pm.isNull():
            missing.append(size)
        else:
            icon.addPixmap(pm)
    if missing:
        try:
            for size, img in render_sizes(missing).items():
                icon.addPixmap(QPixmap.fromImage(img))
        except (OSError, ImportError):
            pass  # no artwork either: the platform default icon stays
    _ICON = icon
    return icon


# --------------------------------------------------------------------------- #
# SVG wrapper and favicon
# --------------------------------------------------------------------------- #
def svg_wrapping(png: bytes, size: int) -> str:
    """An SVG document showing ``png`` (the artwork is raster here: see the README)."""
    b64 = base64.b64encode(png).decode("ascii")
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {size} {size}" width="{size}" height="{size}">'
            f'<image width="{size}" height="{size}" href="data:image/png;base64,{b64}"/></svg>\n')


def favicon_svg() -> str:
    """The favicon SVG, built from the generated PNG ("" if the icons aren't generated)."""
    f = icon_dir() / f"cueplayback-{FAVICON_SIZE}.png"
    return svg_wrapping(f.read_bytes(), FAVICON_SIZE) if f.is_file() else ""


def favicon_data_uri() -> str:
    svg = favicon_svg()
    return "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii") if svg else ""


def favicon_link() -> str:
    """``<link rel="icon">`` with the icon inlined (no extra HTTP route, works offline)."""
    uri = favicon_data_uri()
    return f'<link rel="icon" type="image/svg+xml" href="{uri}">' if uri else ""


# --------------------------------------------------------------------------- #
# Container formats (written by hand so every size is kept: Qt's own ICO / ICNS
# writers store a single image)
# --------------------------------------------------------------------------- #
def ico_bytes(pngs: dict[int, bytes]) -> bytes:
    """Windows ``.ico`` holding PNG-compressed images (Vista+), sizes up to 256."""
    items = sorted((s, d) for s, d in pngs.items() if s <= 256)
    out = struct.pack("<HHH", 0, 1, len(items))
    offset = 6 + 16 * len(items)
    blobs = b""
    for size, data in items:
        dim = 0 if size >= 256 else size  # 0 means 256
        out += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset + len(blobs))
        blobs += data
    return out + blobs


ICNS_TYPES = {  # OSType -> pixel size (PNG payloads)
    b"icp4": 16, b"icp5": 32, b"icp6": 64, b"ic07": 128, b"ic08": 256, b"ic09": 512, b"ic10": 1024,
    b"ic11": 32, b"ic12": 64, b"ic13": 256, b"ic14": 512,
}


def icns_bytes(pngs: dict[int, bytes]) -> bytes:
    """macOS ``.icns`` with PNG entries for 16 to 1024 px, including the @2x types."""
    body = b""
    for ostype, size in ICNS_TYPES.items():
        if size in pngs:
            body += ostype + struct.pack(">I", 8 + len(pngs[size])) + pngs[size]
    return b"icns" + struct.pack(">I", 8 + len(body)) + body
