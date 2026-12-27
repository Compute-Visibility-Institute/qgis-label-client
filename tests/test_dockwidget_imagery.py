"""The panel's "Images in view" list: rows drawn, ticks and drops reported, nothing echoed.

Against the stubs: the list's rows round-trip through the stub ``QListWidget``. What Qt
does during a click or a drag is Qt's (``test_dockwidget_imagery_qt.py`` has the real
list); what is tested here is what the panel does around it. The stubs run no event loop:
what the panel puts off to the next turn of it is called here by hand.
"""

from __future__ import annotations

from dataclasses import replace

from qgis.PyQt.QtCore import Qt
from qgis.PyQt.QtWidgets import QAbstractItemView

from qgis_label_client.core.imagerylist import ImageRow
from qgis_label_client.dockwidget import IMAGE_ROLE, LabelClientDock


def _row(capture_id: str, *, ticked=True, state="shown", checkable=True) -> ImageRow:
    return ImageRow(
        capture_id=capture_id,
        state=state,
        ticked=ticked,
        greyed=state not in ("shown", "shown-covered"),
        checkable=checkable,
        text=f"2026-01-01 · Example Space · 0.5 m\n{capture_id}",
        tooltip=capture_id,
    )


ROWS = [_row("top"), _row("middle", ticked=False, state="covered"), _row("bottom")]


def _dock() -> tuple[LabelClientDock, list]:
    dock = LabelClientDock(None)
    events: list = []
    dock.imageryImageToggled.connect(lambda cid, on: events.append(("toggled", cid, on)))
    dock.imageryOrderChanged.connect(lambda order: events.append(("order", order)))
    dock.imageryRowsSelected.connect(lambda ids, rows: events.append(("selected", ids, rows)))
    dock.imageryZoomRequested.connect(lambda cid: events.append(("zoom", cid)))
    dock.set_imagery_rows(ROWS, "3 image(s) in view, top first.")
    return dock, events


def test_rows_are_drawn_top_first_with_their_ticks():
    dock, events = _dock()
    assert dock.imagery_row_ids() == ["top", "middle", "bottom"]
    states = [dock.imagery_list.item(i).checkState() for i in range(3)]
    assert states == [Qt.CheckState.Checked, Qt.CheckState.Unchecked, Qt.CheckState.Checked]
    # Drawing rows is not a choice.
    assert events == []


def test_a_row_without_a_drawable_image_has_no_tick_box():
    dock, _events = _dock()
    dock.set_imagery_rows(
        [_row("analysis", ticked=False, state="unavailable", checkable=False)], ""
    )
    item = dock.imagery_list.item(0)
    assert not int(item.flags()) & int(Qt.ItemFlag.ItemIsUserCheckable)
    assert item.checkState() == 0  # never given a check state, so Qt draws no box


def test_a_tick_is_reported_once_and_other_row_changes_are_not():
    dock, events = _dock()
    item = dock.imagery_list.item(1)
    item.setCheckState(Qt.CheckState.Checked)
    dock.imagery_view._row_changed(item)
    # Qt reports a row again when anything about it changes; the tick is not new then.
    dock.imagery_view._row_changed(item)
    dock.imagery_view._report_ticks()
    assert events == [("toggled", "middle", True)]
    dock.imagery_list.item(0).setCheckState(Qt.CheckState.Unchecked)
    dock.imagery_view._row_changed(dock.imagery_list.item(0))
    dock.imagery_view._report_ticks()
    assert events[-1] == ("toggled", "top", False)
    # Reported, a tick is not reported again.
    dock.imagery_view._report_ticks()
    assert len(events) == 2


def test_a_tick_is_reported_only_once_qt_is_done_with_the_click():
    """The controller answers a tick with new rows. Inside the click that made the tick,
    Qt has yet to use the row clicked and to end the state the list is in: the answer
    would be drawn under it, or not at all."""
    dock, events = _dock()
    item = dock.imagery_list.item(1)
    item.setCheckState(Qt.CheckState.Checked)
    dock.imagery_view._row_changed(item)
    assert events == []
    # Ticked twice before the event loop turns: the tick that stands is the one reported.
    item.setCheckState(Qt.CheckState.Unchecked)
    dock.imagery_view._row_changed(item)
    dock.imagery_view._report_ticks()
    assert events == [("toggled", "middle", False)]


def test_a_ticked_row_is_drawn_again_where_it_is():
    """The same images in the same order: nothing is taken out of the list, so the
    selection, the current row and the scroll position stay as they are."""
    dock, events = _dock()
    items = [dock.imagery_list.item(index) for index in range(3)]
    answer = [
        ROWS[0],
        replace(ROWS[1], ticked=True, state="shown-covered", greyed=False, text="On though"),
        ROWS[2],
    ]
    dock.set_imagery_rows(answer, "")
    assert [dock.imagery_list.item(index) for index in range(3)] == items
    assert items[1].text() == "On though"
    assert items[1].checkState() == Qt.CheckState.Checked
    assert events == []
    # The tick drawn is the one a later change is told from.
    items[1].setCheckState(Qt.CheckState.Unchecked)
    dock.imagery_view._row_changed(items[1])
    dock.imagery_view._report_ticks()
    assert events == [("toggled", "middle", False)]


def test_a_mouse_pressed_and_moved_does_not_hold_rows_back():
    """Qt's list is in its dragging state from the first move of a pressed mouse, and
    still is while a click's tick is answered. That is not a drag of rows."""
    dock, _events = _dock()
    dock.imagery_list.state = lambda: QAbstractItemView.State.DraggingState
    dock.set_imagery_rows([_row("arrived")], "")
    assert dock.imagery_row_ids() == ["arrived"]


def test_rows_dropped_in_a_new_order_are_reported_top_first():
    dock, events = _dock()
    rows = dock.imagery_list._rows
    rows.insert(0, rows.pop(2))  # what Qt does when "bottom" is dragged to the top
    dock.imagery_view._drag_ended()
    assert events == [("order", ["bottom", "top", "middle"])]
    # Whatever the controller answers next is drawn, even rows equal to the old ones.
    dock.set_imagery_rows(ROWS, "")
    assert dock.imagery_row_ids() == ["top", "middle", "bottom"]


def test_a_drag_that_moves_nothing_is_not_reported():
    dock, events = _dock()
    first = dock.imagery_list.item(0)
    dock.imagery_view._drag_ended()
    assert events == []
    # And the rows are still the rows drawn: the same ones again change nothing.
    dock.set_imagery_rows(list(ROWS), "")
    assert dock.imagery_list.item(0) is first


def test_rows_sent_during_a_drag_wait_for_its_end():
    """A catalog landing mid-drag must not pull rows from under it; asked again after."""
    dock, events = _dock()
    dock.imagery_list.dragging = True
    dock.set_imagery_rows([_row("arrived")], "")
    assert dock.imagery_row_ids() == ["top", "middle", "bottom"]
    dock.imagery_list.dragging = False
    dock.imagery_view._drag_ended()  # dropped where it was: no move, but rows are stale
    assert events == [("order", ["top", "middle", "bottom"])]
    dock.set_imagery_rows([_row("arrived")], "")
    assert dock.imagery_row_ids() == ["arrived"]


def test_rows_sent_during_a_drag_given_up_are_asked_for_again():
    """Escape, or a drop outside the list: no rows moved, and the rows held back must
    not stay undrawn until something else changes."""
    dock, events = _dock()
    dock.imagery_list.dragging = True
    dock.set_imagery_rows([*ROWS, _row("arrived")], "")
    dock.select_imagery_rows(["arrived"])  # a selection on the map waits too
    dock.imagery_list.dragging = False
    dock.imagery_view._drag_ended()
    assert events == [("order", ["top", "middle", "bottom"])]
    events.clear()
    # Asked once: a second drag that changes nothing reports nothing.
    dock.set_imagery_rows(ROWS, "")
    dock.imagery_view._drag_ended()
    assert events == []


def test_the_same_rows_are_not_drawn_again():
    """A pan that changes nothing keeps the rows; other images fill the list anew."""
    dock, _events = _dock()
    first = dock.imagery_list.item(0)
    dock.set_imagery_rows(list(ROWS), "Panned a little.")
    assert dock.imagery_list.item(0) is first
    dock.set_imagery_rows([ROWS[1], ROWS[0], ROWS[2]], "")
    assert dock.imagery_row_ids() == ["middle", "top", "bottom"]
    assert dock.imagery_list.item(1) is not first


def test_a_row_that_loses_its_image_loses_its_tick_box_in_place():
    dock, _events = _dock()
    dock.set_imagery_rows(
        [ROWS[0], ROWS[1], _row("bottom", ticked=False, state="unavailable", checkable=False)],
        "",
    )
    item = dock.imagery_list.item(2)
    assert not int(item.flags()) & int(Qt.ItemFlag.ItemIsUserCheckable)
    assert item.data(Qt.ItemDataRole.CheckStateRole) is None


def test_a_title_that_looks_like_html_is_shown_as_text():
    """Qt reads a tooltip that looks like HTML as HTML; a title comes from the catalog."""
    dock, _events = _dock()
    dock.set_imagery_rows([replace(ROWS[0], tooltip="<b>Harbour</b> & quay\nCaptured 2026")], "")
    tooltip = dock.imagery_list.item(0).toolTip()
    assert tooltip == "<qt>&lt;b&gt;Harbour&lt;/b&gt; &amp; quay<br>Captured 2026</qt>"


def test_selections_made_for_the_map_are_not_reported_back():
    dock, events = _dock()
    dock.select_imagery_rows(["middle"])
    dock.imagery_view._rows_selected()  # Qt's selection signal, while nothing selects
    # The rows selected, then every row: the map changes only the footprints listed.
    assert events == [("selected", [], ["top", "middle", "bottom"])]
    events.clear()
    dock.imagery_view._selecting = True
    dock.imagery_view._rows_selected()
    assert events == []


def test_a_double_click_asks_to_zoom_to_that_image():
    dock, events = _dock()
    dock.imagery_view._row_activated(dock.imagery_list.item(2))
    assert events == [("zoom", "bottom")]
    assert dock.imagery_list.item(2).data(IMAGE_ROLE) == "bottom"
    # Two quick clicks on a tick box are two ticks.
    dock.imagery_list.ticking = True
    dock.imagery_view._row_activated(dock.imagery_list.item(2))
    assert events == [("zoom", "bottom")]


def test_the_list_and_reset_reach_the_imagery_controller(fake_iface, monkeypatch):
    """Each section's list and buttons reach the stack of its own catalogue."""
    from qgis_label_client.imagerystream import ImageryStack
    from qgis_label_client.plugin import LabelClientPlugin

    calls: list = []
    for name in (
        "reset_choices",
        "set_image_shown",
        "set_order",
        "select_footprints",
        "zoom_to_image",
        "show_footprints",
        "add_layer",
    ):
        monkeypatch.setattr(
            ImageryStack,
            name,
            lambda self, *args, name=name: calls.append((self.catalogue.key, name, *args)),
        )
    plugin = LabelClientPlugin(fake_iface)
    plugin.initGui()
    try:
        dock = plugin.dock
        dock.imageryResetChoicesRequested.emit()
        dock.imageryImageToggled.emit("top", False)
        dock.imageryOrderChanged.emit(["bottom", "top"])
        dock.imageryRowsSelected.emit(["top"], ["top", "bottom"])
        purchased, calls[:] = list(calls), []
        # The PlanetScope section: its buttons, and what is done to its own list.
        dock.planetscopeFootprintsRequested.emit()
        dock.planetscopeLayerRequested.emit()
        dock.planetscopeResetChoicesRequested.emit()
        listed = dock.planetscope_view
        listed.imageToggled.emit("square", True)
        listed.orderChanged.emit(["older", "square"])
        listed.rowsSelected.emit(["square"], ["square", "older"])
        listed.zoomRequested.emit("square")
    finally:
        plugin.unload()
    assert purchased == [
        ("purchased", "reset_choices"),
        ("purchased", "set_image_shown", "top", False),
        ("purchased", "set_order", ["bottom", "top"]),
        ("purchased", "select_footprints", ["top"], ["top", "bottom"]),
    ]
    assert calls == [
        ("planetscope", "show_footprints"),
        ("planetscope", "add_layer"),
        ("planetscope", "reset_choices"),
        ("planetscope", "set_image_shown", "square", True),
        ("planetscope", "set_order", ["older", "square"]),
        ("planetscope", "select_footprints", ["square"], ["square", "older"]),
        ("planetscope", "zoom_to_image", "square"),
    ]


def test_each_catalogue_has_its_own_list_in_the_panel():
    """Rows sent for the PlanetScope images go to their list, and leave the other alone."""
    dock, events = _dock()
    planet = [_row("square"), _row("older")]
    dock.set_imagery_rows(planet, "2 image(s) in view, top first.", catalogue="planetscope")
    assert dock.imagery_row_ids() == ["top", "middle", "bottom"]
    assert dock.imagery_row_ids("planetscope") == ["square", "older"]
    assert dock.images_in_view("planetscope") is dock.planetscope_view
    assert dock.images_in_view() is dock.imagery_view
    # A tick in the PlanetScope list is that list's to report, not the purchased one's.
    ticked: list = []
    dock.planetscope_view.imageToggled.connect(lambda *args: ticked.append(args))
    item = dock.planetscope_list.item(1)
    item.setCheckState(Qt.CheckState.Unchecked)
    dock.planetscope_view._row_changed(item)
    dock.planetscope_view._report_ticks()
    assert ticked == [("older", False)]
    assert events == []
