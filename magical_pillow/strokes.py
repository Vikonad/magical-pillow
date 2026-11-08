"""Drawing of brush / eraser / line / rectangle / ellipse strokes.

Shared by the canvas (which draws the stroke live while you drag) and the undo history
(which stores only the stroke's points and style, and draws it again when it needs to
rebuild a state). Both must produce the same pixels, so all the drawing lives here.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRect, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen

STROKE_NAMES = {"brush": "Brush stroke", "eraser": "Erase", "line": "Line", "rect": "Rectangle",
                "ellipse": "Ellipse"}


@dataclass(frozen=True)
class StrokeStyle:
    """Everything that affects how a stroke looks, captured when the stroke starts."""
    pen: QPen
    antialias: bool
    fill: QColor | None       # shape fill color, or None for outline only
    pad: float                # how far paint can reach outside the shape's geometry

    @classmethod
    def from_tools(cls, tools, eraser: bool) -> "StrokeStyle":
        return cls(QPen(tools.make_pen(eraser)), tools.antialias,
                   QColor(tools.fill_color) if tools.fill_shapes else None,
                   tools.width * max(1.0, tools.miter_limit) + 3)


def stroke_shape(tool: str, points: list[QPointF], constrain: bool):
    """Return (kind, geometry) for a stroke made of `points`."""
    if tool in ("brush", "eraser"):
        if len(points) == 1:
            return "point", points[0]
        path = QPainterPath(points[0])
        for i in range(1, len(points)):
            extend_brush_path(path, points, i)
        return "path", finish_brush_path(path, points)
    a, b = points[0], points[-1]
    if tool == "line":
        if constrain:   # snap to 45°
            dx, dy = b.x() - a.x(), b.y() - a.y()
            ang = round(math.atan2(dy, dx) / (math.pi / 4)) * (math.pi / 4)
            length = math.hypot(dx, dy)
            b = a + QPointF(math.cos(ang) * length, math.sin(ang) * length)
        return "line", (a, b)
    if constrain:       # square / circle
        side = max(abs(b.x() - a.x()), abs(b.y() - a.y()))
        b = QPointF(a.x() + math.copysign(side, b.x() - a.x() or 1),
                    a.y() + math.copysign(side, b.y() - a.y() or 1))
    return tool, QRectF(a, b).normalized()


def extend_brush_path(path: QPainterPath, points: list[QPointF], i: int):
    """Add point `i` to a brush path (smoothed: a curve through the midpoints)."""
    path.quadTo(points[i - 1], (points[i - 1] + points[i]) / 2)


def finish_brush_path(path: QPainterPath, points: list[QPointF]) -> QPainterPath:
    """The full brush path: `path` (built with extend_brush_path) plus the last stretch."""
    full = QPainterPath(path)
    full.lineTo(points[-1])
    return full


def _around(points, pad: float) -> QRectF:
    """Bounding box of `points`, grown by `pad` on every side. (Not QRectF.united(): it
    ignores empty rectangles, such as the rectangle of a single point.)"""
    xs = [p.x() for p in points]
    ys = [p.y() for p in points]
    return QRectF(min(xs) - pad, min(ys) - pad, max(xs) - min(xs) + 2 * pad, max(ys) - min(ys) + 2 * pad)


def brush_tail_bounds(points: list[QPointF], style: StrokeStyle) -> QRect:
    """Pixels that can change when the last point was added to a brush stroke: only the
    end of the path moves (from the midpoint of the third-last and second-last points)."""
    return _around(points[-3:], style.pad).toAlignedRect()


class BrushTrail:
    """A brush/eraser stroke that is still being drawn, made to redraw fast.

    Each new point only changes the end of the path (`tail_rect()`), so only that area is
    redrawn. Qt would still turn the *whole* path into an outline every time, which gets
    slow on long strokes, so `path_near(rect)` gives just the path segments whose paint
    can reach `rect`. Inside `rect` that draws exactly the same pixels as the full path
    from `stroke_shape()` (the parts left out are too far away to touch it, and where the
    path is cut, the end caps are too far away as well). Dashed pens use the full path:
    their dash positions depend on everything before.
    """

    def __init__(self, first: QPointF, style: StrokeStyle):
        self.points = [QPointF(first)]
        self.style = style
        self.full_path_only = style.pen.style() != Qt.PenStyle.SolidLine
        self._path = QPainterPath(self.points[0])     # the full path, without its last stretch
        self._cell = max(64, math.ceil(style.pad))
        self._grid: dict[tuple[int, int], list[int]] = {}
        self._rects: list[QRectF | None] = [None]       # padded bounds of segment i (1-based)

    def add(self, pt: QPointF):
        self.points.append(QPointF(pt))
        i = len(self.points) - 1
        extend_brush_path(self._path, self.points, i)
        r = self._segment_rect(i)
        self._rects.append(r)
        for key in self._cells(r):
            self._grid.setdefault(key, []).append(i)

    def _segment_start(self, i: int) -> QPointF:
        pts = self.points
        return pts[0] if i == 1 else (pts[i - 2] + pts[i - 1]) / 2

    def _segment_rect(self, i: int) -> QRectF:
        pts = self.points
        return _around((self._segment_start(i), pts[i - 1], (pts[i - 1] + pts[i]) / 2), self.style.pad)

    def _cells(self, r: QRectF):
        c = self._cell
        for gx in range(math.floor(r.left() / c), math.floor(r.right() / c) + 1):
            for gy in range(math.floor(r.top() / c), math.floor(r.bottom() / c) + 1):
                yield gx, gy

    def shape(self):
        """(kind, geometry) of the whole stroke, as stroke_shape() gives it."""
        if len(self.points) == 1:
            return "point", self.points[0]
        return "path", finish_brush_path(self._path, self.points)

    def tail_rect(self) -> QRect:
        """Pixels that can change because of the last point added."""
        return brush_tail_bounds(self.points, self.style)

    def path_near(self, rect: QRect) -> QPainterPath:
        """The parts of the path that can paint inside `rect` (see the class docs)."""
        n = len(self.points)
        if self.full_path_only or n < 3:
            return self.shape()[1]
        area = QRectF(rect)
        found = {i for key in self._cells(area) for i in self._grid.get(key, ())
                 if self._rects[i].intersects(area)}
        found.add(n - 1)                    # the last segment, which the last stretch continues
        path = QPainterPath()
        prev = None
        for i in sorted(found):
            if i - 1 != prev:               # a gap: start a separate piece
                path.moveTo(self._segment_start(i))
            extend_brush_path(path, self.points, i)
            prev = i
        path.lineTo(self.points[-1])
        return path


def shape_bounds(kind: str, geom, style: StrokeStyle) -> QRect:
    """Pixel rectangle the stroke can touch (not clipped to the image)."""
    if kind == "point":
        r = QRectF(geom, geom)
    elif kind == "path":
        r = geom.controlPointRect()
    elif kind == "line":
        r = QRectF(geom[0], geom[1]).normalized()
    else:
        r = geom
    pad = style.pad
    return r.adjusted(-pad, -pad, pad, pad).toAlignedRect()


def draw_shape(p: QPainter, kind: str, geom, style: StrokeStyle, eraser: bool):
    """Draw the stroke with `p` (the caller sets the clip rectangle)."""
    p.setRenderHint(QPainter.RenderHint.Antialiasing, style.antialias)
    p.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationOut if eraser
                         else QPainter.CompositionMode.CompositionMode_SourceOver)
    p.setPen(style.pen)
    if kind == "point":
        p.drawPoint(geom)
    elif kind == "path":
        p.drawPath(geom)
    elif kind == "line":
        p.drawLine(*geom)
    else:
        if style.fill is not None:
            p.setBrush(style.fill)
        if kind == "rect":
            p.drawRect(geom)
        else:
            p.drawEllipse(geom)
