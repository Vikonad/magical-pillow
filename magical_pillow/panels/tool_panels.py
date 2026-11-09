"""Panels shown in the lower half of the left "Tools" dock."""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QFont, QImage, QPainter
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox, QFormLayout, QFrame,
                               QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QScrollArea, QSizePolicy, QSlider, QSpinBox, QToolButton, QVBoxLayout, QWidget)

from .. import imageops
from ..tools import CAP_STYLES, JOIN_STYLES, PEN_STYLES, TOOLS
from ..widgets import ColorButton, ParamForm


def _title(text: str) -> QLabel:
    lbl = QLabel(text)
    f = lbl.font()
    f.setPointSizeF(f.pointSizeF() * 1.45)
    f.setBold(True)
    lbl.setFont(f)
    return lbl


class _Panel(QScrollArea):
    """Scrollable panel with a bold title, like the reference "Drawing" panel."""

    def __init__(self, title: str, win, parent=None):
        super().__init__(parent)
        self.win = win
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        inner = QWidget()
        self.body = QVBoxLayout(inner)
        self.body.setContentsMargins(6, 6, 6, 6)
        self.body.addWidget(_title(title))
        self.setWidget(inner)

    def finish(self):
        self.body.addStretch(1)


# ---------------------------------------------------------------------------- Drawing
class DrawingPanel(_Panel):
    def __init__(self, win, parent=None):
        super().__init__("Drawing", win, parent)
        t = win.tools

        grid = QGridLayout()
        grid.setSpacing(3)
        self.tool_group = QButtonGroup(self)
        self.tool_group.setExclusive(True)
        for i, (tid, (label, key)) in enumerate(TOOLS.items()):
            b = QToolButton()
            b.setText(label)
            b.setToolTip(f"{label} ({key})")
            b.setCheckable(True)
            b.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            b.setProperty("tool_id", tid)
            self.tool_group.addButton(b)
            grid.addWidget(b, i // 2, i % 2)
        self.tool_group.buttonClicked.connect(lambda b: t.set_tool(b.property("tool_id")))
        self.body.addLayout(grid)

        form = QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        self.color = ColorButton(t.color)
        self.color.color_changed.connect(lambda c: t.set(color=c))
        form.addRow("Color:", self.color)

        self.width_spin = QSpinBox()
        self.width_spin.setRange(1, 500)
        self.width_spin.valueChanged.connect(lambda v: t.set(width=v))
        form.addRow("Width:", self.width_spin)

        self.opacity = QSpinBox()
        self.opacity.setRange(1, 100)
        self.opacity.setSuffix(" %")
        self.opacity.valueChanged.connect(lambda v: t.set(opacity=v))
        form.addRow("Opacity:", self.opacity)

        self.style = QComboBox()
        self.style.addItems(PEN_STYLES)
        self.style.currentTextChanged.connect(self._style_changed)
        form.addRow("Style:", self.style)

        self.dash = QLineEdit()
        self.dash.setPlaceholderText("e.g. 4,2")
        self.dash.setToolTip("Dash/gap lengths in multiples of the pen width (used by Custom Dash)")
        self.dash.textEdited.connect(lambda s: t.set(dash_pattern=s))
        form.addRow("Dash Pattern:", self.dash)

        self.dash_offset = QDoubleSpinBox()
        self.dash_offset.setRange(0, 100)
        self.dash_offset.valueChanged.connect(lambda v: t.set(dash_offset=v))
        form.addRow("Dash Offset:", self.dash_offset)

        self.cap = QComboBox()
        self.cap.addItems(CAP_STYLES)
        self.cap.currentTextChanged.connect(lambda s: t.set(cap=s))
        form.addRow("Cap:", self.cap)

        self.join = QComboBox()
        self.join.addItems(JOIN_STYLES)
        self.join.currentTextChanged.connect(lambda s: t.set(join=s))
        form.addRow("Join:", self.join)

        self.miter = QDoubleSpinBox()
        self.miter.setRange(0.1, 50)
        self.miter.setSingleStep(0.5)
        self.miter.valueChanged.connect(lambda v: t.set(miter_limit=v))
        form.addRow("Miter Limit:", self.miter)

        self.aa = QCheckBox("Antialiasing")
        self.aa.toggled.connect(lambda v: t.set(antialias=v))
        form.addRow("", self.aa)
        self.body.addLayout(form)

        shapes = QGroupBox("Shapes && Fill")
        sf = QFormLayout(shapes)
        self.fill_shapes = QCheckBox("Fill rectangles/ellipses")
        self.fill_shapes.toggled.connect(lambda v: t.set(fill_shapes=v))
        sf.addRow(self.fill_shapes)
        self.fill_color = ColorButton(t.fill_color)
        self.fill_color.color_changed.connect(lambda c: t.set(fill_color=c))
        sf.addRow("Shape fill:", self.fill_color)
        self.tolerance = QSpinBox()
        self.tolerance.setRange(0, 255)
        self.tolerance.setToolTip("Color tolerance of the Fill (bucket) tool")
        self.tolerance.valueChanged.connect(lambda v: t.set(tolerance=v))
        sf.addRow("Fill tolerance:", self.tolerance)
        self.body.addWidget(shapes)

        hint = QLabel("Shift: constrain shapes · Space/middle-drag: pan · Ctrl+wheel: zoom")
        hint.setWordWrap(True)
        hint.setEnabled(False)
        self.body.addWidget(hint)
        self.finish()

        t.changed.connect(self.sync)
        t.tool_changed.connect(self.sync)
        self.sync()

    def _style_changed(self, s):
        self.win.tools.set(style=s)
        self.dash.setEnabled(s == "Custom Dash")

    def sync(self, *_):
        t = self.win.tools
        widgets = [self.width_spin, self.opacity, self.style, self.dash, self.dash_offset, self.cap,
                   self.join, self.miter, self.aa, self.fill_shapes, self.tolerance]
        blockers = [QSignalBlocker(w) for w in widgets]
        self.color.set_color(t.color)
        self.fill_color.set_color(t.fill_color)
        self.width_spin.setValue(t.width)
        self.opacity.setValue(t.opacity)
        self.style.setCurrentText(t.style)
        if self.dash.text() != t.dash_pattern:
            self.dash.setText(t.dash_pattern)
        self.dash.setEnabled(t.style == "Custom Dash")
        self.dash_offset.setValue(t.dash_offset)
        self.cap.setCurrentText(t.cap)
        self.join.setCurrentText(t.join)
        self.miter.setValue(t.miter_limit)
        self.aa.setChecked(t.antialias)
        self.fill_shapes.setChecked(t.fill_shapes)
        self.tolerance.setValue(t.tolerance)
        del blockers
        for b in self.tool_group.buttons():
            b.setChecked(b.property("tool_id") == t.tool)


# ---------------------------------------------------------------------------- Filters / Effects
class _OpListPanel(_Panel):
    """A list of image operations, each with optional parameters and an Apply button."""

    def __init__(self, title, registry, win, parent=None):
        super().__init__(title, win, parent)
        note = QLabel("Applies to the active layer (inside the selection, if any).")
        note.setWordWrap(True)
        note.setEnabled(False)
        self.body.addWidget(note)
        for name, (fn, specs) in registry.items():
            if specs:
                box = QGroupBox(name)
                lay = QVBoxLayout(box)
                form = ParamForm(specs)
                lay.addWidget(form)
                btn = QPushButton("Apply")
                btn.clicked.connect(lambda _=False, n=name, f=fn, fm=form: win.run_pil_op(f, n, fm.values()))
                lay.addWidget(btn)
                self.body.addWidget(box)
            else:
                btn = QPushButton(name)
                btn.clicked.connect(lambda _=False, n=name, f=fn: win.run_pil_op(f, n, {}))
                self.body.addWidget(btn)
        self.finish()


class FiltersPanel(_OpListPanel):
    def __init__(self, win, parent=None):
        super().__init__("Filters", imageops.FILTERS, win, parent)


class EffectsPanel(_OpListPanel):
    def __init__(self, win, parent=None):
        super().__init__("Effects", imageops.EFFECTS, win, parent)


# ---------------------------------------------------------------------------- Colors Manipulation
class ColorsPanel(_Panel):
    SLIDERS = [  # key, label, min, max, default
        ("brightness", "Brightness", 0, 200, 100),
        ("contrast", "Contrast", 0, 200, 100),
        ("saturation", "Saturation", 0, 200, 100),
        ("sharpness", "Sharpness", 0, 300, 100),
        ("hue", "Hue shift", -180, 180, 0),
    ]

    def __init__(self, win, parent=None):
        super().__init__("Colors", win, parent)
        note = QLabel("Live preview on the active layer. Press Apply to keep it.")
        note.setWordWrap(True)
        note.setEnabled(False)
        self.body.addWidget(note)
        form = QFormLayout()
        self.sliders: dict[str, QSlider] = {}
        self.value_labels: dict[str, QLabel] = {}
        for key, label, lo, hi, default in self.SLIDERS:
            s = QSlider(Qt.Orientation.Horizontal)
            s.setRange(lo, hi)
            s.setValue(default)
            val = QLabel()
            val.setMinimumWidth(36)
            s.valueChanged.connect(self._changed)
            row = QHBoxLayout()
            row.addWidget(s, 1)
            row.addWidget(val)
            form.addRow(label + ":", row)
            self.sliders[key] = s
            self.value_labels[key] = val
        self.body.addLayout(form)
        row = QHBoxLayout()
        apply_btn = QPushButton("Apply")
        apply_btn.clicked.connect(self.apply)
        reset_btn = QPushButton("Reset")
        reset_btn.clicked.connect(self.reset)
        row.addWidget(apply_btn)
        row.addWidget(reset_btn)
        self.body.addLayout(row)

        self.body.addWidget(QLabel("Quick adjustments:"))
        for name in ("Auto Contrast", "Equalize", "Grayscale", "Invert", "Sepia"):
            b = QPushButton(name)
            fn = imageops.FILTERS[name][0]
            b.clicked.connect(lambda _=False, n=name, f=fn: win.run_pil_op(f, n, {}))
            self.body.addWidget(b)
        self.finish()

        self._timer = QTimer(self, singleShot=True, interval=80, timeout=self._update_preview)
        self._update_labels()
        win.document_changed.connect(self.reset)

    def params(self) -> dict:
        v = {k: s.value() for k, s in self.sliders.items()}
        return {"brightness": v["brightness"] / 100, "contrast": v["contrast"] / 100,
                "saturation": v["saturation"] / 100, "sharpness": v["sharpness"] / 100, "hue": v["hue"]}

    def is_default(self) -> bool:
        return all(self.sliders[k].value() == d for k, _, _, _, d in self.SLIDERS)

    def _update_labels(self):
        for key, s in self.sliders.items():
            self.value_labels[key].setText(f"{s.value()}°" if key == "hue" else f"{s.value()}%")

    def _changed(self):
        self._update_labels()
        self._timer.start()

    def _update_preview(self):
        doc = self.win.doc
        if doc is None:
            return
        if self.is_default():
            doc.set_preview(None)
            return
        rect = doc.work_rect()
        layer_img = doc.active_layer.image
        region = imageops.pil_to_qimage(imageops.adjust(imageops.qimage_to_pil(layer_img.copy(rect)), **self.params()))
        img = QImage(layer_img)
        p = QPainter(img)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        p.drawImage(rect.topLeft(), region)
        p.end()
        doc.set_preview(doc.active, img)

    def apply(self):
        if self.win.doc is None or self.is_default():
            return
        params = self.params()
        self._timer.stop()
        self.win.run_pil_op(imageops.adjust, "Adjust colors", params)
        self.reset()

    def reset(self, *_):
        self._timer.stop()
        for key, _, _, _, default in self.SLIDERS:
            with QSignalBlocker(self.sliders[key]):
                self.sliders[key].setValue(default)
        self._update_labels()
        doc = self.win.doc
        if doc is not None and doc.preview is not None:
            doc.set_preview(None)

    def hideEvent(self, e):
        self.reset()
        super().hideEvent(e)


# ---------------------------------------------------------------------------- Transformations
class TransformPanel(_Panel):
    def __init__(self, win, parent=None):
        super().__init__("Transformations", win, parent)
        a = win.actions_by_name
        img_box = QGroupBox("Whole image")
        lay = QVBoxLayout(img_box)
        for key in ("rotate_cw", "rotate_ccw", "rotate_180", "flip_image_h", "flip_image_v",
                    "resize_image", "canvas_size", "crop"):
            lay.addWidget(_action_button(a[key]))
        self.body.addWidget(img_box)
        layer_box = QGroupBox("Active layer")
        lay = QVBoxLayout(layer_box)
        for key in ("flip_layer_h", "flip_layer_v", "rotate_layer_180"):
            lay.addWidget(_action_button(a[key]))
        self.body.addWidget(layer_box)
        self.finish()


def _action_button(action) -> QPushButton:
    b = QPushButton(action.text().replace("&", "").rstrip("."))
    b.clicked.connect(action.trigger)
    b.setEnabled(action.isEnabled())
    action.enabledChanged.connect(b.setEnabled)
    return b


# ---------------------------------------------------------------------------- Analysis (cursor)
class CursorInfoPanel(_Panel):
    def __init__(self, win, parent=None):
        super().__init__("Analysis", win, parent)
        form = QFormLayout()
        self.pos = QLabel("—")
        self.swatch = QLabel()
        self.swatch.setFixedHeight(28)
        self.swatch.setAutoFillBackground(True)
        self.rgba = QLabel("—")
        self.hex = QLabel("—")
        self.hsv = QLabel("—")
        self.sel = QLabel("—")
        self.size = QLabel("—")
        mono = QFont("monospace")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        for lbl in (self.pos, self.rgba, self.hex, self.hsv):
            lbl.setFont(mono)
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        form.addRow("Position:", self.pos)
        form.addRow("Color:", self.swatch)
        form.addRow("RGBA:", self.rgba)
        form.addRow("Hex:", self.hex)
        form.addRow("HSV:", self.hsv)
        form.addRow("Image size:", self.size)
        form.addRow("Selection:", self.sel)
        self.body.addLayout(form)
        more = QLabel("See the Analysis tab on the right for the histogram.")
        more.setWordWrap(True)
        more.setEnabled(False)
        self.body.addWidget(more)
        self.finish()
        win.cursor_info.connect(self.update_cursor)
        win.document_changed.connect(self._doc_changed)
        self._doc = None
        self._doc_changed(win.doc)

    def update_cursor(self, pt, color):
        if pt is None:
            self.pos.setText("—")
            return
        self.pos.setText(f"{pt.x()}, {pt.y()}")
        self.rgba.setText(f"{color.red()}, {color.green()}, {color.blue()}, {color.alpha()}")
        self.hex.setText(color.name(color.NameFormat.HexArgb))
        h, s, v = color.hsvHue(), color.hsvSaturation(), color.value()
        self.hsv.setText(f"{max(h, 0)}°, {s * 100 // 255}%, {v * 100 // 255}%")
        self.swatch.setStyleSheet(f"background: rgba({color.red()},{color.green()},{color.blue()},{color.alpha()});"
                                  "border: 1px solid palette(mid);")

    def _doc_changed(self, doc):
        if self._doc is not None:
            for sig in (self._doc.selection_changed, self._doc.size_changed):
                try:
                    sig.disconnect(self._refresh)
                except (RuntimeError, TypeError):
                    pass
        self._doc = doc
        if doc is not None:
            doc.selection_changed.connect(self._refresh)
            doc.size_changed.connect(self._refresh)
        self._refresh()

    def _refresh(self):
        d = self._doc
        if d is None:
            self.size.setText("—")
            self.sel.setText("—")
            return
        self.size.setText(f"{d.width} × {d.height}")
        s = d.selection
        self.sel.setText("none" if s is None else f"{s.width()} × {s.height()} at {s.x()}, {s.y()}")


# ---------------------------------------------------------------------------- Utility
class UtilityPanel(_Panel):
    def __init__(self, win, parent=None):
        super().__init__("Utility", win, parent)
        a = win.actions_by_name
        # One button per row, like the Transformations panel. Two per row needed ~310 px
        # ("Paste as New Layer", "Import Image as Layer…"), wider than the dock (~246 px),
        # so the buttons were cut off and a horizontal scrollbar appeared.
        view = QGroupBox("View")
        lay = QVBoxLayout(view)
        for key in ("zoom_in", "zoom_out", "zoom_fit", "zoom_100"):
            lay.addWidget(_action_button(a[key]))
        grid = QCheckBox("Show pixel grid")  # short, so it fits the dock width
        grid.setToolTip("Show a grid between pixels when zoomed in to 800% or more")
        grid.setChecked(True)
        grid.toggled.connect(win.set_pixel_grid)
        lay.addWidget(grid)
        self.body.addWidget(view)

        edit = QGroupBox("Selection && Clipboard")
        lay = QVBoxLayout(edit)
        for key in ("select_all", "deselect", "copy", "cut", "paste", "clear"):
            lay.addWidget(_action_button(a[key]))
        self.body.addWidget(edit)

        layer = QGroupBox("Layers")
        lay = QVBoxLayout(layer)
        for key in ("merge_down", "flatten", "import_layer", "duplicate_layer"):
            lay.addWidget(_action_button(a[key]))
        self.body.addWidget(layer)
        self.finish()


class PlaceholderPanel(_Panel):
    def __init__(self, title, text, win, parent=None):
        super().__init__(title, win, parent)
        lbl = QLabel(text)
        lbl.setWordWrap(True)
        lbl.setEnabled(False)
        self.body.addWidget(lbl)
        self.finish()
