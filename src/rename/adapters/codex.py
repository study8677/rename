"""Codex adapter.

SQLite stores thread activity and rollout paths. Desktop uses indexed names
from ``session_index.jsonl`` when present. Use the Codex app server to change
these names so Codex handles persistence and locking.
"""

from __future__ import annotations

import json
import math
import os
import queue
import re
import shutil
import sqlite3
import stat
import subprocess
import threading
import time
from pathlib import Path

from .. import __version__, util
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
    try:
        entries = list(root.iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return None

    versions = []
    for path in entries:
        match = _VER_RE.fullmatch(path.name)
        if not match and path.name != "state.sqlite":
            continue
        try:
            info = path.stat()
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            versions.append((int(match[1]) if match else -1, path))
    return max(versions)[1] if versions else None


def _content_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            b.get("text", "")
            for b in content
            if isinstance(b, dict) and isinstance(b.get("text"), str)
        ]
        return "\n".join(parts)
    return ""


def _thread_fields(con: sqlite3.Connection) -> list[str]:
    columns = {row[1] for row in con.execute("PRAGMA table_info(threads)")}
    if not set(_MIN_COLS.split(",")).issubset(columns):
        raise ValueError("missing Codex thread columns")
    return [c for c in _FULL_COLS.split(",") if c in columns]


def _check_thread(con: sqlite3.Connection, session: Session) -> None:
    if "version" not in session.meta:
        return
    fields = _thread_fields(con)
    rows = con.execute(
        f"SELECT {','.join(fields)} FROM threads WHERE id = ?", (session.id,),
    ).fetchmany(2)
    if rows != [session.meta["version"]]:
        raise RuntimeError("Codex thread changed during rename")
    if "rollout_version" in session.meta:
        path, info = session.meta["rollout_version"]
        util.check_unchanged(info, path.lstat())


def _indexed_titles(path: Path) -> dict[str, str] | None:
    """Only an absent index permits the legacy SQL fallback."""
    titles = {}
    try:
        with util.open_regular(path) as file:
            for line in file:
                try:
                    entry = util.json_object(line, unique_keys=True)
                except (ValueError, RecursionError):
                    continue
                thread_id = entry.get("id")
                name = entry.get("thread_name")
                if isinstance(thread_id, str) and isinstance(name, str) and name.strip():
                    titles[thread_id] = name.strip()
    except FileNotFoundError:
        return None
    return titles


def _set_indexed_title(executable: str, root: Path, thread_id: str, title: str) -> None:
    env = os.environ.copy()
    env["CODEX_HOME"] = str(root)
    with subprocess.Popen(
        [executable, "app-server", "--listen", "stdio://"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        encoding="utf-8", errors="replace",
        env=env,
    ) as server:
        assert server.stdin is not None and server.stdout is not None
        replies: queue.Queue[str | None] = queue.Queue()

        def read_replies():
            try:
                for line in server.stdout:
                    replies.put(line)
            except (OSError, ValueError):
                pass  # A closed pipe is a disconnect, just like EOF.
            finally:
                replies.put(None)

        reader = threading.Thread(target=read_replies, daemon=True)
        reader.start()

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
                except (ValueError, RecursionError):
                    continue
                if not isinstance(reply, dict):
                    continue
                if reply.get("id") == request_id:
                    if "error" in reply:
                        err = reply["error"]
                        msg = err.get("message", str(err)) if isinstance(err, dict) else str(err)
                        raise RuntimeError(f"Codex app server: {msg}")
                    result = reply.get("result")
                    if not isinstance(result, dict):
                        raise RuntimeError("invalid Codex app server result")
                    return result
            raise RuntimeError("Codex app server did not respond in time")

        try:
            send({
                "id": 1, "method": "initialize",
                "params": {"clientInfo": {"name": "rename", "version": __version__}},
            })
            init_result = receive(1)
            codex_home = init_result.get("codexHome")
            if not isinstance(codex_home, str) or not codex_home:
                raise RuntimeError("Codex app server did not report its session store")
            if Path(codex_home).resolve() != root.resolve():
                raise RuntimeError("Codex app server uses a different session store")
            send({"method": "initialized"})
            send({
                "id": 2, "method": "thread/name/set",
                "params": {"threadId": thread_id, "name": title},
            })
            receive(2)
        finally:
            try:
                server.stdin.close()
            except OSError:
                pass
            try:
                server.wait(timeout=2)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
            finally:
                reader.join(timeout=1)


class CodexAdapter(Adapter):
    name = "codex"
    label = "Codex"

    def available(self) -> bool:
        return _find_state_db() is not None

    def discover(self, since: float) -> list[Session]:
        self.discovery_incomplete = False
        try:
            db = _find_state_db()
            if not db:
                return []
            titles = _indexed_titles(db.parent / _INDEX)
            since_ms = int(since * 1000)
            with connect_read(db) as con:
                fields = _thread_fields(con)
                rows = con.execute(
                    f"SELECT {','.join(fields)} FROM threads "
                    "WHERE updated_at_ms >= ? ORDER BY updated_at_ms DESC",
                    (since_ms,),
                ).fetchall()
        except (sqlite3.Error, OSError, ValueError) as exc:
            self.discovery_warning(exc)
            return []
        out: list[Session] = []
        for row in rows:
            r = dict(zip(fields, row))
            if r.get("archived"):  # skip archived threads (truthy flag)
                continue
            updated = r.get("updated_at_ms")
            if not isinstance(r["id"], str) or not r["id"]:
                continue
            if not isinstance(updated, (int, float)) or not updated or not math.isfinite(updated):
                continue
            for key in ("title", "cwd", "rollout_path", "first_user_message"):
                if not isinstance(r.get(key), str):
                    r[key] = None
            out.append(
                Session(
                    tool=self.name,
                    id=r["id"],
                    title=(titles or {}).get(r["id"], r.get("title")),
                    last_active=updated / 1000.0,
                    cwd=r.get("cwd"),
                    meta={
                        "db": str(db),
                        "version": row,
                        "indexed": titles is not None,
                        "indexed_title": (titles or {}).get(r["id"]),
                        "rollout_path": r.get("rollout_path"),
                        "first_user_message": r.get("first_user_message"),
                    },
                )
            )
        return out

    def read_transcript(self, session: Session) -> list[Message]:
        rollout = session.meta.get("rollout_path")
        msgs: list[Message] = []
        if isinstance(rollout, str) and rollout:
            try:
                root = Path(os.path.abspath(session.meta["db"])).parent
                path = root / rollout
                resolved_root = root.resolve(strict=True)
                if (
                    ".." in path.parts
                    or not (path.is_relative_to(root) or path.is_relative_to(resolved_root))
                    or not path.resolve(strict=True).is_relative_to(resolved_root)
                ):
                    raise OSError("rollout is outside the Codex store")
                with util.open_regular(path) as fh:
                    session.meta["rollout_version"] = (path, os.fstat(fh.fileno()))
                    for line in fh:
                        if b'"message"' not in line:
                            continue
                        try:
                            obj = util.json_object(line)
                        except (ValueError, RecursionError):
                            continue
                        if obj.get("type") != "response_item":
                            continue
                        payload = obj.get("payload") or {}
                        if not isinstance(payload, dict) or payload.get("type") != "message":
                            continue
                        role = payload.get("role")
                        if role not in ("user", "assistant"):
                            continue
                        text = _content_text(payload.get("content"))
                        if text.strip():
                            msgs.append(Message(role=role, text=text))
            except (OSError, ValueError, RuntimeError):
                msgs = []
        if not msgs:
            fum = session.meta.get("first_user_message")
            if isinstance(fum, str) and fum:
                return [Message(role="user", text=fum)]
        return msgs

    def set_title(self, session: Session, title: str) -> None:
        db = Path(session.meta["db"])
        index = db.parent / _INDEX
        if db.is_symlink():
            raise OSError(f"refusing to write linked database: {db}")
        titles = _indexed_titles(index)
        if titles is not None:
            executable = _find_codex_executable()
            if not executable:
                raise RuntimeError("Codex CLI is required to update indexed titles")
            if (session.meta.get("indexed") is False
                    or titles.get(session.id) != session.meta.get("indexed_title")):
                raise RuntimeError("Codex index changed during rename")
            # Release our read transaction before the app server takes its own lock.
            with connect_read(db) as con:
                _check_thread(con, session)
            _set_indexed_title(executable, db.parent, session.id, title)
            return
        if session.meta.get("indexed"):
            raise RuntimeError("Codex index changed during rename")
        with connect_write(db) as con:
            _check_thread(con, session)
            result = con.execute(
                "UPDATE threads SET title = ? WHERE id = ?", (title, session.id)
            )
            if result.rowcount != 1:
                raise RuntimeError(f"expected one Codex thread for {session.id}")
