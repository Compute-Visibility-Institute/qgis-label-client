"""Which images the combined layer draws when newer images cover older ones: the pure rules.

The geometry is GEOS's and is tested against a real QGIS in ``test_imagerycover_geos.py``.
Here every image is a rectangle, for which :func:`cover_helpers.boxes_cover` is exact, so
these tests are about who may cover whom, in which order, and what somebody chose.
"""

from __future__ import annotations

import math
from dataclasses import replace

import pytest
from cover_helpers import MID, NEW, OLD, boxes_cover, capture, feature

from qgis_label_client.core import imagerysource as rules

AREA = (-30.0, 10.0, -29.9, 10.1)
AROUND = (-30.05, 9.95, -29.85, 10.15)
WEST_HALF = (-30.05, 9.95, -29.95, 10.15)
EAST_HALF = (-29.95, 9.95, -29.85, 10.15)


class Asked:
    """``covered``, remembering what it was asked."""

    def __init__(self) -> None:
        self.questions: list[tuple[str, list[str]]] = []

    def __call__(self, image, covers) -> bool:
        self.questions.append((image.capture_id, [cover.capture_id for cover in covers]))
        return boxes_cover(image, covers)


def resolve(records, choices=None, covered=boxes_cover, **kwargs):
    return rules.resolve_stack(records, choices or {}, covered, **kwargs)


def test_an_image_wholly_under_a_newer_outline_starts_off():
    old = capture(1, OLD, AREA, outline=False)
    new = capture(2, NEW, AROUND)
    states = resolve([old, new])
    assert states[old.capture_id] == rules.StackState(shown=False, covered=True)
    assert states[new.capture_id] == rules.StackState(shown=True, covered=False)


def test_an_image_partly_under_a_newer_outline_stays_on():
    old = capture(1, OLD, AREA)
    new = capture(2, NEW, (-29.95, 9.95, -29.85, 10.15))
    states = resolve([old, new])
    assert states[old.capture_id] == rules.StackState(shown=True, covered=False)


def test_two_newer_outlines_together_cover_what_neither_covers_alone():
    old = capture(1, OLD, AREA)
    west, east = capture(2, NEW, WEST_HALF), capture(3, MID, EAST_HALF)
    asked = Asked()
    states = resolve([west, old, east], covered=asked)
    assert states[old.capture_id].covered and not states[old.capture_id].shown
    # Asked about both covers together, the newer first.
    assert asked.questions[-1] == (old.capture_id, [west.capture_id, east.capture_id])
    assert resolve([west, old])[old.capture_id].shown
    assert resolve([east, old])[old.capture_id].shown


def test_a_box_never_covers_though_it_can_be_covered():
    old = capture(1, OLD, AREA)
    box = capture(2, NEW, AROUND, outline=False)
    asked = Asked()
    states = resolve([old, box], covered=asked)
    assert states[old.capture_id].shown and not states[old.capture_id].covered
    assert asked.questions == []  # nothing over it could cover it
    # The other way round: a box under a newer outline is covered.
    under = capture(3, OLD, AREA, outline=False)
    over = capture(4, NEW, AROUND)
    assert not resolve([under, over])[under.capture_id].shown


def test_only_newer_images_cover_whatever_the_resolution():
    coarse_new = capture(1, NEW, AREA, gsd=1.5)
    fine_old = capture(2, OLD, AROUND, gsd=0.3)
    states = resolve([fine_old, coarse_new])
    # The finer image is older, so it is drawn under the coarse one and covers nothing.
    assert states[coarse_new.capture_id] == rules.StackState(shown=True, covered=False)
    assert states[fine_old.capture_id].shown
    # Undated is the oldest.
    undated = capture(3, "", AREA)
    assert not resolve([undated, fine_old])[undated.capture_id].shown


def test_somebodys_choice_wins_and_turning_the_cover_off_brings_back_what_it_covered():
    old = capture(1, OLD, AREA)
    new = capture(2, NEW, AROUND)
    turned_on = resolve([old, new], {old.capture_id: True})
    assert turned_on[old.capture_id] == rules.StackState(shown=True, covered=True)
    cover_off = resolve([old, new], {new.capture_id: False})
    assert cover_off[old.capture_id] == rules.StackState(shown=True, covered=False)
    hidden = resolve([old, new], {old.capture_id: False, new.capture_id: True})
    assert not hidden[old.capture_id].shown


def test_a_cover_that_cannot_be_drawn_covers_nothing():
    old = capture(1, OLD, AREA)
    refused = capture(2, NEW, AROUND)
    assert resolve([old, refused], unusable={refused.capture_id})[old.capture_id].shown
    # One without the NIR rendering would leave the NIR layer with a hole.
    visual_only = capture(3, NEW, AROUND, assets=("visual",))
    assert resolve([old, visual_only])[old.capture_id].shown
    old_visual = capture(4, OLD, AREA, assets=("visual",))
    assert not resolve([old_visual, visual_only])[old_visual.capture_id].shown
    # An image with no rendering for the combined layer is not drawn there at all.
    analysis = capture(5, OLD, AREA, assets=("analysis",))
    assert resolve([analysis, refused])[analysis.capture_id].covered is False


def test_an_image_listed_twice_is_not_under_itself():
    """A catalog read while an image is being added can list one on two pages."""
    image = capture(1, NEW, AREA)
    asked = Asked()
    states = resolve([image, image], covered=asked)
    assert states[image.capture_id] == rules.StackState(shown=True, covered=False)
    assert asked.questions == []
    # And it still covers what is under it.
    old = capture(2, OLD, AREA)
    assert not resolve([image, old, image])[old.capture_id].shown


def test_an_image_that_starts_off_is_in_no_tile():
    old = capture(1, OLD, AREA)
    new = capture(2, NEW, AROUND)
    states = resolve([old, new])
    off = frozenset(key for key, state in states.items() if not state.shown)
    index = rules.MosaicIndex((old, new), off)
    assert index.covering(AREA, "visual") == [new]


# --- tiles -------------------------------------------------------------------------------

TILE = (-29.96, 10.04, -29.94, 10.06)


def test_a_tile_inside_a_newer_outline_reads_nothing_under_it():
    partly = capture(1, OLD, (-30.2, 10.0, -29.94, 10.1), outline=False)  # not covered whole
    new = capture(2, NEW, (-30.0, 9.95, -29.9, 10.1))
    plan = rules.MosaicIndex((partly, new)).tile(TILE, "visual")
    assert plan.records == (partly, new)
    assert (plan.cover, plan.hidden) == (1, frozenset({0}))
    # Where the newer image does not hold the whole tile, both are read.
    outside = (-30.01, 10.04, -29.99, 10.06)
    assert rules.MosaicIndex((partly, new)).tile(outside, "visual").hidden == frozenset()


def test_a_tile_within_a_couple_of_metres_of_the_outline_edge_reads_everything():
    old = capture(1, OLD, AROUND, outline=False)
    # The outline's east edge is a metre east of the tile.
    metre = 1.0 / 111_320
    new = capture(2, NEW, (-30.0, 9.95, TILE[2] + metre, 10.1))
    assert rules.MosaicIndex((old, new)).tile(TILE, "visual").hidden == frozenset()
    roomy = capture(3, NEW, (-30.0, 9.95, TILE[2] + 3 * metre, 10.1))
    assert rules.MosaicIndex((old, roomy)).tile(TILE, "visual").hidden == frozenset({0})


#: Degrees of longitude in a metre at 41 N, where the wide images below are.
_EAST_METRE = 1.0 / (111_320 * math.cos(math.radians(41.0)))


def test_a_long_edge_stored_straight_in_degrees_drifts_from_the_pixels_edge():
    """Measured against UTM 49N at 41 N: 3.84 m at the middle of 15 km, 0.15 m of 3 km."""
    wide = capture(1, NEW, (112.0, 41.0, 112.0 + 15_000 * _EAST_METRE, 41.05))
    assert wide.drift == pytest.approx(3.84, abs=0.05)
    small = capture(2, NEW, (112.0, 41.0, 112.0 + 3_000 * _EAST_METRE, 41.05))
    assert small.drift == pytest.approx(0.15, abs=0.01)
    # A slanted edge bows sideways as well: 10 km across over 100 km north was measured
    # 35 m off on the grid's central meridian, and is further off away from it.
    slanted = [[112.0, 41.0], [112.0 + 10_000 * _EAST_METRE, 41.0 + 100_000 / 111_320]]
    assert 35.0 < rules.outline_drift_m([slanted]) < 50.0
    # Straight north-south, only the grid bows it, and more the further the edge is from
    # the grid's central meridian: over 100 km, 2.6 m was measured at 112 E, one degree
    # from it, and 7.7 m at the zone's edge. The answer has to hold anywhere in a zone.
    north_south = [(112.0, 41.0), (112.0, 41.0 + 100_000 / 111_320)]
    assert 7.7 < rules.outline_drift_m([north_south]) < 10.0
    assert rules.outline_drift_m(()) == 0.0


def test_only_long_edges_are_taken_to_lie_off_the_pixels_edge():
    wide = capture(1, NEW, (112.0, 41.0, 112.0 + 15_000 * _EAST_METRE, 41.05))
    edges = rules.drifting_edges(wide.shape)
    # The south and north edges, 3.8 m; the sides run north-south and bow centimetres.
    long = sorted(drift for _a, _b, drift in edges if drift > 1.0)
    assert long == pytest.approx([3.83, 3.84], abs=0.02)
    assert all(drift >= rules.DRIFT_IGNORED_M for _a, _b, drift in edges)
    assert max(drift for _a, _b, drift in edges) == pytest.approx(wide.drift)
    # A kilometre: under two centimetres, east-west; nothing to speak of north-south.
    small = capture(2, NEW, (112.0, 41.0, 112.0 + 1_000 * _EAST_METRE, 41.005))
    assert [round(drift, 3) for _a, _b, drift in rules.drifting_edges(small.shape)] == [
        0.017,
        0.017,
    ]
    # An outline traced from the pixels has a corner every few tens of metres: none.
    step = 50 * _EAST_METRE
    traced = [(112.0 + step * i, 41.0) for i in range(100)]
    assert rules.drifting_edges([traced]) == []


def test_a_wide_outline_needs_more_room_around_a_tile_than_a_small_one():
    metre = 1.0 / 111_320
    tile = (112.05, 41.02, 112.06, 41.03)
    old = capture(1, OLD, (112.0, 40.9, 112.3, 41.1), outline=False)

    def over(room_m: float, width_m: float, west: float = 112.0):
        """An outline whose south edge is ``room_m`` south of the tile."""
        box = (west, tile[1] - room_m * metre, west + width_m * _EAST_METRE, 41.05)
        return capture(2, NEW, box)

    def hidden(cover) -> frozenset[int]:
        return rules.MosaicIndex((old, cover)).tile(tile, "visual").hidden

    # 15 km wide: its south edge may be 3.8 m off, so 3 m is not room enough and 7 m is.
    assert hidden(over(3.0, 15_000)) == frozenset()
    assert hidden(over(7.0, 15_000)) == frozenset({0})
    # 3 km wide: 0.15 m off, and 3 m is plenty.
    assert hidden(over(3.0, 3_000, west=112.04)) == frozenset({0})


def test_a_tile_inside_a_box_or_a_hole_reads_everything():
    old = capture(1, OLD, AROUND)
    box = capture(2, NEW, (-30.0, 9.95, -29.9, 10.1), outline=False)
    assert rules.MosaicIndex((old, box)).tile(TILE, "visual").hidden == frozenset()
    outer = [[-30.0, 9.95], [-29.9, 9.95], [-29.9, 10.1], [-30.0, 10.1], [-30.0, 9.95]]
    hole = [[-29.97, 10.03], [-29.93, 10.03], [-29.93, 10.07], [-29.97, 10.07], [-29.97, 10.03]]
    holed = capture(3, NEW, geometry={"type": "Polygon", "coordinates": [outer, hole]})
    assert rules.MosaicIndex((old, holed)).tile(TILE, "visual").hidden == frozenset()


def _two_parts(first, second) -> dict:
    """An outline of two rectangles, as a MultiPolygon."""

    def ring(box):
        west, south, east, north = box
        return [[west, south], [east, south], [east, north], [west, north], [west, south]]

    return {"type": "MultiPolygon", "coordinates": [[ring(first)], [ring(second)]]}


def test_a_tile_where_two_parts_of_an_outline_overlap_is_inside_it():
    """Rings of two polygons counted together would read their overlap as a hole."""
    old = capture(1, OLD, AROUND, outline=False)
    # TILE lies in the overlap, and wholly inside each part.
    parts = _two_parts((-30.0, 9.95, -29.93, 10.1), (-29.97, 9.96, -29.9, 10.11))
    new = capture(2, NEW, geometry=parts)
    assert new.parts == (1, 1) and len(new.polygons) == 2
    assert rules.MosaicIndex((old, new)).tile(TILE, "visual").hidden == frozenset({0})
    # A hole belongs to its own polygon: a tile in it is still outside.
    outer = [[-30.0, 9.95], [-29.9, 9.95], [-29.9, 10.1], [-30.0, 10.1], [-30.0, 9.95]]
    hole = [[-29.97, 10.03], [-29.93, 10.03], [-29.93, 10.07], [-29.97, 10.07], [-29.97, 10.03]]
    elsewhere = [[-29.8, 9.95], [-29.7, 9.95], [-29.7, 10.1], [-29.8, 10.1], [-29.8, 9.95]]
    holed = capture(
        3, NEW, geometry={"type": "MultiPolygon", "coordinates": [[outer, hole], [elsewhere]]}
    )
    assert holed.parts == (2, 1)
    assert [len(polygon) for polygon in holed.polygons] == [2, 1]
    assert rules.MosaicIndex((old, holed)).tile(TILE, "visual").hidden == frozenset()


def test_the_image_at_a_point_is_not_one_with_a_hole_there():
    """A label's date comes from the image drawn at the middle of the view."""
    old = capture(1, OLD, AROUND)
    outer = [[-30.0, 9.95], [-29.9, 9.95], [-29.9, 10.1], [-30.0, 10.1], [-30.0, 9.95]]
    hole = [[-29.97, 10.03], [-29.93, 10.03], [-29.93, 10.07], [-29.97, 10.07], [-29.97, 10.03]]
    holed = capture(2, NEW, geometry={"type": "Polygon", "coordinates": [outer, hole]})
    index = rules.MosaicIndex((old, holed))
    assert index.at(-29.99, 10.0, "visual") == holed
    # In the hole the newer image has no pixels: the older one shows, and gives the date.
    assert index.at(-29.95, 10.05, "visual") == old
    # Where two parts of an outline overlap, the image is there.
    parts = _two_parts((-30.0, 9.95, -29.93, 10.1), (-29.97, 9.96, -29.9, 10.11))
    index = rules.MosaicIndex((old, capture(3, NEW, geometry=parts)))
    assert index.at(-29.95, 10.05, "visual").capture_id == capture(3, NEW, AREA).capture_id
    # A box counts everywhere in its box: nothing says where its corners are empty.
    box = capture(4, NEW, AREA, outline=False)
    assert rules.MosaicIndex((old, box)).at(-29.999, 10.001, "visual") == box


def test_the_image_at_a_point_is_not_one_that_cannot_be_drawn():
    old = capture(1, OLD, AROUND)
    new = capture(2, NEW, AREA)
    index = rules.MosaicIndex((old, new))
    assert index.at(-29.95, 10.05, "visual") == new
    # What shows where the newer image would be is the image under it.
    assert index.at(-29.95, 10.05, "visual", skip={new.capture_id}) == old
    assert index.at(-29.95, 10.05, "visual", skip={new.capture_id, old.capture_id}) is None


def test_which_way_round_a_ring_is_walked():
    ring = [(-30.0, 10.0), (-29.9, 10.0), (-29.9, 10.1), (-30.0, 10.1), (-30.0, 10.0)]
    assert rules.anticlockwise(ring) and not rules.anticlockwise(ring[::-1])
    # A few metres across, far from the origin: still told apart.
    small = [(112.0, 41.0), (112.00001, 41.0), (112.00001, 41.00001), (112.0, 41.0)]
    assert rules.anticlockwise(small) and not rules.anticlockwise(small[::-1])
    assert not rules.anticlockwise(())


def test_an_image_somebody_turned_on_is_read_even_under_a_newer_outline():
    old = capture(1, OLD, AREA)
    new = capture(2, NEW, AROUND)
    index = rules.MosaicIndex((old, new), chosen=frozenset({old.capture_id}))
    assert index.tile(TILE, "visual") == rules.TilePlan((old, new))


def test_a_shape_holds_a_box_only_if_no_edge_crosses_it():
    # A U: every corner of the box is inside, but the notch runs through its middle.
    u = [
        (0.0, 0.0),
        (3.0, 0.0),
        (3.0, 3.0),
        (2.0, 3.0),
        (2.0, 1.0),
        (1.0, 1.0),
        (1.0, 3.0),
        (0.0, 3.0),
        (0.0, 0.0),
    ]
    assert not rules.shape_contains_box([u], (0.5, 0.5, 2.5, 2.5))
    assert rules.shape_contains_box([u], (0.2, 0.2, 2.8, 0.8))
    # An edge along the box's side is not a crossing.
    assert rules.shape_contains_box([u], (0.0, 0.0, 0.9, 0.9))
    assert not rules.shape_contains_box([], (0.2, 0.2, 0.8, 0.8))


def test_the_tolerance_is_a_quarter_metre_and_its_box_sweeps_along_an_edge():
    x, y = rules.tolerance_at(60.0)
    assert y * 111_320 == pytest.approx(0.25)
    assert x / y == pytest.approx(2.0)  # half as many metres to a degree of longitude
    flat = rules.swept_box((0.0, 0.0), (1.0, 0.0), 0.1, 0.1)
    assert sorted(set(flat)) == [(-0.1, -0.1), (-0.1, 0.1), (1.1, -0.1), (1.1, 0.1)]
    slanted = rules.swept_box((0.0, 0.0), (1.0, 1.0), 0.1, 0.1)
    assert len(set(slanted)) == 6 and slanted[0] == slanted[-1]


# --- two catalogues in one stack ---------------------------------------------------------


def test_a_record_remembers_which_catalogue_listed_it():
    document = {"features": [feature(1, NEW, (-30.0, 10.0, -29.9, 10.1))]}
    (bought,), _next, _total = rules.parse_catalog(document)
    (square,), _next, _total = rules.parse_catalog(document, rules.PLANETSCOPE.key)
    assert (bought.source, bought.starts_off) == ("purchased", False)
    assert (square.source, square.starts_off) == ("planetscope", True)
    assert bought.catalogue is rules.PURCHASED and square.catalogue is rules.PLANETSCOPE
    # A source nobody knows is drawn as the purchased imagery is.
    assert replace(bought, source="another").catalogue is rules.PURCHASED


def test_a_planetscope_image_is_off_until_somebody_chooses():
    """In one stack with the purchased imagery: off by itself, wherever it lies, and on
    once ticked, when it takes its place by date and covers like any other."""
    box = (-30.0, 10.0, -29.9, 10.1)
    bought = capture(1, OLD, box)
    square = capture(2, NEW, box, gsd=3.0, assets=("visual",), source="planetscope")
    states = rules.resolve_stack([bought, square], {}, boxes_cover)
    assert states[square.capture_id] == rules.StackState(False, False, starts_off=True)
    # Off, it covers nothing: the purchased image under it is drawn.
    assert states[bought.capture_id] == rules.StackState(True, False)
    assert states[square.capture_id].by_itself is False and states[bought.capture_id].by_itself
    # Ticked, it is drawn, on top as the newer image. It has no NIR image, so it does
    # not cover an image that has one: that one is still drawn in the NIR layer.
    states = rules.resolve_stack([bought, square], {square.capture_id: True}, boxes_cover)
    assert states[square.capture_id].shown and states[bought.capture_id].shown
    assert rules.stack_order([bought, square])[0] is square
    # Under a visual-only image it does cover, once ticked.
    lone = capture(3, OLD, box, assets=("visual",))
    states = rules.resolve_stack([lone, square], {square.capture_id: True}, boxes_cover)
    assert states[lone.capture_id] == rules.StackState(False, True)
