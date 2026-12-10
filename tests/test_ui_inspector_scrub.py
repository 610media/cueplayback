"""Widget regression tests: inspector Loop/Goto rows and scrub-bar seek coalescing.

Runs headless (offscreen Qt platform); no libmpv needed.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from cueplayback.core.cue_model import Cue, CueList, CueType, FollowAction, TransitionType  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def inspector(app, tmp_path, monkeypatch):
    monkeypatch.setattr("cueplayback.ui.thumbnails.user_data_dir", lambda: tmp_path)
    from cueplayback.ui.main_window import InspectorPanel
    from cueplayback.ui.thumbnails import ThumbnailManager

    panel = InspectorPanel(ThumbnailManager())
    panel.show()
    yield panel
    panel.close()


def _pick(combo, value) -> None:
    combo.setCurrentIndex(combo.findData(value.value))


def test_loop_shows_play_count_and_then(inspector):
    a, b = Cue(name="a", cue_type=CueType.VIDEO, media_path="a.mp4"), Cue.blackout()
    inspector.set_cue(a, CueList([a, b]))
    form = inspector.form
    assert not form.isRowVisible(inspector.loop_count) and not form.isRowVisible(inspector.goto_combo)

    _pick(inspector.follow_combo, FollowAction.LOOP)
    assert a.follow_action is FollowAction.LOOP
    assert form.isRowVisible(inspector.loop_count)
    assert not form.isRowVisible(inspector.loop_then)  # ∞ needs no "Then"
    inspector.loop_count.setValue(3)
    assert a.loop_count == 3 and form.isRowVisible(inspector.loop_then)
    _pick(inspector.loop_then, FollowAction.GOTO)
    assert a.loop_then is FollowAction.GOTO and form.isRowVisible(inspector.goto_combo)


def test_goto_shows_target_and_stores_real_enums(inspector):
    a, sep, b = Cue(name="a", cue_type=CueType.VIDEO, media_path="a.mp4"), Cue.separator("X"), Cue.blackout()
    cues = CueList([a, sep, b])
    inspector.set_cue(a, cues)
    _pick(inspector.follow_combo, FollowAction.GOTO)
    assert inspector.form.isRowVisible(inspector.goto_combo)
    targets = [inspector.goto_combo.itemData(i) for i in range(inspector.goto_combo.count())]
    assert targets == [None, a.id, b.id]  # separators are not targets
    inspector.goto_combo.setCurrentIndex(targets.index(b.id))
    assert a.follow_action is FollowAction.GOTO and a.goto_target == b.id
    assert a.follow_label(cues) == "Goto #2 Blackout"
    _pick(inspector.out_type, TransitionType.WIPE_LEFT)
    assert a.transition.out_type is TransitionType.WIPE_LEFT  # enum, not a bare str


def test_scrub_bar_coalesces_seeks_and_tracks_cursor(app):
    from cueplayback.ui.scrub_bar import ScrubBar

    bar = ScrubBar()
    bar.resize(400, 22)
    bar.set_seekable(True)
    bar.show()
    seeks, moves = [], []
    bar.seekRequested.connect(lambda f, exact: seeks.append((round(f, 3), exact)))
    bar.dragMoved.connect(moves.append)

    def send(kind, x):
        pos = QPointF(x, 11)
        held = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseButtonRelease else Qt.MouseButton.LeftButton
        QApplication.sendEvent(bar, QMouseEvent(kind, pos, bar.mapToGlobal(pos), Qt.MouseButton.LeftButton,
                                                held, Qt.KeyboardModifier.NoModifier))

    track = bar._track_rect()
    send(QEvent.Type.MouseButtonPress, track.left())
    for i in range(1, 40):  # a fast burst of moves inside one coalesce window
        x = track.left() + track.width() * i / 40
        send(QEvent.Type.MouseMove, x)
        assert bar.display_fraction == pytest.approx(bar._fraction_at(x))  # handle is under the cursor
    assert len(moves) == 40  # readouts were driven on every move
    assert seeks == [(0.0, False)]  # only the immediate first seek so far
    bar._send_pending()  # coalesce timer fires: only the latest target goes out
    assert seeks[-1] == (round(39 / 40, 3), False) and len(seeks) == 2
    send(QEvent.Type.MouseButtonRelease, track.left() + track.width() / 2)
    assert seeks[-1] == (0.5, True) and not bar.dragging
    bar.close()
