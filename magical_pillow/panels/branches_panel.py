"""Right-side Branches tab: the variations of the project (see project.py)."""
from __future__ import annotations

from PySide6.QtCore import QRect, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QIcon, QImage, QPainter, QPalette
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QHBoxLayout, QListWidget, QListWidgetItem,
                               QPushButton, QSizePolicy, QStyle, QStyledItemDelegate, QVBoxLayout, QWidget)

from .layers_panel import _thumbnail
from .tool_panels import _title

THUMB = QSize(56, 40)
SIZE_ROLE = Qt.ItemDataRole.UserRole + 1


def _branch_thumbnail(doc) -> QIcon:
    """Small picture of a branch, drawn straight at thumbnail size (no full-size composite)."""
    w, h = doc.width, doc.height
    scale = min(THUMB.width() * 2 / w, THUMB.height() * 2 / h, 1.0)
    img = QImage(max(1, round(w * scale)), max(1, round(h * scale)), QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QColor(0, 0, 0, 0))
    p = QPainter(img)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
    p.scale(scale, scale)
    for layer in doc.layers:
        if layer.visible and layer.opacity > 0:
            p.setOpacity(layer.opacity)
            p.drawImage(0, 0, layer.image)
    p.setOpacity(1)
    p.resetTransform()
    p.setPen(QColor(128, 128, 128, 160))
    p.drawRect(img.rect().adjusted(0, 0, -1, -1))   # so a white image still shows its shape
    p.end()
    return _thumbnail(img)


class _BranchDelegate(QStyledItemDelegate):
    """Draws a branch row as:  [thumbnail] name / size (dimmer, below)."""

    @staticmethod
    def _thumb_rect(rect: QRect) -> QRect:
        return QRect(rect.left() + 6, rect.center().y() - THUMB.height() // 2 + 1, THUMB.width(), THUMB.height())

    @classmethod
    def _text_rect(cls, rect: QRect) -> QRect:
        left = cls._thumb_rect(rect).right() + 10
        return QRect(left, rect.top() + 4, max(0, rect.right() - left - 4), rect.height() - 8)

    def paint(self, painter: QPainter, option, index):
        self.initStyleOption(option, index)
        widget = option.widget
        style = widget.style() if widget else QApplication.style()
        bg = type(option)(option)
        bg.text = ""
        bg.icon = QIcon()
        bg.features &= ~(bg.ViewItemFeature.HasDisplay | bg.ViewItemFeature.HasDecoration)
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, bg, painter, widget)

        painter.save()
        thumb = index.data(Qt.ItemDataRole.DecorationRole)
        if isinstance(thumb, QIcon):
            thumb.paint(painter, self._thumb_rect(option.rect))
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        color = option.palette.color(QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.Text)
        r = self._text_rect(option.rect)
        top, bottom = QRect(r.left(), r.top(), r.width(), r.height() // 2), \
            QRect(r.left(), r.top() + r.height() // 2, r.width(), r.height() - r.height() // 2)
        painter.setPen(color)
        painter.setFont(option.font)
        name = option.fontMetrics.elidedText(index.data(Qt.ItemDataRole.DisplayRole) or "",
                                             Qt.TextElideMode.ElideRight, r.width())
        painter.drawText(top, Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignLeft, name)
        small = QFont(option.font)
        small.setPointSizeF(option.font.pointSizeF() * 0.85)
        painter.setFont(small)
        color.setAlphaF(0.65)
        painter.setPen(color)
        painter.drawText(bottom, Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft, index.data(SIZE_ROLE) or "")
        painter.restore()

    def sizeHint(self, option, index):
        return QSize(THUMB.width() + 140, THUMB.height() + 14)

    def updateEditorGeometry(self, editor, option, index):
        r = self._text_rect(option.rect)
        editor.setGeometry(QRect(r.left() - 4, r.top(), r.width() + 4, r.height() // 2 + 2))


class BranchesPanel(QWidget):
    def __init__(self, win, parent=None):
        super().__init__(parent)
        self.win = win
        self.project = None
        self.doc = None                  # branch whose thumbnail is kept up to date
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.addWidget(_title("Branches"))

        self.list = QListWidget()
        self.list.setIconSize(THUMB)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.list.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked |
                                  QAbstractItemView.EditTrigger.EditKeyPressed)
        self.list.setItemDelegate(_BranchDelegate(self.list))
        self.list.setToolTip("Variations of this project, each with its own size, layers and history.\n"
                             "Click: switch · Double-click: rename")
        self.list.currentRowChanged.connect(self._row_changed)
        self.list.itemChanged.connect(self._item_changed)
        lay.addWidget(self.list, 1)

        a = win.actions_by_name
        self.buttons = []
        new = QPushButton("New branch from this one")
        new.setToolTip(a["new_branch"].statusTip())
        new.clicked.connect(a["new_branch"].trigger)
        lay.addWidget(new)
        self.buttons.append(new)
        row = QHBoxLayout()
        row.setSpacing(2)
        for key, text, icons in (("rename_branch", "Rename", ("edit-rename",)),
                                 ("delete_branch", "Delete branch", ("edit-delete", "user-trash"))):
            b = QPushButton(text)
            icon = next((QIcon.fromTheme(n) for n in icons if QIcon.hasThemeIcon(n)), None)
            if icon is not None:
                b.setIcon(icon)
            b.setToolTip(a[key].text().replace("&", ""))
            b.clicked.connect(a[key].trigger)
            b.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            row.addWidget(b, 1)
            self.buttons.append(b)
        lay.addLayout(row)

        # Thumbnail of the current branch, refreshed once editing pauses.
        self._thumb_timer = QTimer(self, singleShot=True, interval=400, timeout=self._refresh_thumbnail)
        win.project_changed.connect(self.set_project)
        win.document_changed.connect(self._set_document)
        self.set_project(win.project)
        self._set_document(win.doc)

    def set_project(self, project):
        if self.project is not None:
            try:
                self.project.branches_changed.disconnect(self.rebuild)
            except (RuntimeError, TypeError):
                pass
        self.project = project
        if project is not None:
            project.branches_changed.connect(self.rebuild)
        for b in self.buttons:
            b.setEnabled(project is not None)
        self.rebuild()

    def _set_document(self, doc):
        if self.doc is not None:
            for sig in (self.doc.changed, self.doc.layers_changed, self.doc.size_changed):
                try:
                    sig.disconnect(self._thumb_timer.start)
                except (RuntimeError, TypeError):
                    pass
        self.doc = doc
        if doc is not None:
            for sig in (doc.changed, doc.layers_changed, doc.size_changed):
                sig.connect(self._thumb_timer.start)
        self._select_current()

    def rebuild(self):
        with QSignalBlocker(self.list):
            self.list.clear()
            if self.project is None:
                return
            for doc in self.project.branches:
                item = QListWidgetItem(_branch_thumbnail(doc), doc.name)
                item.setData(SIZE_ROLE, f"{doc.width} × {doc.height}")
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
                item.setSizeHint(QSize(0, THUMB.height() + 14))
                self.list.addItem(item)
        self._select_current()

    def _select_current(self):
        if self.project is not None:
            with QSignalBlocker(self.list):
                self.list.setCurrentRow(self.project.current)

    def _refresh_thumbnail(self):
        if self.project is None or self.doc is None or self.doc not in self.project.branches:
            return
        item = self.list.item(self.project.branches.index(self.doc))
        if item is not None:
            with QSignalBlocker(self.list):
                item.setIcon(_branch_thumbnail(self.doc))
                item.setData(SIZE_ROLE, f"{self.doc.width} × {self.doc.height}")

    def _row_changed(self, row):
        if self.project is not None and row >= 0:
            self.win.switch_branch(row)

    def _item_changed(self, item: QListWidgetItem):
        """Called after the user renames a branch (double-click)."""
        if self.project is None:
            return
        row, name = self.list.row(item), item.text()
        # Not while Qt is still inside the item's setData(): renaming rebuilds the list.
        QTimer.singleShot(0, self, lambda: self._rename(row, name))

    def _rename(self, row: int, name: str):
        if self.project is not None and row < len(self.project.branches):
            self.project.rename_branch(row, name)
            self.rebuild()   # also restores the old name if the new one was empty
