"""Whether the images over an image hide all of it: the geometry, done by GEOS.

The rule is the web viewer's (labeling-platform#104), and the pure half of it -- who is
over whom, which images may cover, what somebody chose -- is
:func:`~.core.imagerysource.resolve_stack`. This module answers the one geometric question
that function asks, with the GEOS that QGIS ships, through ``QgsGeometry``:

    Is every point of the image within :data:`~.core.imagerysource.COVER_TOLERANCE_M`,
    east-west and north-south, of the pixel outline of an image over it?

THE IMAGE AND ITS COVERS

The image is its pixel outline when it has one, else its bounding box: a box holds every
pixel the image has, so it can be covered, though it never covers. The covers are always
pixel outlines.

HOW

First exactly: the image minus the union of the covers. Nothing left means covered. A
part of what is left wide enough to hold the tolerance's box anywhere is a visible gap.
What remains are slivers, and the box swept along the nearby edges of the covers either
takes them all in or not. Both steps are GEOS's; only the swept boxes are built here.

GEOS can fail on a broken outline, and a failed difference comes back as a null
geometry, which would read as "nothing left". So the inputs are repaired first, every
result is checked for null, and any doubt means "not covered": showing an image only
costs what it always did.

Answers are kept per image and per set of covers, so turning one image on or off asks
again only about the images it changes. One :class:`CoverCheck` serves one catalog.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from qgis.core import Qgis, QgsGeometry, QgsPointXY, QgsRectangle

from .core import imagerysource as rules
from .core.imagerysource import CaptureRecord
from .log import log_warning

#: Most swept boxes one question may build. Far beyond real outlines; past it, the image
#: counts as not covered.
SWEEP_LIMIT = 20_000


def _polygonal(geometry: QgsGeometry | None) -> QgsGeometry | None:
    """A valid polygonal geometry, repaired if need be, or ``None``."""
    if geometry is None or geometry.isNull() or geometry.isEmpty():
        return None
    if not geometry.isGeosValid():
        geometry = geometry.makeValid()
        if geometry.isNull() or geometry.isEmpty():
            return None
    if geometry.type() != Qgis.GeometryType.Polygon:
        parts = [
            part
            for part in geometry.asGeometryCollection()
            if part.type() == Qgis.GeometryType.Polygon and not part.isEmpty()
        ]
        if not parts:
            return None
        geometry = QgsGeometry.collectGeometry(parts)
    return geometry if not geometry.isNull() and not geometry.isEmpty() else None


def _ring(points: Sequence[tuple[float, float]]) -> QgsGeometry:
    return QgsGeometry.fromPolygonXY([[QgsPointXY(x, y) for x, y in points]])


class CoverCheck:
    """``covered(image, covers)`` for :func:`~.core.imagerysource.resolve_stack`."""

    def __init__(self, sweep_limit: int = SWEEP_LIMIT) -> None:
        self._sweep_limit = sweep_limit
        self._outlines: dict[str, QgsGeometry | None] = {}
        self._answers: dict[tuple[str, ...], bool] = {}
        self._warned = False

    def __call__(self, image: CaptureRecord, covers: Sequence[CaptureRecord]) -> bool:
        key = (image.capture_id, *sorted(cover.capture_id for cover in covers))
        answer = self._answers.get(key)
        if answer is None:
            try:
                answer = self._covered(image, covers)
            except Exception as exc:  # noqa: BLE001 - an image in doubt is simply shown
                if not self._warned:
                    self._warned = True
                    log_warning(f"Could not work out which images are covered: {exc}")
                answer = False
            self._answers[key] = answer
        return answer

    def _outline(self, record: CaptureRecord) -> QgsGeometry | None:
        if record.capture_id not in self._outlines:
            geometry = None
            if record.outline and record.footprint_wkt:
                geometry = _polygonal(QgsGeometry.fromWkt(record.footprint_wkt))
            self._outlines[record.capture_id] = geometry
        return self._outlines[record.capture_id]

    def _footprint(self, record: CaptureRecord) -> QgsGeometry | None:
        """Everywhere the image may have pixels: its outline, else its box."""
        if record.outline:
            return self._outline(record)
        if record.bounds is None:
            return None
        west, south, east, north = record.bounds
        if not (west < east and south < north):
            return None
        return QgsGeometry.fromRect(QgsRectangle(west, south, east, north))

    def _covered(self, image: CaptureRecord, covers: Sequence[CaptureRecord]) -> bool:
        footprint = self._footprint(image)
        outlines = [self._outline(cover) for cover in covers]
        if footprint is None or not outlines or any(outline is None for outline in outlines):
            return False
        union = QgsGeometry.unaryUnion(outlines)
        if union.isNull():
            return False
        gap = footprint.difference(union)
        if gap.isNull():
            return False
        if gap.isEmpty():
            return True

        south, north = image.bounds[1], image.bounds[3]  # type: ignore[index]
        x, y = rules.tolerance_at((south + north) / 2)
        # A point at least this far inside what is left has the tolerance's box around it
        # outside every cover: a visible gap.
        reach = math.hypot(x, y) * 1.001
        inner = gap.buffer(-reach, 2)
        if not inner.isNull() and not inner.isEmpty():
            return False

        box = gap.boundingBox()
        edges = rules.edges_near(
            (cover.shape for cover in covers),
            (box.xMinimum(), box.yMinimum(), box.xMaximum(), box.yMaximum()),
            x,
            y,
        )
        if not edges or len(edges) > self._sweep_limit:
            return False
        band = QgsGeometry.unaryUnion([_ring(rules.swept_box(a, b, x, y)) for a, b in edges])
        if band.isNull():
            return False
        rest = gap.difference(band)
        return not rest.isNull() and rest.isEmpty()
