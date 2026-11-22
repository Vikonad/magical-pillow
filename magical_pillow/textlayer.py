"""Text layers: what a text layer stores, and how its pixels are drawn from that.

A text layer is a normal `Layer` whose `text` is a `TextData`. Its image is never painted
on directly: it is always drawn again from the `TextData` by `render_text_layer`, so the
text can be edited later (Text panel), moved, and rotated or scaled with the image.
Painting on it, filters etc. first turn it into a normal pixel layer ("Convert Text to
Pixels"), after asking the user.

The text is turned into a vector outline (`path`) once, when it is placed or edited:
asking the font engine again later can give very slightly different glyph shapes, and
the undo history must redraw it with exactly the same pixels. `path` is in the text's
own coordinates (top left of the text box at 0, 0); `matrix` places it on the canvas.
Moving the layer, rotating, flipping or scaling the image only change `matrix`.
"""
from __future__ import annotations

from dataclasses import dataclass, replace

from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QFontMetricsF, QPainter, QPainterPath, QTransform


# ---------------------------------------------------------------------------- layout
def text_rect(pos: QPointF, params: dict) -> QRect:
    """The text box (the area the background color fills), with its top left at `pos`."""
    fm = QFontMetrics(params["font"])
    r = fm.boundingRect(QRect(0, 0, 100000, 100000), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
                        params["text"] or " ")
    return r.translated(pos.toPoint())


def text_path(pos: QPointF, params: dict) -> QPainterPath:
    """The text as vector outlines, laid out like QPainter.drawText(rect, AlignLeft | AlignTop)."""
    font = params["font"]
    fm = QFontMetricsF(font)
    r = text_rect(pos, params)
    path = QPainterPath()
    y = r.top() + fm.ascent()
    for line in params["text"].split("\n"):
        path.addText(QPointF(r.left(), y), font, line)
        y += fm.lineSpacing()
    return path


def fill_text(p: QPainter, path: QPainterPath, bg: QRect | None, params: dict):
    """Draw text by filling its outline.

    Not QPainter.drawText(): that goes through Qt's glyph cache, whose antialiased edges
    can differ slightly depending on what was drawn before, and the undo history needs
    to redraw text with exactly the same pixels.
    """
    if bg is not None:
        p.fillRect(bg, params["bg"])
    p.setRenderHint(QPainter.RenderHint.Antialiasing, params["antialias"])
    p.fillPath(path, params["color"])


# ---------------------------------------------------------------------------- the data
def _matrix(m: QTransform) -> tuple:
    return (m.m11(), m.m12(), m.m21(), m.m22(), m.dx(), m.dy())


@dataclass(frozen=True)
class TextData:
    """Everything a text layer is drawn from. Frozen: layers (and undo checkpoints) share
    one object, and a change always makes a new one."""
    text: str
    family: str
    size: int                    # font size in image pixels
    bold: bool
    italic: bool
    underline: bool
    color: QColor
    bg: QColor | None            # background box color, None = no box
    antialias: bool
    path: QPainterPath           # the outline, in the text's own coordinates
    bg_rect: QRect | None        # the background box, in the text's own coordinates
    # Text coordinates -> canvas coordinates, as (m11, m12, m21, m22, dx, dy) (QTransform
    # order). Just a move for placed text; rotating/flipping/scaling the image changes it.
    matrix: tuple = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)

    # -- making one
    @staticmethod
    def font_of(family: str, size: int, bold: bool, italic: bool, underline: bool) -> QFont:
        f = QFont(family)
        f.setPixelSize(max(1, int(size)))
        f.setBold(bold)
        f.setItalic(italic)
        f.setUnderline(underline)
        return f

    @classmethod
    def make(cls, text: str, family: str, size: int, bold: bool, italic: bool, underline: bool,
             color: QColor, bg: QColor | None, antialias: bool, matrix: tuple) -> "TextData":
        """Lay the text out (once: the outline is kept) with these settings."""
        font = cls.font_of(family, size, bold, italic, underline)
        params = {"text": text, "font": font}
        origin = QPointF(0, 0)
        return cls(text, family, int(size), bool(bold), bool(italic), bool(underline), QColor(color),
                   QColor(bg) if bg is not None else None, bool(antialias), text_path(origin, params),
                   text_rect(origin, params) if bg is not None else None, tuple(float(v) for v in matrix))

    @classmethod
    def from_tools(cls, tools, pos: QPointF) -> "TextData":
        """New text with the Text panel's settings, its top left at canvas point `pos`."""
        at = pos.toPoint()
        return cls.make(tools.text, tools.font_family, tools.font_size, tools.bold, tools.italic,
                        tools.underline, tools.text_color, tools.text_bg, tools.antialias,
                        (1.0, 0.0, 0.0, 1.0, float(at.x()), float(at.y())))

    def settings(self) -> dict:
        """The values the Text panel edits (the panel shows these for a selected text layer)."""
        return {"text": self.text, "font_family": self.family, "font_size": self.size, "bold": self.bold,
                "italic": self.italic, "underline": self.underline, "text_color": QColor(self.color),
                "text_bg": QColor(self.bg) if self.bg is not None else None}

    def with_settings(self, s: dict) -> "TextData":
        """The same text layer with other panel settings (laid out again; same place)."""
        return TextData.make(s["text"], s["font_family"], s["font_size"], s["bold"], s["italic"], s["underline"],
                             s["text_color"], s["text_bg"], self.antialias, self.matrix)

    def transform(self) -> QTransform:
        return QTransform(*self.matrix)

    def mapped(self, m: QTransform) -> "TextData":
        """The text moved/rotated/scaled on the canvas by `m` (canvas -> new canvas)."""
        return replace(self, matrix=_matrix(self.transform() * m))

    def exact(self) -> bool:
        """True if `matrix` holds only whole numbers. Then moving, rotating by 90° or
        flipping it and back gives exactly the same numbers again (no rounding), so those
        steps can be undone directly. After a scale it is replayed instead."""
        return all(float(v).is_integer() for v in self.matrix)

    def bounds(self) -> QRect:
        """The canvas pixels the text can touch."""
        r = self.path.boundingRect()
        if self.bg_rect is not None:
            r = r.united(QRectF(self.bg_rect)) if not r.isEmpty() else QRectF(self.bg_rect)
        if r.isEmpty():
            return QRect()
        return self.transform().mapRect(r).toAlignedRect().adjusted(-1, -1, 1, 1)

    def paint(self, p: QPainter):
        """Draw the text with `p`, whose coordinates are canvas coordinates."""
        p.save()
        p.setTransform(self.transform(), True)
        fill_text(p, self.path, self.bg_rect, {"color": self.color, "bg": self.bg, "antialias": self.antialias})
        p.restore()

    # -- saving (undo history steps and project files)
    def to_dict(self) -> dict:
        """Plain values (history_io.encode can write them)."""
        return {"text": self.text, "family": self.family, "size": self.size, "bold": self.bold,
                "italic": self.italic, "underline": self.underline, "color": QColor(self.color),
                "bg": QColor(self.bg) if self.bg is not None else None, "antialias": self.antialias,
                "path": QPainterPath(self.path), "bg_rect": QRect(self.bg_rect) if self.bg_rect is not None else None,
                "matrix": list(self.matrix)}

    @classmethod
    def from_dict(cls, d: dict) -> "TextData":
        bg, bg_rect = d.get("bg"), d.get("bg_rect")
        return cls(str(d["text"]), str(d["family"]), int(d["size"]), bool(d["bold"]), bool(d["italic"]),
                   bool(d["underline"]), QColor(d["color"]), QColor(bg) if bg is not None else None,
                   bool(d["antialias"]), QPainterPath(d["path"]), QRect(bg_rect) if bg_rect is not None else None,
                   tuple(float(v) for v in d["matrix"]))


def render_text_layer(layer, canvas: QRect):
    """Draw text layer `layer` again from its TextData: a new image that covers the canvas
    and the text (like every layer, see document.cover)."""
    from .document import new_image   # document imports this module
    data = layer.text
    area = QRect(canvas)
    b = data.bounds()
    if not b.isEmpty():
        area = area.united(b)
    img = new_image(area.width(), area.height())
    p = QPainter(img)
    p.translate(-area.x(), -area.y())   # whole pixels: the text's pixels don't depend on `area`
    data.paint(p)
    p.end()
    layer.image, layer.x, layer.y = img, area.x(), area.y()


def text_layer_name(text: str) -> str:
    """A layer name made from the text: its first line, cut short."""
    line = next((l.strip() for l in text.split("\n") if l.strip()), "")
    if not line:
        return "text"
    return line if len(line) <= 24 else line[:23].rstrip() + "…"

