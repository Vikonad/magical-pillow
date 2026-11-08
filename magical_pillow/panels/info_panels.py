"""Right-side Analysis (histogram) and Utility (color palette) tabs."""
from __future__ import annotations

import numpy as np
from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFormLayout, QGridLayout, QHBoxLayout, QLabel,
                               QPushButton, QSizePolicy, QVBoxLayout, QWidget)

from .. import imageops
from .tool_panels import _title


class HistogramWidget(QWidget):
    CHANNELS = {"Red": QColor(230, 60, 60), "Green": QColor(60, 190, 60),
                "Blue": QColor(70, 110, 240), "Luminance": QColor(200, 200, 200)}

    def __init__(self, parent=None):
        super().__init__(parent)
        self.data: dict[str, np.ndarray] = {}
        self.enabled = set(self.CHANNELS)
        self.log = False
        self.setMinimumHeight(140)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

    def sizeHint(self):
        return QSize(240, 160)

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        r = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        p.fillRect(r, QColor(25, 25, 28))
        p.setPen(QPen(QColor(80, 80, 80), 1))
        p.drawRect(r)
        if not self.data:
            p.end()
            return
        series = {k: (np.log1p(v) if self.log else v.astype(float))
                  for k, v in self.data.items() if k in self.enabled}
        peak = max((float(v[1:-1].max()) if v[1:-1].size else 0.0) for v in series.values()) if series else 0
        peak = peak or 1.0
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_Plus)
        for name, v in series.items():
            path = QPainterPath(QPointF(r.left(), r.bottom()))
            for i, val in enumerate(v):
                x = r.left() + r.width() * i / 255
                y = r.bottom() - min(1.0, val / peak) * (r.height() - 4)
                path.lineTo(x, y)
            path.lineTo(r.right(), r.bottom())
            path.closeSubpath()
            c = QColor(self.CHANNELS[name])
            fill = QColor(c)
            fill.setAlpha(90)
            p.setPen(QPen(c, 1))
            p.setBrush(fill)
            p.drawPath(path)
        p.end()


class AnalysisPanel(QWidget):
    def __init__(self, win, parent=None):
        super().__init__(parent)
        self.win = win
        self.doc = None
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.addWidget(_title("Analysis"))

        src_row = QHBoxLayout()
        src_row.addWidget(QLabel("Source:"))
        self.source = QComboBox()
        self.source.addItems(["Whole image", "Active layer"])
        self.source.currentIndexChanged.connect(self.schedule)
        src_row.addWidget(self.source, 1)
        lay.addLayout(src_row)

        self.hist = HistogramWidget()
        lay.addWidget(self.hist)

        checks = QHBoxLayout()
        for name in HistogramWidget.CHANNELS:
            cb = QCheckBox(name[0] if name != "Luminance" else "L")
            cb.setToolTip(name)
            cb.setChecked(True)
            cb.toggled.connect(lambda v, n=name: self._toggle(n, v))
            checks.addWidget(cb)
        log = QCheckBox("Log")
        log.toggled.connect(self._set_log)
        checks.addWidget(log)
        checks.addStretch(1)
        lay.addLayout(checks)

        form = QFormLayout()
        self.labels = {}
        for key in ("Size", "Pixels", "Layers", "Mean RGB", "Mean luminance", "Std. deviation",
                    "Transparent", "Unique colors*"):
            lbl = QLabel("—")
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.labels[key] = lbl
            form.addRow(key + ":", lbl)
        lay.addLayout(form)
        note = QLabel("* estimated on a downscaled copy for large images")
        note.setEnabled(False)
        note.setWordWrap(True)
        lay.addWidget(note)
        lay.addStretch(1)

        self._timer = QTimer(self, singleShot=True, interval=300, timeout=self.recompute)
        win.document_changed.connect(self.set_document)
        self.set_document(win.doc)

    def _toggle(self, name, on):
        (self.hist.enabled.add if on else self.hist.enabled.discard)(name)
        self.hist.update()

    def _set_log(self, on):
        self.hist.log = on
        self.hist.update()

    def set_document(self, doc):
        if self.doc is not None:
            for sig in (self.doc.changed, self.doc.layers_changed):
                try:
                    sig.disconnect(self.schedule)
                except (RuntimeError, TypeError):
                    pass
        self.doc = doc
        if doc is not None:
            doc.changed.connect(self.schedule)
            doc.layers_changed.connect(self.schedule)
        self.recompute()

    def schedule(self, *_):
        if self.isVisible():
            self._timer.start()

    def showEvent(self, e):
        super().showEvent(e)
        self._timer.start(0)

    def recompute(self):
        doc = self.doc
        if doc is None:
            self.hist.data = {}
            self.hist.update()
            for l in self.labels.values():
                l.setText("—")
            return
        if self.source.currentIndex() == 0:
            img = doc.composite()
        else:
            img = doc.layer_image_for_display(doc.active)
        # Downscale large images so analysis stays responsive.
        if img.width() * img.height() > 1_000_000:
            img = img.scaled(1000, 1000, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation)
        arr = np.asarray(imageops.qimage_to_pil(img))
        rgb = arr[..., :3].reshape(-1, 3)
        alpha = arr[..., 3].reshape(-1)
        visible = alpha > 0
        vis_rgb = rgb[visible]
        lum = (0.299 * rgb[:, 0] + 0.587 * rgb[:, 1] + 0.114 * rgb[:, 2])[visible]
        hist = {}
        for i, name in enumerate(("Red", "Green", "Blue")):
            hist[name] = np.bincount(vis_rgb[:, i], minlength=256) if vis_rgb.size else np.zeros(256)
        hist["Luminance"] = np.bincount(lum.astype(np.uint8), minlength=256) if lum.size else np.zeros(256)
        self.hist.data = hist
        self.hist.update()

        L = self.labels
        L["Size"].setText(f"{doc.width} × {doc.height} px")
        L["Pixels"].setText(f"{doc.width * doc.height:,}")
        L["Layers"].setText(str(len(doc.layers)))
        if vis_rgb.size:
            m = vis_rgb.mean(axis=0)
            L["Mean RGB"].setText(f"{m[0]:.0f}, {m[1]:.0f}, {m[2]:.0f}")
            L["Mean luminance"].setText(f"{lum.mean():.1f}")
            L["Std. deviation"].setText(f"{lum.std():.1f}")
            packed = (vis_rgb[:, 0].astype(np.uint32) << 16) | (vis_rgb[:, 1].astype(np.uint32) << 8) | vis_rgb[:, 2]
            L["Unique colors*"].setText(f"{np.unique(packed).size:,}")
        else:
            for k in ("Mean RGB", "Mean luminance", "Std. deviation", "Unique colors*"):
                L[k].setText("—")
        L["Transparent"].setText(f"{100 * (1 - visible.mean()):.1f}%")


# ---------------------------------------------------------------------------- palette
DEFAULT_PALETTE = [
    "#000000", "#404040", "#808080", "#c0c0c0", "#ffffff", "#7f0000", "#ff0000", "#ff7f7f",
    "#7f3f00", "#ff7f00", "#ffbf7f", "#7f7f00", "#ffff00", "#ffff7f", "#007f00", "#00ff00",
    "#7fff7f", "#007f7f", "#00ffff", "#7fffff", "#00007f", "#0000ff", "#7f7fff", "#3f007f",
    "#7f00ff", "#bf7fff", "#7f007f", "#ff00ff", "#ff7fff", "#3daee9", "#1d99f3", "#f67400",
]


class Swatch(QPushButton):
    picked = Signal(QColor, bool)  # color, is_secondary (right click)

    def __init__(self, color: QColor, parent=None):
        super().__init__(parent)
        self.color = QColor(color)
        self.setFixedSize(24, 24)
        self.setToolTip(f"{self.color.name()} — left-click: pen color, right-click: fill color")
        self.clicked.connect(lambda: self.picked.emit(self.color, False))
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(lambda _: self.picked.emit(self.color, True))

    def paintEvent(self, e):
        p = QPainter(self)
        p.fillRect(self.rect().adjusted(1, 1, -1, -1), self.color)
        p.setPen(QPen(self.palette().mid().color(), 1))
        p.drawRect(self.rect().adjusted(1, 1, -2, -2))
        p.end()


class UtilityTab(QWidget):
    def __init__(self, win, parent=None):
        super().__init__(parent)
        self.win = win
        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.addWidget(_title("Palette"))
        grid = QGridLayout()
        grid.setSpacing(3)
        for i, c in enumerate(DEFAULT_PALETTE):
            s = Swatch(QColor(c))
            s.picked.connect(self._picked)
            grid.addWidget(s, i // 8, i % 8)
        lay.addLayout(grid)

        lay.addWidget(QLabel("Recent colors:"))
        self.recent_grid = QGridLayout()
        self.recent_grid.setSpacing(3)
        lay.addLayout(self.recent_grid)
        self.recent: list[QColor] = []

        swap = QPushButton("Swap pen ⇄ fill color")
        swap.clicked.connect(self._swap)
        lay.addWidget(swap)
        lay.addStretch(1)
        win.tools.changed.connect(self._track_recent)
        self._track_recent()

    def _picked(self, color, secondary):
        if secondary:
            self.win.tools.set(fill_color=QColor(color))
        else:
            self.win.tools.set(color=QColor(color))

    def _swap(self):
        t = self.win.tools
        t.set(color=QColor(t.fill_color), fill_color=QColor(t.color))

    def _track_recent(self):
        c = self.win.tools.color
        if any(r.rgba() == c.rgba() for r in self.recent[:1]):
            return
        self.recent = [QColor(c)] + [r for r in self.recent if r.rgba() != c.rgba()][:15]
        while self.recent_grid.count():
            w = self.recent_grid.takeAt(0).widget()
            if w:
                w.deleteLater()
        for i, col in enumerate(self.recent):
            s = Swatch(col)
            s.picked.connect(self._picked)
            self.recent_grid.addWidget(s, i // 8, i % 8)
