"""Right-side Layers tab."""
from __future__ import annotations

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QImage, QPainter, QPainterPath, QPalette, QPen, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QHBoxLayout, QLabel, QListWidget,
                               QListWidgetItem, QPushButton, QSizePolicy, QSlider, QStyle, QStyledItemDelegate,
                               QVBoxLayout, QWidget)

from .tool_panels import _title

THUMB = QSize(56, 40)
EYE_W = 30          # width of the eye column on the left of each row
EYE_ICON = 18       # eye icon size
VISIBLE_ROLE = Qt.ItemDataRole.UserRole + 1   # True/False for layers, None for the canvas row
TEXT_ROLE = Qt.ItemDataRole.UserRole + 2      # True for text layer rows
ROW_H = THUMB.height() + 12                   # height of a row with a thumbnail
TEXT_ROW_H = 30                               # text layer rows: no thumbnail, so thinner


def _thumbnail(img: QImage) -> QIcon:
    """A THUMB-sized picture of `img` on a checkerboard, made at the screen's pixel ratio
    so it stays sharp on HiDPI screens (a 1× pixmap would be stretched and blurry)."""
    dpr = QApplication.instance().devicePixelRatio() if QApplication.instance() else 1.0
    pm = QPixmap(round(THUMB.width() * dpr), round(THUMB.height() * dpr))
    pm.setDevicePixelRatio(dpr)          # from here on, draw in logical pixels
    pm.fill(QColor(0, 0, 0, 0))
    # Scale straight to device pixels, then work out its logical size and position.
    scaled = img.scaled(pm.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    sw, sh = scaled.width() / dpr, scaled.height() / dpr
    x, y = (THUMB.width() - sw) / 2, (THUMB.height() - sh) / 2
    p = QPainter(pm)
    # checkerboard behind transparent areas
    s = 5
    for yy in range(0, int(sh + 0.999), s):
        for xx in range(0, int(sw + 0.999), s):
            c = QColor(205, 205, 205) if (xx // s + yy // s) % 2 else QColor(160, 160, 160)
            p.fillRect(QRectF(x + xx, y + yy, min(s, sw - xx), min(s, sh - yy)), c)
    p.drawImage(QRectF(x, y, sw, sh), scaled)
    # A thin mid-grey frame, so a white canvas still shows on a white (light theme) list.
    p.setPen(QPen(QColor(128, 128, 128, 150), 1 / dpr))   # one device pixel wide
    p.drawRect(QRectF(x, y, sw, sh).adjusted(0.5 / dpr, 0.5 / dpr, -0.5 / dpr, -0.5 / dpr))
    p.end()
    return QIcon(pm)


def _canvas_thumbnail(doc) -> QIcon:
    """The canvas row's picture: the canvas's shape, filled with its color."""
    scale = min(THUMB.width() / doc.width, THUMB.height() / doc.height)
    img = QImage(max(1, round(doc.width * scale)), max(1, round(doc.height * scale)),
                 QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(doc.canvas_color if doc.canvas_color is not None else QColor(0, 0, 0, 0))
    return _thumbnail(img)


def _layer_thumbnail(doc, index: int) -> QIcon:
    """A layer's picture, showing only the part on the canvas."""
    layer = doc.layers[index]
    img = layer.image if layer.rect == doc.rect else doc.layer_region(index, doc.rect)
    return _thumbnail(img)


def _paint_eye(painter: QPainter, rect: QRectF, visible: bool, color: QColor):
    """Draw the visibility eye into `rect`, in `color`.

    Drawn by hand instead of taken from the icon theme: theme icons don't follow the
    row's text color, so on the selected (highlighted) row the eye was almost invisible,
    and outside Linux there is no icon theme at all. A hidden layer gets a fainter eye
    with a line through it.
    """
    s = rect.width() / 64   # the shape is designed on a 64×64 grid
    x0, y0 = rect.left(), rect.top()

    def P(x, y):
        return QPointF(x0 + x * s, y0 + y * s)

    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    c = QColor(color)
    if not visible:
        c.setAlphaF(c.alphaF() * 0.55)
    pen = QPen(c, max(1.2, 5 * s))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    eye = QPainterPath(P(4, 32))
    eye.quadTo(P(32, 6), P(60, 32))
    eye.quadTo(P(32, 58), P(4, 32))
    painter.drawPath(eye)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(c)
    painter.drawEllipse(P(32, 32), 9 * s, 9 * s)
    if not visible:
        painter.setPen(pen)
        painter.drawLine(P(10, 56), P(54, 8))
    painter.restore()


def _eye_rect(row_rect: QRect) -> QRect:
    return QRect(row_rect.left(), row_rect.top(), EYE_W, row_rect.height())


class LayerDelegate(QStyledItemDelegate):
    """Draws a layer row as:  [eye] [thumbnail] name.

    Clicks on the eye are handled by LayersPanel's event filter, not here.
    """

    @staticmethod
    def _thumb_rect(rect: QRect) -> QRect:
        return QRect(rect.left() + EYE_W, rect.center().y() - THUMB.height() // 2 + 1, THUMB.width(), THUMB.height())

    @classmethod
    def _text_rect(cls, rect: QRect, thumb: bool = True) -> QRect:
        """Where the name goes: after the thumbnail, or right after the eye (text layers)."""
        left = cls._thumb_rect(rect).right() + 10 if thumb else rect.left() + EYE_W + 4
        return QRect(left, rect.top(), max(0, rect.right() - left - 4), rect.height())

    def paint(self, painter: QPainter, option, index):
        self.initStyleOption(option, index)
        widget = option.widget
        style = widget.style() if widget else QApplication.style()
        rect = option.rect
        is_canvas = index.data(VISIBLE_ROLE) is None
        visible = is_canvas or bool(index.data(VISIBLE_ROLE))

        # Row background (selection/hover) only: no icon, no text.
        bg = type(option)(option)
        bg.text = ""
        bg.icon = QIcon()
        bg.features &= ~(bg.ViewItemFeature.HasDisplay | bg.ViewItemFeature.HasDecoration)
        style.drawControl(QStyle.ControlElement.CE_ItemViewItem, bg, painter, widget)

        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        text_color = option.palette.color(QPalette.ColorRole.HighlightedText if selected else QPalette.ColorRole.Text)
        if not is_canvas:   # the canvas is always shown: no eye
            icon_rect = QRectF(0, 0, EYE_ICON, EYE_ICON)
            icon_rect.moveCenter(QRectF(_eye_rect(rect)).center())
            _paint_eye(painter, icon_rect, visible, text_color)

        painter.save()
        if not visible:
            painter.setOpacity(0.4)  # dim hidden layers
        thumb = index.data(Qt.ItemDataRole.DecorationRole)
        if isinstance(thumb, QIcon):
            thumb.paint(painter, self._thumb_rect(rect))
        painter.setPen(text_color)
        if is_canvas:
            painter.setPen(option.palette.color(QPalette.ColorRole.PlaceholderText))
        painter.setFont(option.font)
        text_rect = self._text_rect(rect, not index.data(TEXT_ROLE))
        text = option.fontMetrics.elidedText(index.data(Qt.ItemDataRole.DisplayRole) or "",
                                             Qt.TextElideMode.ElideRight, text_rect.width())
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)
        painter.restore()

    def sizeHint(self, option, index):
        return QSize(EYE_W + THUMB.width() + 120, TEXT_ROW_H if index.data(TEXT_ROLE) else ROW_H)

    def updateEditorGeometry(self, editor, option, index):
        r = self._text_rect(option.rect, not index.data(TEXT_ROLE))
        editor.setGeometry(r.adjusted(-4, 6, 0, -6))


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
        self.list.setToolTip("Eye: show/hide layer · Double-click: rename\n"
                             "The canvas row at the bottom is the image's size and fill color: "
                             "double-click it to change them")
        self.list.setItemDelegate(LayerDelegate(self.list))
        self.list.viewport().installEventFilter(self)  # catches clicks on the eye
        self.list.currentRowChanged.connect(self._row_changed)
        self.list.itemChanged.connect(self._item_changed)
        self.list.itemDoubleClicked.connect(self._item_double_clicked)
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
        add = QPushButton("Add new layer")
        add.clicked.connect(a["new_layer"].trigger)
        lay.addWidget(add)
        self.buttons.append(add)
        # (action, text, theme icon names to try). If the icon theme has none of the
        # icons (e.g. outside Linux), the button falls back to its text.
        for key, text, icons in (("layer_up", "▲", ()), ("layer_down", "▼", ()),
                                 ("duplicate_layer", "Duplicate", ("edit-duplicate", "edit-copy")),
                                 ("delete_layer", "Delete layer", ("edit-delete", "user-trash"))):
            b = QPushButton(text)
            icon = next((QIcon.fromTheme(n) for n in icons if QIcon.hasThemeIcon(n)), None)
            if icon is not None:
                b.setIcon(icon)
                b.setText("")
            b.setToolTip(a[key].text().replace("&", ""))
            b.clicked.connect(a[key].trigger)
            # Ignore each button's preferred width so equal stretch gives equal widths
            # (text buttons otherwise claim more room than icon-only ones).
            b.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            row.addWidget(b, 1)
            self.buttons.append(b)
        lay.addLayout(row)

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
                is_text = layer.text is not None
                # Text layers get no thumbnail (their name already shows the text), so their
                # rows are thinner. Not making one also saves scaling a canvas-size image.
                item = QListWidgetItem(layer.name)
                if not is_text:
                    item.setIcon(_layer_thumbnail(doc, n - 1 - row))
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
                item.setData(VISIBLE_ROLE, layer.visible)
                item.setData(TEXT_ROLE, is_text)
                if is_text:
                    item.setToolTip(f"Text layer “{layer.name}”: select it to edit its text in the Text panel")
                item.setSizeHint(QSize(0, TEXT_ROW_H if is_text else ROW_H))
                self.list.addItem(item)
            # The canvas: always the bottom row. It can't be selected, renamed, hidden,
            # moved or deleted; double-click opens Canvas Properties.
            color = doc.canvas_color
            fill = "transparent" if color is None else color.name()
            item = QListWidgetItem(_canvas_thumbnail(doc), f"canvas · {doc.width} × {doc.height}")
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            item.setData(VISIBLE_ROLE, None)
            item.setToolTip(f"Canvas: {doc.width} × {doc.height} px, {fill}. Double-click to change.")
            item.setSizeHint(QSize(0, ROW_H))
            self.list.addItem(item)
            self.list.setCurrentRow(n - 1 - doc.active)
        with QSignalBlocker(self.opacity):
            self.opacity.setValue(round(doc.active_layer.opacity * 100))
        self.opacity_label.setText(f"{self.opacity.value()}%")

    def _index_for_row(self, row: int) -> int:
        return len(self.doc.layers) - 1 - row

    def _is_canvas_row(self, row: int) -> bool:
        return self.doc is not None and row == len(self.doc.layers)

    def _row_changed(self, row):
        if self.doc is None or row < 0:
            return
        if self._is_canvas_row(row):   # not a layer: keep the active layer selected
            with QSignalBlocker(self.list):
                self.list.setCurrentRow(len(self.doc.layers) - 1 - self.doc.active)
            return
        index = self._index_for_row(row)
        self.doc.set_active(index)
        if self.doc.layers[index].text is not None:
            # A text layer is edited in the Text panel: make sure it is open.
            self.win.text_dock.show()

    def _item_double_clicked(self, item: QListWidgetItem):
        if self._is_canvas_row(self.list.row(item)):
            self.win.actions_by_name["canvas_properties"].trigger()

    def _item_changed(self, item: QListWidgetItem):
        """Called after the user renames a layer (double-click)."""
        if self.doc is None:
            return
        idx = self._index_for_row(self.list.row(item))
        name = item.text().strip() or self.doc.layers[idx].name
        self.doc.set_layer_props(idx, name=name)

    def eventFilter(self, obj, event):
        """Toggle visibility when the eye is clicked, without selecting or editing the row."""
        if (obj is self.list.viewport() and self.doc is not None
                and event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                                     QEvent.Type.MouseButtonDblClick)
                and event.button() == Qt.MouseButton.LeftButton):
            pos = event.position().toPoint()
            item = self.list.itemAt(pos)
            if (item is not None and not self._is_canvas_row(self.list.row(item))
                    and _eye_rect(self.list.visualItemRect(item)).contains(pos)):
                if event.type() == QEvent.Type.MouseButtonRelease:
                    idx = self._index_for_row(self.list.row(item))
                    self.doc.set_layer_props(idx, visible=not self.doc.layers[idx].visible)
                return True  # swallow press/double-click so the row isn't selected or edited
        return super().eventFilter(obj, event)

    def _opacity_changed(self, v):
        self.opacity_label.setText(f"{v}%")
        if self.doc is not None:
            self.doc.set_layer_props(self.doc.active, opacity=v / 100)
