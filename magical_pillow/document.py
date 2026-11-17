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
seconds, and their total size is capped by checkpoint_budget().
See docs/ARCHITECTURE.md, "Undo / redo".
"""
from __future__ import annotations

import os
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace

from PySide6.QtCore import QObject, QPoint, QPointF, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QTransform, QUndoCommand, QUndoStack

import numpy as np

from .imageops import WORK_FORMAT
from .strokes import STROKE_NAMES, StrokeStyle, draw_shape, shape_bounds, stroke_shape

CHECKPOINT_COST = 0.25                     # max seconds of replay before a new checkpoint is taken
CHECKPOINT_EVERY = 64                      # ... or after this many steps
# How many bytes of pixel data one document's checkpoints may hold: see checkpoint_budget().
CHECKPOINT_BUDGET = None                   # fixed number of bytes, or None = automatic (below)
CHECKPOINT_BUDGET_MIN = 256 * 1024 * 1024  # automatic: at least this much,
CHECKPOINT_BUDGET_LAYERS = 12              # ... room for this many canvas-size layers,
CHECKPOINT_BUDGET_RAM = 1 / 8              # ... but never more than this part of the RAM
MAX_LAYER_PIXELS = 64_000_000              # Resize Image cuts a bigger layer to the canvas (see scale)

def physical_memory() -> int:
    """Bytes of RAM in the computer, or 8 GB if the system won't say."""
    try:
        if hasattr(os, "sysconf") and "SC_PHYS_PAGES" in os.sysconf_names:   # Linux, macOS
            return os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
        import ctypes   # Windows

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

        st = MEMORYSTATUSEX()
        st.dwLength = ctypes.sizeof(st)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(st)):
            return int(st.ullTotalPhys)
    except Exception:
        pass
    return 8 * 1024 ** 3


def checkpoint_budget(width: int, height: int) -> int:
    """How many bytes a document's checkpoints may hold.

    A fixed 256 MB was only ~3 checkpoints of a 6000×4000 photo layer, so undoing far
    back ran slow filters again (seconds per step). The budget now grows with the image:
    room for CHECKPOINT_BUDGET_LAYERS layers of canvas size (compressed checkpoint
    layers count with their compressed size, so usually more fit), at least
    CHECKPOINT_BUDGET_MIN, and at most CHECKPOINT_BUDGET_RAM of the computer's memory.
    The memory is only used if the history really holds that many changed layers.
    A fixed CHECKPOINT_BUDGET (e.g. from a future Preferences dialog) wins.
    """
    if CHECKPOINT_BUDGET is not None:
        return CHECKPOINT_BUDGET
    want = CHECKPOINT_BUDGET_LAYERS * width * height * 4
    cap = int(physical_memory() * CHECKPOINT_BUDGET_RAM)
    return max(CHECKPOINT_BUDGET_MIN, min(want, cap))


# Compressing checkpoint layers (see Document._compact) runs here, not on the UI thread:
# zlib takes ~0.6 s for a 6000×4000 layer, and it lets go of Python's lock while it works.
_pack_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pack")
_pack_jobs = 0                     # jobs submitted and not finished (changed under _pack_lock)
_pack_lock = threading.Lock()


def packing() -> bool:
    """True while checkpoint compression is still running. MainWindow waits for it before
    giving freed memory back to the OS (a job frees its buffers when it ends)."""
    return _pack_jobs > 0


def new_image(w: int, h: int, color: QColor | None = None) -> QImage:
    img = QImage(w, h, WORK_FORMAT)
    img.fill(color if color is not None else QColor(0, 0, 0, 0))
    return img


@dataclass
class Layer:
    """A layer of pixels. It has its own size and sits at (x, y) on the canvas.

    A layer always covers at least the whole canvas (see `cover`), so every tool can work
    anywhere on the canvas. It can be bigger: pixels outside the canvas are kept but not
    shown (after shrinking the canvas, moving the layer, or pasting a big picture).
    """
    name: str
    image: QImage
    visible: bool = True
    opacity: float = 1.0
    x: int = 0
    y: int = 0

    @property
    def rect(self) -> QRect:
        """Where the layer is, in canvas coordinates."""
        return QRect(self.x, self.y, self.image.width(), self.image.height())

    def clone(self) -> "Layer":
        # QImage is implicitly shared (copy-on-write), so this is cheap.
        return replace(self, image=QImage(self.image))


def cover(layer: Layer, rect: QRect):
    """Grow `layer` (with transparent pixels) so it covers `rect` (canvas coordinates)."""
    if layer.rect.contains(rect):
        return
    big = layer.rect.united(rect)
    img = new_image(big.width(), big.height())
    p = QPainter(img)
    p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
    p.drawImage(layer.x - big.x(), layer.y - big.y(), layer.image)
    p.end()
    layer.image, layer.x, layer.y = img, big.x(), big.y()


def trim(layer: Layer, keep: QRect):
    """Cut away fully transparent pixels of `layer` outside `keep`, so a layer that was
    moved around doesn't keep growing."""
    if keep.contains(layer.rect):
        return
    img = layer.image
    a = np.frombuffer(img.constBits(), np.uint8).reshape(img.height(), img.bytesPerLine() // 4, 4)
    alpha = a[:, :img.width(), 3]      # ARGB32 in memory is B, G, R, A (little-endian)
    rows = np.flatnonzero(alpha.any(axis=1))
    content = QRect()
    if rows.size:
        cols = np.flatnonzero(alpha.any(axis=0))
        content = QRect(int(cols[0]), int(rows[0]), int(cols[-1] - cols[0] + 1), int(rows[-1] - rows[0] + 1))
        content.translate(layer.x, layer.y)
    want = keep.united(content) if not content.isEmpty() else QRect(keep)
    want = want.intersected(layer.rect)
    if want != layer.rect and not want.isEmpty():
        layer.image = img.copy(want.translated(-layer.x, -layer.y))
        layer.x, layer.y = want.x(), want.y()


@dataclass
class DocState:
    width: int
    height: int
    layers: list[Layer]
    active: int
    selection: QRect | None
    canvas_color: QColor | None = None
    # Layers whose image was compressed to save memory: index -> packed pixels (see _pack)
    packed: dict[int, tuple] = field(default_factory=dict)


def _pack(img: QImage) -> tuple:
    """Compress `img`'s pixels. Safe on a worker thread: it only reads `img`."""
    data = zlib.compress(img.constBits(), 1)   # reads the pixels in place, no extra copy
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
    meta_changed = Signal()        # clean state (saved / unsaved)
    _packed = Signal(object)       # pack thread -> UI thread: a finished _compact job

    layers = _lazy("layers")
    width = _lazy("width")
    height = _lazy("height")
    active = _lazy("active")
    selection = _lazy("selection")
    canvas_color = _lazy("canvas_color")

    def __init__(self, name: str, width: int, height: int, canvas_color: QColor | None = None,
                 layers: list[Layer] | None = None, active: int = 0):
        """`name` is the branch name (see project.py).

        The *canvas* is not a layer: it is the document's size (`width` × `height`) and a
        fill color (`canvas_color`, None = transparent) shown under all layers. Pass
        `layers` to start from existing layers instead of one empty "layer 1"."""
        super().__init__()
        # Undo/redo is lazy: undoing only records the target step in `_pending`; the state is
        # rebuilt the first time something reads the document. Jumping back 20 steps in the
        # History list therefore replays once, not 20 times.
        self._pending: int | None = None
        self._keep: tuple | None = None   # active layer / selection to keep across a rebuild
        # The state undo last left: (stack index, DocState). Redo starts from it instead of
        # replaying, so "undo, look, redo" is instant even after a slow filter.
        self._left: tuple[int, DocState] | None = None
        # The state a lazy redo started from: (stack index, DocState). Used once, by the
        # next rebuild, so a one-step redo still replays just that step.
        self._here: tuple[int, DocState] | None = None
        self._notify_queued = False
        self._compact_queued = False
        self._packing = False             # a _compact job is running on the pack thread
        self._packed.connect(self._on_packed)
        self.name = name
        self._width = width
        self._height = height
        self._canvas_color = QColor(canvas_color) if canvas_color is not None else None
        self._layers: list[Layer] = layers or [Layer("layer 1", new_image(width, height))]
        for layer in self._layers:
            cover(layer, QRect(0, 0, width, height))
        self._active = max(0, min(active, len(self._layers) - 1))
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
        self._left = self._here = None
        self.undo_stack.clear()
        self._layers = []
        self.preview = None
        self._selection = None

    @property
    def disposed(self) -> bool:
        """True after dispose() (its tab was closed or its branch deleted)."""
        return not self._layers and self._pending is None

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

    def layer_region(self, index: int, rect: QRect) -> QImage:
        """A copy of the pixels of layer `index` under `rect` (canvas coordinates)."""
        layer = self.layers[index]
        return layer.image.copy(rect.translated(-layer.x, -layer.y))

    def layer_key(self, index: int) -> tuple:
        """Changes whenever the pixels or the position of layer `index` change. Background
        work compares it before and after, to know if its result is still valid."""
        layer = self.layers[index]
        return layer.image.cacheKey(), layer.x, layer.y

    def paint(self, p: QPainter, canvas: bool = True):
        """Draw the canvas color (if `canvas`) and the visible layers with `p`, in canvas
        coordinates. Nothing is clipped: the caller clips to the canvas if needed."""
        if canvas and self.canvas_color is not None:
            p.fillRect(self.rect, self.canvas_color)
        for layer in self.layers:
            if layer.visible and layer.opacity > 0:
                p.setOpacity(layer.opacity)
                p.drawImage(layer.x, layer.y, layer.image)
        p.setOpacity(1.0)

    def composite(self, background: QColor | None = None, rect: QRect | None = None,
                  canvas: bool = True) -> QImage:
        """The visible image: the canvas color and the layers, cut to the canvas (or `rect`).
        `background` is painted under everything (e.g. white for JPEG)."""
        rect = rect or self.rect
        out = new_image(rect.width(), rect.height(), background)
        p = QPainter(out)
        p.translate(-rect.topLeft())
        self.paint(p, canvas)
        p.end()
        return out

    def fork(self, name: str) -> "Document":
        """A new, independent document that starts as a copy of this one, with an empty
        history. Cheap: the layers share pixels until one side changes them."""
        return Document(name, self.width, self.height, self.canvas_color,
                        layers=[l.clone() for l in self.layers], active=self.active)

    # ------------------------------------------------------------------ state snapshots
    def snapshot(self) -> DocState:
        return DocState(self.width, self.height, [l.clone() for l in self.layers],
                        self.active, QRect(self.selection) if self.selection else None,
                        QColor(self.canvas_color) if self.canvas_color is not None else None)

    def restore(self, st: DocState):
        """Set the document to `st` (no signals; callers notify)."""
        self._width, self._height = st.width, st.height
        self._canvas_color = QColor(st.canvas_color) if st.canvas_color is not None else None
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
        # The redo steps are thrown away (and a merge can change the step before), so the
        # state undo left may no longer be on the stack.
        self._left = self._here = None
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
        """Keep checkpoint memory under checkpoint_budget() by dropping the oldest ones
        (never the first or the newest). Dropping one makes undo slower, never wrong."""
        stack = self.undo_stack
        holders = [c for c in (stack.command(k) for k in range(stack.index())) if c.checkpoint is not None]
        holders.append(newest)
        budget = checkpoint_budget(self.width, self.height)
        while len(holders) > 2 and self._checkpoint_bytes(holders) > budget:
            holders.pop(1).checkpoint = None

    def _queue_compact(self):
        if not self._compact_queued:
            self._compact_queued = True
            QTimer.singleShot(400, self, self._compact)

    def _compact(self):
        """Compress checkpoint layers that no longer share pixels with the document.

        The compression runs on the pack thread; `_on_packed` puts the results in place.
        """
        self._compact_queued = False
        if self._pending is not None or not self._layers or self._packing:
            if self._packing:
                self._queue_compact()     # try again when the running job is done
            return
        todo = self._unpacked_checkpoint_images()
        if not todo:
            return
        self._packing = True
        items = list(todo.items())        # the worker keeps these QImages (and their pixels) alive
        packed = self._packed

        def work():                       # pack thread
            global _pack_jobs
            try:
                out = {key: _pack(img) for key, img in items}
                try:
                    packed.emit(out)      # delivered on the UI thread
                except RuntimeError:      # the document was deleted meanwhile
                    pass
            finally:
                with _pack_lock:
                    _pack_jobs -= 1

        global _pack_jobs
        with _pack_lock:
            _pack_jobs += 1
        _pack_pool.submit(work)

    def _unpacked_checkpoint_images(self) -> dict[int, QImage]:
        """cacheKey -> image, for checkpoint layers not shared with the current layers."""
        current = {l.image.cacheKey() for l in self._layers}
        todo: dict[int, QImage] = {}
        stack = self.undo_stack
        for k in range(stack.count()):
            cp = stack.command(k).checkpoint
            if cp is None:
                continue
            for layer in cp.layers:
                img = layer.image
                if not img.isNull() and img.cacheKey() not in current:
                    todo.setdefault(img.cacheKey(), img)
        return todo

    def _on_packed(self, packed: dict[int, tuple]):
        """Swap in the compressed copies made by `_compact`. Things may have changed
        while it ran (undo, new steps, a dropped checkpoint), so each layer is checked
        again: only images that are still unshared get replaced."""
        self._packing = False
        if self.disposed:
            return
        if self._pending is not None:
            self._queue_compact()         # the current layers aren't known yet; redo it later
            return
        current = {l.image.cacheKey() for l in self._layers}
        stack = self.undo_stack
        for k in range(stack.count()):
            cp = stack.command(k).checkpoint
            if cp is None:
                continue
            for i, layer in enumerate(cp.layers):
                key = layer.image.cacheKey()
                if not layer.image.isNull() and key in packed and key not in current:
                    cp.packed[i] = packed[key]
                    layer.image = QImage()
        if self._unpacked_checkpoint_images():
            self._queue_compact()         # new ones came while this job ran

    def history_memory(self) -> int:
        """Bytes of pixel data held only by the undo history (checkpoints + pasted images)."""
        stack = self.undo_stack
        total = self._checkpoint_bytes([stack.command(k) for k in range(stack.count())])
        if self._left is not None:
            current = {l.image.cacheKey() for l in self._layers}
            total += sum(l.image.sizeInBytes() for l in self._left[1].layers
                         if l.image.cacheKey() not in current)
        return total

    def _go_lazy(self, target: int, redo: bool = False):
        """Undo/redo to stack index `target` without doing the work yet."""
        if self._pending is None:
            if redo:
                self._here = (target - 1, self.snapshot())   # free: shares the layers
            else:
                # Undo, from the state right after the undone step (target + 1). Keep that
                # state for a later redo: it is free (layers share pixels) until the
                # document changes, then it costs only the layers that differ. One state
                # is kept, so this helps "undo, look, redo"; an older one is dropped.
                self._left = (target + 1, self.snapshot())
                self._here = None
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
        start = stack.command(k).checkpoint
        # Start from the kept state closest to the target: less to replay.
        for idx, state in [kept for kept in (self._left, self._here) if kept is not None]:
            if k <= idx <= target:
                k, start = idx, state
        self._here = None
        self.restore(start)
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

    def apply_result(self, fn, text: str, index: int, rect: QRect, key: tuple, result: QImage,
                     seconds: float) -> bool:
        """Record `fn` as an undo step, using `result` that was computed in the background.

        `result` is `fn(layer_region(index, rect))` as it was when the work started, and
        `key` is `layer_key(index)` from that moment. The result is only used if the layer
        still has exactly those pixels at the same place (QImage changes its `cacheKey`
        whenever pixels change); otherwise this returns False and the caller must run the
        work again on the current pixels.
        `fn` is kept for replay, so it must give the same result as the background run.
        `seconds` is how long the work took (used to place checkpoints).
        """
        if self.disposed:
            return False
        if index >= len(self.layers) or self.layer_key(index) != key:
            return False
        rect = QRect(rect).intersected(self.rect)
        if rect.isEmpty():
            return True
        action = PixelsAction(self, index, rect, fn, text, result=result)
        action.cost = seconds
        self._push(action)
        return True

    # ------------------------------------------------------------------ layer operations
    def add_layer(self, name: str | None = None, image: QImage | None = None, at: int | None = None,
                  pos: QPoint | None = None):
        """Add a layer above the active one: empty, or `image` placed at `pos` on the canvas
        (default: top left). An image bigger than the canvas is kept whole."""
        name = name or self._unique_layer_name()
        at = self.active + 1 if at is None else at
        prev, w, h = self.active, self.width, self.height
        x, y = (pos.x(), pos.y()) if pos is not None else (0, 0)

        def do(d):
            layer = Layer(name, image if image is not None else new_image(w, h), x=x, y=y)
            cover(layer, d.rect)
            d.layers.insert(at, layer)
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
            d.layers.insert(idx + 1, replace(src.clone(), name=f"{src.name} copy"))
            d.active = idx + 1

        def undo(d):
            del d.layers[idx + 1]
            d.active = idx
        self._push(FnAction(self, "Duplicate layer", do, undo))

    def move_layer(self, delta: int):
        """Move the active layer up or down in the layer list."""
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

    def offset_layer(self, index: int, dx: int, dy: int):
        """Move layer `index` by (dx, dy) pixels on the canvas (the Move tool).

        Pixels that end up outside the canvas are kept. Afterwards the layer is trimmed to
        the canvas plus its non-transparent pixels, then grown to cover the canvas again.
        """
        if not dx and not dy:
            return

        def do(d):
            layer = d.layers[index]
            layer.x += dx
            layer.y += dy
            trim(layer, d.rect)
            cover(layer, d.rect)
        self._push(FnAction(self, "Move", do))   # undone by replaying (trim/cover change pixels)

    def merge_down(self):
        idx = self.active
        if idx == 0:
            return

        def do(d):
            top = d.layers.pop(idx)
            below = d.layers[idx - 1]
            big = below.rect.united(top.rect)
            img = new_image(big.width(), big.height())
            p = QPainter(img)
            p.drawImage(below.x - big.x(), below.y - big.y(), below.image)
            p.setOpacity(top.opacity if top.visible else 0)
            p.drawImage(top.x - big.x(), top.y - big.y(), top.image)
            p.end()
            below.image, below.x, below.y = img, big.x(), big.y()
            d.active = idx - 1
        self._push(FnAction(self, "Merge down", do))

    def flatten(self):
        """Merge all layers into one, cut to the canvas. The canvas color stays the canvas's."""
        if len(self.layers) == 1:
            return

        def do(d):
            d.layers = [Layer("background", d.composite(canvas=False))]
            d.active = 0
        self._push(FnAction(self, "Flatten image", do))

    def set_layer_props(self, index: int, **props):
        layer = self.layers[index]
        changes = {k: v for k, v in props.items() if getattr(layer, k) != v}
        if changes:
            self._push(LayerPropsAction(self, index, changes))

    # ------------------------------------------------------------------ the canvas
    def set_canvas_color(self, color: QColor | None):
        """Change the canvas fill color (None = transparent)."""
        old = QColor(self.canvas_color) if self.canvas_color is not None else None
        new = QColor(color) if color is not None else None
        if old == new:
            return

        def setter(value):
            def fn(d):
                d.canvas_color = QColor(value) if value is not None else None
            return fn
        self._push(FnAction(self, "Canvas color", setter(new), setter(old)))

    def _transform_all(self, fn, text: str, new_size, inverse=None, inverse_size=None):
        """Change every layer with fn(layer, canvas_w, canvas_h) (in place: image and
        position) and set the canvas to `new_size(w, h)`. Afterwards every layer is grown to
        cover the new canvas. `inverse` (with `inverse_size`) exactly undoes it."""
        old_sel = self.selection

        def do(d):
            w, h = d.width, d.height
            for layer in d.layers:
                fn(layer, w, h)
                layer.image = layer.image.convertToFormat(WORK_FORMAT)
            d.width, d.height = new_size(w, h)
            for layer in d.layers:
                cover(layer, d.rect)
            d.selection = None

        undo = None
        if inverse is not None:
            def undo(d):
                w, h = d.width, d.height
                for layer in d.layers:
                    inverse(layer, w, h)
                    layer.image = layer.image.convertToFormat(WORK_FORMAT)
                d.width, d.height = inverse_size(w, h)
                d.selection = QRect(old_sel) if old_sel else None
        self._push(FnAction(self, text, do, undo))

    def rotate(self, deg: int):
        """Rotate the whole image by 90, -90 or 180 degrees (clockwise is positive)."""
        name = {90: "Rotate 90° CW", -90: "Rotate 90° CCW", 180: "Rotate 180°"}[deg]
        self._transform_all(_rotater(deg), name, _rotated_size(deg),
                            _rotater(-deg if deg != 180 else 180), _rotated_size(deg))

    def flip(self, horizontal: bool):
        """Mirror the whole image (all layers, around the middle of the canvas)."""
        def fn(layer, w, h):
            layer.image = layer.image.flipped(Qt.Orientation.Horizontal if horizontal else Qt.Orientation.Vertical)
            if horizontal:
                layer.x = w - layer.x - layer.image.width()
            else:
                layer.y = h - layer.y - layer.image.height()
        same = lambda w, h: (w, h)
        # Flipping twice gives back the original, so it is its own undo.
        self._transform_all(fn, "Flip horizontally" if horizontal else "Flip vertically", same, fn, same)

    def scale(self, w: int, h: int) -> list[str]:
        """Resize the image: scale the canvas and every layer (and its position) to fit.

        Hidden pixels outside the canvas are scaled too, unless that would make the layer
        bigger than MAX_LAYER_PIXELS: then the layer is first cut to the canvas. (Crop a big
        photo to a small part and enlarge it, and the hidden rest of the photo would
        otherwise take gigabytes.) Returns the names of the layers that were cut.
        """
        def fn(layer, cw, ch):
            canvas = QRect(0, 0, cw, ch)
            # Drop transparent margins outside the canvas first, so empty padding left by
            # earlier canvas changes isn't scaled up along with the picture.
            trim(layer, canvas)
            if _area(_scaled_rect(layer.rect, w / cw, h / ch)) > MAX_LAYER_PIXELS:
                layer.image = layer.image.copy(canvas.translated(-layer.x, -layer.y))
                layer.x, layer.y = 0, 0
            r = _scaled_rect(layer.rect, w / cw, h / ch)
            layer.image = layer.image.scaled(r.width(), r.height(), Qt.AspectRatioMode.IgnoreAspectRatio,
                                             Qt.TransformationMode.SmoothTransformation)
            layer.x, layer.y = r.x(), r.y()

        # Same test as fn, on the current layers, only to tell the user (trim can only
        # make a layer smaller, so this may name a layer that won't be cut; rare).
        sx, sy = w / self.width, h / self.height
        cut = [l.name for l in self.layers
               if not self.rect.contains(l.rect)
               and _area(_scaled_rect(l.rect, sx, sy)) > MAX_LAYER_PIXELS]
        self._transform_all(fn, "Resize image", lambda cw, ch: (w, h))
        return cut

    def _reframe(self, w: int, h: int, dx: int, dy: int, text: str):
        """Make the canvas w × h and move every layer by (dx, dy). Layer pixels are not
        cut: what falls outside the canvas is kept, so making it bigger again brings it back."""
        def shift(ddx, ddy):
            def fn(layer, cw, ch):
                layer.x += ddx
                layer.y += ddy
            return fn
        old_w, old_h = self.width, self.height
        # Shrinking only moves layers, so undo can move them back. Growing may add
        # transparent pixels to the layers (cover), which only replaying undoes exactly.
        exact = w <= old_w and h <= old_h
        self._transform_all(shift(dx, dy), text, lambda cw, ch: (w, h),
                            shift(-dx, -dy) if exact else None, lambda cw, ch: (old_w, old_h))

    def resize_canvas(self, w: int, h: int, anchor_x: float = 0.5, anchor_y: float = 0.5):
        """Change the canvas size; the anchor says where the old image stays
        (0, 0 = top left, 0.5, 0.5 = center)."""
        dx = round((w - self.width) * anchor_x)
        dy = round((h - self.height) * anchor_y)
        self._reframe(w, h, dx, dy, "Canvas size")

    def crop(self, rect: QRect):
        """Make the canvas the area `rect`. Pixels outside it are kept, just not shown."""
        rect = QRect(rect).intersected(self.rect)
        if rect.isEmpty():
            return
        self._reframe(rect.width(), rect.height(), -rect.x(), -rect.y(), "Crop")


def _scaled_rect(r: QRect, sx: float, sy: float) -> QRect:
    """`r` scaled by (sx, sy), with edges rounded so neighbouring layers still line up."""
    x0, y0 = round(r.x() * sx), round(r.y() * sy)
    x1, y1 = round((r.x() + r.width()) * sx), round((r.y() + r.height()) * sy)
    return QRect(x0, y0, max(1, x1 - x0), max(1, y1 - y0))


def _area(r: QRect) -> int:
    return r.width() * r.height()


def _rotated_size(deg: int):
    return (lambda w, h: (w, h)) if deg == 180 else (lambda w, h: (h, w))


def _rotater(deg: int):
    """fn(layer, canvas_w, canvas_h) that rotates a layer with the canvas by `deg`."""
    def fn(layer, w, h):
        x, y, lw, lh = layer.x, layer.y, layer.image.width(), layer.image.height()
        layer.image = layer.image.transformed(QTransform().rotate(deg))
        if deg == 90:       # clockwise: canvas pixel (px, py) goes to (h - 1 - py, px)
            layer.x, layer.y = h - y - lh, x
        elif deg == -90:    # counter-clockwise: (px, py) goes to (py, w - 1 - px)
            layer.x, layer.y = y, w - x - lw
        else:               # 180°: (px, py) goes to (w - 1 - px, h - 1 - py)
            layer.x, layer.y = w - x - lw, h - y - lh
    return fn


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
        elif doc._left is not None and doc._left[0] > self.pos:
            # Undo kept a state at or past this step. Redo lazily, so a jump of several
            # steps (the History list) lands on it instead of replaying every step.
            doc._go_lazy(self.pos + 1, redo=True)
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

    def __init__(self, doc, index: int, rect: QRect, fn, text: str, inverse=None, result: QImage | None = None):
        super().__init__(doc, text)
        self.index, self.rect, self.fn, self.inverse = index, QRect(rect), fn, inverse
        self._result = result   # computed in the background (Document.apply_result); used once

    def _run(self, fn, processed: QImage | None = None):
        # self.rect is in canvas coordinates; the layer covers the canvas (see `cover`).
        layer = self.doc.layers[self.index]
        local = self.rect.translated(-layer.x, -layer.y)
        if processed is None:
            processed = fn(layer.image.copy(local))
        img = QImage(layer.image)
        p = QPainter(img)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        p.drawImage(local.topLeft(), processed)
        p.end()
        layer.image = img

    def first_apply(self):
        # Paste the background result instead of running fn again, then drop it: the
        # history stores actions, not images, so later replays run fn.
        result, self._result = self._result, None
        self._run(self.fn, result)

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
        p.translate(-layer.x, -layer.y)   # the stroke's points are in canvas coordinates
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
