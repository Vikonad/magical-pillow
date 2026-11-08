"""Small reusable widgets."""
from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QColorDialog, QDoubleSpinBox, QFormLayout, QPushButton, QSpinBox,
                               QSizePolicy, QWidget)


class ColorButton(QPushButton):
    """A button that shows a color swatch and opens a color dialog when clicked."""
    color_changed = Signal(QColor)

    def __init__(self, color: QColor | None = None, text: str = "", allow_none: bool = False, parent=None):
        super().__init__(text, parent)
        self._color = QColor(color) if color is not None else None
        self._label = text
        self.allow_none = allow_none
        self.setMinimumHeight(24)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.clicked.connect(self._choose)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._clear)
        self._update_tip()

    def color(self) -> QColor | None:
        return self._color

    def set_color(self, c: QColor | None, emit: bool = False):
        self._color = QColor(c) if c is not None else None
        self._update_tip()
        self.update()
        if emit:
            self.color_changed.emit(self._color if self._color is not None else QColor())

    def _update_tip(self):
        if self._color is None:
            tip = "No color"
        else:
            tip = self._color.name(QColor.NameFormat.HexArgb if self._color.alpha() < 255 else QColor.NameFormat.HexRgb)
        if self.allow_none:
            tip += " — right-click to clear"
        self.setToolTip(tip)

    def _choose(self):
        c = QColorDialog.getColor(self._color or QColor("white"), self, "Choose color",
                                  QColorDialog.ColorDialogOption.ShowAlphaChannel)
        if c.isValid():
            self.set_color(c, emit=True)

    def _clear(self, _pos):
        if self.allow_none:
            self.set_color(None, emit=True)

    def paintEvent(self, e):
        if self._label:
            super().paintEvent(e)
            # draw a small swatch on the left of the label
            p = QPainter(self)
            r = self.rect().adjusted(6, 6, 0, -6)
            r.setWidth(r.height())
            self._paint_swatch(p, r)
            p.end()
        else:
            p = QPainter(self)
            r = self.rect().adjusted(1, 1, -1, -1)
            self._paint_swatch(p, r)
            if self.hasFocus():
                p.setPen(QPen(self.palette().highlight().color(), 1))
                p.drawRect(r.adjusted(0, 0, -1, -1))
            p.end()

    def _paint_swatch(self, p: QPainter, r):
        if self._color is None:
            p.fillRect(r, QColor("white"))
            p.setPen(QPen(QColor("red"), 2))
            p.drawLine(r.bottomLeft(), r.topRight())
        else:
            if self._color.alpha() < 255:
                s = 6
                for y in range(r.top(), r.bottom(), s):
                    for x in range(r.left(), r.right(), s):
                        c = QColor(200, 200, 200) if ((x - r.left()) // s + (y - r.top()) // s) % 2 else QColor(150, 150, 150)
                        p.fillRect(x, y, min(s, r.right() - x + 1), min(s, r.bottom() - y + 1), c)
            p.fillRect(r, self._color)
        p.setPen(QPen(self.palette().mid().color(), 1))
        p.drawRect(r.adjusted(0, 0, -1, -1))


def param_widget(spec):
    """Build a spin box for a (key, label, min, max, default, step) spec."""
    key, label, lo, hi, default, step = spec
    if isinstance(step, float) or isinstance(default, float):
        w = QDoubleSpinBox()
        w.setDecimals(2)
        w.setSingleStep(step)
    else:
        w = QSpinBox()
        w.setSingleStep(step)
    w.setRange(lo, hi)
    w.setValue(default)
    return w


class ParamForm(QWidget):
    def __init__(self, specs, parent=None):
        super().__init__(parent)
        lay = QFormLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        self.widgets = {}
        for spec in specs:
            w = param_widget(spec)
            self.widgets[spec[0]] = w
            lay.addRow(spec[1] + ":", w)

    def values(self) -> dict:
        return {k: w.value() for k, w in self.widgets.items()}
