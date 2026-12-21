"""The panel's "Images in view" list in a real Qt: ticks, selections, a move, grey rows.

The stub list in ``test_dockwidget_imagery.py`` only holds rows; what Qt itself does --
which changes it reports, whether a moved row keeps its tick, which rows get a tick box
-- needs Qt. Run inside the QGIS Python environment (see the README's Testing section);
skipped elsewhere. Starts a QGIS application with no window system.
"""

from __future__ import annotations

import os

import pytest
import qgis.core
from qgis.PyQt.QtCore import Qt
from qgis_stubs import StubMeta

pytestmark = pytest.mark.skipif(
    isinstance(qgis.core.QgsGeometry, StubMeta), reason="needs a real Qt and QGIS"
)


@pytest.fixture(scope="module")
def dock():
    from qgis.core import QgsApplication

    from qgis_label_client.dockwidget import LabelClientDock

    if QgsApplication.instance() is None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        application = QgsApplication([], True)
        application.initQgis()
    panel = LabelClientDock(None)
    yield panel
    panel.deleteLater()


def _row(capture_id: str, *, ticked=True, state="shown", checkable=True):
    from qgis_label_client.core.imagerylist import ImageRow

    return ImageRow(
        capture_id=capture_id,
        state=state,
        ticked=ticked,
        greyed=state not in ("shown", "shown-covered"),
        checkable=checkable,
        text=f"2026-01-01 · Example Space · 0.5 m\n{capture_id}",
        tooltip=capture_id,
    )


ROWS = (
    ("top", True, "shown", True),
    ("middle", False, "covered", True),
    ("bottom", True, "shown", True),
    ("analysis", False, "unavailable", False),
)


@pytest.fixture
def listed(dock):
    events: list = []
    handlers = (
        (dock.imageryImageToggled, lambda cid, on: events.append(("toggled", cid, on))),
        (dock.imageryOrderChanged, lambda order: events.append(("order", order))),
        (dock.imageryRowsSelected, lambda ids: events.append(("selected", ids))),
    )
    for signal, handler in handlers:
        signal.connect(handler)
    dock.set_imagery_rows([], "")
    dock.set_imagery_rows(
        [_row(c, ticked=t, state=s, checkable=k) for c, t, s, k in ROWS], "4 image(s) in view."
    )
    dock.imagery_list.clearSelection()
    events.clear()
    yield dock, dock.imagery_list, events
    for signal, handler in handlers:
        signal.disconnect(handler)


def test_only_drawable_rows_have_a_tick_box_and_drawing_them_reports_nothing(listed):
    dock, rows, events = listed
    assert dock.imagery_row_ids() == ["top", "middle", "bottom", "analysis"]
    checkable = [bool(rows.item(i).flags() & Qt.ItemFlag.ItemIsUserCheckable) for i in range(4)]
    assert checkable == [True, True, True, False]
    assert rows.item(3).data(Qt.ItemDataRole.CheckStateRole) is None
    assert events == []


def test_a_tick_is_reported_once(listed):
    _dock, rows, events = listed
    rows.item(1).setCheckState(Qt.CheckState.Checked)
    rows.item(0).setCheckState(Qt.CheckState.Unchecked)
    assert events == [("toggled", "middle", True), ("toggled", "top", False)]


def test_grey_rows_are_drawn_fainter(listed):
    _dock, rows, _events = listed
    assert rows.item(1).foreground().color().alpha() == 128
    assert rows.item(0).foreground().color().alpha() == 255


def test_selections_are_reported_unless_made_for_the_map(listed):
    dock, rows, events = listed
    rows.item(0).setSelected(True)
    assert events == [("selected", ["top"])]
    dock.select_imagery_rows(["bottom"])
    assert events == [("selected", ["top"])]
    assert dock.selected_imagery_rows() == ["bottom"]
    # The same rows again leave the list, and its selection, alone.
    first = rows.item(0)
    dock.set_imagery_rows(dock._imagery_rows, "Panned a little.")
    assert rows.item(0) is first and dock.selected_imagery_rows() == ["bottom"]


def test_a_moved_row_keeps_its_tick_and_the_new_order_is_reported(listed):
    dock, rows, events = listed
    model = rows.model()
    # What Qt's internal move does with a dragged row: the model moves it.
    assert model.moveRow(model.index(0, 0).parent(), 2, model.index(0, 0).parent(), 0)
    dock._imagery_rows_dropped()
    assert events == [("order", ["bottom", "top", "middle", "analysis"])]
    ticks = [rows.item(i).checkState() == Qt.CheckState.Checked for i in range(4)]
    assert ticks == [True, True, False, False]
