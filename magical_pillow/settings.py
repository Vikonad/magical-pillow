"""User preferences (the Preferences dialog), kept between runs with QSettings.

QSettings stores them where the system keeps app settings (on Linux
`~/.config/Vikonad/Magical Pillow.conf`). Only the Preferences dialog writes them;
the window reads them once at start.
"""
from __future__ import annotations

from dataclasses import dataclass, fields

from PySide6.QtCore import QSettings

from . import recovery


@dataclass
class Preferences:
    autosave: bool = True                                  # write recovery copies at all
    autosave_minutes: int = recovery.AUTOSAVE_SECONDS // 60   # a changed project: at least this often…
    autosave_edits: int = recovery.AUTOSAVE_EDITS          # …or after this many edits
    history_in_files: bool = True                          # Save writes the undo history too
    history_in_autosave: bool = True                       # recovery copies keep the undo history

    @classmethod
    def load(cls, qs: QSettings | None = None) -> "Preferences":
        qs = qs or QSettings()
        out = cls()
        for f in fields(cls):
            default = getattr(out, f.name)
            try:
                setattr(out, f.name, qs.value(f"preferences/{f.name}", default, type=type(default)))
            except (TypeError, ValueError):
                pass    # a broken value in the file: keep the default
        out.autosave_minutes = max(1, min(60, out.autosave_minutes))
        out.autosave_edits = max(1, min(1000, out.autosave_edits))
        return out

    def save(self, qs: QSettings | None = None):
        qs = qs or QSettings()
        for f in fields(self):
            qs.setValue(f"preferences/{f.name}", getattr(self, f.name))
        qs.sync()
