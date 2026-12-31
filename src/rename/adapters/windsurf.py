"""Windsurf (Codeium) adapter — a Cursor fork.

⚠️ Experimental — Windsurf is a VS Code-based fork of Cursor by Codeium.
Schema appears to mirror Cursor's (state.vscdb with composerHeaders +
composerData), but we rely on those internals being stable across forks.
PRs to track divergence are welcome.

We delegate to the Cursor adapter implementation with the database path
swapped to Windsurf's own user-data directory.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from ..models import Message, Session
from .cursor import CursorAdapter


def _vscdb() -> Path | None:
    candidates = [
        Path.home()
        / "Library/Application Support/Windsurf/User/globalStorage/state.vscdb",   # macOS
        Path.home() / ".config/Windsurf/User/globalStorage/state.vscdb",            # Linux
    ]
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "Windsurf/User/globalStorage/state.vscdb")
    for c in candidates:
        if c.is_file():
            return c
    return None


class WindsurfAdapter(CursorAdapter):
    name = "windsurf"
    label = "Windsurf"

    def _database(self) -> Path | None:
        return _vscdb()

    def read_transcript(self, session: Session) -> list[Message]:
        try:
            return super().read_transcript(session)
        except sqlite3.OperationalError as exc:
            # Some versions have composer headers but no Cursor transcript table.
            if str(exc) == "no such table: cursorDiskKV":
                return []
            raise
