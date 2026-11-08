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
                                       imageops.py (Pillow + numpy) ──────┘
```

- **`Document`** is the *model*: the image size, a list of layers (each a `QImage`),
  the active layer, the selection and an undo stack. It knows nothing about widgets.
  When it changes, it emits Qt **signals** (`changed`, `layers_changed`, …).
- **`CanvasView`** is the *view + controller* for one document: it paints the layers and
  turns mouse input into edits on the document.
- **`ToolState`** is a single shared object holding "what tool is selected and with what
  settings" (pen color, width, font, …). All canvases and panels read it.
- **`MainWindow`** owns everything, creates the menus/actions, and keeps track of which
  document is *current* (the visible tab). When the current document changes it emits
  `document_changed(doc)` so panels can re-attach to the new document.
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
├── main_window.py          MainWindow: menus, actions, docks, tabs, file/edit/image ops
├── document.py             Document, Layer, undo commands, .mpillow save/load
├── canvas.py               CanvasView: rendering, zoom/pan, all mouse tools
├── tools.py                ToolState + the tool list + pen style tables
├── imageops.py             QImage <-> Pillow conversion, filters, effects, flood fill
├── dialogs.py              New Project dialog (+ presets), Resize/Canvas Size dialog
├── widgets.py              ColorButton, ParamForm (auto-built spin boxes)
└── panels/
    ├── tool_panels.py      left dock panels: Drawing, Filters, Effects, Colors,
    │                       Transformations, Analysis (cursor info), Utility, placeholders
    ├── text_panel.py       bottom "Text" panel
    ├── layers_panel.py     right "Layers" tab
    └── info_panels.py      right "Analysis" (histogram) and "Utility" (palette) tabs
```

Dependency direction (arrows = "imports"):

```
app ─► main_window ─► canvas ─► document ─► imageops
                  ├─► dialogs        ▲
                  ├─► panels/* ──────┘ (panels import imageops/tools/widgets, never main_window)
                  └─► tools
```

Panels receive the `MainWindow` instance as a constructor argument (`win`) instead of
importing it — that avoids circular imports.

---

## 3. The document model (`document.py`)

### Layer

```python
@dataclass
class Layer:
    name: str
    image: QImage       # always Format_ARGB32_Premultiplied, same size as the document
    visible: bool = True
    opacity: float = 1.0
```

`layers[0]` is the **bottom** layer (normally called `"canvas"`); the last one is on top.
The Layers panel shows them reversed (top layer at the top of the list).

All layer images use **`ARGB32_Premultiplied`** (`imageops.WORK_FORMAT`) because that's
the fastest format for `QPainter` to draw with. Anything coming in (opened files,
Pillow results, clipboard) is converted to it.

### QImage is copy-on-write — this matters a lot

`QImage(other)` does **not** copy pixels; both objects share the same buffer until one of
them is modified (painted on), at which point that one silently gets its own copy
("detaches"). `image.copy()` / `image.copy(rect)` forces a real copy.

The code relies on this everywhere:

- `Layer.clone()` and `Document.snapshot()` are cheap — they only bump reference counts.
- An edit does `after = QImage(before)` and paints on `after`; `before` keeps the old
  pixels for undo, for free.

### Signals

| Signal | Emitted when | Who listens |
|---|---|---|
| `changed(QRect)` | pixels changed (`QRect()` = "everything") | canvas (repaint that area), Analysis tab |
| `layers_changed()` | layer list/props/active layer changed | Layers panel (rebuild, debounced), Analysis |
| `size_changed()` | width/height changed (crop, rotate, resize) | canvas (refit), status bar |
| `selection_changed()` | selection rectangle changed | canvas (marching ants), Analysis panel |
| `meta_changed()` | name/path/"unsaved" state changed | tab title, window title (via the canvas) |

### Important methods

- **`work_rect()`** — the selection if there is one, otherwise the whole image. Every
  "apply something" operation uses this, which is why filters/fill/clear automatically
  respect the selection.
- **`apply_to_layer(fn, text, index=None, rect=None)`** — the workhorse for pixel edits.
  It copies `rect` out of the layer, calls `fn(region) -> QImage`, pastes the result back,
  and pushes an undo step. Filters, effects, text, fill, clear, flip-layer all use it.
- **`structural(text)`** — a context manager for changes to the layer list or image size:

  ```python
  with doc.structural("Merge down"):
      ...mutate doc.layers / doc.width / doc.active freely...
  ```
  It snapshots the whole document before and after and pushes one undo step.
  `add_layer`, `delete_layer`, `duplicate_layer`, `move_layer`, `merge_down`, `flatten`,
  `transform_all` (rotate/flip/resize/crop/canvas size) are all built on it.
- **`set_layer_props(index, name=…, visible=…, opacity=…)`** — undoable property changes.
- **`composite(background=None, rect=None)`** — flattens visible layers into one image
  (used for export, copy merged, the color picker and the histogram).
- **`set_preview(index, image)`** — temporarily *displays* a different image for one layer
  without changing it. The Colors panel uses this for live preview; `apply_to_layer` and
  undo clear it.
- **`dispose()`** — called when a project tab closes, see [section 11](#11-memory-management-read-this-before-adding-signals).

---

## 4. Undo / redo

Every document has a `QUndoStack` (limit: 100 steps). The main window puts all stacks in
a `QUndoGroup`, so **Edit → Undo** and the **History** tab automatically follow the active
tab (`undo_group.setActiveStack(...)`).

There are three command types, all in `document.py`:

| Command | Used for | What it stores |
|---|---|---|
| `PixelsCommand` | strokes, filters, fill, text, clear… | layer **index** + rect + the before/after pixels *of that rect only* |
| `SnapshotCommand` | anything structural (add/delete/move layers, rotate, crop…) | two full `DocState` snapshots (cheap thanks to copy-on-write) |
| `LayerPropsCommand` | rename, visibility, opacity | old/new property values; consecutive opacity changes **merge** into one step (`id()` + `mergeWith()`) |

Notes:

- Qt calls `redo()` immediately when a command is pushed. Our commands are written so that
  re-applying the "after" state is harmless, so the code applies the edit first and then
  pushes the command.
- `PixelsCommand` refers to layers **by index**, not by object, because `SnapshotCommand`
  replaces layer objects on undo. Since undo always happens in order, the index is
  always valid at the time the command runs.
- "Unsaved changes" is just `not undo_stack.isClean()`; saving calls `setClean()`.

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

1. Fill the background, then a checkerboard where the image is (shows transparency).
2. Work out which part of the image is actually exposed (`src`) and draw only that part
   of each visible layer, with the layer's opacity. Smooth scaling is used only when
   zoomed out; zoomed in stays pixel-sharp.
3. Pixel grid at ≥ 800 % (toggle in Utility panel).
4. Text-tool preview (semi-transparent text following the mouse).
5. Selection "marching ants" (animated by a 150 ms timer) and the round brush cursor.

### Mouse → tools

`mousePressEvent` dispatches on `tools.tool`:

| Tool | What happens |
|---|---|
| brush, eraser, line, rect, ellipse | starts a **stroke** (below) |
| select | remembers the start point; release sets `doc.selection` (a click deselects) |
| picker | reads the composite pixel → `tools.color` |
| fill | `imageops.flood_fill` on the layer region via `doc.apply_to_layer` |
| text | stamps `tools.text` at the click via `doc.apply_to_layer` |
| pan (or Space / middle button) | drags `offset` |

### How a stroke works

This is the most "clever" part of the code, so here it is step by step:

1. **Press** (`_begin_stroke`): keep `before = layer.image`, make `working = before.copy()`,
   and put `working` into the layer. Store the point list in a `_Stroke`.
2. **Move** (`_render_stroke`): append the point, then
   - rebuild the *whole* shape (a smoothed `QPainterPath` through all points for the brush,
     or a line/rect/ellipse from first to last point),
   - compute its bounding box (`bounds`),
   - **restore** `working` from `before` inside `bounds ∪ previous bounds`,
   - draw the shape again, clipped to that area and to the selection.

   Redrawing the whole stroke each time (instead of adding little segments) is what makes
   dash patterns continuous and semi-transparent strokes not darken where segments overlap.
   Restoring only the dirty rectangle keeps it fast on big images.
3. **Release** (`_end_stroke`): push one `PixelsCommand` covering the union of all dirty
   rectangles (`total_bounds`).
4. **Esc** during a stroke puts `before` back (`cancel_stroke`).

The eraser is the same thing drawn with `CompositionMode_DestinationOut` (paints
transparency instead of color).

### Signals the canvas emits

`zoom_changed`, `cursor_info(point, color)` (feeds the status bar and Analysis panel),
`color_picked`, `message(str)` (status bar text) and `doc_meta_changed` (a relay of the
document's `meta_changed`, so the main window doesn't need to connect to the document
directly).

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

Panels both *write* to `ToolState` (user edits a widget) and *read* from it (`sync()` when
`changed` fires — e.g. the picker changes the color, the Drawing panel's swatch updates).
`QSignalBlocker` is used during `sync()` so updating a widget doesn't fire its own
"value changed" handler and loop back.

---

## 7. Image processing (`imageops.py`)

Qt is great at drawing; Pillow/numpy are great at pixel math. `imageops` bridges them:

```python
pil = qimage_to_pil(qimage)   # → Pillow "RGBA"
qim = pil_to_qimage(pil)      # → QImage ARGB32_Premultiplied
```

Helpers that keep the alpha channel correct:

- `_rgb_only(fn)` — runs `fn` on the RGB part only and puts the original alpha back
  (grayscale, invert, sepia, posterize…).
- `_spatial(filter)` — runs blur-like filters in Pillow's **premultiplied** mode `"RGBa"`,
  so transparent pixels don't bleed dark fringes into edges.

Every operation is registered in one of two dicts:

```python
FILTERS = { "Gaussian Blur": (gaussian_blur, [("radius", "Radius", 0.5, 50, 3, 0.5)]), ... }
EFFECTS = { "Pixelate":      (pixelate,      [("block",  "Block size", 2, 128, 8, 1)]), ... }
#           menu/button name   function       parameters: (kwarg, label, min, max, default, step)
```

The Filters menu, the Filters/Effects panels and their parameter spin boxes are all
generated from these dicts. They're applied via `MainWindow.run_pil_op(fn, name, params)`,
which wraps the function with the QImage↔Pillow conversion and calls
`doc.apply_to_layer` (so: undoable, selection-aware, and with a wait cursor).

`flood_fill` is a numpy scanline fill (contiguous region, per-channel tolerance), used by
the Fill tool.

---

## 8. The main window (`main_window.py`)

### Layout

```
┌ menu bar ─────────────────────────────────────────────────────────────────┐
├ left dock ──────┬ central: QStackedWidget ─────────────┬ right dock ───────┤
│ [Tools][AI]     │  page 0: "No project is open"        │ [Layers][History] │
│ category buttons│  page 1: QTabWidget of CanvasViews   │ [Analysis][Utility│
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

`self.doc` / `self.canvas` always point to the visible tab (or `None`).
`_on_tab_changed` updates them, switches the undo group, enables/disables actions and
emits **`document_changed(doc)`** — panels connect to that to re-attach.

### Opening/closing projects

- `add_document(doc)` creates the `CanvasView`, connects its signals to **bound methods**
  of the window, registers the undo stack and adds the tab.
- `close_tab(i)` asks to save if dirty, then tears everything down:
  `canvas.dispose()`, `doc.dispose()`, `deleteLater()` both, and a moment later
  `release_memory()`. See next-but-one section for why.

---

## 9. Panels

All panels get `win` (the `MainWindow`) in their constructor.

**Left dock** (`panels/tool_panels.py`): the category buttons call
`win.open_panel(name)`, which creates the panel the first time (using
`PANEL_FACTORIES`) and adds it as a closable tab. "Text" instead focuses the bottom dock
and selects the Text tool.

| Panel | Notes |
|---|---|
| `DrawingPanel` | tool buttons + pen/shape/fill settings; two-way synced with `ToolState` |
| `FiltersPanel` / `EffectsPanel` | generated from `imageops.FILTERS` / `EFFECTS` (`_OpListPanel`) |
| `ColorsPanel` | sliders → debounced (80 ms) live preview via `doc.set_preview`; Apply commits; hiding the panel cancels the preview |
| `TransformPanel`, `UtilityPanel` | just buttons wired to existing `QAction`s (`_action_button`) |
| `CursorInfoPanel` | pixel position/color under the mouse, image & selection size |
| `PlaceholderPanel` | Animations and AI (not implemented yet) |

`_Panel` is the shared base: a scroll area with the big bold title.

**Bottom dock**: `TextPanel` — font, size, B/I/U, color, background color (right-click
clears it) and the text itself; all stored in `ToolState`.

**Right dock**:

- `LayersPanel` — rebuilt from scratch (debounced 120 ms) whenever `layers_changed` fires;
  list rows are reversed relative to `doc.layers`. Rows are drawn by `LayerDelegate`
  (eye icon · thumbnail · name; hidden layers are dimmed). Clicks on the eye are caught by
  an event filter on the list's viewport (so they toggle visibility without selecting the
  row); double-click on the name renames. Both go through `doc.set_layer_props`, so they're
  undoable.
- History — a stock `QUndoView` attached to the undo group (no custom code).
- `AnalysisPanel` — histogram + stats, recomputed (debounced 300 ms) only while visible;
  big images are downscaled to ~1 MP first so it stays fast.
- `UtilityTab` — color palette (left-click = pen color, right-click = shape fill color) and
  recent colors.

---

## 10. Startup, dialogs and the project file format

**Startup** (`app.py → main()`): create the `QApplication` and icon. With file arguments, open
them straight into a `MainWindow`; otherwise show the `WelcomeWindow`. The welcome window
calls back into `main()`'s `open_editor`, which lazily creates the main window, runs the
New/Open dialog, and only closes the welcome window if a project actually got opened.

**New Project dialog** (`dialogs.py`): three `CATEGORIES` (Display / Printing /
Photography). Each defines its first combo (aspect ratio or paper size) and the function
`resolutions(category, option, portrait)` produces the second combo's entries.
Editing the width/height spin boxes switches the resolution combo to "Custom".
`AspectPreview` draws the light-blue preview box.

**`.mpillow` file** = a normal **zip** file you can open with any archive tool:

```
manifest.json        {"format": "magical-pillow", "version": 1, "name", "width", "height",
                      "active", "layers": [{"name", "visible", "opacity", "file"}, …]}
layers/000.png       bottom layer (full size, with alpha)
layers/001.png       …
preview.png          256-px thumbnail of the flattened image
```

`Document.save()` / `Document.load()` handle it. `Document.from_image()` opens a regular
image as a one-layer project. Export (File → Export) flattens with `composite()` and
adds a white background for formats without transparency (JPEG, BMP).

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
2. **Undo commands hold a reference to their document** while the document's undo stack
   holds the commands. `Document.dispose()` breaks this by clearing the stack.
3. When something holds a document, it must let go on `document_changed` — see how
   `LayersPanel.set_document` / `AnalysisPanel.set_document` disconnect from the old one.
4. `close_tab` → `canvas.dispose()` + `doc.dispose()` + `deleteLater()`, then
   `release_memory()` runs `gc.collect()` and glibc's `malloc_trim(0)` so the freed pages
   actually go back to the OS (otherwise the process keeps them for reuse and the system
   monitor still shows them).

Note that some memory is used **once** and then kept (the KDE file dialog, image format plugins,
fonts loaded by the font dropdown, Pillow/numpy being imported on the first filter, window
buffers). That's a one-time cost of ~tens of MB, not a leak. A leak keeps growing with
every open/close cycle.

---

## 12. Recipes: how to add things

**A new filter or effect** — write a function in `imageops.py` taking a Pillow image
(plus keyword parameters) and returning a Pillow RGBA image, then register it:

```python
def threshold(pim, level=128):
    return _rgb_only(lambda im: im.convert("L").point(lambda v: 255 if v > level else 0).convert("RGB"))(pim)

FILTERS["Threshold"] = (threshold, [("level", "Level", 0, 255, 128, 1)])
```
It now appears in the Filters menu and panel, with a spin box, undo and selection support.

**A new menu command** — in `MainWindow._build_actions()`:
```python
A("sharpen_more", "Sharpen &More", lambda: self.run_pil_op(imageops.sharpen, "Sharpen", {}), "Ctrl+Shift+H")
```
then add `"sharpen_more"` to a list in `_build_menus()`. Use `with self.doc.structural("…")`
if it changes layers or the image size, or `self.doc.apply_to_layer(fn, "…")` for pixels.

**A new tool** — add it to `TOOLS` in `tools.py` (button + shortcut appear automatically),
then handle it in `CanvasView.mousePressEvent` (and Move/Release if it drags). If it draws a
shape that grows with the mouse, add it to `STROKE_TOOLS` and give `_stroke_shape` /
`_render_stroke` a case for it — you then get live preview, selection clipping and undo for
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
