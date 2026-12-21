"""The "Images in view" list: which images it holds, and what each row says. Pure rules.

Made-up footprints over open sea (``cover_helpers``); no imagery, no network, no QGIS.
"""

from __future__ import annotations

from dataclasses import replace

from cover_helpers import NEW, OLD, boxes_cover, capture

from qgis_label_client.core import imagerylist
from qgis_label_client.core import imagerysource as rules

VIEW = (-30.0, 10.0, -29.9, 10.1)


def diamond(cx: float, cy: float, r: float) -> dict:
    ring = [[cx - r, cy], [cx, cy - r], [cx + r, cy], [cx, cy + r], [cx - r, cy]]
    return {"type": "Polygon", "coordinates": [ring]}


# --- which images are in view ------------------------------------------------------------


def test_an_image_is_in_view_when_its_footprint_meets_the_view_not_just_its_box():
    inside = capture(1, OLD, (-29.98, 10.02, -29.92, 10.08))
    around = capture(2, OLD, (-30.5, 9.5, -29.5, 10.5))
    crossing = capture(3, OLD, (-29.95, 10.05, -29.8, 10.2))
    # A diamond whose box overlaps the view's corner while the diamond itself does not.
    corner = capture(4, OLD, geometry=diamond(-29.85, 10.15, 0.07))
    elsewhere = capture(5, OLD, (-28.0, 12.0, -27.9, 12.1))
    order = [inside, around, crossing, corner, elsewhere]
    assert imagerylist.in_view(order, VIEW) == [inside, around, crossing]
    # Kept in the order given; no view, nothing in it.
    assert imagerylist.in_view(order[::-1], VIEW) == [crossing, around, inside]
    assert imagerylist.in_view(order, None) == []


def test_a_view_inside_a_hole_of_a_footprint_is_not_in_it():
    outer = [[-31.0, 9.0], [-29.0, 9.0], [-29.0, 11.0], [-31.0, 11.0], [-31.0, 9.0]]
    hole = [[-30.5, 9.5], [-29.5, 9.5], [-29.5, 10.5], [-30.5, 10.5], [-30.5, 9.5]]
    holed = capture(1, OLD, geometry={"type": "Polygon", "coordinates": [outer, hole]})
    assert imagerylist.in_view([holed], VIEW) == []
    assert imagerylist.in_view([holed], (-30.9, 9.1, -30.8, 9.2)) == [holed]


def test_an_image_without_a_footprint_is_never_in_view():
    placeless = replace(capture(1, OLD, VIEW), bounds=None, rings=(), shape=())
    assert imagerylist.in_view([placeless], VIEW) == []


# --- what each row says ------------------------------------------------------------------


def named(record, **changes):
    return replace(record, supplier="Example Space", title="Harbour south, second pass", **changes)


def states_of(records, choices=None, **kwargs):
    return rules.resolve_stack(records, choices or {}, boxes_cover, **kwargs)


def test_a_row_shows_date_supplier_resolution_title_and_a_tick():
    record = named(capture(1, NEW, VIEW, gsd=0.31))
    row = imagerylist.row(record, rules.StackState(shown=True, covered=False))
    assert row.text == "2026-01-01 · Example Space · 0.31 m\nHarbour south, second pass"
    assert (row.state, row.ticked, row.greyed, row.checkable) == ("shown", True, False, True)
    assert "Drag to change the order" in row.tooltip


def test_rows_say_why_an_image_is_not_drawn():
    under = named(capture(1, OLD, VIEW))
    over = named(capture(2, NEW, (-30.05, 9.95, -29.85, 10.15)))
    covered = imagerylist.rows([over, under], states_of([under, over]))
    assert [row.state for row in covered] == ["shown", "covered"]
    assert covered[1].text.endswith("Covered by newer images · Harbour south, second pass")
    assert (covered[1].ticked, covered[1].greyed, covered[1].checkable) == (False, True, True)
    # In an order somebody dragged, the images over it need not be newer.
    custom = imagerylist.rows([over, under], states_of([under, over]), custom_order=True)
    assert "Covered by images above" in custom[1].text

    turned_on = imagerylist.rows([over, under], states_of([under, over], {under.capture_id: True}))
    assert turned_on[1].state == "shown-covered"
    assert (turned_on[1].ticked, turned_on[1].greyed) == (True, False)
    assert "downloaded" in turned_on[1].tooltip

    off = imagerylist.rows([over], states_of([over], {over.capture_id: False}))
    assert (off[0].state, off[0].ticked, off[0].greyed) == ("off", False, True)


def test_refused_and_undrawable_images_are_marked():
    refused = named(capture(1, NEW, VIEW))
    row = imagerylist.row(refused, rules.StackState(True, False), {refused.capture_id})
    assert (row.state, row.ticked, row.greyed) == ("refused", True, True)
    assert "Refused by the server" in row.text
    analysis_only = named(capture(2, NEW, VIEW, assets=("analysis",)))
    row = imagerylist.row(analysis_only, rules.StackState(True, False))
    assert (row.state, row.ticked, row.greyed, row.checkable) == ("unavailable", False, True, False)
    assert "No Visual or NIR image" in row.text


def test_a_row_shortens_a_long_title_and_skips_what_is_not_recorded():
    record = replace(
        capture(1, "", VIEW, gsd=None), title="An extraordinarily long scene title " * 3
    )
    row = imagerylist.row(record, rules.StackState(True, False))
    first, second = row.text.split("\n")
    assert first == "undated"
    assert len(second) <= imagerylist.TITLE_LENGTH and second.endswith("n…")
    assert record.title in row.tooltip
    assert imagerylist.resolution_text(15.0) == "15 m"


def test_the_list_holds_the_top_of_the_stack_and_says_how_many_more():
    records = [capture(n, NEW, VIEW) for n in range(1, 6)]
    rows = imagerylist.rows(records, states_of(records), limit=3)
    assert [row.capture_id for row in rows] == [record.capture_id for record in records[:3]]
    assert imagerylist.summary(5, limit=3) == (
        "The top 3 of 5 images in view; zoom in to list the rest."
    )
    assert imagerylist.summary(2) == "2 image(s) in view, top first."
    assert "Reset to defaults" in imagerylist.summary(2, custom_order=True)
    assert imagerylist.summary(0) == "No catalog images in view."
    assert "footprints" in imagerylist.summary(None)
