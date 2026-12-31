"""The five-reload test, made mechanical.

QGIS cleans up nothing. The canonical way to find a broken ``unload()`` is to reload five
times with Plugin Reloader and count toolbar buttons; five buttons means it is wrong. That
loop is reproduced here against a recording ``iface``, so the regression is caught in CI
rather than by someone noticing a duplicated panel.
"""

from __future__ import annotations

from datetime import date

import pytest
from qgis_stubs import Signal

from qgis_label_client.plugin import MENU_NAME, LabelClientPlugin


def _cycle(plugin: LabelClientPlugin) -> None:
    plugin.initGui()
    plugin.unload()


def test_one_cycle_attaches_and_detaches_everything(fake_iface):
    plugin = LabelClientPlugin(fake_iface)

    plugin.initGui()
    assert len(fake_iface.toolbar_icons) == 1
    assert len(fake_iface.docks) == 1
    # Panel, connection prompt, recovery review, push, pull and trace copy are in the menu.
    assert [menu for menu, _ in fake_iface.plugin_menu] == [MENU_NAME] * 6

    plugin.unload()
    assert fake_iface.toolbar_icons == []
    assert fake_iface.docks == []
    assert fake_iface.plugin_menu == []


def test_five_reloads_leave_nothing_behind(fake_iface):
    for _ in range(5):
        _cycle(LabelClientPlugin(fake_iface))

    assert fake_iface.toolbar_icons == []
    assert fake_iface.docks == []
    assert fake_iface.plugin_menu == []


def test_unload_is_idempotent(fake_iface):
    plugin = LabelClientPlugin(fake_iface)
    plugin.initGui()
    plugin.unload()
    plugin.unload()
    assert fake_iface.toolbar_icons == []


def test_loading_into_an_open_project_reads_its_image_choices(fake_iface, monkeypatch):
    """Enabled, upgraded or reloaded with a project open, no readProject follows: without
    this the saved choices are ignored, and then overwritten by the next one made."""
    from qgis.core import QgsProject

    from qgis_label_client.core import imagerysource as rules

    hidden = "2c8aecc6-d81b-4280-9140-6e23d782a212"
    shown = "3d9bfdd7-e92c-4391-a251-7f34e893b323"
    saved = {
        rules.HIDDEN_KEY: hidden,
        rules.SHOWN_KEY: shown,
        rules.ORDER_KEY: f"{shown},{hidden}",
    }
    monkeypatch.setattr(
        QgsProject.instance(),
        "readEntry",
        lambda _scope, key, default="": (saved.get(key, default), key in saved),
        raising=False,
    )
    plugin = LabelClientPlugin(fake_iface)
    plugin.initGui()
    assert plugin.imagery.stack._hidden == {hidden} and plugin.imagery.stack._shown == {shown}
    # The order dragged too: ignored, it would be erased by the next choice saved.
    assert plugin.imagery.stack._order == [shown, hidden]
    # A new project starts from what the layer draws by itself.
    plugin._on_project_cleared()
    assert plugin.imagery.stack._hidden == set() and plugin.imagery.stack._shown == set()
    assert plugin.imagery.stack._order == []
    plugin.unload()


def test_the_image_adjustments_somebody_set_are_there_the_next_time(fake_iface):
    from qgis_label_client.core.imagetone import AS_DELIVERED, DEFAULT_ADJUSTMENTS, Adjustments

    plugin = LabelClientPlugin(fake_iface)
    plugin.initGui()
    stack = plugin.imagery.stack
    assert stack._drawn_with == plugin.dock.image_adjustments.adjustments == DEFAULT_ADJUSTMENTS
    chosen = Adjustments(auto=False, contrast=0.25)
    plugin.dock.image_adjustments._change(chosen)
    # Held off to see the original, which is nothing to keep.
    plugin.dock.imageryOriginalHeld.emit(True)
    assert stack._drawn_with == AS_DELIVERED
    plugin.unload()
    again = LabelClientPlugin(fake_iface)
    again.initGui()
    assert again.imagery.stack._drawn_with == chosen
    assert again.dock.image_adjustments.adjustments == chosen
    again.unload()


def test_every_attachment_registers_a_teardown(fake_iface):
    plugin = LabelClientPlugin(fake_iface)
    plugin.initGui()
    # Every menu entry and project attachment has a matching teardown.
    assert plugin.teardown.labels == [
        "trace log capture",
        "valid-time expression",
        "dock widget",
        "toolbar icon",
        "menu: panel",
        "class layer project source",
        "project access state",
        "stale date check on added layers",
        "stale date check reset",
        "stale date check during project read",
        "stale date check on removed layers",
        "stale date check on source changes",
        "imagery source preprocessor",
        "imagery source writer",
        "imagery valid-time source",
        "imagery list layer removals",
        "imagery opacity on added layers",
        "imagery opacity changes",
        "menu: connection prompt",
        "menu: Unpushed edits…",
        "pending layer additions",
        "pending layer removals",
        "pending project read",
        "menu: push all local",
        "local source additions",
        "local source project read",
        "menu: pull all remote",
        "menu: copy trace information",
    ]
    plugin.unload()
    assert len(plugin.teardown) == 0


def test_five_reloads_leave_nothing_on_the_map_canvas(fake_iface):
    """Images in view follows the canvas; every reload must let go of it again."""

    class Canvas:
        extentsChanged = Signal("extentsChanged")
        selectionChanged = Signal("selectionChanged")

    canvas = Canvas()
    fake_iface.mapCanvas = lambda: canvas
    plugin = LabelClientPlugin(fake_iface)
    plugin.initGui()
    assert len(canvas.extentsChanged.slots) == 1
    assert len(canvas.selectionChanged.slots) == 1
    assert {"imagery list view changes", "imagery list footprint selection"} <= set(
        plugin.teardown.labels
    )
    plugin.unload()
    for _ in range(4):
        _cycle(LabelClientPlugin(fake_iface))
    assert canvas.extentsChanged.slots == []
    assert canvas.selectionChanged.slots == []


def test_in_flight_tasks_are_cancelled_on_unload(fake_iface):
    plugin = LabelClientPlugin(fake_iface)
    plugin.initGui()

    task = plugin.tasks.run("pretend work", lambda feedback: None)
    assert len(plugin.tasks) == 1

    plugin.unload()
    assert task.isCanceled()
    assert len(plugin.tasks) == 0


# --- history tracks ---------------------------------------------------------


def test_a_backend_without_the_tracks_endpoint_still_connects(monkeypatch):
    """404 means "this deployment has no tracks", not "the plugin is broken".

    Refusing to connect would make this plugin version unusable against a backend that
    simply has not had the migration applied yet -- over a feature it does not have. The
    honest state is an empty track list: reads work, and every write is refused.
    """
    from qgis_label_client import client
    from qgis_label_client import plugin as plugin_module
    from qgis_label_client.core.errors import BackendError

    def not_found(*_args, **_kwargs):
        raise BackendError("HTTP 404 from /v1/tracks", status=404)

    monkeypatch.setattr(client, "fetch_tracks", not_found)
    assert plugin_module._fetch_tracks_or_none("https://host", "v1/tracks", "", None) == []


def test_any_other_failure_of_the_track_list_is_not_swallowed(monkeypatch):
    # A track list the plugin could not read must never look like a deployment with no
    # tracks: the first silently disables writes, the second is a real outage.
    from qgis_label_client import client
    from qgis_label_client import plugin as plugin_module
    from qgis_label_client.core.errors import BackendError

    def broken(*_args, **_kwargs):
        raise BackendError("HTTP 503", status=503)

    monkeypatch.setattr(client, "fetch_tracks", broken)
    with pytest.raises(BackendError):
        plugin_module._fetch_tracks_or_none("https://host", "v1/tracks", "", None)


# --- transaction time --------------------------------------------------------
#
# The controller half of the historical view. What is worth testing here is not that the
# layer appears -- that needs a real provider -- but the two refusals that keep a wrong
# layer from appearing, both of which fail silently if they are missing.

from snapshot_fixtures import REGISTRY  # noqa: E402

from qgis_label_client import layers as layer_tools  # noqa: E402


class _Field:
    def __init__(self, name: str) -> None:
        self._name = name

    def name(self) -> str:
        return self._name


class _FakeLayer:
    def __init__(self, field_names, properties=None):
        self._fields = [_Field(n) for n in field_names]
        self.properties = dict(properties or {})
        self._name = "fake"
        self.dataSourceChanged = Signal("dataSourceChanged")
        self.subsetStringChanged = Signal("subsetStringChanged")

    def fields(self):
        return self._fields

    def name(self) -> str:
        return self._name

    def setName(self, name: str) -> None:  # noqa: N802 - Qt naming
        self._name = name

    def id(self) -> str:
        return f"fake-{id(self)}"

    def customProperty(self, key, default=""):  # noqa: N802 - Qt naming
        return self.properties.get(key, default)


def _stale(day: str, name: str = "fake", **properties) -> _FakeLayer:
    """A plugin layer whose saved source still asks for the retired global date `day`."""
    layer = _FakeLayer([], {layer_tools.COLLECTION_PROPERTY: "label", **properties})
    layer.setName(name)
    layer.source = lambda: f"url='https://api.example.org/?track=t&datetime={day}T00%3A00%3A00Z'"
    return layer


def _past_date_warnings(fake_iface) -> list[str]:
    return [text for _, text, _ in fake_iface.messages if "past date, not current" in text]


def test_startup_turns_off_a_date_saved_by_the_retired_global_filter(fake_iface, monkeypatch):
    from qgis_label_client.settings import PluginSettings

    durations = {}
    push = fake_iface.pushMessage

    def recording(title, text, level=None, duration=0, showMore=""):  # noqa: N803
        durations[text] = duration
        push(title, text, level, duration, showMore)

    monkeypatch.setattr(fake_iface, "pushMessage", recording)
    PluginSettings().set_as_of(date(2026, 9, 22))
    plugin = _plugin(fake_iface)
    try:
        assert plugin.settings.as_of is None
        assert plugin.dock.as_of() is None
        notice = next(
            text
            for _, text, _ in fake_iface.messages
            if "2026-09-22" in text and "current labels" in text
        )
        # Shown once, while QGIS starts: kept until dismissed, and no "<Date>" for the
        # message bar's HTML to swallow.
        assert durations[notice] == 0
        assert "<" not in notice
    finally:
        plugin.unload()


def test_opening_a_project_names_live_layers_still_asking_for_a_past_date(fake_iface, monkeypatch):
    plugin = _plugin(fake_iface)
    stale = _FakeLayer([])
    stale.source = lambda: (
        "url='https://api.example.org/?track=t&datetime=2026-09-22T00%3A00%3A00Z'"
    )
    current = _FakeLayer([])
    current.name = lambda: "current"
    current.source = lambda: "url='https://api.example.org/?track=t'"
    monkeypatch.setattr(layer_tools, "plugin_layers", lambda *_: [stale, current])
    monkeypatch.setattr(layer_tools, "refresh_plugin_layer_title", lambda _layer: None)
    try:
        plugin._on_project_read()
        warnings = _past_date_warnings(fake_iface)
        assert len(warnings) == 1
        assert "fake (2026-09-22)" in warnings[0]
        assert "current" not in warnings[0].replace("current labels", "")
        assert "Add read only layers or Add editable layers" in warnings[0]
        # Re-adding puts a fresh layer beside it under this name: the mark tells them apart.
        assert stale.name() == "[Past date 2026-09-22] fake"
        assert "start with [Past date]" in warnings[0]
        assert "remove the marked ones" in warnings[0]
    finally:
        plugin.unload()


def test_every_stale_layer_is_named_even_when_names_repeat(fake_iface, monkeypatch):
    # The same collection on two tracks, or in two import groups, has one name twice.
    plugin = _plugin(fake_iface)
    monkeypatch.setattr(
        layer_tools,
        "plugin_layers",
        lambda *_: [_stale("2026-09-22", "CVI Points"), _stale("2026-08-01", "CVI Points")],
    )
    monkeypatch.setattr(layer_tools, "refresh_plugin_layer_title", lambda _layer: None)
    try:
        plugin._on_project_read()
        (warning,) = _past_date_warnings(fake_iface)
        assert "CVI Points (2026-08-01), CVI Points (2026-09-22)" in warning
    finally:
        plugin.unload()


def test_stale_historical_layers_are_named_with_how_to_add_them_again(fake_iface, monkeypatch):
    from qgis_label_client import diagnostics

    traces = []
    monkeypatch.setattr(
        diagnostics, "copy_button", lambda trace, _parent=None: traces.append(trace)
    )
    plugin = _plugin(fake_iface)
    believed = _stale(
        "2026-09-22", "Points & <old>", **{layer_tools.RECORDED_AT_PROPERTY: "2026-08-01T00:00:00Z"}
    )
    monkeypatch.setattr(layer_tools, "plugin_layers", lambda *_: [believed, _stale("2026-09-22")])
    monkeypatch.setattr(layer_tools, "refresh_plugin_layer_title", lambda _layer: None)
    try:
        plugin._on_project_read()
        (warning,) = _past_date_warnings(fake_iface)
        # The message bar renders HTML, so a layer name is escaped rather than parsed.
        assert "Points &amp; &lt;old&gt; (2026-09-22)" in warning
        # The copied trace is pasted as plain text, so it names the layer as written.
        assert "Points & <old> (2026-09-22)" in traces[-1]
        assert "&amp;" not in traces[-1]
        assert "historical layers with 'Labels as we have known on'" in warning
        assert "current layers with Add read only layers or Add editable layers" in warning
    finally:
        plugin.unload()


def test_layers_added_to_an_open_project_are_checked_and_named_once(fake_iface, monkeypatch):
    from qgis.core import QgsProject

    from qgis_label_client import plugin as plugin_module

    timers = []
    monkeypatch.setattr(
        plugin_module.QTimer, "singleShot", lambda delay, callback: timers.append(callback)
    )
    plugin = _plugin(fake_iface)
    project = QgsProject.instance()
    pasted, other = _stale("2026-09-22", "pasted"), _FakeLayer([])
    project._layers.update({pasted.id(): pasted, other.id(): other})
    monkeypatch.setattr(layer_tools, "plugin_layers", lambda *_: [pasted])
    monkeypatch.setattr(layer_tools, "refresh_plugin_layer_title", lambda _layer: None)
    try:
        # Called directly: the project's other listeners expect real layers.
        assert plugin._on_layers_added in project.layersAdded.slots
        plugin._on_layers_added([other])
        assert timers == []  # Not a plugin layer.
        # Several additions before the event loop turns share one check.
        plugin._on_layers_added([pasted])
        plugin._on_layers_added([pasted])
        assert len(timers) == 1
        timers.pop()()
        (warning,) = _past_date_warnings(fake_iface)
        assert "pasted (2026-09-22)" in warning
        # The read's own scan does not name it a second time...
        plugin._on_project_read()
        assert len(_past_date_warnings(fake_iface)) == 1
        # ...but opening the project again does, by its name without the mark, which is
        # not added twice.
        project.cleared.emit()
        plugin._on_project_read()
        warnings = _past_date_warnings(fake_iface)
        assert len(warnings) == 2
        assert "pasted (2026-09-22)" in warnings[1]
        assert pasted.name() == "[Past date 2026-09-22] pasted"
    finally:
        plugin.unload()


def test_a_project_read_names_its_stale_layers_in_one_warning(fake_iface, monkeypatch):
    # QGIS's order: cleared, then layerLoaded and layersAdded per layer, then readProject.
    # Building a class layer's provider runs a nested event loop, which fires any pending
    # timer mid-read, so a deferred check armed by the first layer would name it alone.
    from qgis.core import QgsProject

    from qgis_label_client import plugin as plugin_module

    timers = []
    monkeypatch.setattr(
        plugin_module.QTimer, "singleShot", lambda delay, callback: timers.append(callback)
    )
    plugin = _plugin(fake_iface)
    project = QgsProject.instance()
    first, second = _stale("2026-09-22", "first"), _stale("2026-08-01", "second")
    project._layers.update({first.id(): first, second.id(): second})
    monkeypatch.setattr(layer_tools, "plugin_layers", lambda *_: [first, second])
    monkeypatch.setattr(layer_tools, "refresh_plugin_layer_title", lambda _layer: None)

    def nested_event_loop():
        while timers:
            timers.pop()()

    try:
        project.cleared.emit()
        project.layerLoaded.emit(0, 2)
        for index, layer in enumerate((first, second), start=1):
            plugin._on_layers_added([layer])
            nested_event_loop()
            project.layerLoaded.emit(index, 2)
        assert _past_date_warnings(fake_iface) == []
        plugin._on_project_read()
        nested_event_loop()
        (warning,) = _past_date_warnings(fake_iface)
        assert "first (2026-09-22), second (2026-08-01)" in warning
        # Once read, an added layer is checked again.
        pasted = _stale("2026-07-01", "pasted")
        project._layers[pasted.id()] = pasted
        plugin._on_layers_added([pasted])
        nested_event_loop()
        assert "pasted (2026-07-01)" in _past_date_warnings(fake_iface)[-1]
    finally:
        plugin.unload()


def _open_past_date_warnings(fake_iface) -> list:
    return [item for item in fake_iface.message_items if "past date, not current" in item.text]


_CURRENT_SOURCE = "url='https://api.example.org/?track=t'"


def _re_point(*layers):
    """A transition that re-points `layers` at a source without the retired date."""

    def transition(*_args):
        for layer in layers:
            layer.source = lambda: _CURRENT_SOURCE
            layer.dataSourceChanged.emit()  # As setDataSource does.
            layer_tools.unmark_past_date(layer)
        return len(layers)

    return transition


@pytest.fixture
def two_stale(fake_iface, monkeypatch):
    """A plugin that has just warned about two stale layers in the open project."""
    from qgis.core import QgsProject

    plugin = _plugin(fake_iface)
    project = QgsProject.instance()
    first, second = _stale("2026-09-22", "first"), _stale("2026-08-01", "second")
    project._layers.update({first.id(): first, second.id(): second})
    monkeypatch.setattr(layer_tools, "plugin_layers", lambda *_: [first, second])
    monkeypatch.setattr(layer_tools, "refresh_plugin_layer_title", lambda _layer: None)
    # As a project read: its layers are watched as they arrive, then named once it is read.
    # Called directly: the project's other listeners expect real layers.
    project.layerLoaded.emit(0, 2)
    plugin._on_layers_added([first, second])
    plugin._on_project_read()
    try:
        yield plugin, first, second
    finally:
        plugin.unload()


def test_taking_the_date_off_by_hand_drops_the_mark_and_narrows_the_warning(fake_iface, two_stale):
    # Layer > Filter... or Change Data Source, not a re-point by the plugin. Left as they
    # were, the mark and the warning would say to remove a layer showing current labels.
    plugin, first, second = two_stale
    stale_source = first.source

    first.source = lambda: _CURRENT_SOURCE
    first.subsetStringChanged.emit()
    assert first.name() == "first"
    (narrowed,) = _open_past_date_warnings(fake_iface)
    assert "second (2026-08-01)" in narrowed.text
    assert "first" not in narrowed.text

    second.source = lambda: _CURRENT_SOURCE
    second.dataSourceChanged.emit()
    assert second.name() == "second"
    assert _open_past_date_warnings(fake_iface) == []

    # Put back by hand, the date is named and marked again.
    first.source = stale_source
    first.dataSourceChanged.emit()
    assert first.name() == "[Past date 2026-09-22] first"
    (again,) = _open_past_date_warnings(fake_iface)
    assert "first (2026-09-22)" in again.text

    plugin.unload()
    for layer in (first, second):
        assert layer.dataSourceChanged.slots == []
        assert layer.subsetStringChanged.slots == []


def test_a_rolled_back_re_point_leaves_its_warning_open_and_unchanged(
    fake_iface, monkeypatch, two_stale
):
    # Each step of the transition changes the source. Checked step by step, the warning
    # would be closed at the re-point and pushed again at the rollback.
    from qgis_label_client import plugin as plugin_module
    from qgis_label_client.transitions import TransitionError

    plugin, first, _second = two_stale
    (original,) = _open_past_date_warnings(fake_iface)
    stale_source, stale_name = first.source, first.name()

    def rolled_back(*args):
        _re_point(first)(*args)
        first.source = stale_source
        first.setName(stale_name)
        first.dataSourceChanged.emit()
        raise TransitionError("View change failed; the previous view was retained.")

    monkeypatch.setattr(plugin_module, "transition", rolled_back)
    plugin._transition_layers([first], {}, None)
    assert _open_past_date_warnings(fake_iface) == [original]
    assert len(_past_date_warnings(fake_iface)) == 1
    assert first.name() == "[Past date 2026-09-22] first"


def test_opening_a_project_unmarks_a_layer_that_no_longer_asks_for_a_past_date(
    fake_iface, monkeypatch
):
    # Saved after its date was taken off outside this version: by hand, or by an earlier
    # version re-pointing it, which left the mark.
    plugin = _plugin(fake_iface)
    current = _FakeLayer([], {layer_tools.COLLECTION_PROPERTY: "label"})
    current.setName("[Past date 2026-09-22] Alpha")
    current.source = lambda: _CURRENT_SOURCE
    monkeypatch.setattr(layer_tools, "plugin_layers", lambda *_: [current])
    monkeypatch.setattr(layer_tools, "refresh_plugin_layer_title", lambda _layer: None)
    try:
        plugin._on_project_read()
        assert current.name() == "Alpha"
        assert _past_date_warnings(fake_iface) == []
    finally:
        plugin.unload()


def test_a_re_point_narrows_then_closes_the_past_date_warning(fake_iface, monkeypatch, two_stale):
    # The warning says to add its layers again. Once a re-point, such as switching
    # Environment, has made one current, following that advice would duplicate it.
    from qgis_label_client import plugin as plugin_module
    from qgis_label_client.transitions import TransitionError

    plugin, first, second = two_stale
    (original,) = _open_past_date_warnings(fake_iface)

    def rolled_back(*_args):
        raise TransitionError("View change failed; the previous view was retained.")

    monkeypatch.setattr(plugin_module, "transition", rolled_back)
    plugin._transition_layers([first, second], {}, None)
    assert _open_past_date_warnings(fake_iface) == [original]

    monkeypatch.setattr(plugin_module, "transition", _re_point(first))
    plugin._transition_layers([first], {}, None)
    (narrowed,) = _open_past_date_warnings(fake_iface)
    assert "second (2026-08-01)" in narrowed.text
    assert "first" not in narrowed.text
    assert second.name() == "[Past date 2026-08-01] second"

    monkeypatch.setattr(plugin_module, "transition", _re_point(second))
    plugin._transition_layers([second], {}, None)
    assert _open_past_date_warnings(fake_iface) == []


def test_a_closed_past_date_warning_is_not_shown_again_after_a_re_point(fake_iface, two_stale):
    plugin, first, _second = two_stale
    (warning,) = _open_past_date_warnings(fake_iface)
    fake_iface.popWidget(warning)  # The analyst closes it.
    _re_point(first)()
    plugin._withdraw_resolved_stale_warnings()
    assert _open_past_date_warnings(fake_iface) == []
    assert len(_past_date_warnings(fake_iface)) == 1


def test_removing_the_marked_layers_narrows_then_closes_the_past_date_warning(
    fake_iface, two_stale
):
    # The last step of the warning's advice. Left open, it would name layers that are gone.
    from qgis.core import QgsProject

    plugin, first, second = two_stale
    project = QgsProject.instance()
    assert plugin._on_layers_removed in project.layersRemoved.slots

    del project._layers[first.id()]
    project.layersRemoved.emit([first.id()])
    (narrowed,) = _open_past_date_warnings(fake_iface)
    assert "second (2026-08-01)" in narrowed.text
    assert "first" not in narrowed.text
    assert first.id() not in plugin._source_watches

    del project._layers[second.id()]
    project.layersRemoved.emit([second.id()])
    assert _open_past_date_warnings(fake_iface) == []
    assert plugin._stale_named == set()
    assert plugin._source_watches == {}


def test_clearing_the_project_closes_its_past_date_warning(fake_iface, two_stale):
    from qgis.core import QgsProject

    QgsProject.instance().cleared.emit()
    assert _open_past_date_warnings(fake_iface) == []


def _plugin(fake_iface) -> LabelClientPlugin:
    plugin = LabelClientPlugin(fake_iface)
    plugin.initGui()
    plugin.registry = REGISTRY
    return plugin


def test_changing_valid_time_preserves_unsaved_edits_and_restores_controls(fake_iface, monkeypatch):
    plugin = _plugin(fake_iface)
    original_date = date(2026, 1, 1)
    plugin.settings.set_as_of(original_date)
    original_mechanism = plugin.settings.as_of_mechanism.value
    monkeypatch.setattr(layer_tools, "dirty_layers", lambda: [_FakeLayer([])])
    monkeypatch.setattr(
        layer_tools,
        "repoint_for",
        lambda *_args: pytest.fail("a dirty provider must never be replaced"),
    )
    restored_dates, restored_mechanisms = [], []
    plugin.dock.set_as_of = restored_dates.append
    plugin.dock.set_as_of_mechanism = restored_mechanisms.append
    plugin.dock.as_of = lambda: date(2026, 9, 1)

    plugin.apply_as_of()

    assert plugin.settings.as_of == original_date
    assert restored_dates == [original_date]
    assert restored_mechanisms == [original_mechanism]
    assert any("Save or discard" in text for _, text, _ in fake_iface.messages)
    plugin.unload()


def test_picker_default_does_not_claim_a_historical_view_until_one_was_loaded(fake_iface):
    plugin = _plugin(fake_iface)
    selected = "2026-09-01T12:00:00Z"
    plugin.settings.set_recorded_at(selected)
    captions = []
    plugin.dock.set_axes = captions.append
    plugin.dock.recorded_at = lambda: selected
    try:
        plugin._restore_settings()
        assert captions[-1] == ""
        plugin._refresh_axes(selected)
        assert "2026-09-01" in captions[-1]
        assert "Believed: now (live)" not in captions[-1]
        # Merely choosing a different date does not change the displayed view.
        plugin.dock.recorded_at = lambda: "2026-09-02T12:00:00Z"
        plugin._refresh_axes()
        assert "2026-09-01" in captions[-1]
        assert "2026-09-02" not in captions[-1]
    finally:
        plugin.unload()


def test_a_transaction_time_collection_checked_in_the_list_is_refused(fake_iface):
    """The populated-and-wrong failure, closed at the point somebody would cause it.

    That collection's view resolves at now() when no instant reaches it. Checking it in the
    collection list would produce a layer that loads, is full of features, is titled after a
    past-belief view, and shows the present. Recognised by the echo column rather than by
    id, because collection ids are a deployment's choice.
    """
    plugin = _plugin(fake_iface)
    believed = _FakeLayer(["label_id", "class_id", "recorded_at", "superseded"])

    assert plugin._refuse_unpinned_historical(believed, "some_collection") is True
    # Remembered on the way past, so the panel's own control does not have to ask later.
    assert plugin.settings.get("recorded_collection") == "some_collection"
    assert any("some_collection" in text for _, text, _ in fake_iface.messages)
    plugin.unload()


def test_an_ordinary_collection_is_loaded_normally(fake_iface):
    plugin = _plugin(fake_iface)
    live = _FakeLayer(["label_id", "class_id", "valid_from", "valid_to"])
    assert plugin._refuse_unpinned_historical(live, "some_collection") is False
    assert plugin.settings.get("recorded_collection") == ""
    plugin.unload()


def test_date_view_requires_all_geometry_collections_and_reports_provider_errors(
    fake_iface, monkeypatch
):
    """An old single-collection preference cannot omit points or lines."""
    from qgis_label_client.core.collections import Collection
    from qgis_label_client.core.errors import BackendError

    plugin = _plugin(fake_iface)
    plugin.settings.set("recorded_collection", "mixes_everything")

    def refuse(*_args, **_kwargs):
        raise AssertionError("An incomplete geometry set must be refused before loading")

    monkeypatch.setattr(layer_tools, "create_layer", refuse)
    plugin.open_recorded_view("2026-01-15T08:00:00Z")
    assert any("polygon, line and point" in text for _, text, _ in fake_iface.messages)

    plugin.collections = [
        Collection("label_asof_" + family, family) for family in ("polygon", "line", "point")
    ]

    def outage(*_args, **_kwargs):
        raise BackendError("HTTP 503", status=503)

    monkeypatch.setattr(layer_tools, "create_layer", outage)
    plugin.open_recorded_view("2026-01-15T08:00:00Z")
    assert any(
        "No date-view layers were added: HTTP 503" in text for _, text, _ in fake_iface.messages
    )
    plugin.unload()


@pytest.mark.parametrize("historical", [False, True], ids=["ground", "known"])
@pytest.mark.parametrize("fail_second", [False, True], ids=["complete", "second-provider-fails"])
def test_date_views_add_all_geometry_families_atomically_without_repointing_live_layers(
    fake_iface, monkeypatch, historical, fail_second
):
    from unittest.mock import Mock

    from qgis.core import Qgis, QgsProject

    from qgis_label_client import layertree
    from qgis_label_client.core.collections import Collection
    from qgis_label_client.core.errors import BackendError
    from qgis_label_client.core.tracks import Track

    plugin = _plugin(fake_iface)
    original_date = date(2026, 2, 3)
    plugin.settings.set_as_of(original_date)
    track = Track("dev", "dev-track-id")
    monkeypatch.setattr(plugin, "current_track", lambda: track)
    monkeypatch.setattr(plugin, "_warn_on_track_mismatch", Mock())
    monkeypatch.setattr(plugin, "_warn_if_writable", Mock())
    monkeypatch.setattr(layer_tools, "apply_registry", Mock())
    repoint = Mock()
    monkeypatch.setattr(layer_tools, "repoint_for", repoint)
    prefix = "label_asof_" if historical else "label_"
    families = ("polygon", "line", "point")
    plugin.collections = [Collection(prefix + family, family) for family in families]
    project = QgsProject.instance()
    existing = _FakeLayer([], {layer_tools.COLLECTION_PROPERTY: "label_polygon"})
    project._layers["existing"] = existing
    add_layer = Mock()
    monkeypatch.setattr(project, "addMapLayer", add_layer)
    import_group = Mock()
    new_import_group = Mock(return_value=import_group)
    monkeypatch.setattr(layertree, "new_import_group", new_import_group)
    created = []
    calls = []

    def create(settings, collection_id, title, registry, selected_track, **kwargs):
        calls.append((collection_id, settings.as_of, selected_track, kwargs))
        if fail_second and len(calls) == 2:
            raise BackendError("second collection unavailable", status=503)
        layer = Mock()
        layer.name.return_value = title
        created.append(layer)
        return layer

    monkeypatch.setattr(layer_tools, "create_layer", create)
    moment = "2026-01-15T08:00:00Z" if historical else "2026-01-15T00:00:00Z"
    try:
        if historical:
            plugin.open_recorded_view(moment)
        else:
            plugin.open_ground_view(moment)

        assert plugin.settings.as_of == original_date
        assert project.mapLayers() == {"existing": existing}
        assert existing.properties == {layer_tools.COLLECTION_PROPERTY: "label_polygon"}
        repoint.assert_not_called()
        if fail_second:
            assert len(calls) == 2
            add_layer.assert_not_called()
            new_import_group.assert_not_called()
            assert any(
                "No date-view layers were added" in text for _, text, _ in fake_iface.messages
            )
        else:
            assert [call[0] for call in calls] == [prefix + family for family in families]
            assert [call.args[0] for call in add_layer.call_args_list] == created
            assert [call.args[0] for call in import_group.addLayer.call_args_list] == created
            for layer, (_, valid_date, selected_track, options) in zip(created, calls, strict=True):
                assert valid_date == (None if historical else date(2026, 1, 15))
                assert selected_track is track
                assert options == {"recorded_at": moment if historical else "", "read_only": True}
                layer.setReadOnly.assert_called_once_with(True)
                layer.setAutoRefreshMode.assert_called_once_with(Qgis.AutoRefreshMode.Disabled)
                layer.temporalProperties.return_value.setIsActive.assert_called_once_with(False)
                layer.setCustomProperty.assert_any_call(layer_tools.DATE_VIEW_PROPERTY, True)
                layer.setCustomProperty.assert_any_call(
                    layer_tools.VALID_AT_PROPERTY, "" if historical else moment
                )
                layer.setCustomProperty.assert_any_call("cvi/read_only_view", True)
    finally:
        # This lightweight source fixture models only the properties exercised
        # above; remove it before the real unload path inspects QGIS layer types.
        project._layers.pop("existing", None)
        plugin.unload()


def test_a_malformed_instant_never_reaches_the_wire(fake_iface):
    """Refused before a request is made, and before a collection is even chosen.

    An instant the database's echo cannot match produces an empty layer, which reads as a
    backend outage rather than as a typo.
    """
    plugin = _plugin(fake_iface)
    plugin.open_recorded_view("last tuesday")
    assert any("last tuesday" in text for _, text, _ in fake_iface.messages)
    plugin.unload()


def test_the_menu_entry_sends_people_to_the_panel_rather_than_a_second_picker(fake_iface):
    # Two pickers for one axis is two places for the remembered default to live and two
    # chances for them to disagree about what UTC means.
    plugin = _plugin(fake_iface)
    plugin.request_recorded_view()
    assert any("'Labels as we have known on'" in text for _, text, _ in fake_iface.messages)
    plugin.unload()


def test_the_historical_view_is_wired_to_the_panel(fake_iface):
    plugin = _plugin(fake_iface)
    assert plugin.dock is not None
    assert plugin.open_recorded_view in plugin.dock.recordedViewRequested.slots
    assert plugin.open_ground_view in plugin.dock.groundViewRequested.slots
    plugin.unload()


def test_a_project_full_of_historical_layers_still_finds_no_label_layer(monkeypatch, fake_iface):
    # The QA tools must never run over a belief the team has since revised.
    plugin = _plugin(fake_iface)
    believed = _FakeLayer(["label_id", "class_id", "recorded_at", "superseded"])
    monkeypatch.setattr(layer_tools, "plugin_layers", lambda project=None: [believed])
    assert layer_tools.find_label_layer(REGISTRY) is None
    plugin.unload()


def test_a_future_instant_is_refused_by_the_controller_not_only_by_the_picker(fake_iface):
    """The panel is a view; the controller must not depend on a widget constraint.

    The picker's ceiling is set at Connect, so a Connect that failed leaves it unset -- and
    a future instant resolves to the CURRENT belief set, which is a full layer under a
    caption asserting something nobody has ever believed.
    """
    from datetime import datetime, timedelta, timezone

    plugin = _plugin(fake_iface)
    ahead = datetime.now(timezone.utc) + timedelta(days=30)
    plugin.open_recorded_view(ahead.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert any("in the future" in text for _, text, _ in fake_iface.messages)
    plugin.unload()


# --- which collections hold the labels --------------------------------------
#
# Labels are stored one collection per geometry type. Which ones those are is read from
# /collections at runtime, exactly as the class vocabulary is, and the plugin's own
# remembered setting is a hint about WHICH group -- never a compiled-in id.


def _connected(fake_iface, *collection_ids):
    from qgis_label_client.core.collections import Collection

    plugin = _plugin(fake_iface)
    plugin.collections = [
        Collection(collection_id=c, title=c, transactional=True) for c in collection_ids
    ]
    plugin._publish_backend_url = plugin.settings.api_base_url
    return plugin


def test_the_routes_come_from_the_collections_the_backend_listed(fake_iface):
    plugin = _connected(fake_iface, "label_polygon", "label_point", "labeled_extent")
    routes = plugin._label_routes()
    assert routes.collection_for("MultiPolygon") == "label_polygon"
    assert routes.collection_for("Point") == "label_point"
    plugin.unload()


def test_a_setting_stored_before_the_split_needs_no_migration(fake_iface):
    """The remembered collection is ``label``; the backend now serves ``label_*``.

    Matching by stem is what keeps the backend change from re-prompting every existing
    user at the exact moment they are about to publish irreversibly. If this breaks, the
    symptom is a dialog asking a question that was already answered.
    """
    plugin = _connected(fake_iface, "label_polygon", "label_point", "label_line")
    plugin.settings.set("label_collection", "label")
    routes = plugin._label_routes()
    assert routes.stem == "label"
    assert routes.collection_for("MultiLineString") == "label_line"
    plugin.unload()


def test_a_backend_this_cannot_read_falls_back_to_asking(monkeypatch, fake_iface):
    # Choosing a family resolves its geometry routes immediately, and refuses geometry
    # families that the selected destination does not offer.
    plugin = _connected(fake_iface, "capture_point", "capture_polygon", "annotation_point")
    monkeypatch.setattr(plugin, "_ask_label_collection", lambda *args: "annotation_point")
    routes = plugin._label_routes()
    assert routes.collection_for("Point") == "annotation_point"
    assert routes.collection_for("MultiPolygon") == ""
    plugin.unload()


def test_a_backend_this_cannot_read_and_nobody_answers_for_routes_nothing(monkeypatch, fake_iface):
    plugin = _connected(fake_iface, "capture_point", "capture_polygon", "annotation_point")
    monkeypatch.setattr(plugin, "_ask_label_collection", lambda *args: "")
    assert not plugin._label_routes()
    plugin.unload()


# A saved class-registry destination caused thousands of single-feature refusals.
# Keep the real collection topology here: all four typed families plus the registry.


def _bulk_capability(*ids):
    from qgis_label_client.core.bulk import BulkCapability

    return BulkCapability("v1/collections/{collectionId}/bulk", tuple(ids), 500, 1000000)


def test_bulk_destinations_replace_a_saved_registry_preference(fake_iface, monkeypatch):
    typed = ["label_point", "label_line", "label_polygon"]
    views = [
        f"label_{mode}_{family}"
        for mode in ("current", "asof", "history")
        for family in ("point", "line", "polygon")
    ]
    plugin = _connected(fake_iface, "label_class", *typed, *views, "labeled_extent")
    plugin.settings.set("label_collection", "label_class")
    plugin.bulk_capability = _bulk_capability(*typed)
    monkeypatch.setattr(plugin, "_ask_label_collection", lambda *_: pytest.fail("not ambiguous"))

    routes = plugin._label_routes()

    assert routes.collection_for("Point") == "label_point"
    assert routes.collection_for("MultiLineString") == "label_line"
    assert routes.collection_for("Polygon") == "label_polygon"
    assert routes.untyped == ""
    assert plugin.settings.get("label_collection") == "label"
    plugin.unload()


def test_choosing_a_typed_family_routes_all_its_siblings_on_the_first_run(fake_iface, monkeypatch):
    plugin = _connected(fake_iface, "one_point", "one_polygon", "two_point", "two_polygon")
    plugin.bulk_capability = _bulk_capability(*(c.collection_id for c in plugin.collections))
    monkeypatch.setattr(plugin, "_ask_label_collection", lambda *_: "two_point")
    routes = plugin._label_routes()
    assert routes.collection_for("Point") == "two_point"
    assert routes.collection_for("MultiPolygon") == "two_polygon"
    assert routes.collection_for("LineString") == ""
    plugin.unload()


@pytest.mark.parametrize("transactional", [None, False])
def test_unverified_collections_cannot_be_publish_destinations(fake_iface, transactional):
    from qgis_label_client.core.collections import Collection

    plugin = _connected(fake_iface)
    plugin.collections = [Collection("label_class", "Registry", transactional=transactional)]
    plugin.settings.set("label_collection", "label_class")
    assert not plugin._label_routes()
    assert any("verified upload destinations" in text for _, text, _ in fake_iface.messages)
    plugin.unload()


def test_bulk_collection_must_also_exist_in_the_connected_collection_list(fake_iface):
    plugin = _connected(fake_iface, "registry")
    plugin.bulk_capability = _bulk_capability("missing_point")
    assert not plugin._label_routes()
    plugin.unload()


def test_bulk_metadata_from_a_previous_backend_cannot_route_a_publish(fake_iface):
    plugin = _connected(fake_iface, "old_point")
    plugin.bulk_capability = _bulk_capability("old_point")
    plugin.settings.set("api_base_url", "https://different.example")
    assert not plugin._label_routes()
    assert any("Connect to this backend" in text for _, text, _ in fake_iface.messages)
    plugin.unload()


def test_explicit_legacy_write_metadata_still_supports_untyped_publish(fake_iface):
    plugin = _connected(fake_iface, "annotations-raw")
    plugin.settings.set("label_collection", "annotations-raw")
    routes = plugin._label_routes()
    assert routes.collection_for("Polygon") == "annotations-raw"
    assert plugin.settings.get("label_collection") == "annotations-raw"
    plugin.unload()


def test_bulk_discovery_failure_does_not_prevent_read_only_connection(monkeypatch):
    from qgis_label_client import client
    from qgis_label_client.core.errors import BackendError
    from qgis_label_client.plugin import _fetch_capabilities_or_empty

    def unavailable(*args, **kwargs):
        raise BackendError("unavailable", status=503)

    monkeypatch.setattr(client, "fetch_capabilities", unavailable)
    assert _fetch_capabilities_or_empty("https://example", "v1/capabilities", "", None) == {}


def test_bulk_discovery_keeps_server_limits_and_track(monkeypatch):
    from qgis_label_client import client
    from qgis_label_client.plugin import _fetch_capabilities_or_empty

    def capability(url, path, authcfg, feedback, track):
        assert track == "dev"
        return {
            "bulk_create": {
                "atomic": True,
                "collections": ["annotation_point"],
                "max_features": 200,
                "max_body_bytes": 50000,
            }
        }

    monkeypatch.setattr(client, "fetch_capabilities", capability)
    from qgis_label_client.core import bulk

    result = bulk.parse_capabilities(
        _fetch_capabilities_or_empty("https://example", "v1/capabilities", "", None, "dev")
    )
    assert result.collections == ("annotation_point",)
    assert result.max_features == 200
    assert result.max_body_bytes == 50000


def test_new_session_discards_previous_publish_destination_authority(fake_iface):
    plugin = _connected(fake_iface, "annotation_point")
    plugin.bulk_capability = _bulk_capability("annotation_point")
    plugin.bootstrap_style_supported = True
    plugin._advance_session()
    assert plugin.bulk_capability is None
    assert plugin.bootstrap_style_supported is False
    assert plugin._publish_backend_url == ""
    assert not plugin._label_routes()
    plugin.unload()


def test_publish_completion_updates_registry_even_when_result_dialog_not_visible(fake_iface):
    from qgis_label_client.core.bootstrapstyles import StyleResult
    from qgis_label_client.core.publish import PublishReport

    plugin = LabelClientPlugin(fake_iface)
    plugin.registry = REGISTRY
    from qgis_label_client.core.tracks import Track

    plugin.tracks = [Track("dev")]
    plugin.settings.set("track", "dev")
    report = PublishReport(
        style_results=[StyleResult("compound", "initialized", {"fill": "#95ff00"})]
    )
    plugin._on_published([], "label_polygon", report, "dev")
    assert plugin.registry.get("compound").style == {"fill": "#95ff00"}
    assert REGISTRY.get("compound").style != {"fill": "#95ff00"}
    plugin.unload()


@pytest.mark.parametrize("historical", [False, True])
@pytest.mark.parametrize("outcome", ["complete", "failed-provider", "changed-environment"])
def test_date_views_use_snapshot_classes_columns_and_one_import_group(
    fake_iface, monkeypatch, historical, outcome
):
    from unittest.mock import Mock

    from qgis_label_client import client, layertree
    from qgis_label_client.core.collections import Collection
    from qgis_label_client.core.errors import BackendError
    from qgis_label_client.core.tracks import Track

    plugin = _plugin(fake_iface)
    track = Track("dev", "dev-id")
    monkeypatch.setattr(plugin, "current_track", lambda: track)
    moment = "2026-01-15T00:00:00Z"
    view = "recorded" if historical else "ground"
    plugin.collections = [
        Collection("cl_live__polygon", "Live", class_layer={"temporal_views": True})
    ]
    snapshots = [
        Collection(
            f"cl_{name}__{family}",
            name,
            class_layer={
                "class_id": name,
                "family": family,
                "class_name": name,
                "snapshot_view": view,
                "snapshot_instant": moment,
                "native_add_field": True,
                "read_only": True,
            },
        )
        for name, family in [("retired", "polygon"), ("cable", "line"), ("unit", "point")]
    ]
    fetch = Mock(return_value=snapshots)
    monkeypatch.setattr(client, "fetch_class_layers", fetch)

    def run(description, work, succeeded):
        result = work(None)
        if outcome == "changed-environment":
            plugin._track_change_serial += 1
        succeeded(result)

    monkeypatch.setattr(plugin, "_run_read_task", run)
    configure = Mock()
    monkeypatch.setattr(layer_tools, "configure_class_columns", configure)
    monkeypatch.setattr(layer_tools, "apply_registry", Mock())
    monkeypatch.setattr(plugin, "_warn_on_track_mismatch", Mock())
    monkeypatch.setattr(plugin, "_warn_if_writable", Mock())
    group = Mock()
    make_group = Mock(return_value=group)
    add = Mock()
    monkeypatch.setattr(layertree, "new_import_group", make_group)
    monkeypatch.setattr(layertree, "add_collection_layer", add)
    created = []

    def create(*args, **kwargs):
        if outcome == "failed-provider" and created:
            raise BackendError("Snapshot unavailable")
        layer = Mock()
        created.append((layer, args, kwargs))
        return layer

    monkeypatch.setattr(layer_tools, "create_layer", create)
    try:
        plugin._open_date_layers(moment, historical=historical)
        assert fetch.call_args.kwargs == {"track": "dev", "view": view, "instant": moment}
        if outcome != "complete":
            make_group.assert_not_called()
            add.assert_not_called()
            return
        make_group.assert_called_once()
        assert len(created) == len(snapshots)
        assert configure.call_count == len(snapshots)
        assert add.call_count == len(snapshots)
        for (layer, args, kwargs), spec in zip(created, snapshots, strict=True):
            assert args[1] == spec.collection_id
            assert kwargs["class_metadata"] is spec.class_layer
            assert kwargs["read_only"] is True
            layer.setReadOnly.assert_called_with(True)
        assert all(call.kwargs["parent"] is group for call in add.call_args_list)
    finally:
        plugin.unload()
