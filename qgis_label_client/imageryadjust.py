"""The panel's controls for how the combined imagery layer looks: the "Image adjustments"
section, with the opacity slider at the end of it.

View only, like the panel they sit in (:mod:`.dockwidget`): they show what they are handed
and report what somebody did. What an adjustment does to the pixels is in
:mod:`.core.imagetone`; the layer is drawn with it by ``imagerystream.ImageryStack``.
"""

from __future__ import annotations

from dataclasses import replace

from qgis.gui import QgsCollapsibleGroupBox
from qgis.PyQt.QtCore import QObject, Qt, pyqtSignal
from qgis.PyQt.QtWidgets import (
    QCheckBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from .core.imagetone import (
    AS_DELIVERED,
    DEFAULT_ADJUSTMENTS,
    SLIDERS,
    Adjustments,
    slider_text,
    summary,
)

#: The section's title, before what the folded heading says is on.
ADJUST_TITLE = "Image adjustments"

#: Steps of a slider from its middle to either end: five hundredths each, as on the web.
_STEPS = 20

_SLIDER_HELP = {
    "brightness": "Makes every image lighter or darker.",
    "contrast": "Draws light and dark further apart, or closer together down to a flat grey.",
    "saturation": "Brings colour out, or takes it away down to black and white.",
    "gamma": "Lifts or darkens the middle tones, leaving black and white where they are.",
}


class PanelSlider(QSlider):
    """A slider that leaves the mouse wheel to the panel it is in, which scrolls: a wheel
    turned on the way past would otherwise move whatever slider came under it."""

    def wheelEvent(self, event) -> None:  # noqa: N802 - Qt naming
        event.ignore()


def _slider(name: str, low: int, parent: QWidget) -> PanelSlider:
    slider = PanelSlider(Qt.Orientation.Horizontal, parent)
    slider.setRange(low, _STEPS)
    slider.setSingleStep(1)
    slider.setPageStep(4)
    slider.setAccessibleName(name)
    return slider


def _add_slider(
    layout: QVBoxLayout, title: str, slider: PanelSlider, value: QLabel, parent: QWidget
) -> None:
    """The slider under its title, with what it is set to at the other end of that line."""
    head = QHBoxLayout()
    head.addWidget(QLabel(title, parent), 1)
    head.addWidget(value)
    layout.addLayout(head)
    layout.addWidget(slider)


class ImageAdjustments(QObject):
    """Auto balance, the four sliders, Reset and "Hold to see original", in ``group``, and
    under them the layer's opacity, which is no part of the setting: neither button changes it.

    One setting for every image in the combined layer. ``group``'s title says what is on.
    """

    #: Somebody changed the adjustments: all of them, as they are now.
    changed = pyqtSignal(object)
    #: "Hold to see original" went down (True) or up.
    originalHeld = pyqtSignal(bool)

    def __init__(self, group: QgsCollapsibleGroupBox) -> None:
        super().__init__(group)
        self.adjustments = DEFAULT_ADJUSTMENTS
        self._showing = False
        self._shown_opacity = 1.0
        self._group = group
        layout = QVBoxLayout(group)

        self.auto = QCheckBox("Auto balance", group)
        self.auto.setToolTip(
            "Balance each image's brightness and colour by its own pixels. With it on, do "
            "not compare how bright a place is between two dates."
        )
        self.auto.toggled.connect(self._auto_toggled)
        layout.addWidget(self.auto)

        self.sliders: dict[str, PanelSlider] = {}
        self.values: dict[str, QLabel] = {}
        for name in SLIDERS:
            title = name.capitalize()
            slider = _slider(title, -_STEPS, group)
            slider.setToolTip(_SLIDER_HELP[name])
            slider.valueChanged.connect(lambda step, name=name: self._moved(name, step))
            value = QLabel(group)
            _add_slider(layout, title, slider, value, group)
            self.sliders[name], self.values[name] = slider, value

        buttons = QHBoxLayout()
        self.reset_button = QPushButton("Reset", group)
        self.reset_button.setToolTip(
            "Auto balance on, and the sliders above back to their middle. The opacity stays "
            "as it is."
        )
        self.reset_button.clicked.connect(lambda: self._change(DEFAULT_ADJUSTMENTS))
        buttons.addWidget(self.reset_button)
        self.original_button = QPushButton("Hold to see original", group)
        self.original_button.setToolTip(
            "Draw the images as delivered for as long as this is held down."
        )
        self.original_button.pressed.connect(lambda: self.originalHeld.emit(True))
        self.original_button.released.connect(lambda: self.originalHeld.emit(False))
        buttons.addWidget(self.original_button)
        layout.addLayout(buttons)

        self.opacity = OpacitySlider(group)
        layout.addWidget(self.opacity)
        self.show(DEFAULT_ADJUSTMENTS)

    def show(self, adjustments: Adjustments) -> None:
        """Set the controls to these, reporting nothing."""
        self.adjustments = adjustments
        self._showing = True
        try:
            self.auto.setChecked(adjustments.auto)
            for name, slider in self.sliders.items():
                position = getattr(adjustments, name)
                slider.setValue(round(position * _STEPS))
                self.values[name].setText(slider_text(name, position))
        finally:
            self._showing = False
        self._say_what_is_on()
        self.reset_button.setEnabled(adjustments != DEFAULT_ADJUSTMENTS)
        self.original_button.setEnabled(adjustments != AS_DELIVERED)

    def show_opacity(self, opacity: float | None) -> None:
        """Set the opacity slider to this, reporting nothing. ``None`` with no layer."""
        self.opacity.show_opacity(opacity)
        self._shown_opacity = 1.0 if opacity is None else opacity
        self._say_what_is_on()

    def _say_what_is_on(self) -> None:
        said = summary(self.adjustments, self._shown_opacity)
        self._group.setTitle(f"{ADJUST_TITLE} · {said}")

    def _change(self, adjustments: Adjustments) -> None:
        self.show(adjustments)
        self.changed.emit(adjustments)

    def _auto_toggled(self, checked: bool) -> None:
        if not self._showing:
            self._change(replace(self.adjustments, auto=bool(checked)))

    def _moved(self, name: str, step: int) -> None:
        if not self._showing:
            self._change(replace(self.adjustments, **{name: step / _STEPS}))


class OpacitySlider(QWidget):
    """The opacity of the imagery layer: QGIS's own, so it changes with it either way."""

    #: Somebody moved the slider: the opacity, from 0 to 1.
    changed = pyqtSignal(float)

    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent)
        self._showing = False
        self.slider = _slider("Imagery opacity", 0, self)
        self.slider.valueChanged.connect(self._moved)
        self.value = QLabel(self)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        _add_slider(layout, "Opacity", self.slider, self.value, self)
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Fixed)
        self.show_opacity(None)

    def show_opacity(self, opacity: float | None) -> None:
        """Set the slider to this, reporting nothing. ``None`` with no layer to have one."""
        shown = 1.0 if opacity is None else opacity
        self._showing = True
        try:
            self.slider.setValue(round(shown * _STEPS))
        finally:
            self._showing = False
        # What QGIS has, which may lie between two steps of this slider.
        self.value.setText(f"{round(shown * 100)}%")
        self.setEnabled(opacity is not None)
        self.setToolTip(
            "Add the imagery layer to set its opacity."
            if opacity is None
            else "Fades the imagery layer so that what is under it shows: the background, not "
            "the images under other images. The same setting as the layer's own opacity in QGIS."
        )

    def _moved(self, step: int) -> None:
        if not self._showing:
            self.changed.emit(step / _STEPS)
