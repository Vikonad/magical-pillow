"""Autosave and crash recovery.

While the app runs, projects with unsaved changes are copied now and then into a
*recovery folder* (never next to the user's own files). If the app quits normally, the
folder is deleted. If it crashes, the folder stays, and the next start offers to restore
what is in it.

Layout, under the app's data folder (`QStandardPaths.AppLocalDataLocation`):

    recovery/
        20261117-101500-4242/        one folder per running app ("session")
            lock                     QLockFile: held while that app runs
            p1.mpillow               the last autosaved copy of a project
            p1.json                  what it is: name, original file, when it was saved

A session folder whose lock can be taken belongs to an app that is no longer running:
those are the ones `find_orphans` offers to restore. Several copies of the app can run
at once; each only ever touches its own folder (and orphans).

The copies are normal `.mpillow` files written by `Project.prepare_save` + `SaveJob.run`
on the window's save lane, so autosave never blocks the window. Undo history isn't part
of a `.mpillow` file, so a restored project starts with an empty history.
See docs/ARCHITECTURE.md, "Autosave and crash recovery".
"""
from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QLockFile, QStandardPaths

AUTOSAVE_CHECK_MS = 30_000     # how often the window looks for projects to autosave
AUTOSAVE_SECONDS = 180         # autosave a changed project at least this often…
AUTOSAVE_EDITS = 25            # …or as soon as this many edits were made since the last copy

ROOT: Path | None = None       # tests point this somewhere else; None = the app's data folder


def recovery_root() -> Path:
    if ROOT is not None:
        return Path(ROOT)
    base = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppLocalDataLocation)
    return Path(base) / "recovery"


def _write_json(path: Path, data: dict):
    """Write JSON under a temporary name, then rename: never a half-written file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


class Session:
    """This app's recovery folder. Holds its lock for as long as the app runs."""

    def __init__(self, root: Path | None = None):
        root = Path(root) if root is not None else recovery_root()
        name = f"{datetime.now():%Y%m%d-%H%M%S}-{os.getpid()}"
        self.folder = root / name
        self.folder.mkdir(parents=True, exist_ok=True)
        self.lock = QLockFile(str(self.folder / "lock"))
        # 0 = never count our lock as stale because of its age (the default, 30 s, is
        # meant for short operations; this lock is held for hours).
        self.lock.setStaleLockTime(0)
        if not self.lock.tryLock(0):
            raise RuntimeError(f"Could not lock the recovery folder {self.folder}")
        self._next = 1

    def file_for(self, project) -> Path:
        """The recovery file of `project` (the id is given out the first time)."""
        rid = getattr(project, "recovery_id", None)
        if rid is None:
            rid = project.recovery_id = f"p{self._next}"
            self._next += 1
        return self.folder / f"{rid}.mpillow"

    def has_copy(self, project) -> bool:
        rid = getattr(project, "recovery_id", None)
        return rid is not None and (self.folder / f"{rid}.json").exists()

    def wrote(self, project, path: Path, original: Path | None, name: str):
        """Record that `path` now holds a copy of `project` (after its file is written).

        The .json is written last: a copy only counts once its description exists."""
        _write_json(path.with_suffix(".json"), {
            "name": name,
            "original_path": str(original) if original is not None else None,
            "saved_at": datetime.now().isoformat(timespec="seconds"),
            "file": path.name,
        })

    def remove(self, project):
        """Delete the project's copy (it was saved, closed, or has no changes any more)."""
        rid = getattr(project, "recovery_id", None)
        if rid is None:
            return
        for suffix in (".json", ".mpillow"):
            (self.folder / f"{rid}{suffix}").unlink(missing_ok=True)

    def close(self):
        """The app quits normally: nothing to recover, delete the whole folder."""
        self.lock.unlock()
        shutil.rmtree(self.folder, ignore_errors=True)


# ---------------------------------------------------------------------------- after a crash
@dataclass
class Entry:
    """One autosaved project left behind by an app that didn't quit normally."""
    folder: Path
    file: Path
    name: str
    original_path: Path | None
    saved_at: datetime

    def describe(self) -> str:
        where = str(self.original_path) if self.original_path else "never saved"
        return f"{self.name}  —  {where}  —  autosaved {self.saved_at:%d %b %Y, %H:%M}"

    def delete(self):
        self.file.unlink(missing_ok=True)
        self.file.with_suffix(".json").unlink(missing_ok=True)


class Orphans:
    """The recovery folders of apps that are no longer running, locked by us while the
    user decides (so a second app starting meanwhile doesn't offer them too)."""

    def __init__(self, own: Path | None = None, root: Path | None = None):
        root = Path(root) if root is not None else recovery_root()
        self.entries: list[Entry] = []
        self._locks: dict[Path, QLockFile] = {}
        if not root.is_dir():
            return
        for folder in sorted(p for p in root.iterdir() if p.is_dir()):
            if own is not None and folder == own:
                continue
            lock = QLockFile(str(folder / "lock"))
            lock.setStaleLockTime(0)          # stale only if its app is gone, never by age
            if not lock.tryLock(0):
                continue                      # another running app owns it
            self._locks[folder] = lock
            found = self._read(folder)
            if not found:
                self._drop_folder(folder)     # crashed with nothing unsaved: just clean up
            self.entries += found

    @staticmethod
    def _read(folder: Path) -> list[Entry]:
        out = []
        for meta in sorted(folder.glob("*.json")):
            try:
                m = json.loads(meta.read_text(encoding="utf-8"))
                file = folder / m["file"]
                if not file.exists():
                    continue
                out.append(Entry(folder, file, m.get("name") or file.stem,
                                 Path(m["original_path"]) if m.get("original_path") else None,
                                 datetime.fromisoformat(m["saved_at"])))
            except (OSError, ValueError, KeyError):
                continue                      # unreadable description: ignore that copy
        return out

    def _drop_folder(self, folder: Path):
        lock = self._locks.pop(folder, None)
        if lock is not None:
            lock.unlock()
        shutil.rmtree(folder, ignore_errors=True)

    def forget(self, entry: Entry):
        """The entry was restored or discarded: delete its files, and its folder when empty."""
        entry.delete()
        self.entries.remove(entry)
        if not any(e.folder == entry.folder for e in self.entries):
            self._drop_folder(entry.folder)

    def release(self):
        """Keep the remaining entries for next time ("Later"): just let go of the locks."""
        for lock in self._locks.values():
            lock.unlock()
        self._locks.clear()


def now() -> float:
    return time.monotonic()
