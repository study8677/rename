"""Zed (zed.dev) Assistant adapter.

⚠️ Experimental — Zed Assistant's storage layout has shifted between
releases (legacy ``conversations/`` dir vs. the newer SQLite-backed
``threads``). This adapter targets the file-based layout commonly seen
today; PRs to track newer storage are welcome.

Storage:

  ~/Library/Application Support/Zed/conversations/<uuid>.json     # macOS
  ~/.config/Zed/conversations/<uuid>.json                          # Linux
  %APPDATA%/Zed/conversations/<uuid>.json                          # Windows

Each file mirrors Zed's in-memory ``Thread``: a top-level ``summary``
string (Zed's auto-title), a ``messages`` list of ``{ role, text }``
objects, and a ``project`` hint for cwd.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from .. import util
from ..models import Message, Session
from .base import Adapter

_MAX_MESSAGES = 40


def _store_dir() -> Path | None:
    candidates = [
        Path.home() / "Library/Application Support/Zed/conversations",        # macOS
        Path.home() / ".config/Zed/conversations",                            # Linux
    ]
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "Zed/conversations")
    for c in candidates:
        if c.is_dir():
            return c
    return None


class ZedAdapter(Adapter):
    name = "zed"
    label = "Zed"

    def available(self) -> bool:
        return _store_dir() is not None

    def discover(self, since: float) -> list[Session]:
        self.discovery_incomplete = False
        root = _store_dir()
        if not root:
            return []
        out: list[Session] = []
        for path, info in self._entries(root, ".json"):
            if not stat.S_ISREG(info.st_mode):
                continue
            last_active = info.st_mtime
            try:
                data = util.json_object(util.read_regular(path).decode("utf-8"), unique_keys=True)
            except (OSError, ValueError, RecursionError) as exc:
                self.discovery_warning(exc)
                continue
            if last_active < since:
                continue
            sid = path.stem
            title = data.get("summary") or data.get("title")
            cwd = None
            project = data.get("project") or {}
            if isinstance(project, dict):
                cwd = project.get("path") or project.get("root")
            out.append(
                Session(
                    tool=self.name,
                    id=sid,
                    title=title if isinstance(title, str) and title.strip() else None,
                    last_active=last_active,
                    cwd=cwd if isinstance(cwd, str) else None,
                    meta={"file": str(path), "version": info},
                )
            )
        return out

    def read_transcript(self, session: Session) -> list[Message]:
        path = Path(session.meta.get("file") or "")
        try:
            data = util.json_object(util.read_regular(path).decode("utf-8"), unique_keys=True)
        except (OSError, ValueError, RecursionError):
            return []
        msgs: list[Message] = []
        items = data.get("messages")
        if not isinstance(items, list):
            return []
        for item in items[-_MAX_MESSAGES:]:
            if not isinstance(item, dict):
                continue
            role = item.get("role")
            text = item.get("text") or item.get("content")
            if role not in ("user", "assistant") or not isinstance(text, str):
                continue
            msgs.append(Message(role=role, text=text))
        return msgs

    def set_title(self, session: Session, title: str) -> None:
        path = Path(session.meta["file"])
        util.update_json_title(
            path, title, prefer_summary=True, version=session.meta.get("version"),
        )
