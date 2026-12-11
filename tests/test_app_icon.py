"""The qpb app icon: vector source, rendering, ICO / ICNS containers, generated files and wiring."""

from __future__ import annotations

import base64
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor, QImage  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cueplayback.core import web_assets  # noqa: E402
from cueplayback.utils import app_icon  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


SOURCE = ROOT / app_icon.SOURCE_NAME
ICONS = ROOT / "assets" / "icons"


@pytest.fixture(scope="module")
def renders(app):
    return app_icon.render_sizes(app_icon.ICON_SIZES, SOURCE)


def test_artwork_is_a_pdf_compatible_illustrator_file():
    head = SOURCE.read_bytes()[:1024]
    assert SOURCE.is_file() and head.startswith(b"%PDF")  # what QtPdf renders
    assert app_icon.source_path() == SOURCE  # the app looks in the project root


def test_master_render_is_trimmed_centred_and_transparent(app, renders):
    master = renders[1024]
    assert master.width() == master.height() == 1024
    assert master.pixelColor(0, 0).alpha() == 0 and master.pixelColor(1023, 1023).alpha() == 0  # rounded corners
    left, top, right, bottom = app_icon.alpha_bounds(master)
    assert abs(left - (1023 - right)) <= 1 and abs(top - (1023 - bottom)) <= 1  # symmetric margins
    assert right - left >= 1020 or bottom - top >= 1020  # trimmed: fills the square
    centre = master.pixelColor(512, 512)
    assert centre.alpha() == 255


def test_trim_square_centres_off_centre_art(app):
    from PySide6.QtCore import Qt

    img = QImage(100, 60, QImage.Format.Format_ARGB32)
    img.fill(Qt.GlobalColor.transparent)
    for x in range(70, 90):
        for y in range(10, 50):
            img.setPixelColor(x, y, QColor("#22c55e"))
    sq = app_icon.trim_square(img)
    assert sq.width() == sq.height() == 40  # 20 x 40 art -> 40 x 40
    assert app_icon.alpha_bounds(sq) == (10, 0, 29, 39)  # centred horizontally
    assert app_icon.downscale(sq, 10).size().width() == 10


def test_every_size_comes_from_the_artwork(app, renders):
    for size in app_icon.ICON_SIZES:
        img = renders[size]
        assert img.width() == img.height() == size
        disk = QImage(str(ICONS / f"cueplayback-{size}.png"))
        assert disk.width() == disk.height() == size
        if size >= 64:  # same artwork: the sampled colours agree
            for fx, fy in ((0.5, 0.5), (0.25, 0.5), (0.75, 0.5)):
                a, b = img.pixelColor(int(size * fx), int(size * fy)), disk.pixelColor(int(size * fx), int(size * fy))
                assert max(abs(a.red() - b.red()), abs(a.green() - b.green()), abs(a.blue() - b.blue())) <= 24


def _png(renders, size: int) -> bytes:
    return app_icon.png_bytes(renders[size])


def test_ico_container_holds_every_size_up_to_256(renders):
    pngs = {s: _png(renders, s) for s in (16, 32, 48, 256, 512)}
    ico = app_icon.ico_bytes(pngs)
    reserved, kind, count = struct.unpack_from("<HHH", ico)
    assert (reserved, kind, count) == (0, 1, 4)  # 512 is dropped: ICO tops out at 256
    sizes = []
    for i in range(count):
        w, h, _c, _r, planes, bpp, length, offset = struct.unpack_from("<BBBBHHII", ico, 6 + 16 * i)
        size = w or 256
        sizes.append(size)
        assert w == h and planes == 1 and bpp == 32 and ico[offset:offset + length] == pngs[size]
    assert sizes == [16, 32, 48, 256]
    img = QImage.fromData(ico, "ICO")
    assert not img.isNull()


def test_icns_container_has_retina_types(renders):
    pngs = {s: _png(renders, s) for s in app_icon.ICON_SIZES}
    icns = app_icon.icns_bytes(pngs)
    assert icns[:4] == b"icns" and struct.unpack_from(">I", icns, 4)[0] == len(icns)
    pos, types = 8, {}
    while pos < len(icns):
        ostype, length = icns[pos:pos + 4], struct.unpack_from(">I", icns, pos + 4)[0]
        types[ostype] = icns[pos + 8:pos + length]
        pos += length
    assert set(types) == set(app_icon.ICNS_TYPES)
    assert types[b"ic10"] == pngs[1024] and types[b"ic14"] == pngs[512] and types[b"icp4"] == pngs[16]


def test_generated_icon_files_match_the_artwork():
    for name in ("cueplayback.svg", "cueplayback.png", "cueplayback.ico", "cueplayback.icns",
                 "cueplayback.source.sha256", *(f"cueplayback-{s}.png" for s in app_icon.ICON_SIZES)):
        assert (ICONS / name).is_file(), name
    assert (ICONS / "cueplayback.source.sha256").read_text().split()[0] == app_icon.source_digest(SOURCE)
    assert (ICONS / "cueplayback.png").read_bytes() == (ICONS / "cueplayback-512.png").read_bytes()
    reader_sizes = {}
    for name in ("cueplayback.ico", "cueplayback.icns"):
        from PySide6.QtGui import QImageReader

        r = QImageReader(str(ICONS / name))
        sizes = []
        for i in range(r.imageCount()):
            r.jumpToImage(i)
            sizes.append(r.read().width())
        reader_sizes[name] = sizes
    assert reader_sizes["cueplayback.ico"] == [16, 24, 32, 48, 64, 128, 256]  # all 7 Windows sizes
    assert len(reader_sizes["cueplayback.icns"]) == 11  # incl. the @2x Retina entries
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen")
    r = subprocess.run([sys.executable, str(ROOT / "tools" / "make_icons.py"), "--check"],
                       capture_output=True, text=True, env=env, timeout=180)
    assert r.returncode == 0, r.stdout + r.stderr  # run tools/make_icons.py after editing the .ai


def test_svg_wraps_the_artwork():
    svg = (ICONS / "cueplayback.svg").read_text(encoding="utf-8")
    png = (ICONS / f"cueplayback-{app_icon.SVG_RASTER_SIZE}.png").read_bytes()
    assert svg.startswith("<svg") and base64.b64encode(png).decode("ascii") in svg


def test_app_icon_has_all_sizes(app):
    icon = app_icon.app_icon()
    assert not icon.isNull()
    sizes = {s.width() for s in icon.availableSizes()}
    assert {16, 32, 48, 256} <= sizes


def test_windows_get_the_icon(app, tmp_path, monkeypatch):
    monkeypatch.setattr("cueplayback.ui.thumbnails.user_data_dir", lambda: tmp_path)
    from PySide6.QtCore import QSettings

    from cueplayback.ui import main_window
    from cueplayback.ui.main_window import MainWindow

    ini = str(tmp_path / "app.ini")
    monkeypatch.setattr(main_window, "QSettings", lambda *_a, **_k: QSettings(ini, QSettings.Format.IniFormat))
    w = MainWindow()
    try:
        assert not w.windowIcon().isNull()
        assert w.windowIcon().cacheKey() == app_icon.app_icon().cacheKey()
        assert w.outputs  # the main output window exists from the start
        for out in w.outputs.values():
            assert out.windowIcon().cacheKey() == app_icon.app_icon().cacheKey()
    finally:
        w._dirty = False
        w.engine.hard_stop()
        w.close()


def test_web_pages_embed_the_artwork_favicon():
    uri = app_icon.favicon_data_uri()
    assert uri.startswith("data:image/svg+xml;base64,")
    svg = base64.b64decode(uri.split(",", 1)[1]).decode("utf-8")
    png = (ICONS / f"cueplayback-{app_icon.FAVICON_SIZE}.png").read_bytes()
    assert base64.b64encode(png).decode("ascii") in svg  # the artwork's own pixels
    for page in (web_assets.COUNTDOWN_HTML, web_assets.PLAYLIST_HTML, web_assets.INDEX_HTML):
        head = page[:page.index("</head>")]
        assert f'<link rel="icon" type="image/svg+xml" href="{uri}">' in head


def test_icon_falls_back_to_rendering_the_artwork(app, tmp_path, monkeypatch):
    monkeypatch.setattr(app_icon, "icon_dir", lambda: tmp_path)  # no generated PNGs
    monkeypatch.setattr(app_icon, "_ICON", None)
    icon = app_icon.app_icon()
    assert {16, 256, 1024} <= {s.width() for s in icon.availableSizes()}
    monkeypatch.setattr(app_icon, "_ICON", None)
    assert app_icon.favicon_link() == ""  # no PNG: pages simply skip the favicon
