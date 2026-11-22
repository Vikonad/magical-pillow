"""Dialogs: New Project, Canvas Properties (canvas size, resize image, canvas color),
Recover Projects (after a crash), Preferences."""
from __future__ import annotations

import math
from dataclasses import dataclass

from PySide6.QtCore import QRectF, QSignalBlocker, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import (QButtonGroup, QCheckBox, QComboBox, QDialog, QDialogButtonBox,
                               QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget,
                               QListWidgetItem, QMessageBox, QPushButton, QSizePolicy, QSpinBox,
                               QVBoxLayout, QWidget, QColorDialog, QGroupBox)

from .settings import Preferences
from .widgets import ColorButton

MAX_SIDE = 30000


# ---------------------------------------------------------------------------- presets
def _ratio_text(w: int, h: int) -> str:
    g = math.gcd(w, h) or 1
    a, b = w // g, h // g
    if a > 50 or b > 50:  # not a "nice" ratio: show a decimal instead
        return f"{w / h:.2f}:1"
    return f"{a}:{b}"


DISPLAY = {
    "16:9 (Widescreen)": [(854, 480, "FWVGA/480p"), (1280, 720, "HD/720p"), (1600, 900, "HD+"),
                          (1920, 1080, "Full HD/1080p"), (2560, 1440, "QHD/1440p"), (3840, 2160, "4K UHD")],
    "16:10 (Widescreen)": [(1280, 800, "WXGA"), (1440, 900, "WXGA+"), (1680, 1050, "WSXGA+"),
                           (1920, 1200, "WUXGA"), (2560, 1600, "WQXGA")],
    "4:3 (Standard)": [(640, 480, "VGA"), (800, 600, "SVGA"), (1024, 768, "XGA"), (1600, 1200, "UXGA")],
    "21:9 (Ultrawide)": [(2560, 1080, "UW-FHD"), (3440, 1440, "UWQHD"), (5120, 2160, "UW5K")],
    "32:9 (Super ultrawide)": [(3840, 1080, "DFHD"), (5120, 1440, "DQHD")],
    "1:1 (Square)": [(512, 512, "Icon"), (1080, 1080, "Social post"), (2048, 2048, "Large")],
    "9:16 (Vertical)": [(720, 1280, "HD vertical"), (1080, 1920, "Stories/Reels"), (1440, 2560, "QHD vertical")],
}

# name -> (width, height) in inches
PAPER = {
    "A5 (148 × 210 mm)": (148 / 25.4, 210 / 25.4),
    "A4 (210 × 297 mm)": (210 / 25.4, 297 / 25.4),
    "A3 (297 × 420 mm)": (297 / 25.4, 420 / 25.4),
    "Letter (8.5 × 11 in)": (8.5, 11),
    "Legal (8.5 × 14 in)": (8.5, 14),
    "Tabloid (11 × 17 in)": (11, 17),
    "Photo 4 × 6 in": (4, 6),
    "Photo 5 × 7 in": (5, 7),
    "Postcard (A6)": (105 / 25.4, 148 / 25.4),
}
DPI = [(72, "Screen"), (150, "Draft"), (300, "Print quality"), (600, "High quality")]

PHOTO = {
    "3:2 (35mm / DSLR)": (3, 2),
    "4:3 (Micro Four Thirds)": (4, 3),
    "1:1 (Square)": (1, 1),
    "16:9 (Widescreen)": (16, 9),
    "5:4 (Large format)": (5, 4),
    "7:5 (5×7 print)": (7, 5),
}
MEGAPIXELS = [2, 6, 12, 24, 45]


@dataclass
class Category:
    title: str
    field1: str
    field2: str
    options1: list[str]
    default1: str
    has_orientation: bool


CATEGORIES = {
    "Display": Category("New Project For Display", "Aspect ratio:", "Resolution:", list(DISPLAY),
                        "16:9 (Widescreen)", False),
    "Printing": Category("New Project For Printing", "Paper size:", "Resolution:", list(PAPER),
                         "A4 (210 × 297 mm)", True),
    "Photography": Category("New Project For Photography", "Aspect ratio:", "Resolution:", list(PHOTO),
                            "3:2 (35mm / DSLR)", True),
}


def resolutions(category: str, opt1: str, portrait: bool):
    """Return [(label, (w, h))] for the second combo box."""
    out = []
    if category == "Display":
        for w, h, name in DISPLAY[opt1]:
            out.append((f"{w}x{h} ({name})", (w, h)))
    elif category == "Printing":
        wi, hi = PAPER[opt1]
        if not portrait:
            wi, hi = hi, wi
        for dpi, name in DPI:
            w, h = round(wi * dpi), round(hi * dpi)
            out.append((f"{dpi} DPI – {name} ({w}x{h})", (w, h)))
    else:
        a, b = PHOTO[opt1]
        if portrait:
            a, b = b, a
        for mp in MEGAPIXELS:
            w = round(math.sqrt(mp * 1e6 * a / b))
            w -= w % a  # make it divide evenly into the ratio
            h = w * b // a
            out.append((f"{w}x{h} ({mp} MP)", (w, h)))
    return out


DEFAULT_RES = {"Display": "1280x720", "Printing": "300 DPI", "Photography": "6000x4000"}


# ---------------------------------------------------------------------------- preview
class AspectPreview(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.w, self.h, self.label = 16, 9, "16:9"
        self.bg: QColor | None = QColor("white")
        self.setMinimumSize(240, 180)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def set_size(self, w, h, label):
        self.w, self.h, self.label = max(1, w), max(1, h), label
        self.update()

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        avail = QRectF(self.rect()).adjusted(12, 12, -12, -12)
        scale = min(avail.width() / self.w, avail.height() / self.h)
        rw, rh = self.w * scale, self.h * scale
        r = QRectF(avail.center().x() - rw / 2, avail.center().y() - rh / 2, rw, rh)
        p.fillRect(r, QColor("#add8e6"))
        p.setPen(QPen(QColor("blue"), 3))
        p.drawRect(r)
        f = QFont(self.font())
        f.setBold(True)
        f.setPixelSize(max(10, int(min(rh * 0.18, rw * 0.14))))
        p.setFont(f)
        p.setPen(QColor("black"))
        p.drawText(r.adjusted(0, 0, 0, -f.pixelSize() * 0.6), Qt.AlignmentFlag.AlignCenter, self.label)
        f2 = QFont(self.font())
        f2.setPixelSize(max(9, f.pixelSize() // 3))
        p.setFont(f2)
        p.setPen(QColor(30, 30, 60))
        p.drawText(r.adjusted(0, f.pixelSize() * 1.1, 0, 0), Qt.AlignmentFlag.AlignCenter, f"{self.w} × {self.h} px")
        p.end()


# ---------------------------------------------------------------------------- New Project
class NewProjectDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("New Project")
        self.resize(820, 440)
        self.category = "Display"
        self._custom_bg = QColor("white")

        root = QHBoxLayout(self)

        # Left: category buttons
        left = QVBoxLayout()
        self.cat_group = QButtonGroup(self)
        for name in CATEGORIES:
            b = QPushButton(name)
            b.setCheckable(True)
            b.setMinimumWidth(96)
            self.cat_group.addButton(b)
            left.addWidget(b)
            b.clicked.connect(lambda _=False, n=name: self.set_category(n))
        left.addStretch(1)
        root.addLayout(left)

        line = QFrame()
        line.setFrameShape(QFrame.Shape.VLine)
        line.setLineWidth(2)
        root.addWidget(line)

        # Right: title, form, preview
        right = QVBoxLayout()
        self.title = QLabel()
        f = self.title.font()
        f.setPointSizeF(f.pointSizeF() * 1.8)
        f.setBold(True)
        self.title.setFont(f)
        right.addWidget(self.title)
        right.addSpacing(16)

        content = QHBoxLayout()
        form = QVBoxLayout()
        form.addWidget(QLabel("Name:"))
        self.name = QLineEdit()
        self.name.setPlaceholderText("Project Name")
        form.addWidget(self.name)

        self.label1 = QLabel()
        form.addWidget(self.label1)
        self.combo1 = QComboBox()
        self.combo1.currentTextChanged.connect(lambda _: self._fill_resolutions())
        form.addWidget(self.combo1)

        self.orient_label = QLabel("Orientation:")
        form.addWidget(self.orient_label)
        self.orientation = QComboBox()
        self.orientation.addItems(["Landscape", "Portrait"])
        self.orientation.currentIndexChanged.connect(lambda _: self._fill_resolutions(keep_index=True))
        form.addWidget(self.orientation)

        self.label2 = QLabel()
        form.addWidget(self.label2)
        self.combo2 = QComboBox()
        self.combo2.currentIndexChanged.connect(self._resolution_chosen)
        form.addWidget(self.combo2)

        size_row = QHBoxLayout()
        self.w_spin = QSpinBox()
        self.h_spin = QSpinBox()
        for s in (self.w_spin, self.h_spin):
            s.setRange(1, MAX_SIDE)
            s.setSuffix(" px")
            s.valueChanged.connect(self._size_edited)
        size_row.addWidget(self.w_spin, 1)
        size_row.addWidget(QLabel("×"))
        size_row.addWidget(self.h_spin, 1)
        form.addWidget(QLabel("Size:"))
        form.addLayout(size_row)

        form.addWidget(QLabel("Canvas color:"))
        self.bg = QComboBox()
        self.bg.addItems(["White", "Transparent", "Black", "Custom…"])
        self.bg.activated.connect(self._bg_chosen)
        form.addWidget(self.bg)

        form.addStretch(1)
        self.create_btn = QPushButton("Create Project")
        self.create_btn.setDefault(True)
        self.create_btn.clicked.connect(self.accept)
        form.addWidget(self.create_btn)

        form_w = QWidget()
        form_w.setLayout(form)
        form_w.setFixedWidth(300)
        content.addWidget(form_w)
        content.addSpacing(24)
        self.preview = AspectPreview()
        content.addWidget(self.preview, 1)
        right.addLayout(content, 1)
        root.addLayout(right, 1)

        self.cat_group.buttons()[0].setChecked(True)
        self.set_category("Display")

    # ------------------------------------------------------------------
    def set_category(self, name: str):
        self.category = name
        cat = CATEGORIES[name]
        for b in self.cat_group.buttons():
            b.setChecked(b.text() == name)
        self.title.setText(cat.title)
        self.label1.setText(cat.field1)
        self.label2.setText(cat.field2)
        self.orient_label.setVisible(cat.has_orientation)
        self.orientation.setVisible(cat.has_orientation)
        with QSignalBlocker(self.orientation):
            self.orientation.setCurrentIndex(1 if name == "Printing" else 0)
        with QSignalBlocker(self.combo1):
            self.combo1.clear()
            self.combo1.addItems(cat.options1)
            self.combo1.setCurrentText(cat.default1)
        self._fill_resolutions()

    def _fill_resolutions(self, keep_index: bool = False):
        opt1 = self.combo1.currentText()
        if not opt1:
            return
        portrait = self.orientation.currentIndex() == 1
        items = resolutions(self.category, opt1, portrait)
        prev = self.combo2.currentIndex()
        with QSignalBlocker(self.combo2):
            self.combo2.clear()
            for label, size in items:
                self.combo2.addItem(label, size)
            self.combo2.addItem("Custom", None)
            idx = next((i for i, (label, _) in enumerate(items) if label.startswith(DEFAULT_RES[self.category])), 0)
            if keep_index and 0 <= prev < len(items):
                idx = prev
            self.combo2.setCurrentIndex(idx)
        self._resolution_chosen()

    def _resolution_chosen(self, *_):
        size = self.combo2.currentData()
        if size is not None:
            with QSignalBlocker(self.w_spin), QSignalBlocker(self.h_spin):
                self.w_spin.setValue(size[0])
                self.h_spin.setValue(size[1])
        self._update_preview()

    def _size_edited(self, _):
        current = self.combo2.currentData()
        if current != (self.w_spin.value(), self.h_spin.value()):
            with QSignalBlocker(self.combo2):
                self.combo2.setCurrentIndex(self.combo2.count() - 1)  # "Custom"
        self._update_preview()

    def _update_preview(self):
        w, h = self.w_spin.value(), self.h_spin.value()
        if self.category == "Printing" and self.combo2.currentData() is not None:
            label = self.combo1.currentText().split(" (")[0]
        else:
            label = _ratio_text(w, h)
        self.preview.set_size(w, h, label)

    def _bg_chosen(self, idx):
        if self.bg.itemText(idx).startswith("Custom"):
            c = QColorDialog.getColor(self._custom_bg, self, "Canvas color")
            if c.isValid():
                self._custom_bg = c
                self.bg.setItemText(idx, f"Custom ({c.name()})")

    # ------------------------------------------------------------------ result
    def project_name(self) -> str:
        return self.name.text().strip() or "Untitled"

    def project_size(self) -> tuple[int, int]:
        return self.w_spin.value(), self.h_spin.value()

    def background(self) -> QColor | None:
        t = self.bg.currentText()
        if t == "Transparent":
            return None
        if t == "Black":
            return QColor("black")
        if t.startswith("Custom"):
            return QColor(self._custom_bg)
        return QColor("white")


# ---------------------------------------------------------------------------- canvas properties
class CanvasDialog(QDialog):
    """Canvas Properties: the size of the image and the canvas fill color.

    Changing the size either *scales* the whole image (Resize Image) or only changes the
    frame (Canvas Size): then the layers stay as they are, the anchor says where, and
    pixels that fall outside the canvas are kept, just not shown.
    """
    ANCHORS = {"Top left": (0, 0), "Top": (0.5, 0), "Top right": (1, 0),
               "Left": (0, 0.5), "Center": (0.5, 0.5), "Right": (1, 0.5),
               "Bottom left": (0, 1), "Bottom": (0.5, 1), "Bottom right": (1, 1)}

    def __init__(self, w: int, h: int, color: QColor | None, scale: bool = False, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Canvas Properties")
        self.orig = (w, h)
        self.orig_color = QColor(color) if color is not None else None
        lay = QFormLayout(self)
        self.w_spin = QSpinBox()
        self.h_spin = QSpinBox()
        for sp, v in ((self.w_spin, w), (self.h_spin, h)):
            sp.setRange(1, MAX_SIDE)
            sp.setSuffix(" px")
            sp.setValue(v)
        self.keep = QCheckBox("Keep aspect ratio")
        self.keep.setChecked(scale)
        self.w_spin.valueChanged.connect(lambda v: self._linked(self.h_spin, v * h / w))
        self.h_spin.valueChanged.connect(lambda v: self._linked(self.w_spin, v * w / h))
        lay.addRow("Width:", self.w_spin)
        lay.addRow("Height:", self.h_spin)
        lay.addRow("", self.keep)

        self.scale = QCheckBox("Scale the image to the new size")
        self.scale.setToolTip("On: every layer is stretched to fit (Resize Image).\n"
                              "Off: only the canvas changes; the layers stay where they are (Canvas Size).")
        self.scale.setChecked(scale)
        lay.addRow("", self.scale)
        self.anchor = QComboBox()
        self.anchor.addItems(self.ANCHORS)
        self.anchor.setCurrentText("Center")
        self.anchor.setToolTip("Where the current image stays when the canvas gets bigger or smaller")
        lay.addRow("Anchor:", self.anchor)
        self.scale.toggled.connect(lambda on: self.anchor.setEnabled(not on))
        self.anchor.setEnabled(not scale)

        color_row = QHBoxLayout()
        self.transparent = QCheckBox("Transparent")
        self.color_btn = ColorButton(color if color is not None else QColor("white"), alpha=True)
        self.transparent.toggled.connect(lambda on: self.color_btn.setEnabled(not on))
        self.transparent.setChecked(color is None)
        self.color_btn.setEnabled(color is not None)
        color_row.addWidget(self.transparent)
        color_row.addWidget(self.color_btn, 1)
        lay.addRow("Fill color:", color_row)

        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addRow(bb)

    def _linked(self, other: QSpinBox, value: float):
        if self.keep.isChecked():
            with QSignalBlocker(other):
                other.setValue(max(1, round(value)))

    def chosen_size(self) -> tuple[int, int]:
        return self.w_spin.value(), self.h_spin.value()

    def size_changed(self) -> bool:
        return self.chosen_size() != self.orig

    def scale_image(self) -> bool:
        return self.scale.isChecked()

    def anchor_xy(self) -> tuple[float, float]:
        return self.ANCHORS[self.anchor.currentText()]

    def chosen_color(self) -> QColor | None:
        return None if self.transparent.isChecked() else QColor(self.color_btn.color())


# ---------------------------------------------------------------------------- crash recovery
class RecoveryDialog(QDialog):
    """Shown at start when an earlier run didn't quit normally and left autosaved
    projects. Lists them with check boxes; the user restores the checked ones, deletes
    all of them, or decides later (they're offered again next time).

    After exec(): `choice` is "restore", "discard" or "later"; `chosen()` the checked entries.
    """

    def __init__(self, entries, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Recover Projects")
        self.entries = list(entries)
        self.choice = "later"
        lay = QVBoxLayout(self)
        n = len(self.entries)
        msg = QLabel(
            "Magical Pillow didn't close normally last time. "
            + ("This project was" if n == 1 else f"These {n} projects were")
            + " autosaved with changes that weren't saved.\n\n"
            "Restored projects open as unsaved, under their old file name, with their undo "
            "history (unless that is turned off in Preferences). "
            "Unchecked projects are kept for next time.")
        msg.setWordWrap(True)
        lay.addWidget(msg)
        self.list = QListWidget()
        for e in self.entries:
            item = QListWidgetItem(e.describe())
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Checked)
            self.list.addItem(item)
        self.list.setMinimumWidth(560)
        lay.addWidget(self.list)
        buttons = QDialogButtonBox()
        self.restore_button = buttons.addButton("Restore", QDialogButtonBox.ButtonRole.AcceptRole)
        discard = buttons.addButton("Delete All", QDialogButtonBox.ButtonRole.DestructiveRole)
        later = buttons.addButton("Later", QDialogButtonBox.ButtonRole.RejectRole)
        later.setToolTip("Keep the autosaved copies and ask again next time")
        self.restore_button.clicked.connect(self._restore)
        discard.clicked.connect(self._discard)
        later.clicked.connect(self.reject)
        self.restore_button.setDefault(True)
        self.list.itemChanged.connect(self._update)
        lay.addWidget(buttons)

    def chosen(self):
        return [e for i, e in enumerate(self.entries)
                if self.list.item(i).checkState() == Qt.CheckState.Checked]

    def _update(self, *_):
        self.restore_button.setEnabled(bool(self.chosen()))

    def _restore(self):
        self.choice = "restore"
        self.accept()

    def _discard(self):
        r = QMessageBox.question(self, "Recover Projects",
                                 "Delete all autosaved copies? This can't be undone.",
                                 QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                                 QMessageBox.StandardButton.No)
        if r == QMessageBox.StandardButton.Yes:
            self.choice = "discard"
            self.accept()


class PreferencesDialog(QDialog):
    """Edit → Preferences: autosave and undo history settings.

    After exec() returns true, `preferences()` gives the chosen settings.
    """

    def __init__(self, prefs: Preferences, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Preferences")
        lay = QVBoxLayout(self)

        box = QGroupBox("Autosave")
        form = QFormLayout(box)
        self.autosave = QCheckBox("Autosave projects with unsaved changes")
        self.autosave.setToolTip("Copies go to a recovery folder, never over your own files. "
                                 "After a crash, Magical Pillow offers to restore them.")
        self.autosave.setChecked(prefs.autosave)
        form.addRow(self.autosave)
        self.minutes = QSpinBox(minimum=1, maximum=60, suffix=" min")
        self.minutes.setValue(prefs.autosave_minutes)
        form.addRow("Every:", self.minutes)
        self.edits = QSpinBox(minimum=1, maximum=1000, suffix=" edits")
        self.edits.setValue(prefs.autosave_edits)
        form.addRow("Or after:", self.edits)
        self.autosave.toggled.connect(self.minutes.setEnabled)
        self.autosave.toggled.connect(self.edits.setEnabled)
        self.minutes.setEnabled(prefs.autosave)
        self.edits.setEnabled(prefs.autosave)
        lay.addWidget(box)

        box = QGroupBox("Undo history")
        col = QVBoxLayout(box)
        self.history_files = QCheckBox("Save the undo history in project files")
        self.history_files.setChecked(prefs.history_in_files)
        col.addWidget(self.history_files)
        self.history_autosave = QCheckBox("Keep the undo history in autosaved copies")
        self.history_autosave.setChecked(prefs.history_in_autosave)
        col.addWidget(self.history_autosave)
        note = QLabel("With the history, you can undo after opening a project again. The file also "
                      "keeps the image as it was before the first step, so it gets bigger.")
        note.setWordWrap(True)
        note.setEnabled(False)      # drawn in the dimmer text color: a hint, not a setting
        col.addWidget(note)
        lay.addWidget(box)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)
        self.setMinimumWidth(420)

    def preferences(self) -> Preferences:
        return Preferences(autosave=self.autosave.isChecked(), autosave_minutes=self.minutes.value(),
                           autosave_edits=self.edits.value(), history_in_files=self.history_files.isChecked(),
                           history_in_autosave=self.history_autosave.isChecked())


# ---------------------------------------------------------------------------- text layers
def confirm_pixels(parent, doc, index: int | None = None) -> bool:
    """Before changing the pixels of layer `index` (default: the active one): if it is a
    text layer, ask to turn it into a normal pixel layer. True if the pixels may be
    changed now (it wasn't text, or the user said yes and it was converted)."""
    index = doc.active if index is None else index
    layer = doc.layers[index]
    if layer.text is None:
        return True
    answer = QMessageBox.question(
        parent, "Text Layer",
        f"“{layer.name}” is a text layer. To paint on it or change its pixels, it has to be "
        "turned into a normal pixel layer, and then you can't edit the text any more.\n\n"
        "Convert it to pixels?",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
    if answer != QMessageBox.StandardButton.Yes:
        return False
    doc.rasterize_layer(index)
    return True
