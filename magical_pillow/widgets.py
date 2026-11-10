"""Small reusable widgets."""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (QColorDialog, QComboBox, QDoubleSpinBox, QFormLayout, QHBoxLayout,
                               QPushButton, QSizePolicy, QSlider, QSpinBox, QWidget)


class ColorButton(QPushButton):
    """A button that shows a color swatch and opens a color dialog when clicked."""
    color_changed = Signal(QColor)

    def __init__(self, color: QColor | None = None, text: str = "", allow_none: bool = False, parent=None,
                 alpha: bool = True):
        super().__init__(text, parent)
        self._color = QColor(color) if color is not None else None
        self._label = text
        self.allow_none = allow_none
        self.alpha = alpha            # offer the alpha channel in the color dialog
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
        opts = QColorDialog.ColorDialogOption.ShowAlphaChannel if self.alpha else QColorDialog.ColorDialogOption(0)
        c = QColorDialog.getColor(self._color or QColor("white"), self, "Choose color", opts)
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
    """Build a spin box for a numeric (key, label, min, max, default, step) spec."""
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


def spec_default(spec):
    """The default value of any kind of parameter spec (see ParamSliders)."""
    if spec[2] == "color":
        return spec[3]
    return spec[4]


class ParamSliders(QWidget):
    """One row per parameter of a filter, built from its specs. Three kinds:

    - number: (key, label, min, max, default, step) → a slider and a spin box that stay
      in sync (slider for dragging, spin box for typing an exact value);
    - color:  (key, label, "color", "#rrggbb") → a color button; the value is "#rrggbb";
    - choice: (key, label, "choice", [options…], default) → a drop-down; the value is the
      chosen text.

    Values are plain numbers and strings, so they can be copied into the undo history and
    sent to a helper process as they are. `changed` fires on every edit (used to refresh
    the filter preview).
    """
    changed = Signal()

    def __init__(self, specs, parent=None):
        super().__init__(parent)
        lay = QFormLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.widgets = {}
        self._get, self._set = {}, {}       # key -> read / write the widget's value
        self.defaults = {spec[0]: spec_default(spec) for spec in specs}
        for spec in specs:
            key, label = spec[0], spec[1]
            if spec[2] == "color":
                w = ColorButton(QColor(spec[3]), alpha=False)
                w.color_changed.connect(self._emit_changed)
                self._get[key] = lambda w=w: w.color().name()
                self._set[key] = lambda v, w=w: w.set_color(QColor(v), emit=True)
                lay.addRow(label + ":", w)
            elif spec[2] == "choice":
                w = QComboBox()
                w.addItems(spec[3])
                w.setCurrentText(spec[4])
                w.currentTextChanged.connect(self._emit_changed)
                self._get[key] = w.currentText
                self._set[key] = w.setCurrentText
                lay.addRow(label + ":", w)
            else:
                lo, hi, default, step = spec[2:]
                w = param_widget(spec)
                w.setFixedWidth(w.sizeHint().width())
                slider = QSlider(Qt.Orientation.Horizontal)
                # The slider works in whole "steps" from the minimum, so float parameters
                # (radius 0.5..50 in steps of 0.5) get a slider position for every allowed value.
                slider.setRange(0, round((hi - lo) / step))
                slider.setValue(round((default - lo) / step))
                slider.valueChanged.connect(lambda v, sp=w, lo=lo, st=step: sp.setValue(lo + v * st))
                w.valueChanged.connect(lambda v, sl=slider, lo=lo, st=step: self._spin_moved(sl, v, lo, st))
                row = QHBoxLayout()
                row.addWidget(slider, 1)
                row.addWidget(w)
                lay.addRow(label + ":", row)
                self._get[key] = w.value
                self._set[key] = w.setValue
            self.widgets[key] = w

    def _spin_moved(self, slider, value, lo, step):
        with QSignalBlocker(slider):   # don't bounce back and round the typed value
            slider.setValue(round((value - lo) / step))
        self.changed.emit()

    def _emit_changed(self, *_):
        self.changed.emit()

    def values(self) -> dict:
        return {k: get() for k, get in self._get.items()}

    def set_value(self, key, value):
        self._set[key](value)

    def reset(self):
        """Put every parameter back to its default (one `changed` signal per change)."""
        for key, default in self.defaults.items():
            if self._get[key]() != default:
                self._set[key](default)
