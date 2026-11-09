"""Custom mouse cursors, drawn with QPainter (no image files).

The brush cursor is a little paint brush leaning to the right, with its bristle tip on
the hotspot, so the stroke starts exactly at the tip. The tip is painted in the current
pen color.
"""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QCursor, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap

SIZE = 32                 # cursor size in logical pixels (the usual cursor size)
HOTSPOT = QPointF(3, 29)  # where the bristle tip ends, bottom-left

_cache: dict[tuple, QCursor] = {}


def brush_cursor(color: QColor, dpr: float = 1.0) -> QCursor:
    """A paint-brush cursor whose tip shows `color`. Cached per color and screen scale,
    because the canvas asks for it on every tool-setting change."""
    key = (QColor(color).rgba(), round(dpr * 100))
    cursor = _cache.get(key)
    if cursor is None:
        if len(_cache) > 64:  # colors change a lot with the picker; don't grow forever
            _cache.clear()
        cursor = QCursor(_brush_pixmap(QColor(color), dpr), round(HOTSPOT.x()), round(HOTSPOT.y()))
        _cache[key] = cursor
    return cursor


def _brush_pixmap(color: QColor, dpr: float) -> QPixmap:
    pm = QPixmap(round(SIZE * dpr), round(SIZE * dpr))
    pm.setDevicePixelRatio(dpr)  # draw in logical pixels, sharp on HiDPI screens
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    # Draw the brush pointing straight up from the tip at (0, 0), then lean it 45° right.
    p.translate(HOTSPOT)
    p.rotate(45)
    p.scale(0.9, 0.9)  # so the handle end and its halo fit inside the 32 px square

    # Bristles: a teardrop from the tip (y=0) up to the ferrule (y=-11).
    bristles = QPainterPath(QPointF(0, 0))
    bristles.cubicTo(-1.2, -3, -3.6, -6.5, -3.6, -11)
    bristles.lineTo(3.6, -11)
    bristles.cubicTo(3.6, -6.5, 1.2, -3, 0, 0)
    # Metal ferrule that holds the bristles.
    ferrule = QPainterPath()
    ferrule.addRoundedRect(QRectF(-3.8, -17.5, 7.6, 7), 1, 1)
    # Wooden handle: narrow at the ferrule, a little wider, then a rounded end.
    handle = QPainterPath(QPointF(-3, -17.5))
    handle.cubicTo(-3.4, -26, -2.6, -34, -2.4, -38)
    handle.cubicTo(-2.3, -41, 2.3, -41, 2.4, -38)
    handle.cubicTo(2.6, -34, 3.4, -26, 3, -17.5)
    handle.closeSubpath()
    outline = bristles.united(ferrule).united(handle)

    # White halo first, so the cursor stays visible on dark images.
    p.setPen(QPen(QColor(255, 255, 255, 230), 3, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap,
                  Qt.PenJoinStyle.RoundJoin))
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(outline)

    dark = QPen(QColor(30, 30, 30), 1)
    # Handle: glossy red-brown lacquer, lit from the left.
    g = QLinearGradient(-3, 0, 3, 0)
    g.setColorAt(0, QColor("#e0663f"))
    g.setColorAt(0.35, QColor("#b8391f"))
    g.setColorAt(1, QColor("#6e1d10"))
    p.setPen(dark)
    p.setBrush(g)
    p.drawPath(handle)
    p.setPen(QPen(QColor(255, 255, 255, 140), 1, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
    p.drawLine(QPointF(-1.4, -20), QPointF(-1.2, -35))  # shine on the handle

    # Ferrule: brushed silver with two crimp lines.
    g = QLinearGradient(-4, 0, 4, 0)
    g.setColorAt(0, QColor("#f4f4f4"))
    g.setColorAt(0.4, QColor("#b9bec4"))
    g.setColorAt(1, QColor("#6d737a"))
    p.setPen(dark)
    p.setBrush(g)
    p.drawPath(ferrule)
    p.setPen(QPen(QColor(80, 85, 90), 0.8))
    p.drawLine(QPointF(-3.8, -15.2), QPointF(3.8, -15.2))
    p.drawLine(QPointF(-3.8, -13.2), QPointF(3.8, -13.2))

    # Bristles in the pen color (drawn opaque so a faint color is still visible),
    # darker near the ferrule so they look round.
    c = QColor(color)
    c.setAlpha(255)
    g = QLinearGradient(0, -11, 0, 0)
    g.setColorAt(0, c.darker(140))
    g.setColorAt(0.5, c)
    g.setColorAt(1, c)
    p.setPen(dark)
    p.setBrush(g)
    p.drawPath(bristles)
    p.end()
    return pm
