"""The plugin object: ``initGui`` attaches, ``unload`` detaches, everything else wires.

THE ONLY CONTRACT QGIS IMPOSES

``initGui()`` and ``unload()``. QGIS cleans up nothing, so every attachment made in the
first must be undone by the second. The mechanical test is to reload five times with
Plugin Reloader and count toolbar buttons; five buttons means ``unload()`` is wrong.

That failure mode is prevented structurally here rather than by care: nothing is attached
without registering its detach on :class:`~.core.teardown.Teardown` in the same
statement, and ``unload()`` is one call plus a task shutdown. There is no list of removals
to keep in sync with a list of additions, because there is only one list.

THREADING

Network work goes through :class:`~.tasks.TaskRunner`. The ``_fetch_*`` methods below run
on a worker thread and touch nothing but the network client; the ``_on_*`` methods are
their main-thread completions and are the only place layers, widgets and ``iface`` are
allowed to appear.
"""

from __future__ import annotations

import html
import os
import time
from collections.abc import Callable, Sequence
from contextlib import contextmanager, suppress
from functools import partial
from typing import Any

from qgis.core import Qgis, QgsApplication, QgsFeedback, QgsProject
from qgis.gui import QgsMessageBar, QgsMessageBarItem
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QIcon
from qgis.PyQt.QtWidgets import (
    QAction,
    QApplication,
    QDialog,
    QInputDialog,
    QMessageBox,
)

from . import auth, client, diagnostics, layertree, netreset, network, oauth_flow, qa
from . import layers as layer_tools
from . import publish as publish_tools
from .access import LayerAccess
from .core import bootstrapstyles, bulk, classlayers, oauth, recorded, routing
from .core import collections as collection_groups
from .core.activity import ActivityRegistry, ActivityState
from .core.asof import AsOfMechanism, describe
from .core.collections import Collection
from .core.errors import LabelClientError
from .core.publish import PublishPlan, PublishReport
from .core.registry import ClassRegistry
from .core.session import SessionCoordinator
from .core.teardown import Teardown
from .core.tracks import Track
from .core.tracks import resolve as resolve_track
from .dockwidget import LabelClientDock
from .historydialog import HistoryDialog
from .imagerystream import ImageryStreaming
from .log import log, log_error, log_warning
from .publishdialog import PublishDialog, PublishReportDialog
from .settings import PluginSettings
from .startup import StartupConnection, refresh_connected_layers
from .tasks import TaskRunner
from .transitions import PendingSettings, TransitionError, transition
from .validtime import register_functions, unregister_functions

MENU_NAME = "&CVI Label Client"
PLUGIN_DIR = os.path.dirname(__file__)

#: How many recorded beliefs one history request asks for. A cap rather than paging
#: because the dialog is a read, not a browser -- but a silent cap would present a
#: truncated history as a complete one, so :meth:`LabelClientPlugin._on_history` says
#: when it has been hit.
HISTORY_LIMIT = 200


def _fetch_tracks_or_none(
    url: str, tracks_path: str, authcfg: str, feedback: QgsFeedback
) -> list[Track]:
    """Fetch the track list, treating a missing endpoint as "no tracks". Worker thread.

    A backend that predates history tracks has no ``/v1/tracks`` and answers 404. Letting
    that fail the whole Connect would make this plugin version unusable against it, over a
    feature the deployment does not have. Answering "no tracks" instead is the honest
    state: the panel shows an empty list, :meth:`LabelClientPlugin._require_track` refuses
    every write, and reads fall back to whatever the backend serves -- which, on a backend
    with no tracks, is everything, correctly.

    A *broken* response is not swallowed. :func:`~.core.tracks.parse_tracks` raises on a
    document that is not a track list, and that reaches the user, because a track list the
    plugin could not read must never look like a deployment with no tracks.
    """
    try:
        return client.fetch_tracks(url, tracks_path, authcfg, feedback)
    except LabelClientError as exc:
        if getattr(exc, "status", None) == 404:
            log_warning(
                f"No history-track endpoint at {tracks_path!r} (404). Treating this "
                "deployment as having no tracks; writes will be refused."
            )
            return []
        raise


def _fetch_capabilities_or_empty(url, path, authcfg, feedback, track="") -> dict:
    """Discover publish destinations without preventing a read-only connection."""
    if not path:
        return {}
    try:
        document = client.fetch_capabilities(url, path, authcfg, feedback, track=track)
    except LabelClientError as exc:
        log_warning(f"Could not discover bootstrap capabilities: {exc}")
        return {}
    return document if isinstance(document, dict) else {}


class LabelClientPlugin:
    """Entry point QGIS instantiates once per load."""

    def __init__(self, iface) -> None:
        # Saved class layers need their provider before QGIS reads a project.
        from .classprovider import register_provider

        register_provider()
        self.iface = iface
        self.settings = PluginSettings()
        self.activities = ActivityRegistry(self._sync_activity)
        self.tasks = TaskRunner(self.activities)
        self.teardown = Teardown()
        self.startup = StartupConnection(self)
        self.pending = None
        self.push_local = None
        # Streamed imagery: a loopback proxy, a chunk cache and the footprints layer.
        # Nothing starts until a streamed layer is added or read from a project.
        self.imagery = ImageryStreaming(self)

        self.dock: LabelClientDock | None = None
        self.registry: ClassRegistry | None = None
        self._track_change_serial = 0
        self._registry_pending = False
        self._axes_recorded_at = ""
        self._date_view_caption = ""
        self.collections: list[Collection] = []
        self.collection_roles: dict[str, str] = {}
        self.bulk_capability: bulk.BulkCapability | None = None
        self.bootstrap_style_supported = False
        self._publish_backend_url = ""
        # Every history track the backend offers. Empty until Connect: the plugin has no
        # opinion about what tracks exist, exactly as it has none about what classes do.
        self.tracks: list[Track] = []
        # A publish in flight. Guard repeated requests so concurrent runs cannot
        # duplicate the uploaded data.
        self.publishing = False
        self._session = SessionCoordinator()
        self._write_access: bool | None = None
        self._access_context = None
        self._layer_access = LayerAccess()
        self._access_edit_watches = set()
        # Layers already named as still filtered by the retired global date, since the
        # project was last cleared, and plugin layers added since the last check.
        self._stale_named: set[str] = set()
        # Each past-date warning still on the bar, with the ids of the layers it names.
        self._stale_warnings: list[tuple[object, set[str]]] = []
        self._added_layer_ids: set[str] = set()
        self._added_check_armed = False
        # Between a project read's first layerLoaded and its readProject. That read's own
        # scan names its layers, so the added-layer check stays out of the way meanwhile.
        self._project_reading = False
        # Plugin layer id -> the slot that re-checks it when its source or filter changes,
        # and how many of the plugin's own re-points are under way, which check at the end.
        self._source_watches: dict[str, Callable[[], None]] = {}
        self._repointing = 0

        # --- sign-in state ---------------------------------------------------
        #
        # A Google ID token lives about an hour and an editing session is longer, so the
        # plugin renews it. Three mechanisms, because no one of them covers every case:
        #
        #   the TIMER   renews at exp-5min and is the only one the analyst never notices;
        #   the LAZY    check runs before every request this plugin issues, and covers the
        #               laptop that slept through the timer;
        #   the 401     handler is the safety net, and it is a net rather than a fix: the
        #               request that failed was made by QGIS's own OAPIF provider, which
        #               this plugin cannot make retry. See _repair_after_401.
        self.refresh_timer: Any = None
        # The browser sign-in in flight. Held because a QObject with no Python reference is
        # collected mid-flow, and the flow is exactly one event loop turn long.
        self.signin: oauth_flow.GoogleSignIn | None = None

    # ------------------------------------------------------------------ lifecycle

    def initGui(self) -> None:  # noqa: N802 - name fixed by the QGIS plugin contract
        icon = QIcon(os.path.join(PLUGIN_DIR, "icons", "cvi.svg"))

        # First, so the trace of an error during loading still has the log before it.
        message_log = QgsApplication.messageLog()
        message_log.messageReceived.connect(diagnostics.record_log)
        self.teardown.add(
            "trace log capture",
            lambda: message_log.messageReceived.disconnect(diagnostics.record_log),
        )

        # Before any layer is built: layers.build_label_layer installs a field default
        # that calls cvi_valid_from(), and QGIS will not evaluate a default naming a
        # function it does not know. Torn down through the same registry as everything
        # else -- an expression function still bound after a plugin reload is the classic
        # way a project becomes unopenable.
        register_functions()
        self.teardown.add("valid-time expression", unregister_functions)

        self.dock = LabelClientDock(self.iface.mainWindow())
        # Scoped enum: both spellings work on Qt5, only this one works on Qt6.
        self.iface.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self.dock)
        self.teardown.add("dock widget", self._detach_dock)

        self.panel_action = QAction(icon, "CVI Label Client panel", self.iface.mainWindow())
        self.panel_action.setCheckable(True)
        self.panel_action.setChecked(True)
        self.panel_action.toggled.connect(self._toggle_dock)
        self.iface.addToolBarIcon(self.panel_action)
        self.teardown.add("toolbar icon", lambda: self.iface.removeToolBarIcon(self.panel_action))
        self.iface.addPluginToMenu(MENU_NAME, self.panel_action)
        self.teardown.add(
            "menu: panel", lambda: self.iface.removePluginMenu(MENU_NAME, self.panel_action)
        )

        self._connect_dock_signals()
        self._restore_settings()
        self._apply_access()
        project = QgsProject.instance()
        project.readProject.connect(self._on_project_read)
        project.writeMapLayer.connect(self._write_class_layer_source)
        self.teardown.add(
            "class layer project source",
            lambda: project.writeMapLayer.disconnect(self._write_class_layer_source),
        )
        self.teardown.add(
            "project access state", lambda: project.readProject.disconnect(self._on_project_read)
        )
        project.layersAdded.connect(self._on_layers_added)
        self.teardown.add(
            "stale date check on added layers",
            lambda: project.layersAdded.disconnect(self._on_layers_added),
        )
        project.cleared.connect(self._on_project_cleared)
        self.teardown.add(
            "stale date check reset", lambda: project.cleared.disconnect(self._on_project_cleared)
        )
        project.layerLoaded.connect(self._on_project_layer_loaded)
        self.teardown.add(
            "stale date check during project read",
            lambda: project.layerLoaded.disconnect(self._on_project_layer_loaded),
        )
        project.layersRemoved.connect(self._on_layers_removed)
        self.teardown.add(
            "stale date check on removed layers",
            lambda: project.layersRemoved.disconnect(self._on_layers_removed),
        )
        # Layers added from now on are watched as they arrive; these were here before.
        self._watch_sources(layer_tools.plugin_layers())
        self.teardown.add("stale date check on source changes", self._unwatch_sources)
        # Last, because it reads the settings this just restored. A profile whose token
        # expired while QGIS was closed arms a zero-delay timer and renews itself before
        # the analyst touches anything.
        self._arm_refresh_timer()
        self._refresh_access()
        # Before the startup prompt, so a project opened at startup already has its
        # streamed sources rewritten to this session's proxy.
        self.imagery.closed = False
        self.imagery.install()
        self.startup.install(MENU_NAME)
        from .pending import PendingEdits

        self.pending = PendingEdits(self)
        self.pending.install(MENU_NAME)
        from .pushlocal import PushAllLocal

        self.push_local = PushAllLocal(self)
        self.push_local.install(MENU_NAME)
        self.pull_action = QAction("Pull all remote", self.iface.mainWindow())
        self.pull_action.setToolTip(
            "Refresh loaded label layers in the selected environment; keep unpushed edits."
        )
        self.pull_action.triggered.connect(self.pull_all_remote)
        self.iface.addPluginToMenu(MENU_NAME, self.pull_action)
        self.teardown.add(
            "menu: pull all remote",
            lambda: self.iface.removePluginMenu(MENU_NAME, self.pull_action),
        )
        self.trace_action = QAction(diagnostics.COPY_LABEL, self.iface.mainWindow())
        self.trace_action.setToolTip(
            "Copy technical details for the CVI team, e.g. after QGIS refused Save Layer Edits."
        )
        self.trace_action.triggered.connect(self.copy_trace)
        self.iface.addPluginToMenu(MENU_NAME, self.trace_action)
        self.teardown.add(
            "menu: copy trace information",
            lambda: self.iface.removePluginMenu(MENU_NAME, self.trace_action),
        )
        log("Plugin loaded.")

    def unload(self) -> None:
        """Detach everything. QGIS cleans up nothing."""
        self.startup.close()
        self.imagery.close()
        if self.push_local is not None:
            self.push_local.close()
        if self.pending is not None:
            self.pending.close()
        # Tasks first: a request that completes after the dock is gone would call into a
        # destroyed widget, which is a crash rather than a warning.
        self.tasks.shutdown()
        self.activities.clear()
        self._advance_session()
        self._layer_access.apply(layer_tools.plugin_layers(), None)
        # Not on the teardown registry, because neither of these is an attachment to QGIS:
        # they are plugin-owned objects, the same category as the task runner above, and
        # the registry exists for things QGIS would otherwise keep after unload. The timer
        # is parented to the dock and dies with it; stopping it here means it cannot fire
        # once more between unload and that deletion.
        if self.refresh_timer is not None:
            self.refresh_timer.stop()
            self.refresh_timer = None
        self._abandon_sign_in()
        self._session.cancel_pending()
        for failure in self.teardown.run():
            log_error(f"Teardown step {failure.label!r} failed: {failure.error}")
        self._access_edit_watches.clear()
        self.dock = None
        self.registry = None
        self.collections = []
        self.collection_roles = {}
        self.bulk_capability = None
        self.bootstrap_style_supported = False
        self._publish_backend_url = ""
        self.tracks = []
        self.publishing = False
        self._session.refreshing = False
        log("Plugin unloaded.")

    def _detach_dock(self) -> None:
        if self.dock is None:
            return
        self.iface.removeDockWidget(self.dock)
        # deleteLater rather than a bare drop: Qt owns the C++ object and the dock is
        # still parented to the main window until the event loop runs.
        self.dock.deleteLater()

    def _toggle_dock(self, visible: bool) -> None:
        if self.dock is not None:
            self.dock.setVisible(visible)

    def _connect_dock_signals(self) -> None:
        """Wire the view to the controller.

        No matching disconnects are registered: the connections die with the dock, which
        :meth:`_detach_dock` destroys. Registering them anyway would be teardown that
        runs against a deleted object.
        """
        if self.dock is None:
            return
        # Keep the toolbar toggle honest about the panel's actual state. Closing the dock
        # with its own X does not change the action, so without this the button stays
        # checked over a hidden panel and the next click unchecks it instead of
        # reopening it -- "the button does nothing", twice.
        self.dock.visibilityChanged.connect(self.panel_action.setChecked)

        self.dock.connectRequested.connect(self.connect_backend)
        self.dock.signInRequested.connect(self.sign_in)
        self.dock.signOutRequested.connect(self.sign_out)
        self.dock.signOutClearNetworkRequested.connect(self.sign_out_and_clear_network)
        self.dock.copyAddressRequested.connect(self.copy_address)
        self.dock.loadLayersRequested.connect(self.load_collections)
        self.dock.loadReadOnlyLayersRequested.connect(
            lambda collection_ids: self.load_collections(collection_ids, read_only=True)
        )
        self.dock.pushAllLocalRequested.connect(self.push_all_local)
        self.dock.pullAllRemoteRequested.connect(self.pull_all_remote)
        self.dock.removeUnusedFieldsChanged.connect(
            lambda enabled: self.settings.set("remove_unused_fields_on_import", enabled)
        )
        self.dock.asOfApplied.connect(self.apply_as_of)
        self.dock.groundViewRequested.connect(self.open_ground_view)
        self.dock.recordedViewRequested.connect(self.open_recorded_view)
        self.dock.historyRequested.connect(self.show_history)
        self.dock.coverageRequested.connect(self.check_coverage)
        self.dock.publishRequested.connect(self.publish_local_layers)
        self.dock.trackChanged.connect(self.set_track)
        purchased = self.imagery.purchased
        self.dock.imageryFootprintsRequested.connect(lambda: purchased.show_footprints())
        self.dock.imageryStreamRequested.connect(self.imagery.stream_requested)
        self.dock.imageryCacheClearRequested.connect(self.imagery.clear_cache)
        self.dock.imageryHideSelectedRequested.connect(purchased.hide_selected)
        self.dock.imageryShowSelectedRequested.connect(purchased.show_selected)
        self.dock.imageryShowAllRequested.connect(purchased.show_all)
        self.dock.imageryResetChoicesRequested.connect(purchased.reset_choices)
        self.dock.imageryImageToggled.connect(purchased.set_image_shown)
        self.dock.imageryOrderChanged.connect(purchased.set_order)
        self.dock.imageryRowsSelected.connect(purchased.select_footprints)
        self.dock.imageryZoomRequested.connect(purchased.zoom_to_image)
        # The PlanetScope images people requested: a layer and a list of their own.
        planetscope = self.imagery.planetscope
        self.dock.planetscopeFootprintsRequested.connect(lambda: planetscope.show_footprints())
        self.dock.planetscopeLayerRequested.connect(lambda: planetscope.add_layer())
        self.dock.planetscopeResetChoicesRequested.connect(planetscope.reset_choices)
        listed = self.dock.planetscope_view
        listed.imageToggled.connect(planetscope.set_image_shown)
        listed.orderChanged.connect(planetscope.set_order)
        listed.rowsSelected.connect(planetscope.select_footprints)
        listed.zoomRequested.connect(planetscope.zoom_to_image)

    def _restore_settings(self) -> None:
        if self.dock is None:
            return
        self.dock.set_api_url(self.settings.api_base_url)
        self.dock.set_remove_unused_fields(self.settings.get("remove_unused_fields_on_import"))
        self.dock.set_startup_prompt(self.settings.get("show_startup_connection"))
        cleared = self.settings.clear_saved_as_of()
        if cleared is not None:
            # No angle brackets: the message bar renders HTML and would drop "<Date>".
            text = (
                f"Turned off a date filter ({cleared.isoformat()}) saved by an earlier version"
                " of this plugin. Label layers you add now show current labels. To see labels"
                " valid on a past date, choose it under 'Labels valid on the ground on' in"
                " the panel."
            )
            log(text)
            # Kept until dismissed: it appears while QGIS is still starting, and the setting
            # it describes is already gone, so it is never shown again.
            self._message(text, duration=0)
        self._warn_saved_valid_time()
        self.dock.set_as_of(self.settings.as_of)
        self.dock.set_as_of_mechanism(self.settings.as_of_mechanism.value)
        # A remembered picker value does not imply a historical layer was loaded.
        self.dock.set_recorded_default(self.settings.recorded_at)
        self.dock.set_recorded_bounds()
        self._refresh_auth_label()
        self._refresh_axes()

    def _refresh_axes(self, moment: str | None = None) -> None:
        """Describe the last added date view, independent of the live-layer settings."""
        if self.dock is None:
            return
        if moment is not None:
            self._axes_recorded_at = moment
            self._date_view_caption = (
                f"Last added: labels known on {moment} · All ground-validity dates · Read only"
            )
        self.dock.set_axes(self._date_view_caption)

    # ------------------------------------------------------------------- helpers

    def _message(
        self,
        text: str,
        level: Qgis.MessageLevel = Qgis.MessageLevel.Info,
        details: str = "",
        duration: int | None = None,
        escape: bool = False,
    ) -> QgsMessageBarItem | None:
        """Push `text` to the message bar; a `duration` of 0 keeps it until dismissed.

        Without `duration`, Critical messages stay and the rest use the level's timeout.
        The bar renders HTML, so `escape` shows free text such as a layer name as written;
        the trace and the details keep it unescaped. Returns a Warning or Critical message's
        bar item, so it can be withdrawn.
        """
        bar = self.iface.messageBar()
        shown = html.escape(text, quote=False) if escape else text
        if level not in (Qgis.MessageLevel.Warning, Qgis.MessageLevel.Critical):
            timeout = -1 if duration is None else duration
            if details:
                bar.pushMessage(
                    "CVI Label Client", shown, showMore=details, level=level, duration=timeout
                )
            else:
                bar.pushMessage("CVI Label Client", shown, level, timeout)
            return None
        # Every problem carries its trace, built now while an exception being handled by
        # the caller is still in scope.
        trace = diagnostics.trace_for(text, details, self._trace_context)
        item = bar.createMessage("CVI Label Client", shown)
        if details:
            item.layout().addWidget(
                diagnostics.details_button("CVI Label Client", text, details, item)
            )
        item.layout().addWidget(diagnostics.copy_button(trace, item))
        if duration is None:
            duration = (
                0
                if level == Qgis.MessageLevel.Critical
                else QgsMessageBar.defaultMessageTimeout(level)
            )
        bar.pushWidget(item, level, duration)
        return item

    def _trace_context(self) -> tuple:
        """Where an error happened. Names the account, never a credential."""
        settings = self.settings
        context = [
            ("Backend", settings.api_base_url or "-"),
            ("Track", settings.track or "-"),
            ("Account", settings.oauth_email or "signed out"),
        ]
        with suppress(RuntimeError, AttributeError):
            layer = self.iface.activeLayer()
            if layer is not None:
                state = [
                    layer.providerType(),
                    layer_tools.collection_of(layer) or "not a CVI layer",
                ]
                if layer_tools.track_of(layer):
                    state.append("track " + layer_tools.track_of(layer))
                if layer.isEditable():
                    state.append("editing")
                if layer.isModified():
                    state.append("unsaved edits")
                context.append(("Active layer", f"{layer.name()} ({', '.join(state)})"))
        return tuple(context)

    def copy_trace(self, _checked: bool = False) -> None:
        """For errors QGIS shows itself, such as a refused Save, or a message already gone."""
        diagnostics.copy_to_clipboard(
            diagnostics.build_trace(
                "Copied from the plugin menu.", context=self._trace_context(), shown=False
            )
        )
        self._message("Trace information copied to the clipboard.", Qgis.MessageLevel.Success)

    def _sync_activity(self, state: ActivityState) -> None:
        if self.dock is not None:
            self.dock.set_busy(state.busy)
            if state.progress is not None:
                self.dock.set_progress(state.progress)

    def _report(self, text: str) -> None:
        """Say a failure out loud, without trying to repair it.

        Split out of :meth:`_fail` for one caller: the renewal's own failure handler. A
        renewal that failed with a 401 routed through _fail would provoke another renewal,
        which would fail the same way -- a loop of background tasks with a red message bar
        per turn, from a single expired credential.
        """
        log_error(text)
        summary = text if len(text) <= 240 else text[:237] + "…"
        self._message(summary, Qgis.MessageLevel.Critical, text if summary != text else "")
        if self.dock is not None:
            self.dock.set_status(summary)

    def _fail(self, text: str) -> None:
        self._report(text)
        self._repair_after_401(text)

    def _run_read_task(self, description, work, on_success, on_failure=None) -> None:
        """Retry a captured GET task once after renewal, without reopening its UI."""
        context = self._session.capture_read(
            self.settings.api_base_url,
            self.settings.oauth_email,
            self.settings.authcfg_by_track,
        )

        def current():
            return self.dock is not None and self._session.allows_read(
                context,
                self.settings.api_base_url,
                self.settings.oauth_email,
                self.settings.authcfg_by_track,
            )

        def succeeded(result):
            if current():
                on_success(result)

        def submit(retried=False):
            if not current():
                return

            def failed(message):
                if not current():
                    return
                if (
                    not retried
                    and getattr(message, "status", None) == 401
                    and self.settings.oauth_expires_at
                ):
                    if self.dock is not None:
                        self.dock.set_status("Renewing sign-in…")
                    self._refresh_credential(resume=lambda: submit(True))
                    return
                # A repeated 401 is final; it must not start another renewal.
                if on_failure is not None:
                    on_failure(message)
                self._report(message)

            self.tasks.run(description, work, succeeded, failed)

        submit()

    def _permission_context(self):
        return (
            self.settings.api_base_url,
            tuple(sorted(self.settings.authcfg_by_track.items())),
            self.settings.oauth_email,
            self.settings.oauth_expires_at,
        )

    def _advance_session(self):
        """Invalidate callbacks and the renewal state owned by the previous session."""
        if self.push_local is not None:
            self.push_local.cancel()
        self._session.advance()
        self._track_change_serial += 1
        self._registry_pending = False
        self.registry = None
        self.bulk_capability = None
        self.bootstrap_style_supported = False
        self._publish_backend_url = ""

    def _on_project_read(self, *_args):
        self._project_reading = False
        for layer in layer_tools.plugin_layers():
            layer_tools.refresh_plugin_layer_title(layer)
        self._warn_saved_valid_time()
        self._refresh_access()
        # Footprints are a scratch layer whose features a project file does not keep.
        self.imagery.on_project_read()

    def _on_project_layer_loaded(self, *_args) -> None:
        starting = not self._project_reading
        self._project_reading = True
        if starting:
            # First signal of a project read: QGIS is about to open its layers one by one
            # on this thread, so streamed images are confirmed together, now.
            self.imagery.prefetch_project()

    def _on_layers_added(self, layers) -> None:
        """Watch added plugin layers and queue them for the stale-date check: a .qlr, a
        paste, an embed.

        Watched at once, during a project read too, so a later change of filter or source
        is seen. Not checked during a read: its readProject scan names every layer in one
        warning. A deferred check would not wait for that, because a class layer's provider
        runs a nested event loop while the read builds it, and that loop fires pending
        timers -- one warning per layer. Otherwise checked on the next turn of the event
        loop, so the layers of one paste or one layer definition file share a warning.
        """
        added = [layer for layer in layers if layer_tools.is_plugin_layer(layer)]
        self._watch_sources(added)
        if self._project_reading or not added:
            return
        self._added_layer_ids |= {layer.id() for layer in added}
        if not self._added_check_armed:
            self._added_check_armed = True
            QTimer.singleShot(0, self._check_added_layers)

    def _check_added_layers(self) -> None:
        self._added_check_armed = False
        ids, self._added_layer_ids = self._added_layer_ids, set()
        if self.dock is None or self._project_reading:
            # Unloaded before the timer fired, or a project read started since it was armed
            # and will name every layer itself.
            return
        present = QgsProject.instance().mapLayers()
        self._warn_saved_valid_time([present[i] for i in sorted(ids) if i in present])

    def _on_project_cleared(self) -> None:
        """A new or re-opened project names its stale layers afresh.

        Also ends a read that never reached readProject: a read clears the project before it
        loads any layer, so this cannot interrupt one in progress.
        """
        self._stale_named.clear()
        self._added_layer_ids.clear()
        # Those layers were deleted, and their connections with them. A re-opened project
        # brings back the same layer ids, which must be watched again.
        self._source_watches.clear()
        self._project_reading = False
        # Choices about images and their order belong to the project that is gone.
        self.imagery.on_project_cleared()
        # The layers they name went with the project: a re-opened one is warned about anew.
        for item, _ids in self._stale_warnings:
            self._pop_message(item)
        self._stale_warnings.clear()

    def _warn_saved_valid_time(self, layers=None) -> None:
        """Name layers still filtered by the retired global date, so they can be re-added.

        Clearing the setting cannot reach a layer's saved source, and such a layer looks
        like any other while hiding every label valid only after that date. Each layer is
        named once per project: the check runs at startup, on project read, for added
        layers and when a layer's source or filter changes, and a project read adds its
        layers too. Each is also marked by name, because the advice puts a fresh copy beside
        it under the same name until it is removed.

        A checked layer that no longer asks for the date loses its mark, or the mark would
        say to remove a layer that now shows current labels. The date can go without a
        re-point by this version: by hand in Layer > Filter... or Change Data Source, or by
        an earlier version re-pointing the layer before the project was saved.
        """
        stale = []
        for layer in layer_tools.plugin_layers() if layers is None else layers:
            moment = layer_tools.saved_valid_time_of(layer)
            if not moment:
                layer_tools.unmark_past_date(layer)
                # Named afresh if it ever asks for the date again.
                self._stale_named.discard(layer.id())
                continue
            if layer.id() in self._stale_named:
                continue
            layer_tools.mark_past_date(layer, moment)
            self._stale_named.add(layer.id())
            stale.append(layer)
        if stale:
            self._push_stale_warning(stale)

    def _watch_sources(self, layers) -> None:
        """Re-check each of `layers` when its source or filter changes, outside re-points.

        Layer > Filter... changes only the subset string, and Change Data Source only the
        source, so both are watched.
        """
        for layer in layers:
            if layer.id() in self._source_watches:
                continue
            check = partial(self._on_layer_source_changed, layer.id())
            layer.dataSourceChanged.connect(check)
            layer.subsetStringChanged.connect(check)
            self._source_watches[layer.id()] = check

    def _unwatch_sources(self) -> None:
        present = QgsProject.instance().mapLayers()
        for layer_id, check in self._source_watches.items():
            # A layer gone from the project was deleted, and its connections with it.
            layer = present.get(layer_id)
            if layer is None:
                continue
            for signal in (layer.dataSourceChanged, layer.subsetStringChanged):
                with suppress(RuntimeError, TypeError):
                    signal.disconnect(check)
        self._source_watches.clear()

    def _on_layer_source_changed(self, layer_id: str) -> None:
        """Bring a changed layer's mark and the past-date warnings up to date.

        Skipped during the plugin's own re-points, which bring them up to date once they
        end, and during a project read, whose readProject scan checks every layer.
        """
        if self._repointing or self._project_reading:
            return
        layer = QgsProject.instance().mapLayers().get(layer_id)
        if layer is None:
            return
        self._warn_saved_valid_time([layer])
        self._withdraw_resolved_stale_warnings()

    def _on_layers_removed(self, layer_ids) -> None:
        """Narrow or close past-date warnings that name removed layers.

        Removing the marked layers is the last step of the warning's own advice. Left open,
        it would go on naming layers that are gone.
        """
        for layer_id in layer_ids:
            # Deleted with the layer, and its connections with it.
            self._source_watches.pop(layer_id, None)
            self._stale_named.discard(layer_id)
        if not self._repointing:  # Otherwise brought up to date when the re-points end.
            self._withdraw_resolved_stale_warnings()

    @contextmanager
    def _own_repoints(self):
        """Around re-points by the plugin: past-date warnings are brought up to date once,
        when the outermost ends.

        A transition can re-point a layer and then roll it back, which restores its date and
        its mark. Checked at each step, its warning would be closed and pushed again.
        """
        self._repointing += 1
        try:
            yield
        finally:
            self._repointing -= 1
            if not self._repointing:
                self._withdraw_resolved_stale_warnings()

    def _push_stale_warning(self, layers) -> None:
        """One warning naming `layers`, each still filtered by the retired date, and marked."""
        stale = sorted(
            (
                layer_tools.without_past_date_mark(layer.name()),
                layer_tools.saved_valid_time_of(layer)[:10],
                layer_tools.is_historical(layer),
            )
            for layer in layers
        )
        named = ", ".join(f"{name} ({moment})" for name, moment, _ in stale)
        how = {
            False: "with Add read only layers or Add editable layers",
            True: "with 'Labels as we have known on' in the panel",
        }
        kinds = {historical for *_, historical in stale}
        if len(kinds) == 1:
            advice = f"Add them again {how[kinds.pop()]}, then remove the marked ones."
        else:
            advice = (
                f"Add them again, then remove the marked ones: current layers {how[False]},"
                f" historical layers {how[True]}."
            )
        item = self._message(
            "These layers show labels valid on a past date, not current labels: "
            + named
            + ". Their names in the Layers panel now start with [Past date]. "
            + advice,
            Qgis.MessageLevel.Warning,
            duration=0,
            # The message bar renders HTML, and a layer name is free text.
            escape=True,
        )
        self._stale_warnings.append((item, {layer.id() for layer in layers}))

    def _withdraw_resolved_stale_warnings(self) -> None:
        """Narrow or close past-date warnings once layers they name stop asking for the date.

        A re-point, such as switching Environment, builds the source without the date and
        drops the mark, and a warning still telling the analyst to add such a layer again
        would make a duplicate of a current one. Run after the plugin's re-points, when a
        layer's source or filter changes and when layers are removed; a layer no longer in
        the project counts as resolved. A re-point that was rolled back restores the date and the mark, so its
        warning stays.
        """
        if not self._stale_warnings:
            return
        present = QgsProject.instance().mapLayers()
        kept, narrowed = [], []
        for item, ids in self._stale_warnings:
            still = [
                present[i]
                for i in sorted(ids)
                if i in present and layer_tools.saved_valid_time_of(present[i])
            ]
            if len(still) == len(ids):
                kept.append((item, ids))
                continue
            # Named afresh if they ever ask for the date again.
            self._stale_named -= ids - {layer.id() for layer in still}
            # A warning the analyst already closed is not brought back, narrowed or not.
            if still and self._message_open(item):
                narrowed.append(still)
            self._pop_message(item)
        self._stale_warnings = kept
        for layers in narrowed:
            self._push_stale_warning(layers)

    def _message_open(self, item) -> bool:
        with suppress(RuntimeError):  # Closed already: Qt has deleted the item.
            return item is not None and item in self.iface.messageBar().items()
        return False

    def _pop_message(self, item) -> None:
        if item is None:
            return
        with suppress(RuntimeError):  # Closed already: Qt has deleted the item.
            self.iface.messageBar().popWidget(item)

    def _write_class_layer_source(self, layer, element, document):
        """Save local field definitions without rebuilding an active edit buffer."""
        # Streamed imagery is saved without this session's proxy port and token.
        self.imagery.write_layer_source(layer, element, document)
        if layer.providerType() != layer_tools.CLASS_PROVIDER or not layer.dataProvider():
            return
        source = element.firstChildElement("datasource")
        if source.isNull():
            return
        while not source.firstChild().isNull():
            source.removeChild(source.firstChild())
        source.appendChild(document.createTextNode(layer.dataProvider().dataSourceUri()))

    def _current_write_access(self):
        expiry = self.settings.oauth_expires_at
        if self._access_context != self._permission_context() or (expiry and expiry <= time.time()):
            return None
        return self._write_access

    def _apply_access(self, targets=None):
        writable = self._current_write_access()
        targets = layer_tools.plugin_layers() if targets is None else targets
        editing = self._layer_access.apply(targets, writable)
        if editing:
            for layer in targets:
                if not layer.isEditable() or layer.id() in self._access_edit_watches:
                    continue
                layer.editingStopped.connect(self._apply_access)
                self._access_edit_watches.add(layer.id())

                def disconnect(target=layer):
                    # A removed layer may already have been destroyed by QGIS.
                    with suppress(RuntimeError):
                        target.editingStopped.disconnect(self._apply_access)

                self.teardown.add(f"access after editing: {layer.id()}", disconnect)
        if self.dock is not None:
            self.dock.set_write_access(writable)
        if editing:
            self._message(
                "Your account has read-only access. Unsaved edits were preserved in "
                + ", ".join(editing)
                + "; ask an administrator for write access before saving.",
                Qgis.MessageLevel.Warning,
            )
        return writable

    def _refresh_access(self):
        context = self._permission_context()
        generation = self._session.generation
        self._write_access = None
        self._access_context = None
        self._apply_access()
        url, authcfg = self.settings.api_base_url, self.settings.authcfg
        if not url or not authcfg:
            return

        def work(feedback):
            return self._fetch_access(url, authcfg, feedback)

        def done(writable):
            if generation != self._session.generation or context != self._permission_context():
                return
            self._write_access = writable
            self._access_context = context
            self._apply_access()

        self.tasks.run(
            "Check account access", work, done, lambda message: log_warning(message), busy=False
        )

    @staticmethod
    def _fetch_access(url, authcfg, feedback):
        try:
            return client.fetch_write_access(url, authcfg, feedback)
        except LabelClientError as exc:
            log_warning(f"Could not check account access: {exc}")
            return None

    def _repair_after_401(self, text: str) -> None:
        """Renew a rejected credential, once, on the way past a failure.

        THE SAFETY NET, NOT THE MECHANISM. The timer and the pre-flight check are what
        keep the token fresh; this only catches the case they both missed -- a clock that
        jumped, a token revoked early, a renewal that failed and was retried by hand.

        It reads the status out of the message rather than out of an exception because
        ``QgsTask`` cannot carry an exception across the thread boundary: the runner
        formats it to a string on the worker thread, which is the only thing that survives
        (see :mod:`.tasks`). Matching on the rendered "HTTP 401" that
        :func:`.network._describe_status` writes is the seam that exists.

        This fallback renews only. Plugin GET tasks use _run_read_task for one retry;
        writes must be retried explicitly. Native provider errors do not pass through
        this handler; timer renewal keeps their shared auth configuration fresh.
        """
        if "HTTP 401" not in text:
            return
        if self._session.refreshing or self._session.repairing:
            return
        if not self.settings.oauth_expires_at:
            # A hand-pasted token or no credential at all. There is nothing to renew, and
            # "renewing your sign-in" would be a lie on top of a failure.
            return
        self._session.repairing = True
        log_warning("A request was refused with 401; renewing the Google sign-in.")
        self._refresh_credential(quiet=True)

    def _refresh_auth_label(self, *, signed_in: bool = False) -> None:
        # Every change of sign-in passes through here, so the imagery stream learns of it
        # here: a new account drops the old grants, a renewal reconnects failed layers.
        # ``signed_in`` after a sign-in somebody made: one to the account already signed
        # in reuses every credential id, and the stream could not tell it from a renewal.
        self.imagery.update_identity(signed_in=signed_in)
        self.startup.update_status()
        if self.dock is None:
            return
        stored = self.settings.authcfg_by_track
        try:
            summary = auth.summarise(self.settings.authcfg)
        except LabelClientError as exc:
            self.dock.set_auth_status(str(exc))
            return
        if summary is None:
            self.dock.set_auth_status("Not signed in. Anonymous requests.")
            return
        # How many tracks the credential covers, because a rotation that reached only some
        # of them leaves the rest 401ing in a way that reads as an outage.
        extra = len([name for name in stored if name])
        suffix = f" (+{extra} track-specific)" if extra else ""
        expires_at = self.settings.oauth_expires_at
        if expires_at:
            # Who and until when, first, because those are the two questions asked of this
            # label. The config id and method follow for a support conversation.
            headline = oauth.describe_session(self.settings.oauth_email, expires_at, time.time())
            self.dock.set_auth_status(f"{headline}. {summary.describe()}{suffix}")
            return
        self.dock.set_auth_status(summary.describe() + suffix)

    # ---------------------------------------------------------------- tracks

    def current_track(self) -> Track | None:
        """The history track this session is working in, or ``None``.

        ``None`` has two causes and they are deliberately not distinguished here, because
        the answer is the same either way -- do not write: either nothing has connected
        yet, or the stored setting names a track the backend does not offer. The second is
        resolved to ``None`` rather than to the deployment default on purpose: silently
        answering a request for one dataset from another is the contamination failure in
        reverse, and the annotator would conclude their track was empty.
        """
        return resolve_track(self.tracks, self.settings.track)

    def _track_name(self) -> str:
        """The track name to send as ``X-Track``, or ``""`` for "the deployment default".

        Empty is a legitimate value on a *read* -- it is what the API does with any request
        that names no track -- so this is not the same question as :meth:`current_track`
        returning ``None``. Writes go through :meth:`_require_track`, which is.
        """
        track = self.current_track()
        return track.name if track else ""

    def _require_track(self, action: str) -> Track | None:
        """The track, or ``None`` after saying why there is not one. For writes only."""
        if self._registry_pending:
            self._fail(f"Cannot {action}: wait for the selected track's styles to load.")
            return None
        track = self.current_track()
        if track is None:
            stored = self.settings.track
            if stored and self.tracks:
                self._fail(
                    f"Cannot {action}: this profile is set to history track {stored!r}, "
                    "which the backend does not offer. It may have been renamed, or this "
                    "credential may not be permitted to use it. Pick one from the panel."
                )
            else:
                self._fail(f"Cannot {action}: no history track is selected. Connect first.")
            return None
        if track.archived:
            self._fail(f"Cannot {action}: {track.warning()}")
            return None
        return track

    def set_track(self, name: str) -> None:
        """Switch the session to another history track, re-pointing every loaded layer.

        REFUSED WHILE ANY PLUGIN LAYER HAS UNSAVED EDITS, and that refusal is the whole
        reason this is a controller method rather than a setting write. Switching tracks
        re-points every layer, and ``setDataSource`` on a layer with a dirty edit buffer
        discards those edits with no prompt and no undo. Ten minutes of drawing would
        vanish because somebody changed a combo box.
        """
        if self.dock is None:
            return
        self._track_change_serial += 1
        serial = self._track_change_serial
        self._registry_pending = False
        if name == self.settings.track:
            return
        dirty = layer_tools.dirty_layers()
        if dirty:
            self.dock.set_tracks(self.tracks, self.settings.track)
            self._message(
                "Save or discard your edits first: "
                + ", ".join(sorted(layer.name() for layer in dirty))
                + " have unsaved changes, and switching tracks re-points every layer, "
                "which would discard them without asking.",
                Qgis.MessageLevel.Warning,
            )
            return

        track = resolve_track(self.tracks, name)
        if name and track is None:
            self.dock.set_tracks(self.tracks, self.settings.track)
            self._fail("That history track is unavailable. Connect again to refresh the list.")
            return
        if self.publishing:
            self.dock.set_tracks(self.tracks, self.settings.track)
            self._message(
                "Wait for publishing to finish before changing tracks.", Qgis.MessageLevel.Warning
            )
            return
        if self.registry is None:
            # Discovery can succeed while a later connection request fails. Let
            # the user choose an offered environment and reconnect; there is no
            # loaded registry with which to repoint existing layers safely yet.
            self.settings.set("track", name)
            self.dock.set_tracks(self.tracks, name)
            self._refresh_track_banner()
            self.connect_backend()
            return
        url = self.settings.api_base_url
        authcfg = self.settings.authcfg_for(track.name if track else "")
        registry_path = str(self.settings.get("class_registry_path"))
        self._registry_pending = True
        self.dock.set_tracks(self.tracks, self.settings.track)
        self.dock.set_status(f"Loading styles for {name or 'the default track'}…")

        def work(feedback):
            return client.fetch_registry(
                url, registry_path, authcfg, feedback, track=track.name if track else ""
            )

        def failed(_message):
            if serial == self._track_change_serial:
                self._registry_pending = False
                self.dock.set_tracks(self.tracks, self.settings.track)

        def ready(registry):
            if serial != self._track_change_serial:
                return
            # Editing can start while the registry request is in flight.
            if layer_tools.dirty_layers():
                failed("")
                self._message(
                    "Save or discard your edits before switching tracks. The current view was kept.",
                    Qgis.MessageLevel.Warning,
                )
                return
            targets = [
                layer
                for layer in layer_tools.plugin_layers()
                if layer_tools.belongs_to_backend(layer, url)
                and not layer_tools.is_date_view(layer)
            ]
            repointed = self._transition_layers(targets, {"track": name}, track, registry=registry)
            self._registry_pending = False
            if repointed is None:
                self.dock.set_tracks(self.tracks, self.settings.track)
                return
            self.registry = registry
            self.dock.set_registry(registry)
            self.dock.set_tracks(self.tracks, self.settings.track)
            for layer in targets:
                self._warn_on_track_mismatch(layer, track)
                self.iface.layerTreeView().refreshLayerSymbology(layer.id())
            self._refresh_access()
            self._refresh_track_banner()
            self._refresh_recorded_bounds()
            self.dock.set_status(
                f"History track: {name or '(deployment default)'} - {repointed} layer(s) re-pointed."
            )
            log(f"Track switched to {name!r}; {repointed} layer(s) re-pointed.")

        self._run_read_task("Load history track styles", work, ready, failed)

    def _refresh_recorded_bounds(self) -> None:
        """Point the historical picker at what the selected track can actually answer."""
        if self.dock is None:
            return
        track = self.current_track()
        self.dock.set_recorded_bounds(
            track.earliest_recorded if track else "", track.name if track else ""
        )

    def _refresh_track_banner(self) -> None:
        """Keep the panel's "you are here" line true. Called after anything that moves it."""
        if self.dock is None:
            return
        track = self.current_track()
        if track is None:
            stored = self.settings.track
            if stored:
                self.dock.set_track_banner(
                    f"<b>Track {stored!r} is not available.</b> Nothing will be written "
                    "until you pick a track this backend offers."
                )
            else:
                self.dock.set_track_banner(
                    "<b>No track selected.</b> Reads use the deployment default; writes "
                    "are refused until you choose one."
                )
            return
        warning = track.warning()
        strays = layer_tools.layers_on_other_tracks(track)
        stray_note = (
            "<br/><b>Loaded from another track:</b> "
            + ", ".join(
                sorted(f"{layer.name()} ({layer_tools.track_of(layer)})" for layer in strays)
            )
            + ". Those layers still talk to the track they were loaded from - the track is "
            "in each layer's own data source - so edits there land in that dataset."
            if strays
            else ""
        )
        environment = "Production" if track.name == "default" else track.describe()
        self.dock.set_track_banner(
            f"<b>Working in: {environment}</b>"
            + (f"<br/><b>{warning}</b>" if warning else "")
            + stray_note
        )

    def _warn_on_track_mismatch(self, layer, track: Track | None) -> None:
        """The cheap half of the canary: read one feature and compare.

        The filter in :func:`~.layers.apply_canaries` makes a propagation failure show
        up as an empty layer. This makes it show up as a sentence, which is the difference
        between "the backend is down" and "you are looking at the wrong dataset".
        """
        try:
            message = layer_tools.track_mismatch(layer, self.registry, track)
        except Exception as exc:  # noqa: BLE001 - a check must never break the thing it checks
            log_warning(f"Could not verify the track of {layer.name()!r}: {exc}")
            return
        if message:
            log_error(f"{layer.name()}: {message}")
            self._message(f"{layer.name()}: {message}", Qgis.MessageLevel.Critical)

    def _persist_url(self) -> str:
        """Save whatever is currently in the URL field and return it.

        Called before every network action rather than only on Connect: the toolbar and
        menu entries can fire without the panel focused, and reading a stale setting while
        a different URL sits in the field is a confusing five minutes.
        """
        if self.dock is not None:
            url = self.dock.api_url()
            if url != self.settings.api_base_url:
                self._advance_session()
            self.settings.set("api_base_url", url)
            self._apply_access()
        return self.settings.api_base_url

    # ---------------------------------------------------------------- connection

    def sign_in(self) -> None:
        """Sign in with Google in the system browser, and store the resulting ID token.

        WHY A BROWSER AND NOT A PASSWORD BOX

        The backend authenticates people by verifying a Google ID token: a signed
        assertion about a verified address, which nothing on this side can forge and which
        this plugin therefore never has to hold a password to obtain. The credential that
        reaches ``QgsAuthManager`` is the same shape as before -- ``Authorization: Bearer
        <token>`` plus ``X-Track`` in an ``APIHeader`` config -- so every downstream
        mechanism, including the one channel that reaches QGIS's own OAPIF requests, is
        untouched. Only where the token comes from has changed.

        The master password is asked for BEFORE the browser opens. Doing it afterwards
        would mean an analyst who dismisses the prompt has consented at Google, has a live
        refresh token in memory, and nowhere to put it.
        """
        if self.signin is not None:
            self._message(
                "A sign-in is already waiting for the browser. Finish it there, or wait "
                f"{oauth.CALLBACK_TIMEOUT_SECONDS} seconds for it to time out.",
                Qgis.MessageLevel.Warning,
            )
            return
        try:
            # Before the browser, like the master-password check below and for the same
            # reason: a source checkout carries no client secret (it is substituted into
            # the released zip -- see core.oauth.CLIENT_SECRET), and discovering that
            # AFTER the analyst has consented at Google means they have granted access to
            # a flow that cannot finish. Google's own message for this is
            # "invalid_request: client_secret is missing", which names nothing they can act on.
            if not (self.settings.oauth_client_secret or oauth.CLIENT_SECRET):
                self._fail(
                    "No OAuth client secret is configured, so sign-in cannot complete. "
                    "A release build carries one; a source checkout needs it set in the "
                    "plugin's settings under 'oauth_client_secret'. Nothing was sent to Google."
                )
                return
            if not auth.master_password_ready():
                self._fail(
                    "The QGIS authentication database was not unlocked, so there is "
                    "nowhere to put the sign-in. Nothing was sent to Google."
                )
                return
            flow = oauth_flow.GoogleSignIn(self.dock)
        except LabelClientError as exc:
            self._fail(str(exc))
            return

        flow.codeReceived.connect(self._exchange_code)
        flow.failed.connect(self._on_sign_in_failed)
        self.signin = flow
        if self.dock is not None:
            self.dock.set_auth_status("Waiting for the browser to finish signing in…")
        try:
            # The previously signed-in address is offered as a hint, so somebody with a
            # personal and a work Google account in the same browser is not silently
            # shown the wrong one -- which produces a token the server correctly refuses,
            # reported as "you do not have access" to a person who does.
            flow.start(login_hint=self.settings.oauth_email)
        except LabelClientError as exc:
            self._abandon_sign_in()
            self._fail(str(exc))
            return
        self._message(
            "Finish signing in with Google in your browser, then return to QGIS.",
            Qgis.MessageLevel.Info,
        )

    def copy_address(self) -> None:
        """Put the signed-in address on the clipboard.

        Exists because of one specific message. When the backend answers "you
        authenticated fine and are not on the access list", the next action is pasting
        that address to an administrator -- and an address retyped from a panel is an
        address that gets a grant written for somebody who does not exist.
        """
        address = self.settings.oauth_email
        if not address:
            self._message(
                "No address to copy - sign in with Google first.", Qgis.MessageLevel.Warning
            )
            return
        clipboard = QApplication.clipboard()
        if clipboard is None:  # pragma: no cover - headless QGIS only
            self._message("No clipboard is available.", Qgis.MessageLevel.Warning)
            return
        clipboard.setText(address)
        self._message(f"Copied {address} to the clipboard.")

    def _abandon_sign_in(self) -> None:
        """Tear the browser flow down. Safe to call when there is none."""
        flow, self.signin = self.signin, None
        if flow is not None:
            flow.abort()
            flow.deleteLater()

    def _exchange_code(self, code: str, verifier: str, redirect: str) -> None:
        """Trade the authorization code for tokens. Main thread; the POST is not.

        Deliberately not done inside :mod:`.oauth_flow`: it is a network request, every
        network request in this plugin runs on a worker thread, and a class that both
        listens on a socket and talks to Google is one with two reasons to change.
        """
        self._abandon_sign_in()
        generation = self._session.generation
        if self.dock is not None:
            self.dock.set_auth_status("Completing sign-in…")

        def work(feedback: QgsFeedback) -> oauth.Credential:
            payload = network.post_form(
                oauth.TOKEN_ENDPOINT,
                oauth.token_request(
                    code,
                    verifier,
                    redirect,
                    client_secret=self.settings.oauth_client_secret or oauth.CLIENT_SECRET,
                ),
                feedback=feedback,
            )
            return oauth.credential_from_token_response(payload, time.time())

        def signed_in(credential):
            if generation == self._session.generation:
                self._store_credential(credential)

        def failed(message):
            if generation == self._session.generation:
                self._on_sign_in_failed(message)

        self.tasks.run("Complete Google sign-in", work, signed_in, failed)

    def _store_credential(self, credential: oauth.Credential) -> None:
        """Write the new ID token into every auth config, reusing every id."""
        existing = self.settings.authcfg_by_track
        if (
            existing
            and self.settings.oauth_email
            and self.settings.oauth_email.casefold() != credential.email.casefold()
            and any(layer.isEditable() for layer in layer_tools.plugin_layers())
        ):
            self._fail(
                "Sign-in was not changed: finish editing before switching Google "
                "accounts, or sign out first. Open edits must not silently be saved "
                "under a different account."
            )
            return
        restoring = False
        if not existing:
            existing = self.settings.signed_out_authcfgs(credential.email)
            restoring = bool(existing)
        try:
            # One config per discovered or previously saved track, plus one naming none.
            # A fresh profile starts with only the un-tracked entry; Connect fans it out
            # after discovery. Returning profiles renew every saved config even before
            # discovery, reusing ids so saved projects and loaded layers keep working.
            stored = auth.store_id_token_for_tracks(
                credential.id_token,
                [track.name for track in self.tracks],
                existing,
                restore_missing=restoring,
            )
            renewable = auth.store_refresh_token(credential.refresh_token)
        except LabelClientError as exc:
            self._fail(str(exc))
            return

        self.settings.set_authcfg_by_track(stored)
        self.settings.set("signed_out_connection", "")
        self.settings.set_oauth_session(credential.email, credential.expires_at)
        self._advance_session()
        self._refresh_auth_label(signed_in=True)
        self._arm_refresh_timer()
        self._refresh_access()

        covered = len([name for name in stored if name])
        note = f" Covers {covered} track(s)." if covered else ""
        who = credential.email or "your Google account"
        self._message(f"Signed in as {who}.{note}", Qgis.MessageLevel.Success)
        if restoring:
            self._message(
                "Reconnected your existing layers. Editing sessions and unsaved edits "
                "were preserved. If a save failed while signed out, use Save Layer Edits "
                "to retry; saving still requires your current server permissions.",
                Qgis.MessageLevel.Info,
            )
        if not renewable:
            # Said out loud rather than discovered in an hour. Without a stored refresh
            # token the session simply dies mid-afternoon, and every layer starts 401ing
            # with no obvious cause.
            self._message(
                "This QGIS build could not store the renewal token, so this sign-in will "
                "expire in about an hour and you will have to sign in again.",
                Qgis.MessageLevel.Warning,
            )
        # Deferred work waits on a *renewal*, not on a first sign-in, but replaying it here
        # too costs nothing and covers the analyst who was told to sign in again.
        self._run_deferred()

    def _on_sign_in_failed(self, message: str) -> None:
        self._abandon_sign_in()
        self._session.cancel_pending()
        if message.startswith(oauth.SignInCancelledError.__name__):
            # Closing the consent tab is a decision, not a fault, and reporting it in red
            # trains people to ignore red.
            self._message("Sign-in was cancelled. Nothing was changed.", Qgis.MessageLevel.Warning)
            self._refresh_auth_label()
            return
        self._fail(message)
        self._refresh_auth_label()

    # ------------------------------------------------------------- staying signed in

    def _credential_needs_refresh(self) -> bool:
        """True when the stored ID token is about to die, or already has."""
        return oauth.needs_refresh(self.settings.oauth_expires_at, time.time())

    def _defer_until_fresh(self, resume: Callable[[], None]) -> bool:
        """Park `resume` behind a renewal if one is due. True when it was parked.

        THE LAZY HALF OF THE EXPIRY STORY, and the half that covers the case the timer
        cannot: a laptop suspended over lunch wakes with a dead token and a timer that
        fired late or not at all. Checking here -- on the way into anything that will put
        a credential on the wire -- means the repair happens before the 401 rather than
        after it, which matters because a 401 from QGIS's own provider cannot be retried.

        Callers pass a bound call to themselves, so a renewal simply re-runs the action
        the analyst asked for. :attr:`SessionCoordinator.resuming` stops that re-run from deferring itself
        again; without it a renewal that somehow did not move the expiry would loop.
        """
        if self._session.resuming or not self._credential_needs_refresh():
            return False
        return self._refresh_credential(resume=resume)

    def _refresh_credential(
        self, resume: Callable[[], None] | None = None, quiet: bool = False
    ) -> bool:
        """Renew the ID token from the stored refresh token. True when it took the action.

        `quiet` is for the clock-driven paths -- the startup timer and the 401 net -- where
        a locked authentication database is a state to report in the panel, not a red
        message bar over a QGIS window the analyst has only just opened. When an action is
        waiting behind the renewal, the same condition is a hard failure and says so.
        """
        if resume is not None:
            self._session.defer(resume)
        if self._session.refreshing:
            return True

        def refuse(message: str) -> bool:
            self._session.cancel_pending()
            if quiet:
                log_warning(message)
                if self.dock is not None:
                    self.dock.set_auth_status(message)
            else:
                self._fail(message)
            self._session.repairing = False
            return True

        try:
            if not auth.master_password_ready(prompt=not quiet):
                # Rewriting an auth config needs qgis-auth.db unlocked THIS session. An
                # analyst who dismissed the prompt has a session that cannot renew itself,
                # and the generic failure that produces reads as a backend outage.
                return refuse(
                    "Unlock the QGIS authentication database to stay signed in "
                    "(Settings > Options > Authentication). Storing the master password "
                    "in your operating system's keychain stops this recurring."
                )
            refresh_token = auth.read_refresh_token()
        except LabelClientError as exc:
            return refuse(str(exc))

        if not refresh_token:
            return refuse(
                "Your Google sign-in has expired and there is no stored renewal token, so "
                "it cannot be renewed silently. Click Sign in with Google."
            )

        self._session.refreshing = True
        generation = self._session.generation

        def work(feedback: QgsFeedback) -> oauth.Credential:
            payload = network.post_form(
                oauth.TOKEN_ENDPOINT,
                oauth.refresh_request(
                    refresh_token,
                    client_secret=self.settings.oauth_client_secret or oauth.CLIENT_SECRET,
                ),
                feedback=feedback,
            )
            # A refresh reply carries no refresh_token of its own; the one we sent stays
            # valid and is threaded through so the credential is complete either way.
            return oauth.credential_from_token_response(
                payload, time.time(), refresh_token=refresh_token
            )

        def renewed(credential):
            if generation == self._session.generation:
                self._on_refreshed(credential)

        def failed(message):
            if generation == self._session.generation:
                self._on_refresh_failed(message)

        try:
            self.tasks.run("Renew Google sign-in", work, renewed, failed)
        except Exception as exc:  # noqa: BLE001 - task submission can fail before a callback exists
            failed(str(exc))
        return True

    def _on_refreshed(self, credential: oauth.Credential) -> None:
        """Rewrite every auth config under its existing id, then resume what was waiting.

        REWRITING RATHER THAN REPLACING IS THE WHOLE POINT. The authcfg id is written into
        every layer's data source and into any saved project, so a renewal that minted new
        ids would leave every open layer pointing at a credential that no longer exists --
        an hourly self-inflicted outage. :func:`.auth.store_id_token` reuses the id and
        clears QGIS's cached copy of it, so the provider's next request carries the new
        token.
        """
        self._session.end_refresh()
        try:
            stored = auth.store_id_token_for_tracks(
                credential.id_token,
                [track.name for track in self.tracks],
                self.settings.authcfg_by_track,
            )
            if credential.refresh_token:
                # Google rotates refresh tokens in some configurations. Storing whatever
                # came back keeps the next renewal working; storing nothing would make the
                # session die at the first rotation, a week or a month later.
                auth.store_refresh_token(credential.refresh_token)
        except LabelClientError as exc:
            self._session.cancel_pending()
            self._session.repairing = False
            self._fail(f"Could not store the renewed sign-in: {exc}")
            return

        self.settings.set_authcfg_by_track(stored)
        self.settings.set_oauth_session(
            credential.email or self.settings.oauth_email, credential.expires_at
        )
        self._refresh_auth_label()
        self._arm_refresh_timer()
        log("Renewed the Google sign-in.")
        try:
            self._refresh_access()
        except Exception as exc:  # noqa: BLE001 - a failed access task must not discard queued reads
            self._report(f"Could not check account access: {exc}")

        if self._session.repairing:
            self._session.repairing = False
            # The honest gap, stated in words. QGIS's OAPIF provider made the request that
            # failed and this plugin is not in its path, so a fresh credential cannot
            # un-fail it. Saying "signed in again" and stopping there leaves the analyst
            # looking at an empty layer that will stay empty.
            self._message(
                "Your sign-in was renewed. Reload the layer to retry a failed read. "
                "If saving failed, use Save Layer Edits to retry; your edits were preserved.",
                Qgis.MessageLevel.Warning,
            )
        self._run_deferred()

    def _on_refresh_failed(self, message: str) -> None:
        self._session.end_refresh(discard_pending=True)
        # SignInExpired means the refresh token is dead -- revoked, or expired because the
        # OAuth consent screen is still in testing mode. Retrying cannot fix it and saying
        # "the backend failed" sends the analyst to the wrong place entirely.
        if message.startswith(oauth.SignInExpiredError.__name__):
            log_warning(message)
            if self.dock is not None:
                self.dock.set_auth_status(
                    "Sign-in expired. Click Sign in with Google to sign in again."
                )
            self._message(message.partition(": ")[2] or message, Qgis.MessageLevel.Critical)
            return
        # _report, not _fail: see its docstring. A renewal refused with 401 must not
        # provoke another renewal.
        self._report(f"Could not renew the Google sign-in: {message}")

    def _run_deferred(self) -> None:
        """Replay the actions that were waiting on a fresh credential."""
        self._session.resume(
            lambda exc: self._report(f"Could not resume the requested action: {exc}")
        )

    def _arm_refresh_timer(self) -> None:
        """Schedule the silent renewal for five minutes before the token dies.

        Single-shot and re-armed after each renewal rather than a repeating interval,
        because the interval is not constant: it is derived from the token that was
        actually issued, and a repeating timer would drift away from it.

        A delay of zero is a legitimate outcome and fires on the next event loop turn --
        which is exactly what should happen when QGIS starts with a token that expired
        overnight.
        """
        if self.dock is None:
            return
        if self.refresh_timer is None:
            # Parented to the dock so Qt destroys it with the panel; see unload().
            self.refresh_timer = QTimer(self.dock)
            self.refresh_timer.setSingleShot(True)
            self.refresh_timer.timeout.connect(self._on_refresh_timer)
        self.refresh_timer.stop()
        expires_at = self.settings.oauth_expires_at
        if not expires_at:
            # No Google session: nothing to renew, and an armed timer would nag about a
            # credential this plugin did not issue.
            return
        delay = oauth.seconds_until_refresh(expires_at, time.time())
        self.refresh_timer.start(int(delay * 1000))

    def _on_refresh_timer(self) -> None:
        self._refresh_credential(quiet=True)

    def sign_out_and_clear_network(self) -> None:
        """Sign out, then clear what QGIS remembers about the network. See netreset."""
        self.sign_out(clear_network=True)

    def sign_out(self, clear_network: bool = False) -> None:
        """Remove every credential, and revoke the grant at Google.

        Local removal alone would leave a live, long-lived refresh token on the analyst's
        Google account after the panel said the sign-in was gone. "Signed out" has to be
        true on both sides or it is not a statement about anything.

        ``clear_network`` also clears QGIS's download cache, retires open connections and
        removes saved certificate exceptions for this plugin's servers (netreset), in a
        second message. That runs after the revocation, not before. Behind an intercepting
        proxy, removing the exception for Google's endpoint first would put a certificate
        warning in front of the revoke request. Rejecting it, as the person should, would
        leave the grant live while the panel said "Signed out".
        """
        self._abandon_sign_in()
        stored = self.settings.authcfg_by_track
        self.settings.remember_signed_out_connection()
        refresh_token = ""
        try:
            if auth.master_password_ready(prompt=False):
                # Read BEFORE the configs go, and only if the database is already unlocked:
                # revocation is a courtesy and must never provoke a master-password prompt
                # in the middle of signing out.
                refresh_token = auth.read_refresh_token()
        except LabelClientError as exc:
            log_warning(str(exc))

        removed = 0
        if stored:
            try:
                # Every entry, not just the current track's. One credential left behind is
                # a token still on disk after the analyst was told it was gone.
                removed = auth.remove_all(stored)
            except LabelClientError as exc:
                log_warning(str(exc))
        self.settings.set_authcfg_by_track({})
        self.settings.clear_oauth_session()
        # Licensed pixels do not outlive the sign-in: every grant is forgotten and every
        # cached chunk deleted, and open streamed layers stop drawing.
        self.imagery.sign_out()
        self._advance_session()
        self._write_access = None
        self._access_context = None
        self._apply_access()
        self._session.cancel_pending()
        self._arm_refresh_timer()
        self._refresh_auth_label()
        text = f"Signed out. {removed} credential(s) removed."
        then: Callable[[], None] | None = None
        if clear_network:
            # Both the saved URL and the one in the field, read now: the field is where the
            # next Connect goes, and it may not have been saved yet.
            field_url = self.dock.api_url() if self.dock is not None else ""
            then = partial(
                self._clear_network, netreset.hosts_for(self.settings.api_base_url, field_url)
            )
            text += " Clearing QGIS's network cache next."
        self._message(text)

        if refresh_token:
            self._revoke(refresh_token, then=then)
        elif then is not None:
            # After this message is on screen: deleting a large cache blocks the main
            # thread, and a click followed by a frozen window says nothing.
            QTimer.singleShot(0, then)

    def _clear_network(self, hostports: set[str]) -> None:
        """Run netreset.clear and say what it did. Any step that failed makes it a warning."""
        cleared = netreset.clear(hostports)
        parts = [
            "Cleared QGIS's download cache"
            if cleared.download_cache
            else "Could not clear QGIS's download cache"
        ]
        if cleared.exceptions_removed:
            parts.append(
                "removed saved certificate exceptions for " + ", ".join(cleared.exceptions_removed)
            )
        sentences = [" and ".join(parts) + "; the plugin's next requests use fresh connections."]
        if cleared.exceptions_failed:
            sentences.append(
                "Could not remove the saved certificate exceptions for "
                + ", ".join(cleared.exceptions_failed)
                + ": remove them in Settings > Options > Authentication > Manage certificates."
            )
        if cleared.exceptions_error:
            sentences.append(
                f"Could not check every saved certificate exception ({cleared.exceptions_error})."
            )
        # The one thing a plugin cannot reach: QGIS keeps "Ignore" in memory. See netreset.
        sentences.append(
            "If you clicked Ignore on a certificate warning, restart QGIS too: "
            "QGIS remembers that choice until it restarts."
        )
        if cleared.complete:
            self._message(" ".join(sentences))
        else:
            sentences.append("Details are in the CVI Label Client log.")
            self._message(" ".join(sentences), Qgis.MessageLevel.Warning)

    def _revoke(self, refresh_token: str, then: Callable[[], None] | None = None) -> None:
        """Tell Google the refresh token is dead. Best effort, and it says so on failure.

        Failure is logged rather than raised: the local credentials are already gone, so
        the analyst IS signed out of this plugin, and a red bar claiming otherwise would be
        wrong in the direction that matters. What the log line buys is somebody being able
        to find out later that the grant is still live in the Google account settings.

        ``then`` runs once the revocation has finished, however it finished.
        """

        def work(feedback: QgsFeedback) -> None:
            network.post_form(
                oauth.REVOCATION_ENDPOINT,
                oauth.revocation_request(refresh_token),
                feedback=feedback,
            )

        def revoked(_result: Any) -> None:
            log("Revoked the Google sign-in at Google.")
            if then is not None:
                then()

        def failed(message: str) -> None:
            log_warning(
                "Signed out locally, but Google did not confirm the sign-in was revoked "
                f"({message}). Remove this plugin's access from your Google account "
                "settings if that matters to you."
            )
            if then is not None:
                then()

        # Reported even when cancelled from the task manager: "Google did not confirm" is
        # then still true, and ``then`` still has to run.
        self.tasks.run("Revoke Google sign-in", work, revoked, failed, deliver_when_cancelled=True)

    def connect_backend(self) -> None:
        """Fetch the collection list and the class registry."""
        if self.dock is None:
            return
        # Every path that will put a credential on the wire asks first. See
        # _defer_until_fresh: the renewal re-runs this method once it lands.
        if self._defer_until_fresh(self.connect_backend):
            return
        url = self._persist_url()
        if not url:
            self._fail("Enter the API URL first.")
            return
        # A per-track APIHeader credential adds X-Track after request headers
        # are prepared. Discovery must not inherit a saved production header
        # when the URL now points at a dev-only deployment.
        authcfg = self.settings.authcfg_for("")
        registry_path = str(self.settings.get("class_registry_path"))
        tracks_path = str(self.settings.get("tracks_path"))
        capabilities_path = str(self.settings.get("capabilities_path"))
        selected_track_name = self.settings.track
        self._track_change_serial += 1
        serial = self._track_change_serial
        self._registry_pending = True
        self.bulk_capability = None
        self.bootstrap_style_supported = False
        self._publish_backend_url = ""

        self.dock.set_status("Connecting…")
        context = self._permission_context()
        discovery: dict[str, Any] = {}

        def work(feedback: QgsFeedback) -> dict[str, Any]:
            # Worker thread. Nothing here may touch widgets, iface or QgsProject.
            #
            # Tracks first, and NOT fatal if the endpoint is missing. A backend that
            # predates history tracks answers 404 here, and refusing to connect over it
            # would make this plugin version unusable against it -- so the panel says
            # there are no tracks and every write is refused, which is the honest state
            # rather than a broken one.
            tracks = _fetch_tracks_or_none(url, tracks_path, authcfg, feedback)
            discovery["tracks"] = tracks
            # Read discovery data from the advertised default when a saved
            # environment is unavailable. Keep the saved selection unchanged:
            # the user must choose an offered track before writing anything.
            selected = resolve_track(tracks, selected_track_name) or resolve_track(tracks, "")
            track = selected.name if selected else ""
            capabilities = _fetch_capabilities_or_empty(
                url, capabilities_path, authcfg, feedback, track=track
            )
            return {
                "tracks": tracks,
                "registry_track": track,
                "connection_serial": serial,
                "collections": (
                    client.fetch_collections(url, authcfg, feedback, track=track)
                    + client.fetch_class_layers(url, authcfg, feedback, track=track)
                ),
                "registry": client.fetch_registry(
                    url, registry_path, authcfg, feedback, track=track
                ),
                "bulk_capability": bulk.parse_capabilities(capabilities),
                "collection_roles": capabilities.get("collection_roles", {}),
                "bootstrap_style_supported": bootstrapstyles.supported(capabilities),
                "publish_backend_url": url,
                "write_access": self._fetch_access(url, authcfg, feedback),
                "access_context": context,
            }

        def failed(_message):
            if serial == self._track_change_serial:
                self._registry_pending = False
                self.registry = None
                if "tracks" in discovery:
                    self.tracks = discovery["tracks"] or []
                    self.dock.set_tracks(self.tracks, self.settings.track)
                    self._refresh_track_banner()
                self.dock.set_connected(False)

        self._run_read_task("Connect to labeling API", work, self._on_connected, failed)

    def _on_connected(self, result: dict[str, Any]) -> None:
        if self.dock is None:
            return
        if result.get("connection_serial", self._track_change_serial) != self._track_change_serial:
            return
        self._registry_pending = False
        tracks = result["tracks"] or []
        try:
            stored = auth.ensure_track_configs(
                [track.name for track in tracks], self.settings.authcfg_by_track
            )
        except LabelClientError as exc:
            self.dock.set_connected(False)
            self.registry = None
            self._fail(str(exc))
            return
        self.settings.set_authcfg_by_track(stored)
        self._refresh_auth_label()
        self.collections = result["collections"]
        self.collection_roles = result.get("collection_roles", {})
        self.bulk_capability = result.get("bulk_capability")
        self.bootstrap_style_supported = result.get("bootstrap_style_supported", False)
        self._publish_backend_url = result.get("publish_backend_url", "")
        self.registry = result["registry"]
        self.tracks = tracks
        if "write_access" in result:
            self._write_access = result.get("write_access")
            # _run_read_task already guards backend/account/config identity. Renewal
            # may have advanced expiry while this captured connection was retried.
            self._access_context = self._permission_context()
        self._apply_access()

        # If the stored track has gone -- renamed, archived away, or this credential is no
        # longer permitted to use it -- the setting is NOT rewritten to the default. The
        # panel shows nothing selected and every write is refused until a person chooses,
        # because quietly moving somebody to another dataset is the failure this whole
        # feature exists to prevent.
        self.dock.set_tracks(self.tracks, self.settings.track)
        selected = self.current_track()
        style_track = result.get("registry_track", selected.name if selected else "")
        # repoint_for and repair_track_auth re-point layers in there, and repoint_for
        # builds the new source without the retired date.
        with self._own_repoints():
            self._apply_current_catalog(stored, style_track)
        self.dock.set_connected(True)
        self._refresh_track_banner()
        self._refresh_recorded_bounds()
        track = self.current_track()
        where = f" Track: {track.name}." if track else " No track selected."
        self.dock.set_status(
            f"Connected. {len(self.collections)} collection(s), "
            f"{len(self.registry)} class(es) in the registry, "
            f"{len(self.tracks)} history track(s).{where}"
        )
        log(
            f"Connected: {len(self.collections)} collections, "
            f"{len(self.registry)} classes from {self.registry.source_url}, "
            f"{len(self.tracks)} tracks"
        )
        self._offer_upload(self.startup.refresh_layers)

    def _offer_upload(self, then: Callable[[], None]) -> None:
        """Connect's only question. Uploading is silent unless something needs attention."""
        native: list = []
        if self.pending is not None:
            try:
                native = self.pending.uploadable()
            except (LabelClientError, ValueError, TypeError) as exc:
                self._message(str(exc), Qgis.MessageLevel.Critical)
                return
        local = self.push_local.changed_layers() if self.push_local is not None else []
        if not native and not local:
            if self.pending is not None:
                self.pending.report_attention()
            then()
            return
        names = sorted(
            {layer.name().split(" [Unpushed:", 1)[0] for layer in native}
            | {layer.name().removeprefix("[Unpushed] ") for layer in local}
        )
        answer = QMessageBox.question(
            self.iface.mainWindow(),
            "CVI Label Client",
            "Upload local changes?\n\n" + "\n".join(names),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            if self.pending is not None:
                self.pending.report_attention(skip={layer.id() for layer in native})
            then()
            return

        def upload_local() -> None:
            if local and self.push_local is not None:
                self.push_local.on_connected(then)
            else:
                then()

        if native:
            self.pending.on_connected(upload_local)
        else:
            if self.pending is not None:
                self.pending.report_attention()
            upload_local()

    def _apply_current_catalog(self, stored: dict[str, str], style_track: str) -> None:
        """Refresh class choices and clean loaded layers from current discovery."""
        loaded = {layer_tools.collection_of(layer) for layer in layer_tools.plugin_layers()}
        # Each mode button loads every member; native tree groups still preserve the
        # server's class and geometry metadata.
        groups = collection_groups.group_by_mode(
            classlayers.visible_collections(
                self.collections, self.bulk_capability, self.collection_roles
            )
        )
        self.dock.set_collections(groups, checked=loaded)
        readonly_groups = collection_groups.group_by_mode(
            classlayers.readonly_collections(
                self.collections, self.bulk_capability, self.collection_roles
            )
        )
        self.dock.set_readonly_collections(readonly_groups)
        references = collection_groups.group_by_mode(
            classlayers.reference_collections(
                self.collections, self.bulk_capability, self.collection_roles
            )
        )
        self.dock.set_reference_collections(references, checked=loaded)
        layertree.group_existing_layers(QgsProject.instance(), groups + readonly_groups)
        self.dock.set_registry(self.registry)
        selected = self.current_track()
        class_metadata = {
            c.collection_id: c.class_layer for c in self.collections if c.class_layer is not None
        }
        collection_titles = {c.collection_id: c.display_name for c in self.collections}
        for layer in layer_tools.plugin_layers():
            if not layer_tools.belongs_to_backend(layer, self.settings.api_base_url):
                continue
            layer_tools.refresh_plugin_layer_title(
                layer, collection_titles.get(layer_tools.collection_of(layer), "")
            )
            track_authcfg = stored.get(layer_tools.track_of(layer))
            if track_authcfg:
                try:
                    layer_tools.repair_track_auth(layer, track_authcfg, self.settings.api_base_url)
                except LabelClientError as exc:
                    self._message(str(exc), Qgis.MessageLevel.Warning)
            if layer_tools.track_of(layer) != style_track:
                continue
            # A dated snapshot has its own schema, inferred at that date. Its
            # collection ID is also used by the live class layer, so the live
            # manifest must not replace the snapshot's saved field definitions.
            metadata = (
                None
                if layer_tools.is_date_view(layer)
                else class_metadata.get(layer_tools.collection_of(layer))
            )
            if metadata and metadata != layer_tools.class_layer_metadata(layer):
                if (
                    layer.isEditable()
                    or layer.isModified()
                    or layer.customProperty("cvi/pending_state", "")
                ):
                    self._message(
                        f"Save or recover edits in {layer.name()}, then Pull all remote or "
                        "Connect again to load new attributes.",
                        Qgis.MessageLevel.Warning,
                    )
                else:
                    if layer.providerType() != layer_tools.CLASS_PROVIDER:
                        layer_tools.repoint_for(
                            layer, self.settings, self.registry, selected, class_metadata=metadata
                        )
                    # Class providers append newly discovered columns during the
                    # normal connection refresh without pruning existing ones.
                    layer_tools.configure_class_columns(layer, dict(metadata))
            refreshed = layer_tools.refresh_generated_style(layer, self.registry)
            if layer_tools.refresh_generated_captions(layer, self.registry) or refreshed:
                self.iface.layerTreeView().refreshLayerSymbology(layer.id())

    # -------------------------------------------------------------------- layers

    def push_all_local(self) -> None:
        """Share the same reviewed upload between the menu and panel."""
        if self.dock is None or self.push_local is None:
            return
        state = self.activities.state
        renewing = self._session.resuming and state.count == 1
        if (state.busy and not renewing) or self._registry_pending or self.publishing:
            self._message("Wait for the current operation before pushing local edits.")
            return
        if not self.registry or self._current_write_access() is not True:
            self._message("Connect with label write access before pushing local edits.")
            return
        if self._defer_until_fresh(self.push_all_local):
            return
        self.push_local.push_all()

    def pull_all_remote(self) -> None:
        """Refresh class discovery and loaded labels without Connect's upload path."""
        if self.dock is None:
            return
        # Renewal resumes queued actions before its task releases the activity.
        state = self.activities.state
        renewing = self._session.resuming and state.count == 1
        if (state.busy and not renewing) or self._registry_pending or self.publishing:
            self._message("Wait for the current operation before pulling remote labels.")
            return
        if not self.registry or not self.settings.authcfg:
            self._message("Sign in and Connect before pulling remote labels.")
            return
        track = self.current_track()
        if track is None:
            self._message("Choose an environment and Connect before pulling remote labels.")
            return
        if self._defer_until_fresh(self.pull_all_remote):
            return
        url = self.settings.api_base_url
        registry_path = str(self.settings.get("class_registry_path"))
        authcfg = self.settings.authcfg_for(track.name)
        serial = self._track_change_serial
        self._registry_pending = True
        self.dock.set_status("Refreshing classes and remote labels…")

        def work(feedback):
            return (
                client.fetch_collections(url, authcfg, feedback, track=track.name)
                + client.fetch_class_layers(url, authcfg, feedback, track=track.name),
                client.fetch_registry(url, registry_path, authcfg, feedback, track=track.name),
            )

        def failed(_message):
            if serial == self._track_change_serial:
                self._registry_pending = False

        def ready(result):
            if serial != self._track_change_serial or self.current_track() != track:
                return
            self._registry_pending = False
            self.collections, self.registry = result
            self._apply_current_catalog(self.settings.authcfg_by_track, track.name)
            self._finish_pull_all_remote(track)

        self._run_read_task("Refresh classes and remote labels", work, ready, failed)

    def _finish_pull_all_remote(self, track: Track) -> None:
        """Reload clean live providers after class discovery has updated the panel."""
        collection_ids = {
            collection.collection_id
            for collection in self.collections
            if classlayers.collection_role(collection, self.bulk_capability, self.collection_roles)
            in {"editable", "current"}
        }
        activity = self.activities.begin()
        self.dock.set_status("Pulling remote labels…")
        try:
            result = refresh_connected_layers(
                self.settings.api_base_url, track=track.name, collection_ids=collection_ids
            )
        finally:
            activity.close()
        summary = (
            f"Updated {len(self.registry)} classes; refreshed "
            f"{len(result.refreshed)} loaded label layer(s) in {track.name}."
        )
        if result.editing:
            summary += f" Left {len(result.editing)} layer(s) with unsaved edits as they are."
        if result.failed:
            summary += f" {len(result.failed)} layer(s) could not refresh."
        if not (result.refreshed or result.editing or result.failed):
            summary = (
                f"Updated {len(self.registry)} classes. No loaded label layers in this environment. "
                "Add read only or editable layers first."
            )
        details = []
        if result.editing:
            details.append("Local edits preserved: " + ", ".join(result.editing))
        details.extend(result.failed)
        self.dock.set_status(summary)
        self._message(
            summary,
            Qgis.MessageLevel.Warning
            if result.failed or result.editing
            else Qgis.MessageLevel.Info,
            "\n".join(details),
        )

    def load_collections(self, collection_ids: Sequence[str], *, read_only: bool = False) -> None:
        """Add layers in the requested mode and configure them from the registry.

        Layer creation is on the main thread on purpose. Building a ``QgsVectorLayer``
        does its own network round trip, but a layer cannot be constructed on a worker
        thread and handed to ``QgsProject``, so this is the same trade QGIS's own Browser
        panel makes.

        A collection that mixes geometry types is REFUSED by
        :func:`~.layers.create_layer` and arrives here as an ordinary error, warned about
        and skipped like any other. It is not split into one filtered layer per geometry
        family, and that was measured rather than assumed: the subset filter does reach
        the provider, but QGIS types a layer BEFORE applying it, so each part came back
        filtered to one family and typed as another and drew nothing at all. What an
        analyst loads instead is the deployment's per-geometry collections, which are
        typed at the database and need nothing from this method.
        """
        if self.dock is None or not collection_ids:
            return
        if self._registry_pending:
            self._fail("Wait for the selected track's styles to load before adding layers.")
            return
        if not self.registry:
            self._fail("Connect first: the class registry drives layer configuration.")
            return
        # The most important of these gates. Each layer built below hands an authcfg to
        # QGIS's own OAPIF provider, which then fetches with no plugin code in its path --
        # so a token that dies here produces a layer that 401s and cannot be retried.
        if self._defer_until_fresh(
            lambda: self.load_collections(collection_ids, read_only=read_only)
        ):
            return

        titles = {c.collection_id: c.display_name for c in self.collections}
        groups = collection_groups.group_by_mode(
            classlayers.visible_collections(
                self.collections, self.bulk_capability, self.collection_roles
            )
            + classlayers.current_collections(
                self.collections, self.bulk_capability, self.collection_roles
            )
        )
        class_metadata = {
            c.collection_id: c.class_layer for c in self.collections if c.class_layer is not None
        }
        readonly_ids = {
            c.collection_id
            for c in classlayers.current_collections(
                self.collections, self.bulk_capability, self.collection_roles
            )
        }
        project = QgsProject.instance()
        # Historical layers deliberately do not count as "already loaded". The whole use
        # case is the live layer and one or more past-belief layers open together, and a
        # historical layer occupying its collection's slot would make the live one
        # unloadable -- silently, by a `continue`.
        # May be None, and that is allowed for a READ: the API answers a request naming no
        # track from the deployment default, which is the right thing for somebody looking
        # around. Writes are the ones that refuse -- see _require_track.
        track = self.current_track()
        if track is None and any(cid in class_metadata for cid in collection_ids):
            requested = self.settings.track or "the deployment default"
            self._fail(
                f"Cannot import class layers: environment {requested!r} is not available "
                "on the connected API. Choose an available Environment at the bottom "
                "of the panel, or change the API URL and Connect again."
            )
            return
        existing = {
            (
                layer_tools.collection_of(layer),
                bool(layer.customProperty("cvi/read_only_view", False))
                or layer_tools.collection_of(layer) in readonly_ids,
            )
            for layer in layer_tools.live_layers()
            if layer_tools.belongs_to_backend(layer, self.settings.api_base_url)
            and layer_tools.track_of(layer) == (track.name if track else "")
            # A layer still filtered by the retired global date does not show this
            # collection's current labels, so adding the collection again must not be a
            # silent `continue` -- the stale-date warning tells the analyst to do exactly that.
            and not layer_tools.saved_valid_time_of(layer)
        }

        added = 0
        import_group = None
        activity = self.activities.begin()
        try:
            for collection_id in collection_ids:
                view_only = read_only or collection_id in readonly_ids
                identity = (collection_id, view_only)
                if identity in existing:
                    continue
                title = titles.get(collection_id, collection_id)
                if view_only and collection_id in class_metadata:
                    title += " (read only)"
                try:
                    layer = layer_tools.create_layer(
                        self.settings,
                        collection_id,
                        title,
                        self.registry,
                        track,
                        class_metadata=class_metadata.get(collection_id),
                        read_only=view_only,
                    )
                except LabelClientError as exc:
                    log_warning(str(exc))
                    self._message(str(exc), Qgis.MessageLevel.Warning)
                    continue
                if self._refuse_unpinned_historical(layer, collection_id):
                    continue
                if collection_id in class_metadata:
                    layer_tools.configure_class_columns(layer, dict(class_metadata[collection_id]))
                layer_tools.apply_registry(layer, self.registry)
                if view_only:
                    layer.setCustomProperty("cvi/read_only_view", True)
                    layer.setReadOnly(True)
                if import_group is None:
                    caption = (
                        "Read-only layers"
                        if read_only or all(cid in readonly_ids for cid in collection_ids)
                        else "Editable layers"
                    )
                    import_group = layertree.new_import_group(project, track, caption)
                layertree.add_collection_layer(project, layer, groups, parent=import_group)
                existing.add(identity)
                added += 1
                self._warn_on_track_mismatch(layer, track)
        finally:
            activity.close()

        self._apply_access()
        self._refresh_track_banner()
        where = f" on track {track.name}" if track else ""
        self.dock.set_status(f"Loaded {added} layer(s){where}.")

    def _refuse_unpinned_historical(self, layer, collection_id: str) -> bool:
        """Refuse a transaction-time collection checked in the collection list.

        The failure this closes is the one this codebase keeps ruling against. That
        collection's view resolves at ``now()`` when no instant reaches it, so a layer built
        from the collection list would load, be full of features, be titled after a
        past-belief view, and show **the present**. Populated and wrong.

        Recognised by shape rather than by id -- the echo column, whose name comes from the
        registry -- because collection ids are a deployment's choice. The id is remembered
        on the way past, so the panel's own control does not have to ask for it later.
        """
        if not self.registry:
            return False
        names = [field.name() for field in layer.fields()]
        if not recorded.exposes_recorded_axis(names, self.registry.fields):
            return False
        self.settings.set("recorded_collection", collection_id)
        self._message(recorded.unpinned_warning(collection_id), Qgis.MessageLevel.Warning)
        log_warning(recorded.unpinned_warning(collection_id))
        return True

    def apply_as_of(self) -> None:
        """Re-point every plugin layer at the chosen valid-time instant.

        Historical layers included, and that is correct rather than an oversight: "what we
        believed in January about what was true in March" is exactly the bitemporal query
        the backend answers, and re-pointing carries each layer's own instant through --
        see :func:`~.layers.repoint_for`, which reads it off the layer rather than being
        told.
        """
        if self.dock is None:
            return
        dirty = layer_tools.dirty_layers()
        if dirty:
            # Like a track switch, changing the valid-time view rebuilds the provider.
            # Keep both the source and the controls at their current values until the
            # analyst has dealt with the native QGIS edit buffer.
            self.dock.set_as_of(self.settings.as_of)
            self.dock.set_as_of_mechanism(self.settings.as_of_mechanism.value)
            self._message(
                "Save or discard your edits before changing the valid-time view: "
                + ", ".join(sorted(layer.name() for layer in dirty))
                + " have unsaved changes.",
                Qgis.MessageLevel.Warning,
            )
            return
        as_of = self.dock.as_of()
        mechanism = AsOfMechanism.parse(self.dock.as_of_mechanism())
        track = self.current_track()
        targets = [
            layer for layer in layer_tools.plugin_layers() if not layer_tools.is_date_view(layer)
        ]
        changed = self._transition_layers(
            targets,
            {
                "as_of_enabled": as_of is not None,
                "as_of_date": as_of.isoformat() if as_of else "",
                "as_of_mechanism": mechanism.value,
            },
            track,
        )
        if changed is None:
            self.dock.set_as_of(self.settings.as_of)
            self.dock.set_as_of_mechanism(self.settings.as_of_mechanism.value)
            return

        self._apply_access()
        summary = describe(as_of, mechanism)
        self.dock.set_status(f"{summary} - {len(targets)} layer(s) updated.")
        self._refresh_axes()
        log(summary)

    def _transition_layers(self, targets, changes, track, *, registry=None):
        """One foreground activity owns the complete change, including rollback."""
        activity = self.activities.begin()
        try:
            # Committed, the re-pointed layers no longer ask for the retired date; rolled
            # back, they still do.
            with self._own_repoints():
                return transition(
                    targets,
                    self.settings,
                    changes,
                    registry if registry is not None else self.registry,
                    track,
                )
        except TransitionError as exc:
            self._fail(str(exc))
            return None
        finally:
            activity.close()

    # --------------------------------------------------- transaction time

    def request_recorded_view(self) -> None:
        """Open the historical view using the panel's chosen instant.

        Deliberately not a second date dialog. Two pickers for one axis is two places for
        the remembered default to live and two chances for them to disagree about what UTC
        means; and the panel is where the instant, the floor and the two-axis status line
        already are.
        """
        if self.dock is None:
            return
        self.dock.setVisible(True)
        moment = self.dock.recorded_at()
        if not moment:
            self._message(
                # No angle brackets: the message bar renders HTML and would drop "<Date>".
                "Choose a valid instant under 'Labels as we have known on' in the panel, "
                "then press Add read-only layers for this date.",
                Qgis.MessageLevel.Info,
            )
            return
        self.open_recorded_view(moment)

    def open_recorded_view(self, moment: str) -> None:
        """Add all geometry families as known then, without a ground-date filter."""
        self._open_date_layers(moment, historical=True)

    def open_ground_view(self, moment: str) -> None:
        """Add all geometry families valid on this date under current knowledge."""
        self._open_date_layers(moment, historical=False)

    def _open_date_layers(self, moment: str, *, historical: bool) -> None:
        """Stage a complete, typed, read-only view before adding any project layers.

        Date-aware servers describe each class at the chosen instant. Older servers
        retain the typed legacy path, which also includes ended validity intervals.
        """
        if self.dock is None:
            return
        if self._registry_pending or not self.registry:
            self._fail("Connect first: the class registry drives layer configuration.")
            return
        if self._defer_until_fresh(lambda: self._open_date_layers(moment, historical=historical)):
            return
        parsed = recorded.parse_instant(moment)
        if parsed is None:
            self._fail(
                f"{moment!r} is not an instant this plugin can send. Expected "
                "YYYY-MM-DDTHH:MM:SSZ - pick one from the panel rather than typing it."
            )
            return
        try:
            # The picker's ceiling already stops this, but the panel is a view and the
            # controller must not depend on a widget constraint: the bounds are set at
            # Connect, and a Connect that failed leaves them unset.
            if historical:
                recorded.validate(parsed)
            elif any((parsed.hour, parsed.minute, parsed.second, parsed.microsecond)):
                raise LabelClientError("Choose a ground date at midnight UTC from the panel.")
        except LabelClientError as exc:
            self._fail(str(exc))
            return

        if any(
            item.class_layer and item.class_layer.get("temporal_views") is True
            for item in self.collections
        ):
            track = self.current_track()
            if track is None:
                self._fail("Choose an available Environment before importing date-view layers.")
                return
            url = self.settings.api_base_url
            registry = self.registry
            serial = self._track_change_serial
            authcfg = self.settings.authcfg_for(track.name)
            view = "recorded" if historical else "ground"
            self.dock.set_status("Loading class layers for the selected date…")

            def work(feedback):
                return client.fetch_class_layers(
                    url, authcfg, feedback, track=track.name, view=view, instant=moment
                )

            def loaded(collections):
                if (
                    self.current_track() != track
                    or self.registry is not registry
                    or self._track_change_serial != serial
                    or self._registry_pending
                ):
                    return
                self._add_date_layers(moment, historical=historical, collections=collections)

            self._run_read_task("Discover date-view class layers", work, loaded)
            return
        self._add_date_layers(moment, historical=historical)

    def _add_date_layers(self, moment, *, historical, collections=None):
        """Add one complete snapshot; a failed provider leaves the project unchanged."""
        parsed = recorded.parse_instant(moment)
        groups = collection_groups.group_by_mode(collections) if collections is not None else ()
        if collections is not None:
            specifications = [
                (item.collection_id, item.display_name, item.class_layer) for item in collections
            ]
            if not specifications:
                self.dock.set_status("No labels exist for the selected date; no layers were added.")
                return
        else:
            specifications = self._legacy_date_specifications(historical)
            if specifications is None:
                return

        track = self.current_track()
        view_settings = PendingSettings(
            self.settings,
            {
                "as_of_enabled": not historical,
                "as_of_date": parsed.date().isoformat() if not historical else "",
                "as_of_mechanism": AsOfMechanism.DATETIME.value,
            },
        )
        caption = f"known on {moment}" if historical else f"valid on the ground on {parsed.date()}"
        staged = []
        activity = self.activities.begin()
        try:
            for collection_id, title, metadata in specifications:
                options = {"class_metadata": metadata} if metadata is not None else {}
                layer = layer_tools.create_layer(
                    view_settings,
                    collection_id,
                    f"{title} — {caption} (read only)",
                    self.registry,
                    track,
                    recorded_at=moment if historical else "",
                    read_only=True,
                    **options,
                )
                if metadata is not None:
                    layer_tools.configure_class_columns(layer, dict(metadata))
                layer.setCustomProperty(layer_tools.DATE_VIEW_PROPERTY, True)
                layer.setCustomProperty(layer_tools.VALID_AT_PROPERTY, "" if historical else moment)
                layer.setCustomProperty("cvi/read_only_view", True)
                layer_tools.apply_registry(layer, self.registry, historical=historical)
                layer.setReadOnly(True)
                layer.setAutoRefreshMode(Qgis.AutoRefreshMode.Disabled)
                # Each button asks for one axis. The canvas Temporal Controller
                # must not silently introduce a second date filter.
                layer.temporalProperties().setIsActive(False)
                if not historical:
                    layer.setAbstract(
                        f"Read-only labels valid at {moment}, using current server knowledge. "
                        "Existing project layers are unchanged."
                    )
                staged.append(layer)
        except LabelClientError as exc:
            self._fail(f"No date-view layers were added: {exc}")
            return
        finally:
            activity.close()

        project = QgsProject.instance()
        import_group = layertree.new_import_group(project, track, f"Read-only layers {caption}")
        for layer in staged:
            layertree.add_collection_layer(project, layer, groups, parent=import_group)
            self._warn_on_track_mismatch(layer, track)
            if historical:
                self._warn_if_writable(layer)
        if historical:
            self.settings.set_recorded_at(moment)
            self._refresh_axes(moment)
        else:
            self._date_view_caption = (
                f"Last added: labels valid on the ground on {parsed.date()} (midnight UTC) "
                "· Current knowledge · Read only"
            )
            self._refresh_axes()
        self.dock.set_status(
            f"Added {len(staged)} read-only layers — {caption}. Existing layers are unchanged."
        )
        log(
            f"Added complete date view ({caption}) on track {track.name if track else '(default)'}."
        )

    def _legacy_date_specifications(self, historical):
        """Older APIs expose three geometry families instead of date-aware classes."""
        role = "historical" if historical else "editable"
        candidates = [
            item.collection_id
            for item in self.collections
            if item.class_layer is None
            and classlayers.collection_role(item, self.bulk_capability, self.collection_roles)
            == role
        ]
        routes = routing.build_routes(candidates)
        families = (routing.POLYGON, routing.LINE, routing.POINT)
        if set(routes.by_family) != set(families):
            self._fail(
                "This backend must expose separate polygon, line and point collections "
                "for this date view. No layers were added; reconnect after updating the backend."
            )
            return None

        captions = {routing.POLYGON: "Polygons", routing.LINE: "Lines", routing.POINT: "Points"}
        return [(routes.by_family[family], captions[family], None) for family in families]

    def _warn_if_writable(self, layer) -> None:
        """Say so if the server let a pinned request look editable.

        :func:`~.layers.mark_read_only` has already made the layer safe on this side, so
        this is not a fix -- it is the observation that a *different* client, one that knows
        nothing about any of this, would have been allowed to edit a past belief. That is a
        server-side misconfiguration and it is worth a loud line rather than a quiet
        workaround.
        """
        if not layer_tools.provider_advertises_writes(layer):
            return
        message = (
            f"{layer.name()}: the server advertised this historical layer as WRITABLE. "
            "The plugin has forced it read-only, but the editability probe should have "
            "come back without the write verbs for a request naming an instant. Report "
            "this: another client would be allowed to edit a past belief."
        )
        log_error(message)
        self._message(message, Qgis.MessageLevel.Critical)

    def _report_recorded_view(self, layer, moment: str, track: Track | None) -> None:
        """Say what was added, and -- when it is empty -- which kind of empty it is."""
        if self.dock is None:
            return
        try:
            count = int(layer.featureCount())
        except (TypeError, ValueError):
            count = -1
        track_name = track.name if track else ""
        if count == 0:
            note = recorded.empty_view_message(
                moment, track_name, track.earliest_recorded if track else ""
            )
            self._message(note, Qgis.MessageLevel.Warning)
            log_warning(note)
        else:
            self._message(recorded.read_only_reason(moment), Qgis.MessageLevel.Info)
        counted = f"{count} feature(s)" if count >= 0 else "an unknown number of features"
        self.dock.set_status(f"Added {layer.name()} - {counted}.")
        self._refresh_axes(moment)
        log(f"Historical layer added at {moment} on track {track_name or '(default)'}.")

    # ------------------------------------------------------------------------ QA

    def show_history(self) -> None:
        """Show every recorded belief about the selected label."""
        if not self.registry:
            self._fail("Connect first.")
            return
        if self._defer_until_fresh(self.show_history):
            return
        # Across every label layer, not the first one found. Labels are served as one
        # collection per geometry type, so "the label layer" is two or three layers and
        # the selection is on whichever one the analyst clicked in. Asking only the first
        # would answer "select exactly one label" to somebody who has exactly one label
        # selected, in the other layer.
        candidates = layer_tools.find_label_layers(self.registry)
        if not candidates:
            self._fail("No label layer loaded.")
            return
        with_selection = [
            (candidate, list(candidate.getSelectedFeatures())) for candidate in candidates
        ]
        chosen = [(candidate, features) for candidate, features in with_selection if features]
        if len(chosen) != 1 or len(chosen[0][1]) != 1:
            self._message(
                "Select exactly one label first, in one label layer. History is per "
                "label, keyed on its immutable label_id.",
                Qgis.MessageLevel.Warning,
            )
            return
        layer, selected = chosen[0]

        field = self.registry.fields.label_id
        index = layer.fields().indexOf(field)
        label_id = selected[0].attribute(index) if index >= 0 else None
        if not label_id:
            self._fail(
                f"The selected feature has no {field}. History needs the server-assigned "
                "identity; a feature that has never been saved does not have one yet."
            )
            return

        collection = str(self.settings.get("history_collection")).strip()
        if not collection:
            collection = self._ask_history_collection()
            if not collection:
                return
            self.settings.set("history_collection", collection)

        url = self.settings.api_base_url
        authcfg = self.settings.authcfg
        track = self._track_name()

        def work(feedback: QgsFeedback):
            return client.fetch_history(
                url,
                collection,
                str(label_id),
                authcfg,
                field,
                limit=HISTORY_LIMIT,
                feedback=feedback,
                track=track,
            )

        self._run_read_task(
            "Fetch label history",
            work,
            lambda entries: self._on_history(str(label_id), entries, track),
        )

    def _ask_history_collection(self) -> str:
        return self._ask_collection(
            "History collection", "Which collection serves the label audit trail?", role="audit"
        )

    def _ask_collection(self, title: str, question: str, role: str = "") -> str:
        """Ask which collection serves a purpose, rather than assuming a name.

        Collection ids are a deployment's choice. Guessing one and failing produces a
        404 that reads like an outage; asking once and remembering costs a dialog.
        """
        eligible = [
            collection
            for collection in self.collections
            if not role
            or classlayers.collection_role(collection, self.bulk_capability, self.collection_roles)
            == role
        ]
        # Unknown legacy servers still permit an explicit choice. Metadata is never
        # offered as a label/history layer, and no permission is inferred here.
        if not eligible:
            eligible = [
                c
                for c in self.collections
                if classlayers.collection_role(c, self.bulk_capability, self.collection_roles)
                != "metadata"
            ]
        choices = [c.collection_id for c in eligible] or [""]
        value, accepted = QInputDialog.getItem(
            self.iface.mainWindow(), title, question, choices, 0, False
        )
        return value if accepted else ""

    def _collection_setting(self, key: str, title: str, question: str) -> str:
        """A remembered collection id, asked for once."""
        stored = str(self.settings.get(key)).strip()
        if stored:
            return stored
        role = {"recorded_collection": "historical", "extent_collection": "extent"}.get(key, "")
        chosen = self._ask_collection(title, question, role=role).strip()
        if chosen:
            self.settings.set(key, chosen)
        return chosen

    def _ask_label_collection(self, eligible: list[Collection]) -> str:
        """Choose a verified destination family using the server's display names."""
        groups = collection_groups.group_by_mode(eligible)
        choices = [f"{group.display_name} ({', '.join(group.collection_ids)})" for group in groups]
        value, accepted = QInputDialog.getItem(
            self.iface.mainWindow(),
            "Label destination",
            "Which editable collection should receive these labels?",
            choices,
            0,
            False,
        )
        if not accepted or value not in choices:
            return ""
        return groups[choices.index(value)].collection_ids[0]

    def _label_routes(self) -> routing.CollectionRoutes:
        """Resolve geometry routes only among destinations advertised for writes.

        The registry and historical views also appear in /collections. An old saved
        preference must never turn either into a bootstrap destination. Bulk capabilities
        identify label destinations directly; older deployments must explicitly advertise
        collection write support before the plugin offers their collections for publishing.
        """
        if self._publish_backend_url != self.settings.api_base_url:
            self._fail("Connect to this backend before choosing upload destinations.")
            return routing.CollectionRoutes()
        if self.bulk_capability is not None:
            eligible = [
                collection
                for collection in self.collections
                if self.bulk_capability.serves(collection.collection_id)
            ]
        else:
            eligible = [
                c for c in self.collections if c.transactional is True and c.class_layer is None
            ]
        listed = [collection.collection_id for collection in eligible]
        if not listed:
            self._fail(
                "This connection did not advertise any verified upload destinations. "
                "Connect again; if this persists, ask an administrator to check the "
                "capabilities endpoint or collection write metadata. Nothing was published."
            )
            return routing.CollectionRoutes()
        preferred = str(self.settings.get("label_collection")).strip()
        routes = routing.build_routes(listed, preferred=preferred)
        if not routes:
            chosen = self._ask_label_collection(eligible)
            if not chosen or chosen not in listed:
                return routing.CollectionRoutes()
            # Resolve siblings immediately: choosing a point collection must not send
            # this run's polygons into it and only become correct on the next run.
            routes = routing.build_routes(listed, preferred=chosen)
        if routes:
            self.settings.set(
                "label_collection", routes.stem if routes.by_family else routes.untyped
            )
            log(f"Publish routing: {routes.describe()}")
        return routes

    def _on_history(self, label_id: str, entries, track: str = "") -> None:
        if self.dock is None:
            return
        if not entries:
            # Naming the track matters most on the empty answer. label_history is scoped to
            # one track by row-level security, so "no history" from the wrong track and
            # "no history" from the right one are the same sentence and opposite facts.
            where = f" on track {track}" if track else ""
            self._message(f"No history recorded for {label_id}{where}.")
            return
        if len(entries) >= HISTORY_LIMIT:
            # An audit trail silently cut off at the limit reads as the whole story.
            self._message(
                f"Showing the {HISTORY_LIMIT} most recent recorded beliefs for this "
                "label. There may be older ones.",
                Qgis.MessageLevel.Warning,
            )
        HistoryDialog(label_id, entries, self.iface.mainWindow(), track=track).exec()

    def check_coverage(self) -> None:
        """Flag labels sitting outside any exhaustive survey extent for their class."""
        if self.dock is None:
            return
        track = self.current_track()
        if track is None or track.name != "dev":
            self._message("Survey coverage checks are available only in Development (dev).")
            return
        if not self.registry:
            self._fail("Connect first.")
            return
        # EVERY label layer, checked separately. Labels are served as one collection per
        # geometry type, so checking the first one found would examine the polygons, say
        # nothing about the points it never read, and report a clean project. A coverage
        # check that is silently partial is worse than no check: its silence is believed,
        # and what it silently omits is the 872 cooling units this check exists for.
        label_layers = layer_tools.find_label_layers(self.registry)
        extent_layer = layer_tools.find_extent_layer(self.registry)
        if not label_layers:
            # qa.check_coverage says this better than a bespoke sentence here would, and
            # says it identically whichever layer is missing.
            label_layers = [None]

        reports = []
        try:
            for label_layer in label_layers:
                report, coverage_by_fid = qa.check_coverage(
                    label_layer, extent_layer, self.registry
                )
                # Select the problem features so the finding is on the canvas, not in a
                # dialog -- per layer, because a feature id is only meaningful in its own.
                label_layer.selectByIds(
                    [
                        fid
                        for fid, coverage in coverage_by_fid.items()
                        if coverage in ("unsurveyed", "partial")
                    ]
                )
                reports.append((label_layer.name(), report))
        except LabelClientError as exc:
            self._fail(str(exc))
            return

        # The track is named on the coverage result for the same reason it is named on an
        # empty history: "all labels are inside an exhaustive extent" is a different fact
        # about a test dataset than about the analysts' one, and the sentence alone cannot
        # tell them apart.
        track = self.current_track()
        # One line per layer, named. A merged count would hide which geometry the finding
        # is in, and that is the first thing the analyst needs in order to go and look.
        summary = "; ".join(f"{name}: {report.summary()}" for name, report in reports)
        if track is not None:
            summary = f"[{track.name}] {summary}"
        self.dock.set_qa_result(summary)
        clean = all(report.clean for _name, report in reports)
        level = Qgis.MessageLevel.Success if clean else Qgis.MessageLevel.Warning
        self._message(summary, level)
        log(summary)

        # Unioned across the layers: a class with no exhaustive extent is missing one
        # whichever layer its labels came from.
        classes_without_extents = sorted(
            {class_id for _name, report in reports for class_id in report.classes_without_extents}
        )
        if classes_without_extents:
            self._message(
                f"{len(classes_without_extents)} class(es) have no survey extent in this view.",
                Qgis.MessageLevel.Warning,
                "These classes have labels here but no exhaustive labeled_extent among "
                f"the extents checked on history track {track.name if track else '(unknown)'}:"
                "\n\n"
                + "\n".join(f"  - {class_id}" for class_id in classes_without_extents)
                + "\n\nThat ground is UNKNOWN to the export pipeline, not negative. "
                "Recording where you swept cannot be reconstructed later.\n\n"
                # The extent layer is fetched with the canvas restriction on, so this is
                # a statement about the current view, not about the whole deployment -- and
                # now about one track, because both layers are scoped to it.
                "Scoped to the current map extent AND to this history track: an extent "
                "declared elsewhere in the country, or on another track, is not counted "
                "here.",
            )

    # ----------------------------------------------------------------- bootstrap

    def publish_local_layers(self) -> None:
        """Send the vector layers open in this project to the backend as new labels.

        The bootstrap path, and the one the analyst's whole existing workflow has to pass
        through once: 1,246 features in dated folders of shapefiles, becoming the founding
        dataset of a system that finally has identity and history. Everything is previewed
        first, because the server assigns identity and therefore nothing here can
        recognise a second run as a repeat.
        """
        if self.dock is None:
            return
        if self.publishing:
            self._message(
                "A publish is already running. Wait for it, or cancel it from the task "
                "manager in the status bar.",
                Qgis.MessageLevel.Warning,
            )
            return
        url = self._persist_url()
        if not url:
            self._fail("Enter the API URL first.")
            return
        if self._apply_access() is False:
            self._message(
                "Your account has read-only access. Ask an administrator for write access "
                "before publishing labels.",
                Qgis.MessageLevel.Warning,
            )
            return
        if not self.registry:
            self._fail("Connect first: the class registry is what the layers are mapped onto.")
            return
        # Before the preview dialog, not after it. This is the one irreversible bulk write,
        # and a token that expires between the preview and the send leaves a publish that
        # stopped halfway with no way to tell which features landed.
        if self._defer_until_fresh(self.publish_local_layers):
            return
        # Before the dialog, not inside it. A preview that cannot say which dataset it
        # would write into is a preview of nothing -- and this is the plugin's one
        # irreversible bulk write, so the refusal belongs in front of the whole flow
        # rather than on a greyed-out button at the end of it.
        track = self._require_track("publish")
        if track is None:
            return

        sources = publish_tools.describe_layers()
        if not sources:
            self._message(
                "No local vector layers in this project. Layers loaded from the backend "
                "are excluded - they are already there, and QGIS's OAPIF provider edits "
                "them in place.",
                Qgis.MessageLevel.Warning,
            )
            return

        # Resolved BEFORE the preview, because the preview has to show it. Which collection
        # a layer's features are created in is decided by the layer's geometry type, and a
        # routing decision the analyst cannot see before committing is one they discover
        # afterwards -- in a system where identity is server-assigned and nothing can find
        # those rows again to move them.
        routes = self._label_routes()
        if not routes:
            return

        dialog = PublishDialog(
            sources,
            self.registry,
            self.iface.mainWindow(),
            track=track,
            routes=routes,
            bootstrap_style_supported=self.bootstrap_style_supported,
        )
        try:
            accepted = dialog.exec() == QDialog.DialogCode.Accepted
            plan = dialog.plan()
        finally:
            # Parented to the main window, so Qt keeps the C++ object alive after the last
            # Python reference goes and unload() has nothing to detach it with. Publishing
            # three times would otherwise leave three hidden dialogs -- each still holding
            # a whole ClassRegistry -- as children of the QGIS window for the session.
            dialog.deleteLater()
        if not accepted:
            return
        selected = list(plan.selected())
        if not selected:
            return
        if not self._confirm_republish(plan):
            return

        extent_collection = ""
        if any(layer_plan.choice.declare_extent for layer_plan in selected):
            extent_collection = self._collection_setting(
                "extent_collection",
                "Survey extent collection",
                "Which collection holds the survey extents (labeled_extent)?",
            )

        try:
            # Main thread: builds the thread-safe feature sources and transforms the
            # worker will use. See publish.prepare for why this cannot happen in run().
            prepared = publish_tools.prepare(selected)
        except LabelClientError as exc:
            self._fail(str(exc))
            return

        request = publish_tools.PublishRequest(
            base_url=url,
            # The fallback only. Every prepared layer carries the collection its geometry
            # routed it to; this is what a deployment serving one untyped collection
            # resolves to, and it is empty when the routes are typed.
            collection_id=routes.untyped,
            authcfg=self.settings.authcfg_for(track.name),
            layers=prepared,
            extent_collection=extent_collection,
            fields=self.registry.fields,
            track=track.name,
            # Reuse the capability that established the preview destinations. Legacy
            # servers with explicit collection write metadata can still probe for bulk
            # support on the worker before using their single-feature endpoint.
            capabilities_path=self.settings.get("capabilities_path"),
            chunk_size=self.settings.get("publish_chunk_size"),
            verified_bulk=self.bulk_capability,
            bootstrap_style_supported=self.bootstrap_style_supported,
        )

        self.publishing = True
        destinations = ", ".join(plan.collections()) or routes.untyped
        self.dock.set_publish_status(
            f"Publishing {plan.total_features()} feature(s) to {destinations} "
            f"on track {track.name}…"
        )

        def work(feedback: QgsFeedback) -> PublishReport:
            # Worker thread. Nothing here may touch widgets, iface or QgsProject.
            return publish_tools.publish(request, feedback)

        def failed(message: str) -> None:
            self._end_publish()
            self._fail(message)

        self.tasks.run(
            f"Publish local layers to {track.name}",
            work,
            lambda report: self._on_published(selected, routes.untyped, report, track.name, url),
            failed,
            # A cancelled publish is not a discarded read: part of it is already on the
            # server, and the user needs the summary saying which part.
            deliver_when_cancelled=True,
        )

    def _end_publish(self) -> None:
        self.publishing = False
        self._apply_access()

    def _confirm_republish(self, plan: PublishPlan) -> bool:
        """Make a second publish of the same layer a deliberate act.

        The plugin cannot deduplicate: identity is the server's, so it has no way to ask
        "is this feature already there?". What it can do is remember that it sent this
        layer once and refuse to let the second send be an accident.
        """
        repeats = plan.republished()
        if not repeats:
            return True
        # The track is in the question, not only in the record lines. "Publish a second
        # copy?" and "publish a second copy into the analysts' dataset?" are the same
        # click and different decisions.
        where = f" into history track {plan.track_name!r}" if plan.track_name else ""
        answer = QMessageBox.warning(
            self.iface.mainWindow(),
            "These layers have been published before",
            "\n\n".join(
                f"{layer_plan.source.name}: {layer_plan.source.previous.describe()}"
                for layer_plan in repeats
                if layer_plan.source.previous
            )
            + f"\n\nPublishing again adds a second copy of every feature{where}. Continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _on_published(
        self,
        plans,
        collection_id: str,
        report: PublishReport,
        track: str = "",
        backend_url: str = "",
    ) -> None:
        self._end_publish()
        current_track = self.current_track()
        same_context = (
            current_track is not None
            and current_track.name == (track or report.track)
            and (not backend_url or backend_url == self.settings.api_base_url)
        )
        if self.registry is not None and report.style_results and same_context:
            self.registry = bootstrapstyles.update_registry(self.registry, report.style_results)
        if self.dock is None:
            return
        # Stamped on the main thread, after the fact, and after a partial run too: "some
        # of this is already up there" is exactly what a cancelled run leaves behind.
        # The track is passed explicitly rather than read from the panel: by now the
        # selection may have moved, and the stamp records where these features went.
        publish_tools.stamp_published(plans, report, collection_id, track=track)

        self.dock.set_publish_status(report.summary())
        level = Qgis.MessageLevel.Success if report.clean else Qgis.MessageLevel.Warning
        self._message(report.summary(), level)
        log(report.summary())
        results = PublishReportDialog(report, self.iface.mainWindow())
        try:
            results.exec()
        finally:
            # See publish_local_layers: parented to the main window, so nothing else
            # detaches it.
            results.deleteLater()
