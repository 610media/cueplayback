"""Cue list drag & drop: external file drops (Explorer/Finder) and internal reordering.

Runs headless (offscreen Qt platform); no libmpv needed.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QMimeData, QPoint, QPointF, Qt, QUrl  # noqa: E402
from PySide6.QtGui import QDragEnterEvent, QDragMoveEvent, QDropEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cueplayback.core.cue_model import Cue, CueList  # noqa: E402
from cueplayback.ui.cue_table import INTERNAL_MIME, CueTableModel, CueTableView, local_paths  # noqa: E402

ALL = Qt.DropAction.CopyAction | Qt.DropAction.MoveAction | Qt.DropAction.LinkAction


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def view(app):
    cues = CueList([Cue.blackout() for _ in range(3)])
    for i, c in enumerate(cues):
        c.name = f"c{i}"
    v = CueTableView()
    v.setModel(CueTableModel(cues))
    v.resize(800, 400)
    v.show()
    app.processEvents()
    yield v
    v.close()


def file_mime(*names: str) -> QMimeData:
    md = QMimeData()
    md.setUrls([QUrl.fromLocalFile(f"C:/shows/{n}") for n in names])
    return md


def drag_and_drop(app, view, md: QMimeData, pos: QPoint, actions=ALL, mods=Qt.KeyboardModifier.NoModifier):
    vp = view.viewport()
    enter = QDragEnterEvent(pos, actions, md, Qt.MouseButton.LeftButton, mods)
    app.sendEvent(vp, enter)
    move = QDragMoveEvent(pos, actions, md, Qt.MouseButton.LeftButton, mods)
    app.sendEvent(vp, move)
    drop = QDropEvent(QPointF(pos), actions, md, Qt.MouseButton.LeftButton, mods)
    app.sendEvent(vp, drop)
    return enter, move, drop


def row_point(view, row: int, lower: bool = False) -> QPoint:
    rect = view.visualRect(view.model().index(row, 2))
    return QPoint(rect.center().x(), rect.bottom() - 2 if lower else rect.top() + 2)


@pytest.mark.parametrize("names", [("a.mp4",), ("a.mov", "b.m4a", "c.mp3", "d.wav", "e.png")])
def test_external_drop_on_row_inserts_at_that_row(app, view, names):
    got = []
    view.filesDropped.connect(lambda paths, row: got.append((paths, row)))
    enter, move, drop = drag_and_drop(app, view, file_mime(*names), row_point(view, 1))
    assert enter.isAccepted() and move.isAccepted() and drop.isAccepted()
    assert move.dropAction() == Qt.DropAction.CopyAction  # the "copy/add" cursor, not no-entry
    assert got == [([f"C:/shows/{n}" for n in names], 1)]


def test_external_drop_on_lower_half_inserts_after(app, view):
    got = []
    view.filesDropped.connect(lambda paths, row: got.append(row))
    drag_and_drop(app, view, file_mime("a.mp4"), row_point(view, 2, lower=True))
    assert got == [3]


def test_external_drop_on_empty_space_appends(app, view):
    got = []
    view.filesDropped.connect(lambda paths, row: got.append(row))
    _e, move, drop = drag_and_drop(app, view, file_mime("a.mp4"), QPoint(200, view.viewport().height() - 5))
    assert move.isAccepted() and drop.isAccepted() and got == [3]


def test_external_drop_on_empty_list(app):
    v = CueTableView()
    v.setModel(CueTableModel(CueList()))
    v.resize(600, 300)
    v.show()
    got = []
    v.filesDropped.connect(lambda paths, row: got.append(row))
    _e, move, drop = drag_and_drop(app, v, file_mime("a.mp4"), QPoint(300, 150))
    assert move.isAccepted() and drop.isAccepted() and got == [0]
    v.close()


def test_shift_drag_from_explorer_is_never_reported_as_move(app, view):
    """A MOVE result would make Explorer delete the user's media files."""
    _e, move, drop = drag_and_drop(app, view, file_mime("a.mp4"), row_point(view, 0),
                                   mods=Qt.KeyboardModifier.ShiftModifier)
    assert move.isAccepted() and move.dropAction() == Qt.DropAction.CopyAction
    assert drop.dropAction() == Qt.DropAction.CopyAction


def test_link_only_sources_are_accepted(app, view):
    got = []
    view.filesDropped.connect(lambda paths, row: got.append(paths))
    _e, move, drop = drag_and_drop(app, view, file_mime("a.mp4"), row_point(view, 0), actions=Qt.DropAction.LinkAction)
    assert move.isAccepted() and move.dropAction() == Qt.DropAction.LinkAction and got


def test_non_file_drags_are_refused(app, view):
    md = QMimeData()
    md.setText("just some text")
    web = QMimeData()
    web.setUrls([QUrl("https://example.com/clip.mp4")])
    for data in (md, web):
        enter, _m, drop = drag_and_drop(app, view, data, row_point(view, 0))
        assert not enter.isAccepted() and not drop.isAccepted()


def test_internal_reorder_moves_rows(app, view):
    model: CueTableModel = view.model()
    moved = []
    view.rowsMoved.connect(moved.append)
    md = model.mimeData([model.index(0, 0)])
    assert md.hasFormat(INTERNAL_MIME) and not local_paths(md)
    assert view.handle_drop(md, row_point(view, 2, lower=True), internal=True)
    assert [c.name for c in model.cue_list] == ["c1", "c2", "c0"]
    assert moved == [[2]]


def test_internal_rows_from_another_source_do_not_reorder(app, view):
    """Row payloads only reorder when dragged from this view (not another window/instance)."""
    model: CueTableModel = view.model()
    md = model.mimeData([model.index(0, 0)])
    enter, _m, drop = drag_and_drop(app, view, md, row_point(view, 2))  # synthetic: source() is None
    assert not enter.isAccepted() and not drop.isAccepted()
    assert [c.name for c in model.cue_list] == ["c0", "c1", "c2"]
