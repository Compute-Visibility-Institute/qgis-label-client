"""Made-up captures for the tests of which images cover which.

Rectangles in the open Atlantic, a tenth of a degree or so wide, read through the real
catalog parser so their outline flag, shape and footprint are exactly what the plugin
would make of the platform's answer. No imagery, no network.
"""

from __future__ import annotations

import math
import uuid
from itertools import pairwise

from qgis_label_client.core import imagerysource as rules

OLD = "2025-01-01T00:00:00+00:00"
MID = "2025-06-01T00:00:00+00:00"
NEW = "2026-01-01T00:00:00+00:00"


def capture_id(number: int) -> str:
    return str(uuid.UUID(int=number))


def rectangle(box) -> list[list[float]]:
    west, south, east, north = box
    return [[west, south], [east, south], [east, north], [west, north], [west, south]]


def feature(
    number: int,
    when: str,
    box=None,
    *,
    geometry: dict | None = None,
    outline: bool = True,
    gsd: float | None = 0.5,
    assets=("visual", "nir"),
) -> dict:
    """A catalog entry as the API sends it: ``box`` (west, south, east, north) or a
    GeoJSON ``geometry``.

    ``outline`` is what the platform marks: ``True`` for a pixel outline, ``False`` for a
    lone GeoTIFF's georeferenced box.
    """
    if geometry is None:
        geometry = {"type": "Polygon", "coordinates": [rectangle(box)]}
    return {
        "geometry": geometry,
        "properties": {
            "capture_id": capture_id(number),
            "stac_id": f"scene-{number}",
            "datetime": when,
            "properties": {"gsd": gsd, rules.OUTLINE_FLAG: outline},
            "assets": {asset: {"href": f"gs://bucket/{asset}.tif"} for asset in assets},
        },
    }


def capture(
    number: int, when: str, box=None, *, source: str = rules.PURCHASED.key, **kwargs
) -> rules.CaptureRecord:
    """:func:`feature`, as the plugin reads it from the catalogue ``source``."""
    (record,), _next, _total = rules.parse_catalog(
        {"features": [feature(number, when, box, **kwargs)]}, source
    )
    return record


def boxes_cover(image: rules.CaptureRecord, covers) -> bool:
    """``covered`` for images that are all axis-aligned rectangles, exactly.

    The rule tests need a geometric answer without QGIS. For rectangles the tolerance's
    box swept around a cover is the cover grown by it, and the edges of the grown covers
    cut the image into cells each wholly inside or outside each cover.
    """
    west, south, east, north = image.bounds
    x, y = rules.tolerance_at((south + north) / 2)
    grown = [(w - x, s - y, e + x, n + y) for w, s, e, n in (cover.bounds for cover in covers)]
    xs = sorted({west, east, *(v for g in grown for v in (g[0], g[2]) if west < v < east)})
    ys = sorted({south, north, *(v for g in grown for v in (g[1], g[3]) if south < v < north)})
    for x0, x1 in pairwise(xs):
        for y0, y1 in pairwise(ys):
            mx, my = (x0 + x1) / 2, (y0 + y1) / 2
            if not any(g[0] <= mx <= g[2] and g[1] <= my <= g[3] for g in grown):
                return False
    return True


def tile_at(lon: float, lat: float, z: int = 16) -> tuple[int, int, int]:
    """The XYZ tile holding a point."""
    n = 2**z
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return z, x, y
