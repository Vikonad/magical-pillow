"""Saving the undo history in a project file, and reading it back.

Each branch's history is stored as one JSON file in the `.mpillow` zip
(`history/0000.json`, …), next to the layer PNGs:

    {"version": 1,
     "index": 12,          the current step (the layers in the file are the state here)
     "clean": 12,          the step that is "saved" (-1 = none)
     "base": {...},        the state before the first step: size, canvas color, layers
     "steps": [...]}       every step (also the redo steps), as Action.recipe() gives it

A step is plain JSON plus a few tagged values for things JSON doesn't have:

    {"$rect": [x, y, w, h]}    QRect (also $rectf, $point, $pointf)
    {"$color": "#aarrggbb"}    QColor (8-bit RGB colors; others go as $qt)
    {"$tuple": [...]}          a tuple (kept apart from lists, so values come back equal)
    {"$image": "layers/0007.png"}   a picture the step needs, e.g. a pasted image
    {"$qt": "QPen", "data": "…"}    QPen, QPainterPath, QColor, … via QDataStream (base64)

QDataStream is used where the exact value matters and a readable form would lose
something (pen dash patterns, text outlines, 16-bit colors): it writes Qt's own binary
form, so the value comes back bit for bit. Undo replay needs exactly that.

Reading a history never runs the steps: the layers in the file are already the current
state, and `Document.load_history` only puts the steps on the stack.
See docs/ARCHITECTURE.md, "Saved undo history".
"""
from __future__ import annotations

import base64

from PySide6.QtCore import QByteArray, QDataStream, QIODevice, QPoint, QPointF, QRect, QRectF
from PySide6.QtGui import QBrush, QColor, QFont, QImage, QPainterPath, QPen

from . import ops  # noqa: F401  (registers the pixel operations the steps refer to)
from .document import DocState, Document, Layer, action_from_recipe
from .textlayer import TextData

HISTORY_VERSION = 1
_STREAM_VERSION = QDataStream.Version.Qt_6_0      # fixed, so newer Qt versions read it the same
_QT_TYPES = {"QPen": QPen, "QPainterPath": QPainterPath, "QColor": QColor, "QFont": QFont, "QBrush": QBrush}


# ---------------------------------------------------------------------------- values
def _stream_out(obj) -> str:
    ba = QByteArray()
    s = QDataStream(ba, QIODevice.OpenModeFlag.WriteOnly)
    s.setVersion(_STREAM_VERSION)
    s << obj
    return base64.b64encode(bytes(ba.data())).decode("ascii")


def _stream_in(cls, data: str):
    obj = cls()
    ba = QByteArray(base64.b64decode(data))   # kept in a variable: the stream reads from it
    s = QDataStream(ba, QIODevice.OpenModeFlag.ReadOnly)
    s.setVersion(_STREAM_VERSION)
    s >> obj
    if s.status() != QDataStream.Status.Ok:
        raise ValueError(f"Could not read a {cls.__name__}")
    return obj


def encode(value, add_image):
    """`value` as JSON-ready data. `add_image(QImage) -> str` stores a picture and gives
    its file name in the zip."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, list):
        return [encode(v, add_image) for v in value]
    if isinstance(value, tuple):
        return {"$tuple": [encode(v, add_image) for v in value]}
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if not isinstance(k, str) or k.startswith("$"):
                raise TypeError(f"Can't save the key {k!r}")
            out[k] = encode(v, add_image)
        return out
    if isinstance(value, QRect):
        return {"$rect": [value.x(), value.y(), value.width(), value.height()]}
    if isinstance(value, QRectF):
        return {"$rectf": [value.x(), value.y(), value.width(), value.height()]}
    if isinstance(value, QPoint):
        return {"$point": [value.x(), value.y()]}
    if isinstance(value, QPointF):
        return {"$pointf": [value.x(), value.y()]}
    if isinstance(value, QImage):
        return {"$image": add_image(value)}
    if isinstance(value, QColor) and value.spec() == QColor.Spec.Rgb and QColor.fromRgba(value.rgba()) == value:
        return {"$color": value.name(QColor.NameFormat.HexArgb)}
    for name, cls in _QT_TYPES.items():
        if isinstance(value, cls):
            return {"$qt": name, "data": _stream_out(value)}
    raise TypeError(f"Can't save a {type(value).__name__} in the history")


def decode(data, image):
    """The value `encode` made. `image(file name) -> QImage` gives a stored picture."""
    if isinstance(data, list):
        return [decode(v, image) for v in data]
    if not isinstance(data, dict):
        return data
    if len(data) >= 1 and any(k.startswith("$") for k in data):
        if "$tuple" in data:
            return tuple(decode(v, image) for v in data["$tuple"])
        if "$rect" in data:
            return QRect(*(int(v) for v in data["$rect"]))
        if "$rectf" in data:
            return QRectF(*(float(v) for v in data["$rectf"]))
        if "$point" in data:
            return QPoint(*(int(v) for v in data["$point"]))
        if "$pointf" in data:
            return QPointF(*(float(v) for v in data["$pointf"]))
        if "$color" in data:
            return QColor(data["$color"])
        if "$image" in data:
            return image(data["$image"])
        if "$qt" in data:
            cls = _QT_TYPES.get(data["$qt"])
            if cls is None:
                raise ValueError(f"Unknown value type {data['$qt']}")
            return _stream_in(cls, data["data"])
        raise ValueError(f"Unknown value {sorted(data)}")
    return {k: decode(v, image) for k, v in data.items()}


def image_files(data) -> set[str]:
    """Every picture file a saved history refers to (to read them all at once)."""
    found = {le["file"] for le in data["base"]["layers"]}
    stack = [data["steps"]]
    while stack:
        d = stack.pop()
        if isinstance(d, dict):
            if "$image" in d and isinstance(d["$image"], str):
                found.add(d["$image"])
            stack.extend(d.values())
        elif isinstance(d, list):
            stack.extend(d)
    return found


# ---------------------------------------------------------------------------- layers
def layer_entry(layer: Layer, file: str) -> dict:
    """How a layer is written in the manifest (and in a saved history's base state).
    A text layer also gets "text": what it is drawn from, so it stays editable. Its
    pixels are saved too, so older versions of the app open it as a normal layer."""
    entry = {"name": layer.name, "visible": layer.visible, "opacity": layer.opacity,
             "x": layer.x, "y": layer.y, "file": file}
    if layer.text is not None:
        entry["text"] = encode(layer.text.to_dict(), None)
    return entry


def layer_from_entry(le: dict, image: QImage) -> Layer:
    """The layer `layer_entry` described; `image` is its pixels (from le["file"])."""
    text = le.get("text")
    return Layer(le["name"], QImage(image), bool(le.get("visible", True)), float(le.get("opacity", 1.0)),
                 int(le.get("x", 0)), int(le.get("y", 0)),
                 TextData.from_dict(decode(text, None)) if text is not None else None)


# ---------------------------------------------------------------------------- histories
def encode_history(doc: Document, add_layer_image, clean_here: bool) -> dict | None:
    """`doc`'s history as JSON-ready data, or None if it has no steps.

    `add_layer_image(QImage or packed tuple) -> str` stores a picture (checkpoint layers
    may be compressed, see document._pack). `clean_here`: the file being written will be
    the saved state (Save); otherwise the stack's clean step is kept (autosave copies).
    Runs on the UI thread: it reads the steps, which may change right after.
    """
    h = doc.history()
    if h is None:
        return None
    base, actions, index = h
    if base is None:
        return None
    layers = [layer_entry(layer, add_layer_image(base.packed.get(i, layer.image)))
              for i, layer in enumerate(base.layers)]
    base_data = {"width": base.width, "height": base.height, "active": base.active,
                 "selection": encode(base.selection, None),
                 "canvas_color": encode(base.canvas_color, None), "layers": layers}
    clean = index if clean_here else doc.undo_stack.cleanIndex()
    return {"version": HISTORY_VERSION, "index": index, "clean": clean, "base": base_data,
            "steps": [encode(a.recipe(), add_layer_image) for a in actions]}


def decode_history(doc: Document, data: dict, image):
    """Put the history `data` (from encode_history) back on `doc`, whose layers must
    already be the state at data["index"]. Raises ValueError (or KeyError, TypeError)
    if the history can't be read; nothing is changed then."""
    if int(data.get("version", 0)) > HISTORY_VERSION:
        raise ValueError("The undo history was saved by a newer version of Magical Pillow")
    b = data["base"]
    layers = [layer_from_entry(le, image(le["file"])) for le in b["layers"]]
    if not layers:
        raise ValueError("The saved history has no layers")
    base = DocState(int(b["width"]), int(b["height"]), layers, int(b.get("active", 0)),
                    decode(b.get("selection"), image), decode(b.get("canvas_color"), image))
    actions = [action_from_recipe(doc, decode(r, image)) for r in data["steps"]]
    index, clean = int(data["index"]), int(data.get("clean", -1))
    if not actions or not 0 <= index <= len(actions):
        raise ValueError("The saved history is incomplete")
    doc.load_history(base, actions, index, clean)
