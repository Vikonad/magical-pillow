"""Interactive canvas view: renders a Document and handles the painting tools."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (QBrush, QColor, QCursor, QFont, QFontMetrics, QFontMetricsF, QImage, QPainter,
                           QPainterPath, QPalette, QPen, QPixmap)
from PySide6.QtWidgets import QWidget

from .cursors import brush_cursor
from .document import Document
from .imageops import flood_fill
from .strokes import BrushTrail, StrokeStyle, draw_shape, shape_bounds, stroke_shape
from .tools import ToolState

MIN_ZOOM, MAX_ZOOM = 0.02, 64.0
STROKE_TOOLS = {"brush", "eraser", "line", "rect", "ellipse"}


def _checker_brush() -> QBrush:
    pm = QPixmap(16, 16)
    pm.fill(QColor(204, 204, 204))
    p = QPainter(pm)
    p.fillRect(0, 0, 8, 8, QColor(153, 153, 153))
    p.fillRect(8, 8, 8, 8, QColor(153, 153, 153))
    p.end()
    return QBrush(pm)


@dataclass
class _Stroke:
    tool: str
    layer_index: int
    before: QImage
    working: QImage
    style: StrokeStyle          # pen etc., fixed for the whole stroke
    clip: QRect                 # selection (or whole image) when the stroke started
    points: list[QPointF] = field(default_factory=list)
    last_bounds: QRect = field(default_factory=QRect)
    constrain: bool = False
    trail: BrushTrail | None = None      # brush/eraser: the points, made fast to redraw
    origin: QPoint = field(default_factory=QPoint)   # where the layer sits on the canvas


class CanvasView(QWidget):
    zoom_changed = Signal(float)
    cursor_info = Signal(object, object)   # QPoint | None, QColor | None
    color_picked = Signal(QColor)
    message = Signal(str)

    def __init__(self, doc: Document, tools: ToolState, parent=None):
        super().__init__(parent)
        self.doc = doc
        self.tools = tools
        self.zoom = 1.0
        self.offset = QPointF(0, 0)
        self.auto_fit = True
        self.show_pixel_grid = True
        self._checker = _checker_brush()
        self._stroke: _Stroke | None = None
        self._pan_last: QPointF | None = None
        self._space = False
        self._select_start: QPointF | None = None
        self._move: tuple | None = None     # Move tool drag: (layer index, start point, x, y)
        self._hover: QPointF | None = None  # image coords
        self._ants = 0

        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent)
        self.setMinimumSize(200, 150)

        self._ants_timer = QTimer(self, interval=150, timeout=self._tick_ants)
        doc.changed.connect(self._on_doc_changed)
        doc.size_changed.connect(self._on_size_changed)
        doc.selection_changed.connect(self._on_selection_changed)
        # Bound methods only: a lambda capturing `self` connected to the long-lived ToolState
        # would keep this canvas (and its whole document) alive forever.
        tools.changed.connect(self._on_tools_changed)
        tools.tool_changed.connect(self._on_tool_changed)
        self._update_cursor()

    @property
    def stroking(self) -> bool:
        """True while a stroke is being drawn (its pixels are only half done)."""
        return self._stroke is not None

    def dispose(self):
        """Disconnect from long-lived objects so this canvas and its document can be freed."""
        self._ants_timer.stop()
        self._stroke = None
        for sig, slot in ((self.tools.changed, self._on_tools_changed),
                          (self.tools.tool_changed, self._on_tool_changed),
                          (self.doc.changed, self._on_doc_changed),
                          (self.doc.size_changed, self._on_size_changed),
                          (self.doc.selection_changed, self._on_selection_changed)):
            try:
                sig.disconnect(slot)
            except (RuntimeError, TypeError):
                pass

    def _on_tools_changed(self):
        self._update_cursor()
        self.update()

    def _on_tool_changed(self, _tool: str):
        self._update_cursor()
        self.update()

    # ------------------------------------------------------------------ coordinates
    def to_image(self, pos: QPointF) -> QPointF:
        return (QPointF(pos) - self.offset) / self.zoom

    def to_widget(self, pt: QPointF) -> QPointF:
        return QPointF(pt) * self.zoom + self.offset

    def image_rect_to_widget(self, r: QRect | QRectF) -> QRectF:
        r = QRectF(r)
        return QRectF(self.to_widget(r.topLeft()), self.to_widget(r.bottomRight()))

    # ------------------------------------------------------------------ zoom / pan
    def set_zoom(self, z: float, anchor: QPointF | None = None):
        anchor = QPointF(self.rect().center()) if anchor is None else QPointF(anchor)
        img_pt = self.to_image(anchor)
        self.zoom = max(MIN_ZOOM, min(MAX_ZOOM, z))
        self.offset = anchor - img_pt * self.zoom
        self.auto_fit = False
        self.update()
        self.zoom_changed.emit(self.zoom)

    def zoom_in(self):
        self.set_zoom(self.zoom * 1.25)

    def zoom_out(self):
        self.set_zoom(self.zoom / 1.25)

    def actual_size(self):
        self.set_zoom(1.0)
        self._center()

    def fit(self):
        margin = 40
        avail_w = max(1, self.width() - 2 * margin)
        avail_h = max(1, self.height() - 2 * margin)
        self.zoom = max(MIN_ZOOM, min(MAX_ZOOM, min(avail_w / self.doc.width, avail_h / self.doc.height)))
        self._center()
        self.auto_fit = True
        self.zoom_changed.emit(self.zoom)

    def _center(self):
        self.offset = QPointF((self.width() - self.doc.width * self.zoom) / 2,
                              (self.height() - self.doc.height * self.zoom) / 2)
        self.update()

    def resizeEvent(self, e):
        if self.auto_fit:
            self.fit()
        super().resizeEvent(e)

    def wheelEvent(self, e):
        if e.modifiers() & Qt.KeyboardModifier.ControlModifier:
            steps = e.angleDelta().y() / 120
            if steps:
                self.set_zoom(self.zoom * (1.15 ** steps), e.position())
        else:
            d = e.pixelDelta() if not e.pixelDelta().isNull() else e.angleDelta() / 2
            dx, dy = d.x(), d.y()
            if e.modifiers() & Qt.KeyboardModifier.ShiftModifier and not dx:
                dx, dy = dy, 0
            self.offset += QPointF(dx, dy)
            self.auto_fit = False
            self.update()
        e.accept()

    # ------------------------------------------------------------------ doc signals
    def _on_doc_changed(self, rect: QRect):
        if rect.isNull():
            self.update()
        else:
            self.update(self.image_rect_to_widget(rect).toAlignedRect().adjusted(-2, -2, 2, 2))

    def _on_size_changed(self):
        if self.auto_fit:
            self.fit()
        else:
            self.update()
            self.zoom_changed.emit(self.zoom)

    def _on_selection_changed(self):
        if self.doc.selection is not None:
            self._ants_timer.start()
        else:
            self._ants_timer.stop()
        self.update()

    def _tick_ants(self):
        self._ants = (self._ants + 1) % 8
        if self.doc.selection is not None:
            self.update(self.image_rect_to_widget(self.doc.selection).toAlignedRect().adjusted(-3, -3, 3, 3))

    # ------------------------------------------------------------------ painting
    def paintEvent(self, e):
        p = QPainter(self)
        bg = self.palette().color(QPalette.ColorRole.Window)
        p.fillRect(e.rect(), bg.darker(115) if bg.lightness() > 100 else bg.lighter(125))

        target = self.image_rect_to_widget(self.doc.rect)
        p.setBrushOrigin(target.topLeft())
        p.fillRect(target, self._checker)
        if self.doc.canvas_color is not None:
            p.fillRect(target, self.doc.canvas_color)

        # Only draw the part of the image that is exposed.
        exposed = QRectF(self.to_image(QPointF(e.rect().topLeft())),
                         self.to_image(QPointF(e.rect().bottomRight()) + QPointF(1, 1)))
        src = exposed.adjusted(-1, -1, 1, 1).toAlignedRect().intersected(self.doc.rect)
        if not src.isEmpty():
            p.save()
            p.translate(self.offset)
            p.scale(self.zoom, self.zoom)
            p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, self.zoom < 1.0)
            for i, layer in enumerate(self.doc.layers):
                if layer.visible and layer.opacity > 0:
                    # Layers can be bigger than the canvas or (while the Move tool drags
                    # one) not cover all of it: draw only the part on the canvas.
                    part = src.intersected(layer.rect)
                    if part.isEmpty():
                        continue
                    p.setOpacity(layer.opacity)
                    p.drawImage(QRectF(part), self.doc.layer_image_for_display(i),
                                QRectF(part.translated(-layer.x, -layer.y)))
            p.setOpacity(1.0)
            if self.show_pixel_grid and self.zoom >= 8:
                pen = QPen(QColor(128, 128, 128, 90), 0)
                p.setPen(pen)
                for x in range(src.left(), src.right() + 2):
                    p.drawLine(QPointF(x, src.top()), QPointF(x, src.bottom() + 1))
                for y in range(src.top(), src.bottom() + 2):
                    p.drawLine(QPointF(src.left(), y), QPointF(src.right() + 1, y))
            if (self.tools.tool == "text" and self._hover is not None and self._stroke is None
                    and self.tools.needed_panel() is None):
                p.setOpacity(0.6)
                paint_text(p, self._hover, self._text_params())
            p.restore()

        # The canvas border: a dark line with a light line around it, so the edge of the
        # image shows on any background (light or dark theme, transparent canvas).
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(QColor(0, 0, 0, 170), 1))
        p.drawRect(target.adjusted(-0.5, -0.5, 0.5, 0.5))
        p.setPen(QPen(QColor(255, 255, 255, 140), 1))
        p.drawRect(target.adjusted(-1.5, -1.5, 1.5, 1.5))

        sel = self._live_selection()
        if sel is not None:
            r = self.image_rect_to_widget(sel)
            p.setPen(QPen(QColor("white"), 1))
            p.drawRect(r)
            pen = QPen(QColor("black"), 1, Qt.PenStyle.CustomDashLine)
            pen.setDashPattern([4, 4])
            pen.setDashOffset(self._ants)
            p.setPen(pen)
            p.drawRect(r)

        if (self._hover is not None and self.tools.tool in ("brush", "eraser") and not self._panning_mode()
                and self.tools.needed_panel() is None):
            c = self.to_widget(self._hover)
            rad = max(1.0, self.tools.width * self.zoom / 2)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.setPen(QPen(QColor(255, 255, 255, 200), 1))
            p.drawEllipse(c, rad, rad)
            p.setPen(QPen(QColor(0, 0, 0, 200), 1, Qt.PenStyle.DotLine))
            p.drawEllipse(c, rad, rad)
        p.end()

    def _live_selection(self) -> QRect | None:
        if self._select_start is not None and self._hover is not None:
            return self._selection_rect(self._select_start, self._hover)
        return self.doc.selection

    @staticmethod
    def _selection_rect(a: QPointF, b: QPointF) -> QRect:
        x0, x1 = sorted((a.x(), b.x()))
        y0, y1 = sorted((a.y(), b.y()))
        return QRect(QPoint(math.floor(x0), math.floor(y0)), QPoint(math.ceil(x1) - 1, math.ceil(y1) - 1))

    # ------------------------------------------------------------------ text
    def _text_params(self) -> dict:
        """Snapshot of the text settings (so the history can redraw the text exactly)."""
        t = self.tools
        return {"text": t.text, "font": QFont(t.make_font()), "color": QColor(t.text_color),
                "bg": QColor(t.text_bg) if t.text_bg is not None else None, "antialias": t.antialias}

    def _text_rect(self, pos: QPointF) -> QRect:
        return text_rect(pos, self._text_params())

    def _commit_text(self, pos: QPointF):
        if not self.tools.text.strip():
            self.message.emit("Type something in the Text panel first, then click on the canvas.")
            return
        params = self._text_params()
        pos = QPointF(pos)
        rect = text_rect(pos, params).intersected(self.doc.work_rect())
        # Turn the text into outlines once, now, and keep them: asking the font engine
        # again later can give very slightly different glyph shapes.
        path = text_path(pos, params)
        bg = text_rect(pos, params) if params["bg"] is not None else None

        def fn(region: QImage) -> QImage:
            out = QImage(region)
            p = QPainter(out)
            p.translate(-rect.topLeft())
            fill_text(p, path, bg, params)
            p.end()
            return out
        self.doc.apply_to_layer(fn, "Text", rect=rect)

    # ------------------------------------------------------------------ strokes
    def _begin_stroke(self, pt: QPointF, constrain: bool):
        layer = self.doc.active_layer
        if not layer.visible:
            self.message.emit(f"Layer “{layer.name}” is hidden.")
        before = layer.image
        working = before.copy()
        layer.image = working
        tool = self.tools.tool
        style = StrokeStyle.from_tools(self.tools, tool == "eraser")
        s = self._stroke = _Stroke(tool, self.doc.active, before, working, style, self.doc.work_rect(),
                                   [pt], constrain=constrain, origin=QPoint(layer.x, layer.y))
        if tool in ("brush", "eraser"):
            s.trail = BrushTrail(pt, style)
            s.points = s.trail.points      # one list: the trail adds the points
        self._render_stroke()

    def _render_stroke(self):
        """Draw the stroke so far on the working image.

        Brush/eraser strokes grow point by point, and adding a point only changes the end of
        the path, so only that small area is redrawn (from the original pixels, with the
        whole path, clipped). Redrawing the whole stroke each time made long strokes laggy.
        The result is exactly what drawing the full path once gives, which is what the undo
        history does when it replays the stroke.
        """
        s = self._stroke
        if s.trail is not None and len(s.points) > 1:
            dirty = s.trail.tail_rect().intersected(self.doc.rect)
            kind, geom = "path", s.trail.path_near(dirty)
            bounds = QRect()
        else:
            kind, geom = stroke_shape(s.tool, s.points, s.constrain)
            bounds = shape_bounds(kind, geom, s.style).intersected(self.doc.rect)
            dirty = bounds.united(s.last_bounds) if not s.last_bounds.isNull() else bounds
            dirty = dirty.intersected(self.doc.rect)

        s.last_bounds = bounds
        if dirty.isEmpty():     # e.g. the brush is outside the image (and an empty source
            return              # rectangle would make drawImage() copy the whole image)
        # Points and rects are in canvas coordinates; the layer image starts at s.origin.
        p = QPainter(s.working)
        p.translate(-s.origin)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        p.drawImage(dirty.topLeft(), s.before, dirty.translated(-s.origin))   # undo the previous preview
        clip = dirty.intersected(s.clip)
        if not clip.isEmpty():
            p.setClipRect(clip)
            draw_shape(p, kind, geom, s.style, s.tool == "eraser")
        p.end()
        self.doc.changed.emit(dirty)

    def _end_stroke(self):
        s, self._stroke = self._stroke, None
        if s.trail is not None and len(s.points) > 1:
            # The live preview was drawn piece by piece. That matches drawing the whole stroke
            # at once except, rarely, by 1 level on a few pixels at the image edge (Qt's
            # rasterizer). Draw it once in full, as the undo history will, so they agree.
            kind, geom = s.trail.shape()
            bounds = shape_bounds(kind, geom, s.style).intersected(self.doc.rect)
            if not bounds.isEmpty():
                p = QPainter(s.working)
                p.translate(-s.origin)
                p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
                p.drawImage(bounds.topLeft(), s.before, bounds.translated(-s.origin))
                clip = bounds.intersected(s.clip)
                if not clip.isEmpty():
                    p.setClipRect(clip)
                    draw_shape(p, kind, geom, s.style, s.tool == "eraser")
                p.end()
        self.doc.commit_stroke(s.layer_index, s.tool, s.points, s.constrain, s.style, s.clip, s.before)

    def cancel_stroke(self):
        if self._stroke is not None:
            self.doc.layers[self._stroke.layer_index].image = self._stroke.before
            self._stroke = None
            self.doc.changed.emit(QRect())

    # ------------------------------------------------------------------ mouse
    def _panning_mode(self) -> bool:
        return self._space or self.tools.tool == "pan" or self._pan_last is not None

    def _update_cursor(self):
        if self._pan_last is not None:
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif self._panning_mode():
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        elif self.tools.needed_panel() is not None:
            self.setCursor(Qt.CursorShape.ArrowCursor)  # the tool's panel is closed: can't draw here
        elif self.tools.tool == "text":
            self.setCursor(Qt.CursorShape.IBeamCursor)
        elif self.tools.tool == "brush":
            # A paint brush with its tip on the hotspot, tip in the pen color. The size ring
            # drawn in paintEvent still shows how wide the stroke will be.
            self.setCursor(brush_cursor(self.tools.color, self.devicePixelRatioF()))
        elif self.tools.tool == "eraser":
            self.setCursor(Qt.CursorShape.BlankCursor if self.tools.width * self.zoom > 4 else Qt.CursorShape.CrossCursor)
        elif self.tools.tool == "fill":
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        elif self.tools.tool == "move":
            self.setCursor(Qt.CursorShape.SizeAllCursor)
        else:
            self.setCursor(Qt.CursorShape.CrossCursor)

    def mousePressEvent(self, e):
        pos = e.position()
        pt = self.to_image(pos)
        if e.button() == Qt.MouseButton.MiddleButton or (
                e.button() == Qt.MouseButton.LeftButton and (self._space or self.tools.tool == "pan")):
            self._pan_last = pos
            self._update_cursor()
            return
        if e.button() != Qt.MouseButton.LeftButton:
            return
        tool = self.tools.tool
        # Tools only work while their panel is open (tools.TOOL_PANEL).
        if (panel := self.tools.needed_panel()) is not None:
            verb = "write" if tool == "text" else "use this tool"
            self.message.emit(f"Open the {panel} panel to {verb}")
            return
        shift = bool(e.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        if tool in STROKE_TOOLS:
            self._begin_stroke(pt, shift)
        elif tool == "select":
            self._select_start = pt
        elif tool == "picker":
            self._pick(pt)
        elif tool == "fill":
            self._fill(pt)
        elif tool == "text":
            self._commit_text(pt)
        elif tool == "move":
            layer = self.doc.active_layer
            self._move = (self.doc.active, pt, layer.x, layer.y)

    def mouseMoveEvent(self, e):
        pos = e.position()
        pt = self.to_image(pos)
        old_hover = self._hover
        self._hover = pt
        if self._pan_last is not None:
            self.offset += pos - self._pan_last
            self._pan_last = pos
            self.auto_fit = False
            self.update()
            return
        if self._stroke is not None:
            self._stroke.constrain = bool(e.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            if self._stroke.tool in ("brush", "eraser"):
                last = self._stroke.points[-1]
                if (pt - last).manhattanLength() * self.zoom < 1.5:
                    return
                self._stroke.trail.add(pt)
            else:
                self._stroke.points[1:] = [pt]
            self._render_stroke()
        elif self._move is not None:
            self._drag_layer(pt)
        elif self.tools.tool == "picker" and e.buttons() & Qt.MouseButton.LeftButton:
            self._pick(pt)
        self._emit_cursor_info(pt)
        # Repaint overlays (brush cursor, text preview, selection rubber band)
        if self.tools.tool in ("brush", "eraser", "text", "select"):
            if self.tools.tool == "select" and self._select_start is not None:
                self.update()
            else:
                self.update(self._overlay_rect(old_hover).united(self._overlay_rect(pt)))

    def _overlay_rect(self, pt: QPointF | None) -> QRect:
        if pt is None:
            return QRect()
        if self.tools.tool == "text":
            return self.image_rect_to_widget(self._text_rect(pt)).toAlignedRect().adjusted(-4, -4, 4, 4)
        c = self.to_widget(pt)
        r = self.tools.width * self.zoom / 2 + 4
        return QRectF(c.x() - r, c.y() - r, 2 * r, 2 * r).toAlignedRect()

    def mouseReleaseEvent(self, e):
        if self._pan_last is not None and e.button() in (Qt.MouseButton.MiddleButton, Qt.MouseButton.LeftButton):
            self._pan_last = None
            self._update_cursor()
            return
        if e.button() != Qt.MouseButton.LeftButton:
            return
        if self._stroke is not None:
            self._end_stroke()
        elif self._move is not None:
            dx, dy = self._drag_layer(self.to_image(e.position()))
            self._cancel_move()
            self.doc.offset_layer(self.doc.active, dx, dy)
        elif self._select_start is not None:
            start, self._select_start = self._select_start, None
            end = self.to_image(e.position())
            if (end - start).manhattanLength() * self.zoom < 3:
                self.doc.set_selection(None)
            else:
                self.doc.set_selection(self._selection_rect(start, end))

    def leaveEvent(self, e):
        old, self._hover = self._hover, None
        self.update(self._overlay_rect(old))
        self.cursor_info.emit(None, None)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Space and not e.isAutoRepeat():
            self._space = True
            self._update_cursor()
        elif (e.key() in self._NUDGE and self.tools.tool == "move" and self._move is None
              and self.tools.needed_panel() is None):
            step = 10 if e.modifiers() & Qt.KeyboardModifier.ShiftModifier else 1
            dx, dy = self._NUDGE[e.key()]
            self.doc.offset_layer(self.doc.active, dx * step, dy * step)
        elif e.key() == Qt.Key.Key_Escape:
            if self._move is not None:
                self._cancel_move()
            elif self._stroke is not None:
                self.cancel_stroke()
            elif self._select_start is not None:
                self._select_start = None
                self.update()
            else:
                self.doc.set_selection(None)
        else:
            super().keyPressEvent(e)

    def keyReleaseEvent(self, e):
        if e.key() == Qt.Key.Key_Space and not e.isAutoRepeat():
            self._space = False
            self._update_cursor()
        else:
            super().keyReleaseEvent(e)

    # ------------------------------------------------------------------ move tool
    _NUDGE = {Qt.Key.Key_Left: (-1, 0), Qt.Key.Key_Right: (1, 0), Qt.Key.Key_Up: (0, -1), Qt.Key.Key_Down: (0, 1)}

    def _drag_layer(self, pt: QPointF) -> tuple[int, int]:
        """Show the dragged layer moved to follow the mouse; returns the move in whole pixels.

        Like a stroke, this changes the layer directly for the preview; the real, undoable
        move is recorded on release (`Document.offset_layer`) after putting it back.
        """
        index, start, x, y = self._move
        dx, dy = round(pt.x() - start.x()), round(pt.y() - start.y())
        layer = self.doc.layers[index]
        if (layer.x, layer.y) != (x + dx, y + dy):
            layer.x, layer.y = x + dx, y + dy
            self.update()
        return dx, dy

    def _cancel_move(self):
        index, _start, x, y = self._move
        self._move = None
        layer = self.doc.layers[index]
        layer.x, layer.y = x, y
        self.update()

    # ------------------------------------------------------------------ pick / fill
    def _pixel(self, pt: QPointF) -> QPoint | None:
        ip = QPoint(math.floor(pt.x()), math.floor(pt.y()))
        return ip if self.doc.rect.contains(ip) else None

    def _emit_cursor_info(self, pt: QPointF):
        ip = self._pixel(pt)
        if ip is None:
            self.cursor_info.emit(None, None)
        else:
            self.cursor_info.emit(ip, self.doc.composite(rect=QRect(ip, QSize(1, 1))).pixelColor(0, 0))

    def _pick(self, pt: QPointF):
        ip = self._pixel(pt)
        if ip is not None:
            c = self.doc.composite(rect=QRect(ip, QSize(1, 1))).pixelColor(0, 0)
            self.tools.set(color=c)
            self.color_picked.emit(c)

    def _fill(self, pt: QPointF):
        ip = self._pixel(pt)
        rect = self.doc.work_rect()
        if ip is None or not rect.contains(ip):
            return
        color = QColor(self.tools.paint_color())
        tol = self.tools.tolerance
        rect, ip = QRect(rect), QPoint(ip)
        self.setCursor(QCursor(Qt.CursorShape.WaitCursor))
        try:
            self.doc.apply_to_layer(
                lambda region: flood_fill(region, ip.x() - rect.x(), ip.y() - rect.y(), color, tol),
                "Fill", rect=rect)
        finally:
            self._update_cursor()


def text_rect(pos: QPointF, params: dict) -> QRect:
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


def paint_text(p: QPainter, pos: QPointF, params: dict):
    """Draw text (used for the preview under the mouse)."""
    if params["text"]:
        fill_text(p, text_path(pos, params), text_rect(pos, params) if params["bg"] is not None else None, params)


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
