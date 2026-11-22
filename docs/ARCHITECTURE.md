# How Magical Pillow works

This document explains how the code is organised and how the pieces talk to each
other. Read it top to bottom once; after that, use the section headings as a map.

- [1. The big picture](#1-the-big-picture)
- [2. File-by-file tour](#2-file-by-file-tour)
- [3. The document model (`document.py`)](#3-the-document-model-documentpy)
- [4. Undo / redo](#4-undo--redo)
- [5. The canvas (`canvas.py`)](#5-the-canvas-canvaspy)
- [6. Tools and tool settings (`tools.py`)](#6-tools-and-tool-settings-toolspy)
- [7. Image processing (`imageops.py`)](#7-image-processing-imageopspy)
- [8. The main window (`main_window.py`)](#8-the-main-window-main_windowpy)
- [9. Panels](#9-panels)
- [10. Startup, dialogs and the project file format](#10-startup-dialogs-and-the-project-file-format)
- [11. Memory management (read this before adding signals!)](#11-memory-management-read-this-before-adding-signals)
- [12. Recipes: how to add things](#12-recipes-how-to-add-things)
- [13. Qt concepts used, in one paragraph each](#13-qt-concepts-used-in-one-paragraph-each)

---

## 1. The big picture

The app follows a simple **model / view** split:

```
              ┌──────────────────────────── MainWindow ───────────────────────────┐
              │  menus + QActions  ·  docks  ·  status bar  ·  QUndoGroup         │
              │                                                                   │
  ToolState ──┼──► CanvasView (one per tab) ◄──── reads/writes ────► Document     │
 (shared:     │        ▲   draws layers, handles mouse                (layers,    │
  current     │        │                                               selection, │
  tool, pen,  │   Panels (Drawing, Filters, Layers, Text, Analysis…)   undo stack)│
  font…)      │        └── call MainWindow / Document methods ─────────────▲      │
              └───────────────────────────────────────────────────────────┼──────┘
                                                                          │
                                       imageops.py (Pillow, numpy, OpenCV) ┘
```

- **`Document`** is the *model*: the image size, a list of layers (each a `QImage`),
  the active layer, the selection and an undo stack. It knows nothing about widgets.
  When it changes, it emits Qt **signals** (`changed`, `layers_changed`, …).
- **`Project`** is what a tab and a `.mpillow` file hold: a name, a path and one or more
  **branches**. Each branch is a complete `Document`; one is *current* (shown). See
  [Branches](#branches) below.
- **`CanvasView`** is the *view + controller* for one document: it paints the layers and
  turns mouse input into edits on the document.
- **`ToolState`** is a single shared object holding "what tool is selected and with what
  settings" (pen color, width, font, …). All canvases and panels read it.
- **`MainWindow`** owns everything, creates the menus/actions, and keeps track of which
  document is *current* (the current branch of the visible tab). When the current document
  changes it emits `document_changed(doc)` so panels can re-attach to the new document
  (and `project_changed(project)` when the tab changes).
- **Panels** are plain widgets that show/edit state. They never store pixel data.

The golden rule: **pixels only change through `Document` methods** (or the canvas while a
stroke is in progress, which then commits through the document). That's what makes undo
work everywhere.

---

## 2. File-by-file tour

```
main.py                     entry point:  python main.py [files…]
magical_pillow/
├── __main__.py             also lets you run:  python -m magical_pillow
├── app.py                  QApplication setup, app icon (drawn in code), WelcomeWindow
├── theme.py                the look: Fusion style + our light/dark palette, tab close button
├── main_window.py          MainWindow (menus, actions, docks, tabs, file/edit/image ops), ProjectView
├── project.py              Project: the branches of one file, .mpillow save/load
├── document.py             Document, Layer, undo history (actions + checkpoints)
├── ops.py                  the pixel operations undo steps are made of (fill, filters, …)
├── textlayer.py            text layers: TextData (what a text layer is drawn from), layout, drawing
├── history_io.py           undo history <-> JSON, for saving it in project files
├── settings.py             Preferences (autosave, undo history), kept with QSettings
├── canvas.py               CanvasView: rendering, zoom/pan, all mouse tools
├── cursors.py              custom mouse cursors drawn in code (the paint-brush cursor)
├── strokes.py              how brush/eraser/line/rect/ellipse strokes are drawn (shared by canvas + undo)
├── tools.py                ToolState + the tool list + pen style tables
├── imageops.py             QImage <-> Pillow conversion, filters, flood fill
├── effects.py              effects (oil paint, watercolor, …), built on imageops' helpers
├── jobs.py                 background threads/processes for filters and previews
├── recovery.py             autosave copies of changed projects, crash recovery
├── crashlog.py             unexpected errors: log file + error dialog; hard-crash stack dumps
├── dialogs.py              New Project dialog (+ presets), Resize/Canvas Size dialog, Recover Projects,
│                           Preferences
├── widgets.py              ColorButton, ParamSliders (auto-built slider + spin box rows), FitTabBar
└── panels/
    ├── tool_panels.py      left dock panels: Drawing, Filters, Effects,
    │                       Transformations, Utility, placeholders
    ├── text_panel.py       bottom "Text" panel
    ├── layers_panel.py     right "Layers" tab
    ├── branches_panel.py   right "Branches" tab
    └── info_panels.py      right "Analysis" tab (histogram, stats, pixel under the mouse)
```

Dependency direction (arrows = "imports"):

```
app ─► main_window ─► canvas ─► document ─► imageops ◄─ effects
                  ├─► project ───────┤
                  ├─► dialogs        ▲
                  ├─► panels/* ──────┘ (panels import imageops/tools/widgets, never main_window)
                  ├─► ops ─► document, imageops, effects, jobs, textlayer (imported late)
                  └─► tools
project ─► history_io ─► ops, document, textlayer   (imported inside the functions that need them)
document ─► textlayer    canvas ─► dialogs (confirm_pixels), textlayer
```

`document.py` doesn't import `ops.py`: it only has the registry (`PIXEL_OPS`), and `ops.py`
fills it when it is imported (the main window and `history_io` import it).

Panels receive the `MainWindow` instance as a constructor argument (`win`) instead of
importing it — that avoids circular imports.

---

## 3. The document model (`document.py`)

### Layer

```python
@dataclass
class Layer:
    name: str
    image: QImage       # always Format_ARGB32_Premultiplied, any size
    visible: bool = True
    opacity: float = 1.0
    x: int = 0          # where the image's top-left corner is on the canvas
    y: int = 0
    text: TextData | None = None   # set for a text layer (below)
    rect                # property: QRect(x, y, width, height) in canvas coordinates
```

`layers[0]` is the **bottom** layer; the last one is on top. The Layers panel shows them
reversed (top layer at the top of the list).

### The canvas and free-size layers

The **canvas** is not a layer. It is the document's `width` × `height` (the size of the
image you export) and `canvas_color` (`None` = transparent), which is drawn under all
layers. The Layers panel shows it as a fixed bottom row; it can't be deleted, hidden or
moved, and double-clicking it opens **Canvas Properties** (`dialogs.CanvasDialog`).

Layers have their **own size and position**. They can stick out past the canvas: those
pixels are kept but not shown or exported. That happens when you make the canvas smaller
(Canvas Size, Crop), move a layer with the Move tool, or paste a picture bigger than the
canvas. Making the canvas bigger again brings the hidden pixels back.

One rule keeps the rest of the code simple: **every layer always covers the whole
canvas** (`document.cover(layer, rect)` grows it with transparent pixels when needed).
So every tool, filter and selection works in **canvas coordinates** and only has to
subtract the layer's `(x, y)` to find the pixels: `doc.layer_region(index, rect)` does
that for reading, `PixelsAction` and `StrokeAction` for writing (the stroke painter is
translated by `-(x, y)`, both live and in replay). Every operation that changes the
canvas or a layer's position calls `cover` at the end, and `Document.__init__` calls it
for loaded layers.

To keep layers from growing without end:
- `offset_layer` (the Move tool) calls `document.trim(layer, canvas)` before `cover`: it
  cuts fully transparent pixels outside the canvas (numpy alpha scan).
- `scale` (Resize Image) trims too, and if a scaled layer would be bigger than
  `MAX_LAYER_PIXELS` (64 M pixels) it first cuts that layer to the canvas. Without this,
  "crop a big photo to a small part, then enlarge it" scaled the hidden rest of the photo
  as well and could take gigabytes. The status bar names the layers that were cut.

All layer images use **`ARGB32_Premultiplied`** (`imageops.WORK_FORMAT`) because that's
the fastest format for `QPainter` to draw with. Anything coming in (opened files,
Pillow results, clipboard) is converted to it.

### Text layers (`textlayer.py`)

The Text tool doesn't paint on the active layer: each click adds a **text layer**
(`Document.add_text_layer`), a normal `Layer` whose `text` is a `TextData`. A text
layer's image is **never painted on**; it is always drawn again from its `TextData` by
`render_text_layer(layer, canvas)` (a new image covering the canvas and the text). That
is what keeps the text editable.

`TextData` is a frozen dataclass (layers and checkpoints share one; a change makes a new
one) holding:
- the settings the Text panel edits: text, font family, size, bold/italic/underline,
  color, background color, plus antialias;
- `path`: the text as a vector outline, made **once** when the text is placed or edited
  (the font engine can give slightly different glyphs on a later call, and replay must
  give the same pixels), in the text's own coordinates (text box top left at 0, 0);
- `bg_rect`: the background box, in the same coordinates;
- `matrix`: six numbers (a `QTransform`) placing the text on the canvas.

Moving the layer and the canvas operations only change `matrix`, then draw the layer
again: the Move tool records `"offset_text"` instead of `"offset_layer"`; rotate, flip,
Canvas Size, Crop and Resize Image map it in `_transform` (each `fn` handles text layers
itself; `_transform` then calls `render_text_layer` instead of `cover`). So text stays
sharp when the image is scaled and stays editable after a rotation. Exact undo works
while `matrix` holds whole numbers (`TextData.exact()`): moving or rotating by 90° there
and back gives the same numbers again. After a scale it may have fractions, so the undo
functions return `False` *before changing anything*, and `FnAction.revert()` then falls
back to replaying.

Editing: the **Text panel** watches the active layer (`layers_changed`). When it is a
text layer, it loads that layer's settings into `ToolState` (and says "Editing the text
layer …"), and any later change of those settings calls `doc.edit_text(index, data)`.
Typing gives one change per key; `FnAction.id()`/`mergeWith()` merge consecutive
`"edit_text"` steps on the same layer into one "Edit text" step (like opacity). A layer
whose name is still its text's first line (`text_layer_name`) is renamed with the text.
Selecting a text layer in the Layers panel opens the Text panel. In the Layers panel
text layers have no thumbnail and a thinner row (`TEXT_ROLE`, `TEXT_ROW_H`): the name
already shows the text. Pen settings that aren't
text settings (pen color, antialias) don't edit the layer.

Changing the pixels of a text layer (brush/shape strokes, Fill tool, Clear, Cut, Fill
with Pen Color, Flip/Rotate Layer, filters and effects) first calls
`dialogs.confirm_pixels(parent, doc)`: on a text layer it asks to convert it, and on Yes
records `doc.rasterize_layer(index)` ("Convert text to pixels": `text = None`, pixels
unchanged; its exact undo puts the `TextData` back). Layer → Convert Text to Pixels does
the same without asking. A stroke is not started after the question (the dialog took
the mouse release); the next press draws. Merge Down and Flatten always give pixels.

Cost: each edit draws the whole layer again (it covers the canvas): one keystroke on a
6000×4000 canvas takes ~45 ms.

### QImage is copy-on-write — this matters a lot

`QImage(other)` does **not** copy pixels; both objects share the same buffer until one of
them is modified (painted on), at which point that one silently gets its own copy
("detaches"). `image.copy()` / `image.copy(rect)` forces a real copy.

The code relies on this everywhere:

- `Layer.clone()` and `Document.snapshot()` are cheap — they only bump reference counts.
- An edit does `after = QImage(before)` and paints on `after`, so any snapshot still
  holding `before` keeps the old pixels (this is how undo checkpoints work, section 4).

### Signals

| Signal | Emitted when | Who listens |
|---|---|---|
| `changed(QRect)` | pixels changed (`QRect()` = "everything") | canvas (repaint that area), Analysis tab |
| `layers_changed()` | layer list/props/active layer changed | Layers panel (rebuild, debounced), Analysis |
| `size_changed()` | canvas width/height changed (crop, rotate, resize) | canvas (refit), status bar |
| `selection_changed()` | selection rectangle changed | canvas (marching ants), Analysis panel |
| `meta_changed()` | saved/unsaved state changed | relayed by `Project.meta_changed` → tab and window title |

### Important methods

- **`work_rect()`** — the selection if there is one, otherwise the whole image. Every
  "apply something" operation uses this, which is why filters/fill/clear automatically
  respect the selection.
- **`apply_op(kind, params, text, index=None, rect=None)`** — the workhorse for pixel
  edits. It records an undo step that copies `rect` out of the layer, runs the pixel
  operation `kind` from `PIXEL_OPS` (see `ops.py`: `"filter"`, `"flood_fill"`, `"text"` (only
  in old histories: the Text tool makes text layers now),
  `"clear"`, `"fill_color"`, `"flip"`, `"rotate180"`) with `params`, and pastes the result
  back. The step stores **only the name and the parameters**, never a function, so it
  can be saved in the project file (see "Saved undo history"). The operation runs again
  when undo has to rebuild a state, so it must give the same result every time: pass
  settings as values (copies), never read `self.tools` when it runs (random effects
  take a `seed`). A factory can also return an exact inverse (a flip is its own).
  `apply_result(kind, params, …)` is the same for a result computed in the background.
- **Layer operations** — `add_layer` (optionally an image at a position), `delete_layer`,
  `duplicate_layer`, `move_layer` (up/down in the list), `offset_layer` (Move tool),
  `merge_down` (the result covers both layers) and `flatten` (cut to the canvas) each
  record an `FnAction`: the name of a function pair in `STRUCT_OPS` (`do(doc, params)` and,
  when one exists, an exact `undo(doc, params)`) plus its parameters.
- **Canvas operations** — `set_canvas_color`, `resize_canvas` (anchor), `crop`, `scale`,
  `rotate`, `flip`. Each is an `FnAction` too; they go through `_transform(doc, fn, size)`,
  where `fn(layer, w, h)` changes one layer's image *and* position. Rotate/flip move each layer around the canvas
  (e.g. 90° clockwise: `x' = h - y - layer_h, y' = x`) and are exactly reversible. Canvas
  Size and Crop only move layers and change the size, so making the canvas smaller is
  exactly reversible; making it bigger may grow layers (`cover`) and is undone by replay.
- **`commit_stroke(...)`** — called by the canvas when a stroke ends; records the stroke's
  points and style.
- **`set_layer_props(index, name=…, visible=…, opacity=…)`** — undoable property changes.
- **`composite(background=None, rect=None, canvas=True)`** — the canvas color plus the
  visible layers, cut to the canvas (or `rect`) — used for export, copy merged, the color
  picker and the histogram. `paint(p)` draws the same with any painter (branch
  thumbnails).
- **`layer_region(index, rect)` / `layer_key(index)`** — read a layer's pixels under a
  canvas rectangle; a key that changes when its pixels or position change (background
  filters and previews check it before using a result).
- **`set_preview(index, image)`** — temporarily *displays* a different image for one layer
  without changing it. The Filters/Effects panels use this for their preview; new steps and
  undo clear it.
- **`dispose()`** — called when a project tab closes, see [section 11](#11-memory-management-read-this-before-adding-signals).

---

## 4. Undo / redo

### The idea: store actions, not images

Every document has a `QUndoStack`. The main window puts all stacks in a `QUndoGroup`, so
**Edit → Undo** and the **History** tab automatically follow the active tab.

Each step on the stack is an **action** that remembers *what was done*, not the pixels it
produced:

| Action (`document.py`) | Used for | What it stores |
|---|---|---|
| `StrokeAction` | brush, eraser, line, rectangle, ellipse | layer index, the mouse points, the pen/fill style, the rectangle it may paint in |
| `PixelsAction` | filters, effects, fill, clear, flip layer… | layer index, rectangle, the name of a pixel operation (`ops.py`) and its parameters |
| `FnAction` | add/delete/duplicate/move/merge layers, flatten, canvas color, rotate, flip, resize, crop, text layers (add, edit, move, convert to pixels) | the name of a `STRUCT_OPS` entry and its parameters |
| `LayerPropsAction` | rename, visibility, opacity | old/new values; consecutive opacity changes **merge** (`id()` + `mergeWith()`) |

No action holds a function or a closure: each one can describe itself with plain values
(`Action.recipe()`) and be made again from that (`action_from_recipe`). That is what
lets the history be saved in a file.

The only images actions keep are ones that can't be recreated: a pasted or imported
picture (`FnAction` for "Add layer" holds it).

### How undo works

Every action has `apply()` (do it again). Some also have an exact **`revert()`**: flip,
rotate by 90°/180°, add/duplicate/move layer, layer properties. Those are undone directly.

Everything else (a brush stroke, a blur…) can't be reversed from its description, so the
document rebuilds the earlier state instead:

```
 stack:   [0] [1] [2] [3] [4] [5] [6] [7]          ◆ = checkpoint (state *before* that action)
           ◆           ◆
 undo to index 6:  restore checkpoint at [3], then apply() [3] [4] [5]
```

- A **checkpoint** (`Action.checkpoint`, a `DocState`) is a copy of the document taken
  just before an action. Taking one is free (copy-on-write images). The first action
  always gets one (that's the original image).
- More checkpoints are added only when replaying since the last one would take more than
  `CHECKPOINT_COST` (0.25 s) or `CHECKPOINT_EVERY` (64) steps. Each action measures how long
  it took (`cost`), so a few slow filters trigger a checkpoint while hundreds of brush
  strokes don't.
- Once a layer is changed after a checkpoint, the checkpoint is the only thing still
  holding the old pixels. `Document._compact()` runs shortly after each edit and
  **compresses** those with zlib (a 4K drawing layer: 32 MB → about 1 MB). They are
  decompressed only when a rebuild needs them. The compression runs on a worker thread
  (`_pack_pool`; zlib lets go of the GIL), because on a 6000×4000 photo layer it takes
  ~0.6 s. `_on_packed` puts the results in on the UI thread, but only for images that are
  still unshared, since undo or new steps may have happened meanwhile.
- Total checkpoint memory per document is capped by `checkpoint_budget(width, height)`;
  past that the oldest checkpoints (except the first) are dropped. That only makes undo
  slower, never wrong. The budget is room for `CHECKPOINT_BUDGET_LAYERS` (12) layers of
  canvas size, at least 256 MB and at most 1/8 of the computer's RAM
  (`physical_memory()`); compressed layers count with their compressed size. A fixed
  256 MB was only ~3 photo checkpoints at 6000×4000, so undoing past them re-ran slow
  filters (1.4 → 5.6 s per step); now each step back costs ~0.25 s (one decompression).
  Setting `CHECKPOINT_BUDGET` to a number of bytes overrides it (for a future
  Preferences setting).
  `Document.history_memory()` reports how much the history holds.
- **Checkpoints made while replaying.** When a rebuild replays more than
  `CHECKPOINT_COST` seconds of steps, `_materialize` keeps a snapshot (free, shared
  pixels) as the checkpoint of the step where that happened, if it has none. A history
  loaded from a file has only the first checkpoint, and the budget may have dropped
  some; without this, undoing step by step would replay from the start every time.
  The new checkpoints count against the budget (`_trim_checkpoints()` over the whole
  stack) and get compressed like the others.

### Lazy rebuilding

Undo doesn't rebuild immediately: it only records the target index in `doc._pending`.
`layers`, `width`, `height`, `active` and `selection` are properties that call
`_materialize()` the first time something reads them. So clicking 30 steps back in the
History list rebuilds once, not 30 times. Views are told about the change once, on the
next event-loop turn (`_queue_notify`).

### Fast redo: the state undo left

Checkpoints hold the state *before* a step, so without help, redoing a slow filter
would run it again (5 s for Oil Painting on 6000×4000). Two extra start points fix that:

- `doc._left = (index, DocState)`: when undo starts rebuilding, it keeps the state it is
  leaving (always `target + 1`). It costs nothing while the layers are shared, and later
  only the layers that differ. Only one is kept.
- `doc._here`: when redo goes lazy, the state it starts from. It is used once, so a
  one-step redo still replays just that step.

`Action.redo()` goes lazy when `_left` lies at or past the step being redone; the rebuild
then starts from whichever is closest to the target: the checkpoint, `_left` or `_here`.
So "undo, look, redo" and "jump back in History, jump to the end" take milliseconds.
Any new step clears both (`_prepare_push`): the redo steps are gone, and a merged step
(opacity) changes the one before it. `history_memory()` counts `_left` too.

### Rules for actions

- **Deterministic.** `apply()` must produce exactly the same pixels every time, or later
  states drift. That's why strokes are drawn by `strokes.py` both live and on replay,
  why text is turned into a vector outline once when it's placed or edited and the step stores that
  outline (the font engine and Qt's glyph cache can give slightly different edges on a
  later call), and why `add_noise` takes a `seed`.
- **Refer to layers by index.** Rebuilding creates new `Layer` objects, so actions must
  not hold on to `Layer` objects.
- **Positions.** `QUndoStack.setIndex()` (used by the History list) only updates `index()`
  after the whole jump, so each action stores its own position (`Action.pos`).
- The active layer and the selection aren't undo steps; a rebuild keeps the current ones
  unless the number of layers or the image size changed.
- "Unsaved changes" is just `not undo_stack.isClean()`; saving calls `setClean()`.
- **Describable.** Store the step's parameters as plain values (numbers, strings, lists,
  dicts, QColor, QRect, QPointF, QPen, QPainterPath, QImage) and give the action a
  `fields()` for `recipe()`, plus a case in `action_from_recipe`. A new pixel operation
  is a factory in `ops.py` (`@pixel_op("name")`), a new layer operation a pair in
  `STRUCT_OPS`. Renaming an operation breaks the histories already saved under the old
  name (they then open without history, see below).

### Saved undo history (`history_io.py`)

With **Save the undo history in project files** on (Preferences, on by default), a
`.mpillow` file also holds each branch's history, so undo works after opening it again.
Autosave copies do the same (their own setting), so a project restored after a crash
keeps its history.

What is saved, per branch, in `history/NNNN.json`: the state **before the first step**
(size, canvas color, selection, layers as PNG files next to the normal ones; it is the
first checkpoint, which is never dropped), every step's recipe (also the redo steps),
the current index and the clean ("saved") index. The layers in the manifest are still
the current state, so older versions of the app (and loading without the history) just
ignore the history.

- **Values in JSON.** `history_io.encode` writes plain JSON plus tagged values:
  `{"$rect": [x, y, w, h]}`, `{"$pointf": …}`, `{"$color": "#aarrggbb"}`,
  `{"$tuple": …}`, `{"$image": "layers/0007.png"}` (a pasted picture), and
  `{"$qt": "QPen", "data": base64}` for QPen, QPainterPath and colors that aren't plain
  8-bit RGB. The `$qt` ones go through `QDataStream` (fixed to `Qt_6_0`), Qt's own binary
  form, so they come back bit for bit: dash patterns, text outlines, float pen widths.
  Brush points are stored flat (`[x0, y0, x1, y1, …]`). Python floats survive JSON exactly.
- **Pictures** go through the same "write each `QImage` once" table as the layers, so a
  base layer that is still the current one isn't stored twice. A checkpoint layer that
  was compressed (`DocState.packed`) is passed as the packed tuple and decompressed by
  `SaveJob.run` on the worker thread.
- **Loading** (`Project.load` → `_load_history` → `decode_history` →
  `Document.load_history`) never runs a step: the document already has the current layers.
  The steps are pushed with `doc._restoring` set, which makes `Action.redo()`/`undo()`
  only note their position (and turns off opacity merging), then the stack is moved to
  the clean index (`setClean()`) and the current index without touching pixels. The
  first undo then replays from the saved base, and leaves checkpoints on the way (above).
- **Clean index.** Save stores the index it saves at. An autosave copy stores the stack's
  own `cleanIndex()` (where the user's real file is), so a restored project shows as
  saved only at the step that really is in that file.
- **When it fails** (an unknown operation, a missing picture, a file from a newer version),
  the branch opens **without** history and the user gets a warning
  (`Project.load_warnings`, shown by `MainWindow._show_load_warnings`); the pixels come
  from the layers and are fine. A step that can't be written makes the save go on
  without that branch's history (`SaveJob.warnings`, shown in the status bar).
- **Cost.** The file grows by the base state's layers (often a whole extra copy of the
  image) and a little JSON. A 4000×2252 photo with 4 filters and 4 filled layers:
  5.4 → 15.3 MB, background write 0.35 → 0.56 s, load 0.13 → 0.18 s. The first undo after
  loading replays from the base (1.7 s there, with Oil Painting in it); the next ones
  took 0–200 ms thanks to the replay checkpoints.

---

## 5. The canvas (`canvas.py`)

`CanvasView` is a plain `QWidget` that does its own zooming/panning (no `QGraphicsView`,
no scroll area). One is created per open project and lives in a tab.

### Coordinates

Two coordinate systems, converted with:

```python
image_point  = (widget_point - self.offset) / self.zoom     # to_image()
widget_point = image_point * self.zoom + self.offset        # to_widget()
```

`offset` is where the image's top-left corner is on screen. Zooming around the mouse
keeps the image point under the cursor fixed (`set_zoom(z, anchor)`).
`auto_fit` is `True` until the user zooms/pans manually; while it's true the image
re-fits whenever the window is resized.

### Painting (`paintEvent`)

1. Fill the background, then a checkerboard where the canvas is (shows transparency),
   then the canvas color if it has one.
2. Work out which part of the canvas is actually exposed (`src`) and draw only that part
   of each visible layer (at its `x, y`), with the layer's opacity. Nothing outside the
   canvas is drawn. Smooth scaling is used only when zoomed out; zoomed in stays
   pixel-sharp.
3. Pixel grid at ≥ 800 % (toggle in Utility panel).
4. Text-tool preview (semi-transparent text following the mouse; laid out once per
   settings and only moved, `_preview_text`).
5. The canvas border: a dark line with a light line outside it, so the edge of the image
   shows on light and dark themes and around a transparent canvas.
6. Selection "marching ants" (animated by a 150 ms timer) and the round brush cursor.

### Mouse → tools

`_update_cursor()` picks the cursor: hand cursors while panning, a plain arrow when the
tool's panel is closed, and otherwise one per tool. The **brush** uses
`cursors.brush_cursor(color, dpr)`: a small paint brush drawn with `QPainter`, its bristle
tip on the hotspot and painted in the pen color. It is cached per color, because
`_update_cursor` runs on every `ToolState.changed`. The size ring is still drawn in
`paintEvent`. The eraser hides the cursor and shows only the ring.

`mousePressEvent` dispatches on `tools.tool`:

| Tool | What happens |
|---|---|
| brush, eraser, line, rect, ellipse | starts a **stroke** (below) |
| select | remembers the start point; release sets `doc.selection` (a click deselects) |
| picker | reads the composite pixel → `tools.color` |
| fill | `imageops.flood_fill` on the layer region via `doc.apply_op("flood_fill", …)` |
| text | adds a text layer with `tools.text` at the click (`doc.add_text_layer`; the outline is made once, here) |
| move | drags the active layer: changes its `x, y` directly as a preview (like a stroke changes its image), then puts it back and records `doc.offset_layer(dx, dy)` on release. Arrow keys nudge 1 px (Shift: 10 px); Esc cancels a drag |
| pan (or Space / middle button) | drags `offset` |

### How a stroke works

This is the most "clever" part of the code, so here it is step by step:

1. **Press** (`_begin_stroke`): keep `before = layer.image`, make `working = before.copy()`,
   and put `working` into the layer. Store the point list in a `_Stroke`, and the layer's
   position (`origin`): points are in canvas coordinates, so drawing on `working`
   translates the painter by `-origin`.
2. **Move** (`_render_stroke`): add the point and redraw what changed.
   - **Line / rectangle / ellipse**: rebuild the shape from the first to the last point,
     **restore** `working` from `before` inside `bounds ∪ previous bounds`, and draw the
     shape again, clipped to that area and to the selection.
   - **Brush / eraser** (`strokes.BrushTrail`): a new point only changes the *end* of the
     smoothed path, so only that small area (`tail_rect()`, the last three points plus the
     pen's reach) is restored from `before` and redrawn. Qt would still turn the whole path
     into an outline on every move, which got laggy on long strokes, so
     `path_near(rect)` passes it only the path segments that can reach that area (found
     with a small grid of segment bounding boxes). The result is the same as drawing the
     whole path, so dash patterns stay continuous and semi-transparent strokes don't darken
     where they cross themselves. Dashed pens use the whole path (their dashes depend on
     everything before). The time per move no longer grows with the stroke length.

   Restoring only the dirty rectangle keeps it fast on big images.
3. **Release** (`_end_stroke`): a brush/eraser stroke is drawn once more in full, exactly as
   the undo history draws it. (The piece-by-piece preview can differ from that by 1 level
   on a few pixels at the image edge, because of how Qt rasterizes shapes that go far
   outside the image.) Then `doc.commit_stroke(...)` records a `StrokeAction` with the
   points and the `StrokeStyle` captured at the press — no pixels. The shape-building and
   drawing functions live in `strokes.py` so the history can redraw the stroke later with
   exactly the same result.
4. **Esc** during a stroke puts `before` back (`cancel_stroke`).

The eraser is the same thing drawn with `CompositionMode_DestinationOut` (paints
transparency instead of color).

### Signals the canvas emits

`zoom_changed`, `cursor_info(point, color)` (feeds the status bar and the Analysis tab),
`color_picked` and `message(str)` (status bar text).

---

## 6. Tools and tool settings (`tools.py`)

- `TOOLS` — `{id: (label, shortcut)}`. Adding an entry automatically gives you a button in
  the Drawing panel, a Tools-menu item and a keyboard shortcut. (You still have to
  implement its behavior in `canvas.py`.)
- `PEN_STYLES`, `CAP_STYLES`, `JOIN_STYLES` — map the names shown in combo boxes to Qt enums.
- `ToolState` — one instance, owned by `MainWindow` (`win.tools`).
  - change settings with `tools.set(width=20, color=QColor("red"))` → emits `changed`
  - change tool with `tools.set_tool("eraser")` → emits `tool_changed`
  - `make_pen()` builds the `QPen` from the settings, `make_font()` the `QFont`
    (font size is in **image pixels**, not points).
- **Tools only work while their panel is open.** `TOOL_PANEL` maps each tool to the panel
  it needs: "Text" for the text tool, nothing for pan and move, "Drawing" for all the others
  (you pick them there). `MainWindow` keeps `tools.open_panels` up to date;
  `tools.needed_panel()` returns the closed panel the current tool needs, or `None`. The
  canvas checks it in `mousePressEvent` (does nothing and shows "Open the … panel" in the
  status bar), in `_update_cursor` (plain arrow cursor) and before drawing the brush ring
  and text preview. Space/middle-button panning always works. Tool shortcuts and the
  Tools menu go through `MainWindow.choose_tool()`, which also opens the needed panel.

Panels both *write* to `ToolState` (user edits a widget) and *read* from it (`sync()` when
`changed` fires — e.g. the picker changes the color, the Drawing panel's swatch updates).
`QSignalBlocker` is used during `sync()` so updating a widget doesn't fire its own
"value changed" handler and loop back.

---

## 7. Image processing (`imageops.py`)

Qt is great at drawing; Pillow, numpy and OpenCV are great at pixel math. `imageops` bridges them:

```python
pil = qimage_to_pil(qimage)   # → Pillow "RGBA"
qim = pil_to_qimage(pil)      # → QImage ARGB32_Premultiplied
```

Helpers that keep the alpha channel correct:

- `_rgb_only(fn)` — runs `fn` on the RGB part only and puts the original alpha back
  (grayscale, invert, sepia, posterize…).
- `_spatial(filter)` — runs blur-like filters in Pillow's **premultiplied** mode `"RGBa"`,
  so transparent pixels don't bleed dark fringes into edges.
- `_rgb_float(fn)` — for the Basic Adjustments: `fn` gets float RGB in 0..1 (numpy) and the
  result is clipped and rounded back. It runs in **strips of 256 rows**, so a 12-megapixel
  image never needs several full-size float copies at once, and keeps alpha untouched.
  With default settings every adjustment gives back exactly the same pixels.

**Transparent pixels and color-only operations.** A fully transparent pixel in a
premultiplied QImage has no color, so it reaches Pillow as black. Operations that look at
neighbours but work on RGB only (`_rgb_only`, `_gray_spatial`, `_binary`, dithering, and
almost all effects through `_rgb_image` / `_rgb8`) would pull that black into the edge
of a shape on a transparent layer (dark fringe in Watercolor, Oil Painting…) or see a
hard edge at the outline (bright line in Neon Glow, Pencil Sketch). So `_split_alpha`
first gives every fully transparent pixel the color of the **nearest visible pixel**
(`_fill_clear`), and the original alpha is put back afterwards, so the filled pixels stay
invisible. How it works: the rim of the area with alpha ≥ 128 is labelled with
`cv2.distanceTransformWithLabels`, which also tells every other pixel which rim pixel is
nearest; a table lookup (on threads, `_in_strips`) copies the colors. Pixels with low
alpha are not used as sources: un-premultiplied, their colors are very coarse.
Images without fully transparent pixels skip all of this (results unchanged);
on a 6000×4000 cut-out it costs about 0.5 s. `_rgb_float` passes `fill=False`: it works
pixel by pixel, so neighbours don't matter. Effects that compute a statistic over the
whole image don't count transparent pixels at all: `_stats_mask(alpha)` marks the
pixels to measure (alpha ≥ 128, like `_fill_clear`; None when every pixel counts).
Auto Contrast and Equalize pass it to Pillow as `mask` (through `_with_stats_mask`);
Thermal Camera and Duotone get it from `_noise_rgb(fn, stats_mask=True)` and hand it to
`effects._stretch`. So a cut-out gives the same visible pixels however much empty space
is around it. Opaque images give exactly the same result as before. (`_kmeans_palette`,
used by a few stylization effects, still samples every pixel.)

Some notes on the Basic Adjustments:

- Brightness, Contrast and Saturation are -100..100 % (Contrast pivots on middle gray,
  Saturation mixes with the Rec. 709 brightness). Hue Shift uses the CSS `hue-rotate`
  matrix (keeps brightness). Exposure works in linear light (+1 stop = twice the light).
- Color Balance shifts R/G/B separately in shadows, midtones and highlights (weights
  (1−L)², 2L(1−L), L²) and then puts each pixel's brightness back ("preserve luminosity").
- Temperature and White Balance's manual part share `_temperature_gains`: per-channel
  multipliers, normalized so brightness stays the same. White Balance's "Auto %" is
  gray world: scale the channels until their averages (over visible pixels) match.
- Highlights Adjustment only affects pixels brighter than ~45 % (smoothstep mask).
- Sharpen's Amount is one 3×3 kernel (`soft + f·(image − soft)`), not `Image.blend`:
  Pillow runs kernels without holding the GIL, `blend` stalled the UI for ~0.4 s.

Notes on the Blurs (OpenCV, imported on first use by `_cv()` so start-up stays fast):

- `_premultiplied(fn)` gives `fn` the pixels as premultiplied RGBA (uint8 H×W×4), like
  `_spatial` does for Pillow filters, so transparent areas don't bleed dark edges.
  `_convolve(kernel)` = `filter2D` with a normalized float kernel (OpenCV switches to an
  FFT for big kernels) and edge pixels repeated past the border.
- Median Blur = `cv2.medianBlur` (replaced Pillow's, which held the GIL; sizes up to 31).
  Bilateral Blur = `cv2.bilateralFilter` on RGB; "Edge keeping" is its color sigma, so
  differences bigger than that are treated as edges and kept.
- Motion Blur and Lens Blur draw their kernel (a line / a filled circle) 4× larger with
  anti-aliasing and shrink it, so short lines and small discs are smooth.
- Lens Blur's "Highlights" blurs a gamma-brightened copy (power up to 3) and brings it
  back, so bright spots spread into bright discs (bokeh). Alpha goes through the same
  blur without the curve, and color is clamped to alpha (premultiplied rule). The curve
  is a 256-entry table (much faster than a power per pixel).
- Radial Blur averages copies of the area that are zoomed (Zoom) or rotated (Spin)
  around the center, `cv2.warpAffine` each. The number of copies follows how far the
  farthest corner moves (about one per 1.5 px, 2–96). The copies are summed as `uint16`
  integers (exact) and rounded half up.
- **`_in_strips(h, fn)`** runs `fn(y0, y1)` for strips of `STRIP_ROWS` (128) rows on up
  to 8 threads. OpenCV lets go of the GIL, so the strips really run at the same time, and
  a strip's buffers stay in the CPU cache. The strip size is fixed, so the result never
  depends on the number of CPUs (replay needs identical pixels). Lens Blur
  (`_filter2d_strips`: each strip also gets the rows the kernel reaches), Radial Blur
  (each strip warps only its own rows: with `WARP_INVERSE_MAP`, starting at row y0 just
  shifts the matrix) and Page Curl use it. On 6000×4000: Lens 3.0 → 1.6 s, Radial
  6.1 → 1.6 s.

Notes on the Sharpening filters:

- `_premul_rgb(fn)` gives `fn` premultiplied float RGB of the whole image and clamps the
  result to 0..alpha, keeping alpha as it was. Sharpening premultiplied color means the
  (color 0) transparent pixels don't cause dark halos around shapes.
- High Pass = image − Gaussian blur. "High-pass layer" shows it on middle gray (the
  classic filter, meant for an Overlay layer); "Sharpened image" does the Overlay blend
  right away. Amount 0 changes nothing (Overlay with 50 % gray is a no-op).
- Laplacian Sharpening is one 3×3 kernel: image − amount·Laplacian (4 or 8 neighbours).
- Clarity Boost adds (brightness − big Gaussian blur of it) to all channels, weighted by
  a midtone mask 1 − (2L − 1)², so shadows and highlights are protected.
- Unsharp Mask is still Pillow's, now with its Threshold setting exposed.

Notes on the Edge Detections:

- They all look at brightness only and output a gray edge map (`_gray_spatial`; alpha is
  kept). `_look` applies Strength % and "White on black" / "Black on white".
- Sobel, Scharr and Prewitt share `_gradient_edges(name)`: x kernel from
  `_GRADIENT_KERNELS`, y kernel = its transpose, magnitude divided by the kernel's
  response to a full 0→1 step (4, 16, 3), so Strength 100 % puts a full step at white.
  The generated functions get a proper `__qualname__`, so they can still be pickled to a
  helper process.
- Roberts' kernels are diagonal, so its direction choice is "Lines along ↘ / ↙", not
  vertical/horizontal.
- Canny = `cv2.Canny` (L2 gradient) on 8-bit brightness after an optional Gaussian blur.
- Laplacian of Gaussian is scale-normalized (× σ²) and × 4.13 (≈ √(2πe)), so a full step
  peaks near white at any σ.
- Sketch Edges: "color dodge" of brightness with a blurred negative of itself, raised to
  a power (Darkness). "Colored" multiplies by a lightened copy of the picture.
- The old Find Edges, Contour, Emboss (and Smooth) aren't in the user's list; they're in
  the "Other" group.

Notes on the Noise Filters:

- Gaussian, Salt-and-Pepper and Speckle Noise and Grain Simulation are random: they take
  `seed` (see the rules above) and draw all their noise from one
  `np.random.default_rng(seed)` over the whole image (`_noise_rgb`, not in strips), so
  the same seed always gives the same pixels. "Monochrome" uses one value per pixel for
  R, G and B.
- Speckle is multiplicative (`a · (1 + noise)`): black stays black.
- Grain Simulation draws noise at 1/size resolution and scales it up (soft clumps),
  normalizes its strength so Grain size doesn't change how strong it looks, and weights
  it by 4L(1 − L) (strongest in the midtones).
- Remove Noise = `cv2.fastNlMeansDenoisingColored` (non-local means, 7×7 patches, 21×21
  search). The slowest filter so far: ~2.6 s on 4000×3000, in the background.

Notes on the Morphological Filters:

- Erosion, Dilation, Opening, Closing = `cv2.erode` / `dilate` / `morphologyEx` with a
  Circle, Square or Cross element of radius Size, on **premultiplied RGBA** (all four
  channels): on a layer with transparency, erosion shrinks a shape and dilation grows it.
  Min/max per channel keep the premultiplied rule (color ≤ alpha).
- Skeletonization: brightness is thresholded into shapes ("Shape is" Bright or Dark),
  then thinned to connected 1-px center lines by Zhang–Suen (`_zhang_suen`). A distance-
  transform "medial axis" was tried first and dropped: on discrete circles it gives
  hundreds of spurious branches (765 px for a disk; Zhang–Suen gives 1).
- `_zhang_suen` is the textbook algorithm made fast. Each pixel's 8 neighbours are packed
  into a byte and looked up in a 256-entry table (`_ZS`). Whole-image passes while many
  pixels go; then a list of pixels to check, where a pixel is checked in both sub-step
  kinds after its last neighbour change and then dropped. Tested equal to a plain
  implementation on noise, blobs of several sizes and a mix. 4000×3000 noise: 1.1 s (the
  first, list-only version took 12.5 s and stalled the UI; a plain one takes minutes on
  big blobs).
- Edge Thinning is *not* the same thing on a mask: it thins the image's edges, keeping the
  Sobel edge strength only where it is the largest across the edge (non-maximum
  suppression, Canny's thinning step), with a Threshold. Output is gray, 1 px wide lines.

Notes on the Artistic Color Filters:

- Every look is **data** (`LOOKS`, `PHOTO_LOOKS`): tone curves per channel (`"rgb"` first,
  then `"r"`/`"g"`/`"b"`, as (in, out) points), saturation, split toning (a tint for the
  shadows and one for the highlights, weighted (1 − L)² and L²) and fade (lifted blacks).
  `_apply_look(look, amount)` applies any of them; Amount mixes with the original, so
  Amount 0 gives back exactly the same pixels.
- Speed: the input is 8-bit, so the whole curve chain is worked out once for the 256
  levels (a 256×3 table) and pixels are looked up in it. `np.interp` per pixel took
  2–4 s on 4000×3000; the table takes ~0.7 s for the whole look.
- `_curve_lut` draws straight lines between the points and smooths them a little (exact
  ends, never decreasing for increasing points).
- To add a look: add an entry to `PHOTO_LOOKS` (it appears in the Photo Looks drop-down)
  or to `LOOKS` with a small wrapper function and a `FILTERS` entry.
- "Photo Looks" is the user's "Instagram-like filters": presets in that spirit, with our
  own names (no brand or Instagram filter names in the app).

Notes on the Color and Tone filters:

- Sepia Tone, Multitone and False Color Mapping all turn each pixel's brightness into an
  index into a 256-entry color table (`_gradient` builds it from a list of colors,
  `_map_luma` looks it up). The false-color maps are in `COLOR_MAPS`.
- Colorize maps brightness black → chosen color → white (like HSL with the pixel's
  lightness). Color Replacement *adds* the difference between the two colors where the
  pixel is close to the source color, so shading inside the area is kept. Color Isolation
  compares hues around the color wheel and treats nearly gray pixels as "other".
- Dithering: Floyd–Steinberg uses Pillow's `quantize` (C, doesn't hold the GIL) once per
  channel against a palette of n gray levels, so any number of levels works (one palette
  of n³ colors would be capped at 256). Ordered adds an 8×8 Bayer pattern before rounding;
  the pattern starts at the top-left of the area being filtered (selection or image).
- Posterize and Solarize moved here from the Effects panel. Posterize now takes a number
  of levels (2–32) instead of bits.

Every operation is registered in one of two dicts:

```python
FILTERS = { "Gaussian Blur": (gaussian_blur, [("radius", "Radius", 0.5, 50, 3, 0.5)]), ... }
EFFECTS = { "Oil Painting":  (oil_painting,  [("size",   "Brush size", 1, 15, 6, 1)]), ... }   # effects.py
#           menu/button name   function       parameters: (kwarg, label, min, max, default, step)
```

A parameter spec is one of three kinds (`widgets.ParamSliders` builds the row):

| Kind | Spec | Row | Value passed to the function |
|---|---|---|---|
| number | `(key, label, min, max, default, step)` | slider + spin box (float if step < 1) | int / float |
| color | `(key, label, "color", "#rrggbb")` | color button | `"#rrggbb"` |
| choice | `(key, label, "choice", [options…], default)` | drop-down | the chosen text |

Values are plain numbers and strings on purpose: they are copied into the undo history
and may be sent to a helper process (`jobs.run_op`). `widgets.spec_default(spec)` gives
the default of any kind.

The Filters menu, the Filters/Effects panels and their parameter sliders are all
generated from these dicts. `FILTER_GROUPS` / `EFFECT_GROUPS` sort the names into groups
("Blur and Sharpen", …) for the panels and the menu (one submenu per group); `grouped()`
puts any name that isn't in a group into "Other", so a new filter never goes missing. A
name may be in more than one group: "Quick Adjustments" (first) repeats a few common
one-click filters.

### Effects (`effects.py`)

`EFFECTS` and `EFFECT_GROUPS` live in their own module (imageops was getting long); it
imports imageops' helpers, never the other way round. The Effects panel and the
Filters ▸ Effects menu (one submenu per group) are built from them exactly like filters.
Pixelate, Add Noise and Vignette (older effects, functions still in imageops) sit in
"Other" until their groups replace them.

Effects work on the whole image at once (`_rgb_image`: float RGB 0..1; `_rgb8`: uint8),
not in strips, because they look far around each pixel. Alpha is kept. Shared helpers:

- `_noise_field`, `_paper`, `_streaks`: random textures (soft blobs, paper tooth,
  strokes along an angle) from the effect's `seed`, always drawn in the same order.
- `_sketch_lines` (color dodge: gray / blurred gray), `_ink` (difference of Gaussians,
  "XDoG"), `_smooth_colors` (a few bilateral passes), `_kmeans_palette` +
  `_nearest_color` (a few colors that fit the picture; fixed sample and start, so
  always the same), `_halftone` (printed dot screen at an angle).

Notes on the Artistic / Painting group:

- Oil Painting is "oilify": each pixel takes the most common of `levels` brightness
  steps in its brush window, and the mean color of those pixels. Done with OpenCV box
  filters, one per level, in two passes (counts, then colors only where that level
  won); 16-bit sums up to radius 7. The two passes run in strips (`_in_strips`), each
  computed with `size` extra rows above and below and only its own rows kept, so the
  result is identical to one pass: 6000×4000 3.5 → 1.1 s. Texture = soft relief from the
  smoothed result (whole image).
- Watercolor: washes smoothed at a smaller scale, wobbled with smooth noise
  (`cv2.remap`), lightened, then darkened/lightened by a pigment density
  `C' = C − (C − C²)(d − 1)` (Bousseau et al.) for edge rims, paper granulation and blotches.
- Pencil Sketch / Charcoal: color-dodge lines plus hatching or smudged tone; charcoal
  only "sticks" to the raised parts of the paper texture.
- Pastel / Crayon: smoothed colors laid down where pressure (darker = harder) plus paper
  grain beats a threshold; strokes shade the color along the stroke angle.
- Pop Art "Bold colors" posterizes brightness into palette colors, a different palette per
  copy in the grid (the grid also tiles the alpha). "Comic dots" prints each channel as a
  halftone at its own angle, with ink lines.
- Pointillism: one dot per cell of a jittered grid (spacing ≈ the radius, so they
  overlap); each pixel shows the dot with the highest random priority, blended at its
  1-px edge over the dot under it (or the paper). Vectorized over strips of 128 rows;
  ~3.5 s on 12 MP, the slowest of the group, with Comic / Cartoon (~3 s, k-means + bilateral).

Notes on the Light and Glow group:

- Light is added with *screen* (`_screen`: 1 − (1 − a)(1 − light)), so it never clips
  harshly. Positions are % of the area being changed (selection box or layer), sizes %
  of its shorter side, so a setting looks the same on any image size.
- Smooth layers (flare, rays, spot, leak) are computed on a smaller copy (`_work_size`,
  long side 400–1600 px) and scaled up; big glows use `_soft_blur` (blur a smaller copy).
  All 0.2–0.7 s on 12 MP, Neon Glow ~1.3 s.
- Lens Flare: core, glow, 6 star rays, a horizontal streak, a rainbow ring and 7 ghost
  discs on the line from the light through the center (fixed layout, no seed).
- God Rays: bright areas (and the source point) zoom-blurred towards the source: 64
  `warpAffine` copies of the mask, each pulled closer to the source, weaker further out.
- Glare: highlights × "how much brighter than around them" (so a big sky doesn't become a
  wall of rays), convolved with 2–4 fading lines through the center.
- Light Leak: 5 random soft blobs plus an edge wash, from the seed.

Notes on the Distortion group:

- Distortions move pixels, so transparency moves too: they run on premultiplied RGBA
  (`imageops._premultiplied`) and sample it with `cv2.remap` (`_remap`). A map gives,
  for each output pixel, the source position to read; borders reflect, or are
  transparent where the picture should end (circular fish-eye, page curl).
- Twirl turns by angle × (1 − r/R)² inside the radius; Swirl by strength × e^(−r/R)
  everywhere. Bulge/Pinch reads from radius rn^(1+e) inside the circle (1 at the rim,
  so no jump). Fish-eye is equidistant: source radius = tan(rn·θ)/tan(θ).
- Page Curl rolls the paper past an axis onto a cylinder: paper at distance s shows at
  u = R sin(s/R), then lies flat upside down (u = πR − s). Four layers (flat page,
  front of roll, back of roll, flap) composited with "over"; the back is paper color
  with a faint see-through gray, and the flap shadows the page. Only the box the roll,
  the flap and its shadow can reach is computed (everything else comes out unchanged),
  in strips (`_in_strips`); the shadow is blurred with `_soft_blur` (a smaller copy),
  since its blur is huge on big images (σ = 400 px on 6000×4000). Three passes: the
  flap's alpha, the shadow blur over the whole box, then the picture. On 6000×4000:
  default 9.1 → 1.9 s, amount 60 / roll 20 % 24.5 → 2.3 s.
- Glitch / Datamosh use the seed: shifted slices, channel swaps, red/blue split, scan
  lines; or blocks copied along per-row motion vectors from the result so far (smears).

Notes on the Texture and Pattern group:

- Surfaces (paper, canvas) are height maps lit from one side by `_relief`. It scales the
  slopes so their spread is 1, so "strength" means the same amount of shading whatever
  the height map's units (±20 % for paper, ±30 % for canvas at 100 %).
- Paper: noise fields of several sizes (fine, rough watercolor); handmade adds fibers
  (thresholded `_streaks` at 5 random angles); crumpled uses ridged noise (1 − |noise|)
  for sharp creases. Canvas: plain weave, the vertical thread on top where column + row
  is even, with the thread positions bent by smooth noise (`irregular`).
- Halftone reuses `_halftone`; CMYK takes out the gray part as black and screens C, M, Y,
  K at 15°, 75°, 0°, 45° (turned with the angle), multiplied on the paper.
- Hatching: up to four line layers (0°, 90°, 45°, −45° + angle) that start at darker and
  darker tones; each line gets thicker as the tone darkens.
- Embroidery: cross-stitch shrinks the picture to one pixel per stitch, picks
  `_kmeans_palette` colors, and draws two shaded diagonal threads per cell over cloth
  with holes at the corners. Satin stitch finds color areas on a half-size bilateral-
  smoothed copy (the slow part), gives each area its own stitch direction, and outlines
  the areas. ~2–3.5 s on 12 MP, the slowest of the group.
- Cracked glass, snow and rain draw their shapes one by one with OpenCV (polylines,
  circles, lines) from the seed. Glass pieces are the connected areas between cracks
  (`cv2.connectedComponents`); each piece but the biggest gets a small random shift and
  brightness change. Sizes scale with `_unit` (shorter side / 1000).
- Bokeh: a sharp area around the focus point, then a blend into two blur levels (40 %
  and 100 %). The blur is done in linear light on a brightened copy (bright spots
  become bright discs) with an aperture-shaped kernel (`_kernel_shape`: circle,
  hexagon, heart, star), on a smaller copy when the radius is big.

Notes on the Color Effects group:

- Most map brightness through a lookup table (`imageops._gradient`, 1024 steps) built
  once per call: gradient map, duotone/tritone, sepia variants, thermal, night vision.
  Presets are dicts of color stops (`GRADIENT_MAPS`, `DUOTONE_PRESETS`,
  `SEPIA_VARIANTS`, `THERMAL_PALETTES`); "Custom" uses the color parameters.
- `_stretch` is auto levels from percentiles of a fixed sample (duotone, thermal), so
  the colors use the whole gradient whatever the picture's exposure.
- Infrared guesses what reflects infrared: `_foliage_sky` finds leaves by hue (green
  relative to the pixel's own green, so dark leaves in shade count too) and blue sky.
  Leaves turn bright, sky dark; Aerochrome then puts infrared → red, red → green,
  green → blue, like the color infrared film.
- Hue work uses OpenCV's float HSV (`_hsv`, `_rgb_from_hsv`). Color Shift Cycling turns
  the hue by position (across, rings, spiral) or brightness and then restores each
  pixel's brightness, so the picture stays readable.
- Thermal and night vision add seeded sensor noise.

Notes on the Motion and Blur group:

- They move pixels, so they work on premultiplied RGBA (as float, `_premul_float`) and
  transparency moves too.
- Zoom, spin and even directional blur use "doubling": average the picture with a copy
  moved by half the full move, then the result with a copy moved by a quarter, and so
  on. n passes give 2^n evenly spread copies for n warps (`_passes`: copies < 1 px
  apart, at most 10 passes). A first warp by minus half the move centers the spread.
- `_streak_light` brightens highlights before the blur, so lights become streaks.
  `_sharp_center` blends the original back in a soft circle (zoom / spin).
- The "Fading trail" motion blur is one convolution with a one-sided line kernel that
  fades out (samples splatted bilinearly). 48 separate warps took 3.4 s; this takes 1.1 s.
- Trails: shifted copies with weight k^i, combined by Mix (weighted average), Lighten,
  Darken, or Behind (each copy goes under what is already there, for cut-outs).
- Speed lines are filled polygons (`cv2.fillPoly`, anti-aliased) from the seed: wedges
  toward the center, or long thin diamonds along an angle. "Blur picture" first runs
  zoom blur or directional blur.

Notes on the Special Stylization group:

- 3D Anaglyph guesses depth (flat, bottom near, center near, bright near) and moves
  each pixel left / right by offset × depth (`cv2.remap`; maps must be float32). Left
  view → red (or green, or red + green), right view → the other channels.
- Chromatic Aberration scales (lens) or shifts the R and B channels in opposite
  directions; the lens style also softens towards the corners.
- Vaporwave: gradient map + some of the picture's own colors, R/B split, a neon
  perspective grid (lines to a vanishing point, cross lines closer together towards
  the horizon), scan lines.
- Retro 8-bit Pixels shrinks the premultiplied picture to `pixels` across, picks the
  nearest palette color (optional 4×4 Bayer dither, spread ≈ the median gap between
  palette colors), and scales back up with nearest neighbour. It is the one effect
  here that changes alpha on purpose: alpha ≥ 50 % → opaque, else transparent (pixel
  steps). Palettes have plain names (no product names).
- Stencil thresholds a blurred brightness (`smoothness`) into 2 or 3 flat tones;
  "Paper is Transparent" puts the coverage into alpha. Silhouette: dark parts → ink,
  bright parts slightly brightened.
- Double Exposure works on one layer, so the second shot is a copy of the picture
  (mirrored, upside down or the same way; scaled, turned, moved). Blends: screen,
  lighten, average, or "in the dark areas" (copy shown where the picture is dark).
- Tilt-Shift: like Bokeh (two blur levels in linear light on a smaller copy) but the
  sharp area is a band at an angle; then more saturation and an S-curve.

They're applied via `MainWindow.run_pil_op(fn, name, params)` (`name` must be the name `fn`
is registered under: the undo step stores the name, see `ops.py` "filter"), which runs the filter **in
the background** (see "Background work" below) and then records it with
`doc.apply_result` (so: undoable and selection-aware). The undo history re-runs filters
when it rebuilds a state, so a filter must be deterministic: if it uses randomness, give
it a `seed=None` parameter (like `add_noise`) and `run_pil_op` will pick and remember a
seed for each application.

### Background work (`jobs.py`)

Filters, effects and their previews run off the UI thread, so the
window keeps painting and reacting while they work (a small animated bar in the status
bar shows that something is running).

- **Threads are enough.** Pillow, numpy and OpenCV release Python's global lock (GIL)
  while they crunch pixels. Measured on 4000×3000: with any filter running on a thread,
  the UI thread is never blocked for more than ~30 ms.
- **Unless an operation holds the GIL.** Pillow's median filter did (~1 s stalls even on
  a thread) until it was replaced by OpenCV's; `Image.blend` does too (Sharpen avoids it).
  Functions in `jobs.PROCESS_OPS` (empty right now) are sent to a child process instead
  (`ProcessPoolExecutor` with "spawn": forking a process with Qt threads is unsafe, and
  "forkserver" helpers outlived the app when it was killed). Each helper runs a small
  thread that quits it when the app's process is gone (`_watch_parent`), and a normal quit
  stops them (`shutdown_processes`, on `aboutToQuit`). Helpers import the main module
  again, so entry points (`main.py`, `__main__.py`) must keep their
  `if __name__ == "__main__":` guard. The worker thread just waits for the helper. If you add a filter, time it on a big
  image in a thread; if the UI stalls, add it to `PROCESS_OPS`.
- `jobs.run_op(fn, region, params)` is the one function that runs a Pillow op on a QImage
  region, picking thread or process. The *same* function is stored in the undo step, so
  the replay (which still runs on the UI thread) gives identical pixels.
- `jobs.Lane`: one worker thread. `submit(work, done, failed)` runs `work()` on the thread
  and `done(result)` back on the UI thread (a queued Qt signal). `MainWindow` has three:
  `apply_lane` (jobs in order), `preview_lane` (latest only: a new preview replaces the
  one waiting, so dragging a slider doesn't build a backlog) and `save_lane` (saving
  projects, see section 10).

**Applying while the user keeps working.** `_start_apply` keeps the layer image as it was
when the work started (`base`, a free copy-on-write copy). When the result is back,
`doc.apply_result` checks that the layer still has exactly those pixels (same
`QImage.cacheKey()`, which changes whenever pixels change). If so, it pushes a
`PixelsAction` whose first run pastes the ready result (and then drops it: the history
still stores no images). If not (the user drew, undid, …), the result is thrown away and
the work starts again on the new pixels. So Apply never has to lock editing, and the
result is always the filter applied to the pixels it lands on.

**Previews** (`tool_panels._LayerPreview`) work the same way: each request gets a number;
a result is shown only if it's the newest request and the layer didn't change meanwhile.

**Still on the UI thread:** undo/redo replay (a rebuild re-runs the steps after the
nearest kept state, see "Fast redo"), the fill tool, transformations, and opening files
(which waits for its PNG threads). Saving runs in the background (section 10).

`flood_fill` is a numpy scanline fill (contiguous region, per-channel tolerance), used by
the Fill tool.

---

## 8. The main window (`main_window.py`)

### Layout

```
┌ menu bar ─────────────────────────────────────────────────────────────────┐
├ left dock ──────┬ central: QStackedWidget ─────────────┬ right dock ───────┤
│ [Tools]         │  page 0: "No project is open"        │ [Layers][Branches]│
│ category buttons│  page 1: QTabWidget of ProjectViews  │ [History]         │
│                 │  (each a QStackedWidget of one       │ [Analysis]        │
│                 │   CanvasView per branch)             │                   │
│ ─────────────── │                                      │                   │
│ panel tabs      ├ bottom dock: [Text] ─────────────────┤                   │
│ (Drawing, …)    │                                      │                   │
└─────────────────┴──────────────────────────────────────┴───────────────────┘
```

The docks have their title bars hidden (`setTitleBarWidget(QWidget())`) so the tab bars
act as titles, like the reference design. `setCorner(...)` makes the side docks run the
full height so the Text dock sits only under the canvas. View menu items toggle them.

### Actions

`_build_actions()` creates every command as a `QAction` with `_act(name, text, slot,
shortcut, needs_doc)` and stores it in `self.actions_by_name[name]`. Menus *and* panel
buttons reuse these same actions, so a shortcut, a menu item and a button always do the
same thing and are enabled/disabled together. Actions with `needs_doc=True` are
disabled when no project is open. Every slot is wrapped in `_safe()`, which shows an
error box instead of crashing if something throws.

### Current document

`self.project` is the visible tab's project; `self.doc` / `self.canvas` are its current
branch and that branch's canvas (all `None` with no tab). `_on_tab_changed` updates them,
switches the undo group to the branch's stack, enables/disables actions and emits
**`document_changed(doc)`** — panels connect to that to re-attach. Switching branches
goes through the same method (via `ProjectView.branch_shown`).

### Branches

A *branch* is a variation of the project, e.g. an Instagram post, plus "instagram reel
cover" and "youtube thumbnail" branches made from it and resized. They live in one
`.mpillow` file but are otherwise independent:

- `Project.new_branch(name)` calls `Document.fork()`: a new `Document` with the same size
  and (copy-on-write) layers and an **empty undo history**. It costs no memory until one of
  the two branches is edited.
- Each branch has its own size, layers, selection and undo stack. Undo never crosses
  branches, and making/renaming/deleting a branch is **not** an undo step (it marks the
  project unsaved through `Project._structure_dirty` instead).
- The tab widget's pages are `ProjectView`s (`QStackedWidget`). A view makes a branch's
  `CanvasView` the first time that branch is shown, via `MainWindow._make_canvas`, which also
  adds the branch's undo stack to the undo group. Each branch keeps its own zoom/scroll.
- Deleting a branch: `Project.remove_branch()` → `ProjectView.drop()` →
  `MainWindow._discard()` (same teardown as closing a tab, for one branch).
- UI: the **Branches** tab (`panels/branches_panel.py`) and the **Branch** menu, whose
  bottom part lists the branches (rebuilt each time the menu opens). Export saves the
  current branch, suggesting the file name "project - branch".

### Opening/closing projects

- `add_project(project)` creates the `ProjectView`, connects its signals to **bound
  methods** of the window and adds the tab.
- `close_tab(i)` first waits for a running background save (or autosave) of the project,
  asks to save if dirty (any branch), deletes its autosave copy, then tears everything
  down for every
  branch: `canvas.dispose()`, `doc.dispose()`, `deleteLater()` both, and a moment later
  `release_memory()`. See next-but-one section for why.

---

## 9. Panels

All panels get `win` (the `MainWindow`) in their constructor.

**Left dock** (`panels/tool_panels.py`): the category buttons are **checkable toggles**:
checked means that panel's tab is open. Clicking a button calls `win.open_panel(name)` or
`win.close_panel(name)`. The tabs have no close button; the buttons are the only way to
close them. **Everything starts closed** (including the Text dock).

- `open_panel` creates the panel the first time (using `PANEL_FACTORIES`), inserts its
  tab in **button order** (`_panel_order`), checks the button and shows the tab. Other code
  (running a filter with settings from the menu) also calls it, and the
  button follows.
- The panel tabs use `widgets.FitTabBar`: no scroll arrows; when the tabs don't fit the
  dock, the current tab keeps its full name and the others share the rest, each cut
  down to at least its first letter + "…" (full name in the tooltip).
- `close_panel` only removes the tab and hides the panel; the panel object stays in
  `self.panels`, so reopening is instant and keeps its settings. There is one of each
  panel per window, so this doesn't grow memory. Hiding also cancels the filter preview.
- "Text" is different: it shows/hides the bottom Text dock (and selects the Text tool when
  opening). Its checked state follows the dock's `toggleViewAction()`, so hiding the dock
  from the View menu unchecks it too.
- Both go through `_set_panel_open(name, open)`, which sets the button and tells
  `ToolState.set_panel_open()`. That is what stops you drawing with a closed panel (see
  section 6).

| Panel | Notes |
|---|---|
| `DrawingPanel` | tool buttons + pen/shape/fill settings; two-way synced with `ToolState` |
| `FiltersPanel` / `EffectsPanel` | `_OpListPanel`, generated from `imageops.FILTERS` / `EFFECTS` and their groups. A fixed settings area on top, a scrolling list of grouped, same-size buttons below. Clicking a button only *selects* the operation: its name, `ParamSliders`, a Preview check box, Reset (back to the defaults) and Apply appear on top (the menu does the same through `select(name)`). A name can have several buttons (`buttons[name]` is a list). The settings pages sit in a `QStackedWidget`; only the shown page gets a non-`Ignored` size policy, otherwise the stack would stay as tall as Color Balance's nine sliders. Preview: debounced (150 ms), computed in the background by `_LayerPreview`, shown with `doc.set_preview`, recomputed when the undo stack index, active layer or selection changes; cleared when the panel hides or the branch changes. The Filters and Effects panels share `doc.preview`, so `_LayerPreview.clear()` only clears a preview it made. Random effects keep one seed per operation until Apply, so the preview and the result match exactly |
| `TransformPanel`, `UtilityPanel` | just buttons wired to existing `QAction`s (`_action_button`), one per row so they fit the dock width |

`_Panel` is the shared base: a scroll area with the big bold title.

**Bottom dock**: `TextPanel` — font, size, B/I/U, color, background color (right-click
clears it) and the text itself; all stored in `ToolState`. When the active layer is a
text layer, it shows and edits that layer (see [Text layers](#text-layers-textlayerpy)).

**Right dock**:

- `LayersPanel` — rebuilt from scratch (debounced 120 ms) whenever `layers_changed` fires;
  list rows are reversed relative to `doc.layers`. Rows are drawn by `LayerDelegate`
  (eye · thumbnail · name; hidden layers are dimmed). The eye is drawn by `_paint_eye` in
  the row's text color (white on the selected row), not taken from the icon theme.
  Thumbnails (`_thumbnail`, also used by Branches) are made at the screen's pixel ratio,
  so they stay sharp on HiDPI screens, with a thin grey frame. Clicks on the eye are caught by
  an event filter on the list's viewport (so they toggle visibility without selecting the
  row); double-click on the name renames. Both go through `doc.set_layer_props`, so they're
  undoable. The last row is the **canvas** (size and fill color, no eye). It is only
  enabled, not selectable: `_row_changed` puts the selection back on the active layer, and
  double-clicking it triggers the `canvas_properties` action. Layer thumbnails show only
  the part of the layer on the canvas.
- `BranchesPanel` — the project's branches (thumbnail · name · size, drawn by
  `_BranchDelegate`). Click switches, double-click renames, buttons trigger the
  `new_branch` / `rename_branch` / `delete_branch` actions. Only the current branch's
  thumbnail is redrawn (400 ms after editing pauses), straight at thumbnail size.
- History — a stock `QUndoView` attached to the undo group (no custom code). It shows the
  current branch's history.
- `AnalysisPanel` (inside a scroll area) — the only Analysis panel; there used to be a
  second one on the left. Histogram + stats, recomputed (debounced 300 ms) only while visible;
  big images are downscaled to ~1 MP first so it stays fast.

---

## 10. Startup, dialogs and the project file format

**Startup** (`app.py → main()`): create the `QApplication`, apply the theme, set the
icon, install the crash log (`crashlog.install`), make this run's recovery folder
(`recovery.Session`) and offer to restore projects left by a crash (`_offer_recovery`). With file arguments, open
them straight into a `MainWindow`; otherwise show the `WelcomeWindow`. The welcome window
calls back into `main()`'s `open_editor`, which lazily creates the main window, runs the
New/Open dialog, and only closes the welcome window if a project actually got opened.

**The look** (`theme.py`): the app uses the **Fusion** style on every system, with our
own light and dark palettes (purple accent, like the icon). The palette follows the
system's light/dark setting (`styleHints().colorScheme()`, unknown counts as light) and
changes live through `colorSchemeChanged`. Why not the system style: the pip PySide6
has no Breeze style, and Windows/macOS would each look different; one style means one
look to test. `AppStyle` is a `QProxyStyle` over Fusion that only draws the tab close
button (a plain ×; Fusion took a red square from the KDE icon theme). Custom drawing
should take its colors from the palette (`option.palette` in delegates) so it works in
both themes; the layer eye, for example, is drawn by hand in the row's text color. Test
scripts that don't call `theme.apply_theme(app)` get the platform's default look.

**Preferences** (`dialogs.PreferencesDialog`, Edit → Preferences…, Ctrl+,): autosave on/off,
its minutes and number of edits, and whether the undo history goes into project files
and into autosave copies. `settings.Preferences` is a dataclass that reads and writes
them with `QSettings` (group `preferences/`; on Linux in
`~/.config/Vikonad/Magical Pillow.conf`). The window reads them once (`MainWindow.prefs`)
and `apply_preferences()` applies a change at once. Test scripts that open the dialog
should point `XDG_CONFIG_HOME` somewhere else, or they change the user's settings.

**Canvas Properties** (`dialogs.CanvasDialog`): width, height, keep aspect ratio,
"Scale the image" (on = `doc.scale`, i.e. Resize Image; off = `doc.resize_canvas` with the
anchor, i.e. Canvas Size) and the fill color (Transparent or a color). Image → Resize
Image… and Canvas Size… open it with "Scale the image" on or off. Color and size are two
undo steps.

**New Project dialog** (`dialogs.py`): the "Canvas color" choice becomes the canvas's
fill color; the project starts with one empty layer. three `CATEGORIES` (Display / Printing /
Photography). Each defines its first combo (aspect ratio or paper size) and the function
`resolutions(category, option, portrait)` produces the second combo's entries.
Editing the width/height spin boxes switches the resolution combo to "Custom".
`AspectPreview` draws the light-blue preview box.

**`.mpillow` file** = a normal **zip** file you can open with any archive tool:

```
manifest.json        {"format": "magical-pillow", "version": 5, "name", "current",
                      "branches": [{"name", "width", "height", "canvas_color", "active",
                                    "layers": [{"name", "visible", "opacity", "x", "y", "file",
                                                "text": {…}   (text layers only)}, …],
                                    "history": "history/0000.json"   (optional)}, …]}
layers/0000.png      a layer image (its own size, with alpha), bottom layer first
layers/0001.png      …   (also the pictures the saved histories need)
history/0000.json    a branch's undo history (version 4; see "Saved undo history")
preview.png          256-px thumbnail of the current branch, flattened
```

A layer that is still identical in several branches (same `QImage.cacheKey()`) is written
once and referenced by each; loading shares it again, so it stays one copy in memory.
`Project.save()` / `Project.load()` handle it. Saving has three parts, so the window can
do the slow one in the background: `prepare_save(path)` (UI thread, fast) collects the
manifest and QImage copies of the layers (shared copy-on-write, so free; later edits get
their own pixels) and a snapshot of the current branch for the preview; the returned
`SaveJob.run()` (any thread) encodes the PNGs, writes the zip under a temporary name
(`.<name>.saving`) next to the target and renames it over the target, so a crash or full
disk mid-save never breaks the old file; `finish_save(job)` (UI thread) marks the
project saved. It only marks what is really in the file: a branch whose undo stack moved
during the save stays unsaved (and `resetClean()` forgets its old clean point), and the
branch structure counts as saved only if `_structure_version` didn't change (the
`_structure_dirty` flag is a property over that counter). `save()` does all three in a
row. `MainWindow._save_to` runs `run()` on its own `save_lane`, so a save never waits
behind a filter; `project.saves_running` counts running saves, and closing a tab first
waits for them (`_wait_for_saves`, which runs the event loop without user input). With
`wait=True` (Save in the "Save changes?" box) `_save_to` returns only when the file is
written. PNG encoding/decoding is the slow part,
so it runs on up to 8 threads (`_pool()`): Qt's encoder lets go of the GIL, Qt's
*decoder* doesn't, so `_png_image` decodes with `cv2.imdecode` (same pixels; falls back to
Qt for anything that isn't 8-bit RGBA). Layers are written with PNG quality 80 (zlib's
fastest level: ~3× faster than Qt's default, files ~20 % bigger). A 6000×4000 project
with 11 layers: save 35 s → 2.6 s, load 4.4 s → 1.1 s. `load()` also reads version 1 files (no
`"branches"`: one image, which becomes the branch "main") and version 2 files (no
`canvas_color`, `x`, `y`: transparent canvas, layers at 0, 0). Before version 3 the bottom
layer was a pixel layer named "canvas"; loading renames it "background" so it isn't
confused with the canvas row. `canvas_color` is `"#AARRGGBB"` or `null`. Version 4 only
adds the optional `"history"` per branch; versions 1–3 have none and open with an empty
history. Version 5 adds `"text"` to text layers (`TextData.to_dict()` through
`history_io.encode`, so the outline is a `$qt` QPainterPath); the saved history's base
state writes layers the same way (`history_io.layer_entry` / `layer_from_entry`). The
layer's pixels are still saved, so an older version opens a text layer as a normal one.
`Project.from_image()` opens a regular image as a transparent canvas of the image's size
with the image as one layer (named after the file). Export (File → Export) flattens with `composite()` and
adds a white background for formats without transparency (JPEG, BMP).

### Autosave and crash recovery (`recovery.py`)

Projects with unsaved changes are copied now and then into a **recovery folder** in the
app's data folder (`QStandardPaths.AppLocalDataLocation`/recovery; on Linux
`~/.local/share/Vikonad/Magical Pillow/recovery`), never next to the user's files.

- Each running app has its own **session folder** (`<date>-<time>-<pid>`) with a
  `QLockFile` named `lock`, held while the app runs. A folder whose lock can be taken
  belongs to an app that is gone (crashed or killed). The locks use `setStaleLockTime(0)`:
  Qt's default counts any lock older than 30 s as stale, which would let a second app
  take over a running app's folder. With 0, a lock is stale only if its process is gone.
- In the folder, each project has `pN.mpillow` (a normal project file, written by
  `prepare_save` + `SaveJob.run` on the save lane, so autosave doesn't block the window)
  and `pN.json` (name, original file, time). The .json is written last, by rename: a copy
  only counts once its description exists.
- **When**: `MainWindow._autosave_tick` runs every `AUTOSAVE_CHECK_MS` (30 s). A project
  is copied if it changed since its last copy (`Project.edit_count`, which counts every
  undo-stack move in any branch and every branch change) and either the Preferences'
  minutes (default 3, `AUTOSAVE_SECONDS`) passed or its number of edits (default 25,
  `AUTOSAVE_EDITS`) were made. Autosave can be turned off in Preferences
  (`apply_preferences` stops the timer; copies already written stay until saved/closed). Not while a stroke is half drawn
  (`CanvasView.stroking`) or a save of that project runs. Autosave never changes the
  project's path, name or unsaved state.
- **Copies are deleted** when the project is saved (and clean), undone back to its saved
  state (next tick), or closed; the whole session folder when the app quits normally
  (`aboutToQuit` → `Session.close`).
- **After a crash**, `recovery.Orphans` finds the other folders it can lock (and keeps
  them locked while the user decides, so a second app starting meanwhile doesn't offer
  them too). Folders without copies are deleted silently. `dialogs.RecoveryDialog` lists
  the copies with check boxes: **Restore** (the checked ones; unchecked ones are kept),
  **Delete All** (asks first) or **Later** (keep everything, ask next time).
  `MainWindow.restore` loads each copy, gives it back its name and original path, marks
  it unsaved (`_structure_dirty`), and moves the copy into this app's own folder, so it
  stays safe until the user saves. The copy keeps the undo history (unless "Keep the
  undo history in autosaved copies" is off), so the user can undo as before the crash.
- Test scripts don't call `start_autosave`, so they never write to the real folder;
  `recovery.ROOT` points it somewhere else.

### Crash log (`crashlog.py`)

`crashlog.install(app)` routes unexpected errors to a log file and an error dialog:

- `sys.excepthook`: errors on the UI thread. PySide6 calls it for exceptions in slots
  and timers and then keeps running, so the app stays open.
- `threading.excepthook`: errors in other threads (the lanes catch their own).
- `MainWindow._safe` (around every action) uses `crashlog.handle` too, with the action's
  name as "where".
- `faulthandler` writes the Python stack of every thread to `logs/fatal-<pid>.log` when the
  app dies hard (segfault). A normal quit deletes the empty file; the next start deletes
  empty ones of apps that are gone and keeps the ones with a stack dump.

A report has the time, where, the error, OS, Python, PySide6/Qt, Pillow, numpy, OpenCV
versions and the traceback. It is written to `logs/error-<time>-<pid>.log` (only the
newest `MAX_LOGS` = 30 are kept) and shown in `ErrorDialog` ("Copy error report", "Open
log folder", Close), always on the UI thread (`_Bridge`, a queued signal). Only one
dialog at a time: more errors meanwhile are logged and counted in the open dialog.
Nothing is sent anywhere.

### Files changed by other programs

Each project remembers `disk_stamp` = (modification time, size) of its file from when we
last read or wrote it (`project.file_stamp`; `SaveJob.run` records it right after its own
rename, and Export updates it when it writes over the image a project came from). A
`QFileSystemWatcher` on the open files (re-armed by `_watch_files` after every change,
since rename-replaced files are new files) starts `_check_disk`, which runs only while the
window is active (and again whenever it becomes active), so nothing pops up while the
user works in the other program:

- changed: "Load from disk" (`_reload`: a fresh copy in the same tab position) or "Keep
  this version" (marks the project unsaved);
- deleted or moved: a notice, and the project is marked unsaved.

Each state of the file is asked about once (`disk_answered`; a deleted file uses the
marker `"deleted"`, since its stamp is None). Projects with a save running are skipped:
their own save sets the stamp when it is done. As a second line of defence,
`_may_overwrite` asks before Save writes over a file that changed since we last saw it
(for when no notification came, e.g. some network folders).

---

## 11. Memory management (read this before adding signals!)

Python frees an object when nothing references it, and its garbage collector can break
reference *cycles* — **but only cycles it can see**. References held inside Qt's C++ side
(signal connections, Qt parent/child ownership, `QUndoStack` owning commands) are
invisible to it. A closed project that's still referenced somewhere keeps **all of its
layers and undo history** in memory, which is hundreds of MB for a 4K image.

Rules this codebase follows:

1. **Don't connect lambdas/closures that capture a canvas or document to a long-lived
   object's signal** (`ToolState`, `MainWindow`, panels). The connection keeps the lambda
   alive, the lambda keeps the canvas alive, the canvas keeps the document alive. Connect
   a **bound method** instead (`tools.changed.connect(self._on_tools_changed)`) — PySide
   drops those automatically when the receiver is deleted. If a slot needs to know which
   canvas sent the signal, use `self.sender()` (see `MainWindow._on_canvas_zoom`).
2. **Undo actions hold a reference to their document** while the document's undo stack
   holds the actions. `Document.dispose()` breaks this by clearing the stack.
3. When something holds a document, it must let go on `document_changed` — see how
   `LayersPanel.set_document` / `AnalysisPanel.set_document` disconnect from the old one.
4. `close_tab` (and deleting a branch) → `canvas.dispose()` + `doc.dispose()` + `deleteLater()`, then
   `release_memory()` (through `MainWindow._release_memory_soon()`, which waits until no
   filter job and no checkpoint compression is running: a job frees its big buffers when
   it ends, and a trim before that keeps them) runs `gc.collect()` and glibc's `malloc_trim(0)` so the freed pages
   actually go back to the OS (otherwise the process keeps them for reuse and the system
   monitor still shows them).

Note that some memory is used **once** and then kept (the KDE file dialog, image format plugins,
fonts loaded by the font dropdown, Pillow/numpy being imported on the first filter, window
buffers). That's a one-time cost of ~tens of MB, not a leak. A leak keeps growing with
every open/close cycle.

---

## 12. Recipes: how to add things

**A new filter or effect** — write a function in `imageops.py` (an effect: in `effects.py`, registered in `EFFECTS` / `EFFECT_GROUPS`) taking a Pillow image
(plus keyword parameters) and returning a Pillow RGBA image, then register it:

```python
def tint(pim, color="#ff8000", amount=30):
    c = _rgb01(color)
    return _rgb_float(lambda a: a + (c - a) * amount / 100)(pim)   # float RGB 0..1, alpha kept

FILTERS["Tint"] = (tint, [("color", "Color", "color", "#ff8000"),
                          ("amount", "Amount %", 0, 100, 30, 1)])
```
and add `"Tint"` to one of the lists in `FILTER_GROUPS`. It now appears in the Filters
menu and panel, with its settings, Reset, preview, undo and selection support, and runs in
the background. Check that it is fast on a big image and doesn't stall the UI (see
"Background work"); if it does, add it to `jobs.PROCESS_OPS`.

**A new menu command** — in `MainWindow._build_actions()`:
```python
A("sharpen_more", "Sharpen &More", lambda: self.run_pil_op(imageops.sharpen, "Sharpen", {}), "Ctrl+Shift+H")
```
then add `"sharpen_more"` to a list in `_build_menus()`. For other pixel changes, add a
factory to `ops.py` (`@pixel_op("my_op")`, returning `(fn, inverse_or_None)`) and call
`self.doc.apply_op("my_op", {…plain values…}, "…")`. If it changes the layer list or every
layer, add a `do`/`undo` pair to `STRUCT_OPS` and a `Document` method that calls
`self._struct("my_op", "…", **params)` (see `merge_down`). Either way the step can be
saved with the history.

**A new tool** — add it to `TOOLS` in `tools.py` (button + shortcut appear automatically),
then handle it in `CanvasView.mousePressEvent` (and Move/Release if it drags). If it draws a
shape that grows with the mouse, add it to `STROKE_TOOLS` and give `strokes.stroke_shape` /
`strokes.draw_shape` a case for it — you then get live preview, selection clipping and undo for
free.

**A new left-dock panel** — subclass `_Panel` in `tool_panels.py`, add it to
`MainWindow.PANEL_FACTORIES`, and (optionally) a category button in `_build_docks()`. If it
needs the current document, connect to `win.document_changed` and read `win.doc`.

---

## 13. Qt concepts used, in one paragraph each

- **Signals & slots** — `Signal()` class attributes are events; `sig.connect(fn)` subscribes,
  `sig.emit(...)` fires. Used everywhere to keep the model and views decoupled.
- **QAction** — one command with a text, shortcut and enabled state that can be placed in
  menus and triggered from buttons.
- **QDockWidget** — the movable side/bottom areas around the central widget.
- **QPainter** — draws on widgets (`paintEvent`) *and* on `QImage`s (that's how strokes and
  text are put into layers). `setCompositionMode` controls how new pixels combine with
  existing ones (normal, erase, replace).
- **QUndoStack / QUndoCommand / QUndoGroup / QUndoView** — Qt's built-in undo framework; we
  only implement `redo()`/`undo()` per command.
- **QSignalBlocker** — temporarily stops a widget from emitting signals while code updates it.
- **QTimer (single-shot)** — used for *debouncing*: restart the timer on every change and do
  the expensive work only once things calm down (layer thumbnails, histogram, color preview).
- **deleteLater()** — deletes a Qt object safely once control returns to the event loop.
