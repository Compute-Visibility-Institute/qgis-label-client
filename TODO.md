# TODO

Known issues not yet fixed. Each item says where the code is, what goes wrong, and a
suggested fix. Remove an item when the fix merges.

## Style capture (Publish local layers)

Found in the review of PR #8 (point-style capture).

### Bugs

- **A very thin outline is captured as 0, so the web map draws none.**
  `core/stylecapture.py`, `_stroke_into`. The hairline check (`stroke_width == 0`) runs
  before unit conversion, and `_pixels`/`_tidy` round to 2 decimals. So a width that
  converts to under 0.005 px, such as 0.001 mm (0.0038 px), becomes 0. QGIS draws a thin
  line; the viewer draws nothing. Fix: if the width was above 0 but converts to 0, capture
  `HAIRLINE_PIXELS`.

- **A data-defined marker shape is ignored, without a note.** `layers.py`,
  `_describe_symbol_layer`. Whether a marker is filled is decided from its fixed
  `layer.shape()` only. `_DATA_DEFINED_NAMES` does not include the marker-shape property
  (`QgsSymbolLayer.Property.Name`), so an expression that draws crosses for a layer whose
  fixed shape is a circle captures a filled circle, and the reverse drops a fill that QGIS
  draws. Fix: add the shape property to `_DATA_DEFINED_NAMES` so it is reported, and
  consider keeping the fill colour when the shape is data-defined.

### Minor

- **An unfilled marker's fill is always `#00000000`, so a transparent class colour looks
  like a change.** `layers.py`, `_describe_symbol_layer`. A point class stored as, say,
  `#5ec8a000` and published from a cross layer is proposed as changed (and written to
  `class_history`), and a cross layer plus a transparent-fill circle layer for the same
  class are reported as a conflict, though all of them render the same. Polygons keep the
  RGB and zero the alpha for this reason (`capture_style`). Fix: in
  `core/styleproposals.py`, make `_comparable` map every fully transparent colour to one
  value.

- **A width of 0 in map units is captured as 1 px instead of being refused.**
  `core/stylecapture.py`, `_stroke_into`. QGIS raises such a width to the map-unit scale's
  minimum size when one is set, so it can draw a thicker line than 1 px, and the reader
  never reads the map-unit scale. Fix: apply the hairline rule only to pixel and paper
  units and refuse map units as before, or have the reader pass the minimum size through.

- **`shapeIsFilled` has not been run in real QGIS.** `layers.py`,
  `_describe_symbol_layer`. The tests replace
  `QgsSimpleMarkerSymbolLayerBase.shapeIsFilled` with a stub. If a supported QGIS build
  lacks the binding or rejects the shape enum, every point layer's style shows as
  "Unavailable" again. Fix: run a capture of a cross and a circle once on QGIS 3.44 (and
  4.x, if supported), or fall back to treating the marker as filled when the call fails.

- **A data-defined fill colour on an unfilled marker is reported as ignored.** `layers.py`.
  A cross with a data-defined fill colour gets the note "Data-defined overrides on
  FillColor were ignored", although QGIS never draws that fill. Fix: leave `FillColor` out
  of the reported overrides when the marker is not filled.

- **The `_stub_stable_encoders` docstring is out of date.**
  `tests/test_layers_stylecapture.py`. It still says "none of the three" stubs need
  by-name resolution and that each hands back what it is given. The `shapeIsFilled` stub
  is neither: it answers from the test's own `_UNFILLED_SHAPES` list, which has to be kept
  in step with QGIS's `shapeIsFilled` by hand. Fix: reword the docstring to say so.
