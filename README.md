# CVI Label Client

## Class layers and attribute columns

The plugin asks the server for its class-layer capability on **Connect**.
When supported, **Add editable layers** adds separate platform class layers. A class that
accepts several geometry families has separate point, line and polygon child layers;
multipart features stay in their corresponding family. Source attributes appear as
ordinary editable columns using the original field names as aliases. New features
receive the layer's class automatically.
Generated layer names start with **CVI** so they remain recognizable outside a
group. Existing generated names update on connection; custom user names are kept.

**Add read only layers** uses those same class layers and attribute columns, with
editing disabled. Read-only and editable copies can coexist in the project. On
older servers, the read-only action keeps using the legacy current-label views.

On servers advertising `native_add_field`, editable class layers support QGIS's
native **New field / Add Field** action in the attribute table. Enter a name and
type, edit values, then use **Save Layer Edits** as usual. Adding a field is local;
feature saves write its values into the existing JSON source attributes. There is
no separate column-creation API or database migration. Other clients discover the
column from saved data when they reconnect. Text, integer, decimal, boolean, date
and date/time columns are supported; JSON stores dates as text. A column that has
no saved values has no inferable server type. Local column definitions survive in
the saved QGIS project, and uncommitted fields and values use the recovery journal.

**Remove unused fields on import**, under **Label layers**, is enabled by default.
When adding supported class layers, optional attributes that are NULL/missing on
every feature in that class and geometry family are omitted from the local layer.
The decision covers the whole selected track, not just the visible map. Zero,
false and empty text count as values. Server data and required identity fields are
retained. Turn the option off before adding layers to include all discovered
attributes. It does not remove columns from an active editing session or prune a
newly added local field when refreshing.

New classes and fields are discovered on Connect and **Pull all remote**. Save or
recover pending edits before refreshing a changed field schema; existing dirty
layers are never replaced.
Local uploads continue through the established bulk API, preserving all source data.
Servers without the new capability keep the existing geometry-layer interface. An
authentication, network or malformed-capability error is reported rather than silently
downgrading. Version 0.3.3 is distributed through the usual stable plugin repository.
The new backend capability is enabled on development servers first; the same plugin
keeps the legacy interface on production servers until they advertise support.
Use a separate QGIS profile when testing the development server so your production
project and saved connection stay separate.

The **Environment** selector is collapsed at the bottom of the panel, immediately
below **Bootstrap**. The current track remains visible beneath the connection controls.

A QGIS 3.44 plugin for a bitemporal geospatial labeling backend that speaks
**OGC API - Features** (Parts 1, 2 and 4).

Legacy layers use QGIS's native OAPIF provider. Capability-enabled class layers use
the plugin's provider to support native field creation and JSON-backed columns;
the attribute table, edit buffer, undo and digitising remain native QGIS controls.
These class layers load their collection into a local in-memory cache, then save
feature edits through the authenticated API with revision conflict checks.

---

## What it does, and why each part exists

| | Why QGIS cannot do it |
|---|---|
| **Authentication** — signs in with Google, stores the resulting token in `QgsAuthManager`, puts its seven-character id in every layer URI, and **renews it before it expires** | QGIS can hold a credential, but something has to obtain it, reference it and replace it. QGIS 3.44 can carry an ID token itself, but only by evicting the `X-Track` header from the credential and only until the first refresh, after which it sends an expired one forever |
| **Collections and class vocabulary** — read from the backend at connect time | Categories, styles, attribute schemas and form order live in the server's class registry. Anything compiled into the plugin would drift from the web UI the first time someone adds a class |
| **As-of date** — pins layers to one instant of *valid* time | The Temporal Controller cannot drive `datetime`: its filter is a function node the Part 1 compiler refuses, so it filters client-side and downloads the whole collection. Sending the instant server-side is a plugin job |
| **Historical view** — adds a read-only layer showing what the team *believed* at a chosen instant | Transaction time has no OGC parameter at all. It travels as a per-layer request header, which is also the only transport that reaches the `OPTIONS` probe QGIS uses to decide whether a layer is editable |
| **History tracks** — chooses which isolated dataset you are working in, and puts it in every request | The isolation is row-level security in the database. QGIS has no concept of it, and the native provider makes its own requests, so the track has to be in each layer's own data source or it is never sent |
| **QA** — a label's edit history, and a survey-coverage check | Both are questions about the backend's schema, not about the map |
| **Bootstrap** — publishes the local vector layers already open in the project as the founding dataset | The provider edits a collection it is already connected to. It has no concept of a shapefile that has never been part of one, and no way to map a decade of ad-hoc column names onto a class registry |

The attribute table and digitising tools are stock QGIS. Class-provider caching and
JSON field mapping are implemented by the plugin; legacy layers retain native
OAPIF reading, paging and writes.

---

## Installing

### From the plugin repository (recommended)

**Plugins → Manage and Install Plugins → Settings → Add**, then:

```
https://github.com/Compute-Visibility-Institute/qgis-label-client/releases/latest/download/plugins.xml
```

No username, no password, no VPN, and **no QGIS master password prompt during install**.
The plugin then behaves like an official one: searchable, installable, with upgrade badges.

Version 0.2.0 uses the stable feed. **Show also experimental plugins** is not required.

### From a zip

Download the `.zip` from a [release](https://github.com/Compute-Visibility-Institute/qgis-label-client/releases)
and use **Install from ZIP**. No auto-updates this way.

---

## Configuring

Open the **CVI Label Client** panel from the toolbar, then:

1. **API URL** — the landing page of your deployment's OGC API - Features endpoint.
   New profiles default to the reference deployment's public API. A saved URL takes
   precedence; use the API URL shown on your deployment's setup page for another backend.
2. **Sign in with Google** — opens your browser. Pick your work account, approve the
   consent screen, close the tab. The resulting token goes straight into `QgsAuthManager`
   (`qgis-auth.db`, encrypted) and the plugin keeps only the seven-character reference.
   The first credential you ever store makes QGIS ask you to set a **master password**,
   which is **unrecoverable if forgotten**. That is why signing in is an explicit button
   and not a side effect of loading a layer — and why it is worth letting your operating
   system's keychain remember it, since the token renewal needs that database unlocked.
3. **Connect** — lists the collections, the history tracks and the class registry.
4. Check the current track shown below **Connection**. New profiles on the production
   server select production (`default`). To change it, expand **History track** at the
   bottom of the panel.
5. Under **Label layers**, choose **Add read only layers** to view current labels or
   **Add editable layers** to work on them. The editable action adds separate platform
   class layers when supported by the server. Historical views belong to the history
   controls. Survey extents are not offered in the add-layer UI. Imagery is managed
   outside this plugin.

Preferences live in `QgsSettings`; credentials stay in `qgis-auth.db`. Saved QGIS
projects retain layer configuration and locally added field definitions. Unpushed
edits have private recovery journals in the QGIS profile. No credential is written
to a project file or an edit journal.

### Upgrading an existing profile after the deployment moves

Version 0.1.0 changes the default API URL for new profiles. Existing profiles usually
have a saved URL because signing in and connecting persist the field. Updating the
plugin does not change that saved value or the sources in a saved QGIS project.

After the operator confirms the new deployment is ready:

1. Save or discard any outstanding edits while the old service is still available,
   then save a backup copy of the QGIS project. Keep that copy for rollback.
2. Copy the API URL from the new deployment's setup page into **API URL**, then click
   **Connect**. Sign in again if prompted and select the same history track.
3. Note the collections, each historical view's transaction-time instant, valid-time
   settings, and any custom layer styling. Remove the old remote label/history/extent
   layers from this project, keeping your local source layers. **Connect** alone does
   not change existing layer sources, and already-loaded collections are skipped.
4. Load the same checked collections, restore any historical views with their original
   instants, and reapply your saved custom styling.
5. Check the layer sources show the new API, the intended track and time views are
   selected, and your access permissions match expectations. Save the migrated project
   separately before continuing work.

An explicitly configured alternate backend stays unchanged. The plugin does not infer
that two different hosts represent the same deployment.

### Staying signed in

A Google ID token lives about an hour; an editing session does not. The plugin therefore
holds a **refresh token** — encrypted in `qgis-auth.db` as an *auth setting*, deliberately
**not** in the credential's header map, because that map is emitted verbatim as request
headers and a refresh token does not expire. Renewal happens three ways, because no one of
them covers every case:

| | Covers |
|---|---|
| A timer at *expiry minus five minutes* | The normal afternoon. Silent, no browser |
| A check on the way into any action that will put a credential on the wire | A laptop suspended over lunch, where the timer fired late or not at all |
| A repair on `HTTP 401` | Everything else — and it is a **net, not a fix** |

That last row is the honest limit. QGIS's native OAPIF provider makes its own requests and
no plugin code is in their path, so a renewed credential cannot un-fail a request that
already failed: the plugin renews, then says *reload the layer*. This is why the timer is
the primary mechanism rather than the 401 handler.

After reopening QGIS, **Connect** renews an expired sign-in before connecting when its
renewal token is still valid. If a new browser sign-in is needed, use **Sign in with
Google**, then **Connect**; signing out first is unnecessary. Both renewal and browser
sign-in update every saved track credential, even before tracks have been rediscovered,
while retaining the credential IDs used by saved projects and loaded layers.

Signing out removes every stored credential and requests revocation at Google. Open
editing sessions and unsaved changes stay in QGIS, but cannot be saved while signed
out. Signing back into the **same account and backend** restores the existing layers'
credential references without rebuilding their providers or replacing edit buffers.
The plugin retains only the previous email, backend URL and nonsecret credential IDs
for this purpose, including across a plugin reload; the tokens themselves are deleted.
Permissions are checked again, and the server still rejects saves if write access was
removed. Failed saves are not replayed automatically: use **Save Layer Edits** after
signing in. A different account does not reconnect the old editing session.

### Upgrading and reconnecting existing layers

See [the update guide](docs/updating.md) for installation and reload steps.
Upgrading the plugin does not require deleting or re-importing its editable layers.
They are native QGIS layers and survive plugin unload, together with their saved
connection references. Save the QGIS project before an upgrade; if restarting QGIS,
save or export unsaved feature edits first because project files do not store them.

At startup, the **CVI — sign in and connect** popup provides **Sign out**, **Sign in
with Google**, and **Connect**. An existing valid sign-in can go straight to Connect.
The popup is optional: toggle **Show connection prompt on startup** in the panel's
**Backend** section. Open it manually using **Plugins → CVI Label Client → Sign in
and connect…**.

**Connect** refreshes the available collections, tracks, permissions, class/style
metadata, and clean loaded live layers. Native providers fetch current data again
using their existing track, canvas restriction and time filters; this does not download
the whole database or change historical views. Clean editing sessions refresh their
provider data without stopping editing. Pending local changes are kept intact until
those changes are handled. Connect can
repair an outdated credential reference on a non-editing layer; it refuses to rebuild
a provider while editing so unsaved changes are not discarded.

### Unpushed edits and recovery

Editable CVI layers are marked **[Unpushed: count]** while their changes exist only
locally. Each edit silently saves a private recovery journal in the QGIS profile's
`cvi-unpushed` directory, like autosave: editing itself shows no plugin dialogs. The journal keeps attributes (including Chinese text and
typed dates), geometry, and its original account, server, track and collection;
it contains no login tokens. Save the QGIS project too so its layers can be reopened.

When there are local changes to upload, **Connect** asks once: **Upload local
changes?** with the affected layers listed. **Yes** uploads never-submitted pending
edits for the same signed-in account after checking write access and the original
server versions, then refreshes clean layers; success is silent. **No** keeps them
local, and the next Connect asks again. Edits that were not uploaded for any other
reason are reported in one message-bar line. Edits whose server versions changed stay **Unpushed: needs review**. These
are checks before a normal native QGIS save, not a new atomic server locking protocol.
A failed or interrupted save also needs review: native feature creation has no
idempotency key, so replaying an uncertain save could create duplicate features.

Use **Plugins → CVI Label Client → Unpushed edits…**, or **Review…** on the
message after Connect, to see saved recovery copies in plain language, restore one
locally for review, or tick copies and **Delete selected…** to clean up. A copy of
edits still open in QGIS cannot be deleted until they are saved or discarded. See
[upgrading to 0.3.12](docs/updating.md#upgrading-to-0312-unpushed-edits) for copies
kept by earlier versions. Discarding edits in
QGIS deletes their never-submitted recovery copy. A copy recovered from an earlier
session, or one whose save was already attempted, is kept for review.
An already-open edited buffer is never replaced by recovery. New edits made before
old recovery is restored are kept separately and require review. Missing original
layers must be reopened before recovery can be applied; the journal itself remains
available if the project is unavailable.

A save whose outcome the server did not confirm always opens a warning, because
retrying it could create duplicates. Recovery write errors always remain visible in
the QGIS message bar; keep QGIS open and export the edited layer if its local
recovery copy cannot be saved.
Field/schema edits require explicit saving or export rather than automatic recovery.

### Push all local features

**Push all local**, available under **Label layers** and in **Plugins → CVI Label
Client**, saves eligible native pending edits,
then checks local point, line and polygon layers (including multipart geometries).
New or invalid class mappings open the existing upload review; previously reviewed
mappings and exclusions are remembered for that account, server and track. Connect
includes only reviewed layers with new edits in its **Upload local changes?**
question and never opens the review; layers needing review are left to this action. Remote database/WFS layers and unsupported geometries are
not imported automatically.

Before creating features, the plugin reads the destination collections and compares
server label IDs, geometry and attributes. It normalizes coordinate precision to nine
decimal places and ignores polygon ring start/winding and multipart order; line
direction remains significant. Existing matches are skipped. Matching geometry with
different attributes, changed previously uploaded source rows, and uncertain earlier
uploads are held for review instead of creating another copy. This action only creates
missing features: edit the server layers to change or delete existing server labels.

The private `cvi-unpushed/local-uploads.sqlite` journal records content hashes, source
feature references and request outcomes before uploads, without tokens or feature
payloads. Interrupted writes are not automatically replayed. Source references use the
local provider/source and feature ID; replacing files, changing IDs or independently
redrawing a feature can make its prior identity impossible to infer. Separate machines
do not share this journal, and simultaneous imports need coordination.

Reviewed local source layers show **[Unpushed]** after edits. Save local source files and the QGIS project before closing; export memory
layers to a file. The upload journal does not preserve their unsaved feature payloads.

These workflows are included in version 0.2.0. Save remote edits and your QGIS
project before upgrading; recovery journals do not replace saving local source files.

### Pull remote labels

**Pull all remote**, available under **Label layers** and in **Plugins → CVI Label
Client**, refreshes the class list and all loaded live label layers for the
connected server and selected environment. New classes become available under
**Add editable layers** and **Add read only layers**. It is available to read-only
users too. Add layers after pulling if none are loaded.

Pull preserves each layer's existing filters, skips layers with unpushed local
edits, and reports any skipped or failed layers. Historical snapshots and other
environments are left untouched. Pull never uploads local work.

### Why the plugin runs the OAuth flow itself

QGIS 3.44 can carry an OpenID `id_token` into a header, via the OAuth2 auth method's
`extraTokens` map. Two things rule it out here, and both fail silently:

- **it would evict `X-Track`.** One auth config has one method, and `extraTokens` maps
  token-endpoint *response fields* onto headers — it cannot carry a constant. The auth
  config is the only channel that reaches the native provider's requests (see
  `core/recorded.py`), so the track would stop travelling and every read and write would
  resolve to the deployment default;
- **the ID token is captured once and never refreshed.** QGIS sets `extraTokens` only on
  the initial code exchange, so after about an hour it sends an expired JWT forever.

Running the flow in the plugin keeps the header transport that is already proven and buys
a genuinely fresh token every hour with no browser round trip. No client secret is
embedded: this is a Google *Desktop app* client in a public repository, so a secret in it
would not be one, and PKCE (S256) is what binds the exchange.

---

## History tracks

A **track** is an isolated dataset sharing one deployment — one for kicking the tyres, one
the analysts build for real. Labels drawn on one are invisible from the other.

**The plugin does not implement that isolation and cannot weaken it.** It is row-level
security in the database, keyed on a session variable the auth edge sets from an
`X-Track` header. What the plugin does is much smaller, and it exists because every
failure in this area produces data that looks completely correct:

- **It says which track you are on**, in the panel banner, in the publish preview, on the
  Publish button itself, in the confirmation, in the results dialog and in the history
  dialog's title. A polygon drawn into the wrong dataset is indistinguishable from a
  correct one, so the defence is visibility rather than validation.
- **It puts the track in each layer's own data source**, as an `X-Track` request header in
  the URI and in the credential the layer names. That is where it has to be: QGIS's native
  OAPIF provider makes the reads *and* the Part 4 writes itself, so anything not attached
  to the layer is not sent. It also means a layer cannot be redirected by a stale setting,
  and a `.qgz` reopens on the track it was saved on — with the panel saying so when that
  disagrees with your own selection.
- **It carries a canary.** Track-scoped layers also get a `"track_id" = '<uuid>'` clause in
  their filter. Under row-level security that is redundant; if the track ever stops
  reaching the database, `app.track()` falls back to the deployment's *default* track and
  answers with somebody else's polygons. With the clause, the layer goes **empty** instead,
  and empty-and-wrong is enormously better than populated-and-wrong. A second check
  compares the first returned feature's `track_id` against the track you asked for and
  warns in the message bar if they differ.

Some things follow from that and are worth knowing before they surprise you:

- **New profiles select the deployment's default track after Connect.** On the hosted
  production server this is production (`default`). The panel's list and default flag
  come from `GET {api}/v1/tracks`; a server restricted to development selects `dev`
  instead. The selector is at the bottom of the panel, initially collapsed, while the
  current track remains visible below Connection.
- **Existing profiles keep their saved track choice**, including after uninstalling and
  reinstalling the plugin. If your profile was set to `dev`, choose `default` in
  **History track** before publishing to production.
- **Switching tracks is refused while any plugin layer has unsaved edits.** Switching
  re-points every layer, and `setDataSource` on a dirty layer discards the edit buffer with
  no prompt and no undo.
- **A stored track the backend no longer offers resolves to nothing, not to the default.**
  Answering a request for one dataset from another is the contamination failure in reverse:
  you would conclude your track was empty. The panel says so and every write is refused.
- **An archived track is readable and not writable.** The panel marks it, and publishing
  into one is blocked before the preview opens rather than discovered one refused feature
  at a time.
- **Publishing requires a resolved track.** A fresh profile resolves to the server's
  declared default after Connect. If no default is available or a saved track is missing,
  publishing stays blocked until an available track is selected.
- **Credentials are stored one per track** (same token, plus the `X-Track` header), and one
  more that names no track. Every hourly renewal rewrites all of them **under their
  existing ids**, so saved projects and already-loaded layers keep working. Signing in happens *before* Connect — you need a credential to
  discover what tracks exist — so a first sign-in stores only the un-tracked entry and
  signing in again after connecting fans it out. Either way the track travels in the layer
  URI, so nothing breaks in between. Signing out removes all of them.

---

## What the backend has to provide

Five endpoints. Two are standard OGC API - Features; three are not, and all three of those
are configurable paths so a deployment can mount them anywhere.

| Endpoint | Standard? | Used for |
|---|---|---|
| `GET {api}/collections` | OAPIF Part 1 | Collection discovery |
| `GET {api}/collections/{id}/items` | OAPIF Parts 1 and 4 | Everything QGIS's provider does, plus history queries |
| `GET {api}/v1/classes` | no | The class registry |
| `GET {api}/v1/tracks` | no | The history-track list |

A backend with no `/v1/tracks` (404) is treated as a deployment with no history tracks:
the panel shows an empty list, reads work, and every write is refused. A response that is
*not* a track list is an error, because "the plugin could not read the track list" must
never look like "this deployment has no tracks".

The two non-standard paths are settings, not constants — a deployment may mount them
anywhere. The `v1/` prefix in the defaults is the reference backend's own namespace:
everything outside it is proxied to the feature service, so a class-registry request
without the prefix comes back as an OAPIF error about an unknown collection, which
points at the wrong component entirely.

### Class registry

```jsonc
{
  "fields": { "class_id": "class_id" },      // optional: override core column names
  "classes": [
    {
      "class_id": "example_class",           // snake_case, matches label_class.class_id
      "geom_type": "MultiPolygon",
      "label_en": "Example class",           // or "labels": {"en": …, "zh": …}
      "label_zh": "示例",
      "description": "…",
      "attr_schema": { "type": "object", "additionalProperties": true,
                       "properties": { "…": { "type": "string", "enum": ["a", "b"] } } },
      "form":  { "order": ["…"], "widgets": { "…": "select" } },
      "style": { "fill": "#4f9dde66", "stroke": "#4f9dde", "stroke_width": 1.5 },
      "sort_order": 10,
      "active": true
    }
  ]
}
```

A bare JSON array, or a GeoJSON `FeatureCollection` carrying the rows in `properties`,
is also accepted.

**No class name or attribute name appears anywhere in this plugin.** Adding an attribute is
a row update on the server; the QGIS forms, the renderer legend and the web UI all pick it
up without a release.

`tests/test_repo_hygiene.py::test_no_class_or_attribute_name_is_compiled_into_the_plugin`
holds that line: it walks the package's AST and fails if any string *constant* equals a
class id or attribute name from the vocabulary. Comparing whole constants via the AST is
what lets a comment explain why cooling units matter while a dictionary key that reaches
into `attrs` by name still fails the build. It is a deny list, so it cannot know about a
term added after it was written — but the regression it catches is the one that actually
happens.

### Imagery

The **Imagery** section of the panel streams the imagery stored on the server into QGIS
as ordinary raster layers, without downloading whole files: the purchased imagery, and
the PlanetScope images people requested in the web viewer. Both are drawn in one layer
and listed in one list; what differs for a PlanetScope image is under
[PlanetScope images](#planetscope-images) below.

- **Show imagery footprints** adds an *Imagery footprints* layer to a *CVI imagery*
  group: the outline of every capture in the catalog, with a marker at each centre when
  zoomed out past 1:250,000 so small scenes stay findable from afar. Purchased images
  are outlined in orange and PlanetScope images in blue; an image that is not drawn is
  grey, whichever it is. Hover for the title, date, supplier and available renderings.
  The layer is refreshed from the server when a project containing it is opened.
- **Add imagery layer** with *Visual (RGB)* or *NIR false colour* adds one layer,
  *CVI imagery · Visual* (or *· NIR*), that draws every image you can access: every
  purchased image, and each PlanetScope image once it is ticked. It is
  fetched tile by tile for the view, from about 1:550,000 inwards (as in the web
  viewer). Newer images draw on top, whatever their resolution; between images taken at
  the same instant the finer one is on top, then the capture id decides. A label drawn
  over it defaults its valid-from date to the image drawn at the middle of the view: the
  topmost one whose footprint holds that point, not one with a hole there, nor one that
  the tile drawn there could not read. An image that could not be read in another tile,
  or in the other rendering, still gives the date where it is drawn. The tile that
  counts is the one of the zoom the view is drawn from. QGIS keeps the tiles it has
  drawn, so that is not always the tile fetched last: after zooming in and out again,
  the last one fetched is the closer one.
- **An image wholly under newer images starts off**, and nothing of it is downloaded:
  its outline is grey, like an image you left out. The rule is the web viewer's
  (labeling-platform#104):
  - only a *pixel outline* covers. The capture's STAC properties say which geometry is
    one: `cvi:footprint_is_valid_pixel_outline` set to `true`, which the platform writes
    on an outline it traced from the pixels; or a `cvi:footprint` record with no such
    flag beside it, which ingest writes on reading a Maxar delivery's `PIXEL_SHAPE`. An
    image known only by its georeferenced box -- a lone GeoTIFF, marked `false` since the
    platform first took one, whose corners may be empty -- never covers, though it can be
    covered. A server that says neither is read as boxes, so nothing starts off;
  - only images that are drawn cover: on, with that rendering, not refused, and not
    failing. When storage or the server fails an image, or GDAL cannot read it, the
    images under it are drawn until it can be drawn again: it is tried again after half
    a minute, then, for as long as it stays unreadable, at longer and longer intervals
    up to 15 minutes, and at the next sign-in. The wait is each image's own, and each
    is tried again when its own wait is over: one that was drawn again and fails later
    waits half a minute again, and an image new to failing does not wait for one that
    stays unreadable. Nor is that one read again for it: only the images being tried
    are. An image goes along with another's retry when its own wait is nearly over,
    within ten seconds or a third of that wait. Each retry draws the whole layer
    again, so images that fail minutes apart in a long outage come to be tried
    together, and the layer is drawn again once for all of them. The waits count the
    time the computer was asleep: one that ended in the night is over in the morning,
    within a minute of waking. An image counts as still unreadable until a tile has
    drawn pixels of it again, and for five minutes after a retry if another tile still
    fails on it then. One that was out of view after a retry, so that no tile asked
    for it for 15 minutes, starts at half a minute again if it fails when it is next
    in view. Turning off the image that covered another brings that one back;
  - each covering outline reaches 0.25 m beyond itself, for rounding: an image's edge
    may stand that far outside the outline over it, and a seam between two outlines over
    it is closed up to 0.5 m;
  - a covering outline counts only where its pixels are sure to be. A stored outline has
    only the image's corners, and a long edge drawn straight between them in degrees lies
    off the pixels' own edge: about 4 m at the middle of 15 km east-west at 41°N, 2 cm
    over a kilometre. A band that wide along each long edge does not count. An edge that
    another outline has too, corner for corner, loses nothing: two tiles of one delivery,
    one on either side of the edge they share, cover what lies across it, and an image
    retaken over the same area is covered by the newer one. Two covering images on the
    same side of an edge -- two retakes with one outline, both drawn -- do not do this
    for each other. One outline of several parts that meet along an edge has it from both
    sides itself, and loses nothing there; one stored with a ring that crosses itself
    has no side to go by, and does this for no other. Here the plugin is stricter than
    the web viewer, which
    leaves no such band; an outline the platform traced from the pixels has a corner
    every few tens of metres and is read the same by both.

  Where one image's outline holds a whole tile, the images under it are not read for
  that tile either, unless that image cannot be opened or read, or leaves any of the
  tile clear. The tile has to lie 2 m inside the outline, and further inside a large
  one, by the same measure as the band above.
- **Hide selected images** leaves the selected footprints' images out of that layer (their
  outlines turn grey). **Show selected images** draws them, even one under newer images,
  which is then downloaded as you view it, as before. **Show all images** draws every
  image, those under newer images and the PlanetScope images too, and says how many it
  brought back and how many of those kinds are now on. These
  choices are saved in the project and kept when the catalog is read again; a new project
  starts from the defaults. A choice is remembered only where it differs from what the
  layer does by itself -- an image left out that would be drawn, or one drawn that newer
  images cover or that starts off -- so turning an image off and on again leaves it as
  it was.
- **Images in view** lists the catalog images whose footprints meet the map view, in the
  order the imagery layer draws them, top first. The view is what the map shows: on a
  rotated map, not the corners its bounding box adds. It follows the map once the view
  stops moving, and holds at most 200: the top 200, or, where some of those are off, the
  images that are drawn first and then the topmost of the rest. Zoom in to list the
  others. Each row shows
  the capture date, supplier, ground resolution and title -- *PlanetScope* in place of
  the supplier for a PlanetScope image -- and says when an image is
  not drawn: *Covered by newer images* (or *by images above*, in an order you dragged),
  *Turned off*, *Off until ticked* (a PlanetScope image nobody ticked), *On though
  covered* (downloaded as you view it), *Could not be read;
  trying again* (the images under it are drawn meanwhile), *Refused by the server*,
  *Only in the Visual layer* (ticked, but the project has only the NIR layer and the
  image has no NIR rendering), or
  *No Visual or NIR image* (no tick box: the layer cannot draw it). Rows not drawn are
  grey.
  - **Tick or untick** a row to draw the image or leave it out: the same choice as Show
    or Hide selected images, saved the same way, and like it remembered only where it
    differs from what the layer does by itself. A covered image ticked on is downloaded
    as you view it. A click on a tick box does not select the row.
  - **Drag rows** to change the order. The layer draws in that order, and an image is
    covered only by the images above it in that order. The order is saved in the
    project (`imagery_order`, top first). Dropping rows fixes the order of every row in
    the list; any other image, including one the catalog gains later, goes directly
    under the lowest of those rows that is newer than it, so it stays under all of them,
    or on top if none is newer. So a new capture still goes on top, and a late-arriving
    older one goes under the newer images you placed.
  - **Select rows** to select their footprints, and the other way round. Only the
    footprints of the rows listed change: one selected on the map and out of view stays
    selected. A row you press to drag is selected like any other. **Double-click** a
    row, off its tick box, to zoom to its image.
- **Reset to defaults** forgets every image turned on or off and the order dragged: newest
  images on top again, and those wholly under newer ones, and the PlanetScope images, off
  and not downloaded. It is the way back after Show all images, too.
- **Image adjustments**, folded above Images in view, changes how bright and colourful
  every image in the imagery layer is drawn, PlanetScope's included. The controls and what
  they do to a pixel are the web viewer's, so the same settings draw the same picture; its
  heading says what is on (*Auto*, *Auto, adjusted*, *Adjusted* or *As delivered*), and the
  opacity when it is not 100%.
  - **Auto balance**, on until switched off, finds each image's darks and lights from a
    small copy of the whole image, spreads them over the range and lifts the middle, with
    one curve for all three colours so greys stay grey. The brightest roofs keep their
    detail, and an image that arrives well balanced changes little. An image whose small
    copy cannot be read, or not within ten seconds, is drawn without the balance, and again
    with it once it is found. A read that fails is tried again half a minute later, up to
    five times. With Auto on, do not compare how bright a place is between two dates:
    each image is balanced by its own pixels.
  - **Brightness, Contrast, Saturation and Gamma** work on top of it. The first three run
    from -100 to +100, and gamma from 0.33 to 3.00. The layer is drawn again when a slider
    pauses, from what was already read. The mouse wheel scrolls the panel over them.
  - **Reset** goes back to Auto balance alone. **Hold to see original** draws the images as
    delivered for as long as it is held.
  - The setting is yours, kept in your QGIS profile for every project
    (`image_adjustments`), and is not shared with the web viewer's. It changes neither the
    files nor an image opened as a layer of its own, which has QGIS's own styling. What
    QGIS prints or exports from the map has it, like everything else on the map.
  - **Opacity**, under the buttons, fades the imagery layer so that the background shows
    through. It is no part of the setting above but the layer's own opacity in QGIS: set
    in either place it changes in the other, it is saved with the project, and the two
    buttons leave it as it is. It is set for the Visual and the NIR layer alike, and shows
    the Visual one's if they differ. The images under other images do not show through, as
    they do in the web viewer: the layer is one picture of them all. At 0% the layer counts
    as switched off for the date of a new label: that comes from the next dated image under
    it, if any. So does any image layer whose opacity in QGIS is 0%.
- **Add imagery layer** with *Analysis (4-band)* opens the selected footprints -- or, with
  none selected, the newest purchased images in view (up to six) -- as separate layers
  with their raw bands, for band combinations and stretches, the newest on top. Labels
  drawn over one default their valid-from date to its acquisition time. A PlanetScope
  image has no analysis image: selected, it opens as its Visual image, and the message
  bar says so. With none selected and no purchased image in view, the message says how
  many PlanetScope images are in view.
- **Clear imagery cache** empties the cache described below.

How it works. The plugin runs a small server on `127.0.0.1`. A separate image layer is a
GDAL layer reading a Cloud-Optimized GeoTIFF from it over HTTP range requests; the
combined layer is an XYZ tile layer whose tiles that server draws with GDAL from the same
images, in memory, never on disk. Up to 256 MB of what the tiles were drawn from is kept in
memory too, so that an image adjustment is drawn without reading the images again; it goes
when anything else about the layer changes, and at sign-out. GDAL reads the file
header, then only the tiles of the pyramid level that matches the zoom, and only those in
view. The plugin serves those ranges from an on-disk cache of 256 KB chunks under the QGIS
profile (`cvi-label-client/imagery-cache`), and fetches missing chunks from storage with
short-lived signed URLs. The cache is capped at 1 GB (`imagery_cache_mb` in the plugin
settings) and evicts the least recently viewed chunks first. An image whose pyramid is too
shallow to read cheaply from far away only draws when zoomed in, and the message bar says
from which scale.

Access. Imagery is served only to a signed-in account the API grants `imagery:read`. Each
confirmation is an API call that checks that access and returns a short-lived signed URL;
signed URLs live only in memory and are kept out of logs and copied traces.

- An image never opened on this computer is confirmed before any of it is shown.
- An image already in the cache is shown for the hour after its last confirmation, and
  re-confirmed in the background, so a saved project opens from the cache without
  waiting on the network. Past that hour it is shown only until the background
  confirmation answers. If the API refuses, the image's cached parts are deleted at once.
- The cache belongs to the account that filled it: signing in as someone else empties it.
- **Sign out** deletes the whole cache and stops streamed layers drawing (they show as
  unavailable). Signing in again reopens them with their styles, including layers that
  could not open when the project was loaded, and reads the catalog of whoever signed
  in: for the combined layer, and for the footprints and **Images in view** when only
  the footprints are shown.
- When a project opens, all its streamed images are confirmed at once. An image that is
  not cached yet still has to be fetched before QGIS can show its layer, so the first
  open on a new computer waits about one round trip to the server.
- Signed URLs are never written to QGIS's download cache, and the plugin never asks for
  the QGIS master password on its own while streaming.
- A failed confirmation is remembered briefly instead of being retried for every tile.
- If an image is replaced on the server, its layer is reopened rather than mixing the old
  and new versions.

The local server answers only requests carrying a random per-session token, and saved
projects store a portable source without the port or token. Stream imagery adds at most
20 selected footprints at once.

### PlanetScope images

The PlanetScope images people requested in the web viewer (labeling-platform,
`docs/planet-requests.md`) are about 3 m to a pixel, one small square each. The server
keeps them in a catalogue of their own. The plugin reads it beside the purchased
imagery's and shows the two as one: the same *CVI imagery* layer, the same *Imagery
footprints* layer, the same **Images in view** list, the same buttons. Images are
requested in the web viewer, not here.

- **A PlanetScope image starts off.** It is not drawn, and nothing of it is downloaded,
  until you tick its row under **Images in view** (or select its footprint and use
  **Show selected images**). Its row says *Off until ticked*. This is the web viewer's
  rule: these images are coarser than the purchased imagery and mostly newer, so drawn
  by default they would lie over the sharper image people label on wherever a square
  was requested.
- **Ticked, it is an image like any other.** It takes its place by date, newest on top,
  and can be dragged elsewhere. One known only by its box never covers another image,
  though it draws over it; one the platform imported with a pixel outline (from
  labeling-platform#106 on) can. Either kind can be covered: a PlanetScope image ticked
  under a purchased image's outline is *On though covered*, and shows once it is dragged
  above that image or that image is unticked. Tick images on and off to step through
  the dates of a place.
- **Its footprint is blue** while it is drawn and grey while it is not; hovering says
  it is a PlanetScope image. Click **Show imagery footprints** again after a new request
  is delivered: both catalogues are read when the button is clicked and when a project
  holding the footprints or the imagery layer is opened.
- **It has a visual image only.** The *CVI imagery · NIR* layer does not draw it, and
  does not date a label by it. For that reason it does not cover an image that has a NIR
  rendering: that one stays on under it. In a project with the NIR layer alone, a
  ticked PlanetScope row says *Only in the Visual layer*, and the message on adding the
  NIR layer does not ask for ticks.
- **A label drawn over the imagery layer** defaults its valid-from date to the image
  drawn on top at the middle of the view, of either kind: a ticked PlanetScope image
  newer than the purchased one gives its own date.

Choices about PlanetScope images are kept in the project with the others
(`imagery_hidden`, `imagery_shown`, `imagery_order`). The catalogue is read from
`planetscope_catalog_path` in the plugin settings (`v1/imagery/planetscope/catalog`),
which answers in the same form as the purchased imagery's. It is read after the
purchased imagery's, which is shown without waiting for it. If it cannot be read -- a
server from before it had these images, say -- the purchased imagery is shown all the
same, the PlanetScope images stand as last read in this session, and a warning says so:
once an hour while it stays unread, and again after a read that worked, a new sign-in
or another account.
The API lists these images to an account with `labels:read` or `imagery:read`, and
serves their pixels only with `imagery:read`: an account with the first alone sees their
footprints and rows, and one it ticks is marked *Refused by the server*. One warning
says so, however many images were refused.

**Projects saved with version 0.6.0.** That version drew the PlanetScope images in a
layer of their own, *CVI PlanetScope · Visual*, with a *PlanetScope footprints* layer and
a second list. Nothing draws those layers any more: when such a project opens they are
removed, and a message that stays until closed names them. Nothing ticked, unticked or
dragged in the old list is kept: every PlanetScope image follows the rule above and
starts off. The old list kept a tick only for an image drawn under a newer one, and
nothing for the newer one it drew on top, so its ticks alone would show the opposite of
what was saved.

A project saved by any earlier version also gets a new *Imagery footprints* layer when
its catalog is read, because the old one cannot tell the two kinds of image apart. The
new layer takes the old one's place in the layer tree, ticked or unticked as it was; a
style given to the old layer is not kept.

---

## Ground-date views

Under **Labels valid on the ground on &lt;Date&gt;**, choose a UTC date and press
**Add read-only layers for this date**. This adds all polygons, lines and points
valid at 00:00 UTC on that date, using current knowledge. Existing layers stay
unchanged. There is one action button and no enabling checkbox or global clear
button; remove a snapshot's layers when you no longer need them.

The backend has **two independent time axes**. This control touches only one of them.

- **Valid time** — when a thing was true on the ground. OGC API - Features has a standard
  `datetime` parameter for it. That is what this control drives.
- **Transaction time** — when *we believed* it. Reproducing a training set means "as we
  understood the world in January, including the mistakes we hadn't caught yet". There is
  **no OGC parameter for it**, and no client-side answer either; it is a server-side query.

New date views send the selected date through `datetime`. They read the full
validity ranges rather than the current-only collection, so a label whose validity
has since ended can still appear on its earlier ground date. The resulting layers
are explicitly read-only. Their own date survives reconnection, and switching the
environment or a legacy global date filter does not repoint them.

The older CQL2/global-filter implementation remains for compatibility with saved
projects; the new section has only a date picker and its add-layers button.

> **The Temporal Controller does not drive `datetime`, and cannot be made to.** Its filter
> is built as `make_datetime(...)` — a function node where QGIS's Part 1 compiler requires a
> literal — and every temporal mode wraps its comparison in `OR <field> IS NULL`, a
> top-level `OR` the compiler will not walk. So the controller filters entirely on the
> client. New date-view layers disable that client-side temporal filter so the
> canvas controller does not silently change the snapshot requested by either button.

---

## The historical view, and why the layer is read-only

The other axis. **Transaction time** is when the team *believed* something, as distinct from
when it was true on the ground. Choosing an instant in the panel's
**Labels as we have known on &lt;Date&gt;** section and pressing
**Add read-only layers for this date** adds all polygons, lines and points
as the team believed them at that instant — **including
labels deleted since, and the superseded geometry of labels edited since**.
This section also has exactly one action button. It does not require selecting a
feature, and it does not inherit a ground-date filter from the other picker.

Each action adds three layers, named with the `CVI` prefix and the chosen date:
polygons, lines and points. They include retired-class labels as well as active
classes. These date views use the existing geometry collections and retain the
legacy JSON attribute fields; current class layers keep their separate columns.
All three layers are prepared before any are added, so an unavailable collection
does not leave a partial set in the project. No API change or migration is needed.

Two properties are worth stating plainly, because both are deliberate:

- **Both controls add separate layers and leave existing layers unchanged.** You can
  keep live layers and several dated snapshots open together for comparison.
- **The layer is read-only, and QGIS greys the pencil out by itself.** Editing a past belief
  is incoherent: it would mean editing what you used to think. This is enforced rather than
  documented, in four places, and the first of them is not this plugin.

### How the instant actually travels

**Corrected by measurement.** The original argument was that the instant rides the OAPIF
URI's `http-header:` vocabulary onto every provider request including the `OPTIONS`
editability probe. Captured against a bare HTTP listener on QGIS 3.44.13, half of it
survives and half does not — `core/recorded.py` holds the full record:

| Measured | Consequence |
|---|---|
| **`http-header:` parameters never reach the wire at all.** A layer URI carrying `X-Track`, `X-Recorded-At` and a marker header sent none of the three | The URI header is inert. It is still emitted, because it costs one parameter and a build that started honouring it would send the same value twice |
| The same headers carried by an **`APIHeader` auth configuration** arrived intact | This is why the *track* has always worked: the credential carries `X-Track`. It is also why Google sign-in had to keep the `APIHeader` method rather than switching to QGIS's OAuth2 one |
| A **landing-URL query parameter does survive**, on every request the provider builds except the probe | `?recorded_at=` is what actually pins a historical layer |

The probe is genuinely unpinned, exactly as `computeCapabilities` predicts, and that costs
nothing here: the historical collection is `editable: false` on the server, so the probe
answers `Allow: HEAD, GET` pinned or not and QGIS reports no write capabilities at all.
`layers.provider_advertises_writes` raises if that ever stops being true, and the layer's
own echo column is checked against the instant that was asked for — so a pin that fails to
arrive refuses the layer by name instead of quietly showing the present.

### What you see

Each date-view layer names its geometry and the question it answers:

```
CVI Polygons — known on 2026-01-15T08:00:00Z (read only)
CVI Polygons — valid on the ground on 2026-01-15 (read only)
CVI Campus (editable)
```

The names distinguish ground validity from what was known at a saved instant.
Historical rendering retains these three visual states:

| State | How it draws |
|---|---|
| live | solid stroke, full opacity, class colour |
| believed, still true today | dashed stroke, 55% opacity, class colour |
| believed, since deleted or corrected | dashed stroke in an alert colour |

Hovering a superseded feature adds one line to the map tip: *believed until …* — which is
the question a historical layer exists to answer.

The status line inside **Labels as we have known on &lt;Date&gt;** describes the
last date view added in this session and hides when that section is collapsed:

```
Last added: labels known on 2026-01-15T08:00:00Z · All ground-validity dates · Read only
```

It does not imply that either picker filters the existing live layers.

### The canary, and what an empty layer means

The view echoes the instant it actually resolved at on every row, and the layer filter
compares that against what was asked for. Redundant when everything works — and that is the
point: the backing view falls back to `now()` when no instant reaches it, so a header lost
to a proxy would answer a January request with **today's** data. With the canary the layer
comes back **empty** instead. Empty-and-wrong is enormously better than
populated-and-wrong, because somebody notices it.

Which means an empty historical layer has two possible causes, and the panel says which:
either nothing was believed to exist at that instant — a perfectly valid answer, reported
with the earliest instant the track has a record of — or something is broken. An instant in
the future is refused outright, by the picker and by the backend: the belief set at a future
time is simply the current one, so the layer would be *full* under a caption asserting
something nobody has ever believed.

---

## Survey coverage QA

The **QA** section and **Check survey coverage** are available only while connected
with **Development (dev)** selected in **Environment**.

`labeled_extent` records **where someone actually looked**, per class and per date. The
coverage check finds labels sitting outside any `completeness = 'exhaustive'` extent for
their class and selects them on the canvas.

Read the result carefully, because the wording is the point:

> Ground outside an exhaustive extent is **UNKNOWN, never negative.**

A detector trained on "no label here" as background learns that unlabeled instances are
background. The check does not say those labels are wrong — a label on unsurveyed ground is
a normal thing to have. It says the *extent* is missing, and that this is worth fixing now
because nobody will remember which sites were swept for which classes a year from now.

A label that falls only inside a `partial` extent is reported too: a qualified sweep does
not license treating its surroundings as negative either.

The result names the history track it checked, because both layers are scoped to one and
"all labels are inside an exhaustive extent" is a different fact about a test dataset than
about the analysts' one — the sentence alone cannot tell them apart.

---

## Publishing local layers (the one-time bootstrap)

Use **Publish local layers…** in the panel's **Bootstrap** section.

The layer list follows the Layers panel from top to bottom, including nested groups.
Use **Order → A → Z** for alphabetical sorting, or switch back to **Layers panel**.
Changing order preserves your selections and settings. **Uncheck all** clears the
selection so you can choose just the layers you want to publish.

The first deployment starts with an empty backend and a folder of Esri Shapefiles that has
been version-controlled by being copied and dated. This action reads the vector layers open
in the project — excluding the ones this plugin loaded, which are already on the server —
and creates them as labels. It replaces a command-line loader that ran against a PostgreSQL
DSN, on the grounds that an analyst will never run one.

**The first thing the preview says is which history track these features would join** —
above the table, in the window title, and in the Publish button's own text. That placement
is deliberate. Every other warning on that screen appears only when there is something to
warn about, so a clean preview would otherwise say nothing at all about *where* 1,246
permanent features are going — and "where" is the one decision on the screen that was made
in another panel, minutes earlier, possibly by whoever saved the project rather than by the
person clicking now. Publishing with no track selected, or into an archived track, is
**blocked**: unlike the survey-extent warning, there is no defensible version of "into a
dataset nobody named".

Publishing the same shapefile into a *second* track is not a duplicate — it is how a test
dataset gets populated — so it stays pre-selected and gets its own sentence rather than the
"you have published this before" warning, which would otherwise train people to click
through the warning that catches the real duplicate.

**Nothing else is sent until the preview is confirmed.** The dialog lists each layer with
its feature count, geometry type, CRS and a checkbox, and a class combo populated from the
live registry. Classes are guessed from the layer name and are always overridable; an ambiguous
guess is reported as ambiguous rather than resolved arbitrarily. The *Fields* column shows
where every source column would go, in full, on hover — the matcher is structural, so it
maps a column onto whichever declared attribute its concept is a subset of and cannot know
that a column is wrong for reasons outside the schema. `Compounds.Area` is the standing
example: it matches an area attribute perfectly, and any value in it was computed in
EPSG:4326 and is therefore square degrees. Reading the mapping is the check.

A layer with **no valid CRS** — a shapefile with no `.prj` beside it — cannot be published
at all, and the preview says so. QGIS builds a coordinate transform that silently does
nothing when it does not know the source CRS, `label.geom` has no range check, and
`ST_GeometryType` still matches the class, so projected metres would land as degrees of
longitude looking exactly like valid data.

**Which collection each layer goes to is decided from its geometry type, and shown.**
Labels are stored one collection per geometry family — a cooling unit is a Point, a
powerline is a LineString — because an untyped collection cannot tell QGIS what it holds:
OGC API - Features has no way to declare a geometry type, pygeoapi reports `geometry-any`,
and QGIS falls back to inferring the type by *sampling features*. An empty collection
samples as nothing, the layer is treated as non-spatial, and the Edit menu offers "Add
Record" where it should offer "Add Polygon Feature" — every digitizing tool gone, on the
day a deployment is empty. A QGIS vector layer has exactly one geometry type, so a polygon
layer publishes to the polygon collection. **No collection id is compiled into the
plugin**: the routes are resolved against what `/collections` lists, exactly as the class
vocabulary is read from the registry, and a deployment still serving a single untyped
collection keeps working unchanged. A layer that matches no collection — a mixed or
unknown-geometry layer above all — is **refused by name and by geometry type before
anything is sent**, because a point published into the polygon collection is rejected
feature by feature by the server and 872 refusals read as an outage. Class remains an
attribute rather than a layer: there are three collections however many classes exist, and
adding one is still a single row in `label_class`.

Two more things the dialog says out loud, because both are silent failures otherwise:

- **Damaged names.** Six of the seven source `.cpg` files declare UTF-7 and the writer
  never flushed its final escape run, so at least 52% of the Chinese names have lost their
  last character — `数据中心` stored as `数据中X8`. The count is shown before anything is
  sent. The default is to publish them anyway, because `Name_en` often survives where
  `Name:ch` did not, but the alternative is one checkbox away and the choice is visible.
- **Missing survey coverage.** If a class is being published with no `labeled_extent`
  declared for it, the dialog says so in the terms above: the publish records *what was
  found*, not *where anyone looked*. An extent can be created from the layer's bounding
  box, and the choice is a `completeness` **value**, not a tick: *declare nothing* (the
  default), *partial*, or *exhaustive*. Only `exhaustive` licenses the export pipeline to
  treat unlabeled ground inside the polygon as negative, so a tool that picks it whenever a
  box is ticked has answered that question rather than asked it. Whichever is chosen, the
  row carries a caveat recording that the polygon is a bounding box and that it names no
  imagery capture, and the extent is refused outright if the run did not earn it — nothing
  published, or, for `exhaustive`, any feature that did not reach the database.

What happens per feature:

- every provider field is copied into `attrs.source_attributes` under its original name,
  before any name cleanup or numeric conversion. This includes original text, whitespace,
  nulls, zero, colliding name columns, and names omitted from the canonical name display.
  A source column named `source_attributes` is nested inside this archive;
- legacy columns are matched onto the class's own `attr_schema`, so `No. Cooler` and
  `No. Coolim` converge on one attribute and `No. transf`/`No. Transf` on another, without
  this plugin containing any of those names;
- `Name:ch` / `Name_en` / `Name` become `names` as `{"zh": …, "en": …}`, with an unmarked
  column filed by content;
- classes that allow additional attributes preserve unmatched columns under their exact
  source names, including nulls, empty text, and zero. For example, `Company`, `Location`,
  `Area_sqm`, and the source `id` remain inside `attrs`; `Area_sqm` keeps its stated units;
- when a canonical conversion fails or two columns conflict, the original column is
  retained separately and the report explains why. If an extra top-level copy would
  conflict with a canonical attribute, the original value stays in the archive. A row
  is refused if the archive is incompatible with the class schema or a canonical mapping
  claims its reserved key. A closed class schema must allow a `source_attributes` object;
  other source fields remain in that archive when the class prohibits extra top-level
  attributes. Empty name cells are still omitted from `names`;
- single-part geometries are promoted to the multi-part type the class declares, anything
  outside EPSG:4326 is reprojected, and invalid geometries are skipped and reported rather
  than sent for the server to reject;
- **no identity is invented.** Source `id` is provenance inside `attrs`, while `label_id`
  is `uuid DEFAULT gen_random_uuid()`. Identity is the server's.

The archive stores the values QGIS reads from the provider. Ordinary text fields retain
their text exactly. Editor widgets such as Value Map or Value Relation may display a
label instead of the stored code; the archive currently preserves that code, not the
widget's display label. Values without a JSON representation are reported and the row
is refused. Source field aliases, widget configuration, and provider field definitions
are not part of the uploaded attributes.

The run happens in a `QgsTask` with progress and cancellation. **One feature per request,
and nothing is ever sent twice.** A save is not atomic — one HTTP request is one edit, and
the first rejection aborts the rest — there is no `ETag`/`If-Match` anywhere, and identity
is assigned by the server, so nothing on this side can ask "did that one land?". Retrying
an ambiguous failure would therefore duplicate rows in the founding dataset with distinct
`label_id`s that nothing afterwards can tell apart. Round trips are cheaper than that. A
`429` is the one exception, and it is not a retry of an unknown outcome: the auth edge caps
writes per principal and says how long its bucket needs, so the client waits and offers the
same feature again. Every refusal names its row, by name where the feature has one and by
position otherwise.

Each published layer is stamped with a `cvi/published` custom property — recording the
track it went to, alongside the collection, class and count — and the project is marked
dirty so the stamp survives closing QGIS. Publishing it again *into the same track* warns
first, because the server assigns identity and therefore nothing here can recognise a
repeat. Counts accumulate per track, not across them.

---

## Development

Ordinary changes are implemented and reported without automatically running tests,
builds, native QGIS checks or releases. Run validation only when explicitly asked
to test or publish/deploy. A branch push or pull request does not start the test
workflow, and an earlier deployment approval does not authorize future releases.

```bash
./scripts/dev-link.sh          # when setting up a local QGIS development profile
python -m pip install -r requirements-dev.txt # one-time requested setup
pytest                         # when tests are requested; no QGIS required
ruff check . && ruff format --check .
```

For requested interactive QGIS work, install **Plugin Reloader** and bind it to a key: two seconds a cycle against
thirty for a restart. A plugin that fails to import fails **silently** in the plugin
manager — look in **View → Panels → Log Messages → Plugins**.

### Layout

```
qgis_label_client/
├── core/            pure Python, imports no QGIS at all  <- the tested half
│   ├── asof.py          valid-time instants, both mechanisms
│   ├── assets.py        signed URLs: parsing, redaction, layer matching
│   ├── chunkcache.py    the on-disk LRU of streamed imagery chunks
│   ├── imagerylist.py   the Images in view list: which images, what each row says
│   ├── imageryproxy.py  the loopback HTTP server GDAL streams imagery from
│   ├── imagerysource.py streamed layer sources, the two catalogues, records, order
│   ├── imagetone.py     Auto balance and the image adjustments, as the web viewer does them
│   ├── streaming.py     byte ranges from the cache and signed URLs
│   ├── collections.py   /collections parsing
│   ├── coverage.py      survey-coverage classification
│   ├── fields.py        names of the stable core columns
│   ├── history.py       audit-trail parsing
│   ├── legacy.py        legacy column names -> the registry's vocabulary
│   ├── names.py         label.names, and the UTF-7 truncation signature
│   ├── publish.py       the bootstrap plan, feature drafting and its report
│   ├── recorded.py      transaction-time instants: the other axis, one file each
│   ├── registry.py      the class vocabulary
│   ├── routing.py       geometry type -> which collection to publish into
│   ├── expressions.py   QGIS-expression quoting, shared by asof and tracks
│   ├── styling.py       registry style block -> QGIS symbol properties
│   ├── teardown.py      the undo stack that makes unload() correct
│   ├── tracks.py        history tracks: parsing, resolution and the canary
│   ├── uri.py           QgsDataSourceUri construction
│   └── urls.py          backend URL assembly
├── plugin.py        initGui / unload, and all the wiring
├── dockwidget.py    the panel (a view: no network, no layers, no tasks)
├── auth.py          QgsAuthManager
├── network.py       QgsBlockingNetworkRequest
├── tasks.py         QgsTask, with the three traps closed
├── client.py        the backend calls (worker-thread safe)
├── layers.py        OAPIF layer creation and registry-driven configuration
├── imagery.py       raster source re-pointing
├── imageryadjust.py the panel's Image adjustments section, with the opacity slider
├── imagerystream.py streamed imagery: proxy lifecycle, a stack per catalogue, layers
├── imagerycover.py  which images newer images cover, with GEOS
├── imagerymosaic.py one tile of the combined imagery layer, drawn with GDAL
├── qa.py            coverage check
├── publish.py       local-layer reading, reprojection and the publish task
├── publishdialog.py the preview, and the results summary
└── historydialog.py
```

The `core` boundary is enforced by a test: nothing under `core/` may import `qgis`. That is
what lets CI run the interesting logic on a machine with no QGIS, and it is why the
sharp-edged parts — URI construction, URL matching, coverage classification — live there.

### Rules this codebase keeps

These are not style preferences. Each one has cost somebody an afternoon.

- **`unload()` detaches everything.** Reload five times with Plugin Reloader and count
  toolbar buttons; five buttons means it is wrong. Every attachment registers its detach on
  a `Teardown` stack in the same statement, and `tests/test_plugin_lifecycle.py` runs the
  five-reload loop against a recording `iface`.
- **Network goes through `QgsBlockingNetworkRequest` inside a `QgsTask`**, never
  `requests`. Only the QGIS stack inherits the user's proxy config, SSL exceptions and the
  authentication database — which is where the token lives.
- **`QgsTask.run()` is a worker thread.** No Qt widgets, no `iface`, no `QgsProject`. Only
  `finished()` is back on the main thread. A `QgsVectorLayer` is off limits there too:
  build a `QgsVectorLayerFeatureSource` from it on the main thread and iterate *that*,
  which is what the Processing framework does and what `publish.prepare()` does here.
- **An exception escaping `run()` is swallowed silently** — a no-op, not a traceback. The
  task wrapper catches everything and formats the traceback on the worker thread.
- **Hold a Python reference to every `QgsTask`** or it is garbage collected mid-flight and
  the request never completes. `TaskRunner` owns them and cancels them on unload.
- **Import through `qgis.PyQt`, never `PyQt5` or `PyQt6`**, and use **scoped enums**
  (`Qt.DockWidgetArea.RightDockWidgetArea`). Both work on Qt5; only scoped works on Qt6.
  Both rules are enforced by tests, so the October 2026 flip to QGIS 4.2 is a config
  change rather than a migration.
- **Never compute area or length in EPSG:4326.** Storage and interchange are 4326;
  measurement belongs in a projected CRS — UTM 49N per site, an equal-area conic for
  anything spanning the seven UTM zones between 84°E and 125°E. Nothing in this plugin
  measures anything; the coverage check uses `intersects`, which is topological and
  CRS-safe once both layers are in the same CRS.

### Testing

`pytest` runs with no QGIS installed. Modules under `core/` are tested directly; the rest
are exercised against small stubs in `tests/qgis_stubs/`, which exist for exactly one
reason — to make the five-reload teardown test runnable in CI — and are deliberately not a
QGIS emulator. Run the suite inside the QGIS Python environment and the stubs stand aside,
so the same tests exercise the real API.

There are **no imagery fixtures and there never will be**, and no test touches the network:
the imagery stream tests use bytes in memory and drive the HTTP handler over a socket pair.

Four test files need QGIS's own libraries and are skipped without them:
`test_imagerycover_geos.py` (which images cover which, by GEOS),
`test_imagerymosaic_gdal.py` (tiles drawn by GDAL from flat colours made in memory),
`test_dockwidget_imagery_qt.py` (the Images in view list and the Image adjustments controls
in a real Qt, with no window system, and the zoom QGIS draws a view's tiles from) and
`test_imagery_layers_qgis.py` (the footprints layer's colours, a version 0.6.0 project
brought over, and a slider followed to the map QGIS draws). On macOS, with pytest installed
into a directory of its own:

```bash
PYTHONPATH=<that directory> PROJ_DATA=/Applications/QGIS.app/Contents/Resources/qgis/proj \
    /Applications/QGIS.app/Contents/MacOS/python -m pytest \
    tests/test_imagerycover_geos.py tests/test_imagerymosaic_gdal.py \
    tests/test_dockwidget_imagery_qt.py tests/test_imagery_layers_qgis.py
```

`PROJ_DATA` says where QGIS keeps `proj.db`. QGIS sets that up for itself when it starts;
its Python started on its own does not, and without it the tile test that turns GDAL's
exceptions on fails with `PROJ: Cannot find proj.db`.

---

## Releasing

Release only on an explicit publication/deployment request. Ordinary edits do not
change version numbers or create tags. For requested checks without a release,
use `gh workflow run test.yml --ref BRANCH`. Reuse successful checks for unchanged
code instead of repeating validation through several agents or environments.

```bash
# On an explicit release request, update metadata.txt, __init__.__version__, and CHANGELOG.md.
git tag -a v0.1.0 -m "v0.1.0 — custom API domain"
git push origin v0.1.0
```

The release workflow verifies the tag matches `metadata.txt` (a mismatch means the plugin
manager's upgrade detection silently never fires), runs the tests, and publishes both the
zip and a `plugins.xml` to a GitHub Release. A semver pre-release suffix — `v0.2.0-beta1` —
is flagged experimental automatically, which gives a canary channel for free.

Follow [the release checklist](docs/releasing.md), including the OAuth substitution
and archive checks, before announcing an update.

---

## Why this repository is public

QGIS is GPL v2-or-later, and the project's position is that plugins distributed through
*any* repository, self-hosted included, must comply and make source available to every
recipient. Publishing satisfies that by construction, permanently, with no legal question
left open.

It cost nothing. The plugin is a thin client: no credentials (those live in
`qgis-auth.db`), no schema secrets, no business logic. Everything valuable sits below the
API line, in a private repository, on infrastructure we run.

It bought the entire distribution story. `plugins.xml` and the zips serve from GitHub
Releases with **no authentication at all** — no VPN host to operate, no HTTP Basic
credentials to distribute, and no master-password support call for a new annotator on their
own laptop.

Two consequences that are now rules rather than advice:

1. **No credential may ever be committed here.** Treat one as an incident, not a cleanup.
2. **No licensed imagery may ever be committed here** — not a sample COG, not a test
   fixture, not a full-resolution screenshot. `tests/test_repo_hygiene.py` fails the build
   on the file extensions, because "just add a small sample raster for the tests" is
   precisely the reflex that breaks it.

---

## Licence

GPL v2 or later. See [LICENSE](LICENSE).

Copyright © 2026 Compute Visibility Institute.
