"""The pixel operations that undo steps (`document.PixelsAction`) are made of.

Each one is a factory registered under a name: given plain parameters (numbers, colors,
rects, a text outline, …) it returns `(fn, inverse)`, where `fn(region) -> region`
changes a piece of a layer and `inverse` exactly undoes it (or is None). An undo step
stores only the name and the parameters, never a function, so the whole history can be
written into a project file and read back (see history_io.py).

Every operation must give exactly the same pixels each time it runs with the same
parameters: the undo history runs it again when it replays.
"""
from __future__ import annotations

import functools

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPainterPath, QTransform

from . import effects, imageops, jobs
from .document import new_image, pixel_op
from .imageops import flood_fill


def filter_function(name: str):
    """The function of filter or effect `name` (imageops.FILTERS / effects.EFFECTS)."""
    entry = imageops.FILTERS.get(name) or effects.EFFECTS.get(name)
    if entry is None:
        raise KeyError(f"Unknown filter “{name}”")
    return entry[0]


@pixel_op("filter")
def _filter(name: str, params: dict):
    """A filter or effect from the Filters/Effects panels and menus, with its settings
    (random ones include their `seed`). The same function runs in the background when
    the user clicks Apply and on the UI thread when the history replays."""
    return functools.partial(jobs.run_op, filter_function(name), params=dict(params)), None


@pixel_op("clear")
def _clear():
    return (lambda r: new_image(r.width(), r.height())), None


@pixel_op("fill_color")
def _fill_color(color: QColor):
    """Paint `color` over the region (Edit → Fill with Pen Color)."""
    color = QColor(color)

    def fn(region):
        out = new_image(region.width(), region.height())
        p = QPainter(out)
        p.drawImage(0, 0, region)
        p.fillRect(out.rect(), color)
        p.end()
        return out
    return fn, None


@pixel_op("flood_fill")
def _flood_fill(x: int, y: int, color: QColor, tolerance):
    """The Fill tool: (x, y) is the clicked pixel, relative to the region."""
    color = QColor(color)
    return (lambda region: flood_fill(region, x, y, color, tolerance)), None


def _flip(region: QImage, horizontal: bool) -> QImage:
    return region.flipped(Qt.Orientation.Horizontal if horizontal else Qt.Orientation.Vertical)


@pixel_op("flip")
def _flip_op(horizontal: bool):
    fn = functools.partial(_flip, horizontal=horizontal)
    return fn, fn          # flipping twice gives back the original


def _rotate180(region: QImage) -> QImage:
    return region.transformed(QTransform().rotate(180))


@pixel_op("rotate180")
def _rotate180_op():
    return _rotate180, _rotate180


@pixel_op("text")
def _text(rect: QRect, path: QPainterPath, bg_rect: QRect | None, color: QColor, bg: QColor | None,
          antialias: bool):
    """Text painted straight onto a layer. The Text tool used to do this; now it makes
    text layers (textlayer.py), but histories saved before that still have these steps.
    `path` is the text's outline, made once when it was placed (asking the font engine
    again later can give slightly different shapes); `rect` is the region the step
    covers, `bg_rect` the background box (canvas coords)."""
    from .textlayer import fill_text
    rect, path = QRect(rect), QPainterPath(path)
    bg_rect = QRect(bg_rect) if bg_rect is not None else None
    style = {"color": QColor(color), "bg": QColor(bg) if bg is not None else None, "antialias": antialias}

    def fn(region: QImage) -> QImage:
        out = QImage(region)
        p = QPainter(out)
        p.translate(-rect.topLeft())
        fill_text(p, path, bg_rect, style)
        p.end()
        return out
    return fn, None
