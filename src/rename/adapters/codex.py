"""Codex adapter.

SQLite stores thread activity and rollout paths. Desktop uses indexed names
from ``session_index.jsonl`` when present. Use the Codex app server to change
these names so Codex handles persistence and locking.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

from .. import __version__
from ..models import Message, Session
from ._sqlite import connect_read, connect_write
from .base import Adapter

_VER_RE = re.compile(r"state_(\d+)\.sqlite$")
_FULL_COLS = "id,title,rollout_path,updated_at_ms,cwd,archived,first_user_message"
_MIN_COLS = "id,title,rollout_path,updated_at_ms"
_INDEX = "session_index.jsonl"
_RPC_TIMEOUT = 15


def _codex_root() -> Path:
    raw = os.environ.get("CODEX_HOME")
    return Path(raw).expanduser() if raw else Path.home() / ".codex"


def _find_codex_executable() -> str | None:
    found = shutil.which("codex")
    if found:
        return found
    for candidate in (
        Path.home() / ".local" / "bin" / "codex",
        Path("/opt/homebrew/bin/codex"),
        Path("/usr/local/bin/codex"),
        Path("/Applications/Codex.app/Contents/Resources/codex"),
    ):
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _find_state_db() -> Path | None:
    root = _codex_root()
    if not root.is_dir():
        return None
    candidates = sorted(
        root.glob("state_*.sqlite"),
        key=lambda p: int(m.group(1)) if (m := _VER_RE.search(p.name)) else -1,
        reverse=True,
    )
    if candidates:
        return candidates[0]
    legacy = root / "state.sqlite"
    return legacy if legacy.exists() else None


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and b.get("text")
        ]
        return "\n".join(parts)
    return ""


def _indexed_titles(path: Path) -> dict[str, str]:
    titles = {}
    try:
        with path.open(encoding="utf-8", errors="replace") as file:
            for line in file:
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(entry, dict):
                    thread_id = entry.get("id")
                    name = entry.get("thread_name")
                    if isinstance(thread_id, str) and isinstance(name, str) and name.strip():
                        titles[thread_id] = name.strip()
    except OSError:
        pass
    return titles


def _set_indexed_title(executable: str, root: Path, thread_id: str, title: str) -> None:
    env = os.environ.copy()
    env["CODEX_HOME"] = str(root)
    with subprocess.Popen(
        [executable, "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        encoding="utf-8",
        env=env,
    ) as server:
        assert server.stdin is not None and server.stdout is not None
        replies: queue.Queue[str | None] = queue.Queue()

        def read_replies():
            try:
                for line in server.stdout:
                    replies.put(line)
            finally:
                replies.put(None)

        threading.Thread(target=read_replies, daemon=True).start()

        def send(message: dict):
            server.stdin.write(json.dumps(message) + "\n")
            server.stdin.flush()

        def receive(request_id: int) -> dict:
            deadline = time.monotonic() + _RPC_TIMEOUT
            while time.monotonic() < deadline:
                try:
                    line = replies.get(timeout=max(0, deadline - time.monotonic()))
                except queue.Empty:
                    break
                if line is None:
                    raise RuntimeError("Codex app server disconnected")
                if not line.strip():
                    continue
                try:
                    reply = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(reply, dict):
                    continue
                if reply.get("id") == request_id:
                    if "error" in reply:
                        err = reply["error"]
                        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                        raise RuntimeError(f"Codex app server: {msg}")
                    result = reply.get("result")
                    return result if isinstance(result, dict) else {}
            raise RuntimeError("Codex app server did not respond in time")

        try:
            send({
                "id": 1, "method": "initialize",
                "params": {"clientInfo": {"name": "rename", "version": __version__}},
            })
            init_result = receive(1)
            codex_home = init_result.get("codexHome")
            if not codex_home or Path(codex_home).resolve() != root.resolve():
                raise RuntimeError("Codex app server uses a different session store")
            send({"method": "initialized"})
            send({
                "id": 2, "method": "thread/name/set",
                "params": {"threadId": thread_id, "name": title},
            })
            receive(2)
        finally:
            server.stdin.close()
            try:
                server.wait(timeout=2)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


class CodexAdapter(Adapter):
    name = "codex"
    label = "Codex"

    def available(self) -> bool:
        return _find_state_db() is not None

    def discover(self, since: float) -> list[Session]:
        db = _find_state_db()
        if not db:
            return []
        titles = _indexed_titles(db.parent / _INDEX)
        since_ms = int(since * 1000)
        con = connect_read(db)
        try:
            try:
                cur = con.execute(
                    f"SELECT {_FULL_COLS} FROM threads "
                    "WHERE updated_at_ms >= ? ORDER BY updated_at_ms DESC",
                    (since_ms,),
                )
            except sqlite3.OperationalError:
                cur = con.execute(
                    f"SELECT {_MIN_COLS} FROM threads "
                    "WHERE updated_at_ms >= ? ORDER BY updated_at_ms DESC",
                    (since_ms,),
                )
            cols = [d[0] for d in cur.description]
            out: list[Session] = []
            for row in cur.fetchall():
                r = dict(zip(cols, row))
                if r.get("archived"):  # skip archived threads (truthy flag)
                    continue
                updated = r.get("updated_at_ms")
                if not updated:
                    continue
                out.append(
                    Session(
                        tool=self.name,
                        id=r["id"],
                        title=titles.get(r["id"], r.get("title")),
                        last_active=updated / 1000.0,
                        cwd=r.get("cwd"),
                        meta={
                            "db": str(db),
                            "rollout_path": r.get("rollout_path"),
                            "first_user_message": r.get("first_user_message"),
                        },
                    )
                )
            return out
        finally:
            con.close()

    def read_transcript(self, session: Session) -> list[Message]:
        rollout = session.meta.get("rollout_path")
        msgs: list[Message] = []
        if rollout and Path(rollout).exists():
            try:
                with open(rollout, "r", encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if '"message"' not in line:
                            continue
                        try:
                            obj = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        if obj.get("type") != "response_item":
                            continue
                        payload = obj.get("payload") or {}
                        if payload.get("type") != "message":
                            continue
                        role = payload.get("role")
                        if role not in ("user", "assistant"):
                            continue
                        text = _content_text(payload.get("content"))
                        if text.strip():
                            msgs.append(Message(role=role, text=text))
            except OSError:
                msgs = []
        if not msgs:
            fum = session.meta.get("first_user_message")
            if fum:
                return [Message(role="user", text=fum)]
        return msgs

    def set_title(self, session: Session, title: str) -> None:
        db = Path(session.meta["db"])
        if (db.parent / _INDEX).exists():
            executable = _find_codex_executable()
            if not executable:
                raise RuntimeError("Codex CLI is required to update indexed titles")
            _set_indexed_title(executable, db.parent, session.id, title)
            return
        con = connect_write(db)
        try:
            con.execute(
                "UPDATE threads SET title = ? WHERE id = ?", (title, session.id)
            )
            con.commit()
        finally:
            con.close()
