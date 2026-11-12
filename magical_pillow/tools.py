"""Shared tool selection and settings (pen, shapes, fill, text)."""
from __future__ import annotations

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtGui import QColor, QFont, QPen

# id -> (label, shortcut)
TOOLS = {
    "brush": ("Brush", "B"),
    "eraser": ("Eraser", "E"),
    "line": ("Line", "L"),
    "rect": ("Rectangle", "R"),
    "ellipse": ("Ellipse", "O"),
    "fill": ("Fill", "G"),
    "picker": ("Picker", "I"),
    "text": ("Text", "T"),
    "select": ("Select", "M"),
    "move": ("Move", "V"),
    "pan": ("Pan", "H"),
}

# The panel that has to be open for a tool to work on the canvas (None = always works).
# You pick tools in the Drawing panel, and type text in the Text panel, so you can't draw
# or write while that panel is closed. Pan and Move don't need a panel.
TOOL_PANEL = {tid: "Drawing" for tid in TOOLS} | {"text": "Text", "pan": None, "move": None}

PEN_STYLES = {
    "Solid": Qt.PenStyle.SolidLine,
    "Dash": Qt.PenStyle.DashLine,
    "Dot": Qt.PenStyle.DotLine,
    "Dash Dot": Qt.PenStyle.DashDotLine,
    "Dash Dot Dot": Qt.PenStyle.DashDotDotLine,
    "Custom Dash": Qt.PenStyle.CustomDashLine,
}
CAP_STYLES = {
    "Flat": Qt.PenCapStyle.FlatCap,
    "Square": Qt.PenCapStyle.SquareCap,
    "Round": Qt.PenCapStyle.RoundCap,
}
JOIN_STYLES = {
    "Miter": Qt.PenJoinStyle.MiterJoin,
    "Bevel": Qt.PenJoinStyle.BevelJoin,
    "Round": Qt.PenJoinStyle.RoundJoin,
    "SVG Miter": Qt.PenJoinStyle.SvgMiterJoin,
}


class ToolState(QObject):
    changed = Signal()
    tool_changed = Signal(str)

    def __init__(self):
        super().__init__()
        self.tool = "brush"
        # Names of the panels that are open right now (set by MainWindow); see TOOL_PANEL.
        self.open_panels: set[str] = set()
        # pen
        self.color = QColor("black")
        self.width = 11
        self.opacity = 100  # percent
        self.style = "Solid"
        self.dash_pattern = "4,2"
        self.dash_offset = 0.0
        self.cap = "Round"
        self.join = "Round"
        self.miter_limit = 2.0
        self.antialias = True
        # shapes / fill
        self.fill_shapes = False
        self.fill_color = QColor("white")
        self.tolerance = 32
        # text
        self.font_family = QFont().family()
        self.font_size = 24
        self.bold = False
        self.italic = False
        self.underline = False
        self.text_color = QColor("black")
        self.text_bg: QColor | None = None
        self.text = ""

    def set(self, **kwargs):
        for k, v in kwargs.items():
            if not hasattr(self, k):
                raise AttributeError(k)
            setattr(self, k, v)
        self.changed.emit()

    def set_tool(self, tool: str):
        if tool != self.tool:
            self.tool = tool
            self.tool_changed.emit(tool)

    def set_panel_open(self, name: str, is_open: bool):
        """Record that a panel was opened or closed. Emits `changed`, so canvases update
        their cursor."""
        if (name in self.open_panels) != is_open:
            if is_open:
                self.open_panels.add(name)
            else:
                self.open_panels.discard(name)
            self.changed.emit()

    def needed_panel(self) -> str | None:
        """The panel the current tool needs that is closed, or None if the tool works."""
        panel = TOOL_PANEL[self.tool]
        return panel if panel is not None and panel not in self.open_panels else None

    def paint_color(self) -> QColor:
        c = QColor(self.color)
        c.setAlphaF(c.alphaF() * self.opacity / 100)
        return c

    def make_pen(self, eraser: bool = False) -> QPen:
        pen = QPen(QColor(0, 0, 0, 255) if eraser else self.paint_color())
        pen.setWidthF(self.width)
        pen.setCapStyle(CAP_STYLES[self.cap])
        pen.setJoinStyle(JOIN_STYLES[self.join])
        pen.setMiterLimit(self.miter_limit)
        if not eraser:
            style = PEN_STYLES[self.style]
            if style == Qt.PenStyle.CustomDashLine:
                pattern = self.parse_dash_pattern()
                if pattern:
                    pen.setDashPattern(pattern)
            else:
                pen.setStyle(style)
            pen.setDashOffset(self.dash_offset)
        return pen

    def parse_dash_pattern(self) -> list[float]:
        try:
            vals = [float(v) for v in self.dash_pattern.replace(" ", ",").split(",") if v.strip()]
        except ValueError:
            return []
        vals = [v for v in vals if v > 0]
        if len(vals) % 2:
            vals = vals * 2
        return vals

    def make_font(self) -> QFont:
        f = QFont(self.font_family)
        f.setPixelSize(max(1, int(self.font_size)))
        f.setBold(self.bold)
        f.setItalic(self.italic)
        f.setUnderline(self.underline)
        return f
