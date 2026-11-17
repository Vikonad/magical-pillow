"""Application entry point and the welcome window."""
from __future__ import annotations

import sys

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QApplication, QLabel, QPushButton, QVBoxLayout, QWidget

from . import crashlog, jobs, recovery
from .dialogs import RecoveryDialog
from .main_window import MainWindow


def make_icon() -> QIcon:
    """Draw a little purple pillow with a sparkle."""
    icon = QIcon()
    for size in (16, 32, 64, 128, 256):
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        s = size / 64
        path = QPainterPath()
        path.moveTo(8 * s, 18 * s)
        path.quadTo(32 * s, 12 * s, 56 * s, 18 * s)
        path.quadTo(50 * s, 36 * s, 56 * s, 54 * s)
        path.quadTo(32 * s, 48 * s, 8 * s, 54 * s)
        path.quadTo(14 * s, 36 * s, 8 * s, 18 * s)
        grad = QLinearGradient(QPointF(0, 12 * s), QPointF(0, 54 * s))
        grad.setColorAt(0, QColor("#b18cf2"))
        grad.setColorAt(1, QColor("#6b3fc4"))
        p.setBrush(grad)
        p.setPen(QPen(QColor("#3d2275"), max(1.0, 2 * s)))
        p.drawPath(path)
        # sparkle
        star = QPainterPath()
        cx, cy, r = 46 * s, 14 * s, 10 * s
        star.moveTo(cx, cy - r)
        star.quadTo(cx, cy, cx + r, cy)
        star.quadTo(cx, cy, cx, cy + r)
        star.quadTo(cx, cy, cx - r, cy)
        star.quadTo(cx, cy, cx, cy - r)
        p.setBrush(QColor("#ffe36e"))
        p.setPen(QPen(QColor("#b38b00"), max(0.5, s)))
        p.drawPath(star)
        p.end()
        icon.addPixmap(pm)
    return icon


class WelcomeWindow(QWidget):
    def __init__(self, open_editor):
        super().__init__()
        self.open_editor = open_editor  # callable(action) -> MainWindow | None
        self.setWindowTitle("Vikonad's Magical Pillow")
        self.setFixedSize(420, 380)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        title = QLabel("Magical Pillow")
        f = title.font()
        f.setPointSizeF(f.pointSizeF() * 2.3)
        f.setBold(True)
        title.setFont(f)
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(title)
        sub = QLabel("Yet another image editing software")
        sub.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(sub)
        lay.addStretch(2)
        for text, action in (("New Project", "new"), ("Open Project", "open")):
            b = QPushButton(text)
            b.setMinimumHeight(32)
            b.clicked.connect(lambda _=False, a=action: self._go(a))
            lay.addWidget(b)
        lay.addStretch(2)

    def _go(self, action: str):
        if self.open_editor(action):
            self.close()


def main(argv=None) -> int:
    argv = sys.argv if argv is None else argv
    app = QApplication(argv)
    app.aboutToQuit.connect(jobs.shutdown_processes)   # stop filter helper processes
    app.setApplicationName("Magical Pillow")
    app.setOrganizationName("Vikonad")
    app.setDesktopFileName("magical-pillow")
    app.setWindowIcon(make_icon())
    # After the names above: the log folder is under the app's data folder.
    crashlog.install(app)

    # Autosave: this run's recovery folder, deleted again when the app quits normally.
    try:
        session = recovery.Session()
        app.aboutToQuit.connect(session.close)
    except Exception as exc:   # e.g. the data folder isn't writable: run without autosave
        print(f"Autosave is off: {exc}", file=sys.stderr)
        session = None

    state = {"win": None}

    def get_window() -> MainWindow:
        if state["win"] is None:
            state["win"] = MainWindow()
            if session is not None:
                state["win"].start_autosave(session)
        return state["win"]

    restored = _offer_recovery(session, get_window)

    files = [a for a in argv[1:] if not a.startswith("-")]
    if files or restored:
        win = get_window()
        for f in files:
            win.open_path(f)
        win.show()
        return app.exec()

    def open_editor(action: str) -> bool:
        win = get_window()
        before = win.tabs.count()
        if action == "new":
            win.new_project()
        else:
            win.open_dialog()
        if win.tabs.count() > before:
            win.show()
            return True
        return False

    welcome = WelcomeWindow(open_editor)
    welcome.show()
    return app.exec()


def _offer_recovery(session, get_window) -> bool:
    """If an earlier run crashed and left autosaved projects, ask what to do with them.
    Returns True if any project was restored (then the editor opens straight away)."""
    try:
        orphans = recovery.Orphans(own=session.folder if session else None)
    except Exception as exc:
        print(f"Could not look for autosaved projects: {exc}", file=sys.stderr)
        return False
    if not orphans.entries:
        orphans.release()
        return False
    dlg = RecoveryDialog(orphans.entries)
    dlg.exec()
    restored = False
    if dlg.choice == "restore":
        get_window().restore(orphans, dlg.chosen())
        restored = get_window().tabs.count() > 0
    elif dlg.choice == "discard":
        for e in list(orphans.entries):
            orphans.forget(e)
    orphans.release()   # whatever is left ("Later", or not checked) is offered next time
    return restored
