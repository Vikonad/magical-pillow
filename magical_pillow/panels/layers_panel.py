"""Right-side Layers tab."""
from __future__ import annotations

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QHBoxLayout, QLabel, QListWidget, QListWidgetItem,
                               QPushButton, QSlider, QVBoxLayout, QWidget)

from .tool_panels import _title

THUMB = QSize(56, 40)


def _thumbnail(img: QImage) -> QIcon:
    pm = QPixmap(THUMB)
    pm.fill(QColor(0, 0, 0, 0))
    scaled = img.scaled(THUMB, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    x = (THUMB.width() - scaled.width()) // 2
    y = (THUMB.height() - scaled.height()) // 2
    p = QPainter(pm)
    # checkerboard behind transparent areas
    s = 5
    for yy in range(0, scaled.height(), s):
        for xx in range(0, scaled.width(), s):
            c = QColor(205, 205, 205) if (xx // s + yy // s) % 2 else QColor(160, 160, 160)
            p.fillRect(x + xx, y + yy, min(s, scaled.width() - xx), min(s, scaled.height() - yy), c)
    p.drawImage(x, y, scaled)
    p.end()
    return QIcon(pm)


class LayersPanel(QWidget):
    def __init__(self, win, parent=None):
        super().__init__(parent)
        self.win = win
        self.doc = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.addWidget(_title("Layers"))

        self.list = QListWidget()
        self.list.setIconSize(THUMB)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked |
                                  QAbstractItemView.EditTrigger.EditKeyPressed)
        self.list.setToolTip("Checkbox: visibility · Double-click: rename")
        self.list.currentRowChanged.connect(self._row_changed)
        self.list.itemChanged.connect(self._item_changed)
        lay.addWidget(self.list, 1)

        op_row = QHBoxLayout()
        op_row.addWidget(QLabel("Opacity:"))
        self.opacity = QSlider(Qt.Orientation.Horizontal)
        self.opacity.setRange(0, 100)
        self.opacity.valueChanged.connect(self._opacity_changed)
        self.opacity_label = QLabel("100%")
        self.opacity_label.setMinimumWidth(36)
        op_row.addWidget(self.opacity, 1)
        op_row.addWidget(self.opacity_label)
        lay.addLayout(op_row)

        a = win.actions_by_name
        row = QHBoxLayout()
        row.setSpacing(2)
        self.buttons = []
        for key, text in (("layer_up", "▲"), ("layer_down", "▼"), ("duplicate_layer", "Duplicate"),
                          ("delete_layer", "Delete layer")):
            b = QPushButton(text)
            b.setToolTip(a[key].text().replace("&", ""))
            b.clicked.connect(a[key].trigger)
            row.addWidget(b, 2 if len(text) > 1 else 1)
            self.buttons.append(b)
        lay.addLayout(row)
        add = QPushButton("Add new layer")
        add.clicked.connect(a["new_layer"].trigger)
        lay.addWidget(add)
        self.buttons.append(add)

        self._timer = QTimer(self, singleShot=True, interval=120, timeout=self.rebuild)
        win.document_changed.connect(self.set_document)
        self.set_document(win.doc)

    def set_document(self, doc):
        if self.doc is not None:
            try:
                self.doc.layers_changed.disconnect(self._timer.start)
            except (RuntimeError, TypeError):
                pass
        self.doc = doc
        if doc is not None:
            doc.layers_changed.connect(self._timer.start)
        for b in self.buttons:
            b.setEnabled(doc is not None)
        self.opacity.setEnabled(doc is not None)
        self.rebuild()

    def rebuild(self):
        doc = self.doc
        with QSignalBlocker(self.list):
            self.list.clear()
            if doc is None:
                return
            n = len(doc.layers)
            for row in range(n):
                layer = doc.layers[n - 1 - row]
                item = QListWidgetItem(_thumbnail(layer.image), layer.name)
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable | Qt.ItemFlag.ItemIsUserCheckable)
                item.setCheckState(Qt.CheckState.Checked if layer.visible else Qt.CheckState.Unchecked)
                item.setSizeHint(QSize(0, THUMB.height() + 12))
                self.list.addItem(item)
            self.list.setCurrentRow(n - 1 - doc.active)
        with QSignalBlocker(self.opacity):
            self.opacity.setValue(round(doc.active_layer.opacity * 100))
        self.opacity_label.setText(f"{self.opacity.value()}%")

    def _index_for_row(self, row: int) -> int:
        return len(self.doc.layers) - 1 - row

    def _row_changed(self, row):
        if self.doc is not None and row >= 0:
            self.doc.set_active(self._index_for_row(row))

    def _item_changed(self, item: QListWidgetItem):
        if self.doc is None:
            return
        idx = self._index_for_row(self.list.row(item))
        name = item.text().strip() or self.doc.layers[idx].name
        visible = item.checkState() == Qt.CheckState.Checked
        self.doc.set_layer_props(idx, name=name, visible=visible)

    def _opacity_changed(self, v):
        self.opacity_label.setText(f"{v}%")
        if self.doc is not None:
            self.doc.set_layer_props(self.doc.active, opacity=v / 100)
