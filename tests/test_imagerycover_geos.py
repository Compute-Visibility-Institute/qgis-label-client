"""Whether newer outlines cover an image, worked out by GEOS through ``QgsGeometry``.

These need a real QGIS: the stubs have no geometry, and must not grow one. Run inside the
QGIS Python environment, where the stubs stand aside, e.g. on macOS::

    PYTHONPATH=<a directory holding pytest> \
        PROJ_DATA=/Applications/QGIS.app/Contents/Resources/qgis/proj \
        /Applications/QGIS.app/Contents/MacOS/python -m pytest tests/test_imagerycover_geos.py

Elsewhere they are skipped. The same cases on rectangles, without GEOS, are in
``test_imagery_cover_rules.py``. The tolerance cases mirror the web viewer's
(labeling-platform#104): each covering outline reaches a quarter metre, so a seam between
two of them is closed up to half a metre. Their images are a kilometre or two across, too
small for a stored edge to lie off the pixels' own; the wide ones further down are not.
"""

from __future__ import annotations

import math
from dataclasses import replace

import pytest
import qgis.core
from cover_helpers import MID, NEW, OLD, capture, rectangle
from qgis_stubs import StubMeta

from qgis_label_client.core import imagerysource as rules
from qgis_label_client.imagerycover import CoverCheck

pytestmark = pytest.mark.skipif(
    isinstance(qgis.core.QgsGeometry, StubMeta), reason="needs QGIS's own geometry (GEOS)"
)

#: A metre in degrees of latitude; these images are near enough the equator for longitude.
METRE = 1.0 / 111_320
AREA = (-30.0, 0.0, -29.9, 0.1)
#: A small image and the two halves of what covers it, all under 3 km a side.
SMALL = (-30.0, 0.0, -29.99, 0.01)
SEAM = -29.995


def covered(image, *covers) -> bool:
    return CoverCheck()(image, covers)


def test_an_image_wholly_inside_a_newer_outline_is_covered():
    assert covered(capture(1, OLD, AREA), capture(2, NEW, (-30.05, -0.05, -29.85, 0.15)))
    # Exactly the same footprint is covered too.
    assert covered(capture(1, OLD, AREA), capture(2, NEW, AREA))


def test_an_image_partly_outside_is_not():
    assert not covered(capture(1, OLD, AREA), capture(2, NEW, (-29.95, -0.05, -29.85, 0.15)))


def test_two_outlines_together_cover_what_neither_covers_alone():
    image = capture(1, OLD, AREA)
    west = capture(2, NEW, (-30.05, -0.05, -29.95, 0.15))
    east = capture(3, MID, (-29.95, -0.05, -29.85, 0.15))
    assert covered(image, west, east)
    assert not covered(image, west)
    assert not covered(image, east)


def test_a_seam_is_closed_up_to_half_a_metre_and_wider_is_a_gap():
    """Each outline reaches a quarter metre: no point of a closed seam is further from one."""
    image = capture(1, OLD, SMALL)

    def halves(gap_m: float):
        west = capture(2, NEW, (-30.005, -0.005, SEAM, 0.015))
        east = capture(3, NEW, (SEAM + gap_m * METRE, -0.005, -29.985, 0.015))
        return west, east

    assert covered(image, *halves(0.2))  # every point within 0.2 m of an outline
    assert covered(image, *halves(0.45))  # the middle of the seam is 0.225 m from each
    assert not covered(image, *halves(0.6))  # its middle is 0.3 m from both


def test_a_slanted_seam_within_the_tolerance_is_rounding_too():
    image = capture(1, OLD, SMALL)
    big = (-30.005, -0.005, -29.985, 0.015)
    # The two covers meet along a diagonal; the second stops a little short of it.
    shift = 0.1 * METRE
    lower = [[big[0], big[1]], [big[2], big[1]], [big[0], big[3]], [big[0], big[1]]]
    upper = [
        [big[2] + shift, big[1] + shift],
        [big[2] + shift, big[3] + shift],
        [big[0] + shift, big[3] + shift],
        [big[2] + shift, big[1] + shift],
    ]
    first = capture(2, NEW, geometry={"type": "Polygon", "coordinates": [lower]})
    second = capture(3, NEW, geometry={"type": "Polygon", "coordinates": [upper]})
    assert covered(image, first, second)
    wide = 2 * METRE
    apart = [[x + wide, y + wide] for x, y in upper]
    third = capture(4, NEW, geometry={"type": "Polygon", "coordinates": [apart]})
    assert not covered(image, first, third)


def test_a_box_is_covered_as_a_box():
    """A lone GeoTIFF's footprint is its bounding box: every pixel it may have."""
    diamond = [[-29.95, 0.0], [-29.9, 0.05], [-29.95, 0.1], [-30.0, 0.05], [-29.95, 0.0]]
    as_box = capture(1, OLD, geometry={"type": "Polygon", "coordinates": [diamond]}, outline=False)
    as_outline = capture(2, OLD, geometry={"type": "Polygon", "coordinates": [diamond]})
    # A cover holding the diamond but not its corners' box.
    octagon = capture(
        3,
        NEW,
        geometry={
            "type": "Polygon",
            "coordinates": [
                [
                    [-29.97, -0.01],
                    [-29.93, -0.01],
                    [-29.89, 0.03],
                    [-29.89, 0.07],
                    [-29.93, 0.11],
                    [-29.97, 0.11],
                    [-30.01, 0.07],
                    [-30.01, 0.03],
                    [-29.97, -0.01],
                ]
            ],
        },
    )
    assert covered(as_outline, octagon)
    assert not covered(as_box, octagon)


def test_a_hole_in_the_cover_is_a_gap():
    outer = rectangle((-30.05, -0.05, -29.85, 0.15))
    hole = rectangle((-29.96, 0.04, -29.94, 0.06))
    holed = capture(2, NEW, geometry={"type": "Polygon", "coordinates": [outer, hole[::-1]]})
    assert not covered(capture(1, OLD, AREA), holed)


def test_a_self_crossing_outline_is_mended_and_covers_only_what_it_holds():
    """A bow-tie is mended into its two triangles, which meet at a point in the middle."""
    bowtie = [[-30.05, -0.05], [-29.85, 0.15], [-29.85, -0.05], [-30.05, 0.15], [-30.05, -0.05]]
    broken = capture(2, NEW, geometry={"type": "Polygon", "coordinates": [bowtie]})
    # Across the middle, above and below where the triangles meet, nothing covers.
    assert not covered(capture(1, OLD, AREA), broken)
    # Wholly inside the western triangle.
    assert covered(capture(3, OLD, (-30.04, 0.02, -30.01, 0.08)), broken)


def test_a_failed_geos_answer_never_counts_as_covered(monkeypatch):
    """GEOS answers a failure with a null geometry, and a null geometry reads as empty."""
    image = capture(1, OLD, AREA)
    cover = capture(2, NEW, (-30.05, -0.05, -29.85, 0.15))
    assert covered(image, cover)
    # A cover whose outline cannot be read at all.
    assert not covered(image, replace(cover, footprint_wkt="MULTIPOLYGON (((-30.05"))
    # A difference that fails.
    geometry = qgis.core.QgsGeometry
    assert geometry().isNull() and geometry().isEmpty()
    monkeypatch.setattr(geometry, "difference", lambda _self, _other: geometry())
    assert not covered(image, cover)


def test_answers_are_kept_per_image_and_covers():
    check = CoverCheck()
    image = capture(1, OLD, AREA)
    west = capture(2, NEW, (-30.05, -0.05, -29.95, 0.15))
    east = capture(3, MID, (-29.95, -0.05, -29.85, 0.15))
    assert check(image, (west, east)) and not check(image, (west,))
    assert set(check._answers) == {
        (image.capture_id, *sorted((west.capture_id, east.capture_id))),
        (image.capture_id, west.capture_id),
    }


def test_the_rule_and_geos_agree_through_resolve_stack():
    image = capture(1, OLD, AREA)
    west = capture(2, NEW, (-30.05, -0.05, -29.95, 0.15))
    east = capture(3, MID, (-29.95, -0.05, -29.85, 0.15))
    states = rules.resolve_stack([image, west, east], {}, CoverCheck())
    assert states[image.capture_id] == rules.StackState(shown=False, covered=True)


# --- wide outlines: a stored edge may lie metres from the pixels' own ----------------------

#: Degrees of longitude in a metre at 41 N, where the wide images are.
EAST_METRE = 1.0 / (111_320 * math.cos(math.radians(41.0)))
#: 15 km east-west: its south and north edges may lie 3.8 m from the pixels' own.
WIDE = (112.0, 41.0, 112.0 + 15_000 * EAST_METRE, 41.05)


def _inside_wide(south_m: float, west_m: float = 2_000.0):
    """A kilometre-wide image in WIDE, its south edge ``south_m`` north of WIDE's and its
    west edge ``west_m`` east of WIDE's."""
    west = WIDE[0] + west_m * EAST_METRE
    south = WIDE[1] + south_m * METRE
    return capture(1, OLD, (west, south, west + 1_000 * EAST_METRE, 41.04))


def test_a_wide_cover_counts_only_where_its_pixels_are_sure_to_be():
    wide = capture(2, NEW, WIDE)
    assert wide.drift == pytest.approx(3.84, abs=0.05)
    # A metre inside the stored south edge may be 2.8 m outside the pixels' own.
    assert not covered(_inside_wide(1.0), wide)
    assert not covered(_inside_wide(3.0), wide)
    assert covered(_inside_wide(5.0), wide)
    # The west edge runs north-south and barely bows: a metre inside it is inside.
    assert covered(_inside_wide(5.0, west_m=1.0), wide)
    # A box under it is held to the same.
    box = replace(_inside_wide(1.0), outline=False)
    assert not covered(box, wide)


def test_an_image_retaken_over_the_same_area_is_covered_outline_for_outline():
    """The same corners on the same grid are joined by the same line of pixels."""
    assert covered(capture(1, OLD, WIDE), capture(2, NEW, WIDE))
    # Not a box with the same sides: its side is not where its pixels end.
    assert not covered(capture(1, OLD, WIDE, outline=False), capture(2, NEW, WIDE))
    # Nor an outline whose south edge only lies along the cover's: other corners, another bow.
    shorter = (WIDE[0], WIDE[1], WIDE[0] + 14_000 * EAST_METRE, WIDE[3])
    assert not covered(capture(1, OLD, shorter), capture(2, NEW, WIDE))


def test_two_wide_tiles_of_one_delivery_leave_nothing_open_along_the_edge_they_share():
    middle = 41.025
    south = capture(2, NEW, (WIDE[0], WIDE[1], WIDE[2], middle))
    north = capture(3, NEW, (WIDE[0], middle, WIDE[2], WIDE[3]))
    across = capture(
        1, OLD, (112.05, middle - 100 * METRE, 112.05 + 1_000 * EAST_METRE, middle + 100 * METRE)
    )
    assert covered(across, south, north)
    # Two outlines that merely meet there, with other corners, may leave a strip open.
    longer = capture(3, NEW, (WIDE[0] - 1_000 * EAST_METRE, middle, WIDE[2], WIDE[3]))
    assert not covered(across, south, longer)


def test_two_covers_on_the_same_side_of_an_edge_do_not_close_it_for_each_other():
    """Two retakes with one outline end at the same line of pixels, wherever it runs:
    drawing the older one as well makes that line no surer for an image under both."""
    newer, older = capture(2, NEW, WIDE), capture(3, MID, WIDE)
    assert not covered(_inside_wide(1.0), newer)
    assert not covered(_inside_wide(1.0), newer, older)
    assert covered(_inside_wide(5.0), newer, older)


def test_two_parts_of_one_outline_leave_nothing_open_along_the_edge_they_share():
    """One delivery stored as one outline of two tiles has that edge from both sides."""
    middle = 41.025
    south = rectangle((WIDE[0], WIDE[1], WIDE[2], middle))
    north = rectangle((WIDE[0], middle, WIDE[2], WIDE[3]))
    both = capture(2, NEW, geometry={"type": "MultiPolygon", "coordinates": [[south], [north]]})
    across = capture(
        1, OLD, (112.05, middle - 100 * METRE, 112.05 + 1_000 * EAST_METRE, middle + 100 * METRE)
    )
    assert covered(across, both)
    # A retake of one of the tiles, drawn as well, opens nothing along it either: the
    # outline's other tile is on the other side of the edge from the retake.
    retake = capture(3, MID, (WIDE[0], middle, WIDE[2], WIDE[3]))
    assert covered(across, both, retake)
    assert covered(across, retake, both)


def test_an_outline_stored_crossing_itself_closes_no_edge_for_another():
    """Which way round a bow-tie is walked gives no side for its edges: one lobe is
    walked each way."""
    west, south, east = WIDE[0], WIDE[1], WIDE[2]
    # Its south edge is WIDE's, with the image north of it; the larger lobe, further
    # north, is walked the other way round.
    bowtie = [
        [west, south],
        [east, south],
        [west - 0.05, 41.2],
        [east + 0.05, 41.2],
        [west, south],
    ]
    crossed = capture(2, NEW, geometry={"type": "Polygon", "coordinates": [bowtie]})
    retake = capture(3, MID, WIDE)
    # Both end at that one line of pixels: a metre inside the stored edge is not sure.
    assert not covered(_inside_wide(1.0), retake)
    assert not covered(_inside_wide(1.0), crossed, retake)
    assert not covered(_inside_wide(1.0), retake, crossed)
    assert covered(_inside_wide(5.0), crossed, retake)


def test_an_outline_that_fills_a_hole_closes_the_edge_they_share():
    """The hole's edge has the two images on either side of it, as two tiles' has."""
    hole = (112.01, 41.01, 112.01 + 15_000 * EAST_METRE, 41.04)
    around = (112.0, 41.0, hole[2] + 0.01, 41.05)
    holed = capture(
        2,
        NEW,
        geometry={"type": "Polygon", "coordinates": [rectangle(around), rectangle(hole)]},
    )
    across = capture(
        1, OLD, (112.05, hole[1] - 100 * METRE, 112.05 + 1_000 * EAST_METRE, hole[1] + 100 * METRE)
    )
    assert not covered(across, holed)
    assert covered(across, holed, capture(3, NEW, hole))
    # The hole walked the other way round is the same hole.
    turned = capture(
        4,
        NEW,
        geometry={"type": "Polygon", "coordinates": [rectangle(around), rectangle(hole)[::-1]]},
    )
    assert covered(across, turned, capture(3, NEW, hole))


def test_parts_of_an_outline_that_overlap_cover_what_lies_across_the_overlap():
    """Mended as one geometry, the overlap of two parts would turn into a hole."""
    west = rectangle((-30.005, -0.005, -29.994, 0.015))
    east = rectangle((-29.996, -0.004, -29.985, 0.016))
    both = capture(2, NEW, geometry={"type": "MultiPolygon", "coordinates": [[west], [east]]})
    assert covered(capture(1, OLD, SMALL), both)
    # What neither part holds is still not covered.
    assert not covered(capture(3, OLD, (-30.0, 0.0, -29.98, 0.01)), both)
