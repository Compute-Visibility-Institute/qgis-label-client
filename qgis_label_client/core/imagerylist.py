"""The "Images in view" list: which images it shows, and what each row says.

The list is the combined imagery layer's stack for the current view: every catalog image
whose footprint meets the view, in the order it is drawn, top first. Each row has a tick
box -- drawn or not -- and says when an image is not drawn, and why.

Pure, like the rest of ``core``. The controller (``imagerystream``) hands over the images
in drawing order, the view and what :func:`~.imagerysource.resolve_stack` decided; the
panel (``dockwidget``) draws the :class:`ImageRow` values returned here. Nothing is
computed per row that the combined layer has not already worked out: the order and the
covers come from the one rebuild that runs whenever a choice, the order or the catalog
changes.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass

from .imagerysource import (
    ASSET_LABELS,
    MOSAIC_ASSETS,
    Box,
    CaptureRecord,
    StackState,
    footprint_meets_box,
)

#: Most rows the list holds: the top of the stack in view. Zoomed out over many images,
#: the rest are counted, not listed.
ROW_LIMIT = 200

#: Longest title a row shows; the whole one is in its tooltip.
TITLE_LENGTH = 40

# What a row says about its image.
SHOWN = "shown"
#: Drawn although the images above hide it wholly, because somebody turned it on.
SHOWN_COVERED = "shown-covered"
#: Wholly under the images above it, and nobody turned it on: not drawn, not downloaded.
COVERED = "covered"
#: Turned off by somebody.
OFF = "off"
#: The server refused it, or has no such image: it cannot be drawn.
REFUSED = "refused"
#: It has no rendering the combined layer draws (Visual or NIR).
UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class ImageRow:
    """One row of the list, ready to draw."""

    capture_id: str
    state: str
    #: The tick box: the image is drawn, or would be if it could be.
    ticked: bool
    #: Greyed: the image is not drawn.
    greyed: bool
    #: Whether it has a tick box at all: only images the combined layer can draw do.
    checkable: bool
    text: str
    tooltip: str


def in_view(order: Iterable[CaptureRecord], box: Box | None) -> list[CaptureRecord]:
    """The captures whose footprints meet ``box`` (WGS84), in the order given."""
    if box is None:
        return []
    return [record for record in order if footprint_meets_box(record, box)]


def resolution_text(gsd: float | None) -> str:
    if gsd is None or gsd <= 0:
        return ""
    return f"{gsd:.0f} m" if gsd >= 10 else f"{gsd:.2g} m"


def short_title(record: CaptureRecord, length: int = TITLE_LENGTH) -> str:
    title = record.title or record.stac_id or record.capture_id
    return title if len(title) <= length else title[: length - 1].rstrip() + "…"


def _state(
    record: CaptureRecord, stack: StackState | None, refused: Collection[str]
) -> tuple[str, bool]:
    """The row's state, and whether its tick box is ticked."""
    if not set(record.assets).intersection(MOSAIC_ASSETS):
        return UNAVAILABLE, False
    shown = stack.shown if stack is not None else True
    if record.capture_id in refused:
        return REFUSED, shown
    if not shown:
        return (COVERED if stack is not None and stack.covered else OFF), False
    if stack is not None and stack.covered:
        return SHOWN_COVERED, True
    return SHOWN, True


def _words(state: str, custom_order: bool) -> tuple[str, str]:
    """What a row says about its state, short and in full."""
    above = "images above" if custom_order else "newer images"
    return {
        SHOWN: ("", "Drawn in the imagery layer."),
        SHOWN_COVERED: (
            "On though covered",
            f"Turned on although {above} hide it wholly: it is downloaded as you view it.",
        ),
        COVERED: (
            f"Covered by {above}",
            f"Wholly under {above}, so it starts off and is not downloaded. Tick it to draw "
            "it anyway.",
        ),
        OFF: ("Turned off", "Left out of the imagery layer. Tick it to draw it."),
        REFUSED: (
            "Refused by the server",
            "The server did not give access to this image, so it cannot be drawn.",
        ),
        UNAVAILABLE: (
            "No Visual or NIR image",
            "The imagery layer cannot draw it; Add imagery layer with Analysis (4-band) "
            "opens it on its own.",
        ),
    }[state]


def row(
    record: CaptureRecord,
    stack: StackState | None,
    refused: Collection[str] = (),
    *,
    custom_order: bool = False,
) -> ImageRow:
    """The row for one image."""
    state, ticked = _state(record, stack, refused)
    short, full = _words(state, custom_order)
    facts = [
        record.date or "undated",
        record.supplier or record.platform,
        resolution_text(record.gsd),
    ]
    title = short_title(record)
    text = (
        " · ".join(part for part in facts if part)
        + "\n"
        + (f"{short} · {title}" if short else title)
    )
    renderings = ", ".join(ASSET_LABELS.get(asset, asset) for asset in record.assets) or "none"
    details = [
        record.title or record.stac_id or record.capture_id,
        f"Captured {record.acquired or 'on an unrecorded date'}",
        " ".join(part for part in (record.supplier, record.platform) if part),
        f"Ground resolution {resolution_text(record.gsd)}" if record.gsd else "",
        f"Renderings: {renderings}",
        full,
    ]
    if state != UNAVAILABLE:
        details.append(
            "Tick to draw it, untick to leave it out. Drag to change the order. "
            "Double-click to zoom to it."
        )
    return ImageRow(
        capture_id=record.capture_id,
        state=state,
        ticked=ticked,
        greyed=state not in (SHOWN, SHOWN_COVERED),
        checkable=state != UNAVAILABLE,
        text=text,
        tooltip="\n".join(line for line in details if line),
    )


def rows(
    visible: Sequence[CaptureRecord],
    states: Mapping[str, StackState],
    refused: Collection[str] = (),
    *,
    custom_order: bool = False,
    limit: int = ROW_LIMIT,
) -> list[ImageRow]:
    """The rows for the images in view (top first), at most ``limit`` of them."""
    return [
        row(record, states.get(record.capture_id), refused, custom_order=custom_order)
        for record in visible[:limit]
    ]


def summary(
    in_view_count: int | None, *, limit: int = ROW_LIMIT, custom_order: bool = False
) -> str:
    """The line above the list. ``None``: no catalog has been read yet."""
    if in_view_count is None:
        return "Show the imagery footprints or add an imagery layer to list the images in view."
    if in_view_count == 0:
        return "No catalog images in view."
    if in_view_count > limit:
        text = f"The top {limit} of {in_view_count} images in view; zoom in to list the rest."
    else:
        text = f"{in_view_count} image(s) in view, top first."
    if custom_order:
        text += " In your order: Reset to defaults puts the newest back on top."
    return text
