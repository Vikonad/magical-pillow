"""A project: one or more *branches* of the same design, saved together in one .mpillow file.

Each branch is a complete, independent `Document` (its own size, layers and undo history).
A new branch starts as a copy of the branch it was made from, then lives its own life, e.g.
an "instagram post" branch, plus "instagram reel cover" and "youtube thumbnail" branches
made from it and resized to other aspect ratios.

Branches are not part of the undo history: creating, renaming or deleting one can't be
undone with Ctrl+Z, and undo in one branch never touches another.
"""
from __future__ import annotations

import json
import os
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PySide6.QtCore import QBuffer, QByteArray, QIODevice, QObject, Qt, Signal
from PySide6.QtGui import QColor, QImage

from .document import Document, Layer
from .imageops import WORK_FORMAT

PROJECT_EXT = ".mpillow"
FORMAT_VERSION = 3
FIRST_BRANCH = "main"


class Project(QObject):
    meta_changed = Signal()                 # name, path or unsaved state changed
    branches_changed = Signal()             # a branch was added, removed or renamed
    current_changed = Signal(object)        # Document: the branch shown in the editor

    def __init__(self, name: str, first: Document):
        super().__init__()
        self.name = name
        self.path: Path | None = None
        self.branches: list[Document] = []
        self.current = 0
        self._structure_dirty = False       # branches added/removed/renamed since saving
        self._attach(first, 0)

    # ------------------------------------------------------------------ queries
    @property
    def doc(self) -> Document:
        """The current branch."""
        return self.branches[self.current]

    @property
    def is_dirty(self) -> bool:
        return self._structure_dirty or any(b.is_dirty for b in self.branches)

    def display_name(self) -> str:
        return self.name + (" *" if self.is_dirty else "")

    def unique_branch_name(self, base: str = "branch") -> str:
        names = {b.name for b in self.branches}
        if base not in names:
            return base
        n = 2
        while f"{base} {n}" in names:
            n += 1
        return f"{base} {n}"

    # ------------------------------------------------------------------ branch operations
    def _attach(self, doc: Document, at: int):
        doc.setParent(self)
        doc.meta_changed.connect(self.meta_changed)
        self.branches.insert(at, doc)

    def new_branch(self, name: str, source: int | None = None) -> Document:
        """Create a branch that starts as a copy of branch `source` (default: the current one),
        place it right after the source and make it current."""
        source = self.current if source is None else source
        doc = self.branches[source].fork(self.unique_branch_name(name.strip() or "branch"))
        self._attach(doc, source + 1)
        self._structure_dirty = True
        self.branches_changed.emit()
        self.set_current(source + 1)
        self.meta_changed.emit()
        return doc

    def rename_branch(self, index: int, name: str):
        name = name.strip()
        doc = self.branches[index]
        if not name or name == doc.name:
            return
        if name in {b.name for b in self.branches if b is not doc}:
            name = self.unique_branch_name(name)
        doc.name = name
        self._structure_dirty = True
        self.branches_changed.emit()
        self.meta_changed.emit()

    def remove_branch(self, index: int) -> Document | None:
        """Take branch `index` out of the project (never the last one). The caller disposes it."""
        if len(self.branches) <= 1:
            return None
        doc = self.branches.pop(index)
        doc.meta_changed.disconnect(self.meta_changed)
        if index < self.current or self.current >= len(self.branches):
            self.current = max(0, self.current - 1)
        self._structure_dirty = True
        self.branches_changed.emit()
        self.current_changed.emit(self.doc)
        self.meta_changed.emit()
        return doc

    def set_current(self, index: int):
        index = max(0, min(index, len(self.branches) - 1))
        if index != self.current:
            self.current = index
            self.current_changed.emit(self.doc)

    # ------------------------------------------------------------------ persistence
    def save(self, path: Path):
        """Write every branch. Layers that are still identical between branches (QImage
        shares their pixels) are stored once."""
        path = Path(path)
        manifest = {"format": "magical-pillow", "version": FORMAT_VERSION, "name": self.name,
                    "current": self.current, "branches": []}
        written: dict[int, str] = {}    # QImage.cacheKey() -> file in the zip
        to_encode: list[QImage] = []    # one per file, in file order
        for doc in self.branches:
            color = doc.canvas_color
            entry = {"name": doc.name, "width": doc.width, "height": doc.height,
                     "canvas_color": color.name(QColor.NameFormat.HexArgb) if color is not None else None,
                     "active": doc.active, "layers": []}
            for layer in doc.layers:
                key = layer.image.cacheKey()
                if key not in written:
                    written[key] = f"layers/{len(written):04d}.png"
                    to_encode.append(layer.image)
                entry["layers"].append({"name": layer.name, "visible": layer.visible,
                                        "opacity": layer.opacity, "x": layer.x, "y": layer.y,
                                        "file": written[key]})
            manifest["branches"].append(entry)
        # PNG encoding is the slow part (~1 s for a 6000×4000 layer). Qt lets go of
        # Python's lock while it encodes, so the layers are encoded on several threads at
        # once. The images are only read, and QImage copies are safe to read from threads.
        with _pool() as pool:
            pngs = list(pool.map(_png_bytes, to_encode))
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data in zip(written.values(), pngs):
                zf.writestr(name, data, compress_type=zipfile.ZIP_STORED)   # PNG is already compressed
            zf.writestr("manifest.json", json.dumps(manifest, indent=2))
            zf.writestr("preview.png", _png_bytes(self.doc.composite().scaled(
                256, 256, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)),
                compress_type=zipfile.ZIP_STORED)
        self.path = path
        self.name = path.stem
        self._structure_dirty = False
        for doc in self.branches:
            doc.undo_stack.setClean()
        self.meta_changed.emit()

    @classmethod
    def load(cls, path: Path) -> "Project":
        path = Path(path)
        with zipfile.ZipFile(path) as zf:
            m = json.loads(zf.read("manifest.json"))
            if m.get("format") != "magical-pillow":
                raise ValueError("Not a Magical Pillow project")
            if "branches" in m:
                entries = m["branches"]
            else:   # version 1: a single image, no branches
                entries = [{"name": FIRST_BRANCH, **{k: m[k] for k in ("width", "height", "layers")},
                            "active": m.get("active", 0)}]
            # A file used by several branches is loaded once. Decoding is the slow part, and
            # Qt lets go of Python's lock while it decodes, so it runs on several threads.
            files = list(dict.fromkeys(le["file"] for e in entries for le in e["layers"]))
            data = [zf.read(f) for f in files]
            with _pool() as pool:
                images = dict(zip(files, pool.map(_png_image, data)))
            docs = []
            for e in entries:
                layers = []
                for le in e["layers"]:
                    f = le["file"]
                    if images[f].isNull():
                        raise ValueError(f"Could not read {f}")
                    layers.append(Layer(le["name"], QImage(images[f]), le.get("visible", True),
                                        le.get("opacity", 1.0), int(le.get("x", 0)), int(le.get("y", 0))))
                if not layers:
                    raise ValueError(f"Branch “{e.get('name')}” contains no layers")
                if m.get("version", 1) < 3 and layers[0].name == "canvas":
                    # Before version 3 the bottom layer was a pixel layer called "canvas".
                    # Now the canvas is the frame under all layers, so give it another name.
                    layers[0].name = "background"
                color = e.get("canvas_color")
                docs.append(Document(e.get("name") or FIRST_BRANCH, int(e["width"]), int(e["height"]),
                                     QColor(color) if color else None,
                                     layers=layers, active=int(e.get("active", 0))))
        if not docs:
            raise ValueError("Project contains no branches")
        project = cls(path.stem, docs[0])
        for doc in docs[1:]:
            project._attach(doc, len(project.branches))
        project.current = max(0, min(int(m.get("current", 0)), len(docs) - 1))
        project.path = path
        return project

    @classmethod
    def from_image(cls, path: Path) -> "Project":
        img = QImage(str(path))
        if img.isNull():
            raise ValueError(f"Could not read image: {path}")
        doc = Document(FIRST_BRANCH, img.width(), img.height(),
                       layers=[Layer(Path(path).stem or "image", img.convertToFormat(WORK_FORMAT))])
        project = cls(Path(path).stem, doc)
        project.path = Path(path)
        return project

    @classmethod
    def new(cls, name: str, width: int, height: int, background: QColor | None = QColor("white")) -> "Project":
        """A canvas filled with `background` (None = transparent) with one empty layer."""
        return cls(name, Document(FIRST_BRANCH, width, height, background))


def _pool() -> ThreadPoolExecutor:
    return ThreadPoolExecutor(max_workers=min(8, os.cpu_count() or 1), thread_name_prefix="png")


def _png_image(data: bytes) -> QImage:
    """Decode a layer PNG. OpenCV is used because, unlike QImage.fromData, it lets go of
    Python's lock while it decodes, so several layers really load at the same time
    (8 layers of 6000×4000: 2.3 s → 0.5 s). The pixels are identical to Qt's decoder."""
    import cv2   # imported here, like in imageops, so it doesn't slow down startup
    arr = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_UNCHANGED)
    if arr is None or arr.dtype != np.uint8 or arr.ndim != 3 or arr.shape[2] != 4:
        # Not the 8-bit RGBA that Magical Pillow writes: let Qt handle it.
        return QImage.fromData(data, "PNG").convertToFormat(WORK_FORMAT)
    h, w = arr.shape[:2]
    # OpenCV gives BGRA bytes = Qt's ARGB32 in memory. convertToFormat makes a new image,
    # so the result doesn't point into `arr`.
    return QImage(arr.data, w, h, arr.strides[0], QImage.Format.Format_ARGB32).convertToFormat(WORK_FORMAT)


def _png_bytes(img: QImage) -> bytes:
    """`img` as PNG. Quality 80 = the fastest zlib level: about 3× faster than Qt's
    default and ~20 % bigger files (the pixels are the same, PNG is lossless)."""
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG", 80)
    buf.close()
    return bytes(ba.data())
