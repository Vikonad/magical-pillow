"""Bottom "Text" panel: font settings and the text to stamp with the Text tool."""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker
from PySide6.QtGui import QFont, QIntValidator
from PySide6.QtWidgets import (QComboBox, QFontComboBox, QHBoxLayout, QPlainTextEdit, QPushButton,
                               QSizePolicy, QVBoxLayout, QWidget)

from ..widgets import ColorButton

SIZES = [8, 10, 12, 14, 16, 18, 20, 24, 28, 32, 40, 48, 64, 72, 96, 128, 160, 200, 256]


class TextPanel(QWidget):
    def __init__(self, win, parent=None):
        super().__init__(parent)
        self.win = win
        t = win.tools
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        row = QHBoxLayout()

        self.font_box = QFontComboBox()
        self.font_box.setCurrentFont(QFont(t.font_family))
        self.font_box.currentFontChanged.connect(lambda f: t.set(font_family=f.family()))
        row.addWidget(self.font_box, 3)

        self.size_box = QComboBox()
        self.size_box.setEditable(True)
        self.size_box.addItems([str(s) for s in SIZES])
        self.size_box.setValidator(QIntValidator(1, 2000, self))
        self.size_box.setToolTip("Font size in image pixels")
        self.size_box.currentTextChanged.connect(self._size_changed)
        row.addWidget(self.size_box, 3)

        self.bold = self._toggle("B", "bold", lambda f: f.setBold(True))
        self.italic = self._toggle("I", "italic", lambda f: f.setItalic(True))
        self.underline = self._toggle("U", "underline", lambda f: f.setUnderline(True))
        for b in (self.bold, self.italic, self.underline):
            row.addWidget(b, 2)

        self.color = ColorButton(t.text_color, "Color")
        self.color.color_changed.connect(lambda c: t.set(text_color=c))
        row.addWidget(self.color, 2)
        self.bg = ColorButton(None, "BG Color", allow_none=True)
        self.bg.color_changed.connect(lambda c: t.set(text_bg=c if c.isValid() else None))
        row.addWidget(self.bg, 2)
        lay.addLayout(row)

        self.edit = QPlainTextEdit()
        self.edit.setPlaceholderText("Type something... then pick the Text tool (T) and click on the canvas.")
        self.edit.textChanged.connect(lambda: t.set(text=self.edit.toPlainText()))
        self.edit.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        lay.addWidget(self.edit, 1)

        t.changed.connect(self.sync)
        self.sync()

    def _toggle(self, label, attr, style_fn):
        b = QPushButton(label)
        b.setCheckable(True)
        f = b.font()
        style_fn(f)
        b.setFont(f)
        b.toggled.connect(lambda v: self.win.tools.set(**{attr: v}))
        return b

    def _size_changed(self, text):
        if text.isdigit() and int(text) > 0:
            self.win.tools.set(font_size=int(text))

    def sync(self):
        t = self.win.tools
        with QSignalBlocker(self.size_box):
            if self.size_box.currentText() != str(t.font_size):
                self.size_box.setCurrentText(str(t.font_size))
        for b, v in ((self.bold, t.bold), (self.italic, t.italic), (self.underline, t.underline)):
            with QSignalBlocker(b):
                b.setChecked(v)
        self.color.set_color(t.text_color)
        self.bg.set_color(t.text_bg)
