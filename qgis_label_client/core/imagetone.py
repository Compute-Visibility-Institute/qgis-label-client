"""Brightness and colour of the images in the combined layer: Auto balance and the sliders.

The web viewer's own sums (labeling-platform, ``web/src/image-tone.ts``), so that the same
settings draw the same picture in both. A change there belongs here too.

Suppliers deliver 8-bit pictures that keep a few white roofs from burning out and leave
everything else dark: half of a typical one lies below a quarter of the range. Auto finds
where an image's darks and lights are, spreads them over the range, and lifts its middle.
It is worked out once from the whole image, so tiles match and nothing shifts while panning.

One curve serves red, green and blue, so greys stay grey. It changes what is drawn and
nothing else: not the file, nor an image opened as a layer of its own.

Pixels here are *planes*: all the reds of a picture, then its greens, blues and alphas, one
byte each, which is how GDAL reads and writes a picture of four bands in one go.
"""

from __future__ import annotations

import json
import math
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from functools import lru_cache
from itertools import compress

SLIDERS = ("brightness", "contrast", "saturation", "gamma")


@dataclass(frozen=True)
class Adjustments:
    """What a person set. Zero is untouched for every slider, and each runs from -1 to 1."""

    auto: bool = True
    brightness: float = 0.0
    contrast: float = 0.0
    saturation: float = 0.0
    #: In powers of :data:`GAMMA_RANGE`: 1 is the strongest lift of the middle tones, -1
    #: the same darkening.
    gamma: float = 0.0

    @property
    def moved(self) -> bool:
        """Whether any slider is off its middle."""
        return any(getattr(self, slider) != 0 for slider in SLIDERS)


DEFAULT_ADJUSTMENTS = Adjustments()
#: The images as delivered.
AS_DELIVERED = Adjustments(auto=False)

GAMMA_RANGE = 3.0


def gamma_of(position: float) -> float:
    """The gamma a slider's position stands for, as image editors give it: 1 changes
    nothing, above it lifts."""
    return GAMMA_RANGE**position


# --- in words, and saved ------------------------------------------------------------------


def slider_text(slider: str, position: float) -> str:
    """A slider's position in words: gamma as image editors give it, the others from -100
    to +100."""
    if slider == "gamma":
        return f"{gamma_of(position):.2f}"
    value = round(position * 100)
    return f"+{value}" if value > 0 else str(value).replace("-", "\N{MINUS SIGN}")


def summary(adjustments: Adjustments, opacity: float = 1.0) -> str:
    """What the folded heading says is on, and the layer's opacity unless it is full."""
    if adjustments.auto:
        said = "Auto, adjusted" if adjustments.moved else "Auto"
    else:
        said = "Adjusted" if adjustments.moved else "As delivered"
    percent = round(opacity * 100)
    return said if percent == 100 else f"{said}, {percent}% opacity"


def read_adjustments(saved: str) -> Adjustments:
    """What was saved, each part of it only if it still makes sense."""
    try:
        values = json.loads(saved) if saved else None
    except ValueError:
        values = None
    if not isinstance(values, dict):
        return DEFAULT_ADJUSTMENTS
    kept: dict[str, bool | float] = {}
    if isinstance(values.get("auto"), bool):
        kept["auto"] = values["auto"]
    for slider in SLIDERS:
        value = values.get(slider)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and -1 <= value <= 1:
            kept[slider] = float(value)
    return replace(DEFAULT_ADJUSTMENTS, **kept)


def saved_adjustments(adjustments: Adjustments) -> str:
    """The text :func:`read_adjustments` reads back."""
    return json.dumps(asdict(adjustments))


# --- the sums -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Balance:
    """What Auto does to one image; brightnesses run from 0 to 1."""

    #: The brightness drawn as black, and the one that would be drawn as white but for
    #: :data:`_SHOULDER`.
    black: float
    white: float
    #: The power the brightness between them is raised to: below 1 lifts the middle.
    power: float
    saturation: float


@dataclass(frozen=True)
class Tone:
    """A tone ready to draw with."""

    #: The value drawn for each of a channel's 256.
    curve: bytes
    saturation: float


#: The share of an image's pixels let go black, and the share let go white.
_TO_BLACK = 0.01
_TO_WHITE = 0.005
#: Auto does not take a brightness above this for black, or one below this for white: a
#: hazy desert keeps its softness, and a dark lake stays dark.
_BLACK_AT_MOST = 0.08
_WHITE_AT_LEAST = 0.55
#: Room left above the lights: white roofs, and what stands on them, are what people look
#: for here.
_HEADROOM = 0.05
#: From this level up Auto spreads everything brighter over what is left, up to full white,
#: rather than cut it off at ``white``. Where the lights are a small part of an image,
#: ``white`` lies well below the roofs of a campus in it, and they would all be drawn the
#: same. Lower keeps more of what is on the roofs and starts to dim the middle.
_SHOULDER = 0.75
#: Where Auto lifts the median to, as far as the strongest power it may use allows. An
#: image whose median is above this already is not brought down to it: PlanetScope images
#: arrive well balanced, and came out worse for it.
_MIDDLE = 0.38
_STRONGEST_POWER = 0.55
#: The most Auto widens a step of brightness: a power alone is steepest at black, where
#: there is only noise to widen.
_STEEPEST = 4.0
#: The mean spread between a pixel's strongest and weakest channel Auto brings a dull image
#: to, and the most it multiplies colour by.
_COLOUR = 0.14
_SATURATION_AT_MOST = 1.25

#: Rec. 709's weights of red, green and blue in brightness.
_RED, _GREEN, _BLUE = 0.2126, 0.7152, 0.0722


def _clamp(value: float, low: float, high: float) -> float:
    return min(high, max(low, value))


def balance_of(planes: bytes) -> Balance | None:
    """Auto's balance for an image, from a small copy of the whole of it; ``None`` when that
    shows nothing.

    A pixel counts if it has any alpha and is not pure black, which is how a file with no
    mask marks the corners it has no pixels in.
    """
    size = len(planes) // 4
    channels = [planes[size * band : size * (band + 1)] for band in range(3)]
    there = [
        alpha and (red or green or blue)
        for red, green, blue, alpha in zip(*channels, planes[size * 3 :], strict=True)
    ]
    red, green, blue = (bytes(compress(channel, there)) for channel in channels)
    count = len(red)
    if not count:
        return None
    histogram = [0] * 256
    for r, g, b in zip(red, green, blue, strict=True):
        histogram[int(_RED * r + _GREEN * g + _BLUE * b + 0.5)] += 1

    def quantile(share: float) -> float:
        seen = 0
        for value, pixels in enumerate(histogram):
            seen += pixels
            if seen >= share * count:
                return value / 255
        return 1.0

    black = min(quantile(_TO_BLACK), _BLACK_AT_MOST)
    white = _clamp(quantile(1 - _TO_WHITE) + _HEADROOM, _WHITE_AT_LEAST, 1.0)
    middle = _clamp((quantile(0.5) - black) / (white - black), 0.01, 0.99)
    power = _clamp(math.log(_MIDDLE) / math.log(middle), _STRONGEST_POWER, 1.0)

    # How colourful the image is once the curve has been at it.
    plain = Balance(black, white, power, 1.0)
    tone = tone_of(plain, DEFAULT_ADJUSTMENTS)
    assert tone is not None
    drawn = [channel.translate(tone.curve) for channel in (red, green, blue)]
    colour = (sum(map(max, *drawn)) - sum(map(min, *drawn))) / count / 255
    # A picture with no colour at all has none to bring out, only noise.
    if colour < 0.01:
        return plain
    return replace(plain, saturation=_clamp(_COLOUR / colour, 1.0, _SATURATION_AT_MOST))


def _balanced_level(value: float, balance: Balance) -> float:
    """The level Auto draws a brightness at. Up to :data:`_SHOULDER` that is the balance's
    own. From there it leaves at the same slope and bends ever more, to reach full white
    only at full white."""
    black, power, span = balance.black, balance.power, balance.white - balance.black
    above = max(0.0, value - black)
    level = min((above / span) ** power, _STEEPEST * above)
    if level <= _SHOULDER:
        return level
    start = _SHOULDER ** (1 / power) * span
    slope = power * _SHOULDER / start
    # Along the shoulder: how far, and how many times steeper than a straight line it starts.
    along = (above - start) / (1 - black - start)
    steeper = slope * (1 - black - start) / (1 - _SHOULDER)
    return _SHOULDER + (1 - _SHOULDER) * (steeper * along / (1 + (steeper - 1) * along))


def _steep(position: float) -> float:
    return 1 + 2 * position if position > 0 else 1 + position


@lru_cache(maxsize=512)
def tone_of(balance: Balance | None, adjustments: Adjustments) -> Tone | None:
    """The tone to draw an image with: Auto's balance, if any, then the person's sliders.
    ``None`` when it would change nothing."""
    if balance is None and not adjustments.moved:
        return None
    power = 1 / gamma_of(adjustments.gamma)
    steep, lift = _steep(adjustments.contrast), adjustments.brightness / 2
    curve = bytearray(256)
    for value in range(256):
        level = value / 255 if balance is None else _balanced_level(value / 255, balance)
        curve[value] = int(255 * _clamp((level**power - 0.5) * steep + 0.5 + lift, 0, 1) + 0.5)
    saturation = 1.0 if balance is None else balance.saturation
    return Tone(bytes(curve), saturation * _steep(adjustments.saturation))


def apply_tone(planes: bytes, tone: Tone) -> bytes:
    """``planes`` drawn with a tone, as a copy. Alpha stays as it is."""
    size = len(planes) // 4
    colour = planes[: size * 3].translate(tone.curve)
    if tone.saturation != 1:
        colour = _saturated(colour, tone.saturation)
    return colour + planes[size * 3 :]


def _saturated(colour: bytes, saturation: float) -> bytes:
    """The three colour planes with each pixel's distance from its own grey multiplied."""
    try:
        import numpy
    except ImportError:
        # QGIS brings NumPy with it. Without, the same, some fifty times slower.
        return _saturated_slowly(colour, saturation)
    channels = numpy.frombuffer(colour, numpy.uint8).reshape(3, -1).astype(numpy.float64)
    red, green, blue = channels
    grey = (_RED * red + _GREEN * green + _BLUE * blue) * (1 - saturation)
    out = numpy.rint(grey + channels * saturation)
    return numpy.clip(out, 0, 255).astype(numpy.uint8).tobytes()


def _saturated_slowly(colour: bytes, saturation: float) -> bytes:
    size = len(colour) // 3
    out = bytearray(len(colour))
    pixels = zip(colour[:size], colour[size : size * 2], colour[size * 2 :], strict=True)
    for at, (red, green, blue) in enumerate(pixels):
        grey = (_RED * red + _GREEN * green + _BLUE * blue) * (1 - saturation)
        for plane, value in enumerate((red, green, blue)):
            out[plane * size + at] = int(_clamp(round(grey + value * saturation), 0, 255))
    return bytes(out)


# --- each image's balance, kept -----------------------------------------------------------

#: How many times an image whose small copy could not be read is read again by itself. After
#: that it stays without a balance until something else has every image read anew.
BALANCE_TRIES = 5


@dataclass(eq=False)
class _Judged:
    """One image: its balance, or how far the reading of it has come."""

    read: Callable[[], bytes | None]
    balance: Balance | None = None
    #: Whether a thread is reading it now.
    reading: bool = True
    #: Set when the first read ends, either way.
    answered: threading.Event = field(default_factory=threading.Event)
    #: Whether its tiles are drawn without a balance until a read of it succeeds.
    without: bool = False
    failures: int = 0


class Balances:
    """Auto's balance of each image, read once, on a thread of its own.

    The tiles that need it wait for it, but only so long: a read that hangs takes minutes to
    give up, and QGIS gives up a tile sooner and leaves it blank. An image that is not read
    by then, or cannot be read, is drawn without a balance: in all its tiles alike, so that
    none stands out from the next, and without any of them waiting for it again.

    ``on_unread`` is told when a read fails, for :meth:`retry` to be called later, and
    ``on_found`` when an image drawn without its balance now has one, for the tiles to be
    drawn again. Both on the reading thread.

    Keys are ``(capture id, rendering)``. Any thread.
    """

    def __init__(self, on_unread: Callable[[], None], on_found: Callable[[], None]) -> None:
        self._on_unread = on_unread
        self._on_found = on_found
        self._lock = threading.Lock()
        self._images: dict[tuple[str, str], _Judged] = {}

    def get(
        self, key: tuple[str, str], read: Callable[[], bytes | None], wait: float
    ) -> Balance | None:
        """The balance of an image, or ``None`` when it has none, or none within ``wait``
        seconds. ``read`` gives a small copy of the whole image, or ``None`` when it cannot
        be read; it is kept, to be called again by :meth:`retry`."""
        with self._lock:
            image = self._images.get(key)
            asked = image is None
            if image is None:
                image = self._images[key] = _Judged(read)
            elif image.without:
                return None
        if asked:
            self._read(key, image)
        if not image.answered.wait(max(0.0, wait)):
            with self._lock:
                # Unless it was answered at this very moment.
                image.without = image.without or not image.answered.is_set()
        return image.balance

    def _read(self, key: tuple[str, str], image: _Judged) -> None:
        threading.Thread(
            target=self._judge, args=(key, image), name="cvi-imagery-balance", daemon=True
        ).start()

    def _judge(self, key: tuple[str, str], image: _Judged) -> None:
        """Read an image and work its balance out. On a thread of its own."""
        balance: Balance | None = None
        try:
            planes = image.read()
            if planes is not None:
                balance = balance_of(planes)
        except Exception:  # noqa: BLE001 - the tiles waiting must be answered, whatever it was
            planes = None
        with self._lock:
            # Unless it was forgotten meanwhile: then this answers only those waiting.
            current = self._images.get(key) is image
            drawn_without = image.without
            image.balance, image.without, image.reading = balance, planes is None, False
            if planes is None:
                image.failures += 1
            image.answered.set()
        if not current:
            return
        if planes is None:
            self._on_unread()
        elif drawn_without and balance is not None:
            self._on_found()

    def retry(self) -> None:
        """Read the images again that could not be read, but for those read again
        :data:`BALANCE_TRIES` times already. Their tiles stay as they are meanwhile."""
        with self._lock:
            again = [
                (key, image)
                for key, image in self._images.items()
                if image.without and not image.reading and image.failures <= BALANCE_TRIES
            ]
            for _key, image in again:
                image.reading = True
        for key, image in again:
            self._read(key, image)

    def forget_unread(self) -> None:
        """Have every image that could not be read asked for afresh. One still being read is
        left to that: another read beside it would only hang where it does."""
        with self._lock:
            for key, image in list(self._images.items()):
                if image.reading:
                    image.failures = 0
                elif image.without:
                    del self._images[key]

    def forget(self, capture_id: str) -> None:
        """The image changed on the server: its balance is another."""
        with self._lock:
            for key in [key for key in self._images if key[0] == capture_id]:
                del self._images[key]

    def clear(self) -> None:
        with self._lock:
            self._images.clear()
