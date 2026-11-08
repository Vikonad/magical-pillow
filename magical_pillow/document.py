"""Document model: layers, selection and undo history.

The undo history stores *actions*, not images: each step remembers what was done (the
points of a brush stroke, which filter with which settings, "add a layer", …) and can do
it again. Undoing restores the nearest *checkpoint* before the target step and replays
the actions after it. Some actions are also exactly reversible (flip, move layer, layer
opacity, …) and are undone directly without replaying anything.

Checkpoints are copies of the document taken before a step. Taking one is free (QImage
is copy-on-write); once a layer is changed afterwards, the checkpoint's old copy of it is
compressed in the background. One checkpoint is kept before the first step; more are
added only when replaying since the last one would take longer than CHECKPOINT_COST
seconds, and their total size is capped by CHECKPOINT_BUDGET.
See docs/ARCHITECTURE.md, "Undo / redo".
"""
from __future__ import annotations

import json
import time
import zipfile
import zlib
from dataclasses import dataclass, field, replace
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QPoint, QPointF, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QUndoCommand, QUndoStack

from .imageops import WORK_FORMAT
from .strokes import STROKE_NAMES, StrokeStyle, draw_shape, shape_bounds, stroke_shape

PROJECT_EXT = ".mpillow"
CHECKPOINT_COST = 0.25                     # max seconds of replay before a new checkpoint is taken
CHECKPOINT_EVERY = 64                      # ... or after this many steps
CHECKPOINT_BUDGET = 256 * 1024 * 1024      # bytes of pixel data checkpoints may hold


def new_image(w: int, h: int, color: QColor | None = None) -> QImage:
    img = QImage(w, h, WORK_FORMAT)
    img.fill(color if color is not None else QColor(0, 0, 0, 0))
    return img


@dataclass
class Layer:
    name: str
    image: QImage
    visible: bool = True
    opacity: float = 1.0

    def clone(self) -> "Layer":
        # QImage is implicitly shared (copy-on-write), so this is cheap.
        return replace(self, image=QImage(self.image))


@dataclass
class DocState:
    width: int
    height: int
    layers: list[Layer]
    active: int
    selection: QRect | None
    # Layers whose image was compressed to save memory: index -> packed pixels (see _pack)
    packed: dict[int, tuple] = field(default_factory=dict)


def _pack(img: QImage) -> tuple:
    data = zlib.compress(bytes(img.constBits()), 1)
    return data, img.width(), img.height(), img.bytesPerLine(), img.format()


def _unpack(packed: tuple) -> QImage:
    data, w, h, bpl, fmt = packed
    raw = zlib.decompress(data)
    return QImage(raw, w, h, bpl, fmt).copy()   # copy: QImage must not keep pointing at `raw`


def _lazy(name: str):
    """A document field that first finishes any pending undo/redo (see Document._materialize)."""
    attr = "_" + name

    def get(self):
        if self._pending is not None:
            self._materialize()
        return getattr(self, attr)

    def set_(self, value):
        if self._pending is not None:
            self._materialize()
        setattr(self, attr, value)
    return property(get, set_)


class Document(QObject):
    changed = Signal(QRect)        # pixels changed (image coords; null rect = everything)
    layers_changed = Signal()      # structure / properties / active layer changed
    size_changed = Signal()
    selection_changed = Signal()
    meta_changed = Signal()        # name, path, clean state

    layers = _lazy("layers")
    width = _lazy("width")
    height = _lazy("height")
    active = _lazy("active")
    selection = _lazy("selection")

    def __init__(self, name: str, width: int, height: int, background: QColor | None = QColor("white")):
        super().__init__()
        # Undo/redo is lazy: undoing only records the target step in `_pending`; the state is
        # rebuilt the first time something reads the document. Jumping back 20 steps in the
        # History list therefore replays once, not 20 times.
        self._pending: int | None = None
        self._keep: tuple | None = None   # active layer / selection to keep across a rebuild
        self._notify_queued = False
        self._compact_queued = False
        self.name = name
        self.path: Path | None = None
        self._width = width
        self._height = height
        self._layers: list[Layer] = [Layer("canvas", new_image(width, height, background))]
        self._active = 0
        self._selection: QRect | None = None
        self._shown = ((width, height), None)   # size/selection the views last heard about
        # Optional live-preview replacement for one layer: (index, image)
        self.preview: tuple[int, QImage] | None = None
        self.undo_stack = QUndoStack(self)    # no step limit: steps hold no images
        self.undo_stack.cleanChanged.connect(self._clean_changed)

    def _clean_changed(self, _clean: bool):
        self.meta_changed.emit()

    def dispose(self):
        """Free pixel data when the project is closed.

        Undo commands reference this document and the stack (owned by Qt) holds the
        commands — a cycle Python's GC can't see, so it has to be broken explicitly.
        """
        self._pending = None
        self.undo_stack.clear()
        self._layers = []
        self.preview = None
        self._selection = None

    # ------------------------------------------------------------------ helpers
    @property
    def rect(self) -> QRect:
        return QRect(0, 0, self.width, self.height)

    @property
    def active_layer(self) -> Layer:
        return self.layers[self.active]

    @property
    def is_dirty(self) -> bool:
        return not self.undo_stack.isClean()

    def display_name(self) -> str:
        return self.name + (" *" if self.is_dirty else "")

    def work_rect(self) -> QRect:
        """Area operations apply to: the selection if any, else the whole image."""
        return self.selection if self.selection is not None else self.rect

    def set_active(self, index: int):
        index = max(0, min(index, len(self.layers) - 1))
        if index != self.active:
            self.active = index
            self.layers_changed.emit()

    def set_selection(self, rect: QRect | None):
        if rect is not None:
            rect = rect.normalized().intersected(self.rect)
            if rect.isEmpty():
                rect = None
        self.selection = rect
        self.selection_changed.emit()

    def set_preview(self, index: int | None, image: QImage | None = None):
        self.preview = None if index is None else (index, image)
        self.changed.emit(QRect())

    def layer_image_for_display(self, i: int) -> QImage:
        if self.preview is not None and self.preview[0] == i:
            return self.preview[1]
        return self.layers[i].image

    def composite(self, background: QColor | None = None, rect: QRect | None = None) -> QImage:
        rect = rect or self.rect
        out = new_image(rect.width(), rect.height(), background)
        p = QPainter(out)
        p.translate(-rect.topLeft())
        for layer in self.layers:
            if layer.visible and layer.opacity > 0:
                p.setOpacity(layer.opacity)
                p.drawImage(0, 0, layer.image)
        p.end()
        return out

    # ------------------------------------------------------------------ state snapshots
    def snapshot(self) -> DocState:
        return DocState(self.width, self.height, [l.clone() for l in self.layers],
                        self.active, QRect(self.selection) if self.selection else None)

    def restore(self, st: DocState):
        """Set the document to `st` (no signals; callers notify)."""
        self._width, self._height = st.width, st.height
        self._layers = [l.clone() for l in st.layers]
        for i, packed in st.packed.items():
            self._layers[i].image = _unpack(packed)
        self._active = min(st.active, len(self._layers) - 1)
        self._selection = QRect(st.selection) if st.selection else None
        self.preview = None

    # ------------------------------------------------------------------ history engine
    def _push(self, action: "Action"):
        self.undo_stack.push(action)

    def _prepare_push(self, action: "Action"):
        """Called just before a new action runs: decide whether it gets a checkpoint."""
        stack = self.undo_stack
        n = stack.index()            # the action will be stored at this index
        cost, steps = 0.0, 0
        for k in range(n - 1, -1, -1):
            c = stack.command(k)
            cost += c.cost
            steps += 1
            if c.checkpoint is not None:
                break
        if n == 0 or cost > CHECKPOINT_COST or steps >= CHECKPOINT_EVERY:
            action.checkpoint = action.state_before()
            self._trim_checkpoints(action)

    def _checkpoint_bytes(self, holders: list["Action"]) -> int:
        seen = {l.image.cacheKey() for l in self._layers}   # shared with the document: free
        total = 0
        for c in holders:
            imgs = []
            if c.checkpoint is not None:
                imgs = [l.image for l in c.checkpoint.layers if not l.image.isNull()]
                total += sum(len(p[0]) for p in c.checkpoint.packed.values())
            for img in imgs + c.images():
                key = img.cacheKey()
                if key not in seen:
                    seen.add(key)
                    total += img.sizeInBytes()
        return total

    def _trim_checkpoints(self, newest: "Action"):
        """Keep checkpoint memory under CHECKPOINT_BUDGET by dropping the oldest ones
        (never the first or the newest). Dropping one makes undo slower, never wrong."""
        stack = self.undo_stack
        holders = [c for c in (stack.command(k) for k in range(stack.index())) if c.checkpoint is not None]
        holders.append(newest)
        while len(holders) > 2 and self._checkpoint_bytes(holders) > CHECKPOINT_BUDGET:
            holders.pop(1).checkpoint = None

    def _queue_compact(self):
        if not self._compact_queued:
            self._compact_queued = True
            QTimer.singleShot(400, self, self._compact)

    def _compact(self):
        """Compress checkpoint layers that no longer share pixels with the document."""
        self._compact_queued = False
        if self._pending is not None or not self._layers:
            return
        current = {l.image.cacheKey() for l in self._layers}
        done: dict[int, tuple] = {}
        stack = self.undo_stack
        for k in range(stack.count()):
            cp = stack.command(k).checkpoint
            if cp is None:
                continue
            for i, layer in enumerate(cp.layers):
                img = layer.image
                if img.isNull() or img.cacheKey() in current:
                    continue
                key = img.cacheKey()
                if key not in done:
                    done[key] = _pack(img)
                cp.packed[i] = done[key]
                layer.image = QImage()

    def history_memory(self) -> int:
        """Bytes of pixel data held only by the undo history (checkpoints + pasted images)."""
        stack = self.undo_stack
        return self._checkpoint_bytes([stack.command(k) for k in range(stack.count())])

    def _go_lazy(self, target: int):
        """Undo/redo to stack index `target` without doing the work yet."""
        if self._pending is None:
            sel = QRect(self._selection) if self._selection else None
            self._keep = (self._active, sel, len(self._layers), (self._width, self._height))
        self._pending = target
        self._queue_notify()

    def _materialize(self):
        """Rebuild the state at index `_pending`: restore a checkpoint, replay the actions after it."""
        target, self._pending = self._pending, None
        stack = self.undo_stack
        k = min(target, stack.count() - 1)
        while k > 0 and stack.command(k).checkpoint is None:
            k -= 1
        self.restore(stack.command(k).checkpoint)
        for j in range(k, target):
            stack.command(j).apply()
        # Keep the user's active layer and selection unless the layers / size changed.
        active, sel, n_layers, size = self._keep
        self._keep = None
        if len(self._layers) == n_layers:
            self._active = active
        if (self._width, self._height) == size:
            self._selection = sel

    def _queue_notify(self):
        if not self._notify_queued:
            self._notify_queued = True
            QTimer.singleShot(0, self, self._notify)

    def _notify(self, rect: QRect | None = None):
        """Tell the views the document changed (after an action, undo or redo)."""
        self._notify_queued = False
        if not self._layers and self._pending is None:
            return   # disposed
        self.preview = None
        size, sel = (self.width, self.height), self.selection
        if size != self._shown[0]:
            self.size_changed.emit()
        if sel != self._shown[1]:
            self.selection_changed.emit()
        self._shown = (size, QRect(sel) if sel else None)
        self.layers_changed.emit()
        self.changed.emit(rect if rect is not None else QRect())

    # ------------------------------------------------------------------ pixel edits
    def commit_stroke(self, index: int, tool: str, points: list[QPointF], constrain: bool, style: StrokeStyle,
                      clip: QRect, before: QImage):
        """Record a stroke the canvas has already drawn on layer `index` (on top of `before`)."""
        action = StrokeAction(self, index, tool, points, constrain, style, clip, before)
        if action.rect.isEmpty():          # nothing was painted
            self.layers[index].image = before
            self.changed.emit(QRect())
            return
        self._push(action)

    def apply_to_layer(self, fn, text: str, index: int | None = None, rect: QRect | None = None, inverse=None):
        """Run fn(QImage)->QImage on a region of a layer and record it as one undo step.

        `fn` must always give the same result for the same input: it is run again when
        the history replays. `inverse`, if given, is a function that exactly undoes `fn`.
        """
        index = self.active if index is None else index
        rect = (rect or self.work_rect()).intersected(self.rect)
        if rect.isEmpty():
            return
        self._push(PixelsAction(self, index, rect, fn, text, inverse))

    # ------------------------------------------------------------------ layer operations
    def add_layer(self, name: str | None = None, image: QImage | None = None, at: int | None = None):
        name = name or self._unique_layer_name()
        at = self.active + 1 if at is None else at
        prev, w, h = self.active, self.width, self.height

        def do(d):
            d.layers.insert(at, Layer(name, image if image is not None else new_image(w, h)))
            d.active = at

        def undo(d):
            del d.layers[at]
            d.active = prev
        self._push(FnAction(self, "Add layer", do, undo, [image] if image is not None else []))

    def _unique_layer_name(self) -> str:
        names = {l.name for l in self.layers}
        n = 1
        while f"layer {n}" in names:
            n += 1
        return f"layer {n}"

    def delete_layer(self, index: int | None = None):
        if len(self.layers) <= 1:
            return
        index = self.active if index is None else index

        def do(d):
            del d.layers[index]
            d.active = min(index, len(d.layers) - 1)
        self._push(FnAction(self, "Delete layer", do))   # undone by replaying

    def duplicate_layer(self):
        idx = self.active

        def do(d):
            src = d.layers[idx]
            d.layers.insert(idx + 1, Layer(f"{src.name} copy", QImage(src.image), src.visible, src.opacity))
            d.active = idx + 1

        def undo(d):
            del d.layers[idx + 1]
            d.active = idx
        self._push(FnAction(self, "Duplicate layer", do, undo))

    def move_layer(self, delta: int):
        old = self.active
        new = old + delta
        if not 0 <= new < len(self.layers):
            return

        def do(d):
            d.layers.insert(new, d.layers.pop(old))
            d.active = new

        def undo(d):
            d.layers.insert(old, d.layers.pop(new))
            d.active = old
        self._push(FnAction(self, "Move layer", do, undo))

    def merge_down(self):
        idx = self.active
        if idx == 0:
            return

        def do(d):
            top = d.layers.pop(idx)
            below = d.layers[idx - 1]
            img = QImage(below.image)
            p = QPainter(img)
            p.setOpacity(top.opacity if top.visible else 0)
            p.drawImage(0, 0, top.image)
            p.end()
            below.image = img
            d.active = idx - 1
        self._push(FnAction(self, "Merge down", do))

    def flatten(self):
        if len(self.layers) == 1:
            return

        def do(d):
            d.layers = [Layer("canvas", d.composite())]
            d.active = 0
        self._push(FnAction(self, "Flatten image", do))

    def set_layer_props(self, index: int, **props):
        layer = self.layers[index]
        changes = {k: v for k, v in props.items() if getattr(layer, k) != v}
        if changes:
            self._push(LayerPropsAction(self, index, changes))

    # ------------------------------------------------------------------ whole-image transforms
    def transform_all(self, fn, text: str, new_size: tuple[int, int] | None = None, inverse=None):
        """Apply fn(QImage)->QImage to every layer. `inverse`, if given, exactly undoes `fn`."""
        old_size, old_sel = (self.width, self.height), self.selection

        def do(d):
            for layer in d.layers:
                layer.image = fn(layer.image).convertToFormat(WORK_FORMAT)
            d.width, d.height = new_size or (d.layers[0].image.width(), d.layers[0].image.height())
            d.selection = None

        undo = None
        if inverse is not None:
            def undo(d):
                for layer in d.layers:
                    layer.image = inverse(layer.image).convertToFormat(WORK_FORMAT)
                d.width, d.height = old_size
                d.selection = QRect(old_sel) if old_sel else None
        self._push(FnAction(self, text, do, undo))

    def resize_canvas(self, w: int, h: int, anchor_x: float = 0.5, anchor_y: float = 0.5):
        dx = round((w - self.width) * anchor_x)
        dy = round((h - self.height) * anchor_y)

        def fn(img):
            out = new_image(w, h)
            p = QPainter(out)
            p.drawImage(dx, dy, img)
            p.end()
            return out
        self.transform_all(fn, "Canvas size", (w, h))

    def crop(self, rect: QRect):
        rect = QRect(rect).intersected(self.rect)
        if rect.isEmpty():
            return
        self.transform_all(lambda img: img.copy(rect), "Crop", (rect.width(), rect.height()))

    # ------------------------------------------------------------------ persistence
    def save(self, path: Path):
        path = Path(path)
        manifest = {"format": "magical-pillow", "version": 1, "name": self.name,
                    "width": self.width, "height": self.height, "active": self.active, "layers": []}
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            for i, layer in enumerate(self.layers):
                fname = f"layers/{i:03d}.png"
                zf.writestr(fname, _png_bytes(layer.image), compress_type=zipfile.ZIP_STORED)
                manifest["layers"].append({"name": layer.name, "visible": layer.visible,
                                           "opacity": layer.opacity, "file": fname})
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))
            zf.writestr("preview.png", _png_bytes(self.composite().scaled(
                256, 256, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)), compress_type=zipfile.ZIP_STORED)
        self.path = path
        self.name = path.stem
        self.undo_stack.setClean()
        self.meta_changed.emit()

    @classmethod
    def load(cls, path: Path) -> "Document":
        path = Path(path)
        with zipfile.ZipFile(path) as zf:
            m = json.loads(zf.read("manifest.json"))
            if m.get("format") != "magical-pillow":
                raise ValueError("Not a Magical Pillow project")
            doc = cls(m.get("name", path.stem), int(m["width"]), int(m["height"]))
            layers = []
            for entry in m["layers"]:
                img = QImage.fromData(zf.read(entry["file"]), "PNG").convertToFormat(WORK_FORMAT)
                layers.append(Layer(entry["name"], img, entry.get("visible", True), entry.get("opacity", 1.0)))
        if not layers:
            raise ValueError("Project contains no layers")
        doc.layers = layers
        doc.active = min(m.get("active", 0), len(layers) - 1)
        doc.path = path
        doc.name = path.stem
        return doc

    @classmethod
    def from_image(cls, path: Path) -> "Document":
        img = QImage(str(path))
        if img.isNull():
            raise ValueError(f"Could not read image: {path}")
        doc = cls(Path(path).stem, img.width(), img.height())
        doc.layers = [Layer("canvas", img.convertToFormat(WORK_FORMAT))]
        return doc


def _png_bytes(img: QImage) -> bytes:
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    buf.close()
    return bytes(ba.data())



# ---------------------------------------------------------------------- undo actions
class Action(QUndoCommand):
    """One undo step. Stores what was done, not the resulting pixels.

    Subclasses implement `apply()` (do it again, always with the same result) and may
    implement `revert()` (exactly undo it). Without `revert()`, undo rebuilds the
    previous state from a checkpoint by replaying (see Document._materialize).
    """

    def __init__(self, doc: Document, text: str):
        super().__init__(text)
        self.doc = doc
        self.checkpoint: DocState | None = None   # state *before* this action, if kept
        self.cost = 0.0                           # seconds apply() takes (to place checkpoints)
        self.pos = -1                             # index in the undo stack
        self._pushed = False

    # -- to implement
    def apply(self):
        raise NotImplementedError

    def revert(self) -> bool:
        return False

    def first_apply(self):
        """Run the first time (on push). Default: apply()."""
        self.apply()

    def state_before(self) -> DocState:
        return self.doc.snapshot()

    def images(self) -> list[QImage]:
        """Images this action has to keep (e.g. a pasted picture)."""
        return []

    def changed_rect(self) -> QRect:
        return QRect()

    # -- QUndoCommand
    def redo(self):
        doc = self.doc
        if not self._pushed:                     # QUndoStack.push() calls redo() once
            self._pushed = True
            # Note: QUndoStack.setIndex() only updates index() after a whole jump, so actions
            # remember their own position instead of asking the stack during undo/redo.
            self.pos = doc.undo_stack.index()
            doc._prepare_push(self)
            t = time.perf_counter()
            self.first_apply()
            self.cost = max(self.cost, time.perf_counter() - t)
            doc._notify(self.changed_rect())
            doc._queue_compact()
        elif doc._pending is not None:           # still rebuilding lazily: just move the target
            doc._go_lazy(self.pos + 1)
        else:
            self.apply()
            doc._queue_notify()

    def undo(self):
        doc = self.doc
        if doc._pending is None and self.revert():
            doc._queue_notify()
        else:
            doc._go_lazy(self.pos)


class PixelsAction(Action):
    """fn(region) -> region on a rectangle of one layer (filters, fill, text, clear, …)."""

    def __init__(self, doc, index: int, rect: QRect, fn, text: str, inverse=None):
        super().__init__(doc, text)
        self.index, self.rect, self.fn, self.inverse = index, QRect(rect), fn, inverse

    def _run(self, fn):
        layer = self.doc.layers[self.index]
        processed = fn(layer.image.copy(self.rect))
        img = QImage(layer.image)
        p = QPainter(img)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        p.drawImage(self.rect.topLeft(), processed)
        p.end()
        layer.image = img

    def apply(self):
        self._run(self.fn)

    def revert(self) -> bool:
        if self.inverse is None:
            return False
        self._run(self.inverse)
        return True

    def changed_rect(self):
        return QRect(self.rect)


class StrokeAction(Action):
    """A brush / eraser / line / shape stroke: stores its points and style."""

    def __init__(self, doc, index, tool, points, constrain, style: StrokeStyle, clip: QRect, before: QImage):
        super().__init__(doc, STROKE_NAMES[tool])
        self.index, self.tool, self.constrain, self.style = index, tool, constrain, style
        self.points = [QPointF(p) for p in points]
        kind, geom = stroke_shape(tool, self.points, constrain)
        self.rect = shape_bounds(kind, geom, style).intersected(doc.rect).intersected(clip)
        self._before = before     # only needed until the checkpoint decision on push
        # Replaying is much faster than the live stroke was; estimate it.
        self.cost = 0.0005 + 2e-9 * self.rect.width() * self.rect.height()

    def state_before(self):
        st = self.doc.snapshot()
        st.layers[self.index].image = QImage(self._before)
        return st

    def first_apply(self):
        self._before = None       # the canvas already drew it

    def apply(self):
        layer = self.doc.layers[self.index]
        img = QImage(layer.image)
        p = QPainter(img)
        p.setClipRect(self.rect)
        kind, geom = stroke_shape(self.tool, self.points, self.constrain)
        draw_shape(p, kind, geom, self.style, self.tool == "eraser")
        p.end()
        layer.image = img

    def changed_rect(self):
        return QRect(self.rect)


class FnAction(Action):
    """A structural edit given as do(doc) and optional exact undo(doc) functions."""

    def __init__(self, doc, text: str, do, undo=None, keep_images: list[QImage] | None = None):
        super().__init__(doc, text)
        self._do, self._undo, self._images = do, undo, keep_images or []

    def apply(self):
        self._do(self.doc)

    def revert(self) -> bool:
        if self._undo is None:
            return False
        self._undo(self.doc)
        return True

    def images(self):
        return self._images


class LayerPropsAction(Action):
    MERGE_ID = 4242

    def __init__(self, doc, index: int, changes: dict):
        names = {"visible": "Toggle visibility", "opacity": "Layer opacity", "name": "Rename layer"}
        super().__init__(doc, names.get(next(iter(changes)), "Layer properties"))
        self.index = index
        layer = doc.layers[index]
        self.old = {k: getattr(layer, k) for k in changes}
        self.new = dict(changes)

    def id(self):
        return self.MERGE_ID if set(self.new) == {"opacity"} else -1

    def mergeWith(self, other):
        if other.index != self.index or set(other.new) != {"opacity"}:
            return False
        self.new = dict(other.new)
        return True

    def _set(self, values):
        layer = self.doc.layers[self.index]
        for k, v in values.items():
            setattr(layer, k, v)

    def apply(self):
        self._set(self.new)

    def revert(self) -> bool:
        self._set(self.old)
        return True


def clamp_point(p: QPoint, rect: QRect) -> QPoint:
    return QPoint(max(rect.left(), min(p.x(), rect.right())), max(rect.top(), min(p.y(), rect.bottom())))
