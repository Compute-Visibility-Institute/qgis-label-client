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

A cover counts only where it is sure to have pixels. A long edge of a stored outline is
straight in degrees while the pixels' own edge is straight on the image's grid, so the
two may lie metres apart in the middle (:func:`~.core.imagerysource.edge_drift_m`): 4 m
along an edge 15 km wide at 41°N. A band that wide along each such edge is taken off the
cover first, as :meth:`~.core.imagerysource.MosaicIndex.tile` leaves the same room around
a tile. An outline traced from the pixels has no long edges and loses nothing.

No band is taken off along an edge where the bow cannot matter: where another outline in
the question has the very same edge, corner for corner. The same two corners on the same
grid are joined by the same line of pixels. So two tiles of one delivery, one on either
side of the edge they share, leave nothing open along it; and an image retaken over the
same area, outline for outline, is covered by the newer one. Only a pixel outline's edge
counts for this: the side of a box is not where its pixels end. And two covers on the
same side of an edge -- two retakes with one outline, both drawn -- do not count for each
other: both end at that one line of pixels, wherever it runs, and an image with another
outline under them may reach past it. One outline may have an edge from both sides
itself, where two of its parts meet: that edge is closed, for it and for any other cover.
An outline stored with a ring that crosses itself has no side to go by: its long edges
close nothing for another cover, and no cover closes them. Only the image's own outline
does, where it has the very same edge.

HOW

First exactly: the image minus the union of the covers. Nothing left means covered. A
part of what is left wide enough to hold the tolerance's box anywhere is a visible gap.
What remains are slivers, and the box swept along the nearby edges of the covers either
takes them all in or not. Both steps are GEOS's; only the swept boxes are built here.

GEOS can fail on a broken outline, and a failed difference comes back as a null
geometry, which would read as "nothing left". So the inputs are repaired first, every
result is checked for null, and any doubt means "not covered": showing an image only
costs what it always did. An outline is repaired part by part and the parts then merged:
repaired as one, two parts that overlap would have their overlap turned into a hole.

Answers are kept per image and per set of covers, so turning one image on or off asks
again only about the images it changes. One :class:`CoverCheck` serves one catalog.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from itertools import pairwise

from qgis.core import Qgis, QgsGeometry, QgsPointXY, QgsRectangle

from .core import imagerysource as rules
from .core.imagerysource import CaptureRecord
from .log import log_warning

#: Most swept boxes one question may build. Far beyond real outlines; past it, the image
#: counts as not covered.
SWEEP_LIMIT = 20_000


def _parts(geometry: QgsGeometry) -> list[QgsGeometry]:
    return geometry.asGeometryCollection() if geometry.isMultipart() else [geometry]


def _crosses_itself(geometry: QgsGeometry | None) -> bool:
    """Whether a part of the geometry is not valid as stored, and so has to be mended."""
    if geometry is None or geometry.isNull() or geometry.isEmpty():
        return False
    return any(not part.isGeosValid() for part in _parts(geometry))


def _polygonal(geometry: QgsGeometry | None) -> QgsGeometry | None:
    """A valid polygonal geometry, repaired if need be, or ``None``.

    Each part is repaired by itself and the parts are then merged, so parts that overlap
    become their union. A part that cannot be repaired leaves no geometry at all: an
    outline missing a part would claim less than the image has.
    """
    if geometry is None or geometry.isNull() or geometry.isEmpty():
        return None
    pieces: list[QgsGeometry] = []
    for part in _parts(geometry):
        if not part.isGeosValid():
            part = part.makeValid()
            if part.isNull() or part.isEmpty():
                return None
        if part.type() == Qgis.GeometryType.Polygon:
            pieces.append(part)
            continue
        # Repair can leave the lines and points a degenerate ring collapsed to.
        kept = [
            piece
            for piece in part.asGeometryCollection()
            if piece.type() == Qgis.GeometryType.Polygon and not piece.isEmpty()
        ]
        if not kept:
            return None
        pieces.extend(kept)
    if not pieces:
        return None
    merged = pieces[0] if len(pieces) == 1 else QgsGeometry.unaryUnion(pieces)
    return merged if not merged.isNull() and not merged.isEmpty() else None


def _rings(geometry: QgsGeometry) -> tuple[tuple[tuple[float, float], ...], ...]:
    """Every ring of a polygonal geometry, as the pure rules read them."""
    polygons = geometry.asMultiPolygon() if geometry.isMultipart() else [geometry.asPolygon()]
    return tuple(
        tuple((point.x(), point.y()) for point in ring) for polygon in polygons for ring in polygon
    )


def _ring(points: Sequence[tuple[float, float]]) -> QgsGeometry:
    return QgsGeometry.fromPolygonXY([[QgsPointXY(x, y) for x, y in points]])


#: An edge, whichever way round its ring walks it: its two corners to about a centimetre.
EdgeKey = tuple[tuple[float, float], tuple[float, float]]

#: A cover's long edge: its two corners as stored, how far it may lie from the pixels' own
#: edge, and the sides of it the image is on: whether on the left, read from its key's
#: first corner to the second. Both, where two parts of the outline meet along the edge;
#: none, where the outline as stored does not say (:func:`_crosses_itself`).
LongEdge = tuple[tuple[float, float], tuple[float, float], float, frozenset[bool]]


def _corner(point: tuple[float, float]) -> tuple[float, float]:
    return round(point[0], 7), round(point[1], 7)


def _edge_key(a: tuple[float, float], b: tuple[float, float]) -> EdgeKey:
    first, second = sorted((_corner(a), _corner(b)))
    return first, second


class CoverCheck:
    """``covered(image, covers)`` for :func:`~.core.imagerysource.resolve_stack`."""

    def __init__(self, sweep_limit: int = SWEEP_LIMIT) -> None:
        self._sweep_limit = sweep_limit
        self._outlines: dict[str, QgsGeometry | None] = {}
        #: The covers stored with a ring that crosses itself: mended to be worked with,
        #: but which way round such a ring is walked says nothing of its edges' sides.
        self._mended: set[str] = set()
        #: Each cover's long edges, with how far each may lie from the pixels' own.
        self._long: dict[str, dict[EdgeKey, LongEdge]] = {}
        #: Where a cover is sure to have pixels, and that area's rings: by cover and by
        #: which of its long edges have their band taken off.
        self._sure: dict[tuple[str, frozenset], tuple[QgsGeometry | None, tuple] | None] = {}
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
                stored = QgsGeometry.fromWkt(record.footprint_wkt)
                if _crosses_itself(stored):
                    self._mended.add(record.capture_id)
                geometry = _polygonal(stored)
            self._outlines[record.capture_id] = geometry
        return self._outlines[record.capture_id]

    def _long_edges(self, record: CaptureRecord) -> dict[EdgeKey, LongEdge]:
        if record.capture_id not in self._long:
            self._outline(record)
            # A ring that crosses itself is walked one way round one lobe and the other
            # way round the next: no one answer for the ring gives its edges' sides.
            sided = record.capture_id not in self._mended
            found: dict[EdgeKey, LongEdge] = {}
            for polygon in record.polygons:
                for position, ring in enumerate(polygon):
                    # The image is on the left of its outer ring walked anticlockwise,
                    # and of a hole walked clockwise.
                    left = rules.anticlockwise(ring) == (position == 0)
                    for a, b, drift in rules.drifting_edges((ring,)):
                        key = _edge_key(a, b)
                        sides = (
                            frozenset({left == (key[0] == _corner(a))}) if sided else frozenset()
                        )
                        before = found.get(key)
                        if before is not None:
                            # Two parts of the outline have this edge: from either
                            # side, where they meet along it.
                            sides |= before[3]
                            drift = max(drift, before[2])
                        found[key] = (a, b, drift, sides)
            self._long[record.capture_id] = found
        return self._long[record.capture_id]

    def _pixels(
        self, record: CaptureRecord, banded: frozenset
    ) -> tuple[QgsGeometry | None, tuple] | None:
        """Where a cover is sure to have pixels, with that area's rings.

        Its outline, less a band along each of its long edges in ``banded``, as wide as
        that edge may lie from the pixels' own (:func:`~.core.imagerysource.drifting_edges`).
        ``(None, ())`` for a cover too narrow to be sure of anywhere; ``None`` when its
        outline cannot be worked with at all, which leaves the whole question in doubt.
        """
        key = (record.capture_id, banded)
        if key not in self._sure:
            self._sure[key] = self._sure_pixels(record, banded)
        return self._sure[key]

    def _sure_pixels(
        self, record: CaptureRecord, banded: frozenset
    ) -> tuple[QgsGeometry | None, tuple] | None:
        outline = self._outline(record)
        if outline is None:
            return None
        if not banded:
            return outline, record.shape
        if len(banded) > self._sweep_limit:
            return None
        edges = self._long_edges(record)
        bands = []
        for edge in banded:
            a, b, drift, _sides = edges[edge]
            x, y = rules.tolerance_at((a[1] + b[1]) / 2, drift)
            bands.append(_ring(rules.swept_box(a, b, x, y)))
        band = QgsGeometry.unaryUnion(bands)
        if band.isNull():
            return None
        sure = outline.difference(band)
        if sure.isNull():
            return None
        if sure.isEmpty():
            return None, ()
        sure = _polygonal(sure)
        return (sure, _rings(sure)) if sure is not None else None

    def _sure_of(
        self, image: CaptureRecord, covers: Sequence[CaptureRecord]
    ) -> list[tuple[QgsGeometry | None, tuple] | None]:
        """Where each cover is sure to have pixels, in this question.

        No band is taken off along a long edge that the image's own outline has too,
        corner for corner, or that a cover has from the other side: the same corners on
        the same grid are joined by the same line of pixels, so nothing opens along it.
        That cover may be another one, or this one itself, where two of its parts meet
        along the edge. A cover on the same side of the edge closes nothing: it ends at
        that line too.
        """
        long_edges = [self._long_edges(cover) for cover in covers]
        if not any(long_edges):
            return [self._pixels(cover, frozenset()) for cover in covers]
        sides = {
            (edge, side)
            for edges in long_edges
            for edge, found in edges.items()
            for side in found[3]
        }
        own: set[EdgeKey] = set()
        if image.outline:
            own = {_edge_key(a, b) for ring in image.shape for a, b in pairwise(ring)}
        return [
            self._pixels(
                cover,
                frozenset(
                    edge
                    for edge, found in edges.items()
                    if edge not in own and not any((edge, not side) in sides for side in found[3])
                ),
            )
            for cover, edges in zip(covers, long_edges, strict=True)
        ]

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
        found = self._sure_of(image, covers)
        if footprint is None or any(pixels is None for pixels in found):
            return False
        sure = [pixels for pixels in found if pixels is not None and pixels[0] is not None]
        if not sure:
            return False
        union = QgsGeometry.unaryUnion([pixels[0] for pixels in sure])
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
            (pixels[1] for pixels in sure),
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
