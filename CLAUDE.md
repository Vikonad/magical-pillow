# Magical Pillow

An image editor in Python with PySide6 (Qt), Pillow and numpy. `docs/ARCHITECTURE.md`
explains how the code works; read the relevant section before changing a subsystem, and
keep it up to date when you change one. `README.md` has the feature list.

## Working with the user

- **Commit only when the user says "commit".** They review every change first. Never
  commit or push on your own. When done, say what changed and that it is uncommitted.
- **Write a worklog note after every task** (feature, fix or investigation):
  `worklog/YYYY-MM-DD-<short-slug>.md` with the sections Problem, Solution, Results (if
  measured), Verification. Add a row to the index table in `worklog/README.md`, and give
  the note's path in your reply. `worklog/` is gitignored; never commit it.
- Never commit `references/` (UI reference screenshots), `image_samples/` (the user's
  own photos, for testing filters), `worklog/`, `.obsidian/` or `*.mpillow` files. All are
  in `.gitignore`.
- Before building something large, make sure you understand what the user wants it for.
  A git-style branching undo history was built and then thrown away because "branches"
  meant something else (now: project branches, see below).
- Back up claims with measurements (timings, memory) and tests, and report honestly
  what wasn't tested.

## Running and testing

```bash
python main.py [files…]          # use .venv/ (has OpenCV; system python 3.14 doesn't)
```

There is no test suite in the repo. Test with throwaway scripts in the scratchpad that
drive the real classes, run headless:

```bash
QT_QPA_PLATFORM=offscreen PYTHONPATH=. .venv/bin/python /path/to/test.py
```

- Create a `QApplication` first, then `MainWindow()`, `w.create_project(name, w, h,
  QColor("white"))`, and drive it through `w.doc`, `w.canvas` and the actions in
  `w.actions_by_name`.
- Before closing a window in a test, mark everything clean
  (`b.undo_stack.setClean()` for each branch and `w.project._structure_dirty = False`),
  otherwise the "Save changes?" dialog blocks forever.
- Patch `QInputDialog.getText` / `QMessageBox.question` for flows that ask the user.
- Set `XDG_CONFIG_HOME` to the scratchpad before touching Preferences (`QSettings`),
  so a test never changes the user's real settings.
- `processEvents()` outside an event loop doesn't run `deleteLater()`; leak tests must
  also call `QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)`.
- Theme icons (Breeze) only load on the real display, not offscreen. For screenshots of
  icons, run on the real Wayland display.
- Don't `pkill -f <pattern>` with a pattern that also matches your own shell command.

## Architecture rules that are easy to break

- **Pixels only change through `Document` methods** (or the canvas during a stroke,
  which commits through `doc.commit_stroke`). That is what makes undo work.
- **The undo history stores actions, not images** (`document.py`: `PixelsAction`,
  `StrokeAction`, `FnAction`, `LayerPropsAction`). Undo restores a checkpoint and
  *replays* actions, so every action must give **exactly the same pixels every time**:
  - copy colors, points, rects and parameter dicts when the action is created,
  - random effects take a `seed` parameter (`run_pil_op` fills it in),
  - strokes are drawn by `strokes.py`, shared by the live canvas and the replay,
  - text is converted to a `QPainterPath` once, when placed,
  - give an exact `inverse` when one exists (flips, 90° rotations), so undo is instant,
  - no closures: a step stores an operation name plus plain values (`ops.py` pixel ops via
    `doc.apply_op`, `STRUCT_OPS` in `document.py`), so the history can be saved in the
    file (`history_io.py`). Renaming an op breaks histories saved under the old name.
  The replay tests compare every state pixel for pixel, also after a save + load; keep
  them at 0 mismatches.
- **Projects and branches** (`project.py`): a tab and a `.mpillow` file hold a
  `Project`; each branch is a full, independent `Document` (own size, layers, undo
  stack). Branch operations are not undo steps. The file format is version 5 (4 added
  the optional saved undo history, 5 text layers); versions 1–4 must keep loading.
- **Text layers** (`textlayer.py`): a layer with `text` is always drawn from its
  `TextData`, never painted on. Anything that changes its pixels must call
  `dialogs.confirm_pixels()` first (asks to convert it to a pixel layer).
- **Memory** (see "Memory management" in the architecture doc):
  - never connect a lambda that captures a canvas or document to a long-lived object's
    signal (`ToolState`, `MainWindow`, panels); use bound methods and `self.sender()`,
  - panels must disconnect from the old document on `document_changed`,
  - closing a tab or deleting a branch goes through `dispose()` + `deleteLater()` +
    `release_memory()`.
  After changes that touch documents, canvases or signals, run an open/close leak
  test: memory should stay flat after the first cycle, and no `Document` objects should
  stay alive.
- **The brush preview is incremental** (`strokes.BrushTrail`): each move redraws only
  the end of the stroke, and `_end_stroke` draws it once in full so it matches replay.
- Qt pitfalls already hit here: `QRectF.united()` ignores empty rects (single points);
  `drawImage(point, img, emptyRect)` draws the *whole* image; `QUndoStack.setIndex()`
  doesn't update `index()` during the jump.

## Style

- Plain, readable code with docstrings and comments that explain *why*; the user reads
  the code and the docs to understand it.
- Keep UI text and docs in simple English.
