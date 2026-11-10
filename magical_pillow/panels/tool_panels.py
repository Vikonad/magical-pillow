"""Panels shown in the lower half of the left "Tools" dock."""
from __future__ import annotations

import functools
import inspect
import random

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QImage, QPainter
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDoubleSpinBox, QFormLayout, QFrame,
                               QGridLayout, QGroupBox, QHBoxLayout, QLabel, QLineEdit, QPushButton,
                               QScrollArea, QSizePolicy, QSlider, QSpinBox, QStackedWidget, QToolButton,
                               QVBoxLayout, QWidget)

from .. import imageops, jobs
from ..tools import CAP_STYLES, JOIN_STYLES, PEN_STYLES, TOOLS
from ..widgets import ColorButton, ParamSliders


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
def _compose(base: QImage, rect, region: QImage) -> QImage:
    """`base` with `region` pasted at `rect` (safe to call on a worker thread)."""
    img = QImage(base)
    p = QPainter(img)
    p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
    p.drawImage(rect.topLeft(), region)
    p.end()
    return img


class _LayerPreview:
    """A live preview of an operation on the active layer, computed in the background.

    `request(doc, op)` runs `op(region) -> QImage` on the window's preview lane (a worker
    thread, see jobs.py) and, when it's done, shows the active layer with the result via
    `doc.set_preview` (which only changes what the canvas shows, never the layer).
    A result is dropped if a newer request or `clear()` came after it, or if the layer's
    pixels changed meanwhile. `doc.preview` is shared by the Filters, Effects and Colors
    panels, so `clear()` only removes a preview this object made.
    """

    def __init__(self, win):
        self.win = win
        self._gen = 0          # bumped by every request/clear; older results are ignored
        self._shown_on = None  # the document showing our preview, if any

    def request(self, doc, op):
        self._gen += 1
        gen, index, rect = self._gen, doc.active, doc.work_rect()
        base = QImage(doc.layers[index].image)   # shares pixels: free

        def work():                              # worker thread
            return _compose(base, rect, op(base.copy(rect)))

        def done(img):                           # UI thread
            if gen != self._gen or doc.disposed or index >= len(doc.layers):
                return
            if doc.layers[index].image.cacheKey() != base.cacheKey():
                return   # the layer changed; a new request is on its way
            doc.set_preview(index, img)
            self._shown_on = doc

        self.win.preview_lane.submit(work, done)

    def drop_pending(self):
        """Ignore results still being computed, but keep the preview that is shown."""
        self._gen += 1

    def clear(self):
        self._gen += 1
        doc, self._shown_on = self._shown_on, None
        if doc is not None and not doc.disposed and doc.preview is not None:
            doc.set_preview(None)


class _OpListPanel(QWidget):
    """Image operations sorted into groups of same-size buttons.

    Clicking a button selects that operation; its settings (sliders), a Preview check
    box and an Apply button then appear in a fixed area at the top, so they stay in view
    while the list below scrolls. Nothing changes the image until Apply.
    """

    def __init__(self, registry, groups, win, parent=None):
        super().__init__(parent)
        self.win = win
        self.registry = registry
        self.doc = None
        self.current: str | None = None
        self.forms: dict[str, ParamSliders] = {}   # made on first selection, so values are kept
        self.seeds: dict[str, int] = {}            # so the preview and Apply give the same noise
        self.preview = _LayerPreview(win)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # --- settings area (top, doesn't scroll)
        top = QWidget()
        tl = QVBoxLayout(top)
        tl.setContentsMargins(8, 8, 8, 8)
        self.hint = QLabel("Pick one below to see its settings.")
        self.hint.setWordWrap(True)
        self.hint.setEnabled(False)
        tl.addWidget(self.hint)
        self.settings = QWidget()
        sl = QVBoxLayout(self.settings)
        sl.setContentsMargins(0, 0, 0, 0)
        self.name_label = _title("")
        sl.addWidget(self.name_label)
        self.form_stack = QStackedWidget()
        sl.addWidget(self.form_stack)
        self.no_settings = QLabel("No settings.")
        self.no_settings.setEnabled(False)
        self.form_stack.addWidget(self.no_settings)
        row = QHBoxLayout()
        self.preview_box = QCheckBox("Preview")
        self.preview_box.setToolTip("Show the result on the canvas before applying it")
        self.preview_box.toggled.connect(self._schedule_preview)
        apply_btn = QPushButton("Apply")
        apply_btn.setToolTip("Apply to the active layer (inside the selection, if any)")
        apply_btn.clicked.connect(self.apply)
        row.addWidget(self.preview_box)
        row.addWidget(apply_btn, 1)
        sl.addLayout(row)
        self.settings.hide()
        tl.addWidget(self.settings)
        outer.addWidget(top)
        line = QFrame()
        line.setFrameShape(QFrame.Shape.HLine)
        line.setFrameShadow(QFrame.Shadow.Sunken)
        outer.addWidget(line)

        # --- the list of operations (scrolls)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        inner = QWidget()
        body = QVBoxLayout(inner)
        body.setContentsMargins(6, 6, 6, 6)
        self.buttons: dict[str, QPushButton] = {}
        self.button_group = QButtonGroup(self)   # exclusive: one operation selected at a time
        for group, names in imageops.grouped(registry, groups).items():
            box = QGroupBox(group)
            bl = QVBoxLayout(box)
            bl.setSpacing(4)
            for name in names:
                btn = QPushButton(name)
                btn.setCheckable(True)
                btn.clicked.connect(self._button_clicked)
                self.button_group.addButton(btn)
                bl.addWidget(btn)
                self.buttons[name] = btn
            body.addWidget(box)
        body.addStretch(1)
        scroll.setWidget(inner)
        outer.addWidget(scroll, 1)

        self._timer = QTimer(self, singleShot=True, interval=150, timeout=self._update_preview)
        win.document_changed.connect(self.set_document)
        self.set_document(win.doc)

    # ------------------------------------------------------------------ selection
    def _button_clicked(self):
        self.select(next(n for n, b in self.buttons.items() if b is self.sender()))

    def select(self, name: str):
        """Show the settings of operation `name` (also used by the Filters menu)."""
        self.current = name
        self.buttons[name].setChecked(True)
        specs = self.registry[name][1]
        if specs and name not in self.forms:
            form = ParamSliders(specs)
            form.changed.connect(self._schedule_preview)
            self.forms[name] = form
            self.form_stack.addWidget(form)
        self.form_stack.setCurrentWidget(self.forms.get(name, self.no_settings))
        self.name_label.setText(name)
        self.hint.hide()
        self.settings.show()
        self._schedule_preview()

    def params(self) -> dict:
        fn, _specs = self.registry[self.current]
        params = self.forms[self.current].values() if self.current in self.forms else {}
        if "seed" in inspect.signature(fn).parameters:
            params["seed"] = self.seeds.setdefault(self.current, random.getrandbits(32))
        return params

    def apply(self):
        if self.current is None or self.win.doc is None:
            return
        self._timer.stop()
        params = self.params()
        self.win.run_pil_op(self.registry[self.current][0], self.current, params)
        self.seeds.pop(self.current, None)   # new noise next time, like running it again
        # The undo stack changed, so the preview (if on) is recomputed from the new pixels.

    # ------------------------------------------------------------------ preview
    def set_document(self, doc):
        """Follow the current branch: clear our preview on the old one, watch the new one."""
        if self.doc is not None:
            self._clear_preview()
            for sig in (self.doc.layers_changed, self.doc.selection_changed, self.doc.undo_stack.indexChanged):
                try:
                    sig.disconnect(self._schedule_preview)
                except (RuntimeError, TypeError):
                    pass
        self.doc = doc
        if doc is not None:
            # Anything that changes the active layer's pixels goes through the undo stack,
            # so these three cover edits, undo/redo, a new active layer and a new selection.
            for sig in (doc.layers_changed, doc.selection_changed, doc.undo_stack.indexChanged):
                sig.connect(self._schedule_preview)
            self._schedule_preview()

    def _schedule_preview(self, *_):
        if self.preview_box.isChecked() and self.current is not None and self.isVisible():
            self._timer.start()   # debounced: a slider drag doesn't start a job on every step
        else:
            self._timer.stop()
            self._clear_preview()

    def _update_preview(self):
        doc = self.doc
        if doc is None or self.current is None or not self.preview_box.isChecked():
            return
        fn = self.registry[self.current][0]
        # Same function and settings as Apply (jobs.run_op), so the preview is exact.
        self.preview.request(doc, functools.partial(jobs.run_op, fn, params=self.params()))

    def _clear_preview(self):
        self.preview.clear()

    def showEvent(self, e):
        super().showEvent(e)
        self._schedule_preview()

    def hideEvent(self, e):
        # Closing the panel or switching to another tab drops the preview.
        self._timer.stop()
        self._clear_preview()
        super().hideEvent(e)


class FiltersPanel(_OpListPanel):
    def __init__(self, win, parent=None):
        super().__init__(imageops.FILTERS, imageops.FILTER_GROUPS, win, parent)


class EffectsPanel(_OpListPanel):
    def __init__(self, win, parent=None):
        super().__init__(imageops.EFFECTS, imageops.EFFECT_GROUPS, win, parent)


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
        self.preview = _LayerPreview(win)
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
            self.preview.clear()
            return
        self.preview.request(doc, functools.partial(jobs.run_op, imageops.adjust, params=self.params()))

    def apply(self):
        if self.win.doc is None or self.is_default():
            return
        params = self.params()
        self._timer.stop()
        self.win.run_pil_op(imageops.adjust, "Adjust colors", params)
        # Leave the preview on screen until the result arrives (it's computed in the
        # background); adding the undo step replaces it. Only stop results still on the way.
        self.preview.drop_pending()
        self._reset_sliders()

    def reset(self, *_):
        self._reset_sliders()
        self.preview.clear()

    def _reset_sliders(self):
        self._timer.stop()
        for key, _, _, _, default in self.SLIDERS:
            with QSignalBlocker(self.sliders[key]):
                self.sliders[key].setValue(default)
        self._update_labels()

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
