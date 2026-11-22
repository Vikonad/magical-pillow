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
from PySide6.QtGui import QColor, QImage, QPainter

from .document import Document, Layer, _unpack
from .imageops import WORK_FORMAT

PROJECT_EXT = ".mpillow"
# 1: one image, no branches. 2: branches. 3: the canvas is a color, not a layer.
# 4: may hold each branch's undo history (history/NNNN.json, see history_io.py).
# 5: a layer may be a text layer ("text" in its entry; its pixels are still saved, so
#    older versions open it as a normal layer).
FORMAT_VERSION = 5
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
        # Branches added/removed/renamed since saving: a counter rather than a flag, so a
        # save that runs in the background can tell whether it happened *during* the save.
        self._structure_version = 0
        self._saved_structure_version = 0
        self.saves_running = 0              # background saves not finished yet (see MainWindow._save_to)
        # Grows with every undo-stack move in any branch and every branch change. Autosave
        # (recovery.py) compares it with the value at its last copy to see what changed.
        self.edit_count = 0
        # Problems found while loading that didn't stop it (e.g. an unreadable undo
        # history: the project opens without it). The window shows them.
        self.load_warnings: list[str] = []
        # (modification time, size) of `path` when we last read or wrote it, to notice
        # changes made by other programs (see MainWindow._check_disk). `disk_answered` is
        # the state of the file the user was last asked about, so they're asked only once.
        self.disk_stamp: tuple | None = None
        self.disk_answered: tuple | None = None
        self._attach(first, 0)

    @property
    def _structure_dirty(self) -> bool:
        return self._structure_version != self._saved_structure_version

    @_structure_dirty.setter
    def _structure_dirty(self, dirty: bool):
        if dirty:
            self._structure_version += 1
            self.edit_count += 1
        else:
            self._saved_structure_version = self._structure_version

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
        doc.undo_stack.indexChanged.connect(self._count_edit)
        self.branches.insert(at, doc)

    def _count_edit(self, *_):
        self.edit_count += 1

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
        doc.undo_stack.indexChanged.disconnect(self._count_edit)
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
    def save(self, path: Path, history: bool = True):
        """Write every branch to `path`, all on this thread (see `prepare_save` for the
        background version the window uses)."""
        self.finish_save(self.prepare_save(path, history).run())

    def prepare_save(self, path: Path, history: bool = True, autosave: bool = False) -> "SaveJob":
        """Collect what a save needs, quickly, on the UI thread; `SaveJob.run()` then does
        the slow part (PNG encoding, writing the file) on any thread, and `finish_save`
        marks the project saved.

        Layers that are still identical between branches (QImage shares their pixels) are
        stored once. The job holds QImage copies: they share pixels with the layers
        (copy-on-write), so this is free, and edits made while the job runs get their own
        pixels instead of changing what is being saved.

        With `history`, each branch's undo history is saved too (history_io.py): its steps
        and the state before the first step. `autosave`: this is a recovery copy, not the
        user's file, so the history keeps its own "saved" step instead of this one.
        """
        from . import history_io   # imports ops → effects; not needed just to load this module
        path = Path(path)
        manifest = {"format": "magical-pillow", "version": FORMAT_VERSION, "name": self.name,
                    "current": self.current, "branches": []}
        written: dict = {}              # QImage.cacheKey() (or id of packed pixels) -> file in the zip
        images: list = []               # one per file, in file order: QImage or packed pixels

        def add_image(img) -> str:
            key = ("packed", id(img[0])) if isinstance(img, tuple) else img.cacheKey()
            if key not in written:
                written[key] = f"layers/{len(written):04d}.png"
                images.append(img if isinstance(img, tuple) else QImage(img))
            return written[key]

        histories: dict[str, str] = {}  # file in the zip -> JSON text
        warnings: list[str] = []
        for doc in self.branches:
            color = doc.canvas_color
            entry = {"name": doc.name, "width": doc.width, "height": doc.height,
                     "canvas_color": color.name(QColor.NameFormat.HexArgb) if color is not None else None,
                     "active": doc.active, "layers": []}
            for layer in doc.layers:
                entry["layers"].append(history_io.layer_entry(layer, add_image(layer.image)))
            if history:
                try:
                    data = history_io.encode_history(doc, add_image, clean_here=not autosave)
                except Exception as exc:   # a step that can't be saved: save the pixels anyway
                    data = None
                    warnings.append(f"The undo history of “{doc.name}” was not saved ({exc}).")
                if data is not None:
                    name = f"history/{len(histories):04d}.json"
                    histories[name] = json.dumps(data, separators=(",", ":"))
                    entry["history"] = name
            manifest["branches"].append(entry)
        # The preview is drawn by the job too, from a copy of the current branch's state
        # (a snapshot shares the layer pixels, like the images above).
        preview = self.doc.snapshot()
        # Where each branch's history stood, to tell later whether it changed meanwhile.
        marks = [(doc, doc.undo_stack.index(), _top_command(doc)) for doc in self.branches]
        job = SaveJob(path, manifest, list(written.values()), images, preview, marks,
                      self._structure_version, histories)
        job.warnings = warnings
        return job

    def finish_save(self, job: "SaveJob"):
        """Mark the project saved (UI thread, after `job.run()` succeeded).

        Only what is really in the file counts as saved: a branch edited while the job
        ran stays unsaved, and so does the project if branches changed meanwhile.
        """
        self.path = job.path
        self.name = job.path.stem
        self.disk_stamp = job.stamp
        if self._structure_version == job.structure_version:
            self._structure_dirty = False
        for doc, index, top in job.marks:
            if doc.disposed or doc not in self.branches:
                continue
            stack = doc.undo_stack
            if stack.index() == index and _top_command(doc) is top:
                stack.setClean()
            else:
                # Edited during the save: the file has an older state. Forget the old
                # clean point too, so undoing back to it doesn't claim "saved".
                stack.resetClean()
        self.meta_changed.emit()

    @classmethod
    def load(cls, path: Path) -> "Project":
        path = Path(path)
        warnings: list[str] = []
        with zipfile.ZipFile(path) as zf:
            m = json.loads(zf.read("manifest.json"))
            if m.get("format") != "magical-pillow":
                raise ValueError("Not a Magical Pillow project")
            if "branches" in m:
                entries = m["branches"]
            else:   # version 1: a single image, no branches
                entries = [{"name": FIRST_BRANCH, **{k: m[k] for k in ("width", "height", "layers")},
                            "active": m.get("active", 0)}]
            histories = {}   # branch number -> its saved undo history (version 4)
            for i, e in enumerate(entries):
                if e.get("history"):
                    try:
                        histories[i] = json.loads(zf.read(e["history"]))
                    except (KeyError, ValueError) as exc:
                        warnings.append(f"The undo history of “{e.get('name')}” could not be read ({exc}).")
            # A file used by several branches is loaded once. Decoding is the slow part, and
            # Qt lets go of Python's lock while it decodes, so it runs on several threads.
            files = list(dict.fromkeys(le["file"] for e in entries for le in e["layers"]))
            files += sorted({f for h in histories.values() for f in _history_images(h)} - set(files))
            data = [zf.read(f) for f in files]
            with _pool() as pool:
                images = dict(zip(files, pool.map(_png_image, data)))
            docs = []
            for i, e in enumerate(entries):
                layers = []
                for le in e["layers"]:
                    f = le["file"]
                    if images[f].isNull():
                        raise ValueError(f"Could not read {f}")
                    layers.append(_layer(le, images[f]))
                if not layers:
                    raise ValueError(f"Branch “{e.get('name')}” contains no layers")
                if m.get("version", 1) < 3 and layers[0].name == "canvas":
                    # Before version 3 the bottom layer was a pixel layer called "canvas".
                    # Now the canvas is the frame under all layers, so give it another name.
                    layers[0].name = "background"
                color = e.get("canvas_color")
                doc = Document(e.get("name") or FIRST_BRANCH, int(e["width"]), int(e["height"]),
                               QColor(color) if color else None,
                               layers=layers, active=int(e.get("active", 0)))
                if i in histories:
                    _load_history(doc, histories[i], images, warnings)
                docs.append(doc)
        if not docs:
            raise ValueError("Project contains no branches")
        project = cls(path.stem, docs[0])
        for doc in docs[1:]:
            project._attach(doc, len(project.branches))
        project.current = max(0, min(int(m.get("current", 0)), len(docs) - 1))
        project.path = path
        project.disk_stamp = file_stamp(path)
        project.load_warnings = warnings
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
        project.disk_stamp = file_stamp(project.path)
        return project

    @classmethod
    def new(cls, name: str, width: int, height: int, background: QColor | None = QColor("white")) -> "Project":
        """A canvas filled with `background` (None = transparent) with one empty layer."""
        return cls(name, Document(FIRST_BRANCH, width, height, background))


def file_stamp(path) -> tuple | None:
    """(modification time in ns, size) of a file, or None if it doesn't exist. Changes
    when any program writes the file."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _layer(le: dict, image: QImage) -> Layer:
    """A layer from its manifest entry. Only files with text layers need history_io (it
    imports ops → effects, which is slow), so plain layers are made here."""
    if "text" in le:
        from . import history_io
        return history_io.layer_from_entry(le, image)
    return Layer(le["name"], QImage(image), le.get("visible", True), le.get("opacity", 1.0),
                 int(le.get("x", 0)), int(le.get("y", 0)))


def _history_images(data: dict) -> set[str]:
    from . import history_io
    try:
        return history_io.image_files(data)
    except Exception:
        return set()


def _load_history(doc: Document, data: dict, images: dict, warnings: list[str]):
    """Give `doc` its saved undo history. If that fails, the branch opens without one
    (its pixels are fine: they come from the layers, not the history)."""
    from . import history_io

    def image(name: str) -> QImage:
        img = images.get(name)
        if img is None or img.isNull():
            raise ValueError(f"Could not read {name}")
        return img
    try:
        history_io.decode_history(doc, data, image)
    except Exception as exc:
        doc.undo_stack.clear()
        why = exc.args[0] if isinstance(exc, KeyError) and exc.args else exc   # KeyError's str() adds quotes
        warnings.append(f"The undo history of “{doc.name}” could not be restored ({why}). "
                        "The image itself is fine.")


def _top_command(doc: Document):
    """The undo step the branch's current state comes from (None at the start)."""
    i = doc.undo_stack.index()
    return doc.undo_stack.command(i - 1) if i > 0 else None


class SaveJob:
    """Everything a save needs, collected by `Project.prepare_save`. `run()` only reads
    its own copies, so it can run on a worker thread while the user keeps editing."""

    def __init__(self, path: Path, manifest: dict, files: list[str], images: list, preview,
                 marks: list, structure_version: int, histories: dict[str, str] | None = None):
        self.path = path
        self.manifest = manifest
        self.files = files                  # file names in the zip, one per image
        self.images = images                # QImage, or packed pixels of a checkpoint layer
        self.histories = histories or {}    # file in the zip -> undo history JSON
        self.preview = preview              # DocState of the current branch, for preview.png
        self.marks = marks                  # (doc, undo index, top command) per branch
        self.structure_version = structure_version
        self.stamp: tuple | None = None     # file_stamp() of the written file
        self.warnings: list[str] = []       # e.g. a history that couldn't be saved

    def run(self) -> "SaveJob":
        """Encode the layers and write the file. The file is written under a temporary
        name next to the target and then renamed over it, so a crash or a full disk
        during the save can't leave a broken project file behind."""
        # PNG encoding is the slow part (~1 s for a 6000×4000 layer). Qt lets go of
        # Python's lock while it encodes, so the layers are encoded on several threads at
        # once. The images are only read, and QImage copies are safe to read from threads.
        with _pool() as pool:
            pngs = list(pool.map(_png_bytes, self.images))
        tmp = self.path.with_name(f".{self.path.name}.saving")
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
                for name, data in zip(self.files, pngs):
                    zf.writestr(name, data, compress_type=zipfile.ZIP_STORED)   # PNG is already compressed
                for name, text in self.histories.items():
                    zf.writestr(name, text)
                zf.writestr("manifest.json", json.dumps(self.manifest, indent=2))
                zf.writestr("preview.png", _png_bytes(_preview_image(self.preview)),
                            compress_type=zipfile.ZIP_STORED)
            os.replace(tmp, self.path)
            self.stamp = file_stamp(self.path)   # what our own write looks like on disk
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        del pngs
        self.images = []                    # free the pixels as soon as possible
        self.preview = None
        return self


def _preview_image(st) -> QImage:
    """The 256-px preview stored in the file: the branch's visible image, scaled down."""
    out = QImage(st.width, st.height, WORK_FORMAT)
    out.fill(st.canvas_color if st.canvas_color is not None else QColor(0, 0, 0, 0))
    p = QPainter(out)
    for layer in st.layers:
        if layer.visible and layer.opacity > 0:
            p.setOpacity(layer.opacity)
            p.drawImage(layer.x, layer.y, layer.image)
    p.end()
    return out.scaled(256, 256, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)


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


def _png_bytes(img) -> bytes:
    """`img` (a QImage, or packed pixels from document._pack) as PNG. Quality 80 = the fastest zlib level: about 3× faster than Qt's
    default and ~20 % bigger files (the pixels are the same, PNG is lossless)."""
    if isinstance(img, tuple):
        img = _unpack(img)
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG", 80)
    buf.close()
    return bytes(ba.data())
