"""The order somebody drags images into, merged with newest on top: the pure rules.

Made-up captures over one rectangle of open sea (``cover_helpers``), a day apart, so the
default order is simply the newest on top. What is tested is how a dragged order is kept,
how images it does not list find their places -- new ones especially -- and that the
order drawn is the order that decides which image covers which.
"""

from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

from cover_helpers import boxes_cover, capture

from qgis_label_client.core import imagerysource as rules

AREA = (-30.0, 10.0, -29.9, 10.1)
AROUND = (-30.05, 9.95, -29.85, 10.15)
START = datetime(2025, 1, 1, tzinfo=timezone.utc)


def day(number: int, when: float, box=AREA, **kwargs) -> rules.CaptureRecord:
    """Capture ``number``, taken ``when`` days into 2025 (larger is newer)."""
    return capture(number, (START + timedelta(days=when)).isoformat(), box, **kwargs)


def ids(records) -> list[str]:
    return [record.capture_id for record in records]


A, B, C, D = (day(n, n) for n in (1, 2, 3, 4))


def drop(records, override, dropped):
    """The override after dropping ``dropped`` (records, top first) over ``records``."""
    current = ids(rules.stack_order(records, override))
    return rules.reorder(override, current, ids(dropped))


def test_without_an_override_the_newest_is_on_top():
    assert rules.stack_order([A, C, B]) == [C, B, A]
    assert rules.stack_order([A, C, B], ["not-in-the-catalog"]) == [C, B, A]


def test_dropped_rows_are_drawn_in_the_order_they_were_dropped():
    override = drop([A, B, C], [], [A, C, B])
    assert rules.stack_order([A, B, C], override) == [A, C, B]
    # Dropped again, the same way: nothing changes.
    assert drop([A, B, C], override, [A, C, B]) == override


def test_an_image_newer_than_everything_goes_on_top_and_older_to_the_bottom():
    override = drop([A, B, C], [], [A, C, B])  # the oldest dragged to the top
    newest, oldest = day(5, 9), day(6, 0)
    assert rules.stack_order([A, B, C, newest, oldest], override) == [newest, A, C, B, oldest]


def test_a_new_image_goes_under_the_lowest_dragged_image_newer_than_it():
    override = drop([A, B, D], [], [A, D, B])  # A dragged above the newer D and B
    late = day(5, 3)  # between B and D by date
    # Newer than it: D. So it goes straight under D, and is under every newer image.
    assert rules.stack_order([A, B, D, late], override) == [A, D, late, B]
    # Two new ones in one place keep the default order among themselves.
    later = day(6, 3.5)
    assert rules.stack_order([A, B, D, late, later], override) == [A, D, later, late, B]


def test_only_the_dropped_rows_change_places():
    everything = [A, B, C, D]
    override = drop(everything, [], [A, B])  # only A and B in the list: A over B
    # C and D were never listed and are newer than both: they stay on top.
    assert rules.stack_order(everything, override) == [D, C, A, B]
    # Later, C and A are in view and C goes under A. Only those two swap.
    override = drop(everything, override, [A, C])
    assert rules.stack_order(everything, override) == [D, A, C, B]


def test_an_image_gone_from_the_catalog_keeps_its_place_for_when_it_comes_back():
    override = drop([A, B, C], [], [A, C, B])
    # B is gone (another sign-in, say), and the rest are dragged meanwhile.
    override = drop([A, C], override, [C, A])
    assert B.capture_id in override
    assert rules.stack_order([A, B, C], override)[:2] == [C, A]


def test_ranks_count_from_the_bottom():
    order = rules.stack_order([A, B, C], drop([A, B, C], [], [A, C, B]))
    assert rules.stack_ranks(order) == {B.capture_id: 0, C.capture_id: 1, A.capture_id: 2}
    assert sorted([A, B, C], key=rules.order_key(rules.stack_ranks(order))) == [B, C, A]
    assert sorted([A, B, C], key=rules.order_key(None)) == [A, B, C]


def test_dropping_keeps_every_rule_on_random_catalogs():
    """Fuzzed: the dropped rows come out as dropped, and listed rows not dropped keep
    their order. Every image is drawn exactly once."""
    generator = random.Random(20261221)
    for _round in range(300):
        records = [day(n, generator.randint(1, 28)) for n in range(1, generator.randint(2, 12))]
        override: list[str] = []
        for _drop in range(generator.randint(1, 4)):
            drawn = ids(rules.stack_order(records, override))
            rows = generator.sample(drawn, generator.randint(1, len(drawn)))
            rows = [capture_id for capture_id in drawn if capture_id in rows]
            dropped = generator.sample(rows, len(rows))
            kept = [capture_id for capture_id in override if capture_id not in dropped]
            override = rules.reorder(override, drawn, dropped)
            after = ids(rules.stack_order(records, override))
            assert sorted(after) == sorted(drawn)
            assert [capture_id for capture_id in after if capture_id in dropped] == dropped
            assert [capture_id for capture_id in after if capture_id in kept] == [
                capture_id for capture_id in drawn if capture_id in kept
            ]


# --- the order decides which image covers which ------------------------------------------


def test_the_order_drawn_decides_which_image_covers_which():
    small_new = day(1, 20, AREA)
    large_old = day(2, 10, AROUND)
    states = rules.resolve_stack([small_new, large_old], {}, boxes_cover)
    # Newest on top: the small new image is not covered by the larger old one under it.
    assert states[small_new.capture_id] == rules.StackState(shown=True, covered=False)
    # The old one dragged on top: the new one is wholly under it, so it starts off.
    ranks = rules.stack_ranks(
        rules.stack_order([small_new, large_old], [large_old.capture_id, small_new.capture_id])
    )
    states = rules.resolve_stack([small_new, large_old], {}, boxes_cover, ranks=ranks)
    assert states[small_new.capture_id] == rules.StackState(shown=False, covered=True)
    assert states[large_old.capture_id] == rules.StackState(shown=True, covered=False)


def test_tiles_draw_in_the_order_given():
    old, new = day(1, 10, AROUND, outline=False), day(2, 20, AROUND, outline=False)
    tile = (-29.96, 10.04, -29.94, 10.06)
    assert rules.MosaicIndex((old, new)).tile(tile, "visual").records == (old, new)
    ranks = rules.stack_ranks([old, new])  # top first: the old one on top
    index = rules.MosaicIndex((old, new), ranks=ranks)
    assert index.tile(tile, "visual").records == (new, old)
    assert index.at(-29.95, 10.05, "visual") == old
