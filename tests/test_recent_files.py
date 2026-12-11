"""File -> Open Recent: ordering, de-duplication, limit, missing files and Clear Recent."""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QSettings  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cueplayback.ui.main_window import RecentFiles  # noqa: E402


@pytest.fixture
def recent(tmp_path):
    QApplication.instance() or QApplication([])
    settings = QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat)
    return RecentFiles(settings)


def _shows(tmp_path, n):
    paths = []
    for i in range(n):
        p = tmp_path / f"show{i}.cueplay"
        p.write_text("{}", encoding="utf-8")
        paths.append(p)
    return paths


def test_most_recent_first_and_deduplicated(recent, tmp_path):
    a, b, c = _shows(tmp_path, 3)
    for p in (a, b, c, a):  # re-opening a moves it to the top instead of duplicating it
        recent.add(p)
    assert recent.paths() == [str(a.resolve()), str(c.resolve()), str(b.resolve())]
    recent.add(tmp_path / "." / b.name)  # same file, different spelling
    assert recent.paths()[0] == str(b.resolve()) and len(recent.paths()) == 3


def test_limited_to_ten(recent, tmp_path):
    shows = _shows(tmp_path, 12)
    for p in shows:
        recent.add(p)
    paths = recent.paths()
    assert len(paths) == RecentFiles.MAX == 10
    assert paths[0] == str(shows[-1].resolve()) and str(shows[0].resolve()) not in paths


def test_persists_across_instances(recent, tmp_path):
    (a,) = _shows(tmp_path, 1)
    recent.add(a)
    again = RecentFiles(QSettings(str(tmp_path / "settings.ini"), QSettings.Format.IniFormat))
    assert again.paths() == [str(a.resolve())]


def test_missing_files_are_pruned(recent, tmp_path):
    a, b = _shows(tmp_path, 2)
    recent.add(a)
    recent.add(b)
    a.unlink()
    assert recent.prune_missing() == [str(a.resolve())]
    assert recent.paths() == [str(b.resolve())]


def test_clear_recent(recent, tmp_path):
    for p in _shows(tmp_path, 3):
        recent.add(p)
    recent.clear()
    assert recent.paths() == []


def test_open_recent_menu_lists_files_and_clear(recent, tmp_path, monkeypatch):
    monkeypatch.setattr("cueplayback.ui.thumbnails.user_data_dir", lambda: tmp_path)
    from PySide6.QtCore import QSettings

    from cueplayback.ui import main_window
    from cueplayback.ui.main_window import MainWindow

    ini = str(tmp_path / "app.ini")  # the window's own settings never touch the user's
    monkeypatch.setattr(main_window, "QSettings", lambda *_a, **_k: QSettings(ini, QSettings.Format.IniFormat))

    a, b = _shows(tmp_path, 2)
    w = MainWindow()
    w.recent = recent
    recent.add(a)
    recent.add(b)
    w._populate_recent_menu()
    texts = [act.text() for act in w.recent_menu.actions() if not act.isSeparator()]
    assert texts == ["&1  show1.cueplay", "&2  show0.cueplay", "Clear Recent"]
    w.recent_menu.actions()[-1].trigger()
    assert recent.paths() == []
    w._populate_recent_menu()
    texts = [act.text() for act in w.recent_menu.actions() if not act.isSeparator()]
    assert texts == ["(No recent shows)", "Clear Recent"]
    w._dirty = False
    w.close()
