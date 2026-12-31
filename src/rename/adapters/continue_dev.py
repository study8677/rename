"""Continue (continue.dev VS Code / JetBrains extension) adapter.

⚠️ Experimental — Continue's session schema evolves frequently and we can
only verify it against the version installed at the time of writing.
PRs to track schema changes are welcome.

Storage (cross-platform, in the user's home dir):

  ~/.continue/sessions/<sessionId>.json

Each file is a self-contained session record roughly shaped like:

  {
    "sessionId": "...",
    "title": "Untitled" | "user-set title",
    "history": [
      { "message": { "role": "user", "content": "..." } },
      { "message": { "role": "assistant", "content": "..." } },
      ...
    ],
    "workspaceDirectory": "/path/to/cwd",
    ...
  }
"""

from __future__ import annotations

import stat
from pathlib import Path

from .. import util
from ..models import Message, Session
from .base import Adapter

_SESSIONS_DIR = Path.home() / ".continue" / "sessions"
_MAX_MESSAGES = 40


def _sessions_dir() -> Path | None:
    if _SESSIONS_DIR.is_dir():
        return _SESSIONS_DIR
    return None


class ContinueAdapter(Adapter):
    name = "continue"
    label = "Continue"

    def available(self) -> bool:
        return _sessions_dir() is not None

    def discover(self, since: float) -> list[Session]:
        self.discovery_incomplete = False
        root = _sessions_dir()
        if not root:
            return []
        sessions: list[Session] = []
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
            sid = data.get("sessionId")
            if not isinstance(sid, str) or not sid:
                sid = path.stem
            title = data.get("title")
            cwd = data.get("workspaceDirectory") or data.get("workspace")
            sessions.append(
                Session(
                    tool=self.name,
                    id=sid,
                    title=title if isinstance(title, str) and title.strip() else None,
                    last_active=last_active,
                    cwd=cwd if isinstance(cwd, str) else None,
                    meta={"file": str(path), "version": info},
                )
            )
        return sessions

    def read_transcript(self, session: Session) -> list[Message]:
        path = Path(session.meta.get("file") or "")
        try:
            data = util.json_object(util.read_regular(path).decode("utf-8"), unique_keys=True)
        except (OSError, ValueError, RecursionError):
            return []
        out: list[Message] = []
        items = data.get("history")
        if not isinstance(items, list):
            return []
        for item in items[-_MAX_MESSAGES:]:
            msg = item.get("message") if isinstance(item, dict) else None
            if not isinstance(msg, dict):
                continue
            role = msg.get("role")
            content = msg.get("content")
            if role not in ("user", "assistant") or not isinstance(content, str):
                continue
            out.append(Message(role=role, text=content))
        return out

    def set_title(self, session: Session, title: str) -> None:
        path = Path(session.meta["file"])
        util.update_json_title(path, title, version=session.meta.get("version"))
