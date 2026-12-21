"""The panel's "Images in view" list: rows drawn, ticks and drops reported, nothing echoed.

Against the stubs: the list's rows round-trip through the stub ``QListWidget``. What Qt
does during a drag is Qt's; what is tested is what the panel reports once rows have moved.
"""

from __future__ import annotations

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
    dock.imageryRowsSelected.connect(lambda ids: events.append(("selected", ids)))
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
    dock._imagery_row_changed(item)
    # Qt reports a row again when anything about it changes; the tick is not new then.
    dock._imagery_row_changed(item)
    assert events == [("toggled", "middle", True)]
    dock.imagery_list.item(0).setCheckState(Qt.CheckState.Unchecked)
    dock._imagery_row_changed(dock.imagery_list.item(0))
    assert events[-1] == ("toggled", "top", False)


def test_rows_dropped_in_a_new_order_are_reported_top_first():
    dock, events = _dock()
    rows = dock.imagery_list._rows
    rows.insert(0, rows.pop(2))  # what Qt does when "bottom" is dragged to the top
    dock._imagery_rows_dropped()
    assert events == [("order", ["bottom", "top", "middle"])]
    # Whatever the controller answers next is drawn, even rows equal to the old ones.
    dock.set_imagery_rows(ROWS, "")
    assert dock.imagery_row_ids() == ["top", "middle", "bottom"]


def test_a_drop_that_moves_nothing_is_not_reported():
    dock, events = _dock()
    dock._imagery_rows_dropped()
    assert events == []


def test_rows_sent_during_a_drag_wait_for_the_drop():
    """A catalog landing mid-drag must not pull rows from under it; the drop asks again."""
    dock, events = _dock()
    dock.imagery_list.state = lambda: QAbstractItemView.State.DraggingState
    dock.set_imagery_rows([_row("arrived")], "")
    assert dock.imagery_row_ids() == ["top", "middle", "bottom"]
    del dock.imagery_list.state
    dock._imagery_rows_dropped()  # dropped where it was: no move, but rows are stale
    assert events == [("order", ["top", "middle", "bottom"])]
    dock.set_imagery_rows([_row("arrived")], "")
    assert dock.imagery_row_ids() == ["arrived"]


def test_the_same_rows_are_not_drawn_again():
    """A pan that changes nothing keeps the rows, and so the selection and the scroll."""
    dock, _events = _dock()
    first = dock.imagery_list.item(0)
    dock.set_imagery_rows(list(ROWS), "Panned a little.")
    assert dock.imagery_list.item(0) is first
    dock.set_imagery_rows([*ROWS[:2], _row("bottom", ticked=False, state="off")], "")
    assert dock.imagery_list.item(0) is not first


def test_selections_made_for_the_map_are_not_reported_back():
    dock, events = _dock()
    dock.select_imagery_rows(["middle"])
    dock._imagery_rows_selected()  # Qt's selection signal, while nothing selects
    assert events == [("selected", [])]
    events.clear()
    dock._imagery_selecting = True
    dock._imagery_rows_selected()
    assert events == []


def test_a_double_click_asks_to_zoom_to_that_image():
    dock, events = _dock()
    dock._imagery_row_activated(dock.imagery_list.item(2))
    assert events == [("zoom", "bottom")]
    assert dock.imagery_list.item(2).data(IMAGE_ROLE) == "bottom"


def test_the_list_and_reset_reach_the_imagery_controller(fake_iface, monkeypatch):
    from qgis_label_client.imagerystream import ImageryStreaming
    from qgis_label_client.plugin import LabelClientPlugin

    calls: list = []
    for name in ("reset_choices", "set_image_shown", "set_order", "select_footprints"):
        monkeypatch.setattr(
            ImageryStreaming,
            name,
            lambda self, *args, name=name: calls.append((name, *args)),
        )
    plugin = LabelClientPlugin(fake_iface)
    plugin.initGui()
    try:
        dock = plugin.dock
        dock.imageryResetChoicesRequested.emit()
        dock.imageryImageToggled.emit("top", False)
        dock.imageryOrderChanged.emit(["bottom", "top"])
        dock.imageryRowsSelected.emit(["top"])
    finally:
        plugin.unload()
    assert calls == [
        ("reset_choices",),
        ("set_image_shown", "top", False),
        ("set_order", ["bottom", "top"]),
        ("select_footprints", ["top"]),
    ]
