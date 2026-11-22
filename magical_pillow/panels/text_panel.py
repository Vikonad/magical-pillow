"""Bottom "Text" panel: the text and font settings of the Text tool, and of the selected
text layer.

Two jobs, depending on the active layer:
- a normal layer: the settings are for the *next* text: the Text tool places it as a new
  text layer where you click;
- a text layer (selected in the Layers panel, or just placed): the panel shows that
  layer's text and settings, and every change edits the layer right away
  (`Document.edit_text`; typing merges into one undo step).
"""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker
from PySide6.QtGui import QColor, QFont, QIntValidator
from PySide6.QtWidgets import (QComboBox, QFontComboBox, QHBoxLayout, QLabel, QPlainTextEdit, QPushButton,
                               QSizePolicy, QVBoxLayout, QWidget)

from ..widgets import ColorButton

SIZES = [8, 10, 12, 14, 16, 18, 20, 24, 28, 32, 40, 48, 64, 72, 96, 128, 160, 200, 256]


class TextPanel(QWidget):
    def __init__(self, win, parent=None):
        super().__init__(parent)
        self.win = win
        self.doc = None
        self._loading = False      # putting a text layer's settings into the panel
        t = win.tools
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        self.status = QLabel()
        self.status.setWordWrap(True)
        lay.addWidget(self.status)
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
        t.changed.connect(self._settings_changed)
        win.document_changed.connect(self.set_document)
        self.set_document(win.doc)
        self.sync()

    # ------------------------------------------------------------------ text layers
    def set_document(self, doc):
        if self.doc is not None:
            try:
                self.doc.layers_changed.disconnect(self._load_active)
            except (RuntimeError, TypeError):
                pass
        self.doc = doc
        if doc is not None:
            doc.layers_changed.connect(self._load_active)
        self._load_active()

    def _text_layer(self):
        """The active layer if it is a text layer, else None."""
        doc = self.doc
        if doc is None or doc.disposed:
            return None
        layer = doc.active_layer
        return layer if layer.text is not None else None

    def _load_active(self):
        """Show the active text layer's settings (after selecting it, undo, …)."""
        layer = self._text_layer()
        if layer is None:
            self.status.setText("New text: type it here, then pick the Text tool (T) and click on the canvas.")
            return
        self.status.setText(f"Editing the text layer “{layer.name}”. Changes apply right away. "
                            "Select another layer to write new text.")
        t = self.win.tools
        settings = layer.text.settings()
        changed = {k: v for k, v in settings.items() if not _same(getattr(t, k), v)}
        if changed:
            self._loading = True
            try:
                t.set(**changed)
            finally:
                self._loading = False

    def _settings_changed(self):
        """The text settings changed: if a text layer is selected, edit it to match."""
        if self._loading:
            return
        layer = self._text_layer()
        if layer is None:
            return
        t = self.win.tools
        old = layer.text.settings()
        new = {k: getattr(t, k) for k in old}
        if all(_same(new[k], old[k]) for k in old):
            return          # e.g. the pen color changed, not the text
        new = {k: QColor(v) if isinstance(v, QColor) else v for k, v in new.items()}   # copies for the history
        self.doc.edit_text(self.doc.active, layer.text.with_settings(new))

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
        if self.edit.toPlainText() != t.text:
            with QSignalBlocker(self.edit):
                self.edit.setPlainText(t.text)
        if self.font_box.currentFont().family() != t.font_family:
            with QSignalBlocker(self.font_box):
                self.font_box.setCurrentFont(QFont(t.font_family))
        with QSignalBlocker(self.size_box):
            if self.size_box.currentText() != str(t.font_size):
                self.size_box.setCurrentText(str(t.font_size))
        for b, v in ((self.bold, t.bold), (self.italic, t.italic), (self.underline, t.underline)):
            with QSignalBlocker(b):
                b.setChecked(v)
        self.color.set_color(t.text_color)
        self.bg.set_color(t.text_bg)


def _same(a, b) -> bool:
    """a == b, also for None against a QColor."""
    if a is None or b is None:
        return a is None and b is None
    return a == b
