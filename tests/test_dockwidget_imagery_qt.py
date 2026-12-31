"""The panel's "Images in view" list in a real Qt: clicks, ticks, selections, drags, a view.

The stub list in ``test_dockwidget_imagery.py`` only holds rows; what Qt itself does --
what a click on a tick box selects, which changes it reports and when, whether a moved
row keeps its tick, which rows get a tick box -- needs Qt. So do the outline of a
rotated map view, and the zoom a view's tiles come from. Run inside the QGIS Python
environment (see the README's Testing section); skipped elsewhere. The QGIS application has no window system
(``conftest.qgis_app``).
"""

from __future__ import annotations

import math
from dataclasses import replace
from types import SimpleNamespace

import pytest
import qgis.core
from cover_helpers import OLD, capture
from qgis.PyQt.QtCore import QCoreApplication, QEvent, QPoint, QPointF, Qt
from qgis_stubs import StubMeta

pytestmark = pytest.mark.skipif(
    isinstance(qgis.core.QgsGeometry, StubMeta), reason="needs a real Qt and QGIS"
)


@pytest.fixture(scope="module")
def dock(qgis_app):
    from qgis.PyQt import sip

    from qgis_label_client.dockwidget import LabelClientDock

    panel = LabelClientDock(None)
    yield panel
    # Gone before the application is: a widget must not outlive it.
    sip.delete(panel)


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


def _rows():
    return [_row(c, ticked=t, state=s, checkable=k) for c, t, s, k in ROWS]


def _turn() -> None:
    """One turn of the event loop: what was put off until Qt is done happens now."""
    QCoreApplication.processEvents()


@pytest.fixture
def listed(dock):
    events: list = []
    handlers = (
        (dock.imageryImageToggled, lambda cid, on: events.append(("toggled", cid, on))),
        (dock.imageryOrderChanged, lambda order: events.append(("order", order))),
        (dock.imageryRowsSelected, lambda ids, _rows: events.append(("selected", ids))),
        (dock.imageryZoomRequested, lambda cid: events.append(("zoom", cid))),
    )
    for signal, handler in handlers:
        signal.connect(handler)
    dock.set_imagery_rows([], "")
    dock.set_imagery_rows(_rows(), "4 image(s) in view.")
    dock.imagery_list.clearSelection()
    _turn()
    events.clear()
    yield dock, dock.imagery_list, events
    _turn()
    for signal, handler in handlers:
        signal.disconnect(handler)


def test_planetscope_rows_are_rows_of_the_one_list(listed):
    """One list in the panel for every image: a PlanetScope row starts unticked, and a
    tick on it is reported like any other row's."""
    dock, rows, events = listed
    assert not [name for name in vars(dock) if "planetscope" in name.lower()]
    assert rows.accessibleName() == "Images in view"
    dock.set_imagery_rows(
        [*_rows(), _row("square", ticked=False, state="starts-off")],
        "5 image(s) in view, top first.",
    )
    assert dock.imagery_row_ids() == ["top", "middle", "bottom", "analysis", "square"]
    assert dock.imagery_view.label.text() == "5 image(s) in view, top first."
    square = rows.item(4)
    assert square.checkState() == Qt.CheckState.Unchecked
    square.setCheckState(Qt.CheckState.Checked)
    _turn()
    assert events == [("toggled", "square", True)]
    dock.select_imagery_rows(["square"])
    assert dock.selected_imagery_rows() == ["square"]


def test_only_drawable_rows_have_a_tick_box_and_drawing_them_reports_nothing(listed):
    dock, rows, events = listed
    assert dock.imagery_row_ids() == ["top", "middle", "bottom", "analysis"]
    checkable = [bool(rows.item(i).flags() & Qt.ItemFlag.ItemIsUserCheckable) for i in range(4)]
    assert checkable == [True, True, True, False]
    assert rows.item(3).data(Qt.ItemDataRole.CheckStateRole) is None
    assert events == []


def test_a_tick_is_reported_once_after_the_click_that_made_it(listed):
    _dock, rows, events = listed
    rows.item(1).setCheckState(Qt.CheckState.Checked)
    rows.item(0).setCheckState(Qt.CheckState.Unchecked)
    # Not from inside the change: Qt is still handling the mouse then.
    assert events == []
    _turn()
    assert events == [("toggled", "middle", True), ("toggled", "top", False)]
    _turn()
    assert len(events) == 2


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
    dock.set_imagery_rows(dock.imagery_view._rows, "Panned a little.")
    assert rows.item(0) is first and dock.selected_imagery_rows() == ["bottom"]


def test_a_ticked_row_is_drawn_again_where_it_is(listed):
    """The controller's answer to a tick: the same images, one saying something else.
    Nothing is taken out of the list, so what is selected and current stays so."""
    dock, rows, events = listed
    items = [rows.item(i) for i in range(4)]
    dock.select_imagery_rows(["bottom"])
    rows.setCurrentItem(items[2])
    answer = _rows()
    answer[1] = replace(answer[1], ticked=True, state="shown-covered", greyed=False, text="On")
    answer[2] = replace(answer[2], ticked=False, state="off", greyed=True)
    dock.set_imagery_rows(answer, "")
    assert [rows.item(i) for i in range(4)] == items
    assert items[1].text() == "On" and items[1].checkState() == Qt.CheckState.Checked
    assert items[1].foreground().color().alpha() == 255
    assert items[2].checkState() == Qt.CheckState.Unchecked
    assert items[2].foreground().color().alpha() == 128
    assert dock.selected_imagery_rows() == ["bottom"] and rows.currentItem() is items[2]
    _turn()
    assert events == []
    # A row that can no longer be drawn loses its box where it stands.
    answer[0] = replace(answer[0], ticked=False, state="unavailable", checkable=False)
    dock.set_imagery_rows(answer, "")
    assert rows.item(0) is items[0]
    assert items[0].data(Qt.ItemDataRole.CheckStateRole) is None


def test_other_rows_fill_the_list_anew_and_keep_what_was_selected_and_current(listed):
    dock, rows, events = listed
    dock.select_imagery_rows(["bottom"])
    rows.setCurrentItem(rows.item(2))
    panned = [row for row in _rows() if row.capture_id != "top"]
    dock.set_imagery_rows(panned, "")
    assert dock.imagery_row_ids() == ["middle", "bottom", "analysis"]
    assert dock.selected_imagery_rows() == ["bottom"]
    assert rows.currentItem().data(Qt.ItemDataRole.UserRole + 2) == "bottom"
    _turn()
    assert events == []


def test_a_title_that_looks_like_html_is_shown_as_text(listed):
    dock, rows, _events = listed
    answer = _rows()
    answer[0] = replace(answer[0], tooltip="<b>Harbour</b>\nCaptured 2026")
    dock.set_imagery_rows(answer, "")
    assert rows.item(0).toolTip() == "<qt>&lt;b&gt;Harbour&lt;/b&gt;<br>Captured 2026</qt>"


def test_a_moved_row_keeps_its_tick_and_the_new_order_is_reported(listed):
    dock, rows, events = listed
    model = rows.model()
    # What Qt's internal move does with a dragged row: the model moves it.
    assert model.moveRow(model.index(0, 0).parent(), 2, model.index(0, 0).parent(), 0)
    dock.imagery_view._drag_ended()
    assert events == [("order", ["bottom", "top", "middle", "analysis"])]
    ticks = [rows.item(i).checkState() == Qt.CheckState.Checked for i in range(4)]
    assert ticks == [True, True, False, False]


# --- a drag of rows, as the list runs it ------------------------------------------------


def test_rows_sent_during_a_drag_are_held_back_and_asked_for_when_it_ends(listed):
    """Dropped where they were, or given up: no row moved, and the rows a catalog sent
    meanwhile are drawn all the same."""
    dock, rows, events = listed
    arrived = [*_rows(), _row("arrived")]
    during: list = []

    def drag(_actions) -> None:
        # Qt runs the whole drag in here; a catalog lands while it does.
        during.append(rows.dragging)
        dock.set_imagery_rows(arrived, "")
        dock.select_imagery_rows(["arrived"])
        during.append(dock.imagery_row_ids())

    rows._run_drag = drag
    try:
        rows.startDrag(Qt.DropAction.MoveAction)
    finally:
        del rows._run_drag
    assert during == [True, ["top", "middle", "bottom", "analysis"]]
    # Still under way until Qt is done with the mouse; then the order is reported, which
    # the controller answers with the rows as they now are.
    assert rows.dragging and events == []
    _turn()
    assert not rows.dragging
    assert events == [("order", ["top", "middle", "bottom", "analysis"])]
    dock.set_imagery_rows(arrived, "")
    assert dock.imagery_row_ids()[-1] == "arrived"


def test_a_drag_that_changes_nothing_reports_nothing(listed):
    _dock, rows, events = listed
    rows._run_drag = lambda _actions: None
    try:
        rows.startDrag(Qt.DropAction.MoveAction)
    finally:
        del rows._run_drag
    _turn()
    assert events == [] and not rows.dragging


# --- the mouse on a real list -----------------------------------------------------------


@pytest.fixture
def shown(qgis_app):
    """The list by itself, laid out as on a screen, with three rows and their tick boxes."""
    from qgis.PyQt import sip
    from qgis.PyQt.QtWidgets import QAbstractItemView, QListWidgetItem

    from qgis_label_client.dockwidget import ImageList

    rows = ImageList()
    rows.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
    rows.setDefaultDropAction(Qt.DropAction.MoveAction)
    rows.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
    for name in ("top", "middle", "bottom"):
        item = QListWidgetItem(f"2026-01-01 · Example Space\n{name}", rows)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Unchecked)
    rows.resize(320, 240)
    rows.show()
    _turn()
    yield rows
    sip.delete(rows)


def _tick_box(rows, row: int) -> QPoint:
    """The middle of a row's tick box, where the style draws it."""
    from qgis.PyQt.QtWidgets import QStyle, QStyleOptionViewItem

    option = rows.viewOptions() if hasattr(rows, "viewOptions") else QStyleOptionViewItem()
    if not hasattr(rows, "viewOptions"):
        rows.initViewItemOption(option)
    option.rect = rows.visualRect(rows.model().index(row, 0))
    option.features |= QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
    box = rows.style().subElementRect(QStyle.SubElement.SE_ItemViewItemCheckIndicator, option, rows)
    assert box.isValid() and option.rect.contains(box.center())
    return box.center()


def _move(rows, to: QPoint) -> None:
    """The mouse moved to ``to`` with its left button down. Sent as the event itself:
    ``QTest.mouseMove`` moves the pointer of a screen, and there is none here."""
    from qgis.PyQt.QtGui import QMouseEvent

    view = rows.viewport()
    event = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(to),
        QPointF(view.mapToGlobal(to)),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    QCoreApplication.sendEvent(view, event)


def _text(rows, row: int) -> QPoint:
    rect = rows.visualRect(rows.model().index(row, 0))
    return QPoint(rect.right() - 20, rect.center().y())


def _ticked(rows) -> list[bool]:
    return [rows.item(i).checkState() == Qt.CheckState.Checked for i in range(rows.count())]


def _selected(rows) -> list[int]:
    return sorted(index.row() for index in rows.selectedIndexes())


def test_a_click_on_a_tick_box_ticks_the_row_and_selects_nothing(shown):
    """The rows selected are the footprints selected on the map: ticking an image on or
    off must not replace a selection made there."""
    from qgis.PyQt.QtTest import QTest

    rows = shown
    rows.item(2).setSelected(True)
    QTest.mouseClick(rows.viewport(), Qt.MouseButton.LeftButton, pos=_tick_box(rows, 0))
    assert _ticked(rows) == [True, False, False]
    assert _selected(rows) == [2]
    assert not rows.ticking
    # A click on the row itself selects it, as in any list, and ticks nothing.
    QTest.mouseClick(rows.viewport(), Qt.MouseButton.LeftButton, pos=_text(rows, 1))
    assert _selected(rows) == [1]
    assert _ticked(rows) == [True, False, False]


def test_a_hand_that_moves_a_little_on_a_tick_box_still_only_ticks(shown):
    """Between press and release the mouse moves a pixel or two more often than not. Qt's
    list is then in its dragging state, or selecting by dragging: neither is a drag of
    rows, and neither may select the row or start one."""
    from qgis.PyQt.QtTest import QTest

    rows = shown
    drags: list = []
    rows._run_drag = drags.append
    try:
        for selected in ([], [2]):
            rows.clearSelection()
            for row in selected:
                rows.item(row).setSelected(True)
            before = _ticked(rows)[0]
            at = _tick_box(rows, 0)
            QTest.mousePress(rows.viewport(), Qt.MouseButton.LeftButton, pos=at)
            assert rows.ticking
            _move(rows, at + QPoint(2, 1))
            assert not rows.dragging
            QTest.mouseRelease(rows.viewport(), Qt.MouseButton.LeftButton, pos=at + QPoint(2, 1))
            assert _ticked(rows)[0] is not before
            assert _selected(rows) == selected
            assert not rows.ticking
        # Pulled a long way off the box: still no drag of the rows selected elsewhere.
        at = _tick_box(rows, 0)
        QTest.mousePress(rows.viewport(), Qt.MouseButton.LeftButton, pos=at)
        _move(rows, at + QPoint(5, 30))
        _move(rows, at + QPoint(5, 60))
        QTest.mouseRelease(rows.viewport(), Qt.MouseButton.LeftButton, pos=at + QPoint(5, 60))
        _turn()
    finally:
        del rows._run_drag
    assert drags == [] and not rows.dragging
    assert _selected(rows) == [2]


def test_a_row_pressed_and_pulled_is_dragged(shown):
    from qgis.PyQt.QtTest import QTest

    rows = shown
    drags: list = []
    ended: list = []
    rows._run_drag = lambda actions: drags.append(rows.dragging)
    rows.dragEnded.connect(lambda: ended.append(rows.dragging))
    try:
        at = _text(rows, 1)
        QTest.mousePress(rows.viewport(), Qt.MouseButton.LeftButton, pos=at)
        _move(rows, at + QPoint(0, 20))
        _move(rows, at + QPoint(0, 60))
        QTest.mouseRelease(rows.viewport(), Qt.MouseButton.LeftButton, pos=at + QPoint(0, 60))
        _turn()
    finally:
        del rows._run_drag
    # Under way while Qt ran it, over once it said so.
    assert drags == [True] and ended == [False]
    assert _selected(rows) == [1]


def _usable(dock, rows) -> None:
    """The panel's list as when signed in and on the screen: switched on, its group
    open, and shown. Qt's list ignores a mouse that moves over it while it is hidden."""
    from qgis.gui import QgsCollapsibleGroupBox

    rows.setEnabled(True)
    parent = rows.parentWidget()
    while parent is not None:
        if isinstance(parent, QgsCollapsibleGroupBox):
            parent.setCollapsed(False)
        parent = parent.parentWidget()
    dock.resize(460, 1400)
    dock.show()
    _turn()
    assert rows.isVisible() and rows.isEnabled()


def test_a_tick_answered_with_new_rows_is_drawn_whatever_state_qt_is_in(listed):
    """The whole of it, as in the panel: press on a tick box, a pixel of movement,
    release; the controller answers the tick with the row saying something else."""
    from qgis.PyQt.QtTest import QTest
    from qgis.PyQt.QtWidgets import QAbstractItemView

    dock, rows, events = listed
    _usable(dock, rows)
    rows.item(2).setSelected(True)
    events.clear()
    answer = _rows()
    answer[1] = replace(answer[1], ticked=True, state="shown-covered", greyed=False, text="On")

    def controller(_capture_id, _ticked):
        dock.set_imagery_rows(answer, "")

    dock.imageryImageToggled.connect(controller)
    try:
        at = _tick_box(rows, 1)
        QTest.mousePress(rows.viewport(), Qt.MouseButton.LeftButton, pos=at)
        _move(rows, at + QPoint(1, 1))
        # Qt's own state says "dragging" from here to the end of the release.
        assert rows.state() == QAbstractItemView.State.DraggingState and not rows.dragging
        QTest.mouseRelease(rows.viewport(), Qt.MouseButton.LeftButton, pos=at + QPoint(1, 1))
        assert rows.item(1).checkState() == Qt.CheckState.Checked
        _turn()
    finally:
        dock.imageryImageToggled.disconnect(controller)
    assert ("toggled", "middle", True) in events
    assert rows.item(1).text() == "On"
    assert rows.item(1).foreground().color().alpha() == 255
    # The tick selected nothing, so the map's footprints were not asked to change.
    assert dock.selected_imagery_rows() == ["bottom"]
    assert not any(event[0] == "selected" for event in events)


def test_two_quick_clicks_on_a_tick_box_do_not_zoom(listed):
    from qgis.PyQt.QtTest import QTest

    dock, rows, events = listed
    _usable(dock, rows)
    QTest.mouseDClick(rows.viewport(), Qt.MouseButton.LeftButton, pos=_tick_box(rows, 0))
    _turn()
    assert not any(event[0] == "zoom" for event in events)
    QTest.mouseDClick(rows.viewport(), Qt.MouseButton.LeftButton, pos=_text(rows, 0))
    _turn()
    assert ("zoom", "top") in events


# --- the view the list is of ------------------------------------------------------------


def _streaming_over(extent, rotation: float):
    """The imagery controller of a plugin whose map shows ``extent`` (EPSG:3857)."""
    from qgis.core import QgsCoordinateReferenceSystem, QgsMapSettings, QgsRectangle
    from qgis.PyQt.QtCore import QSize

    from qgis_label_client import imagerystream

    settings = QgsMapSettings()
    settings.setDestinationCrs(QgsCoordinateReferenceSystem("EPSG:3857"))
    settings.setOutputSize(QSize(800, 800))
    settings.setExtent(QgsRectangle(*extent))
    settings.setRotation(rotation)
    canvas = SimpleNamespace(mapSettings=lambda: settings, extent=settings.visibleExtent)
    plugin = SimpleNamespace(iface=SimpleNamespace(mapCanvas=lambda: canvas))
    return imagerystream.ImageryStreaming(plugin)


#: A square of about 11 km, in Web Mercator metres, over open sea.
SEA = (-3_345_000.0, 1_113_000.0, -3_334_000.0, 1_124_000.0)


def test_the_view_of_a_rotated_map_is_its_own_outline_not_its_box(qgis_app):
    from qgis_label_client.core import imagerylist

    turned = _streaming_over(SEA, 45.0)
    box = turned._canvas_bbox(quiet=True)
    ring = turned._view_polygon()
    assert box is not None and ring is not None and len(ring) == 32
    west, south, east, north = box
    # The outline lies in its box and touches all four sides of it.
    assert all(west - 1e-9 <= lon <= east + 1e-9 for lon, _lat in ring)
    assert min(lon for lon, _lat in ring) == pytest.approx(west, abs=1e-6)
    assert max(lat for _lon, lat in ring) == pytest.approx(north, abs=1e-6)
    width, height = east - west, north - south
    middle = capture(
        1,
        OLD,
        (west + 0.45 * width, south + 0.45 * height, east - 0.45 * width, north - 0.45 * height),
    )
    corner = capture(2, OLD, (west, north - 0.1 * height, west + 0.1 * width, north))
    # The corner of the box is not on the screen: a quarter of the box is not.
    assert imagerylist.in_view([middle, corner], box) == [middle, corner]
    assert imagerylist.in_view([middle, corner], box, ring) == [middle]

    # Not rotated, in a projection whose views are boxes in degrees: the same answers.
    level = _streaming_over(SEA, 0.0)
    box, ring = level._canvas_bbox(quiet=True), level._view_polygon()
    west, south, east, north = box
    width, height = east - west, north - south
    corner = capture(2, OLD, (west, north - 0.1 * height, west + 0.1 * width, north))
    assert imagerylist.in_view([corner], box) == [corner]
    assert imagerylist.in_view([corner], box, ring) == [corner]


# --- the zoom the view's tiles come from ---------------------------------------------------


def _streaming_at(crs: str, resolution: float, dense: float):
    """The imagery controller of a plugin whose map, in ``crs``, shows 112°E 41°N at
    ``resolution`` Web Mercator metres to a point of the screen, ``dense`` pixels to a
    point."""
    from qgis.core import (
        QgsCoordinateReferenceSystem,
        QgsCoordinateTransform,
        QgsMapSettings,
        QgsPointXY,
        QgsProject,
        QgsRectangle,
    )
    from qgis.PyQt.QtCore import QSize

    from qgis_label_client import imagerystream

    project = QgsProject.instance()
    mercator = QgsCoordinateReferenceSystem("EPSG:3857")
    shown = QgsCoordinateReferenceSystem(crs)
    middle = QgsCoordinateTransform(
        QgsCoordinateReferenceSystem("EPSG:4326"), mercator, project
    ).transform(QgsPointXY(112.0, 41.0))
    to_map = QgsCoordinateTransform(mercator, shown, project)
    # The map's own units to a Web Mercator metre, east-west, where the view is.
    west = to_map.transform(QgsPointXY(middle.x() - 500.0, middle.y()))
    east = to_map.transform(QgsPointXY(middle.x() + 500.0, middle.y()))
    units = math.hypot(east.x() - west.x(), east.y() - west.y()) / 1000.0 * resolution
    centre = to_map.transform(middle)
    settings = QgsMapSettings()
    settings.setDestinationCrs(shown)
    settings.setOutputSize(QSize(800, 600))
    settings.setDevicePixelRatio(dense)
    settings.setExtent(
        QgsRectangle(
            centre.x() - 400 * units,
            centre.y() - 300 * units,
            centre.x() + 400 * units,
            centre.y() + 300 * units,
        )
    )
    canvas = SimpleNamespace(
        mapSettings=lambda: settings, center=lambda: settings.visibleExtent().center()
    )
    plugin = SimpleNamespace(iface=SimpleNamespace(mapCanvas=lambda: canvas))
    return imagerystream.ImageryStreaming(plugin)


@pytest.mark.parametrize(
    ("crs", "part", "dense", "zoom"),
    [
        # In the layer's own projection the zoom changes at three quarters of a zoom's
        # resolution; on a dense screen the tiles are one zoom finer.
        ("EPSG:3857", 1.00, 1.0, 14),
        ("EPSG:3857", 0.76, 1.0, 14),
        ("EPSG:3857", 0.74, 1.0, 15),
        ("EPSG:3857", 0.76, 2.0, 15),
        ("EPSG:3857", 0.74, 2.0, 16),
        # In another projection QGIS asks the layer for less, and changes at two thirds.
        ("EPSG:4326", 0.74, 1.0, 14),
        ("EPSG:4326", 0.68, 1.0, 14),
        ("EPSG:4326", 0.65, 1.0, 15),
        ("EPSG:4326", 0.65, 2.0, 16),
        ("EPSG:32649", 0.68, 1.0, 14),
        ("EPSG:32649", 0.65, 1.0, 15),
        ("EPSG:32649", 0.68, 2.0, 15),
    ],
)
def test_the_zoom_of_a_view_is_the_one_qgis_draws_it_from(qgis_app, crs, part, dense, zoom):
    """Each zoom here is the one QGIS 3.44.13 asked an XYZ layer's server for in such a
    view, at ``part`` of zoom 14's resolution: seen once by hand, on a server of its own,
    since no test here goes over a network. This holds the plugin's reckoning to it."""
    from qgis_label_client.core import imagerysource as rules

    streaming = _streaming_at(crs, rules.zoom_resolution(14) * part, dense)
    assert streaming._view_zoom() == zoom


# --- image adjustments and opacity -----------------------------------------------------------


@pytest.fixture
def adjusting(dock):
    from qgis_label_client.core.imagetone import DEFAULT_ADJUSTMENTS

    events: list = []
    dock.set_image_adjustments(DEFAULT_ADJUSTMENTS)
    dock.set_imagery_opacity(1.0)
    dock.imageryAdjusted.connect(events.append)
    dock.imageryOriginalHeld.connect(events.append)
    dock.imageryOpacityChanged.connect(events.append)
    yield dock, dock.image_adjustments, events
    for signal in (dock.imageryAdjusted, dock.imageryOriginalHeld, dock.imageryOpacityChanged):
        signal.disconnect(events.append)


def test_the_adjustments_start_folded_with_what_is_on_in_the_heading(adjusting):
    from qgis_label_client.core.imagetone import AS_DELIVERED, Adjustments

    dock, controls, events = adjusting
    group = controls._group
    assert group.title() == "Image adjustments · Auto" and group.isCollapsed()
    assert not controls.reset_button.isEnabled() and controls.original_button.isEnabled()
    dock.set_image_adjustments(Adjustments(brightness=0.15, saturation=-0.1, gamma=1.0))
    assert group.title() == "Image adjustments · Auto, adjusted"
    values = {name: label.text() for name, label in controls.values.items()}
    assert values == {
        "brightness": "+15",
        "contrast": "0",
        "saturation": "\N{MINUS SIGN}10",
        "gamma": "3.00",
    }
    dock.set_image_adjustments(AS_DELIVERED)
    assert group.title() == "Image adjustments · As delivered"
    assert controls.reset_button.isEnabled() and not controls.original_button.isEnabled()
    # Showing what is set is not setting it.
    assert events == []
    # The name its folded state is kept under does not change with what is on.
    assert group.objectName() == "cvi_image_adjustments"


def test_every_adjustment_is_reported_once_with_all_the_others(adjusting):
    from qgis_label_client.core.imagetone import DEFAULT_ADJUSTMENTS, Adjustments

    _dock, controls, events = adjusting
    controls.sliders["contrast"].setValue(5)
    controls.auto.click()
    controls.sliders["gamma"].setValue(-20)
    assert events == [
        Adjustments(contrast=0.25),
        Adjustments(auto=False, contrast=0.25),
        Adjustments(auto=False, contrast=0.25, gamma=-1.0),
    ]
    events.clear()
    controls.reset_button.click()
    assert events == [DEFAULT_ADJUSTMENTS]
    assert [slider.value() for slider in controls.sliders.values()] == [0, 0, 0, 0]
    assert controls.auto.isChecked()


def test_the_original_is_asked_for_while_the_button_is_down(adjusting):
    from qgis.PyQt.QtTest import QTest

    _dock, controls, events = adjusting
    button = controls.original_button
    QTest.mousePress(button, Qt.MouseButton.LeftButton)
    assert events == [True]
    QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
    assert events == [True, False]
    events.clear()
    QTest.keyPress(button, Qt.Key.Key_Space)
    assert events == [True]
    QTest.keyRelease(button, Qt.Key.Key_Space)
    assert events == [True, False]


def test_the_mouse_wheel_scrolls_the_panel_and_moves_no_slider(adjusting):
    from qgis.PyQt.QtGui import QWheelEvent

    _dock, controls, events = adjusting
    for slider in (*controls.sliders.values(), controls.opacity.slider):
        before = slider.value()
        wheel = QWheelEvent(
            QPointF(5, 5),
            QPointF(slider.mapToGlobal(QPoint(5, 5))),
            QPoint(0, 0),
            QPoint(0, -120),
            Qt.MouseButton.NoButton,
            Qt.KeyboardModifier.NoModifier,
            Qt.ScrollPhase.NoScrollPhase,
            False,
        )
        QCoreApplication.sendEvent(slider, wheel)
        assert slider.value() == before and not wheel.isAccepted()
    assert events == []


def test_the_opacity_slider_shows_the_layers_and_reports_only_its_own_moves(adjusting):
    dock, controls, events = adjusting
    opacity = controls.opacity
    # Set in QGIS to something between two steps of this slider: said as it is.
    dock.set_imagery_opacity(0.37)
    assert opacity.value.text() == "37%" and opacity.slider.value() == 7
    assert opacity.isEnabled() and events == []
    opacity.slider.setValue(9)
    assert events == [0.45]
    # With no imagery layer there is nothing to set.
    dock.set_imagery_opacity(None)
    assert not opacity.isEnabled() and opacity.value.text() == "100%"
    assert len(events) == 1


def test_the_opacity_slider_folds_away_with_the_adjustments(adjusting):
    from qgis_label_client.core.imagetone import Adjustments

    dock, controls, events = adjusting
    group = controls._group
    assert controls.opacity.parentWidget() is group
    # Folded, the heading is all there is to say why the imagery looks faded.
    dock.set_imagery_opacity(0.4)
    assert group.title() == "Image adjustments · Auto, 40% opacity"
    dock.set_image_adjustments(Adjustments(brightness=0.15))
    assert group.title() == "Image adjustments · Auto, adjusted, 40% opacity"
    # Reset is for the image adjustments: the opacity is the layer's.
    controls.reset_button.click()
    assert group.title() == "Image adjustments · Auto, 40% opacity"
    assert controls.opacity.slider.value() == 8 and events == [Adjustments()]
    dock.set_imagery_opacity(None)
    assert group.title() == "Image adjustments · Auto"
