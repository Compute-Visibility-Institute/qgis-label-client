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


#: A view turned 45 degrees: the diamond inside VIEW, whose box in degrees is VIEW itself.
TURNED = [(-29.95, 10.0), (-29.9, 10.05), (-29.95, 10.1), (-30.0, 10.05)]


def test_a_turned_view_holds_what_it_shows_not_what_its_box_holds():
    """On a rotated map the view's box in degrees reaches past its corners."""
    middle = capture(1, OLD, (-29.96, 10.04, -29.94, 10.06))
    around = capture(2, OLD, (-30.5, 9.5, -29.5, 10.5))
    # In corners of the box the diamond does not reach.
    south_east = capture(3, OLD, (-29.92, 10.0, -29.9, 10.02))
    north_east = capture(4, OLD, (-29.92, 10.08, -29.9, 10.1))
    box_only = replace(capture(5, OLD, (-30.0, 10.0, -29.98, 10.02)), rings=(), shape=())
    order = [middle, around, south_east, north_east, box_only]
    assert imagerylist.in_view(order, VIEW) == order
    assert imagerylist.in_view(order, VIEW, TURNED) == [middle, around]
    assert rules.footprint_meets_polygon(south_east, TURNED) is False
    # Over the diamond's northern tip, no corner of the image in the view: its sides
    # pass through the view's, and that is enough.
    crossing = capture(6, OLD, (-29.97, 10.095, -29.93, 10.2))
    assert imagerylist.in_view([crossing], VIEW, TURNED) == [crossing]
    # One corner of an image just inside the view.
    reaching = capture(7, OLD, (-29.94, 10.0, -29.9, 10.03))
    assert imagerylist.in_view([reaching], VIEW, TURNED) == [reaching]
    # The same view as its own box: the answers of the box.
    square = [(-30.0, 10.0), (-29.9, 10.0), (-29.9, 10.1), (-30.0, 10.1)]
    assert imagerylist.in_view(order, VIEW, square) == order


def test_a_turned_view_inside_a_hole_of_a_footprint_is_not_in_it():
    outer = [[-31.0, 9.0], [-29.0, 9.0], [-29.0, 11.0], [-31.0, 11.0], [-31.0, 9.0]]
    hole = [[-30.5, 9.5], [-29.5, 9.5], [-29.5, 10.5], [-30.5, 10.5], [-30.5, 9.5]]
    holed = capture(1, OLD, geometry={"type": "Polygon", "coordinates": [outer, hole]})
    assert imagerylist.in_view([holed], VIEW, TURNED) == []
    # Two parts of one footprint that overlap have pixels where they do, not a hole.
    parts = [
        [[[-30.2, 9.8], [-29.93, 9.8], [-29.93, 10.3], [-30.2, 10.3], [-30.2, 9.8]]],
        [[[-29.97, 9.8], [-29.7, 9.8], [-29.7, 10.3], [-29.97, 10.3], [-29.97, 9.8]]],
    ]
    overlapping = capture(2, OLD, geometry={"type": "MultiPolygon", "coordinates": parts})
    seam = (-29.96, 10.04, -29.94, 10.06)
    assert imagerylist.in_view([overlapping], seam) == [overlapping]
    assert imagerylist.in_view([overlapping], seam, TURNED) == [overlapping]


def test_an_image_without_a_footprint_is_never_in_view():
    placeless = replace(capture(1, OLD, VIEW), bounds=None, rings=(), shape=())
    assert imagerylist.in_view([placeless], VIEW) == []
    assert rules.footprint_meets_polygon(placeless, TURNED) is False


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
    assert "Add imagery layer with Analysis (4-band) opens it on its own." in row.tooltip
    # One with nothing to stream at all is not said to open any other way: a PlanetScope
    # record with only a thumbnail and the vendor's delivery, say.
    nothing = named(capture(3, NEW, VIEW, assets=("thumbnail", "raw"), source="planetscope"))
    row = imagerylist.row(nothing, rules.StackState(False, False, starts_off=True))
    assert (row.state, row.checkable) == ("unavailable", False)
    assert "Analysis" not in row.tooltip
    assert "it has no image to open on its own" in row.tooltip


def test_an_image_in_none_of_the_layers_in_the_project_says_which_layer_draws_it():
    """A PlanetScope image has a visual image only: beside the NIR layer alone, a tick
    on it draws nothing, and its row says so in place of saying it is drawn."""
    square = named(capture(1, NEW, VIEW, gsd=3.0, assets=("visual",), source="planetscope"))
    ticked = states_of([square], {square.capture_id: True})
    (row,) = imagerylist.rows([square], ticked, layers={"nir"})
    assert (row.state, row.ticked, row.greyed, row.checkable) == (
        "other-rendering",
        True,
        True,
        True,
    )
    assert "Only in the Visual layer" in row.text
    assert "it has no NIR image" in row.tooltip
    assert "Add imagery layer with Visual draws it." in row.tooltip
    # With the Visual layer in the project too, or no combined layer yet, it is drawn.
    for layers in ({"visual", "nir"}, {"visual"}, set()):
        (row,) = imagerylist.rows([square], ticked, layers=layers)
        assert (row.state, row.greyed) == ("shown", False)
    # Unticked, it says what a tick is for, as ever.
    (row,) = imagerylist.rows([square], states_of([square]), layers={"nir"})
    assert row.state == "starts-off"
    # A purchased image with both renderings is drawn in either layer.
    bought = named(capture(2, NEW, VIEW))
    (row,) = imagerylist.rows([bought], states_of([bought]), layers={"nir"})
    assert row.state == "shown"


def test_a_planetscope_row_says_what_it_is_and_starts_unticked():
    """One list for both kinds of image: a PlanetScope row is told apart by its name,
    and is off until somebody ticks it."""
    square = named(
        capture(1, NEW, VIEW, gsd=3.0, assets=("visual", "thumbnail", "raw"), source="planetscope")
    )
    assert square.starts_off and square.catalogue is rules.PLANETSCOPE
    states = states_of([square])
    assert states[square.capture_id] == rules.StackState(False, False, starts_off=True)
    (row,) = imagerylist.rows([square], states)
    assert (row.state, row.ticked, row.greyed, row.checkable) == ("starts-off", False, True, True)
    # Named by its kind, whatever supplier the catalog records for it.
    assert row.text.startswith("2026-01-01 · PlanetScope · 3 m")
    assert "Off until ticked" in row.text
    assert "PlanetScope images start off and are not downloaded." in row.tooltip
    assert "PlanetScope image\n" in row.tooltip and "Example Space" in row.tooltip
    # Ticked, it is drawn in the same layer as every other image.
    ticked = states_of([square], {square.capture_id: True})
    (row,) = imagerylist.rows([square], ticked)
    assert (row.state, row.ticked, row.greyed) == ("shown", True, False)
    assert "Drawn in the imagery layer." in row.tooltip
    # Before the stack is worked out, a row is as the layer would draw it by itself.
    assert imagerylist.row(square, None).state == "starts-off"
    # A purchased image says nothing of the kind.
    bought = named(capture(2, NEW, VIEW))
    row = imagerylist.row(bought, rules.StackState(True, False))
    assert "PlanetScope" not in row.text and "PlanetScope" not in row.tooltip
    assert row.text.startswith("2026-01-01 · Example Space")


def test_a_planetscope_image_under_a_newer_outline_says_it_is_covered():
    """Covered and off for two reasons: the row gives the one a tick would not undo."""
    cover = named(capture(2, NEW, (-30.05, 9.95, -29.85, 10.15)))
    square = named(capture(1, OLD, VIEW, gsd=3.0, assets=("visual",), source="planetscope"))
    states = states_of([square, cover])
    assert states[square.capture_id] == rules.StackState(False, True, starts_off=True)
    rows = {row.capture_id: row for row in imagerylist.rows([cover, square], states)}
    assert rows[square.capture_id].state == "covered"
    # Ticked all the same, it is on though covered, as a purchased image would be.
    states = states_of([square, cover], {square.capture_id: True})
    (row,) = imagerylist.rows([square], states)
    assert (row.state, row.ticked) == ("shown-covered", True)


def test_the_line_above_the_list_is_one_for_every_image():
    assert imagerylist.summary(None) == (
        "Show the imagery footprints or add an imagery layer to list the images in view."
    )
    assert imagerylist.summary(2) == "2 image(s) in view, top first."


def test_an_image_that_could_not_be_read_says_so_while_it_is_tried_again():
    """It is on, and ticked, but not drawn: the images under it are, until it can be."""
    failing = named(capture(1, NEW, VIEW))
    states = states_of([failing])
    row = imagerylist.rows([failing], states, failing={failing.capture_id})[0]
    assert (row.state, row.ticked, row.greyed, row.checkable) == ("failing", True, True, True)
    assert "Could not be read; trying again" in row.text
    # Turned off, it is simply off: nothing is tried.
    off = states_of([failing], {failing.capture_id: False})
    row = imagerylist.rows([failing], off, failing={failing.capture_id})[0]
    assert row.state == "off"


def test_the_images_above_are_named_by_the_order_drawn():
    assert imagerylist.above_words(False) == "newer images"
    assert imagerylist.above_words(False, several=True) == "newer images"
    assert imagerylist.above_words(True) == "images above"
    assert imagerylist.above_words(True, several=True) == "the images above them"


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
    records = [capture(n, NEW, (-30.0 + n, 10.0, -29.9 + n, 10.1)) for n in range(1, 6)]
    rows = imagerylist.rows(records, states_of(records), limit=3)
    assert [row.capture_id for row in rows] == [record.capture_id for record in records[:3]]
    assert imagerylist.summary(5, limit=3) == (
        "The top 3 of 5 images in view; zoom in to list the rest."
    )
    assert imagerylist.summary(2) == "2 image(s) in view, top first."
    assert "Reset to defaults" in imagerylist.summary(2, custom_order=True)
    assert imagerylist.summary(0) == "No catalog images in view."
    assert "footprints" in imagerylist.summary(None)


def test_with_more_in_view_than_the_list_holds_the_images_that_are_on_come_first():
    """A view over hundreds of PlanetScope squares nobody ticked, mostly newer than the
    purchased imagery: the purchased images the layer draws are still listed."""
    squares = [
        capture(n, NEW, VIEW, assets=("visual",), outline=False, source="planetscope")
        for n in range(1, 251)
    ]
    bought = [capture(300 + n, OLD, (-30.0 + n, 10.0, -29.9 + n, 10.1)) for n in range(1, 4)]
    ticked = squares[240]
    # As drawn, top first: every square is newer than the purchased images.
    visible = [*squares, *bought]
    states = states_of(visible, {ticked.capture_id: True})
    listed = imagerylist.listed(visible, states)
    assert len(listed) == imagerylist.ROW_LIMIT
    ids = [record.capture_id for record in listed]
    assert {ticked.capture_id, *(record.capture_id for record in bought)} <= set(ids)
    # In the order drawn all the same: the rest of the rows are the topmost squares.
    assert listed == [r for r in visible if r.capture_id in set(ids)]
    assert ids[:196] == [record.capture_id for record in squares[:196]]
    rows = imagerylist.rows(visible, states)
    assert [row.capture_id for row in rows] == ids
    assert [row.state for row in rows][-4:] == ["shown"] * 4
    assert imagerylist.summary(len(visible), drawn_first=True) == (
        "200 of 253 images in view, those drawn first; zoom in to list the rest."
    )
    # With fewer in view than the list holds, or every image on, it is the top as ever.
    assert imagerylist.listed(visible[:150], states) == visible[:150]
    all_on = states_of(squares, dict.fromkeys((r.capture_id for r in squares), True))
    assert imagerylist.listed(squares, all_on) == squares[: imagerylist.ROW_LIMIT]
    # More on than the list holds: the topmost of those.
    assert imagerylist.listed(visible, all_on | states_of(bought), limit=5) == squares[:5]
