"""Running heavy image work (filters, effects, previews) off the UI thread.

Why threads work here: Pillow and numpy release Python's global lock (the GIL) while they
crunch pixels, so a filter running on a worker thread doesn't stop the UI thread from
painting and handling input. Operations that keep the lock the whole time (none
at the moment, see PROCESS_OPS) run in a separate *process* instead (`run_op`), so they
can't freeze the UI either.

A `Lane` runs one job at a time on its own thread. The work function runs on that thread;
the `done` / `failed` callbacks run back on the UI thread (through a queued Qt signal), so
only they may touch documents and widgets. Two kinds of lane:

- `latest_only=True` (previews): a new job replaces the one waiting in line, so dragging a
  slider never builds up a backlog. The running job still finishes; its result is simply
  ignored by the caller if it is out of date.
- `latest_only=False` (Apply): jobs run in the order they were given.

See docs/ARCHITECTURE.md, "Background work".
"""
from __future__ import annotations

import multiprocessing
import os
import threading
import time
import traceback
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

from PIL import Image
from PySide6.QtCore import QObject, Signal

from . import imageops


class Lane(QObject):
    busy_changed = Signal(bool)
    _finished = Signal(object, object, object)   # job, result, error (worker thread -> UI thread)

    def __init__(self, name: str, latest_only: bool, parent=None):
        super().__init__(parent)
        self.latest_only = latest_only
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
        self._queue: list[tuple] = []     # (work, done, failed) waiting to start
        self._running = False
        # Emitted from the worker thread; Qt delivers it on this object's (the UI) thread.
        self._finished.connect(self._on_finished)

    @property
    def busy(self) -> bool:
        return self._running or bool(self._queue)

    def submit(self, work, done, failed=None):
        """Run `work()` on the worker thread, then `done(result)` (or `failed(exc)`) on the UI thread."""
        if self.latest_only:
            self._queue.clear()
        was_busy = self.busy
        self._queue.append((work, done, failed))
        if not self._running:
            self._start_next()
        if not was_busy:
            self.busy_changed.emit(True)

    def clear_waiting(self):
        """Forget jobs that haven't started yet (the running one still finishes)."""
        self._queue.clear()

    def _start_next(self):
        job = self._queue.pop(0)
        self._running = True
        self._pool.submit(self._run, job)

    def _run(self, job):            # worker thread
        try:
            result, error = job[0](), None
        except Exception as exc:
            traceback.print_exc()
            result, error = None, exc
        try:
            self._finished.emit(job, result, error)
        except RuntimeError:        # the lane was deleted while we worked (app closing)
            pass

    def _on_finished(self, job, result, error):   # UI thread
        self._running = False
        if self._queue:
            self._start_next()      # start the next one before running callbacks (they may submit more)
        _work, done, failed = job
        try:
            if error is None:
                done(result)
            elif failed is not None:
                failed(error)
        finally:
            del job, done, failed   # don't keep documents alive through the finished job
            if not self.busy:
                self.busy_changed.emit(False)

    def shutdown(self):
        self._queue.clear()
        self._pool.shutdown(wait=False, cancel_futures=True)


# ---------------------------------------------------------------------------- processes
# Operations that hold the GIL for their whole run, so a thread would still freeze the UI.
# Empty for now: the only one was Pillow's median filter (~1 s stalls on 4000×3000),
# which is now done with OpenCV (releases the GIL). Every filter/effect is measured to
# block the UI thread for under ~30 ms; add any new offender here.
PROCESS_OPS: set = set()

_process_pool: ProcessPoolExecutor | None = None
_process_lock = threading.Lock()


def _processes() -> ProcessPoolExecutor:
    global _process_pool
    with _process_lock:
        if _process_pool is None:
            # "spawn": a fresh Python started by the app itself. Not "fork" (forking a process
            # that has Qt threads running is unsafe) and not "forkserver" (its helper
            # processes are not the app's children, and they outlived it when it crashed).
            ctx = multiprocessing.get_context("spawn")
            _process_pool = ProcessPoolExecutor(max_workers=2, mp_context=ctx,
                                                initializer=_watch_parent, initargs=(os.getpid(),))
        return _process_pool


def _watch_parent(app_pid: int):
    """Runs in each helper process: quit as soon as the app is gone.

    A normal quit stops the helpers (shutdown_processes), but if the app crashes or is
    killed they would otherwise wait for work forever. When the parent dies, the helper is
    re-parented, so its parent pid changes.
    """
    def watch():
        while os.getppid() == app_pid:
            time.sleep(1)
        os._exit(0)
    threading.Thread(target=watch, daemon=True).start()


def shutdown_processes():
    global _process_pool
    with _process_lock:
        if _process_pool is not None:
            _process_pool.shutdown(wait=False, cancel_futures=True)
            _process_pool = None


def _op_in_process(fn, params: dict, size: tuple[int, int], data: bytes) -> bytes:
    """Runs in a child process: raw RGBA bytes in, raw RGBA bytes out."""
    out = fn(Image.frombytes("RGBA", size, data), **params).convert("RGBA")
    return out.tobytes()


def run_op(fn, region, params: dict):
    """Run a Pillow operation `fn(pil_image, **params)` on a QImage region; returns a QImage.

    Call this from a worker thread. Operations in PROCESS_OPS are sent to a child process
    (the worker thread just waits for it, which doesn't block the UI). The result is the
    same either way, which the undo replay relies on.
    """
    pim = imageops.qimage_to_pil(region)
    if fn in PROCESS_OPS:
        data = _processes().submit(_op_in_process, fn, params, pim.size, pim.tobytes()).result()
        return imageops.pil_to_qimage(Image.frombytes("RGBA", pim.size, data))
    return imageops.pil_to_qimage(fn(pim, **params))
