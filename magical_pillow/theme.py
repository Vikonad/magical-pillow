"""The app's look: the Fusion style with our own light and dark palettes.

Why Fusion everywhere: the pip PySide6 has no Breeze style, and Windows/macOS would
otherwise each get their native style. One style on every system means one look to
test, and our own drawing (layer rows, eye icons, the canvas border) only has to fit
one set of colors. The palette follows the system's light/dark setting, also when the
user changes it while the app is running.

`AppStyle` is a thin `QProxyStyle` on top of Fusion. It only replaces the things
Fusion draws badly here (the tab close button, which Fusion takes from the icon theme
and which showed up as a red square on KDE).
"""
from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QPainter, QPalette, QPen
from PySide6.QtWidgets import QApplication, QProxyStyle, QStyle

# Purple accent, matching the app icon.
_DARK = {
    "Window": "#2b2d31", "WindowText": "#e3e4e6",
    "Base": "#1e1f22", "AlternateBase": "#26282c",
    "ToolTipBase": "#3a3c42", "ToolTipText": "#e3e4e6",
    "PlaceholderText": "#8b8e95",
    "Text": "#e3e4e6",
    "Button": "#36383d", "ButtonText": "#e3e4e6",
    "BrightText": "#ff6b6b",
    "Light": "#4a4d54", "Midlight": "#3e4046", "Mid": "#2c2e33", "Dark": "#18191c", "Shadow": "#000000",
    "Highlight": "#7c55d1", "HighlightedText": "#ffffff", "Accent": "#7c55d1",
    "Link": "#ae92ff", "LinkVisited": "#c6b0ff",
}
_DARK_DISABLED = {"WindowText": "#6c6f76", "Text": "#6c6f76", "ButtonText": "#6c6f76",
                  "Highlight": "#4a4c53", "HighlightedText": "#a0a2a8", "PlaceholderText": "#56585e"}

_LIGHT = {
    "Window": "#eeeff1", "WindowText": "#1d1e21",
    "Base": "#ffffff", "AlternateBase": "#f4f5f6",
    "ToolTipBase": "#ffffff", "ToolTipText": "#1d1e21",
    "PlaceholderText": "#7d8087",
    "Text": "#1d1e21",
    "Button": "#e4e6e9", "ButtonText": "#1d1e21",
    "BrightText": "#d42020",
    "Light": "#ffffff", "Midlight": "#f3f4f6", "Mid": "#c3c6cc", "Dark": "#9b9ea5", "Shadow": "#55575c",
    "Highlight": "#6b42c4", "HighlightedText": "#ffffff", "Accent": "#6b42c4",
    "Link": "#5a32b8", "LinkVisited": "#7a52cc",
}
_LIGHT_DISABLED = {"WindowText": "#a2a5ab", "Text": "#a2a5ab", "ButtonText": "#a2a5ab",
                   "Highlight": "#c8cad0", "HighlightedText": "#f4f4f4", "PlaceholderText": "#b8bbc0"}


def make_palette(dark: bool) -> QPalette:
    """Build the light or dark palette from the color tables above."""
    pal = QPalette()
    colors, disabled = (_DARK, _DARK_DISABLED) if dark else (_LIGHT, _LIGHT_DISABLED)
    for role_name, value in colors.items():
        pal.setColor(getattr(QPalette.ColorRole, role_name), QColor(value))
    for role_name, value in disabled.items():
        pal.setColor(QPalette.ColorGroup.Disabled, getattr(QPalette.ColorRole, role_name), QColor(value))
    return pal


def is_dark() -> bool:
    """True when the system asks for dark colors. Unknown (some Linux desktops, older
    Windows) counts as light."""
    return QGuiApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark


class AppStyle(QProxyStyle):
    """Fusion, plus our own tab close button."""

    def __init__(self):
        super().__init__("Fusion")

    def drawPrimitive(self, element, option, painter, widget=None):
        if element == QStyle.PrimitiveElement.PE_IndicatorTabClose:
            self._draw_tab_close(option, painter)
            return
        super().drawPrimitive(element, option, painter, widget)

    @staticmethod
    def _draw_tab_close(option, painter: QPainter):
        """A plain × in the text color; a soft round background while hovered/pressed.

        Qt sets State_Raised while the mouse is over the button and State_Sunken while it
        is pressed. On tabs that aren't current the × is fainter, like their text.
        """
        pal = option.palette
        state = option.state
        r = QRectF(option.rect).adjusted(1, 1, -1, -1)
        side = min(r.width(), r.height())
        box = QRectF(0, 0, side, side)
        box.moveCenter(r.center())
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        hovered = bool(state & QStyle.StateFlag.State_Raised)
        pressed = bool(state & QStyle.StateFlag.State_Sunken)
        if hovered or pressed:
            bg = QColor(pal.color(QPalette.ColorRole.WindowText))
            bg.setAlphaF(0.28 if pressed else 0.16)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(bg)
            painter.drawRoundedRect(box, 3, 3)
        color = QColor(pal.color(QPalette.ColorRole.WindowText))
        if not (state & QStyle.StateFlag.State_Selected) and not hovered:
            color.setAlphaF(0.6)
        pen = QPen(color, max(1.3, side / 10))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        d = side * 0.22   # half the size of the ×
        c = box.center()
        painter.drawLine(QPointF(c.x() - d, c.y() - d), QPointF(c.x() + d, c.y() + d))
        painter.drawLine(QPointF(c.x() - d, c.y() + d), QPointF(c.x() + d, c.y() - d))
        painter.restore()


_style = None   # keep a Python reference; QApplication.setStyle() takes ownership in C++


def apply_theme(app: QApplication):
    """Set the style and the palette, and follow the system's light/dark changes."""
    global _style
    _style = AppStyle()
    app.setStyle(_style)
    _apply_palette()
    # A module-level function (not a lambda capturing a window): see "Memory management".
    app.styleHints().colorSchemeChanged.connect(_apply_palette)


def _apply_palette(*_):
    QApplication.setPalette(make_palette(is_dark()))
