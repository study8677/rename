"""Cursor adapter.

Cursor keeps chats ("composers") in the global ``state.vscdb`` SQLite file.
The title shows up in two synchronized places, both of which we update:

  * ``ItemTable['composer.composerHeaders']`` -> JSON ``allComposers[i].name``
    (this is what the chat list renders)
  * ``cursorDiskKV['composerData:<id>']`` -> top-level ``name``

Messages are stored per-bubble at ``cursorDiskKV['bubbleId:<cid>:<bid>']``
(``type`` 1 = user, 2 = assistant), ordered by ``fullConversationHeadersOnly``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
from pathlib import Path

from .. import util
from ..models import Message, Session
from ._sqlite import connect_read, connect_write
from .base import Adapter

_HEADERS_KEY = "composer.composerHeaders"
_MAX_BUBBLES = 40  # only the recent tail matters for naming


def _vscdb() -> Path | None:
    candidates = [
        Path.home()
        / "Library/Application Support/Cursor/User/globalStorage/state.vscdb",  # macOS
        Path.home() / ".config/Cursor/User/globalStorage/state.vscdb",  # Linux
    ]
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "Cursor/User/globalStorage/state.vscdb")
    for c in candidates:
        if c.is_file():
            return c
    return None


def _item(con, key: str) -> str | None:
    row = con.execute("SELECT value FROM ItemTable WHERE key = ?", (key,)).fetchone()
    return row[0] if row else None


def _kv(con, key: str) -> str | None:
    row = con.execute(
        "SELECT value FROM cursorDiskKV WHERE key = ?", (key,)
    ).fetchone()
    return row[0] if row else None


def _ms_to_epoch(value) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if not math.isfinite(v):
        return 0.0
    return v / 1000.0 if v > 1e12 else v


def _blob_version(raw: str | bytes) -> bytes:
    return hashlib.sha256(raw.encode() if isinstance(raw, str) else raw).digest()


def _rich_text(rich) -> str:
    """Best-effort plain text from Cursor's Lexical richText payload."""
    if not rich:
        return ""
    if isinstance(rich, str):
        try:
            rich = json.loads(rich)
        except (ValueError, RecursionError):
            return rich
    out: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("text"), str):
                out.append(node["text"])
            walk(node.get("children"))
        elif isinstance(node, list):
            for child in node:
                walk(child)

    walk(rich.get("root", rich) if isinstance(rich, dict) else rich)
    return " ".join(out).strip()


class CursorAdapter(Adapter):
    name = "cursor"
    label = "Cursor"

    def _database(self) -> Path | None:
        return _vscdb()

    def available(self) -> bool:
        return self._database() is not None

    def discover(self, since: float) -> list[Session]:
        self.discovery_incomplete = False
        db = self._database()
        if not db:
            return []
        try:
            with connect_read(db) as con:
                raw = _item(con, _HEADERS_KEY)
            if not raw:
                return []
            composers = util.json_object(raw, unique_keys=True).get("allComposers", [])
            if not isinstance(composers, list):
                raise ValueError("invalid composer headers")
        except (sqlite3.Error, OSError, TypeError, ValueError, RecursionError) as exc:
            self.discovery_warning(exc)
            return []
        out: list[Session] = []
        for c in composers:
            if not isinstance(c, dict) or c.get("isArchived"):
                continue
            cid = c.get("composerId")
            if not isinstance(cid, str) or not cid:
                continue
            last_active = _ms_to_epoch(
                c.get("lastUpdatedAt") or c.get("createdAt") or 0
            )
            if last_active < since:
                continue
            cwd = None
            wid = c.get("workspaceIdentifier")
            if isinstance(wid, dict) and isinstance(wid.get("uri"), dict):
                cwd = wid["uri"].get("path")
            out.append(
                Session(
                    tool=self.name,
                    id=cid,
                    title=c.get("name") if isinstance(c.get("name"), str) else None,
                    last_active=last_active,
                    cwd=cwd if isinstance(cwd, str) else None,
                    meta={"db": str(db), "header": c},
                )
            )
        return out

    def read_transcript(self, session: Session) -> list[Message]:
        db = session.meta["db"]
        with connect_read(db) as con:
            raw = _kv(con, f"composerData:{session.id}")
            if not raw:
                return []
            try:
                data = util.json_object(raw, unique_keys=True)
            except (TypeError, ValueError, RecursionError):
                return []
            if data.get("composerId", session.id) != session.id or data.get("isArchived"):
                raise RuntimeError(f"composer {session.id}: invalid or archived conversation")
            session.meta["blob_version"] = _blob_version(raw)
            headers = data.get("fullConversationHeadersOnly") or []
            if not isinstance(headers, list):
                return []
            msgs: list[Message] = []
            for h in headers[-_MAX_BUBBLES:]:
                if not isinstance(h, dict):
                    continue
                bid = h.get("bubbleId")
                if not isinstance(bid, str) or not bid:
                    continue
                braw = _kv(con, f"bubbleId:{session.id}:{bid}")
                if not braw:
                    continue
                try:
                    b = util.json_object(braw)
                except (TypeError, ValueError, RecursionError):
                    continue
                plain = b.get("text")
                text = plain.strip() if isinstance(plain, str) else ""
                text = text or _rich_text(b.get("richText"))
                if not text:
                    continue
                role = "user" if b.get("type") == 1 else "assistant"
                msgs.append(Message(role=role, text=text))
            return msgs

    def set_title(self, session: Session, title: str) -> None:
        # Both title copies (list registry + per-composer blob) must move
        # together, atomically. We take the write lock up front (BEGIN
        # IMMEDIATE) to close the read-then-write race with a running Cursor,
        # and roll back on any error so we never commit a half update. Raising
        # here lets the engine log a warning and *not* record a false success.
        db = session.meta["db"]
        with connect_write(db) as con:
            raw = _item(con, _HEADERS_KEY)
            kraw = _kv(con, f"composerData:{session.id}")
            if not raw or not kraw:
                raise RuntimeError(f"composer {session.id}: title rows missing")

            data = util.json_object(raw, unique_keys=True)
            matches = [
                c for c in data.get("allComposers", [])
                if isinstance(c, dict) and c.get("composerId") == session.id
            ]
            if not matches:
                raise RuntimeError(f"composer {session.id} not in composerHeaders")
            header = matches[0]
            cdata = util.json_object(kraw, unique_keys=True)
            if (
                len(matches) != 1 or header.get("isArchived") or cdata.get("isArchived")
                or cdata.get("composerId", session.id) != session.id
                or header != session.meta.get("header", header)
                or ("blob_version" in session.meta
                    and session.meta["blob_version"] != _blob_version(kraw))
            ):
                raise RuntimeError(f"composer {session.id} changed during rename")
            header["name"] = title
            cdata["name"] = title

            r1 = con.execute(
                "UPDATE ItemTable SET value = ? WHERE key = ?",
                (json.dumps(data, ensure_ascii=False, allow_nan=False), _HEADERS_KEY),
            )
            r2 = con.execute(
                "UPDATE cursorDiskKV SET value = ? WHERE key = ?",
                (json.dumps(cdata, ensure_ascii=False, allow_nan=False),
                 f"composerData:{session.id}"),
            )
            if r1.rowcount != 1 or r2.rowcount != 1:
                raise RuntimeError(f"composer {session.id}: update affected no rows or duplicates")
