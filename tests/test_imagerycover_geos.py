"""Whether newer outlines cover an image, worked out by GEOS through ``QgsGeometry``.

These need a real QGIS: the stubs have no geometry, and must not grow one. Run inside the
QGIS Python environment, where the stubs stand aside, e.g. on macOS::

    PYTHONPATH=<a directory holding pytest> /Applications/QGIS.app/Contents/MacOS/python \
        -m pytest tests/test_imagerycover_geos.py

Elsewhere they are skipped. The same cases on rectangles, without GEOS, are in
``test_imagery_cover_rules.py``. The tolerance cases mirror the web viewer's
(labeling-platform#104): a gap up to a quarter metre between covering outlines is rounding.
"""

from __future__ import annotations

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


def test_a_seam_up_to_a_quarter_metre_is_rounding_and_wider_is_a_gap():
    image = capture(1, OLD, AREA)

    def halves(gap_m: float):
        seam = -29.95
        west = capture(2, NEW, (-30.05, -0.05, seam, 0.15))
        east = capture(3, NEW, (seam + gap_m * METRE, -0.05, -29.85, 0.15))
        return west, east

    assert covered(image, *halves(0.2))  # every point within 0.2 m of an outline
    assert covered(image, *halves(0.45))  # the middle of the seam is 0.225 m from each
    assert not covered(image, *halves(0.6))  # its middle is 0.3 m from both


def test_a_slanted_seam_within_the_tolerance_is_rounding_too():
    image = capture(1, OLD, AREA)
    big = (-30.05, -0.05, -29.85, 0.15)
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
