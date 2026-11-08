"""Document model: layers, selection and undo history."""
from __future__ import annotations

import json
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, QPoint, QRect, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QUndoCommand, QUndoStack

from .imageops import WORK_FORMAT

PROJECT_EXT = ".mpillow"
UNDO_LIMIT = 100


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


class Document(QObject):
    changed = Signal(QRect)        # pixels changed (image coords; null rect = everything)
    layers_changed = Signal()      # structure / properties / active layer changed
    size_changed = Signal()
    selection_changed = Signal()
    meta_changed = Signal()        # name, path, clean state

    def __init__(self, name: str, width: int, height: int, background: QColor | None = QColor("white")):
        super().__init__()
        self.name = name
        self.path: Path | None = None
        self.width = width
        self.height = height
        self.layers: list[Layer] = [Layer("canvas", new_image(width, height, background))]
        self.active = 0
        self.selection: QRect | None = None
        # Optional live-preview replacement for one layer: (index, image)
        self.preview: tuple[int, QImage] | None = None
        self.undo_stack = QUndoStack(self)
        self.undo_stack.setUndoLimit(UNDO_LIMIT)
        self.undo_stack.cleanChanged.connect(self._clean_changed)

    def _clean_changed(self, _clean: bool):
        self.meta_changed.emit()

    def dispose(self):
        """Free pixel data when the project is closed.

        Undo commands reference this document and the stack (owned by Qt) holds the
        commands — a cycle Python's GC can't see, so it has to be broken explicitly.
        """
        self.undo_stack.clear()
        self.layers = []
        self.preview = None
        self.selection = None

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
        size_changed = (st.width, st.height) != (self.width, self.height)
        self.width, self.height = st.width, st.height
        self.layers = [l.clone() for l in st.layers]
        self.active = min(st.active, len(self.layers) - 1)
        self.selection = QRect(st.selection) if st.selection else None
        self.preview = None
        if size_changed:
            self.size_changed.emit()
        self.layers_changed.emit()
        self.selection_changed.emit()
        self.changed.emit(QRect())

    def structural(self, text: str):
        """Context manager: record the whole document before/after as one undo step."""
        return _StructuralEdit(self, text)

    # ------------------------------------------------------------------ pixel edits
    def commit_pixels(self, index: int, rect: QRect, before: QImage, after_full: QImage, text: str):
        """Push an undo step for a pixel edit already applied to layer `index`.

        `before` is the full layer image before the edit, `after_full` the full one after.
        Only `rect` is stored.
        """
        rect = rect.intersected(self.rect)
        if rect.isEmpty():
            return
        self.undo_stack.push(PixelsCommand(self, index, rect, before.copy(rect), after_full.copy(rect), text))

    def apply_to_layer(self, fn, text: str, index: int | None = None, rect: QRect | None = None):
        """Run fn(QImage)->QImage on a region of a layer and record it as one undo step."""
        index = self.active if index is None else index
        rect = (rect or self.work_rect()).intersected(self.rect)
        if rect.isEmpty():
            return
        layer = self.layers[index]
        before = layer.image
        region = before.copy(rect)
        processed = fn(region)
        after = QImage(before)
        p = QPainter(after)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        p.drawImage(rect.topLeft(), processed)
        p.end()
        layer.image = after
        self.preview = None
        self.commit_pixels(index, rect, before, after, text)
        self.changed.emit(rect)
        self.layers_changed.emit()

    # ------------------------------------------------------------------ layer operations
    def add_layer(self, name: str | None = None, image: QImage | None = None, at: int | None = None):
        with self.structural("Add layer"):
            name = name or self._unique_layer_name()
            img = image if image is not None else new_image(self.width, self.height)
            at = self.active + 1 if at is None else at
            self.layers.insert(at, Layer(name, img))
            self.active = at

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
        with self.structural("Delete layer"):
            del self.layers[index]
            self.active = min(index, len(self.layers) - 1)

    def duplicate_layer(self):
        with self.structural("Duplicate layer"):
            src = self.active_layer
            dup = Layer(f"{src.name} copy", src.image.copy(), src.visible, src.opacity)
            self.layers.insert(self.active + 1, dup)
            self.active += 1

    def move_layer(self, delta: int):
        new = self.active + delta
        if not 0 <= new < len(self.layers):
            return
        with self.structural("Move layer"):
            self.layers.insert(new, self.layers.pop(self.active))
            self.active = new

    def merge_down(self):
        if self.active == 0:
            return
        with self.structural("Merge down"):
            top = self.layers.pop(self.active)
            below = self.layers[self.active - 1]
            img = QImage(below.image)
            p = QPainter(img)
            p.setOpacity(top.opacity if top.visible else 0)
            p.drawImage(0, 0, top.image)
            p.end()
            below.image = img
            self.active -= 1

    def flatten(self):
        if len(self.layers) == 1:
            return
        with self.structural("Flatten image"):
            self.layers = [Layer("canvas", self.composite())]
            self.active = 0

    def set_layer_props(self, index: int, **props):
        layer = self.layers[index]
        changes = {k: v for k, v in props.items() if getattr(layer, k) != v}
        if changes:
            self.undo_stack.push(LayerPropsCommand(self, index, changes))

    # ------------------------------------------------------------------ whole-image transforms
    def transform_all(self, fn, text: str, new_size: tuple[int, int] | None = None):
        with self.structural(text):
            for layer in self.layers:
                layer.image = fn(layer.image).convertToFormat(WORK_FORMAT)
            if new_size:
                self.width, self.height = new_size
            else:
                self.width, self.height = self.layers[0].image.width(), self.layers[0].image.height()
            self.selection = None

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
        rect = rect.intersected(self.rect)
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


# ---------------------------------------------------------------------- undo commands
class _StructuralEdit:
    def __init__(self, doc: Document, text: str):
        self.doc, self.text = doc, text

    def __enter__(self):
        self.before = self.doc.snapshot()
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is not None:
            self.doc.restore(self.before)
            return False
        self.doc.undo_stack.push(SnapshotCommand(self.doc, self.before, self.doc.snapshot(), self.text))
        return False


class SnapshotCommand(QUndoCommand):
    def __init__(self, doc, before: DocState, after: DocState, text: str):
        super().__init__(text)
        self.doc, self.before, self.after = doc, before, after

    def redo(self):
        self.doc.restore(self.after)

    def undo(self):
        self.doc.restore(self.before)


class PixelsCommand(QUndoCommand):
    def __init__(self, doc, index: int, rect: QRect, before: QImage, after: QImage, text: str):
        super().__init__(text)
        self.doc, self.index, self.rect = doc, index, QRect(rect)
        self.before, self.after = before, after

    def _put(self, region: QImage):
        layer = self.doc.layers[self.index]
        img = QImage(layer.image)
        p = QPainter(img)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        p.drawImage(self.rect.topLeft(), region)
        p.end()
        layer.image = img
        self.doc.preview = None
        self.doc.changed.emit(QRect(self.rect))
        self.doc.layers_changed.emit()

    def redo(self):
        self._put(self.after)

    def undo(self):
        self._put(self.before)


class LayerPropsCommand(QUndoCommand):
    MERGE_ID = 4242

    def __init__(self, doc, index: int, changes: dict):
        names = {"visible": "Toggle visibility", "opacity": "Layer opacity", "name": "Rename layer"}
        super().__init__(names.get(next(iter(changes)), "Layer properties"))
        self.doc, self.index = doc, index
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
        self.doc.layers_changed.emit()
        self.doc.changed.emit(QRect())

    def redo(self):
        self._set(self.new)

    def undo(self):
        self._set(self.old)


def clamp_point(p: QPoint, rect: QRect) -> QPoint:
    return QPoint(max(rect.left(), min(p.x(), rect.right())), max(rect.top(), min(p.y(), rect.bottom())))
