"""Crash log: unexpected errors are written to a log file and shown in a dialog.

Without this, an error in a Qt slot is only printed to the terminal (which most users
never see) and the action silently does nothing. `install(app)` routes them here:

- `sys.excepthook`: errors on the UI thread (Qt slots, timers). PySide6 calls it and
  then keeps running, so the app stays open and the user can save their work.
- `threading.excepthook`: errors in other threads (the lanes in jobs.py catch their own;
  this is for anything else). Logged, and the dialog is shown on the UI thread.
- `faulthandler`: hard crashes (a segfault in Qt or a C library) can't be caught, but
  the Python stack of every thread is written to `fatal-<pid>.log` before the app dies.

The error dialog shows the report and has "Copy error report" (to paste into a bug
report) and "Open log folder". Reports stay on the computer; nothing is sent anywhere.
Logs live in the app's data folder, under "logs"; only the newest MAX_LOGS are kept.
"""
from __future__ import annotations

import faulthandler
import os
import platform
import sys
import threading
import traceback
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QStandardPaths, Qt, QUrl, Signal, qVersion
from PySide6.QtGui import QDesktopServices, QFont, QGuiApplication
from PySide6.QtWidgets import (QApplication, QDialog, QDialogButtonBox, QLabel, QPlainTextEdit,
                               QVBoxLayout)

MAX_LOGS = 30
LOG_DIR: Path | None = None    # tests point this somewhere else; None = the app's data folder

_bridge = None                 # _Bridge, made by install() on the UI thread
_dialog = None                 # the error dialog while it is open
_fatal_file = None             # kept open: faulthandler writes to it when the app dies


def log_dir() -> Path:
    if LOG_DIR is not None:
        return Path(LOG_DIR)
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    return Path(base) / "logs"


def installed() -> bool:
    return _bridge is not None


class _Bridge(QObject):
    """Carries an error from any thread to the UI thread (a queued signal)."""
    show = Signal(str, str)    # report text, log file path

    def __init__(self):
        super().__init__()
        self.show.connect(_show_dialog, Qt.ConnectionType.QueuedConnection)


def install(app: QApplication):
    """Start catching errors. Call once, right after making the QApplication."""
    global _bridge, _fatal_file
    _bridge = _Bridge()
    sys.excepthook = _excepthook
    threading.excepthook = _thread_excepthook
    try:
        folder = log_dir()
        folder.mkdir(parents=True, exist_ok=True)
        _remove_empty_fatal_logs(folder)
        _fatal_file = open(folder / f"fatal-{os.getpid()}.log", "w", encoding="utf-8")
        faulthandler.enable(_fatal_file, all_threads=True)
        app.aboutToQuit.connect(_close_fatal_log)
    except OSError as exc:
        print(f"Crash log for hard crashes is off: {exc}", file=sys.stderr)


def _close_fatal_log():
    """Quitting normally: the hard-crash log stayed empty, delete it."""
    global _fatal_file
    if _fatal_file is None:
        return
    faulthandler.disable()
    path = Path(_fatal_file.name)
    _fatal_file.close()
    _fatal_file = None
    try:
        if path.stat().st_size == 0:
            path.unlink()
    except OSError:
        pass


def _remove_empty_fatal_logs(folder: Path):
    """Empty fatal-*.log files belong to apps that quit without a hard crash (or still
    run). Delete the empty ones of apps that are gone; keep the ones with a stack dump."""
    for f in folder.glob("fatal-*.log"):
        try:
            pid = int(f.stem.split("-")[1])
            if f.stat().st_size == 0 and not _running(pid):
                f.unlink()
        except (ValueError, OSError, IndexError):
            pass


def _running(pid: int) -> bool:
    if pid == os.getpid():
        return True
    if os.name == "nt":
        return True            # keep it; an empty file costs nothing
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


# ---------------------------------------------------------------------------- reports
def make_report(exc_type, exc, tb, where: str = "") -> str:
    """The text of an error report: what happened, where, and the versions in use."""
    import PySide6
    from PIL import __version__ as pil_version
    import numpy
    lines = [
        "Magical Pillow error report",
        f"Time:     {datetime.now().isoformat(timespec='seconds')}",
        f"Where:    {where or threading.current_thread().name}",
        f"Error:    {exc_type.__name__}: {exc}",
        f"System:   {platform.platform()}",
        f"Python:   {platform.python_version()}",
        f"PySide6:  {PySide6.__version__} (Qt {qVersion()})",
        f"Pillow:   {pil_version}   numpy: {numpy.__version__}"
        + (f"   OpenCV: {sys.modules['cv2'].__version__}" if "cv2" in sys.modules else ""),
        "",
        "".join(traceback.format_exception(exc_type, exc, tb)).rstrip(),
        "",
    ]
    return "\n".join(lines)


def write_log(report: str) -> Path | None:
    """Save `report` as a new log file (and drop the oldest beyond MAX_LOGS)."""
    try:
        folder = log_dir()
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"error-{datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}.log"
        n = 1
        while path.exists():   # several errors in the same second
            n += 1
            path = path.with_name(f"error-{datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}-{n}.log")
        path.write_text(report, encoding="utf-8")
        logs = sorted(folder.glob("error-*.log"), key=lambda p: p.stat().st_mtime)
        for old in logs[:-MAX_LOGS]:
            old.unlink(missing_ok=True)
        return path
    except OSError as exc:
        print(f"Could not write the error log: {exc}", file=sys.stderr)
        return None


def handle(exc_type, exc, tb, where: str = ""):
    """Log an error and show the error dialog (from any thread)."""
    try:
        report = make_report(exc_type, exc, tb, where)
    except Exception:          # never let the error handler itself fail loudly
        report = "".join(traceback.format_exception(exc_type, exc, tb))
    sys.stderr.write(report)
    path = write_log(report)
    if _bridge is not None:
        try:
            _bridge.show.emit(report, str(path) if path else "")
        except RuntimeError:   # the app is shutting down
            pass


def _excepthook(exc_type, exc, tb):
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, tb)
        return
    handle(exc_type, exc, tb)


def _thread_excepthook(args):
    if args.exc_type is SystemExit:
        return
    handle(args.exc_type, args.exc_value, args.exc_traceback,
           where=f"thread {args.thread.name if args.thread else '?'}")


# ---------------------------------------------------------------------------- dialog
class ErrorDialog(QDialog):
    """Tells the user something went wrong, without scaring them into quitting."""

    def __init__(self, report: str, log_path: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Something went wrong")
        self.report = report
        self.log_path = log_path
        self.more = 0
        lay = QVBoxLayout(self)
        lines = report.splitlines()
        first = lines[3][len("Error:"):].strip() if len(lines) > 3 and lines[3].startswith("Error:") else ""
        msg = QLabel(
            "Magical Pillow ran into an error it didn't expect. The app is still running "
            "and your projects are still open, but saving your work now is a good idea.\n\n"
            + (f"Error: {first}\n\n" if first else "")
            + ("A report was saved in the log folder. " if log_path else "")
            + "If you report the problem, please include the error report below.")
        msg.setWordWrap(True)
        lay.addWidget(msg)
        self.more_label = QLabel()
        self.more_label.hide()
        lay.addWidget(self.more_label)
        self.text = QPlainTextEdit(report)
        self.text.setReadOnly(True)
        mono = QFont("monospace")
        mono.setStyleHint(QFont.StyleHint.Monospace)
        self.text.setFont(mono)
        self.text.setMinimumSize(620, 220)
        lay.addWidget(self.text, 1)
        buttons = QDialogButtonBox()
        copy = buttons.addButton("Copy error report", QDialogButtonBox.ButtonRole.ActionRole)
        copy.clicked.connect(self._copy)
        self.copy_button = copy
        folder = buttons.addButton("Open log folder", QDialogButtonBox.ButtonRole.ActionRole)
        folder.clicked.connect(self._open_folder)
        close = buttons.addButton(QDialogButtonBox.StandardButton.Close)
        close.clicked.connect(self.accept)
        close.setDefault(True)
        lay.addWidget(buttons)

    def _copy(self):
        QGuiApplication.clipboard().setText(self.report)
        self.copy_button.setText("Copied")

    def _open_folder(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(log_dir())))

    def another(self):
        """One more error arrived while this dialog is open: count it, don't stack dialogs."""
        self.more += 1
        self.more_label.setText(f"{self.more} more error{'s' if self.more > 1 else ''} happened "
                                f"since; {'they were' if self.more > 1 else 'it was'} logged too.")
        self.more_label.show()
        self.adjustSize()   # make room for the new line instead of squeezing the buttons


def _show_dialog(report: str, log_path: str):
    """UI thread: show the error dialog (one at a time)."""
    global _dialog
    if _dialog is not None:
        _dialog.another()
        return
    try:
        parent = QApplication.activeWindow()
        _dialog = ErrorDialog(report, log_path, parent)
        _dialog.exec()
    except Exception:
        traceback.print_exc()   # the dialog itself failed: the log file is still there
    finally:
        if _dialog is not None:
            _dialog.deleteLater()
        _dialog = None
