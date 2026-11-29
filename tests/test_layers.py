"""Finding the plugin's own layers again, which is harder than it sounds.

The QA tools do not look up layers by collection name -- a deployment names its
collections whatever it likes -- so they look them up by the fields they expose. That
works only if the field sets actually discriminate, and one pair does not: the audit
collection carries the same ``label_id`` and ``class_id`` as the label collection.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from qgis_label_client import layers as layer_tools
from qgis_label_client.core import asof, expressions, tracks
from qgis_label_client.core.errors import BackendError, MixedGeometryError
from qgis_label_client.core.registry import parse_registry
from qgis_label_client.core.uri import build_oapif_uri

REGISTRY = parse_registry({"classes": [{"class_id": "alpha", "label_en": "Alpha"}]})


class _Field:
    def __init__(self, name: str) -> None:
        self._name = name

    def name(self) -> str:
        return self._name

    def providerType(self):  # noqa: N802
        return "OAPIF"


class _Fields(list):
    """A field list that can also answer indexOf, which QgsFields does."""

    def indexOf(self, name):  # noqa: N802 - Qt naming
        for i, field in enumerate(self):
            if field.name() == name:
                return i
        return -1


class _Feature:
    """One row, addressed by field index -- how verify_recorded_echo reads a value."""

    def __init__(self, values: list) -> None:
        self._values = values

    def attribute(self, index):
        return self._values[index]


class _FakeLayer:
    """Only what the layer helpers touch: a name, a field list, and custom properties."""

    def __init__(self, name: str, field_names: list[str]) -> None:
        self._name = name
        self._fields = _Fields(_Field(n) for n in field_names)
        self.rows: list[_Feature] = []
        self.properties: dict[str, str] = {}
        self.editable = False
        self.modified = False
        self.read_only = False
        self.abstract = ""

    def name(self) -> str:
        return self._name

    def providerType(self):  # noqa: N802
        return "OAPIF"

    def setName(self, name: str) -> None:  # noqa: N802
        self._name = name

    def fields(self) -> _Fields:
        return self._fields

    def getFeatures(self):  # noqa: N802 - Qt naming
        return list(self.rows)

    def customProperty(self, key, default=""):  # noqa: N802 - Qt naming
        return self.properties.get(key, default)

    def setCustomProperty(self, key, value):  # noqa: N802
        self.properties[key] = value

    def isEditable(self) -> bool:  # noqa: N802
        return self.editable

    def isModified(self) -> bool:  # noqa: N802
        return self.modified

    def setReadOnly(self, value: bool) -> None:  # noqa: N802
        self.read_only = value

    def setAbstract(self, text: str) -> None:  # noqa: N802
        self.abstract = text


LABEL_FIELDS = ["label_id", "class_id", "names", "attrs", "valid_from", "valid_to"]
AUDIT_FIELDS = ["history_id", "label_id", "operation", "changed", "actor", "class_id"]
EXTENT_FIELDS = ["extent_id", "class_id", "completeness", "caveat"]


@pytest.mark.parametrize(
    "title,expected",
    [("Cooling Unit", "CVI Cooling Unit"), ("CVI Labels", "CVI Labels"), ("CVI", "CVI")],
)
def test_generated_layer_title_has_exactly_one_cvi_prefix(title, expected):
    assert layer_tools.plugin_layer_title(title) == expected


@pytest.mark.parametrize("readonly", [False, True])
def test_existing_generated_class_title_is_prefixed_without_touching_data(readonly):
    import json

    suffix = " (read only)" if readonly else ""
    layer = _FakeLayer("Cooling Unit" + suffix, LABEL_FIELDS)
    layer.properties["cvi/class_layer"] = json.dumps({"class_name": "Cooling Unit"})
    layer.properties["cvi/read_only_view"] = readonly
    assert layer_tools.refresh_plugin_layer_title(layer)
    assert layer.name() == "CVI Cooling Unit" + suffix
    assert not layer_tools.refresh_plugin_layer_title(layer)
    assert [field.name() for field in layer.fields()] == LABEL_FIELDS


def test_custom_layer_name_is_preserved_after_generated_name_is_recorded():
    layer = _FakeLayer("My inspection notes", LABEL_FIELDS)
    layer.properties[layer_tools.GENERATED_NAME_PROPERTY] = "CVI Cooling Unit"
    assert not layer_tools.refresh_plugin_layer_title(layer, "Cooling Unit")
    assert layer.name() == "My inspection notes"


def test_legacy_custom_class_name_is_not_replaced_using_an_advertised_title():
    layer = _FakeLayer("Units to inspect tomorrow", LABEL_FIELDS)
    assert not layer_tools.refresh_plugin_layer_title(layer, "Cooling Unit")
    assert layer.name() == "Units to inspect tomorrow"


def test_generated_prefix_keeps_pending_edits_status_suffix():
    layer = _FakeLayer("Cooling Unit [Unpushed: 2]", LABEL_FIELDS)
    layer.properties["cvi/pending_state"] = "pending"
    assert layer_tools.refresh_plugin_layer_title(layer, "Cooling Unit")
    assert layer.name() == "CVI Cooling Unit [Unpushed: 2]"
    assert layer.properties["cvi/pending_original_name"] == "CVI Cooling Unit"


def test_class_provider_options_replace_existing_uri_values(monkeypatch):
    import json

    class AppendingUri:
        """QgsDataSourceUri.setParam appends; it does not replace old values."""

        def __init__(self, source):
            self.values = json.loads(source)

        def removeParam(self, key):  # noqa: N802
            self.values.pop(key, None)

        def setParam(self, key, value):  # noqa: N802
            self.values.setdefault(key, []).append(value)

        def hasParam(self, key):  # noqa: N802
            return key in self.values

        def param(self, key):
            return self.values[key][0]

        def uri(self, _expand_auth):
            return json.dumps(self.values)

    monkeypatch.setattr(layer_tools, "QgsDataSourceUri", AppendingUri)
    old = json.dumps({"removeUnusedFields": ["0"], "cviReadOnly": ["0"]})
    assert json.loads(layer_tools.class_provider_uri(old, remove_unused=True, read_only=True)) == {
        "removeUnusedFields": ["1"],
        "cviReadOnly": ["1"],
    }
    layer = SimpleNamespace(
        providerType=lambda: layer_tools.CLASS_PROVIDER,
        dataProvider=lambda: SimpleNamespace(
            dataSourceUri=lambda: json.dumps({"localFields": ["current"], "cviReadOnly": ["1"]})
        ),
    )
    stale_source = json.dumps({"localFields": ["old"], "cviReadOnly": ["0"]})
    assert json.loads(layer_tools._preserve_class_options(layer, stale_source)) == {
        "localFields": ["current"],
        "cviReadOnly": ["1"],
    }


def _with_layers(monkeypatch, *layers):
    monkeypatch.setattr(layer_tools, "plugin_layers", lambda project=None: list(layers))


def test_the_audit_layer_is_not_mistaken_for_the_label_layer(monkeypatch):
    # Regression. label_history is keyed on the same label_id and carries the class_id of
    # each superseded state, so identity-and-class does not tell the two apart. Loading
    # both collections and picking the wrong one runs the coverage check over every
    # historical revision -- counting a label once per edit and classifying geometry that
    # is no longer on the map. mapLayers() order is not something the plugin controls, so
    # this has to be decided by the fields, not by luck.
    audit = _FakeLayer("audit", AUDIT_FIELDS)
    label = _FakeLayer("label", LABEL_FIELDS)
    _with_layers(monkeypatch, audit, label)
    assert layer_tools.find_label_layer(REGISTRY) is label

    # ...and in the other order, because that is exactly what varies.
    _with_layers(monkeypatch, label, audit)
    assert layer_tools.find_label_layer(REGISTRY) is label


def test_the_extent_layer_is_found_by_its_completeness_column(monkeypatch):
    extent = _FakeLayer("extent", EXTENT_FIELDS)
    _with_layers(monkeypatch, _FakeLayer("label", LABEL_FIELDS), extent)
    assert layer_tools.find_extent_layer(REGISTRY) is extent


def test_no_label_layer_loaded_is_none_rather_than_a_wrong_guess(monkeypatch):
    _with_layers(monkeypatch, _FakeLayer("audit", AUDIT_FIELDS))
    assert layer_tools.find_label_layer(REGISTRY) is None


# --- history tracks ---------------------------------------------------------
#
# What matters here is not isolation -- that is row-level security in the database, and
# nothing in this module implements it. What matters is that the track reaches the
# database at all, on requests the plugin never sees: QGIS's native provider makes the
# item reads and the Part 4 writes itself, so the track has to be in the layer's own data
# source or it is not sent.

from snapshot_fixtures import OTHER_TRACK, TRACK  # noqa: E402

from qgis_label_client.core.tracks import Track  # noqa: E402
from qgis_label_client.settings import PluginSettings  # noqa: E402

TRACKED_FIELDS = [*LABEL_FIELDS, "track_id"]


def _settings(**values) -> PluginSettings:
    settings = PluginSettings()
    settings.set("api_base_url", "https://api.example.org/oapif")
    for key, value in values.items():
        settings.set(key, value)
    return settings


def test_the_track_rides_on_every_provider_request_as_a_header():
    uri = layer_tools.build_layer_uri(_settings(), "label", REGISTRY, TRACK)
    assert f"http-header:X-Track='{TRACK.name}'" in uri


def test_the_landing_url_names_the_track_too_but_is_not_relied_on():
    # The weakest of the three routes: the provider builds item requests from the links
    # the server returns, so a landing-page query parameter can be dropped entirely.
    assert f"track={TRACK.name}" in layer_tools.landing_url(_settings(), TRACK)
    assert "track=" not in layer_tools.landing_url(_settings(), None)


def test_a_layer_uses_the_credential_stored_for_its_own_track():
    settings = _settings()
    settings.set_authcfg_by_track({"": "default1", TRACK.name: "tracked"})
    assert "authcfg='tracked'" in layer_tools.build_layer_uri(settings, "label", REGISTRY, TRACK)


def test_a_track_with_no_credential_of_its_own_falls_back_to_the_untracked_one():
    """The ordering problem, made harmless.

    Signing in happens BEFORE Connect -- you need a credential to discover what tracks
    exist -- so the common case is one credential stored under "" and used by every track.
    The track itself travels in the header, which does not depend on this.
    """
    settings = _settings()
    settings.set_authcfg_by_track({"": "default1"})
    uri = layer_tools.build_layer_uri(settings, "label", REGISTRY, TRACK)
    assert "authcfg='default1'" in uri
    assert f"http-header:X-Track='{TRACK.name}'" in uri


def test_the_canary_is_only_applied_to_layers_that_carry_a_track_id():
    """Filtering on a column a layer does not have makes the LAYER invalid.

    Several collections are shared between tracks by design -- the class registry
    describes both datasets, one GeoTIFF serves both -- so they have no track_id, and a
    filter on it would leave the annotator with no layer rather than an unfiltered one.
    """
    tracked = _FakeLayer("label", TRACKED_FIELDS)
    shared = _FakeLayer("capture", ["capture_id", "stac_id"])
    assert layer_tools.track_filter_for(tracked, TRACK, REGISTRY) is not None
    assert layer_tools.track_filter_for(shared, TRACK, REGISTRY) is None
    assert layer_tools.track_filter_for(tracked, None, REGISTRY) is None


def test_the_canary_clause_pins_the_layer_to_the_servers_own_value():
    clause = layer_tools.track_filter_for(_FakeLayer("label", TRACKED_FIELDS), TRACK, REGISTRY)
    uri = layer_tools.build_layer_uri(_settings(), "label", REGISTRY, TRACK, clause)
    # Redundant under RLS, and the whole point: if the track ever stops reaching the
    # database, app.track() falls back to the DEFAULT track and answers with somebody
    # else's polygons. With this the layer goes empty instead.
    #
    # The expression's own single quotes are backslash-escaped, because the whole filter
    # is itself a quoted URI value. Asserted literally rather than loosely: a filter that
    # loses its quoting is a layer QGIS refuses to open, and the message it gives names
    # neither the layer nor the cause.
    assert "filter='coalesce(\"track_id\", \\'\\') = \\'" + TRACK.track_id + "\\''" in uri


def test_a_project_saved_on_another_track_is_noticed_rather_than_redirected(monkeypatch):
    """The shared-.qgz case.

    A layer keeps talking to the track it was loaded from -- correctly, because the track
    is in its own data source. The only thing that could go wrong is nobody being told.
    """
    here = _FakeLayer("label", TRACKED_FIELDS)
    here.properties = {layer_tools.TRACK_PROPERTY: TRACK.name}
    elsewhere = _FakeLayer("label-other", TRACKED_FIELDS)
    elsewhere.properties = {layer_tools.TRACK_PROPERTY: "somewhere_else"}
    _with_layers(monkeypatch, here, elsewhere)

    strays = layer_tools.layers_on_other_tracks(TRACK)
    assert strays == [elsewhere]


def test_a_layer_loaded_before_tracks_existed_is_not_reported_as_a_stray(monkeypatch):
    # It records no track, so there is nothing to disagree with and nothing to say.
    untracked = _FakeLayer("label", LABEL_FIELDS)
    _with_layers(monkeypatch, untracked)
    assert layer_tools.layers_on_other_tracks(TRACK) == []


def test_switching_tracks_is_refused_while_edits_are_unsaved(monkeypatch):
    """setDataSource on a dirty layer discards the buffer with no prompt and no undo.

    Ten minutes of drawing would vanish because somebody changed a combo box, so the
    controller refuses; this is the query it refuses on.
    """
    clean = _FakeLayer("clean", TRACKED_FIELDS)
    dirty = _FakeLayer("dirty", TRACKED_FIELDS)
    dirty.editable = True
    dirty.modified = True
    _with_layers(monkeypatch, clean, dirty)
    assert layer_tools.dirty_layers() == [dirty]


def test_a_track_with_no_uuid_gets_the_header_but_no_canary():
    # The backend did not send an id, so there is nothing to filter on -- and an
    # always-false clause would be a worse answer than no check at all.
    nameless = Track(name="nameonly")
    uri = layer_tools.build_layer_uri(_settings(), "label", REGISTRY, nameless)
    assert "http-header:X-Track='nameonly'" in uri
    assert (
        layer_tools.track_filter_for(_FakeLayer("label", TRACKED_FIELDS), nameless, REGISTRY)
        is None
    )


def test_re_pointing_a_loaded_layer_keeps_the_canary_and_costs_one_round_trip(monkeypatch):
    """The as-of control and the track switch both go through here.

    The clause is worked out from the layer's EXISTING fields, before the source is
    swapped: the field set is the same collection either way, so re-pointing first and
    asking afterwards would be a second provider round trip for nothing. Getting this
    wrong the other way is worse -- ``repoint_layer`` rebuilds the provider, so an as-of
    change that forgot the clause would silently drop the canary.
    """
    calls = []
    monkeypatch.setattr(layer_tools, "repoint_layer", lambda layer, uri: calls.append(uri))
    layer = _FakeLayer("label", TRACKED_FIELDS)
    layer.properties = {layer_tools.COLLECTION_PROPERTY: "label"}
    layer.setCustomProperty = lambda key, value: layer.properties.__setitem__(key, value)

    layer_tools.repoint_for(layer, _settings(), REGISTRY, TRACK)

    assert len(calls) == 1
    assert TRACK.track_id in calls[0]
    assert layer.properties[layer_tools.TRACK_PROPERTY] == TRACK.name


# --- the transaction-time axis -----------------------------------------------
#
# A historical layer answers "what did the team believe at this instant" -- including
# labels deleted since. Three properties matter, and each one fails silently if it is
# wrong: the instant has to reach the database on every request the provider makes; a
# change on the OTHER axis must not quietly turn a historical layer into a live one; and
# the QA tools must never mistake one for the layer the annotator is working on.

from qgis_label_client.core import recorded  # noqa: E402

MOMENT = "2026-01-15T08:00:00Z"
ASOF_FIELDS = [
    *LABEL_FIELDS,
    "track_id",
    "asof_id",
    "belief_from",
    "belief_to",
    "superseded",
    "recorded_at",
]


def _landing_query(uri: str) -> dict[str, str]:
    """The query parameters on a data-source URI's `url=`, decoded."""
    landing = re.search(r"url='([^']*)'", uri).group(1)
    return {k: v[0] for k, v in parse_qs(urlparse(landing).query).items()}


def _historical(name: str = "believed", echo: object = "@" + MOMENT) -> _FakeLayer:
    """A loaded historical layer, serving `echo` in its recorded_at column.

    The default is what a correctly pinned layer answers with -- the instant it asked for,
    carrying the server's `@` marker. Pass something else to simulate the pin not arriving.
    """
    layer = _FakeLayer(name, ASOF_FIELDS)
    layer.properties = {
        layer_tools.COLLECTION_PROPERTY: "label_asof",
        layer_tools.RECORDED_AT_PROPERTY: MOMENT,
        layer_tools.TRACK_PROPERTY: TRACK.name,
    }
    values = [None] * len(ASOF_FIELDS)
    values[ASOF_FIELDS.index("recorded_at")] = echo
    layer.rows = [_Feature(values)]
    return layer


def test_a_live_layer_built_with_a_saved_date_is_found_by_its_source():
    saved = _settings(as_of_enabled=True, as_of_date="2026-09-22")
    layer = _FakeLayer("Saved layer", LABEL_FIELDS)
    layer.source = lambda: layer_tools.build_layer_uri(saved, "label", REGISTRY, TRACK)
    assert layer_tools.saved_valid_time_of(layer).startswith("2026-09-22")


def test_a_live_layer_built_with_the_cql2_date_mechanism_is_found_by_its_filter():
    # That mechanism put the date in the source's filter, and left the URL without one.
    saved = _settings(as_of_enabled=True, as_of_date="2026-09-22", as_of_mechanism="cql2")
    uri = layer_tools.build_layer_uri(saved, "label", REGISTRY, TRACK)
    assert "datetime=" not in uri
    escaped = _FakeLayer("Saved layer", LABEL_FIELDS)
    escaped.source = lambda: uri
    bare = _FakeLayer("Saved layer", LABEL_FIELDS)
    bare.source = lambda: "filter='" + asof.cql2_filter(date(2026, 9, 22)) + "'"
    for layer in (escaped, bare):
        assert layer_tools.saved_valid_time_of(layer).startswith("2026-09-22")


def _filtered(expression: str) -> _FakeLayer:
    layer = _FakeLayer("Survey", TRACKED_FIELDS)
    uri = build_oapif_uri(
        landing_url="https://api.example.org/oapif/", collection_id="label", cql_filter=expression
    )
    layer.source = lambda: uri
    return layer


def test_the_cql2_date_is_found_before_the_clauses_the_plugin_ands_after_it():
    # Tracked layers got a canary after it, in its old and current forms, and a split mixed
    # collection a geometry family too.
    clause = asof.cql2_filter(date(2026, 9, 22))
    canary = tracks.canary_filter(TRACK)
    old_canary = expressions.equals("track_id", TRACK.track_id)
    family = expressions.equals("geom_family", "Polygon")
    for after in ((canary,), (old_canary,), (canary, family), (family,)):
        layer = _filtered(expressions.all_of(clause, *after))
        assert layer_tools.saved_valid_time_of(layer).startswith("2026-09-22")


def test_a_filter_the_analyst_added_conditions_to_still_asks_for_the_retired_date():
    # Layer > Filter... edits the same `filter` and opens on the plugin's clause, so adding a
    # condition there is the usual edit. The layer still hides labels valid after the date,
    # and adding its collection again must not be skipped.
    clause = asof.cql2_filter(date(2026, 1, 1))
    canary = tracks.canary_filter(TRACK)
    for expression in (
        f"{clause} AND \"class_id\" = 'alpha'",
        f"\"class_id\" = 'alpha' AND ({clause})",
        f"({clause}) AND (\"names\" LIKE '%depot%')",
        f"{expressions.all_of(clause, canary)} and \"class_id\" = 'alpha'",
        f"(({clause})) AND (\"class_id\" = 'alpha' AND \"names\" <> '')",
        # An OR or a bracket inside a string or a quoted name is text, not structure.
        f"({clause}) AND (\"names\" LIKE '% or (%')",
        f"({clause}) AND (\"or (\" = 'x')",
    ):
        assert layer_tools.saved_valid_time_of(_filtered(expression)).startswith("2026-01-01")


def test_a_date_clause_under_an_or_or_a_not_is_the_analysts_own_filter():
    # There the clause no longer holds the layer to that date.
    clause = asof.cql2_filter(date(2026, 1, 1))
    lower, upper = clause.split(" AND ", 1)
    later_upper = asof.cql2_filter(date(2026, 2, 1)).split(" AND ", 1)[1]
    for expression in (
        f'({clause}) OR ("valid_to" IS NULL)',
        f"\"class_id\" = 'alpha' OR {clause}",
        f"NOT ({clause})",
        f"({clause} OR \"class_id\" = 'alpha') AND \"names\" <> ''",
        f"NOT {lower} AND {upper}",
        # Half of the clause, or its halves at two different instants.
        lower,
        f"{lower} AND {later_upper}",
    ):
        assert layer_tools.saved_valid_time_of(_filtered(expression)) == ""


def test_a_historical_layer_re_pointed_by_the_retired_date_is_found():
    # The legacy apply re-pointed historical layers too, so their URL carries both instants.
    for mechanism in ("datetime", "cql2"):
        settings = _settings(as_of_enabled=True, as_of_date="2026-09-22", as_of_mechanism=mechanism)
        uri = layer_tools.build_layer_uri(
            settings, "label_asof", REGISTRY, TRACK, recorded_at=MOMENT
        )
        believed = _historical()
        believed.source = lambda uri=uri: uri
        assert layer_tools.saved_valid_time_of(believed).startswith("2026-09-22")


def test_current_layers_dated_views_and_undated_historical_layers_are_not_reported():
    # Settings share one store, as in QGIS, so each URI is built with its date stated.
    dated = layer_tools.build_layer_uri(
        _settings(as_of_enabled=True, as_of_date="2026-09-22"), "label", REGISTRY, TRACK
    )
    present = layer_tools.build_layer_uri(
        _settings(as_of_enabled=False, as_of_date=""), "label", REGISTRY, TRACK
    )
    pinned = layer_tools.build_layer_uri(
        _settings(as_of_enabled=False, as_of_date=""),
        "label_asof",
        REGISTRY,
        TRACK,
        recorded_at=MOMENT,
    )
    current = _FakeLayer("current", LABEL_FIELDS)
    current.source = lambda: present
    ground = _FakeLayer("ground date", LABEL_FIELDS)
    ground.properties[layer_tools.DATE_VIEW_PROPERTY] = True
    ground.source = lambda: dated
    believed = _historical()
    believed.source = lambda: pinned
    for layer in (current, ground, believed):
        assert layer_tools.saved_valid_time_of(layer) == ""


def test_a_stale_layer_is_marked_once_and_a_re_point_clears_the_mark(monkeypatch):
    # Re-adding the collection puts a fresh layer beside it under the same name; the mark
    # tells them apart. A re-point builds the source without the date, so the mark goes.
    dated = layer_tools.build_layer_uri(
        _settings(as_of_enabled=True, as_of_date="2026-09-22"), "label", REGISTRY, TRACK
    )
    layer = _FakeLayer("CVI Points", LABEL_FIELDS)
    layer.properties = {layer_tools.COLLECTION_PROPERTY: "label"}
    layer.source = lambda: dated
    moment = layer_tools.saved_valid_time_of(layer)
    layer_tools.mark_past_date(layer, moment)
    layer_tools.mark_past_date(layer, moment)
    assert layer.name() == "[Past date 2026-09-22] CVI Points"
    assert layer_tools.without_past_date_mark(layer.name()) == "CVI Points"

    # Still asking for the date: the mark stays.
    layer_tools.unmark_past_date(layer)
    assert layer.name() == "[Past date 2026-09-22] CVI Points"

    def repoint(target, uri):
        target.source = lambda: uri

    monkeypatch.setattr(layer_tools, "repoint_layer", repoint)
    layer_tools.repoint_for(layer, _settings(as_of_enabled=False, as_of_date=""), REGISTRY, TRACK)
    assert layer_tools.saved_valid_time_of(layer) == ""
    assert layer.name() == "CVI Points"


def test_only_a_mark_at_the_start_of_a_name_counts_or_is_removed():
    # The warning says the old layers' names start with the mark. The same text inside a
    # name the analyst chose is theirs: no proof of a mark, and not to be stripped.
    chosen = "Survey [Past date check] Points"
    dated = layer_tools.build_layer_uri(
        _settings(as_of_enabled=True, as_of_date="2026-09-22"), "label", REGISTRY, TRACK
    )
    present = layer_tools.build_layer_uri(
        _settings(as_of_enabled=False, as_of_date=""), "label", REGISTRY, TRACK
    )
    stale = _FakeLayer(chosen, LABEL_FIELDS)
    stale.source = lambda: dated
    layer_tools.mark_past_date(stale, layer_tools.saved_valid_time_of(stale))
    assert stale.name() == f"[Past date 2026-09-22] {chosen}"
    assert layer_tools.without_past_date_mark(stale.name()) == chosen
    assert layer_tools.without_past_date_mark(chosen) == chosen

    current = _FakeLayer(chosen, LABEL_FIELDS)
    current.source = lambda: present
    layer_tools.unmark_past_date(current)
    assert current.name() == chosen


def test_the_instant_rides_on_the_landing_url_because_headers_do_not_arrive():
    """THE regression that made this feature not work at all, guarded.

    QGIS 3.44's OAPIF provider drops the URI's `http-header:` parameters -- captured against
    a bare listener, none of three headers reached the wire -- so a header-only pin never
    arrived and every historical layer quietly answered as of now(). A landing-URL query
    parameter does survive, onto every request the provider builds bar the OPTIONS probe.
    """
    uri = layer_tools.build_layer_uri(
        _settings(), "label_asof", REGISTRY, TRACK, recorded_at=MOMENT
    )
    # Percent-encoded, because it is a query parameter and `:` is reserved. Asserted
    # through a parse rather than as a literal, so the test is about the value the server
    # receives rather than about how urlencode happens to spell it.
    assert _landing_query(uri)["recorded_at"] == MOMENT
    # The header is still sent: it costs one parameter, it is what curl and the viewer use,
    # and a build that starts honouring it would just be saying the same thing twice.
    assert f"http-header:X-Recorded-At='{MOMENT}'" in uri
    assert f"http-header:X-Track='{TRACK.name}'" in uri


def test_a_live_layer_sends_no_instant_at_all():
    uri = layer_tools.build_layer_uri(_settings(), "label", REGISTRY, TRACK)
    assert "X-Recorded-At" not in uri
    assert "recorded_at=" not in uri


@pytest.mark.parametrize("view,axis", [("ground", "datetime"), ("recorded", "recorded_at")])
def test_class_snapshot_uri_has_only_its_own_time_axis(view, axis):
    settings = _settings(as_of_enabled=True, as_of_date="2026-02-20")
    uri = layer_tools.build_layer_uri(
        settings,
        "cl_campus__polygon",
        REGISTRY,
        TRACK,
        snapshot_view=view,
        snapshot_instant=MOMENT,
    )
    assert _landing_query(uri) == {"track": TRACK.name, "view": view, axis: MOMENT}


@pytest.mark.parametrize("view,axis", [("ground", "datetime"), ("recorded", "recorded_at")])
def test_saved_class_snapshot_repoint_keeps_pin_and_readonly(monkeypatch, view, axis):
    import json

    layer = _historical() if view == "recorded" else _FakeLayer("ground date", LABEL_FIELDS)
    layer.providerType = lambda: layer_tools.CLASS_PROVIDER
    layer.properties.update(
        {
            layer_tools.COLLECTION_PROPERTY: "cl_campus__polygon",
            layer_tools.DATE_VIEW_PROPERTY: True,
            layer_tools.VALID_AT_PROPERTY: MOMENT if view == "ground" else "",
            "cvi/read_only_view": True,
            "cvi/class_layer": json.dumps(
                {"snapshot_view": view, "snapshot_instant": MOMENT, "class_id": "campus"}
            ),
        }
    )
    calls = []
    monkeypatch.setattr(layer_tools, "repoint_layer", lambda _layer, uri: calls.append(uri))
    layer_tools.repoint_for(
        layer, _settings(as_of_enabled=True, as_of_date="2026-03-01"), REGISTRY, TRACK
    )
    assert _landing_query(calls[0]) == {"track": TRACK.name, "view": view, axis: MOMENT}
    assert layer.read_only


@pytest.mark.parametrize("view,axis", [("ground", "datetime"), ("recorded", "recorded_at")])
def test_class_snapshot_uses_readonly_native_provider(monkeypatch, view, axis):
    from qgis_label_client import classprovider

    layer = _historical() if view == "recorded" else _FakeLayer("ground date", LABEL_FIELDS)
    layer.providerType = lambda: layer_tools.CLASS_PROVIDER
    layer.isValid = lambda: True
    refresh = []
    layer.setAutoRefreshMode = refresh.append
    created = []
    readonly = []

    def construct(uri, name, provider):
        created.append((uri, name, provider))
        return layer

    monkeypatch.setattr(layer_tools, "QgsVectorLayer", construct)
    monkeypatch.setattr(classprovider, "register_provider", lambda: None)

    def configure_uri(uri, **kwargs):
        readonly.append(kwargs["read_only"])
        return uri

    monkeypatch.setattr(layer_tools, "class_provider_uri", configure_uri)
    monkeypatch.setattr(layer_tools, "configure_historical_layer", lambda *args: None)
    result = layer_tools.create_layer(
        _settings(),
        "cl_campus__polygon",
        "Campus (read only)",
        REGISTRY,
        TRACK,
        class_metadata={
            "snapshot_view": view,
            "snapshot_instant": MOMENT,
            "native_add_field": True,
            "read_only": True,
            "class_id": "campus",
        },
    )
    assert result is layer
    assert created[0][2] == layer_tools.CLASS_PROVIDER
    assert _landing_query(created[0][0]) == {"track": TRACK.name, "view": view, axis: MOMENT}
    assert readonly == [True]
    assert layer.read_only and layer_tools.is_date_view(layer)
    assert refresh == [layer_tools.Qgis.AutoRefreshMode.Disabled]
    assert layer_tools.class_layer_metadata(layer)["snapshot_instant"] == MOMENT


def test_a_correctly_pinned_layer_passes_the_echo_check():
    layer_tools.verify_recorded_echo(_historical(), MOMENT, REGISTRY)


def test_the_echo_check_catches_a_pin_that_did_not_arrive():
    """The failure this closes is the POPULATED one, and it was observed live.

    v_label_asof falls back to now() when no instant reaches it, so a pin that goes missing
    answers a January request with today's data under a layer named for January. The view
    echoes the instant it actually resolved at; comparing that to what was asked for is the
    detector.
    """
    layer = _historical(echo="@2026-08-25T14:39:11Z")
    with pytest.raises(BackendError) as err:
        layer_tools.verify_recorded_echo(layer, MOMENT, REGISTRY)
    # It names BOTH instants. A message saying only "mismatch" leaves the reader unable to
    # tell a lost pin from a clock skew from a stale layer.
    assert MOMENT in str(err.value)
    assert "2026-08-25T14:39:11Z" in str(err.value)


def test_the_echo_check_accepts_the_server_marker_being_absent_or_a_date():
    """Tolerant about the SHAPE, strict about the INSTANT.

    The echo is a value the server chose, read back through whatever type QGIS decided the
    column had. An older backend sends no `@`; a QGIS that types the column as a date hands
    back a datetime. Both still answer the only question being asked.
    """
    layer_tools.verify_recorded_echo(_historical(echo=MOMENT), MOMENT, REGISTRY)
    layer_tools.verify_recorded_echo(
        _historical(echo=datetime(2026, 1, 15, 8, 0, tzinfo=timezone.utc)), MOMENT, REGISTRY
    )


def test_the_echo_check_is_silent_where_it_has_nothing_to_check():
    # No column, no pin, and no rows. The last one matters: a historical view legitimately
    # has no rows before the first label was drawn, and an empty layer cannot mislead
    # anybody about what the team believed.
    layer_tools.verify_recorded_echo(_FakeLayer("label", LABEL_FIELDS), MOMENT, REGISTRY)
    layer_tools.verify_recorded_echo(_historical(), "", REGISTRY)
    empty = _historical()
    empty.rows = []
    layer_tools.verify_recorded_echo(empty, MOMENT, REGISTRY)


def test_the_echo_is_never_a_layer_filter():
    """It was one, and QGIS compiled it onto the WRONG AXIS.

    QGIS types an OAPIF property by sniffing its value, so the unprefixed instant arrived as
    a DateTime field and `"recorded_at" = '...'` compiled to `?datetime=` -- valid time. The
    canary verified nothing, a deliberately wrong one still returned features, and the
    layer's Temporal Controller was pinned to one valid instant as a side effect.
    """
    uri = layer_tools.build_layer_uri(
        _settings(), "label_asof", REGISTRY, TRACK, recorded_at=MOMENT
    )
    assert 'recorded_at" =' not in uri
    assert "filter=" not in uri


def test_the_track_canary_still_survives_on_a_historical_layer(monkeypatch):
    # track_id is a UUID, which QGIS types as a string, so a filter on it stays a filter.
    calls = []
    monkeypatch.setattr(layer_tools, "repoint_layer", lambda layer, uri: calls.append(uri))
    layer = _historical()

    layer_tools.repoint_for(layer, _settings(), REGISTRY, TRACK)

    assert len(calls) == 1
    assert TRACK.track_id in calls[0]
    assert MOMENT in calls[0]


def test_a_track_switch_does_not_quietly_turn_a_historical_layer_into_a_live_one(monkeypatch):
    """THE regression this axis is most exposed to.

    Every caller of repoint_for is changing some other axis -- the track, or the valid-time
    as-of -- and would have to remember to carry this one through. Forgetting produces a
    layer with an unchanged name, unchanged styling and present-day data. So the instant is
    read back off the layer rather than passed in, and it cannot be forgotten.
    """
    calls = []
    monkeypatch.setattr(layer_tools, "repoint_layer", lambda layer, uri: calls.append(uri))
    layer = _historical()

    layer_tools.repoint_for(layer, _settings(), REGISTRY, OTHER_TRACK)

    assert _landing_query(calls[0])["recorded_at"] == MOMENT
    assert OTHER_TRACK.track_id in calls[0]
    assert layer.properties[layer_tools.RECORDED_AT_PROPERTY] == MOMENT


def test_re_pointing_re_applies_the_read_only_hold(monkeypatch):
    # setDataSource rebuilds the provider, and QGIS recomputes a layer's read-only state
    # from the new provider's capabilities when it does. Without re-applying, a track switch
    # would hand back an editable view of a past belief.
    monkeypatch.setattr(layer_tools, "repoint_layer", lambda layer, uri: None)
    layer = _historical()
    layer.read_only = False

    layer_tools.repoint_for(layer, _settings(), REGISTRY, TRACK)

    assert layer.read_only is True
    assert "believed" in layer.abstract.lower()


def test_a_live_layer_is_not_marked_read_only_by_a_re_point(monkeypatch):
    monkeypatch.setattr(layer_tools, "repoint_layer", lambda layer, uri: None)
    layer = _FakeLayer("label", TRACKED_FIELDS)
    layer.properties = {layer_tools.COLLECTION_PROPERTY: "label"}

    layer_tools.repoint_for(layer, _settings(), REGISTRY, TRACK)

    assert layer.read_only is False


def test_a_historical_layer_is_never_mistaken_for_the_layer_being_worked_on(monkeypatch):
    """It carries label_id and class_id, exactly as the live collection does.

    Picking it would run the coverage check, the history dialog and the selection they
    drive over a belief the team has since revised -- including labels deleted long ago --
    with nothing on screen to say so. Worse than picking the audit layer, and just as
    silent, because mapLayers() order is not something the plugin controls.
    """
    believed = _historical()
    live = _FakeLayer("label", LABEL_FIELDS)
    _with_layers(monkeypatch, believed, live)
    assert layer_tools.find_label_layer(REGISTRY) is live

    # ...and in the other order, because that is exactly what varies.
    _with_layers(monkeypatch, live, believed)
    assert layer_tools.find_label_layer(REGISTRY) is live


def test_a_historical_layer_alone_yields_no_label_layer_rather_than_itself(monkeypatch):
    _with_layers(monkeypatch, _historical())
    assert layer_tools.find_label_layer(REGISTRY) is None


def test_a_deployment_that_renames_the_echo_column_is_still_covered(monkeypatch):
    """Two independent exclusions, because they fail in different circumstances.

    The field-name test comes from the registry, so it follows a renamed column. The
    property test holds even for a deployment whose historical view exposes entirely
    different columns, because the plugin stamped that property itself.
    """
    exotic = _FakeLayer("believed", [*LABEL_FIELDS, "resolved_at"])
    exotic.properties = {
        layer_tools.COLLECTION_PROPERTY: "elsewhere",
        layer_tools.RECORDED_AT_PROPERTY: MOMENT,
    }
    _with_layers(monkeypatch, exotic)
    assert layer_tools.find_label_layer(REGISTRY) is None


def test_the_collection_list_does_not_treat_a_historical_layer_as_already_loaded(monkeypatch):
    # Otherwise a historical layer occupies its collection's slot and the live one becomes
    # unloadable -- silently, by a `continue`.
    believed = _historical()
    live = _FakeLayer("label", TRACKED_FIELDS)
    live.properties = {layer_tools.COLLECTION_PROPERTY: "label"}
    _with_layers(monkeypatch, believed, live)

    assert layer_tools.live_layers() == [live]
    assert layer_tools.historical_layers() == [believed]


def test_two_historical_layers_at_different_instants_coexist(monkeypatch):
    """The case the header-versus-query decision turns on.

    An http-header: parameter lives in each layer's own data source, so two views of two
    different beliefs are two ordinary layers rather than a mode somebody has to toggle.
    """
    january = _historical("january")
    june = _historical("june")
    june.properties = dict(june.properties)
    june.properties[layer_tools.RECORDED_AT_PROPERTY] = "2026-06-01T00:00:00Z"
    _with_layers(monkeypatch, january, june)

    instants = {layer_tools.recorded_at_of(layer) for layer in layer_tools.historical_layers()}
    assert instants == {MOMENT, "2026-06-01T00:00:00Z"}


def test_a_layer_knows_which_belief_it_shows_after_a_project_reload():
    # The custom property is what makes a .qgz reopen on the instant it was saved with,
    # rather than on whatever a setting happens to say.
    assert layer_tools.recorded_at_of(_historical()) == MOMENT
    assert layer_tools.is_historical(_historical())
    assert layer_tools.recorded_at_of(_FakeLayer("label", LABEL_FIELDS)) == ""
    assert not layer_tools.is_historical(_FakeLayer("label", LABEL_FIELDS))


def test_the_echo_column_names_a_historical_collection_without_knowing_its_id():
    # Collection ids are a deployment's choice, exactly as class names are.
    assert recorded.exposes_recorded_axis(ASOF_FIELDS, REGISTRY.fields)
    assert not recorded.exposes_recorded_axis(LABEL_FIELDS, REGISTRY.fields)


# --- one label layer per geometry type --------------------------------------
#
# Labels are served as one collection per geometry type, because QGIS infers a layer's
# geometry by sampling features and an empty untyped collection samples as nothing --
# which hides every digitizing tool behind "Add Record". The consequence up here is that
# "the label layer" is now two or three layers, and anything that took the first of them
# silently answers its question about a fraction of the data.


def test_every_label_layer_is_found_not_just_the_first(monkeypatch):
    """The coverage check runs over all of them or it lies.

    Checking only the first would examine the polygons, say nothing about the 872 cooling
    units it never read, and report a clean project. A partial check is worse than none:
    its silence is believed.
    """
    polygons = _FakeLayer("label_polygon", LABEL_FIELDS)
    points = _FakeLayer("label_point", LABEL_FIELDS)
    lines = _FakeLayer("label_line", LABEL_FIELDS)
    _with_layers(monkeypatch, polygons, points, lines)

    assert layer_tools.find_label_layers(REGISTRY) == [polygons, points, lines]
    # And the singular helper still answers with the first of them, for the callers whose
    # question really is about one layer.
    assert layer_tools.find_label_layer(REGISTRY) is polygons


def test_the_audit_layer_is_excluded_from_the_plural_lookup_too(monkeypatch):
    # The exclusions matter MORE with several genuine label layers, not less: "the first
    # match" no longer accidentally protects against also matching label_history.
    label = _FakeLayer("label_point", LABEL_FIELDS)
    _with_layers(monkeypatch, _FakeLayer("audit", AUDIT_FIELDS), label)
    assert layer_tools.find_label_layers(REGISTRY) == [label]


# --- symbols that match the layer, not the class ----------------------------


class _SymbolKind:
    """Stands in for one of the three QGIS symbol classes, and says which it is."""

    def __init__(self, kind: str) -> None:
        self.kind = kind

    def createSimple(self, _properties):  # noqa: N802 - Qt naming
        return self.kind


@pytest.fixture
def _symbol_kinds(monkeypatch):
    for name, kind in (
        ("QgsMarkerSymbol", "marker"),
        ("QgsLineSymbol", "line"),
        ("QgsFillSymbol", "fill"),
    ):
        monkeypatch.setattr(layer_tools, name, _SymbolKind(kind))


def test_a_class_of_another_geometry_still_gets_a_symbol_the_layer_can_draw(_symbol_kinds):
    """A point layer carries a category for the polygon classes, and must draw them.

    All classes live in one table with a class_id column, so the categorized renderer
    covers the whole registry on every label layer -- including, now, layers of a
    different geometry from the class. QGIS draws NOTHING for a category whose symbol type
    does not match the layer, and dropping the category instead would be the same
    invisibility by another route. A marker in the polygon class's own colours is both
    drawable and recognisable.
    """
    polygon_class = parse_registry(
        {"classes": [{"class_id": "beta", "label_en": "Beta", "geom_type": "MultiPolygon"}]}
    ).get("beta")

    assert layer_tools._symbol_for(polygon_class) == "fill"
    assert layer_tools._symbol_for(polygon_class, geom_type="Point") == "marker"
    assert layer_tools._symbol_for(polygon_class, geom_type="LineString") == "line"


def test_a_layer_whose_geometry_qgis_cannot_spell_falls_back_to_the_class(_symbol_kinds):
    # An untyped collection with nothing in it to sample is exactly this case, and it is
    # the state the geometry split exists to get out of -- so the styling has to degrade
    # rather than raise while a deployment is still in it.
    alpha = REGISTRY.get("alpha")
    assert layer_tools._symbol_for(alpha, geom_type="") == layer_tools._symbol_for(alpha)


# ── the fields an analyst must not be invited to fill in ─────────────────────


def test_the_feature_id_is_not_an_editable_box() -> None:
    """`id` rendered as an empty editable field that TOOK FOCUS on every new polygon.

    It is the OAPIF feature id -- a surrogate bigint, GENERATED ALWAYS AS IDENTITY --
    so there is no correct value to type. It is deliberately absent from the
    collection's `immutable_properties` (it is the feature id, not a property), so
    nothing upstream was marking it and the first thing an analyst saw on every new
    feature was a required-looking field with no answer.
    """
    from qgis_label_client.layers import SERVER_ASSIGNED_FIELDS

    assert "id" in SERVER_ASSIGNED_FIELDS


def test_provenance_columns_are_locked_too() -> None:
    """Who edited a label and when is recorded BY the server, from the verified identity.

    These usually arrive read-only from the provider already; locking them in the form
    costs nothing and means the form is right against a deployment that has not
    configured that.
    """
    from qgis_label_client.layers import SERVER_ASSIGNED_FIELDS

    for name in ("recorded_from", "created_by", "created_at", "updated_by", "updated_at"):
        assert name in SERVER_ASSIGNED_FIELDS


def test_the_fields_an_analyst_actually_fills_in_stay_editable() -> None:
    """The point is to remove impossible choices, not real ones. class_id, the names, the
    attributes and both valid-time bounds are the analyst's to set -- valid_from
    especially, which the plugin proposes and a person may override."""
    from qgis_label_client.layers import SERVER_ASSIGNED_FIELDS

    for name in ("class_id", "names", "attrs", "valid_from", "valid_to", "capture_id"):
        assert name not in SERVER_ASSIGNED_FIELDS


# ── a collection that mixes geometry types is refused, never shown as a subset ─
#
# QGIS types an OAPIF layer by SAMPLING features: OGC API - Features cannot declare a
# collection's geometry type and pygeoapi answers "geometry-any" regardless. A collection
# holding points, lines and polygons therefore becomes whichever shape sampled first and
# drops the rest with no error anywhere -- 872 of 1,246 features invisible on the real
# corpus. These tests hold the line that such a layer is refused rather than loaded, and
# that the approach measured NOT to work is not quietly re-attempted.


MIXED_FIELDS = [*LABEL_FIELDS, "geom_family"]


class _ProviderLayer(_FakeLayer):
    """A layer the provider accepted -- enough of QgsVectorLayer to reach the guard."""

    def isValid(self) -> bool:  # noqa: N802 - Qt naming
        return True


def test_a_mixed_collection_is_recognised_by_its_fields_not_its_name() -> None:
    """`geom_family` exists on the views that mix geometry types and only on them.

    Recognising them by field means a deployment that names its collections differently,
    or publishes a mixed one later, is handled without this plugin knowing anything about
    it. A list of collection ids here would be exactly the hardcoded vocabulary the class
    registry design exists to remove -- and would be wrong the first time a deployment
    renamed a collection.
    """
    from qgis_label_client.core.fields import DEFAULT_FIELDS

    assert DEFAULT_FIELDS.geom_family == "geom_family"
    assert layer_tools.mixes_geometry(_FakeLayer("mixed", MIXED_FIELDS), REGISTRY) is True
    # The typed collections carry no such column, so they are loaded normally. If one ever
    # did, it would be refused here -- loud rather than silent, which is the right way for
    # this to be wrong, but still a deployment defect.
    assert layer_tools.mixes_geometry(_FakeLayer("typed", LABEL_FIELDS), REGISTRY) is False


def test_a_mixed_collection_is_refused_at_load(monkeypatch) -> None:
    """The guard, at the one place every caller goes through.

    A layer that silently shows a subset is the failure this whole exercise exists to
    remove: nobody goes looking for what they cannot see is missing. Refusing costs one
    discarded request; loading costs most of the dataset, invisibly.
    """
    monkeypatch.setattr(
        layer_tools,
        "QgsVectorLayer",
        lambda uri, name, provider: _ProviderLayer(name, MIXED_FIELDS),
    )
    # Its own error type, and that is not decoration: the historical-view control asks
    # which collection serves it once and remembers the answer, so it has to be able to
    # tell this failure from an outage in order to forget a remembered mixed one.
    with pytest.raises(MixedGeometryError) as err:
        layer_tools.create_layer(_settings(), "everything_at_once", "Everything", REGISTRY, TRACK)
    assert isinstance(err.value, BackendError)
    # Names the collection: a panel can show several at once and a sentence that does not
    # say which one is being refused starts an investigation rather than ending one.
    assert "everything_at_once" in str(err.value)


def test_the_refusal_says_what_to_load_instead() -> None:
    """A refusal that only says no leaves the analyst with an empty canvas and no next step.

    It must also survive a deployment that has NOT applied the migration adding the typed
    collections: there is then nothing to load instead, and saying so is the difference
    between an analyst who reports a backend that needs updating and one who reports the
    plugin as broken.
    """
    message = layer_tools.mixed_geometry_refusal("everything_at_once")

    assert "everything_at_once" in message
    # What is wrong: one collection, several shapes, and QGIS picking one of them.
    assert "points, lines and polygons" in message
    # What to load instead, without naming any id -- ids come from /collections at
    # runtime, and hardcoding the nine new ones here is what this plugin does not do.
    assert "per-geometry collections" in message
    assert "backend has not" in message


def test_the_geometry_family_is_never_a_layer_filter() -> None:
    """MEASURED TO FAIL, and this is what stops it being re-attempted.

    Filtering a mixed layer to one family was tried: the clause DOES reach the provider --
    the URI carried `filter='"geom_family" = 'Point''` -- but QGIS types a layer BEFORE
    applying the subset filter, so the result was a layer filtered to points and typed as
    polygons, drawing nothing at all. Wrong in a new way rather than fixed.
    """
    import inspect

    assert "geom_family" not in layer_tools.build_layer_uri(_settings(), "label", REGISTRY, TRACK)
    for function in (layer_tools.build_layer_uri, layer_tools.create_layer):
        assert "geom_family" not in inspect.signature(function).parameters


def test_core_field_aliases_use_english_without_removing_chinese_name_field():
    fields = REGISTRY.fields
    names = [fields.name_en, fields.name_zh]
    layer = _FakeLayer("labels", names)
    aliases = {}
    layer.setFieldAlias = lambda index, text: aliases.update({names[index]: text})
    layer_tools._apply_aliases(layer, REGISTRY, names)
    assert aliases == {fields.name_en: "Name (English)", fields.name_zh: "Name (Chinese)"}
    assert [field.name() for field in layer.fields()] == names


def test_renderer_labels_use_english_and_keep_category_ids(monkeypatch):
    registry = parse_registry(
        {"classes": [{"class_id": "widget", "label_en": "Widget", "label_zh": "小部件"}]}
    )
    layer = _FakeLayer("labels", [registry.fields.class_id])
    renderers = []
    layer.setRenderer = renderers.append
    layer.triggerRepaint = lambda: None
    monkeypatch.setattr(layer_tools, "_layer_geometry_family", lambda _layer: "")
    monkeypatch.setattr(layer_tools, "_symbol_for", lambda *_args: "symbol")
    monkeypatch.setattr(layer_tools, "QgsRendererCategory", lambda *args: args)
    monkeypatch.setattr(layer_tools, "QgsCategorizedSymbolRenderer", lambda *args: args)
    layer_tools._apply_class_renderer(layer, registry)
    assert renderers == [(registry.fields.class_id, [("widget", "symbol", "Widget", True)])]


@pytest.mark.parametrize("custom", [False, True])
def test_connect_refresh_preserves_custom_captions_and_only_updates_generated_text(
    monkeypatch, custom
):
    registry = parse_registry(
        {"classes": [{"class_id": "widget", "label_en": "Widget", "label_zh": "小部件"}]}
    )
    fields = registry.fields
    names = [fields.class_id, fields.name_en, fields.name_zh, fields.label_id]
    layer = _FakeLayer("labels", names)
    layer.properties[layer_tools.COLLECTION_PROPERTY] = "label"
    original = "Custom caption" if custom else "Widget (小部件)"

    class Category:
        def value(self):
            return "widget"

        def label(self):
            return original

    class Renderer:
        def classAttribute(self):  # noqa: N802
            return fields.class_id

        def categories(self):
            return [Category()]

        def updateCategoryLabel(self, index, text):  # noqa: N802
            captions.append((index, text))

    class Setup:
        def __init__(self, kind, config):
            self.kind, self.configuration = kind, config

        def type(self):
            return self.kind

        def config(self):
            return self.configuration

    renderer = Renderer()
    captions, widgets, aliases, tips, signals = [], [], [], [], []
    layer.rendererChanged = SimpleNamespace(emit=lambda: signals.append(True))
    layer.renderer = lambda: renderer
    layer.editorWidgetSetup = lambda _index: Setup(
        "ValueMap", {"map": [{original: "widget"}], "custom-option": True}
    )
    layer.setEditorWidgetSetup = lambda index, setup: widgets.append((index, setup.config()))
    layer.attributeAlias = lambda _index: "Custom alias" if custom else "Name (中文)"
    layer.setFieldAlias = lambda index, text: aliases.append((index, text))
    original_tip = (
        "Custom source tip 中文"
        if custom
        else layer_tools._map_tip_template(registry, names, legacy=True)
    )
    layer.mapTipTemplate = lambda: original_tip
    layer.setMapTipTemplate = tips.append
    layer.triggerRepaint = lambda: None
    monkeypatch.setattr(layer_tools, "QgsCategorizedSymbolRenderer", Renderer)
    monkeypatch.setattr(layer_tools, "QgsEditorWidgetSetup", Setup)

    assert layer_tools.refresh_generated_captions(layer, registry) is not custom
    assert layer.renderer() is renderer
    assert [field.name() for field in layer.fields()] == names
    if custom:
        assert (captions, widgets, aliases, tips) == ([], [], [], [])
        assert signals == []
    else:
        assert signals == [True]
        assert captions == [(0, "Widget")]
        assert widgets == [(0, {"map": [{"Widget": "widget"}], "custom-option": True})]
        assert aliases == [(2, "Name (Chinese)")]
        assert tips == [layer_tools._map_tip_template(registry, names)]
        assert fields.name_zh not in tips[0]


def test_refresh_does_not_touch_unowned_layers():
    layer = _FakeLayer("user layer", [])
    assert layer_tools.refresh_generated_captions(layer, REGISTRY) is False


def test_generated_map_tip_uses_english_and_keeps_historical_context():
    fields = REGISTRY.fields
    names = [
        fields.name_zh,
        fields.name_en,
        fields.class_id,
        fields.label_id,
        fields.superseded,
        fields.belief_to,
    ]
    template = layer_tools._map_tip_template(REGISTRY, names, historical=True)
    assert fields.name_zh not in template
    assert fields.name_en in template
    assert fields.class_id in template and fields.label_id in template
    assert "believed until" in template


@pytest.mark.parametrize("editing", [False, True])
def test_auth_repair_preserves_edits_and_changes_only_the_auth_reference(monkeypatch, editing):
    from qgis_label_client.core.errors import ConfigurationError

    class Uri:
        def __init__(self, source):
            self.source = source
            self.config = "old"

        def authConfigId(self):  # noqa: N802
            return self.config

        def param(self, key):
            return "https://example.org/api?track=alpha&recorded_at=2026-01-01"

        def setAuthConfigId(self, config):  # noqa: N802
            self.config = config

        def uri(self, expand):
            assert expand is False
            return self.source + " AUTH=" + self.config

    layer = _FakeLayer("Unsaved polygon", [])
    layer.properties[layer_tools.COLLECTION_PROPERTY] = "label_polygon"
    layer.editable = editing
    layer.source = lambda: "original-filter-and-historical-pin"
    layer.providerType = lambda: "OAPIF"
    layer.readOnly = lambda: True
    changed = []
    monkeypatch.setattr(layer_tools, "QgsDataSourceUri", Uri)
    monkeypatch.setattr(layer_tools, "repoint_layer", lambda layer, uri: changed.append(uri))
    if editing:
        with pytest.raises(ConfigurationError, match="edits are still open"):
            layer_tools.repair_track_auth(layer, "new", "https://example.org/api")
        assert changed == []
        assert layer.editable is True
    else:
        assert layer_tools.repair_track_auth(layer, "new", "https://example.org/api")
        assert changed == ["original-filter-and-historical-pin AUTH=new"]
        assert layer.read_only is True


@pytest.mark.parametrize(
    "provider,url",
    [
        ("OAPIF", "https://other.example.org/api"),
        ("OAPIF", "https://example.org/another-api"),
        ("ogr", "https://example.org/api"),
    ],
)
def test_auth_repair_never_attaches_credentials_to_another_backend(monkeypatch, provider, url):
    layer = _FakeLayer("foreign", [])
    layer.properties[layer_tools.COLLECTION_PROPERTY] = "label_polygon"
    layer.providerType = lambda: provider
    layer.source = lambda: "foreign source"
    monkeypatch.setattr(
        layer_tools, "QgsDataSourceUri", lambda _: SimpleNamespace(param=lambda _: url)
    )
    monkeypatch.setattr(layer_tools, "repoint_layer", lambda *_: pytest.fail("must not rebind"))
    assert not layer_tools.repair_track_auth(layer, "current-secret-ref", "https://example.org/api")
