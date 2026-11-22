"""The main editor window."""
from __future__ import annotations

import ctypes
import gc
import inspect
import os
import random
import sys
import time
import traceback
from pathlib import Path

from PySide6.QtCore import QEvent, QEventLoop, QFileSystemWatcher, QRect, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QColor, QGuiApplication, QImage, QImageReader, QKeySequence, QUndoGroup
from PySide6.QtWidgets import (QApplication, QDockWidget, QFileDialog, QFrame, QGridLayout, QInputDialog, QLabel,
                               QMainWindow, QMessageBox, QProgressBar, QPushButton, QScrollArea, QStackedWidget, QTabWidget, QUndoView,
                               QVBoxLayout, QWidget)

from . import crashlog, document, effects, imageops, jobs, ops, recovery
from .canvas import CanvasView
from .dialogs import CanvasDialog, NewProjectDialog, PreferencesDialog, confirm_pixels
from .document import Document, Layer
from .panels.branches_panel import BranchesPanel
from .panels.info_panels import AnalysisPanel
from .panels.layers_panel import LayersPanel
from .panels.text_panel import TextPanel
from .panels.tool_panels import DrawingPanel, EffectsPanel, FiltersPanel, TransformPanel, UtilityPanel
from .project import FIRST_BRANCH, PROJECT_EXT, Project, file_stamp
from .settings import Preferences
from .tools import TOOL_PANEL, TOOLS, ToolState
from .widgets import FitTabBar

APP_TITLE = "Magical Pillow"


def _image_filter() -> str:
    exts = sorted({bytes(f).decode() for f in QImageReader.supportedImageFormats()})
    return " ".join(f"*.{e}" for e in exts)


def process_memory_mb() -> float | None:
    """Resident memory (RSS) of this process in MB, or None if it can't be measured."""
    try:
        with open("/proc/self/status") as f:  # Linux
            for line in f:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024
    except OSError:
        pass
    try:  # other platforms, if psutil happens to be installed
        import psutil
        return psutil.Process().memory_info().rss / (1024 * 1024)
    except Exception:
        return None


def release_memory():
    """Collect leftover Python cycles and ask glibc to return freed heap pages to the OS."""
    gc.collect()
    if sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libc.so.6").malloc_trim(0)
        except (OSError, AttributeError):
            pass


class ProjectView(QStackedWidget):
    """The contents of one project tab: a canvas per branch, showing the current branch.

    Canvases are made the first time a branch is shown (by `make_canvas`), so each branch
    keeps its own zoom and scroll position.
    """
    branch_shown = Signal()

    def __init__(self, project: Project, make_canvas):
        super().__init__()
        self.project = project
        self._make_canvas = make_canvas
        self._canvases: dict[int, CanvasView] = {}     # id(Document) -> canvas
        project.current_changed.connect(self._show)
        self._show(project.doc)

    @property
    def canvas(self) -> CanvasView:
        return self._canvases[id(self.project.doc)]

    def canvases(self) -> list[CanvasView]:
        return list(self._canvases.values())

    def _show(self, doc: Document):
        canvas = self._canvases.get(id(doc))
        if canvas is None:
            canvas = self._canvases[id(doc)] = self._make_canvas(doc)
            self.addWidget(canvas)
        self.setCurrentWidget(canvas)
        self.branch_shown.emit()

    def drop(self, doc: Document) -> CanvasView | None:
        """Forget the canvas of a removed branch and return it (if one was made)."""
        canvas = self._canvases.pop(id(doc), None)
        if canvas is not None:
            self.removeWidget(canvas)
        return canvas

    def dispose(self):
        self.project.current_changed.disconnect(self._show)


class MainWindow(QMainWindow):
    document_changed = Signal(object)        # Document | None (the current branch)
    project_changed = Signal(object)         # Project | None
    cursor_info = Signal(object, object)     # QPoint | None, QColor | None

    def __init__(self):
        super().__init__()
        self.setWindowTitle(APP_TITLE)
        self.resize(1500, 900)
        self.tools = ToolState()
        self.undo_group = QUndoGroup(self)
        # Background threads for heavy pixel work (see jobs.py). Apply jobs run in order;
        # preview jobs replace each other, so only the newest preview is computed.
        self.apply_lane = jobs.Lane("apply", latest_only=False, parent=self)
        self.preview_lane = jobs.Lane("preview", latest_only=True, parent=self)
        # Saves run on their own lane, so a save never waits behind a slow filter.
        self.save_lane = jobs.Lane("save", latest_only=False, parent=self)
        self.apply_lane.busy_changed.connect(self._lanes_busy_changed)
        self.preview_lane.busy_changed.connect(self._lanes_busy_changed)
        self.save_lane.busy_changed.connect(self._lanes_busy_changed)
        self._release_pending = False             # see _release_memory_soon
        self.prefs = Preferences.load()          # Edit → Preferences (settings.py)
        # Autosave (recovery.py). Off until start_autosave() gives it a recovery folder:
        # app.main() does that; test scripts don't, so they never write there.
        self.recovery: recovery.Session | None = None
        self._autosave_timer = QTimer(self, interval=recovery.AUTOSAVE_CHECK_MS, timeout=self._autosave_tick)
        # Notice when another program changes or deletes an open file (see _check_disk).
        self._watcher = QFileSystemWatcher(self)
        self._watcher.fileChanged.connect(self._on_file_changed)
        self._disk_timer = QTimer(self, singleShot=True, interval=400, timeout=self._check_disk)
        self.project: Project | None = None
        self.doc: Document | None = None         # the current branch of the current project
        self.canvas: CanvasView | None = None
        self.show_pixel_grid = True
        self.actions_by_name: dict[str, QAction] = {}
        self._doc_actions: list[QAction] = []

        self._build_actions()
        self._build_central()
        self._build_docks()
        self._build_menus()
        self._build_statusbar()
        self._on_tab_changed(-1)

    # ================================================================== construction
    def _act(self, name, text, slot, shortcut=None, needs_doc=True, tip=None):
        a = QAction(text, self)
        if shortcut:
            if isinstance(shortcut, (list, tuple)):
                a.setShortcuts([QKeySequence(s) for s in shortcut])
            else:
                a.setShortcut(QKeySequence(shortcut))
        if tip:
            a.setStatusTip(tip)
        a.triggered.connect(lambda _=False: self._safe(slot))
        self.addAction(a)
        self.actions_by_name[name] = a
        if needs_doc:
            self._doc_actions.append(a)
        return a

    def _safe(self, fn):
        try:
            fn()
        except Exception as exc:  # keep the app alive and tell the user
            QApplication.restoreOverrideCursor()
            if crashlog.installed():   # log it and show the error dialog (see crashlog.py)
                crashlog.handle(*sys.exc_info(), where=f"action {getattr(fn, '__name__', fn)}")
            else:
                traceback.print_exc()
                QMessageBox.critical(self, APP_TITLE, f"Something went wrong:\n\n{exc}")

    def _build_actions(self):
        A = self._act
        SK = QKeySequence.StandardKey
        # File
        A("new_project", "&New Project…", self.new_project, SK.New, needs_doc=False)
        A("open", "&Open…", self.open_dialog, SK.Open, needs_doc=False)
        A("import_layer", "&Import Image as Layer…", self.import_layer, "Ctrl+Shift+I")
        A("save", "&Save", self.save, SK.Save)
        A("save_as", "Save &As…", self.save_as, "Ctrl+Shift+S")
        A("export", "&Export Image…", self.export, "Ctrl+E")
        A("close_tab", "&Close Project", lambda: self.close_tab(self.tabs.currentIndex()), SK.Close)
        A("quit", "&Quit", self.close, SK.Quit, needs_doc=False)
        # Edit
        undo = self.undo_group.createUndoAction(self, "&Undo")
        undo.setShortcut(SK.Undo)
        redo = self.undo_group.createRedoAction(self, "&Redo")
        redo.setShortcuts([QKeySequence(SK.Redo), QKeySequence("Ctrl+Y")])
        self.actions_by_name["undo"], self.actions_by_name["redo"] = undo, redo
        A("cut", "Cu&t", self.cut, SK.Cut)
        A("copy", "&Copy", self.copy, SK.Copy)
        A("copy_merged", "Copy &Merged", lambda: self.copy(merged=True), "Ctrl+Shift+C")
        A("paste", "&Paste as New Layer", self.paste, SK.Paste, needs_doc=False)
        A("clear", "C&lear", self.clear, SK.Delete)
        A("fill_selection", "&Fill with Pen Color", self.fill_selection, "Alt+Backspace")
        A("preferences", "Pre&ferences…", self.preferences, "Ctrl+,", needs_doc=False)
        # Select
        A("select_all", "Select &All", lambda: self.doc.set_selection(self.doc.rect), SK.SelectAll)
        A("deselect", "&Deselect", lambda: self.doc.set_selection(None), "Ctrl+Shift+A")
        # View
        A("zoom_in", "Zoom &In", lambda: self.canvas.zoom_in(), [SK.ZoomIn, "Ctrl+="])
        A("zoom_out", "Zoom &Out", lambda: self.canvas.zoom_out(), SK.ZoomOut)
        A("zoom_fit", "&Fit to Window", lambda: self.canvas.fit(), "Ctrl+0")
        A("zoom_100", "&Actual Size (100%)", lambda: self.canvas.actual_size(), "Ctrl+1")
        # Image
        A("canvas_properties", "Canvas &Properties…", self.canvas_properties,
          tip="Size and fill color of the canvas (also: double-click the canvas row in Layers)")
        A("resize_image", "&Resize Image…", self.resize_image)
        A("canvas_size", "&Canvas Size…", self.canvas_size)
        A("crop", "Crop to &Selection", self.crop, "Ctrl+Shift+X")
        A("rotate_cw", "Rotate 90° &Clockwise", lambda: self._rotate(90))
        A("rotate_ccw", "Rotate 90° Counter-clock&wise", lambda: self._rotate(-90))
        A("rotate_180", "Rotate &180°", lambda: self._rotate(180))
        A("flip_image_h", "Flip &Horizontally", lambda: self._flip_image(True))
        A("flip_image_v", "Flip &Vertically", lambda: self._flip_image(False))
        A("flatten", "F&latten Image", lambda: self.doc.flatten())
        # Layer
        A("new_layer", "&New Layer", lambda: self.doc.add_layer(), "Ctrl+Shift+N")
        A("duplicate_layer", "&Duplicate Layer", lambda: self.doc.duplicate_layer(), "Ctrl+J")
        A("delete_layer", "De&lete Layer", lambda: self.doc.delete_layer())
        A("layer_up", "Move Layer &Up", lambda: self.doc.move_layer(1), "Ctrl+]")
        A("layer_down", "Move Layer Do&wn", lambda: self.doc.move_layer(-1), "Ctrl+[")
        A("merge_down", "&Merge Down", lambda: self.doc.merge_down(), "Ctrl+Shift+M")
        A("flip_layer_h", "Flip Layer Horizontally", lambda: self._flip_layer(True))
        A("flip_layer_v", "Flip Layer Vertically", lambda: self._flip_layer(False))
        A("rotate_layer_180", "Rotate Layer 180°", self._rotate_layer_180)
        A("rasterize_layer", "Convert Text to &Pixels", self.rasterize_layer,
          tip="Turn the selected text layer into a normal layer you can paint on")
        # Branch
        A("new_branch", "&New Branch…", self.new_branch, "Ctrl+Shift+B",
          tip="Make a copy of this branch to try a variation (e.g. another size)")
        A("rename_branch", "&Rename Branch…", self.rename_branch)
        A("delete_branch", "&Delete Branch", self.delete_branch)
        # Tools (single-key shortcuts)
        for tid, (label, key) in TOOLS.items():
            A(f"tool_{tid}", label, lambda t=tid: self.choose_tool(t), key, needs_doc=False)
        A("swap_colors", "Swap Pen/Fill Colors", lambda: self.tools.set(
            color=QColor(self.tools.fill_color), fill_color=QColor(self.tools.color)), "X", needs_doc=False)
        A("brush_smaller", "Smaller Brush", lambda: self.tools.set(width=max(1, round(self.tools.width / 1.2))), "[",
          needs_doc=False)
        A("brush_bigger", "Bigger Brush", lambda: self.tools.set(width=min(500, round(self.tools.width * 1.2) + 1)), "]",
          needs_doc=False)
        # Help
        A("about", "&About Magical Pillow", self.about, needs_doc=False)
        A("shortcuts", "&Keyboard Shortcuts", self.show_shortcuts, "F1", needs_doc=False)

    def _build_central(self):
        self.tabs = QTabWidget()
        self.tabs.setTabsClosable(True)
        self.tabs.setMovable(True)
        self.tabs.setDocumentMode(True)
        self.tabs.tabCloseRequested.connect(self.close_tab)
        self.tabs.currentChanged.connect(self._on_tab_changed)

        empty = QWidget()
        lay = QVBoxLayout(empty)
        lay.addStretch(1)
        msg = QLabel("No project is open")
        f = msg.font()
        f.setPointSizeF(f.pointSizeF() * 1.6)
        f.setBold(True)
        msg.setFont(f)
        msg.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(msg)
        for key in ("new_project", "open"):
            b = QPushButton(self.actions_by_name[key].text().replace("&", ""))
            b.setMaximumWidth(260)
            b.clicked.connect(self.actions_by_name[key].trigger)
            lay.addWidget(b, 0, Qt.AlignmentFlag.AlignHCenter)
        lay.addStretch(2)

        self.central = QStackedWidget()
        self.central.addWidget(empty)
        self.central.addWidget(self.tabs)
        self.setCentralWidget(self.central)

    def _dock(self, name, widget, area):
        d = QDockWidget(name, self)
        d.setObjectName(name)
        d.setWidget(widget)
        d.setTitleBarWidget(QWidget())  # tabs act as the title, like the reference UI
        d.setFeatures(QDockWidget.DockWidgetFeature.DockWidgetClosable)
        self.addDockWidget(area, d)
        return d

    def _build_docks(self):
        self.setCorner(Qt.Corner.BottomLeftCorner, Qt.DockWidgetArea.LeftDockWidgetArea)
        self.setCorner(Qt.Corner.BottomRightCorner, Qt.DockWidgetArea.RightDockWidgetArea)

        # ---- left: Tools
        tools_page = QWidget()
        tl = QVBoxLayout(tools_page)
        tl.setContentsMargins(4, 4, 4, 4)
        grid = QGridLayout()
        grid.setSpacing(4)
        layout = [("Drawing", 0, 0, 1), ("Text", 0, 1, 1), ("Filters", 1, 0, 1), ("Effects", 1, 1, 1),
                  ("Utility", 2, 0, 2), ("Transformations", 3, 0, 2)]
        # Animations and AI tools aren't built yet; they get a button / tab when they work
        # (empty panels just look broken).
        # The buttons are toggles: checked means "this panel's tab is open". Clicking a
        # checked button closes the tab again; the tabs themselves have no close button.
        self.panel_buttons: dict[str, QPushButton] = {}
        for name, r, c, span in layout:
            b = QPushButton(name)
            b.setCheckable(True)
            b.clicked.connect(self._panel_button_clicked)
            grid.addWidget(b, r, c, 1, span)
            self.panel_buttons[name] = b
        # Tabs are kept in the same order as the buttons, whatever order they're opened in.
        self._panel_order = [name for name, *_ in layout]
        tl.addLayout(grid)
        tl.addSpacing(6)
        self.panel_tabs = QTabWidget()
        self.panel_tabs.setTabBar(FitTabBar())   # shrinks tabs instead of scrolling them
        self.panel_tabs.setDocumentMode(True)
        tl.addWidget(self.panel_tabs, 1)
        self.panels: dict[str, QWidget] = {}  # every panel made so far, open or closed

        left_tabs = QTabWidget()
        left_tabs.addTab(tools_page, "Tools")
        left_tabs.setMinimumWidth(250)
        self.left_dock = self._dock("Tools", left_tabs, Qt.DockWidgetArea.LeftDockWidgetArea)

        # ---- bottom: Text
        self.text_panel = TextPanel(self)
        bottom_tabs = QTabWidget()
        bottom_tabs.addTab(self.text_panel, "Text")
        self.text_dock = self._dock("Text", bottom_tabs, Qt.DockWidgetArea.BottomDockWidgetArea)
        # The "Text" button shows/hides the Text dock instead of a tab, so its checked
        # state follows the dock (which can also be hidden from the View menu).
        self.text_dock.toggleViewAction().toggled.connect(self._text_dock_toggled)

        # ---- right: Layers / Branches / History / Analysis
        right_tabs = QTabWidget()
        self.layers_panel = LayersPanel(self)
        right_tabs.addTab(self.layers_panel, "Layers")
        self.branches_panel = BranchesPanel(self)
        right_tabs.addTab(self.branches_panel, "Branches")
        history = QUndoView(self.undo_group)
        history.setEmptyLabel("<original>")
        right_tabs.addTab(history, "History")
        self.analysis_panel = AnalysisPanel(self)
        # In a scroll area: with the cursor info it is taller than a small window.
        analysis_scroll = QScrollArea()
        analysis_scroll.setWidgetResizable(True)
        analysis_scroll.setFrameShape(QFrame.Shape.NoFrame)
        analysis_scroll.setWidget(self.analysis_panel)
        right_tabs.addTab(analysis_scroll, "Analysis")
        right_tabs.setMinimumWidth(280)
        self.right_tabs = right_tabs
        self.right_dock = self._dock("Panels", right_tabs, Qt.DockWidgetArea.RightDockWidgetArea)

        self.resizeDocks([self.left_dock, self.right_dock], [260, 300], Qt.Orientation.Horizontal)
        self.resizeDocks([self.text_dock], [130], Qt.Orientation.Vertical)
        # Everything starts closed; the buttons open what you need.
        self.text_dock.hide()

    def _build_menus(self):
        mb = self.menuBar()
        a = self.actions_by_name

        def menu(title, keys):
            m = mb.addMenu(title)
            for k in keys:
                if k is None:
                    m.addSeparator()
                elif isinstance(k, tuple):
                    sub = m.addMenu(k[0])
                    for kk in k[1]:
                        sub.addAction(a[kk])
                else:
                    m.addAction(a[k])
            return m

        menu("&File", ["new_project", "open", None, "save", "save_as", "export", None, "import_layer", None,
                       "close_tab", "quit"])
        menu("&Edit", ["undo", "redo", None, "cut", "copy", "copy_merged", "paste", "clear", "fill_selection",
                       None, "preferences"])
        menu("&Select", ["select_all", "deselect"])
        view = menu("&View", ["zoom_in", "zoom_out", "zoom_fit", "zoom_100", None])
        for d, label in ((self.left_dock, "Tools Panel"), (self.right_dock, "Layers Panel"), (self.text_dock, "Text Panel")):
            t = d.toggleViewAction()
            t.setText(label)
            view.addAction(t)
        menu("&Image", ["canvas_properties", "resize_image", "canvas_size", "crop", None, "rotate_cw", "rotate_ccw", "rotate_180",
                        "flip_image_h", "flip_image_v", None, "flatten"])
        menu("&Layer", ["new_layer", "duplicate_layer", "delete_layer", None, "layer_up", "layer_down",
                        "merge_down", None, "flip_layer_h", "flip_layer_v", "rotate_layer_180", None,
                        "rasterize_layer"])
        self.branch_menu = menu("&Branch", ["new_branch", "rename_branch", "delete_branch"])
        self.branch_menu.aboutToShow.connect(self._fill_branch_menu)
        self._branch_switch_actions: list[QAction] = []
        fm = mb.addMenu("Filte&rs")
        # One submenu per group: with the full filter list a flat menu would be very long.
        for group, names in imageops.grouped(imageops.FILTERS, imageops.FILTER_GROUPS).items():
            sub = fm.addMenu(group)
            for name in names:
                fn, specs = imageops.FILTERS[name]
                act = sub.addAction(name + ("…" if specs else ""))
                act.triggered.connect(lambda _=False, n=name, f=fn, s=specs: self._menu_filter(n, f, s))
                self._doc_actions.append(act)
        fm.addSeparator()
        em = fm.addMenu("&Effects")
        for group, names in imageops.grouped(effects.EFFECTS, effects.EFFECT_GROUPS).items():
            sub = em.addMenu(group)
            for name in names:
                fn, specs = effects.EFFECTS[name]
                act = sub.addAction(name + ("…" if specs else ""))
                act.triggered.connect(lambda _=False, n=name, f=fn, s=specs: self._menu_filter(n, f, s))
                self._doc_actions.append(act)
        menu("&Tools", [f"tool_{t}" for t in TOOLS] + [None, "swap_colors", "brush_smaller", "brush_bigger"])
        menu("&Help", ["shortcuts", None, "about"])

    def _build_statusbar(self):
        sb = self.statusBar()
        self.pos_label = QLabel()
        self.size_label = QLabel()
        self.zoom_label = QLabel()
        for w in (self.pos_label, self.size_label, self.zoom_label):
            w.setMinimumWidth(90)
            sb.addPermanentWidget(w)
        self.tools.tool_changed.connect(lambda t: sb.showMessage(f"Tool: {TOOLS[t][0]}", 2000))

        # Background work (filters, previews): a small "busy" bar while anything runs.
        self.busy_bar = QProgressBar()
        self.busy_bar.setRange(0, 0)              # no known end: an animated "working" bar
        self.busy_bar.setMaximumWidth(90)
        self.busy_bar.setMaximumHeight(14)
        self.busy_bar.setTextVisible(False)
        self.busy_bar.setToolTip("Working in the background…")
        self.busy_bar.hide()
        sb.addPermanentWidget(self.busy_bar)

        # Memory readout (resident memory of this process), refreshed every second.
        if process_memory_mb() is not None:
            self.mem_label = QLabel()
            self.mem_label.setMinimumWidth(100)
            self.mem_label.setToolTip("Memory used by Magical Pillow (resident set size), updated every second")
            sb.addPermanentWidget(self.mem_label)
            self._mem_timer = QTimer(self, interval=1000, timeout=self._update_memory_label)
            self._mem_timer.start()
            self._update_memory_label()

    def _update_memory_label(self):
        mb = process_memory_mb()
        if mb is not None:
            self.mem_label.setText(f"Mem: {mb:,.0f} MB")

    # ================================================================== panels
    PANEL_FACTORIES = {
        "Drawing": DrawingPanel,
        "Filters": FiltersPanel,
        "Effects": EffectsPanel,
        "Utility": UtilityPanel,
        "Transformations": TransformPanel,
    }

    def _panel_button_clicked(self, checked: bool):
        """A category button was clicked: open its panel if it was closed, else close it."""
        name = next(n for n, b in self.panel_buttons.items() if b is self.sender())
        if checked:
            self.open_panel(name)
        else:
            self.close_panel(name)

    def open_panel(self, name: str, focus: bool = True):
        """Open the panel's tab (making the panel the first time) and check its button."""
        if name == "Text":
            self.text_dock.show()
            self.tools.set_tool("text")
            self.text_panel.edit.setFocus()
            return
        panel = self.panels.get(name)
        if panel is None:
            panel = self.PANEL_FACTORIES[name](self)
            self.panels[name] = panel
        if self.panel_tabs.indexOf(panel) == -1:
            # Insert after the open tabs whose buttons come before this one.
            pos = self._panel_order.index(name)
            index = sum(1 for n in self._panel_order[:pos]
                        if n in self.panels and self.panel_tabs.indexOf(self.panels[n]) != -1)
            self.panel_tabs.insertTab(index, panel, name)
            self.panel_tabs.setTabToolTip(index, name)   # the name may be cut short
        self._set_panel_open(name, True)
        self.left_dock.show()
        if focus:
            self.panel_tabs.setCurrentWidget(panel)

    def close_panel(self, name: str):
        """Close the panel's tab and uncheck its button.

        The panel itself is kept (hidden, still a child of the tab widget), so opening it
        again is instant and keeps its settings. There is one of each panel per window, so
        this doesn't grow memory.
        """
        if name == "Text":
            self.text_dock.hide()
            return
        panel = self.panels.get(name)
        if panel is not None and (i := self.panel_tabs.indexOf(panel)) != -1:
            self.panel_tabs.removeTab(i)
            panel.hide()  # removeTab doesn't hide it; hiding also cancels the filter preview
        self._set_panel_open(name, False)

    def _set_panel_open(self, name: str, is_open: bool):
        """Keep the button and ToolState (which gates the canvas tools) in step with the panel."""
        self.panel_buttons[name].setChecked(is_open)
        self.tools.set_panel_open(name, is_open)

    def _text_dock_toggled(self, shown: bool):
        self._set_panel_open("Text", shown)

    def choose_tool(self, tool: str):
        """Tool shortcut / Tools menu: pick the tool and open the panel it needs, so the
        tool works right away (you can't draw or write with that panel closed)."""
        self.tools.set_tool(tool)
        if (panel := TOOL_PANEL[tool]) is not None:
            self.open_panel(panel)

    def set_pixel_grid(self, on: bool):
        self.show_pixel_grid = on
        for view in self._views():
            for c in view.canvases():
                c.show_pixel_grid = on
                c.update()

    # ================================================================== projects and branches
    def _views(self) -> list[ProjectView]:
        return [self.tabs.widget(i) for i in range(self.tabs.count())]

    def _view_of(self, project: Project) -> ProjectView | None:
        return next((v for v in self._views() if v.project is project), None)

    def add_project(self, project: Project):
        view = ProjectView(project, self._make_canvas)
        # Bound methods (not lambdas capturing the view), so closing a tab frees everything.
        view.branch_shown.connect(self._on_branch_shown)
        project.meta_changed.connect(self._on_project_meta)
        project.branches_changed.connect(self._on_project_meta)
        project.autosaved_edits = project.edit_count   # nothing to autosave yet
        project.last_autosave = recovery.now()
        idx = self.tabs.addTab(view, "")
        self._update_tab_title(view)
        self.tabs.setCurrentIndex(idx)
        view.canvas.setFocus()
        self._watch_files()

    def _make_canvas(self, doc: Document) -> CanvasView:
        canvas = CanvasView(doc, self.tools)
        canvas.show_pixel_grid = self.show_pixel_grid
        canvas.zoom_changed.connect(self._on_canvas_zoom)
        canvas.cursor_info.connect(self._on_cursor)
        canvas.message.connect(self._on_canvas_message)
        self.undo_group.addStack(doc.undo_stack)
        return canvas

    def _on_canvas_zoom(self, _zoom: float):
        self._update_status(self.sender())

    def _on_canvas_message(self, msg: str):
        self.statusBar().showMessage(msg, 4000)

    def _on_project_meta(self):
        view = self._view_of(self.sender())
        if view is not None:
            self._update_tab_title(view)

    def _on_branch_shown(self):
        view = self.sender()
        if view is self.tabs.currentWidget():
            self._on_tab_changed(self.tabs.currentIndex())
        self._update_tab_title(view)

    def _update_tab_title(self, view: ProjectView):
        i = self.tabs.indexOf(view)
        project = view.project
        if i >= 0:
            text = project.display_name()
            if len(project.branches) > 1:
                text += f" · {project.doc.name}"
            self.tabs.setTabText(i, text)
            self.tabs.setTabToolTip(i, str(project.path) if project.path else project.name)
        if project is self.project:
            self._update_title()

    def _update_title(self):
        if self.project is None:
            self.setWindowTitle(APP_TITLE)
        else:
            self.setWindowTitle(f"{self.project.display_name()} — {self.doc.name} — {APP_TITLE}")

    def _on_tab_changed(self, index: int):
        view = self.tabs.widget(index) if index >= 0 else None
        project_switched = (view.project if view else None) is not self.project
        self.project = view.project if view else None
        self.canvas = view.canvas if view else None
        self.doc = self.canvas.doc if view else None
        self.central.setCurrentIndex(1 if view else 0)
        self.undo_group.setActiveStack(self.doc.undo_stack if self.doc else None)
        for a in self._doc_actions:
            a.setEnabled(self.doc is not None)
        self._update_title()
        self._update_status(self.canvas)
        if project_switched:
            self.project_changed.emit(self.project)
        self.document_changed.emit(self.doc)

    def _update_status(self, canvas):
        if canvas is None:
            self.zoom_label.setText("")
            self.size_label.setText("")
            self.pos_label.setText("")
            return
        if canvas is self.canvas:
            self.zoom_label.setText(f"{canvas.zoom * 100:.0f}%")
            self.size_label.setText(f"{canvas.doc.width} × {canvas.doc.height}")

    def _on_cursor(self, pt, color):
        self.pos_label.setText(f"{pt.x()}, {pt.y()}" if pt is not None else "")
        self.cursor_info.emit(pt, color)

    def switch_branch(self, index: int):
        if self.project is not None:
            self.project.set_current(index)
            self.canvas.setFocus()

    def new_branch(self):
        name, ok = QInputDialog.getText(
            self, "New Branch", f"A copy of “{self.doc.name}” is made. You can then change it (resize it, "
                                f"edit it, …)\nwithout affecting “{self.doc.name}”.\n\nBranch name:",
            text=self.project.unique_branch_name())
        if ok:
            self.project.new_branch(name)
            self.statusBar().showMessage(f"Created branch “{self.doc.name}”", 3000)

    def rename_branch(self, index: int | None = None):
        index = self.project.current if index is None else index
        old = self.project.branches[index].name
        name, ok = QInputDialog.getText(self, "Rename Branch", "Branch name:", text=old)
        if ok:
            self.project.rename_branch(index, name)

    def delete_branch(self, index: int | None = None):
        project = self.project
        index = project.current if index is None else index
        if len(project.branches) <= 1:
            self.statusBar().showMessage("A project needs at least one branch.", 3000)
            return
        name = project.branches[index].name
        r = QMessageBox.question(self, APP_TITLE, f"Delete the branch “{name}”?\n\nThis can't be undone.",
                                 QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                                 QMessageBox.StandardButton.Cancel)
        if r != QMessageBox.StandardButton.Yes:
            return
        view = self._view_of(project)
        doc = project.remove_branch(index)
        self._discard(doc, view.drop(doc))
        self._release_memory_soon()

    def _discard(self, doc: Document, canvas: CanvasView | None):
        """Free a branch (and its canvas) that is no longer shown anywhere."""
        self.undo_group.removeStack(doc.undo_stack)
        if canvas is not None:
            canvas.dispose()
            canvas.deleteLater()
        doc.dispose()
        doc.deleteLater()

    def _fill_branch_menu(self):
        """List the branches at the bottom of the Branch menu, to switch between them."""
        for a in self._branch_switch_actions:
            self.branch_menu.removeAction(a)
            a.deleteLater()
        self._branch_switch_actions = []
        if self.project is None:
            return
        self._branch_switch_actions.append(self.branch_menu.addSeparator())
        for i, doc in enumerate(self.project.branches):
            a = self.branch_menu.addAction(f"{doc.name}    ({doc.width} × {doc.height})")
            a.setCheckable(True)
            a.setChecked(i == self.project.current)
            a.triggered.connect(lambda _=False, i=i: self.switch_branch(i))
            self._branch_switch_actions.append(a)

    def close_tab(self, index: int) -> bool:
        if index < 0:
            return True
        view = self.tabs.widget(index)
        project = view.project
        self._wait_for_saves(project)   # a save still running decides whether it's dirty
        if project.is_dirty:
            self.tabs.setCurrentIndex(index)
            r = QMessageBox.question(
                self, APP_TITLE, f"“{project.name}” has unsaved changes. Save before closing?",
                QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Discard |
                QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Save)
            if r == QMessageBox.StandardButton.Cancel:
                return False
            if r == QMessageBox.StandardButton.Save and not self.save(wait=True):
                return False
        view.dispose()
        self.tabs.removeTab(index)
        for doc in list(project.branches):
            self._discard(doc, view.drop(doc))
        view.deleteLater()
        project.deleteLater()
        if self.recovery is not None:
            self.recovery.remove(project)   # saved or discarded: its copy isn't needed any more
        self._watch_files()
        # Run after Qt has processed the deferred deletions above.
        self._release_memory_soon()
        return True

    def closeEvent(self, e):
        while self.tabs.count():
            if not self.close_tab(self.tabs.count() - 1):
                e.ignore()
                return
        e.accept()

    # ================================================================== file operations
    def new_project(self):
        dlg = NewProjectDialog(self)
        if dlg.exec():
            self.create_project(dlg.project_name(), *dlg.project_size(), dlg.background())

    def create_project(self, name, w, h, background):
        """A new project: a canvas filled with `background` (None = transparent) and one
        empty layer on it."""
        self.add_project(Project.new(name, w, h, background))

    def open_dialog(self):
        flt = f"Projects and images (*{PROJECT_EXT} {_image_filter()});;Magical Pillow Project (*{PROJECT_EXT});;" \
              f"Images ({_image_filter()});;All files (*)"
        paths, _ = QFileDialog.getOpenFileNames(self, "Open", "", flt)
        for p in paths:
            self.open_path(p)

    def open_path(self, path) -> bool:
        path = Path(path)
        for i, view in enumerate(self._views()):
            if view.project.path == path:
                self.tabs.setCurrentIndex(i)
                return True
        project = self._load(path)
        if project is None:
            return False
        self.add_project(project)
        return True

    def _load(self, path: Path) -> Project | None:
        """Read a project or image file; shows an error and returns None if that fails."""
        try:
            project = Project.load(path) if path.suffix.lower() == PROJECT_EXT else Project.from_image(path)
        except Exception as exc:
            QMessageBox.critical(self, APP_TITLE, f"Could not open {path.name}:\n\n{exc}")
            return None
        self._show_load_warnings(project, path.name)
        return project

    def _show_load_warnings(self, project: Project, what: str):
        """Tell the user about problems that didn't stop a project from opening (e.g. an
        undo history that couldn't be read)."""
        if project.load_warnings:
            QMessageBox.warning(self, APP_TITLE, f"{what} was opened, but:\n\n" + "\n\n".join(project.load_warnings))

    def save(self, wait: bool = False) -> bool:
        """Save the current project (asks for a name the first time). The writing happens
        in the background unless `wait`; see `_save_to`."""
        if self.project is None:
            return False
        if self.project.path is None or self.project.path.suffix.lower() != PROJECT_EXT:
            return self.save_as(wait)
        return self._save_to(self.project.path, wait)

    def save_as(self, wait: bool = False) -> bool:
        if self.project is None:
            return False
        p = self.project
        start = str(p.path.with_suffix(PROJECT_EXT)) if p.path else f"{p.name}{PROJECT_EXT}"
        path, _ = QFileDialog.getSaveFileName(self, "Save Project", start, f"Magical Pillow Project (*{PROJECT_EXT})")
        if not path:
            return False
        path = Path(path)
        if path.suffix.lower() != PROJECT_EXT:
            path = path.with_suffix(PROJECT_EXT)
        return self._save_to(path, wait)

    def _save_to(self, path: Path, wait: bool = False) -> bool:
        """Save the current project to `path` without blocking the window.

        `Project.prepare_save` collects the layers on this thread (fast: the images are
        shared copy-on-write), the save lane encodes and writes them (2.6 s for a
        6000×4000 project with 11 layers), and `finish_save` marks the project saved when
        that is done. The user can keep editing meanwhile; those edits stay unsaved.
        With `wait` (saving before closing a tab), this returns only when the file is
        written, and returns whether that worked. Without it, it returns True once the
        save has started; errors are shown when they happen.
        """
        project = self.project
        if not self._may_overwrite(project, path):
            return False
        try:
            job = project.prepare_save(path, history=self.prefs.history_in_files)
        except Exception as exc:
            QMessageBox.critical(self, APP_TITLE, f"Could not save:\n\n{exc}")
            return False
        project.saves_running += 1
        outcome = {}

        def done(job):                  # UI thread
            project.saves_running -= 1
            project.finish_save(job)
            outcome["ok"] = True
            if job.warnings:
                self.statusBar().showMessage(f"Saved {job.path}. " + " ".join(job.warnings), 10000)
            else:
                self.statusBar().showMessage(f"Saved {job.path}", 4000)
            if self.recovery is not None and not project.is_dirty:
                self.recovery.remove(project)
            self._watch_files()

        def failed(exc):                # UI thread
            project.saves_running -= 1
            outcome["ok"] = False
            self.statusBar().clearMessage()
            QMessageBox.critical(self, APP_TITLE, f"Could not save {path.name}:\n\n{exc}")

        self.statusBar().showMessage(f"Saving {path.name}…")
        self.save_lane.submit(job.run, done, failed)
        if wait:
            self._wait_for_saves(project)
            return outcome.get("ok", False)
        return True

    def _wait_for_saves(self, project: Project):
        """Block until the project's background saves are done (before closing it).

        Runs the event loop so the save's "done" callback can arrive, but without user
        input, so nothing can be clicked or edited meanwhile.
        """
        if not project.saves_running:
            return
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            flags = QEventLoop.ProcessEventsFlag.ExcludeUserInputEvents | QEventLoop.ProcessEventsFlag.WaitForMoreEvents
            while project.saves_running:
                QApplication.processEvents(flags)
        finally:
            QApplication.restoreOverrideCursor()

    def export(self):
        """Export the current branch."""
        filters = {"PNG (*.png)": ".png", "JPEG (*.jpg *.jpeg)": ".jpg", "WebP (*.webp)": ".webp",
                   "BMP (*.bmp)": ".bmp", "TIFF (*.tif *.tiff)": ".tif"}
        p = self.project
        stem = p.name if len(p.branches) == 1 else f"{p.name} - {self.doc.name}"
        start = str((p.path.parent if p.path else Path.cwd()) / f"{stem}.png")
        path, chosen = QFileDialog.getSaveFileName(self, f"Export Image ({self.doc.name})", start, ";;".join(filters))
        if not path:
            return
        path = Path(path)
        if not path.suffix:
            path = path.with_suffix(filters.get(chosen, ".png"))
        opaque = path.suffix.lower() in (".jpg", ".jpeg", ".bmp")
        img = self.doc.composite(QColor("white") if opaque else None)
        if not img.save(str(path), quality=92):
            QMessageBox.critical(self, APP_TITLE, f"Could not export to {path}")
            return
        self.statusBar().showMessage(f"Exported {path}", 4000)
        for view in self._views():   # exported over the image a project was opened from
            if view.project.path is not None and view.project.path.resolve() == path.resolve():
                view.project.disk_stamp = file_stamp(path)

    def import_layer(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import Image as Layer", "", f"Images ({_image_filter()})")
        if not path:
            return
        img = QImage(path)
        if img.isNull():
            QMessageBox.critical(self, APP_TITLE, f"Could not read {path}")
            return
        self._add_image_layer(img, Path(path).stem)

    def _add_image_layer(self, img, name):
        """Add `img` as a new layer: at the selection, or centered on the canvas. A picture
        bigger than the canvas is kept whole (move it with the Move tool)."""
        doc = self.doc
        if doc.selection is not None:
            pos = doc.selection.topLeft()
        else:
            pos = QRect(0, 0, img.width(), img.height()).translated(
                (doc.width - img.width()) // 2, (doc.height - img.height()) // 2).topLeft()
        doc.add_layer(name, img.convertToFormat(imageops.WORK_FORMAT), pos=pos)
        doc.set_selection(QRect(pos, img.size()))

    # ================================================================== edit
    def copy(self, merged: bool = False):
        rect = self.doc.work_rect()
        img = self.doc.composite(rect=rect) if merged else self.doc.layer_region(self.doc.active, rect)
        QGuiApplication.clipboard().setImage(img)
        self.statusBar().showMessage(f"Copied {rect.width()} × {rect.height()}", 2500)

    def cut(self):
        if confirm_pixels(self, self.doc):
            self.copy()
            self.clear("Cut")

    def clear(self, text="Clear"):
        if confirm_pixels(self, self.doc):
            self.doc.apply_op("clear", {}, text)

    def fill_selection(self):
        if confirm_pixels(self, self.doc):
            self.doc.apply_op("fill_color", {"color": QColor(self.tools.paint_color())}, "Fill selection")

    def paste(self):
        img = QGuiApplication.clipboard().image()
        if img.isNull():
            self.statusBar().showMessage("The clipboard does not contain an image.", 3000)
            return
        if self.doc is None:
            layer = Layer("pasted", img.convertToFormat(imageops.WORK_FORMAT))
            self.add_project(Project("Pasted image", Document(FIRST_BRANCH, img.width(), img.height(),
                                                              layers=[layer])))
        else:
            self._add_image_layer(img, "pasted")

    # ================================================================== image
    def canvas_properties(self, scale: bool = False):
        """The canvas's size and fill color. Resize Image and Canvas Size open this dialog
        with "Scale the image" on or off."""
        doc = self.doc
        dlg = CanvasDialog(doc.width, doc.height, doc.canvas_color, scale, parent=self)
        if not dlg.exec():
            return
        doc.set_canvas_color(dlg.chosen_color())
        if dlg.size_changed():
            if dlg.scale_image():
                cut = doc.scale(*dlg.chosen_size())
                if cut:
                    self.statusBar().showMessage(
                        f"Pixels outside the canvas were removed from {', '.join(cut)}: "
                        "scaled, they would have been too big.", 8000)
            else:
                doc.resize_canvas(*dlg.chosen_size(), *dlg.anchor_xy())

    def resize_image(self):
        self.canvas_properties(scale=True)

    def canvas_size(self):
        self.canvas_properties(scale=False)

    def crop(self):
        if self.doc.selection is None:
            self.statusBar().showMessage("Make a selection first (Select tool, M).", 3000)
            return
        self.doc.crop(self.doc.selection)

    def _rotate(self, deg):
        self.doc.rotate(deg)

    def _flip_image(self, horizontal: bool):
        self.doc.flip(horizontal)

    def _flip_layer(self, horizontal: bool):
        if confirm_pixels(self, self.doc):
            self.doc.apply_op("flip", {"horizontal": horizontal}, "Flip layer")

    def _rotate_layer_180(self):
        if confirm_pixels(self, self.doc):
            self.doc.apply_op("rotate180", {}, "Rotate layer")

    def rasterize_layer(self):
        if self.doc.active_layer.text is None:
            self.statusBar().showMessage("The selected layer is not a text layer.", 3000)
        else:
            self.doc.rasterize_layer(self.doc.active)

    # ================================================================== filters
    def run_pil_op(self, fn, name: str, params: dict):
        """Apply a Pillow operation to the active layer (inside the selection), as one undo step.

        The work runs on a background thread (see jobs.py), so the UI stays smooth; the
        undo step is added when it's done.
        """
        if self.doc is None or not confirm_pixels(self, self.doc):
            return
        params = dict(params)   # the history re-runs this later with the same settings
        if "seed" in inspect.signature(fn).parameters and params.get("seed") is None:
            params["seed"] = random.getrandbits(32)   # random effects must repeat exactly
        if ops.filter_function(name) is not fn:
            raise ValueError(f"{name} is not the registered filter of that name")
        # The undo step stores the filter's name and settings (ops.py "filter"); the same
        # function runs in the background now and on the UI thread when the history
        # replays, so both give the same pixels.
        recipe = {"name": name, "params": params}
        doc = self.doc
        self._start_apply(doc, recipe, name, doc.active, doc.work_rect())

    def _start_apply(self, doc, recipe: dict, name: str, index: int, rect):
        """Run `op` on layer `index` of `doc` in the background, then record it.

        If the layer's pixels changed while it ran (the user kept drawing, undid, …), the
        result would be stale, so it starts again on the new pixels. That way Apply never
        has to block editing.
        """
        if doc.disposed or index >= len(doc.layers):
            return
        layer = doc.layers[index]
        base = QImage(layer.image)                # shares pixels (copy-on-write): free
        key = doc.layer_key(index)
        rect = QRect(rect)                        # canvas coordinates
        local = rect.translated(-layer.x, -layer.y)
        op, _inverse = document.make_pixel_op("filter", recipe)

        def work():                               # worker thread
            t = time.perf_counter()
            out = op(base.copy(local))
            return out, time.perf_counter() - t

        def done(res):                            # UI thread
            out, seconds = res
            if doc.apply_result("filter", recipe, name, index, rect, key, out, seconds):
                self.statusBar().showMessage(f"Applied {name}", 2500)
            elif not doc.disposed:
                self._start_apply(doc, recipe, name, index, rect)

        def failed(exc):
            QMessageBox.critical(self, APP_TITLE, f"{name} failed:\n\n{exc}")

        self.apply_lane.submit(work, done, failed)
        self.statusBar().showMessage(f"Applying {name}…")

    # ================================================================== files changed on disk
    def _watch_files(self):
        """Watch exactly the files of the open projects. Called after anything that adds,
        removes or rewrites one.

        Every path is removed and added again, even if `files()` still lists it: a file
        replaced by a rename (as our own save does, and many programs) is a new file, and
        whether the old watch follows it depends on the system. It's a handful of files,
        so re-adding them all is cheap. (Activating the window checks again anyway.)
        """
        if self._watcher.files():
            self._watcher.removePaths(self._watcher.files())
        wanted = [str(v.project.path) for v in self._views()
                  if v.project.path is not None and v.project.path.exists()]
        if wanted:
            self._watcher.addPaths(wanted)

    def _on_file_changed(self, _path: str):
        self._disk_timer.start()      # several events come in a burst: check once

    def changeEvent(self, e):
        super().changeEvent(e)
        if e.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            self._disk_timer.start()  # changes made while the user was in another program

    def _check_disk(self):
        """Ask about open files that another program changed or deleted.

        Each project remembers its file's (time, size) from when we last read or wrote
        it (`disk_stamp`). This runs only while our window is active, so nothing pops up
        while the user works in the other program; a change made meanwhile is noticed
        when they come back. Each new state of the file is asked about once.
        """
        self._watch_files()
        if not self.isActiveWindow() or QApplication.activeModalWidget() is not None:
            return                    # asked again on the next activation
        for view in self._views():
            p = view.project
            if p.path is None or p.saves_running:
                continue              # our own save; it sets disk_stamp when it is done
            st = file_stamp(p.path)
            # A deleted file has no stamp (None), which must not match "never asked" (None).
            key = st if st is not None else "deleted"
            if st == p.disk_stamp or key == p.disk_answered:
                continue
            p.disk_answered = key
            self.tabs.setCurrentWidget(view)
            if st is None:
                QMessageBox.warning(self, APP_TITLE,
                                    f"“{p.path.name}” was deleted or moved by another program.\n\n"
                                    "The project is still open here. Save it to keep it.")
                p._structure_dirty = True
                continue
            lose = "\n\nYour unsaved changes here would be lost." if p.is_dirty else ""
            box = QMessageBox(QMessageBox.Icon.Question, APP_TITLE,
                              f"“{p.path.name}” was changed by another program.\n\n"
                              f"Load the new version from disk, or keep the one open here?{lose}",
                              parent=self)
            reload_button = box.addButton("Load from disk", QMessageBox.ButtonRole.AcceptRole)
            box.addButton("Keep this version", QMessageBox.ButtonRole.RejectRole)
            box.exec()
            if box.clickedButton() is reload_button:
                self._reload(view)
            else:
                p._structure_dirty = True   # differs from the file now: saving is needed

    def _reload(self, view: "ProjectView"):
        """Replace a project by a fresh copy of its file, in the same tab position."""
        old = view.project
        new = self._load(old.path)
        if new is None:
            return
        index = self.tabs.indexOf(view)
        for b in old.branches:           # closing must not ask "Save changes?"
            b.undo_stack.setClean()
        old._structure_dirty = False
        self.close_tab(index)
        self.add_project(new)
        self.tabs.tabBar().moveTab(self.tabs.indexOf(self._view_of(new)), index)
        self.tabs.setCurrentIndex(index)

    def _may_overwrite(self, project: Project, path: Path) -> bool:
        """Before saving over `path`: if another program changed it since we last read or
        wrote it (and the user wasn't asked about that yet), ask first."""
        if project.path is None or path != project.path or project.disk_stamp is None:
            return True
        st = file_stamp(path)
        if st is None or st == project.disk_stamp or st == project.disk_answered:
            return True
        r = QMessageBox.question(self, APP_TITLE,
                                 f"“{path.name}” was changed by another program since you opened it.\n\n"
                                 "Save over it anyway? The other program's changes would be lost.",
                                 QMessageBox.StandardButton.Save | QMessageBox.StandardButton.Cancel,
                                 QMessageBox.StandardButton.Cancel)
        if r != QMessageBox.StandardButton.Save:
            return False
        project.disk_answered = st
        return True

    # ================================================================== autosave
    def start_autosave(self, session: "recovery.Session"):
        """Autosave changed projects into `session`'s folder from now on (see recovery.py),
        if autosave is on in Preferences."""
        self.recovery = session
        self.apply_preferences()

    def apply_preferences(self):
        """Use `self.prefs` (after start and after the Preferences dialog)."""
        if self.recovery is not None and self.prefs.autosave:
            if not self._autosave_timer.isActive():
                self._autosave_timer.start()
        else:
            self._autosave_timer.stop()

    def preferences(self):
        dlg = PreferencesDialog(self.prefs, self)
        if dlg.exec():
            self.prefs = dlg.preferences()
            self.prefs.save()
            self.apply_preferences()

    def _autosave_tick(self):
        """Every AUTOSAVE_CHECK_MS: autosave each project that changed since its last copy,
        if the Preferences' minutes have passed since that copy or its number of edits
        were made."""
        if self.recovery is None or not self.prefs.autosave:
            return
        seconds, max_edits = self.prefs.autosave_minutes * 60, self.prefs.autosave_edits
        for view in self._views():
            p = view.project
            if not p.is_dirty:
                # Saved, or undone back to the saved state: the file on disk is enough.
                if self.recovery.has_copy(p):
                    self.recovery.remove(p)
                p.autosaved_edits = p.edit_count
                continue
            edits = p.edit_count - p.autosaved_edits
            if edits == 0 or p.saves_running:
                continue
            canvas = view.currentWidget()
            if canvas is not None and canvas.stroking:
                continue      # half a stroke: try again next time
            if recovery.now() - p.last_autosave >= seconds or edits >= max_edits:
                self.autosave(p)

    def autosave(self, project: Project):
        """Write a recovery copy of `project` in the background. It doesn't change the
        project's own file, path or unsaved state."""
        session = self.recovery
        path = session.file_for(project)
        edits = project.edit_count
        project.last_autosave = recovery.now()   # also when it fails: retry after the interval
        try:
            job = project.prepare_save(path, history=self.prefs.history_in_autosave, autosave=True)
        except Exception as exc:
            self.statusBar().showMessage(f"Autosave failed: {exc}", 6000)
            return
        original, name = project.path, project.name
        project.saves_running += 1

        def done(_job):                  # UI thread
            project.saves_running -= 1
            if self._view_of(project) is None:
                session.remove(project)  # closed meanwhile (close_tab waits, but be safe)
                return
            session.wrote(project, path, original, name)
            project.autosaved_edits = edits
            self.statusBar().showMessage("Autosaved", 1500)

        def failed(exc):                 # UI thread; no dialog, it would pop up every few minutes
            project.saves_running -= 1
            self.statusBar().showMessage(f"Autosave failed: {exc}", 6000)

        self.save_lane.submit(job.run, done, failed)

    def restore(self, orphans: "recovery.Orphans", entries: list["recovery.Entry"]):
        """Open autosaved copies left by a crash. Each opens under its original name and
        file, marked unsaved, with its undo history if the copy has one. Its copy moves
        into this app's recovery folder, so it stays safe until the user saves it."""
        for entry in list(entries):
            try:
                project = Project.load(entry.file)
            except Exception as exc:
                QMessageBox.critical(self, APP_TITLE, f"Could not restore “{entry.name}”:\n\n{exc}")
                continue
            self._show_load_warnings(project, f"“{entry.name}”")
            project.path = entry.original_path
            project.name = entry.name
            # The file as it is now: the restored copy is newer, so don't call it "changed".
            project.disk_stamp = file_stamp(project.path) if project.path else None
            project._structure_dirty = True          # unsaved: the file on disk is older
            self.add_project(project)
            if self.recovery is not None:
                target = self.recovery.file_for(project)
                os.replace(entry.file, target)
                self.recovery.wrote(project, target, project.path, project.name)
            orphans.forget(entry)

    def _lanes_busy(self) -> bool:
        return self.apply_lane.busy or self.preview_lane.busy or self.save_lane.busy

    def _lanes_busy_changed(self, *_):
        busy = self._lanes_busy()
        self.busy_bar.setVisible(busy)
        if not busy and self._release_pending:
            self._release_memory_soon()

    def _release_memory_soon(self):
        """Give freed memory back to the OS after a tab or branch is closed.

        Runs a moment later, after Qt has processed the deferred deletions. If a filter
        is still running in the background, it waits until the job is done: the job frees
        its big temporary images when it finishes, and a trim before that would leave
        hundreds of MB that the process no longer uses but still holds.
        """
        self._release_pending = True
        QTimer.singleShot(250, self._release_memory_now)

    def _release_memory_now(self):
        if not self._release_pending or self._lanes_busy():
            return   # nothing to do, or _lanes_busy_changed calls us again when idle
        if document.packing():
            QTimer.singleShot(250, self._release_memory_now)   # checkpoint compression still running
            return
        self._release_pending = False
        release_memory()

    def _menu_filter(self, name, fn, specs):
        """Filters without settings run straight away; the others open their panel with
        that filter selected, so its settings are ready to change."""
        if not specs:
            self.run_pil_op(fn, name, {})
        else:
            panel_name = "Effects" if name in effects.EFFECTS else "Filters"
            self.open_panel(panel_name)
            self.panels[panel_name].select(name)

    # ================================================================== help
    def about(self):
        QMessageBox.about(self, "About Magical Pillow",
                          "<h2>Magical Pillow</h2><p>Yet another image editing software.</p>"
                          "<p>Built with PySide6 and Pillow.</p>")

    def show_shortcuts(self):
        rows = "".join(f"<tr><td><b>{key}</b></td><td>{label}</td></tr>" for label, key in TOOLS.values())
        QMessageBox.information(
            self, "Keyboard Shortcuts",
            "<table cellspacing=4>" + rows +
            "<tr><td><b>[ / ]</b></td><td>Brush size</td></tr>"
            "<tr><td><b>X</b></td><td>Swap pen/fill colors</td></tr>"
            "<tr><td><b>Arrows</b></td><td>Move tool: nudge the layer 1 px (Shift: 10 px)</td></tr>"
            "<tr><td><b>Space + drag</b></td><td>Pan (also middle mouse)</td></tr>"
            "<tr><td><b>Ctrl + wheel</b></td><td>Zoom</td></tr>"
            "<tr><td><b>Shift</b></td><td>Constrain line angle / square shapes</td></tr>"
            "<tr><td><b>Esc</b></td><td>Cancel stroke / deselect</td></tr></table>")

