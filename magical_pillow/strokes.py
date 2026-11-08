"""Drawing of brush / eraser / line / rectangle / ellipse strokes.

Shared by the canvas (which draws the stroke live while you drag) and the undo history
(which stores only the stroke's points and style, and draws it again when it needs to
rebuild a state). Both must produce the same pixels, so all the drawing lives here.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRect, QRectF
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
            mid = (points[i - 1] + points[i]) / 2
            path.quadTo(points[i - 1], mid)
        path.lineTo(points[-1])
        return "path", path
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
