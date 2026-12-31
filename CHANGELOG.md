# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and `qgis-plugin-ci` copies the
most recent entries into `metadata.txt` at release time.

## [Unreleased]

### Changed

- **The Opacity slider is in Image adjustments**, at the end of it, and folds away with it.
  It was above the **Images in view** list. Below 100%, the section's heading says the
  opacity, as in *Auto, 40% opacity*. **Reset** and **Hold to see original** leave it as it is.

## [0.7.0] - 2026-12-31

### Added

- **Image adjustments**, the web viewer's, folded in the **Imagery** section above
  **Images in view**: **Auto balance**, **Brightness**, **Contrast**, **Saturation** and
  **Gamma** sliders, **Reset** and **Hold to see original**. They change how every image in
  the *CVI imagery* layers is drawn, PlanetScope's included; the same settings draw the
  same picture as on the web. Separate image layers keep QGIS's own styling, and the files
  are not changed.
  - **Auto balance is on until you switch it off**, as on the web, so the imagery looks
    different after this update. It balances each image by its own pixels: with it on, do
    not compare how bright a place is between two dates.
  - The layer is drawn again when a slider pauses, without downloading the images again.
  - The setting is kept in your QGIS profile, for every project.
- **Opacity** slider over **Images in view**: the imagery layer's own opacity in QGIS, saved
  with the project. An image layer at 0% no longer gives a new label its valid-from date.

### Changed

- **PlanetScope images are drawn in the imagery layer and listed with the purchased
  imagery.** The **PlanetScope · 3 m** section of the panel is gone, with its layer,
  its footprints layer and its second list. The *CVI imagery* layer now draws both
  kinds of image in one order, **Images in view** lists both, and **Hide selected
  images**, **Show selected images**, **Show all images** and **Reset to defaults**
  apply to both. *Imagery footprints* outlines purchased images in orange and
  PlanetScope images in blue. The server is unchanged: it still keeps two catalogues,
  and the plugin reads both.
  - **A PlanetScope image starts off**, as in the web viewer: it is not drawn or
    downloaded until its row is ticked, and says *Off until ticked*. Coarser than the
    purchased imagery and mostly newer, it would otherwise lie over the sharper image
    wherever a square was requested. Ticked, it takes its place by date, newest on top,
    and can be dragged like any other image. **Show all images** turns these on too,
    and says how many it turned on. The *CVI imagery · NIR* layer does not draw them:
    its message does not ask for ticks it cannot draw, and a ticked row beside that
    layer alone says *Only in the Visual layer*.
  - A label drawn over the imagery layer takes the date of the image on top at the
    middle of the view, of either kind.
  - The purchased imagery does not wait for the PlanetScope catalogue: it is shown, and
    the layer added, as soon as its own catalogue is read. If the PlanetScope catalogue
    cannot be read, the purchased imagery is shown all the same and a warning says so:
    once an hour while it stays unread, and again after a read that worked, a new
    sign-in or another account.
  - With more than 200 images in view, **Images in view** lists the ones that are drawn
    first, so squares nobody ticked do not push them off the list.
  - **Add imagery layer** with *Analysis (4-band)* says *No ... image, so another was
    added* for an image it opened as its Visual one, apart from what was not added and
    without a warning. With nothing selected and no purchased image in view, it points
    to the PlanetScope images in view, which open when their footprints are selected.
  - **A project saved with 0.6.0** loses its *CVI PlanetScope · Visual* and *PlanetScope
    footprints* layers when it opens; a message names them. Nothing ticked, unticked or
    dragged in the old PlanetScope list is kept: every PlanetScope image starts off.
  - **A project saved before this version** gets a new *Imagery footprints* layer, which
    tells the two kinds of image apart, where the old one was in the layer tree and
    ticked or unticked as it was. A style given to the old layer is not kept.

## [0.6.0] - 2026-12-27

### Added

- **PlanetScope images in QGIS.** A new **PlanetScope · 3 m** section of the panel shows
  the PlanetScope images people requested in the web viewer, which the plugin did not
  show before. **Show PlanetScope footprints** outlines them, in blue, and **Add
  PlanetScope layer** adds one layer, *CVI PlanetScope · Visual*, that draws them all
  tile by tile, as the purchased imagery's layer does and by the same rules: newer
  images on top, an image wholly under newer ones off until it is ticked. The layer is
  added over the purchased imagery's and is separate from it: its own **Images in
  view** list with ticks, dragging and **Reset to defaults**, its own choices in the
  project, and a change to one layer does not draw the other again. A label drawn over
  it defaults its valid-from date to the PlanetScope image under the middle of the
  view. Images are still requested in the web viewer. The catalogue path is a new
  setting, `planetscope_catalog_path`.

### Fixed

- **Imagery: the wait before an unreadable image is tried again no longer grows for the
  whole session.** Every failure of any image doubled one shared wait, which went back
  to half a minute only at a sign-in. After a few short network failures every later one
  left its image out for 15 minutes. The wait is now each image's own, and each image
  is tried again when its own wait is over: it doubles only while that image is tried
  again and fails again, and an image that fails for the first time, or again after it
  was drawn, waits half a minute. An image new to failing does not wait for one that
  stays unreadable. Nor is that one read again for it: a retry has GDAL forget the
  failed read of the images it tries, not of every image, so the tiles over an image
  still waiting do not read it again, and wait on it, at every other image's retry.
- **Imagery: in a long outage, the combined layer is drawn again once for the images
  that failed, not once for each.** Every retry draws the whole layer again. An image
  goes along with another's retry when its own wait is nearly over: within ten seconds,
  or within a third of that wait where it is longer, five minutes of the 15. Images
  that failed minutes apart come to be tried together as their waits grow.
- **Imagery: the waits count the time the computer was asleep.** They were timed by a
  clock that stops during sleep on macOS and Linux: an image tried in the evening that
  failed the next morning, before the network was back, counted as still unreadable
  and waited up to 15 minutes. A wait that ended in the night is now over in the
  morning, within a minute of waking, and a failure then waits half a minute.
- **Imagery: an image that stays unreadable is told from one that fails anew by what was
  tried, not by when it was heard of.** A read that hangs takes minutes to give up, and
  a tile asked for before the image was tried again can report after it. Each report now
  goes by when its tile was asked for: one from before the retry says nothing about it,
  and one from after it counts however late it arrives. An image counts as having
  recovered once a tile has drawn pixels of it, unless another tile fails on it within
  five minutes of the retry. A tile inside the image's box and outside its pixels says
  nothing either way. An image that was out of view after a retry, so that no tile
  asked for it for 15 minutes, is not held to have stayed unreadable: if it fails when
  it is next in view, it waits half a minute.
- **Imagery: a server error on a single image's layer no longer resets the combined
  layer.** While such a layer could not open, the reconnect tried every half minute also
  put every unreadable image of the combined layer back to a half-minute wait and drew
  the layer again. Only a sign-in or a renewal does that now, and the reconnect has
  GDAL forget only the layers that could not open.
- **Imagery: a label's default date over an image that cannot be read.** Over the
  combined layer, the date comes from the image the tile at the middle of the view drew:
  not from one over it that the tile could not read, and still from an image that could
  not be read only in another tile or in the other rendering. The tile is the one of
  the zoom the view is drawn from, which QGIS may have kept from earlier: not the tile
  fetched last, which after zooming in and out again is one of another zoom.
- **Imagery: signing in again, or as somebody else, starts the combined layer afresh.**
  A new sign-in to the account already signed in reuses the stored credentials, so the
  imagery stream took it for a renewal: images the last sign-in was refused stayed left
  out, and unreadable ones kept their waits. The plugin now tells the stream when
  somebody has signed in, and both are forgotten at once. After signing in to another
  account without signing out first, the layer kept the previous account's catalog,
  refusals and drawn tiles. Those are forgotten too, and the new account's catalog is
  read: also when only the footprints are shown and nothing has been streamed yet.
- **Imagery: signing in after signing out, with only the footprints shown, reads the
  catalog.** The sign-out emptied it and nothing read it again: Images in view stayed
  empty beside the footprints of whoever had signed out.
- **Imagery: an image that cannot be read is noticed after signing in as somebody else
  while a sign-in had run out.** The stream went on waiting for a reconnect that had
  already happened, and until the next renewal, up to an hour, such an image kept
  hiding the images under it and was never tried again.
- **Imagery: an account that may not stream imagery is warned once.** One warning came
  up for every image in view: a dozen of them over a dozen images. The API refuses an
  account, not an image, so one warning now stands for them all, and a new sign-in that
  is refused too is warned again. Images in view still marks each image that was
  refused.
- **Imagery: two covering images with one outline.** A long edge of a covering outline
  kept its whole width wherever another covering outline had the very same edge. That is
  right for two tiles on either side of the edge they share, and wrong for two retakes
  with one outline, both drawn: an older image with another outline, reaching within a
  few metres of that edge, could start off with a strip of it showing nothing. Only a
  covering outline on the other side of the edge counts now. One outline of two parts
  that meet along an edge counts as on both sides of it, so nothing opens there; and an
  outline stored with a ring that crosses itself, whose sides cannot be told, closes no
  edge for another.
- **Tests: the README's command for the QGIS-only tests** sets `PROJ_DATA`, without which
  one of the tile tests failed outside a running QGIS.

## [0.5.0] - 2026-12-21

### Changed

- **Imagery: newer images draw on top**, whatever their resolution, as in the web
  viewer. Before, finer images were on top and newer ones only won ties. Between images
  taken at the same instant the finer is on top, then the capture id decides. *Analysis
  (4-band)* layers added together are stacked the same way, the newest on top.
- **Imagery: an image wholly under newer images starts off** in the combined layer, and
  nothing of it is downloaded; its outline is grey. Only a geometry the platform
  records as a pixel outline covers (marked `cvi:footprint_is_valid_pixel_outline: true`,
  or a `cvi:footprint` record from a Maxar `PIXEL_SHAPE` with no such flag); a lone
  GeoTIFF's box, marked `false`, never does. Each covering outline reaches 0.25 m beyond
  itself for rounding, so a seam between two of them is closed up to 0.5 m. Where one
  image's outline holds a whole tile, the images under it are not read for that tile
  either, unless that image leaves any of the tile clear. The web viewer's rule, with
  one addition: a band along each long edge of a covering outline does not count (about
  4 m at the middle of 15 km east-west at 41°N), because a stored edge is straight in
  degrees and the pixels' own is not, unless another outline has the very same edge.
- **Imagery: an image that cannot be drawn hides nothing.** When storage or the server
  fails an image, or GDAL cannot read it, the images under it are drawn. It is tried
  again after half a minute, then at longer intervals up to 15 minutes, and at the next
  sign-in.
- **Show selected images** draws the selected footprints' images, even under newer
  images; **Show all images** now includes those too, and says how many it turned on.
  Choices are saved in the project, and the new **Reset to defaults** forgets them all.
  A choice is remembered only where it differs from what the layer does by itself, so
  turning an image off and on again leaves it as it was.

### Fixed

- **Imagery: another project's hidden images.** Opening a project in the same session
  no longer shows imagery tiles drawn for the project open before it, with that
  project's images hidden or shown. A new project no longer starts with the last one's
  hidden images either.
- **Imagery: hidden images kept when the plugin is loaded into an open project.**
  Enabling, upgrading or reloading the plugin with a project open ignored the images
  hidden in it, and the next image hidden replaced the saved list. They are read now.
- **Imagery: an image the combined layer failed to open is tried again**, after a wait
  and at the next sign-in. Before, GDAL was told to forget a failed open only when the
  project also held a single-image layer.
- **Imagery: a label's default date over a hole.** Over the combined layer, the date no
  longer comes from an image whose footprint has a hole at the middle of the view.
- **Imagery footprints: "only the newest N were loaded"** is now said only when the
  catalog has more pages than are read, not when an image was added while it was read;
  then the catalog is read again, so the new image is not missed.

### Added

- **Imagery: Images in view.** A list in the Imagery section of the panel shows the
  catalog images in the map view, in the order the imagery layer draws them, top first,
  with date, supplier, resolution and title. Grey rows say why an image is not drawn:
  covered, turned off, could not be read and being tried again, refused by the server,
  or no Visual or NIR image. It follows the map once the view settles, and on a rotated
  map lists what the map shows, not what its bounding box holds.
  - **Tick or untick** an image to draw it or leave it out, as with Show or Hide
    selected images; a covered image ticked on is downloaded as you view it. A click on
    a tick box does not select the row.
  - **Drag rows** to reorder. The imagery layer draws in that order, and works out which
    images are covered in it too. The order is saved in the project. Images you have not
    placed, including new ones, go under the lowest placed image newer than them, or
    on top if none is newer.
  - Selecting rows selects their footprints, and the other way round; footprints the
    list does not hold stay as they were selected on the map. Double-click a row, off
    its tick box, to zoom to it.
- **Reset to defaults** forgets every image turned on or off and the order dragged:
  newest on top again, with images wholly under newer ones off. A new project starts
  from the defaults too, rather than with the choices of the project open before it.

## [0.4.0] - 2026-12-07

### Added

- **Imagery** in the panel streams the purchased imagery stored on the server as
  ordinary QGIS raster layers, without downloading whole files. Only the parts in view
  are read, at the detail the zoom needs, and kept in an on-disk cache capped at 1 GB
  that drops the least recently viewed parts first.
  - **Show imagery footprints** outlines every capture in the catalog, with a marker at
    each centre when zoomed far out.
  - **Add imagery layer** adds one layer, *CVI imagery · Visual* (or *· NIR*), that
    draws every image you can access, tile by tile for the view, finer images on top.
    **Hide selected images** leaves some out. Labels drawn over it default their
    valid-from date to the image under the middle of the view.
  - *Analysis (4-band)* opens selected images as separate layers with their raw bands.
  - Only a signed-in account with imagery access can stream. Access is confirmed with
    the server about hourly; a refusal deletes that image's cached parts, and signing out
    or signing in as someone else empties the cache.
  - Saved projects keep their streamed layers and open them from the cache without
    waiting on the network. Layers closed by signing out, or that could not open with
    the project, reopen with their styles when you sign in.

## [0.3.17] - 2026-11-29

### Fixed

- **Add read only layers** and **Add editable layers** show current labels again for
  anyone who once set a date in an earlier version's global date filter. That version's
  control is gone, but the saved date was still sent with every new layer. The panel could
  not show it or turn it off, so labels valid only after that date were missing. The
  date was also shown in the "Labels valid on the ground" picker.
  - The saved date is now turned off when QGIS starts, and the message bar says which
    date was removed. The message stays until it is closed.
  - Layers that still ask for a past date are named in a warning, with their date, so
    they can be added again and the old ones removed. This covers both ways the old
    filter could be sent (the standard date parameter and the CQL2 filter), historical
    layers it was applied to, and layers that arrive in a project later, such as pasted
    layers or layer definition files. It also covers an old filter with conditions added
    by hand in Layer > Filter..., which still hides those labels. A filter that puts the
    old date under an OR or a NOT is left alone. Opening a project gives one warning for
    all of its layers. The old layers' names now start with "[Past date ...]", so they
    can be told apart from the new copies. The mark is removed, and the warning is closed
    or shown again naming only the layers that still ask for a past date, once a layer
    stops asking for it: re-pointed, such as by switching Environment, or with the date
    taken off by hand in Layer > Filter... or Change Data Source. A mark saved on a layer
    that no longer asks for a past date is removed when the project opens. A re-point
    that fails and is undone keeps the mark. Adding such a collection again is no longer
    skipped because the old layer is still in the project.
- **Publish local layers** can save a point layer's style again. Reading a point symbol
  asked it for a fill brush, which QGIS's point markers do not have, so every point
  layer's style showed as "Unavailable". Polygon and line styles were not affected. A
  point drawn as a cross, a line or an arc, which QGIS draws without a fill, is saved
  without one.
- **Publish local layers** saves an outline QGIS draws as a hairline (width 0, the default
  for points) as 1 pixel wide. It was saved as 0, so the web map drew no outline, and a
  point drawn as a cross would not have shown at all.
- A class whose outline width is 0 is drawn in QGIS with no outline, as on the web map.
  QGIS drew it as a hairline, and publishing such a layer would have given the class a
  1-pixel outline it did not have.

## [0.3.16] - 2026-11-24

### Added

- **Sign out and clear network cache** in the panel, for when Connect keeps failing and
  you want to start from scratch. It signs out like Sign out and, once Google has answered
  the sign-out, clears QGIS's download cache (map tiles download again), makes the plugin
  open fresh connections, and removes saved certificate exceptions for the plugin's
  servers. If one cannot be removed, the message says so and names it. QGIS keeps a plain
  "Ignore" on a certificate warning in memory, where a plugin cannot reach it. The message
  says to restart QGIS if you clicked one.

## [0.3.15] - 2026-11-01

### Fixed

- A save the server refuses outright, with nothing written, is no longer reported as
  "the server has not confirmed the save" with automatic retry paused. The edits stay in
  the layer, ready to save again, and the message bar says what was wrong and how to fix
  it. For example, a polygon whose outline crosses itself is named with the place and the
  QGIS tools that find and repair it. Only a save whose outcome is genuinely unknown, or
  one the server refused after part of it was already written, is still held for review.
- Server refusals in QGIS's own commit errors read as a sentence, not raw JSON cut off
  mid-word.
- Clearer wording, without "unpushed", for the messages about local copies of unsaved
  edits.

## [0.3.14] - 2026-10-06

### Added

- Every plugin error and warning has a "Copy trace information" button. It copies the
  plugin, QGIS and system versions, the backend, environment, account and active layer,
  any Python traceback, the recent requests with their request IDs, and the recent log, so
  the server's side of the same failure can be found. Query strings and credentials are
  never included. The plugin menu has the same item for errors QGIS shows itself, such
  as a refused Save Layer Edits.
- Each API request carries an `X-Request-ID`, which the server logs with the request.

### Fixed

- Saving a class layer no longer shows "the server has not confirmed the save" when the
  save succeeds. The check ran while the save was still waiting for the server.

## [0.3.13] - 2026-10-04

### Changed

- No change to the plugin's behaviour. Test-suite formatting now passes the
  repository's format check.

## [0.3.12] - 2026-10-04

### Changed

- Editing no longer opens warning dialogs. Recovery copies are still saved in the
  background, and QGIS's own edit markers show which layers have unsaved edits.
- Connect asks once, "Upload local changes?", before uploading edits that were never
  sent, including reviewed local layers with new edits. Yes uploads silently; No keeps
  them local and the next Connect asks again. Connect no longer opens the local-layer
  upload review.
- Discarding edits in QGIS now deletes their never-submitted recovery copy. Copies of
  attempted saves, and copies recovered from an earlier session, are kept for review.
- Unpushed edits… describes each recovery copy in plain language and can delete
  several at once. The message shown after Connect has a Review… button.
- Copies kept by earlier versions are reported after Connect until they are deleted;
  the update guide explains how to clean them up.

### Removed

- The "Warn about unpushed edits" setting. A save the server did not confirm always
  shows a warning.

## [0.3.11] - 2026-09-24

### Fixed

- Pull all remote now refreshes the class registry and class-layer choices before
  reloading clean layers. Newly created classes appear without reconnecting;
  unsaved edits and dated snapshot schemas remain protected.

## [0.3.10] - 2026-09-24

### Changed

- Import both ground-valid-date and known-on-date snapshots as separate class
  layers with individual attribute columns and a single symbol per class,
  matching current layer imports. Each import has its own top-level group.
- Keep snapshots read-only and pinned to their selected time, including after
  reopening a saved project. Date-aware servers include classes and attributes
  from the selected snapshot; older servers retain the geometry-grouped view.

## [0.3.9] - 2026-09-24

### Fixed

- Use a single-symbol renderer for each class layer, removing the redundant
  class-name legend entry and category visibility checkbox while preserving
  the class style. Collections containing multiple classes retain their categories.

## [0.3.8] - 2026-09-24

### Fixed

- Stop class-layer imports before constructing a provider when the saved environment
  is unavailable on the connected API. Explain how to select an available environment
  or reconnect to the correct API without silently changing the selected dataset.
- Distinguish missing environment, invalid URL and incorrect class-layer endpoint
  errors instead of reporting them all as an environment error.

## [0.3.7] - 2026-09-24

### Changed

- Place each newly imported set of layers in its own top-level group, including
  ground-date and historical snapshots. Group names identify the import environment
  and view type; existing layers and duplicate-import handling are preserved.
- Stop adding redundant automatic subset filters to native class layers, whose
  requests already select their environment, class and geometry on the server.

### Fixed

- Refresh the registered class-provider factory after a plugin upgrade so new
  layers use the installed code without retaining the old dev-only restriction.
  Existing provider instances and unsaved edit buffers remain intact.

## [0.3.6] - 2026-09-24

### Fixed

- Open editable and read-only class layers in Production as well as Development.
  Remove the plugin provider's leftover dev-only restriction while preserving
  explicit environment selection and server-side authorization.
- Include provider errors when a layer cannot open and record initialization
  failures in the CVI Label Client tab of QGIS Log Messages.

## [0.3.5] - 2026-09-22

### Fixed

- Connect without a stale environment header when changing API deployments.
  Read discovery metadata using the advertised default when the saved environment
  is unavailable, while requiring an explicit supported selection before writes.
- Keep discovered environments selectable after a connection failure, and
  reconnect after choosing one without repointing existing layers prematurely.

## [0.3.4] - 2026-09-22

### Changed

- Give each date section one **Add read-only layers for this date** button. Both
  add polygons, lines and points together without changing existing layers.
- Ground-date layers show labels valid on the chosen date using current knowledge,
  including validity intervals that have since ended. Historical layers show what
  the server knew at the chosen instant, without inheriting a ground-date filter.
- Remove the single-feature history, Apply date and Clear date filter buttons
  from the date sections, and describe the last added date view clearly.
- Preserve each date view's read-only state and date across reconnects; exclude
  these views from environment changes, live refresh, pending edits and pushes.
- Use existing geometry collections for complete date views, including retired
  classes. Date-view attributes retain the legacy JSON format; current class
  layers keep their separate attribute columns. No backend migration is required.

## [0.3.3] - 2026-09-22

### Changed

- Show **Working in: Production** for the production (`default`) environment.
- Rename the date sections to **Labels valid on the ground on &lt;Date&gt;** and
  **Labels as we have known on &lt;Date&gt;**, preserving collapsed-state preferences.
- Remove the two date-enabling checkboxes. Use **Apply date** or **Clear date filter**
  for ground validity; choose a historical instant and add its layer directly.
- Keep the historical status tied to a successfully loaded view, not an unapplied
  value in the date picker.

## [0.3.2] - 2026-09-22

### Added

- Add **Pull all remote** to the plugin menu and place both **Push all local** and
  **Pull all remote** under **Label layers**. Pull refreshes loaded live label layers
  in the selected environment, preserves unpushed edits and never uploads.

### Changed

- Close the startup connection popup automatically after Connect succeeds and
  loaded layers finish refreshing. Keep it open when refreshing fails.
- Show **QA / Check survey coverage** only in the Development (`dev`) environment.
- Move the time-status line inside the **Dataset as saved on a date** collapsible.

## [0.3.1] - 2026-09-22

### Changed

- Keep **Dataset as saved on a date** and **Publish local layers** in their existing
  panel sections; remove their duplicate plugin-menu actions.
- Move **Show connection prompt on startup** into **Backend**, and **Warn about
  unpushed edits** into **Label layers**, preserving saved preferences.
- Rename the bottom **History track** section to **Environment**. Bootstrap remains
  immediately above it.

## [0.3.0] - 2026-09-22

### Added

- Support QGIS's native Add Field on servers advertising the new capability.
  Save values as original JSON attributes through existing feature writes, with
  local field types retained in projects and unpushed-field recovery journals.
- Add **Remove unused fields on import**, enabled by default, for editable and
  read-only class layers. Omit optional fields that are NULL throughout the
  selected class/geometry layer; retain zero, false and empty text.

### Changed

- Prefix generated layer names with **CVI**, including existing generated names
  on reconnect, while preserving custom user names.
- Move **Bootstrap** immediately above the final **History track** section.
- Rename date controls to **Labels valid on a date** and
  **Dataset as saved on a date**.
- Keep the legacy provider on production and older APIs. Native field creation
  requires the updated development API; no database migration is needed.

## [0.2.1] - 2026-09-22

### Fixed

- Use separate class layers and original attribute columns for read-only views
  when supported, keeping read-only and editable copies distinct.
- Avoid QGIS's malformed combination of the track canary and attribute-table
  filters by evaluating the canary locally on Part 1 servers. Server-side track
  authentication and database isolation remain in force.

## [0.2.0] - 2026-09-22

### Changed

- Publish the tested development preview through the normal plugin repository as
  a non-experimental release. Reload the usual repository and upgrade to 0.2.0;
  no separate repository or experimental-plugin setting is required.
- Use class layers and editable original-attribute columns when the server
  advertises support. Keep legacy collections on production and older APIs.
- Include the preview's simplified layer controls, reconnect/pending-edit
  recovery, and Push all local workflows described below.

## [0.2.0-dev.1] - 2026-09-22

Development preview; distributed separately from the production update feed.

### Changed

- Negotiate the development class-layer API and expose separate editable layers
  by platform class and geometry, with original scalar attributes as editable
  columns. Keep legacy API support for production and older servers.
- Replace the collection checklist with **Add read only layers** and **Add
  editable layers**. Keep historical views in their own controls and remove
  imagery and surveyed-extents options from the layer picker.
- Add **Push all local** and run it after connection for reviewed local point, line
  and polygon layers. Skip existing server features, keep a durable before-upload
  journal, and hold changed or uncertain rows for review. Mark reviewed local-source
  edits Unpushed and respect the edit-warning popup toggle.
- Mark native local changes as Unpushed and persist private recovery journals with
  typed attributes and geometry. On connection, upload never-submitted work after
  account/track/access and server-version checks; hold uncertain saves and conflicts
  for review. Add an Unpushed edits menu and a separate edit-warning popup toggle.
- Move the history-track selector to the bottom of the panel and collapse it on first
  use. Keep the current-track banner visible below Connection. New profiles continue
  to select the server's default track (production on the production server), and
  existing profiles keep their saved selection.
- Show a startup connection popup with Sign out, Sign in with Google, and Connect.
  Add menu controls to reopen it and turn startup prompting on or off. On connection,
  refresh clean loaded live layers while preserving their filters and leaving active
  edit buffers and queued local changes untouched.

### Fixed

- Preserve native editing sessions and unsaved edits across sign-out and sign-in to
  the same account and backend. Delete credentials on logout, retain only their
  nonsecret references, and recreate those references on login without rebuilding
  providers. Recheck access and leave old layers unauthenticated for another account.

## [0.1.14] - 2026-09-17

### Fixed

- Select the deployment's default history track visibly after Connect for new
  profiles. Preserve existing choices and leave missing saved tracks unresolved.
- Refresh every saved track credential during browser sign-in and automatic token
  renewal, including before track discovery after reopening QGIS. Reuse credential
  IDs so saved projects and loaded layers do not retain an expired track token.

## [0.1.13] - 2026-09-17

### Fixed

- Preserve every original provider field and value in `attrs.source_attributes`
  during bootstrap upload, including Chinese and English text, Company, Location,
  nulls, zero, and text before canonical name cleanup or numeric conversion.
- Retain unmatched columns under their original names for open attribute schemas.
  Keep colliding or incompatible canonical values in the source archive instead of
  discarding them, and report the mapping decision.
- Refuse rows whose source values cannot be represented in JSON or whose class
  schema cannot accept the source archive, rather than upload an incomplete copy.
  Value-map and relation widgets retain stored codes, not their display labels.

## [0.1.12] - 2026-09-10

### Changed

- Bootstrap lists local layers in Layers panel order, including nested groups.
- Add an optional A to Z order and allow switching back to Layers panel order
  without losing selections, class mappings, styles or survey settings.

## [0.1.11] - 2026-09-10

### Added

- An always-visible Uncheck all button in the bootstrap layer selection dialog.
  Clear the selection in one update while preserving class, style and survey settings.

## [0.1.10] - 2026-09-10

### Changed

- Load and apply the selected track's independent server styles on Connect and
  track changes, including projects reopened with a saved track selection.
- Preserve manually customized layer renderers while refreshing generated styles.
- Keep the current track and pending edits intact if a track switch cannot finish;
  ignore registry responses from an earlier connection or selection.

## [0.1.9] - 2026-09-10

### Fixed

- Bind discovered tracks to QGIS authentication configurations on the first
  Connect so native geometry saves carry the selected track and avoid HTTP403.
- Repair existing idle layer connections without changing filters or styling;
  preserve active edit sessions and explain how to keep a local edited copy.

## [0.1.8] - 2026-09-10

### Fixed

- Collapse publish-preview warnings and guidance by default, with scrollable
  details that leave room for selecting layers even when many have issues.
- Limit the initial layer-name column width so long names do not crowd out
  class selection. Full names remain available in tooltips.

## [0.1.7] - 2026-09-10

### Fixed

- Reuse label groups moved inside another folder, avoiding duplicate groups.
- Keep visible layers visible when an existing label group has been hidden.

## [0.1.6] - 2026-09-10

### Changed

- Put geometry-specific label layers under a single collapsible group per mode
  in the QGIS Layers panel, keeping native geometry layers and their styles.
- Group existing top-level server layers on Connect while preserving manual
  layer groups and individual visibility settings.

## [0.1.5] - 2026-09-10

### Added

- Save supported source styling during bootstrap for classes with empty or
  untouched default styles, using ordinary label-write access. Preserve custom
  styles and report the actual saved style before uploading labels.
- Use returned class styles immediately when loading server layers in the same
  session. Report styling failures and conflicting source styles before upload.

## [0.1.4] - 2026-09-10

### Fixed

- Choose bootstrap destinations from the server's upload capabilities, excluding
  the read-only class registry and repairing stale destination preferences.
- Resolve geometry-specific sibling destinations immediately after selection and
  retain verified bulk capabilities through upload, preventing accidental
  fallback to individual feature requests.

## [0.1.3] - 2026-09-10

### Added

- Show the loaded plugin version in the dock and floating window title, so saved
  connection settings cannot be mistaken for an old installation. Existing saved
  API URLs remain unchanged when upgrading.
- Preserve the server's editable/read-only wording when grouping geometry-specific
  layers, so the editable label group appears as "CVI Labels (editable)". Clarify
  that saving requires write access to the selected track.
- Use English class names, field captions and generated map tips. Refresh known
  generated bilingual captions on Connect while preserving custom styling and
  stored source-language data.

## [0.1.2] - 2026-09-09

### Fixed

- Validate replacement providers before changing track or valid time, and save the
  selected view only after every layer succeeds. Restore earlier sources, styles and
  read-only state when a change fails, allowing the same selection to be retried.
- Preserve unsaved edits and each historical layer's transaction-time pin during view
  changes. Disable layers whose previous provider cannot be restored and identify
  incomplete recovery explicitly so affected layers can be reloaded.
- Coordinate session refresh and deferred reads through one lifecycle. A failed queued
  action no longer drops later actions; cancelling renewal stops the remaining queue.
  Reject old-session completions, retain stable authentication references during renewal,
  and never replay writes automatically.

## [0.1.1] - 2026-09-09

### Fixed

- Give each operation ownership of its busy state and progress. Completing or failing
  one operation no longer enables controls while another operation is still running.
- Show indeterminate progress for overlapping work, then restore the remaining
  operation's progress. Ignore late progress from completed or detached tasks.
- Release activity on canceled reads, queued termination, callback failures and unload.
  Background permission checks continue without blocking the panel.

### Changed

- Manual release retries explicitly package the requested tag, even when the workflow
  is launched from the main branch.

## [0.1.0] - 2026-09-08

### Changed

- New profiles use the reference deployment's custom API domain. Existing saved URLs
  and project layer sources are preserved. Follow the README upgrade instructions to
  move an existing profile and reload its remote layers after the deployment cutover.

## [0.0.2] - 2026-09-08

### Added

- Publish through the backend's atomic bulk endpoint when available, with per-feature
  fallback for older deployments and reports for partial or cancelled publishes.
- Preview supported QGIS layer styles alongside the current class style. Choose which
  styles to include and copy proposals for import into the administrator's class editor.
  Unchanged proposals are omitted; conflicting proposals require an explicit choice.
- Check caller scopes on connection, startup, project opening and credential changes.
  Confirmed readers receive native read-only layers and cannot start publishing.

### Changed

- Use a responsive dock with QGIS theme icons, shorter instructions, expandable Advanced
  controls, and status/progress that stay visible while scrolling. Both time axes remain
  separate. QA findings use the native message bar with expandable details.
- Group geometry collections into one checkbox per mode while loading each geometry as
  its own QGIS layer. Partially loaded groups remain unchecked.
- Retry plugin-owned read requests once after renewing the sign-in, retaining their
  original request context. Native layer saves and publishing are never replayed
  automatically.

### Fixed

- Preserve unsaved edits when changing valid time or discovering read-only access.
  Apply the reader restriction after the native edit buffer closes.
- Restore plugin-owned read-only flags when a saved reader project opens for a writer
  or an unknown session, while preserving historical and manually read-only layers.
- Ignore obsolete OAuth completions after sign-out, backend changes or a new sign-in,
  and release renewal state so later requests cannot remain parked indefinitely.
- Capture simple-fill styles using the APIs actually exposed by QGIS 3.44.
- Remove real facility and company names from public test fixtures.

## [0.0.1] - 2026-09-03

### Added

- **Sign in with Google, and stay signed in.** The credential is no longer a token pasted
  into a password box: **Sign in with Google** opens the system browser, runs an
  authorization-code flow with **PKCE (S256)** against a loopback listener, and stores the
  resulting Google ID token in `QgsAuthManager` exactly as before — same `APIHeader`
  method, same `Authorization: Bearer …` plus `X-Track` config map, same seven-character
  id in every layer URI.

  **The client secret is embedded in the released ZIP, and PKCE does not replace it.**
  That is the opposite of what this entry first claimed, and the correction is worth
  keeping: Google refuses the code exchange for this Desktop client with
  `invalid_request: client_secret is missing`, *after* the analyst has already approved
  the consent screen — the most confusing place a flow can fail. PKCE is additional, not
  a substitute. The secret is substituted into the ZIP by the release workflow and is
  never committed, so a source checkout has `CLIENT_SECRET = ""` and asks the analyst to
  supply one; an installed-app secret is a client *identifier* rather than a
  confidential credential, which is what makes shipping it in a public artifact
  acceptable.

  **Why the plugin runs the flow rather than QGIS's own OAuth2 auth method.** QGIS 3.44
  can carry an `id_token` into a header through `extraTokens`, and it was rejected for two
  reasons that both fail silently. It would **evict `X-Track`** — one auth config has one
  method, and `extraTokens` maps token-endpoint *response fields* onto headers, so it
  cannot carry a constant; since the auth config is the only channel that reaches the
  native provider's requests, every read and every Part 4 write would resolve to the
  deployment's default track. And QGIS captures the `id_token` **only on the initial code
  exchange** — neither the refresh reply nor the synchronous refresh updates it — so after
  about an hour it sends an expired JWT forever.

  **Expiry is handled explicitly, in three places, because no one of them is enough.** A
  timer renews at *expiry minus five minutes*, silently and with no browser. A check on the
  way into anything that will put a credential on the wire covers the laptop that slept
  through that timer. A repair on `HTTP 401` covers the rest — and it is a **net, not a
  fix**: QGIS's own OAPIF provider makes the requests that fail and no plugin code is in
  their path, so the plugin renews the credential and then says, in words, *reload the
  layer*. Every renewal rewrites all the auth configs **under their existing ids** and
  clears QGIS's cached copy of each, so saved `.qgz` projects and already-loaded layers
  keep working and the provider's next request carries the new token rather than a cached
  old one.

  **The refresh token is stored as an encrypted auth setting, never in the config map.**
  Under the `APIHeader` method every key in that map becomes an outgoing HTTP header, so a
  refresh token there would be transmitted on every single request — and unlike the ID
  token beside it, a refresh token does not expire. Signing out removes every credential,
  destroys the local refresh token **and** revokes the grant at Google, so "signed out" is
  true on both sides.

  **A 403 now reaches the analyst verbatim.** The backend distinguishes "your credential is
  bad" from "you authenticated perfectly and are not on the access list", and the second
  message names the address it saw and says that signing in again will not help. Replacing
  it with the word "Forbidden" is how somebody re-signs-in forever and files a bug, so the
  server's own sentence is passed through and a **Copy my address** button sits next to it.

- **The historical view: what the team believed at a chosen instant.** The panel gains a
  second time control, *Historical view (transaction time)*, and a menu entry beside it.
  Ticking it and pressing **Add historical layer** adds a read-only layer showing the
  labels as they were believed at one instant — including labels deleted since, and the
  superseded geometry of labels edited since.

  **Two time axes, two boxes, two vocabularies.** *Valid time* is when a label was true on
  the ground; *transaction time* is when we believed it. The existing box says **as-of** and
  never "believed"; the new one says **believed** and never "as of". That is not decoration:
  two controls that both said "as of" and meant different axes is the exact failure this
  feature is most exposed to, and a screenshot has to be unambiguous about which question
  produced the map. The status line under both now always names **both** axes, even when one
  is off — each control on its own reads as "the" time control.

  **It adds a layer rather than re-pointing the ones you have**, unlike the as-of control.
  The point of a historical view is comparing it against the live layer, and against another
  historical layer at a different instant.

  **The instant travels as a landing-URL `?recorded_at=` query parameter**, corrected from
  the header transport this entry originally claimed. Measured against QGIS 3.44.13 with a
  bare HTTP listener: a layer URI's `http-header:` parameters **never reach the wire at
  all**, while the same headers carried by an `APIHeader` auth configuration arrive intact
  — which is why the *track* has always worked and why the instant, which had no such
  channel, never arrived. A landing-URL query parameter does survive, on every request the
  provider builds except the `OPTIONS` editability probe. That probe being unpinned costs
  nothing: the historical collection is `editable: false` on the server, so it answers
  `Allow: HEAD, GET` either way. The plugin also holds the layer read-only on its own side,
  because `setDataSource` recomputes that from provider capabilities on every re-point, and
  says loudly if the server ever advertises a pinned layer as writable. The full record is
  in `core/recorded.py`.

  **The layer is unmistakable in the Layers panel.** `[BELIEVED 2026-01-15 08:00Z] Labels —
  read-only`, with the discriminating token first because the layer tree truncates from the
  right. Dashed strokes at 55% opacity, an alert stroke colour on beliefs that have since
  ended, and one extra map-tip line — *believed until …* — on those. The class colours are
  unchanged, because the two layers have to stay comparable.

  **A canary, as with tracks.** The view echoes the instant it actually resolved at, and the
  layer filter compares it against what was asked for. The backing view falls back to `now()`
  when no instant reaches it, so a lost header would answer a January request with today's
  data; with the canary the layer comes back **empty** instead. An empty layer is then
  reported as a fact — with the earliest instant the track has a record of — rather than left
  looking like an outage. A future instant is refused by the picker and by the backend: the
  belief set at a future time is the current one, so the layer would be *full* under a
  caption asserting something nobody has ever believed.

  The instant is stored on the layer, not in a setting. A `.qgz` reopens on what it was saved
  with, a track switch carries it through rather than quietly turning a historical layer into
  a live one, and the remembered value in settings is the picker's opening value and nothing
  more.

- **History tracks.** The backend now holds more than one isolated dataset in one
  deployment — one for kicking the tyres, one the analysts build for real — and the panel
  gains a **History track** group, above Collections because it scopes everything below it.

  **The plugin does not implement the isolation and cannot weaken it.** That is row-level
  security in the database, keyed on a session variable the auth edge sets from an
  `X-Track` header. What the plugin adds is the part that is silent when it goes wrong:
  saying which dataset you are in, and making sure the track actually reaches the database
  on requests no plugin code is in the path of.

  The track is put in the layer's own data source — as an `X-Track` request header in the
  URI and in the credential the layer names — because QGIS's native OAPIF provider does the
  reads *and* the Part 4 writes itself. It follows that a layer cannot be redirected by a
  stale setting and that a `.qgz` reopens on the track it was saved on; the panel warns when
  a loaded layer's track disagrees with the selected one rather than silently redirecting
  anybody's edits. Switching tracks is refused while any plugin layer has unsaved edits,
  because re-pointing a layer with a dirty edit buffer discards it with no prompt and no
  undo.

  Track-scoped layers also carry a `"track_id" = '<uuid>'` clause in their filter. Under
  row-level security that is redundant, and that is the point: if the track ever stops
  reaching the database, `app.track()` falls back to the deployment's *default* track and
  answers with another dataset's polygons. With the clause the layer comes back **empty**
  instead, and a second check compares the first returned feature's `track_id` against the
  track that was asked for. Empty-and-wrong is enormously better than populated-and-wrong.

  A stored track the backend no longer offers resolves to **nothing**, never to the default:
  answering a request for one dataset from another is the contamination failure in reverse,
  and the annotator would conclude their track was empty. Reads with no track selected fall
  back to the deployment default; writes are refused. An archived track is readable and not
  writable, and the panel says so.

  Track names are **data**, exactly like class names: none appears anywhere in this
  repository, and the list comes from `GET {api}/v1/tracks` at runtime. A backend without
  that endpoint (404) is treated as a deployment with no tracks — reads work, writes are
  refused — while a response that is not a track list is an error, because "could not read
  the track list" must never look like "this deployment has no tracks".

  **The publish preview leads with the track**, above the table, in the window title and in
  the Publish button's own text. Every other warning on that screen appears only when there
  is something to warn about, so a clean preview said nothing at all about where 1,246
  permanent features were going — and that is the one decision on the screen made in another
  panel, minutes earlier, possibly by whoever saved the project. Publishing with no track
  selected, or into an archived track, is now blocked outright. Publishing the same
  shapefile into a *second* track is not treated as a duplicate: it is how a test dataset
  gets populated, and calling it one would train people to click through the warning that
  catches the real duplicate. The results dialog, the coverage report and the history dialog
  all name the track they are about.


- **Publish local layers…** — a one-time bootstrap that reads the vector layers already
  open in the QGIS project and POSTs them to the backend as the founding dataset,
  replacing the `tools/load_snapshot.py` command-line loader that an analyst was never
  going to run.

  Nothing is sent until a preview dialog is confirmed. It shows each layer, its feature
  count, the class it would map to — guessed from the layer name, always overridable from
  a combo box populated from the live class registry — and a checkbox per layer. It also
  says the two things the loader had to print in a terminal nobody read: how many names
  carry the UTF-7 truncation signature (`数据中心` stored as `数据中X8`), and which classes
  are being published with no `labeled_extent` declared for them.

  Legacy columns are matched onto the class's own `attr_schema` rather than through a
  lookup table, so `No. Cooler` and `No. Coolim` converge on one attribute without the
  plugin containing either name. The resolved mapping for every column is shown in the
  preview, because a structural matcher cannot know that a column is wrong for reasons
  outside the schema — `Compounds.Area` matches an area attribute and would be square
  degrees — and the plugin must not carry a list of columns to distrust. Empty values are
  omitted rather than written as nulls, single-part geometries are promoted to the
  multi-part type the class declares, anything not already in EPSG:4326 is reprojected, and
  invalid geometries are skipped and reported instead of being sent for the server to
  reject. A layer whose CRS QGIS cannot determine is refused outright: an invalid CRS makes
  `QgsCoordinateTransform` a silent no-op, so its coordinates would be stored verbatim in a
  4326 column with nothing anywhere raising.

  Runs in a `QgsTask` with progress and cancellation, one feature per request, and nothing
  is ever sent twice: a save is not atomic, there is no `If-Match`, and identity is
  server-assigned, so retrying an ambiguous failure would duplicate rows that nothing
  afterwards could tell apart. A `429` from the auth edge is waited out rather than counted
  as a refusal. Per-feature failures are counted and attributed to a named row without
  aborting the run, and the report survives a cancel and an unexpected exception alike,
  because by then some of it is already on a server.

  A survey extent is declared with the `completeness` value the user chose — never a
  default — and only if the run earned it: a layer that published nothing, or an
  `exhaustive` claim over a layer whose features did not all reach the database, is refused
  with a reason. Each published layer is stamped with a custom property and the project is
  marked dirty so the stamp survives closing QGIS, so a second publish is warned about
  rather than silently doubling the data.

### Fixed

- **The QA tools examined one label layer and reported on the project.** With labels
  served as one collection per geometry type, "the label layer" is two or three layers.
  The coverage check took the first, found nothing wrong with the points it never read,
  and reported a clean project — a silently partial check, which is worse than none
  because its silence is believed. It now runs over every label layer, names each in the
  result and unions the classes with no exhaustive extent; the history dialog looks for
  the selection across all of them instead of telling somebody with exactly one label
  selected to select exactly one label.

- **A categorized label layer drew nothing for the classes of another geometry.** All
  classes live in one table, so the renderer covers the whole registry on every label
  layer — which now means fill symbols on a point layer, and QGIS draws nothing at all for
  a category whose symbol type does not match. Categories are built for the *layer's*
  geometry in the class's own colours; dropping them instead would be the same
  invisibility by another route.

- **The QA tools could have picked a historical layer as the layer being worked on.**
  `find_label_layer` discriminates by exposed fields, and the transaction-time view carries
  the same `label_id` and `class_id` as the live collection — so the survey-coverage check,
  the history dialog and the canvas selection they drive could all have run over a belief the
  team has since revised, including labels deleted long ago, with nothing on screen to say
  so. `QgsProject.mapLayers()` order is not something the plugin controls. Excluded two
  independent ways, because they fail in different circumstances: by the echo column, whose
  name comes from the registry, and by the property the plugin stamps on its own historical
  layers.

- **`core/asof.py` described a mechanism that is not the one running.** The `cql2` fallback
  does reach every items request, but not as `filter=…&filter-lang=cql2-text`: QGIS enables
  its CQL2 path only when the server advertises the two `ogcapi-features-3` filter
  conformance classes, and pygeoapi 0.24.0 advertises neither. The provider falls back to its
  Part 1 compiler, which translates the first conjunct to a `datetime=` range and evaluates
  the `OR` conjunct client-side. Semantically still right; it over-fetches. Documented, along
  with the finding that the Temporal Controller cannot drive `datetime` at all.

### Changed

- **A collection that mixes geometry types is refused rather than loaded.** QGIS types an
  OGC API - Features layer by *sampling features* — the standard cannot declare a
  collection's geometry type and pygeoapi answers `geometry-any` — so a collection holding
  points, lines and polygons became whichever shape sampled first and hid the rest with no
  error anywhere: 872 of 1,246 features invisible on the real corpus, and nobody goes
  looking for what they cannot see is missing. Such a layer is now refused at load, with a
  sentence naming the collection and pointing at the deployment's per-geometry collections
  — which the backend publishes for the read-only views as well, each typed at the
  database, and which QGIS therefore types correctly whether or not they hold a feature.

  **Recognised by field, never by id.** A mixed collection is the one carrying
  `geom_family`; no collection id is compiled into the plugin, exactly as no class id is.
  A deployment that has not published the typed collections yet gets the message rather
  than a layer that quietly shows a third of its data.

  **Splitting the layer with a filter was tried and measured not to work.** The subset
  filter does reach the provider, but QGIS types the layer *before* applying it, so each
  part came back filtered to one family and typed as another and drew nothing at all.
  The historical-view control forgets a remembered mixed collection when it refuses one,
  so the next attempt asks again instead of repeating the refusal for ever.

- **A publish is routed to a collection by the layer's geometry type.** The backend
  replaces the single untyped `label` collection with one per geometry family, because an
  untyped collection cannot declare a geometry type to QGIS: OGC API - Features has no way
  to say it, pygeoapi reports `geometry-any`, and QGIS therefore infers the type by
  *sampling features*. An empty collection samples as nothing, QGIS treats the layer as
  non-spatial, and the Edit menu offers "Add Record" instead of "Add Polygon Feature" —
  every digitizing tool gone, on the first day of a deployment, which is when they are
  most needed.

  A QGIS vector layer has exactly one geometry type, so the plugin now chooses the
  destination per layer. **The ids are not compiled in**: the routes are resolved against
  what `/collections` actually lists, by geometry word, exactly as class vocabulary is
  read from the registry. The remembered `label_collection` setting becomes a *hint about
  which group*, matched by stem, so a value stored before the split still selects the
  split collections with no migration and no re-prompt. A deployment still serving one
  untyped collection keeps working unchanged, and one this cannot read falls back to
  asking, which is what it did before.

  **A layer that matches no collection is refused**, by name and by geometry type, before
  anything is sent — a mixed or unknown-geometry layer most of all. Publishing a point
  into the polygon collection would be rejected by `app.label_check()` feature by feature,
  and 872 refusals read as a backend outage rather than as a layer that needed splitting.
  The preview shows the destination per row and the summary names every collection the run
  would write to, because it is a decision the analyst never makes and can only check.

  **Class stays an attribute, not a layer.** There are three collections however many
  classes exist; adding one remains a single row in `label_class`, with no migration, no
  new collection and no plugin release.

- **Credentials are stored one per history track** (the same token, plus the `X-Track`
  header), alongside one that names no track. `authcfg` becomes `authcfg_by_track`; an
  existing profile's single `authcfg` is promoted onto the un-tracked entry on read rather
  than being rewritten, so upgrading does not sign anybody out and downgrading still works.
  Signing out removes every entry.

## [0.0.0] - 2026-08-23

<!-- Renumbered from 0.1.0, which was written before anything was tagged and never
     released -- `gh release list` was empty when v0.0.1 was cut. 0.1.0 is reserved
     for the release after the europe-west1 move, when the default API URL stops
     being a run.app hostname. Renumbering a version nobody ever installed costs
     nothing; shipping two different 0.1.0s would cost the plugin manager's
     upgrade detection, which keys on this number. -->

### Added

- Token authentication against the labeling API, stored in `QgsAuthManager` and referenced
  from layer URIs by its seven-character id. No credential is ever written to a `.qgz` or
  to plugin settings.
- Signed imagery URL refresh: fetches fresh short-lived URLs and re-points raster layer
  sources, preserving each layer's renderer so a false-colour NIR view survives the swap.
- Collection discovery from `/collections`, and layer configuration driven entirely by the
  backend's class registry — categorized renderer, `class_id` value map, field aliases and
  map tips.
- As-of-date control on valid time, sent either as the OGC `datetime` parameter or as a
  CQL2 filter over `valid_from`/`valid_to`.
- QA: a label's full edit history keyed on its immutable `label_id`, and a coverage check
  that flags labels sitting outside any exhaustive `labeled_extent` for their class.
- Dock panel, toolbar entry and Plugins-menu entries, all detached on unload.

[Unreleased]: https://github.com/Compute-Visibility-Institute/qgis-label-client/compare/v0.1.2...HEAD
[0.1.2]: https://github.com/Compute-Visibility-Institute/qgis-label-client/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/Compute-Visibility-Institute/qgis-label-client/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/Compute-Visibility-Institute/qgis-label-client/compare/v0.0.2...v0.1.0
[0.0.2]: https://github.com/Compute-Visibility-Institute/qgis-label-client/compare/v0.0.1...v0.0.2
[0.0.1]: https://github.com/Compute-Visibility-Institute/qgis-label-client/releases/tag/v0.0.1
