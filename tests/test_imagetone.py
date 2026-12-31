"""Auto balance and the sliders: what they do to pixels, how they are saved and said.

The numbers in ``WEB`` were worked out by the web viewer's own code (labeling-platform,
``web/src/image-tone.ts``) on the same pictures. Both must draw the same settings alike.
"""

from __future__ import annotations

import threading
from dataclasses import replace
from itertools import pairwise

import pytest

from qgis_label_client.core import imagetone
from qgis_label_client.core.imagetone import (
    AS_DELIVERED,
    DEFAULT_ADJUSTMENTS,
    Adjustments,
    Balances,
    apply_tone,
    balance_of,
    tone_of,
)


def _planes(*pixels, alpha: int = 255) -> bytes:
    return b"".join(bytes(channel) for channel in zip(*pixels, strict=True)) + bytes(
        [alpha] * len(pixels)
    )


def _picture(*colours) -> bytes:
    """Opaque pixels of these colours, each repeated as many times as said."""
    return _planes(*(rgb for count, *rgb in colours for _ in range(count)))


def _pixels(planes: bytes) -> list[list[int]]:
    size = len(planes) // 4
    return [[planes[size * band + at] for band in range(3)] for at in range(size)]


# Shaped like a Maxar delivery: mostly dark, a few white roofs.
DARK = _picture(
    (20, 4, 4, 4), (500, 30, 34, 30), (400, 50, 56, 48), (60, 120, 120, 118), (20, 235, 235, 235)
)
# Shaped like a PlanetScope one: already bright, and colourful.
BRIGHT = _picture((20, 28, 26, 24), (500, 170, 130, 110), (400, 190, 150, 126), (80, 240, 236, 230))

ADJUSTED = Adjustments(True, 0.15, -0.2, 0.35, 0.5)
BY_HAND = Adjustments(False, -0.4, 1.0, -0.55, -1.0)

#: For each picture: its balance; then, for some adjustments, every 17th value of the curve,
#: the saturation, and what three pixels are drawn as.
SAMPLES = ((30, 34, 30), (190, 150, 126), (235, 120, 40))
WEB = [
    (
        DARK,
        (0.01568627450980392, 0.9715686274509804, 0.55, 1.25),
        [
            (
                DEFAULT_ADJUSTMENTS,
                [0, 51, 81, 103, 122, 139, 154, 169, 182, 195, 206, 217, 228, 237, 246, 255],
                1.25,
                [[73, 81, 73], [225, 191, 168], [255, 167, 66]],
            ),
            (
                ADJUSTED,
                [45, 125, 150, 166, 178, 188, 197, 205, 213, 219, 225, 231, 236, 240, 245, 249],
                2.125,
                [[141, 152, 141], [245, 215, 194], [255, 201, 95]],
            ),
            (
                BY_HAND,
                [0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 86, 192, 255, 255],
                0.45,
                [[0, 0, 0], [6, 1, 1], [145, 30, 30]],
            ),
        ],
    ),
    (
        BRIGHT,
        (0.08, 0.9754901960784315, 1.0, 1.0),
        [
            (
                DEFAULT_ADJUSTMENTS,
                [0, 0, 15, 34, 53, 72, 91, 110, 129, 148, 167, 186, 205, 222, 239, 255],
                1.0,
                [[11, 15, 11], [189, 145, 118], [236, 111, 22]],
            ),
            (
                ADJUSTED,
                [45, 45, 85, 109, 127, 143, 157, 170, 182, 194, 204, 215, 224, 233, 241, 249],
                1.7,
                [[73, 87, 73], [230, 189, 160], [255, 165, 34]],
            ),
        ],
    ),
]


@pytest.mark.parametrize(("picture", "balance", "drawn"), WEB, ids=["dark", "bright"])
def test_the_same_settings_draw_what_the_web_viewer_draws(picture, balance, drawn):
    found = balance_of(picture)
    assert (found.black, found.white, found.power, found.saturation) == pytest.approx(balance)
    for adjustments, curve, saturation, pixels in drawn:
        tone = tone_of(found if adjustments.auto else None, adjustments)
        assert list(tone.curve[::17]) == curve
        assert tone.saturation == pytest.approx(saturation)
        assert _pixels(apply_tone(_planes(*SAMPLES), tone)) == pixels


def test_colour_is_the_same_with_numpy_and_without():
    pytest.importorskip("numpy")
    colour = bytes((at * 37 + at // 7) % 256 for at in range(3 * 4096))
    for saturation in (0.0, 0.45, 1.25, 3.0):
        fast = imagetone._saturated(colour, saturation)
        assert fast == imagetone._saturated_slowly(colour, saturation)


def test_a_balance_is_judged_only_by_pixels_the_image_has():
    outside = [(200, 10, 10)] * 3000
    size = len(DARK) // 4
    padded = b"".join(
        DARK[size * band : size * (band + 1)] + bytes(pixel[band] for pixel in outside)
        for band in range(3)
    )
    padded += DARK[size * 3 :] + bytes(len(outside))
    assert balance_of(padded) == balance_of(DARK)
    # A file with no mask has black where it has no pixels.
    assert balance_of(_picture((3000, 0, 0, 0), *[(500, 30, 34, 30)])) == balance_of(
        _picture((500, 30, 34, 30))
    )
    assert balance_of(bytes(4 * 100)) is None
    assert balance_of(b"") is None


def test_roofs_too_few_to_count_among_the_lights_are_kept_apart():
    # Fields, and a campus on 0.4% of them.
    picture = _picture((4000, 30, 34, 30), (5960, 60, 66, 58), (40, 235, 235, 235))
    curve = tone_of(balance_of(picture), DEFAULT_ADJUSTMENTS).curve
    assert list(curve) == sorted(curve)
    roofs = [curve[value] for value in (140, 170, 200, 235, 255)]
    assert all(b - a >= 2 for a, b in pairwise(roofs))
    assert curve.index(255) > 245


def test_the_sliders_at_rest_change_nothing_and_leave_alpha_alone():
    assert tone_of(None, AS_DELIVERED) is None
    lit = tone_of(None, replace(AS_DELIVERED, brightness=1.0))
    assert apply_tone(_planes((10, 20, 30), alpha=128), lit)[3] == 128
    grey = tone_of(None, replace(AS_DELIVERED, saturation=-1.0))
    (pixel,) = _pixels(apply_tone(_planes((200, 100, 50)), grey))
    assert len(set(pixel)) == 1


# --- in words, and saved ---------------------------------------------------------------------


def test_what_was_saved_comes_back_and_nonsense_does_not():
    adjustments = Adjustments(False, 0.2, -0.1, 1.0, -1.0)
    saved = imagetone.saved_adjustments(adjustments)
    assert imagetone.read_adjustments(saved) == adjustments
    # Only the parts that make no sense are lost.
    mixed = '{"auto":"yes","brightness":7,"contrast":0.5,"saturation":true,"gamma":null,"x":1}'
    assert imagetone.read_adjustments(mixed) == Adjustments(contrast=0.5)
    for broken in ("", "{", "[]", "3", "null", '"auto"', '{"gamma":NaN}'):
        assert imagetone.read_adjustments(broken) == DEFAULT_ADJUSTMENTS


def test_the_section_and_its_sliders_say_what_is_set():
    assert imagetone.summary(DEFAULT_ADJUSTMENTS) == "Auto"
    assert imagetone.summary(Adjustments(gamma=0.1)) == "Auto, adjusted"
    assert imagetone.summary(replace(AS_DELIVERED, gamma=0.1)) == "Adjusted"
    assert imagetone.summary(AS_DELIVERED) == "As delivered"
    words = [
        imagetone.slider_text(*each)
        for each in (("gamma", 0), ("gamma", 1), ("contrast", 0.35), ("saturation", 0))
    ]
    assert words == ["1.00", "3.00", "+35", "0"]
    assert imagetone.slider_text("brightness", -0.05) == "\N{MINUS SIGN}5"


# --- each image's balance, kept --------------------------------------------------------------

KEY = ("image", "visual")


def _balances():
    told: list[str] = []
    return Balances(lambda: told.append("unread")), told


def test_an_image_is_read_once_however_many_tiles_need_it():
    balances, told = _balances()
    reads: list[int] = []
    begun, go_on = threading.Event(), threading.Event()

    def read():
        reads.append(1)
        begun.set()
        assert go_on.wait(5)
        return DARK

    found: list = []
    threads = [
        threading.Thread(target=lambda: found.append(balances.get(KEY, read))) for _ in range(4)
    ]
    threads[0].start()
    assert begun.wait(5)
    for thread in threads[1:]:
        thread.start()
    go_on.set()
    for thread in threads:
        thread.join(5)
    assert found == [balance_of(DARK)] * 4 and reads == [1] and told == []


@pytest.mark.parametrize("fails", ["none", "raises"])
def test_an_image_that_cannot_be_read_goes_without_until_it_is_tried_again(fails):
    balances, told = _balances()
    reads: list[int] = []

    def read():
        reads.append(1)
        if fails == "raises":
            raise RuntimeError("the server is away")

    # In all its tiles alike: only the first asks.
    assert [balances.get(KEY, read) for _ in range(3)] == [None] * 3
    assert len(reads) == 1 and told == ["unread"]
    assert balances.retry() is True
    assert balances.get(KEY, lambda: DARK) == balance_of(DARK)
    assert balances.retry() is False


def test_an_image_that_stays_unreadable_is_given_up_until_all_are_asked_for_afresh():
    balances, _told = _balances()
    tries = 0
    balances.get(KEY, lambda: None)
    while balances.retry():
        tries += 1
        balances.get(KEY, lambda: None)
    assert tries == imagetone.BALANCE_TRIES
    assert balances.get(KEY, lambda: DARK) is None
    balances.forget_unread()
    assert balances.get(KEY, lambda: DARK) == balance_of(DARK)


def test_an_image_replaced_on_the_server_is_judged_again_and_the_others_are_not():
    balances, _told = _balances()
    other = ("other", "visual")
    assert balances.get(KEY, lambda: DARK) == balances.get(other, lambda: DARK)
    balances.forget("image")
    assert balances.get(KEY, lambda: BRIGHT) == balance_of(BRIGHT)
    assert balances.get(other, lambda: BRIGHT) == balance_of(DARK)
