"""Right-side Analysis tab: histogram, image stats, and the pixel under the mouse."""
from __future__ import annotations

import numpy as np
from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import (QCheckBox, QComboBox, QFormLayout, QGroupBox, QHBoxLayout, QLabel,
                               QSizePolicy, QVBoxLayout, QWidget)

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
        for key in ("Size", "Pixels", "Layers", "Selection", "Mean RGB", "Mean luminance", "Std. deviation",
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

        # The pixel under the mouse (this used to be a separate "Analysis" panel on the left).
        cursor_box = QGroupBox("Under the mouse")
        cform = QFormLayout(cursor_box)
        # Let fields fill the row; some styles keep them at their size hint, which left the
        # empty color swatch only a few pixels wide.
        cform.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.pos = QLabel("—")
        self.swatch = QLabel()
        self.swatch.setFixedHeight(22)
        self.rgba = QLabel("—")
        self.hex = QLabel("—")
        self.hsv = QLabel("—")
        mono = QFont("monospace")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        for lbl in (self.pos, self.rgba, self.hex, self.hsv):
            lbl.setFont(mono)
            lbl.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        cform.addRow("Position:", self.pos)
        cform.addRow("Color:", self.swatch)
        cform.addRow("RGBA:", self.rgba)
        cform.addRow("Hex:", self.hex)
        cform.addRow("HSV:", self.hsv)
        lay.addWidget(cursor_box)
        lay.addStretch(1)

        self._timer = QTimer(self, singleShot=True, interval=300, timeout=self.recompute)
        win.document_changed.connect(self.set_document)
        win.cursor_info.connect(self.update_cursor)
        self.set_document(win.doc)

    def _toggle(self, name, on):
        (self.hist.enabled.add if on else self.hist.enabled.discard)(name)
        self.hist.update()

    def _set_log(self, on):
        self.hist.log = on
        self.hist.update()

    def set_document(self, doc):
        if self.doc is not None:
            for sig, slot in ((self.doc.changed, self.schedule), (self.doc.layers_changed, self.schedule),
                              (self.doc.selection_changed, self._refresh_selection)):
                try:
                    sig.disconnect(slot)
                except (RuntimeError, TypeError):
                    pass
        self.doc = doc
        if doc is not None:
            doc.changed.connect(self.schedule)
            doc.layers_changed.connect(self.schedule)
            doc.selection_changed.connect(self._refresh_selection)
        self.recompute()
        self.update_cursor(None, None)

    def update_cursor(self, pt, color):
        """Show the pixel under the mouse (from MainWindow.cursor_info)."""
        if not self.isVisible():
            return  # it fires on every mouse move; don't bother when nobody sees it
        if pt is None or color is None:
            for lbl in (self.pos, self.rgba, self.hex, self.hsv):
                lbl.setText("—")
            self.swatch.setStyleSheet("")
            return
        self.pos.setText(f"{pt.x()}, {pt.y()}")
        self.rgba.setText(f"{color.red()}, {color.green()}, {color.blue()}, {color.alpha()}")
        self.hex.setText(color.name(QColor.NameFormat.HexArgb))
        h, s, v = color.hsvHue(), color.hsvSaturation(), color.value()
        self.hsv.setText(f"{max(h, 0)}°, {s * 100 // 255}%, {v * 100 // 255}%")
        self.swatch.setStyleSheet(f"background: rgba({color.red()},{color.green()},{color.blue()},{color.alpha()});"
                                  "border: 1px solid palette(mid);")

    def _refresh_selection(self):
        """Cheap, so it runs straight away instead of waiting for the debounced recompute."""
        s = self.doc.selection if self.doc is not None else None
        self.labels["Selection"].setText(
            "—" if self.doc is None else "none" if s is None else f"{s.width()} × {s.height()} at {s.x()}, {s.y()}")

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
        self._refresh_selection()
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
