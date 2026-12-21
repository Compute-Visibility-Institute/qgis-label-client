"""Which images the combined layer draws when newer images cover older ones: the pure rules.

The geometry is GEOS's and is tested against a real QGIS in ``test_imagerycover_geos.py``.
Here every image is a rectangle, for which :func:`cover_helpers.boxes_cover` is exact, so
these tests are about who may cover whom, in which order, and what somebody chose.
"""

from __future__ import annotations

import pytest
from cover_helpers import MID, NEW, OLD, boxes_cover, capture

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


def test_a_tile_inside_a_box_or_a_hole_reads_everything():
    old = capture(1, OLD, AROUND)
    box = capture(2, NEW, (-30.0, 9.95, -29.9, 10.1), outline=False)
    assert rules.MosaicIndex((old, box)).tile(TILE, "visual").hidden == frozenset()
    outer = [[-30.0, 9.95], [-29.9, 9.95], [-29.9, 10.1], [-30.0, 10.1], [-30.0, 9.95]]
    hole = [[-29.97, 10.03], [-29.93, 10.03], [-29.93, 10.07], [-29.97, 10.07], [-29.97, 10.03]]
    holed = capture(3, NEW, geometry={"type": "Polygon", "coordinates": [outer, hole]})
    assert rules.MosaicIndex((old, holed)).tile(TILE, "visual").hidden == frozenset()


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
