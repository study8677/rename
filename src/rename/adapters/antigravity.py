"""Antigravity adapter.

Current Antigravity desktop releases use their local ConversationService for
visible titles and title updates. Earlier releases store summaries in two
formats:

* **IDE** (VS Code-based): a VS Code-style ``state.vscdb`` SQLite database at
  ``~/Library/Application Support/Antigravity/...`` (macOS) or
  ``%APPDATA%/Antigravity/...`` (Windows). The
  ``antigravityUnifiedStateSync.trajectorySummaries`` row holds a base64
  envelope nested over another base64 wrapper.
* **Companion App** (standalone): a raw protobuf file at
  ``~/.gemini/antigravity/agyhub_summaries_proto.pb``. Same
  ``CascadeTrajectorySummary`` schema as the IDE store, but without the
  base64/envelope wrapping — entries are stored directly as
  ``repeated TopEntry { string uuid = 1; CascadeTrajectorySummary value = 2 }``.

Schema (reverse-engineered from Antigravity 2.0's bundled file descriptor and
verified against a Companion App ``.pb`` shared on issue #1):

  CascadeTrajectorySummary {
    string    summary              = 1   # ← THE TITLE
    uint32    step_count           = 2
    Timestamp last_modified_time   = 3
    string    trajectory_id        = 4
    enum      status               = 5
    Timestamp created_time         = 7
    Workspaces workspaces          = 9   # repeated WorkspaceFolder
    Timestamp last_user_input_time = 10
    …                                     # plus more metadata fields
  }

Conversation transcripts (the raw chat messages) live at
``~/.gemini/antigravity/conversations/<uuid>.pb`` and are encrypted at rest,
so we never see the raw chat. But Antigravity's agent ALSO writes plain-text
working artifacts to ``~/.gemini/antigravity/brain/<uuid>/`` while it works
— ``task.md``, ``implementation_plan.md``, ``walkthrough.md``, etc., each
with a ``*.metadata.json`` sidecar carrying a human-readable ``summary``.
``read_transcript`` feeds those to the namer, which is enough material to
produce a fresh title when Antigravity's own auto-title has gone stale.

Caveats:
  * The IDE store is a *synced* store (``unifiedStateSync``). A local write
    may be overwritten by cloud sync, or get pushed to other devices. Treat
    ``set_title`` as best-effort while Antigravity is running.
  * The Companion App store is a single file rewritten by atomic rename. On
    Windows, an exclusive file handle held by a running Companion can cause
    the rename to fail; close the app, or wait until it's idle, and retry.
  * Conversations that haven't produced brain artifacts yet (early/short
    chats) yield no transcript — the substance gate will skip those.
"""

from __future__ import annotations

import base64
import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .. import util
from ..models import Message, Session
from . import _proto
from ._antigravity_native import discover_conversations, display_title
from ._sqlite import connect_read, connect_write
from .base import Adapter

_KEY = "antigravityUnifiedStateSync.trajectorySummaries"
_ROOT = Path.home() / ".gemini/antigravity"
_BRAIN_DIR = _ROOT / "brain"
_COMPANION_PB = _ROOT / "agyhub_summaries_proto.pb"
_NATIVE_DB = _ROOT / "conversation_summaries.db"

# Per-artifact and total caps so a giant implementation_plan.md doesn't blow
# the namer's prompt budget. The namer's build_excerpt also trims further.
_MAX_MD_CHARS = 1200
_MAX_MSGS = 12

# CascadeTrajectorySummary field numbers — see the docstring at the top.
_F_SUMMARY = 1
_F_TRAJECTORY_ID = 4
_F_WORKSPACES = 9
_F_LAST_USER_INPUT = 10
_F_LAST_MODIFIED = 3


# --------------------------------------------------------------------------- #
# Store discovery
# --------------------------------------------------------------------------- #
def _state_vscdb() -> Path | None:
    candidates = [
        Path.home()
        / "Library/Application Support/Antigravity/User/globalStorage/state.vscdb",  # macOS
        Path.home() / ".config/Antigravity/User/globalStorage/state.vscdb",  # Linux
    ]
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "Antigravity/User/globalStorage/state.vscdb")
    for c in candidates:
        if c.exists():
            return c
    return None


def _companion_pb() -> Path | None:
    """The Companion App's local store, if present.

    The path is the same on every platform — the Companion uses ``~/.gemini``
    rather than per-OS application directories.
    """
    return _COMPANION_PB if _COMPANION_PB.exists() else None


# --------------------------------------------------------------------------- #
# Parsing — IDE (base64 envelope + base64 wrapper)
# --------------------------------------------------------------------------- #
def _parse_vscdb_entries(envelope_b64: str) -> list[tuple[str, bytes]]:
    """Decode the SQLite text -> [(uuid, CascadeTrajectorySummary-bytes), …]."""
    try:
        envelope = base64.b64decode(envelope_b64, validate=True)
    except (ValueError, TypeError):
        return []
    out: list[tuple[str, bytes]] = []
    # Envelope: repeated TopEntry as field 1, wire-type 2.
    for fn, wt, val, *_ in _proto.iter_fields(envelope):
        if fn != 1 or wt != _proto.WIRE_LEN:
            continue
        uid = None
        wrapper = None
        for f2, w2, v2, *_ in _proto.iter_fields(val):
            if f2 == 1 and w2 == _proto.WIRE_LEN:
                uid = v2.decode("utf-8", errors="replace")
            elif f2 == 2 and w2 == _proto.WIRE_LEN:
                wrapper = v2
        if not uid or wrapper is None:
            continue
        # Wrapper: { value: base64-of-CascadeTrajectorySummary @ field 1 }.
        b64 = None
        for f3, w3, v3, *_ in _proto.iter_fields(wrapper):
            if f3 == 1 and w3 == _proto.WIRE_LEN:
                b64 = v3
                break
        if not b64:
            continue
        try:
            inner = base64.b64decode(b64, validate=True)
        except (ValueError, TypeError):
            continue
        out.append((uid, inner))
    return out


# --------------------------------------------------------------------------- #
# Parsing — Companion App (raw protobuf, no base64)
# --------------------------------------------------------------------------- #
def _parse_pb_entries(pb_bytes: bytes) -> list[tuple[str, bytes]]:
    """Decode the Companion App's raw .pb -> [(uuid, CascadeTrajectorySummary-bytes), …].

    Top-level structure is just ``repeated TopEntry`` — no base64, no
    envelope wrapper. TopEntry's value (field 2) is the CascadeTrajectorySummary
    directly (the IDE store wraps it in an extra base64 layer; the Companion
    doesn't bother).
    """
    out: list[tuple[str, bytes]] = []
    try:
        top = list(_proto.iter_fields(pb_bytes))
    except (ValueError, IndexError):
        return []
    for fn, wt, val, *_ in top:
        if fn != 1 or wt != _proto.WIRE_LEN:
            continue
        uid = None
        inner = None
        try:
            for f2, w2, v2, *_ in _proto.iter_fields(val):
                if f2 == 1 and w2 == _proto.WIRE_LEN:
                    uid = v2.decode("utf-8", errors="replace")
                elif f2 == 2 and w2 == _proto.WIRE_LEN:
                    inner = v2
        except (ValueError, IndexError):
            continue
        if uid and inner is not None:
            out.append((uid, inner))
    return out


# --------------------------------------------------------------------------- #
# Shared CascadeTrajectorySummary helpers
# --------------------------------------------------------------------------- #
def _first_workspace_uri(workspaces_blob: bytes | None) -> str | None:
    """Return the first workspace folder URI from a Workspaces message, if any.

    The inner schema (WorkspaceFolder) isn't in our minimal codec, so we just
    scan one level down for a length-delimited field whose bytes decode to a
    URI-looking string. Any parse misalignment (real-world payloads contain
    fields whose contents aren't valid protobuf) is swallowed — at worst we
    return ``None`` and skip the cwd hint.
    """
    if not workspaces_blob:
        return None
    try:
        outer = list(_proto.iter_fields(workspaces_blob))
    except (ValueError, IndexError):
        return None
    for _fn, wt, val, *_ in outer:
        if wt != _proto.WIRE_LEN or not val:
            continue
        try:
            inner = list(_proto.iter_fields(val))
        except (ValueError, IndexError):
            continue
        for _f2, w2, v2, *_ in inner:
            if w2 != _proto.WIRE_LEN or not v2:
                continue
            try:
                s = v2.decode("utf-8")
            except UnicodeDecodeError:
                continue
            if s.startswith(("file:", "/", "vscode-remote:", "C:", "D:")):
                return s
    return None


def _summary_field(inner: bytes, field_num: int):
    """Return the raw value of one top-level field in CascadeTrajectorySummary."""
    for fn, _wt, val, *_ in _proto.iter_fields(inner):
        if fn == field_num:
            if _wt != _proto.WIRE_LEN:
                raise ValueError("invalid summary wire type")
            return val
    return None


def _rewrite_inner_summary(
    inner: bytes, new_summary_bytes: bytes, expected: bytes | None = None,
) -> bytes:
    """Replace field 1 (summary) inside CascadeTrajectorySummary."""
    if expected is not None and inner != expected:
        raise RuntimeError("Antigravity conversation changed during rename")
    replacement = _proto.encode_len_field(_F_SUMMARY, new_summary_bytes)
    found = False

    def replace(_fn, _wt, _val):
        nonlocal found
        found = True
        return replacement

    updated = _proto.rewrite(
        inner,
        when=lambda fn, wt, val: fn == _F_SUMMARY and wt == _proto.WIRE_LEN,
        replace=replace,
    )
    return updated if found else replacement + updated


def _entry_matches(entry_bytes: bytes, target_uid_bytes: bytes) -> bool:
    # Discovery takes the last key. Matching any earlier key could rewrite
    # another conversation in the same envelope.
    keys = []
    values = 0
    for fn, wt, val, *_ in _proto.iter_fields(entry_bytes):
        if fn == 1 and wt == _proto.WIRE_LEN:
            keys.append(val)
        elif fn == 2 and wt == _proto.WIRE_LEN:
            values += 1
    if target_uid_bytes not in keys:
        return False
    if len(keys) != 1 or values != 1:
        raise ValueError("ambiguous Antigravity entry")
    return True


# --------------------------------------------------------------------------- #
# Rewriting — IDE (base64 envelope + base64 wrapper)
# --------------------------------------------------------------------------- #
def _rewrite_vscdb_summary(
    envelope_b64: str, target_uid: str, new_summary: str, expected: bytes | None = None,
) -> str:
    """Return a new base64 envelope with ``target_uid``'s summary field replaced."""
    envelope = base64.b64decode(envelope_b64, validate=True)
    target_uid_bytes = target_uid.encode("utf-8")
    new_summary_bytes = new_summary.encode("utf-8")

    def rewrite_wrapper(wrapper: bytes) -> bytes:
        # Replace wrapper.value (field 1) = base64(rewritten CascadeTrajectorySummary).
        values = [
            val for fn, wt, val, *_ in _proto.iter_fields(wrapper)
            if fn == 1 and wt == _proto.WIRE_LEN
        ]
        if len(values) != 1:
            raise ValueError("ambiguous Antigravity summary")
        inner = base64.b64decode(values[0], validate=True)
        new_inner = _rewrite_inner_summary(inner, new_summary_bytes, expected)
        new_b64 = base64.b64encode(new_inner)
        return _proto.rewrite(
            wrapper,
            when=lambda fn, wt, val: fn == 1 and wt == _proto.WIRE_LEN,
            replace=lambda _fn, _wt, _val: _proto.encode_len_field(1, new_b64),
        )

    def rewrite_entry(entry_bytes: bytes) -> bytes:
        return _proto.rewrite(
            entry_bytes,
            when=lambda fn, wt, val: fn == 2 and wt == _proto.WIRE_LEN,
            replace=lambda _fn, _wt, val: _proto.encode_len_field(2, rewrite_wrapper(val)),
        )

    new_envelope = _proto.rewrite(
        envelope,
        when=lambda fn, wt, val: (
            fn == 1 and wt == _proto.WIRE_LEN and _entry_matches(val, target_uid_bytes)
        ),
        replace=lambda _fn, _wt, val: _proto.encode_len_field(1, rewrite_entry(val)),
    )
    return base64.b64encode(new_envelope).decode("ascii")


# --------------------------------------------------------------------------- #
# Rewriting — Companion App (raw protobuf, no base64)
# --------------------------------------------------------------------------- #
def _rewrite_pb_summary(
    pb_bytes: bytes, target_uid: str, new_summary: str, expected: bytes | None = None,
) -> bytes:
    """Return new .pb bytes with ``target_uid``'s summary field replaced."""
    target_uid_bytes = target_uid.encode("utf-8")
    new_summary_bytes = new_summary.encode("utf-8")

    def rewrite_entry(entry_bytes: bytes) -> bytes:
        # TopEntry field 2 is the CascadeTrajectorySummary directly.
        return _proto.rewrite(
            entry_bytes,
            when=lambda fn, wt, val: fn == 2 and wt == _proto.WIRE_LEN,
            replace=lambda _fn, _wt, val: _proto.encode_len_field(
                2, _rewrite_inner_summary(val, new_summary_bytes, expected)
            ),
        )

    return _proto.rewrite(
        pb_bytes,
        when=lambda fn, wt, val: (
            fn == 1 and wt == _proto.WIRE_LEN and _entry_matches(val, target_uid_bytes)
        ),
        replace=lambda _fn, _wt, val: _proto.encode_len_field(1, rewrite_entry(val)),
    )


def _confirm_summary(entries: list[tuple[str, bytes]], session_id: str, title: str) -> None:
    updated = [inner for uid, inner in entries if uid == session_id]
    if len(updated) != 1 or _summary_field(updated[0], _F_SUMMARY) != title.encode("utf-8"):
        raise RuntimeError("Antigravity conversation title was not updated")


def _last_active(value: str | None) -> float:
    if not isinstance(value, str) or not value:
        return 0
    try:
        date = datetime.fromisoformat(value)
        if date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        return max(0, date.timestamp())
    except (ValueError, OSError, OverflowError):
        return 0


# --------------------------------------------------------------------------- #
# Adapter
# --------------------------------------------------------------------------- #
class AntigravityAdapter(Adapter):
    name = "antigravity"
    label = "Antigravity"

    def available(self) -> bool:
        return _NATIVE_DB.is_file() or _state_vscdb() is not None or _companion_pb() is not None

    def discover(self, since: float) -> list[Session]:
        self.discovery_incomplete = False
        self.discovery_offline = False
        native_store = _NATIVE_DB.is_file()
        if native_store:
            native_sessions = self._discover_native(since)
            if native_sessions is not None:
                return native_sessions
            util.log("antigravity: Conversation API unavailable", level="debug")

        sessions: dict[str, Session] = {}
        for session in self._discover_vscdb(since) + self._discover_companion(since):
            previous = sessions.get(session.id)
            if previous is None or previous.last_active <= session.last_active:
                if native_store:
                    session.rename_block_reason = "Antigravity Conversation API is unavailable"
                sessions[session.id] = session
        if native_store:
            # A closed app alone is normal. Keep any legacy store errors hard.
            self.discovery_offline = not self.discovery_incomplete
            self.discovery_incomplete = True
        return list(sessions.values())

    def _discover_native(self, since: float) -> list[Session] | None:
        native = discover_conversations(_NATIVE_DB.parent)
        if native is None:
            # Opening SQLite alone won't detect a corrupt file. Read the schema
            # without requiring any particular version of the desktop index.
            try:
                with connect_read(_NATIVE_DB) as con:
                    con.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
            except (sqlite3.Error, OSError) as exc:
                self.discovery_warning(exc)
            return None
        client, conversations = native
        try:
            with connect_read(_NATIVE_DB) as con:
                indexed = {
                    uid: (uris, bool(busy))
                    for uid, uris, busy in con.execute(
                        "SELECT conversation_id, workspace_uris, not_fully_idle "
                        "FROM conversation_summaries"
                    )
                }
        except (sqlite3.Error, OSError):
            indexed = {}

        sessions = {}
        for conversation in conversations:
            if not isinstance(conversation, dict):
                continue
            uid = conversation.get("id")
            if not isinstance(uid, str) or not uid:
                continue
            annotations = conversation.get("annotations")
            if isinstance(annotations, dict) and annotations.get("archived"):
                continue
            state = conversation.get("state", {})
            if not isinstance(state, dict):
                continue
            updated = state.get("updateTime")
            metadata = conversation.get("metadata")
            created = metadata.get("createTime") if isinstance(metadata, dict) else None
            last_active = _last_active(updated or created)
            if last_active < since:
                continue
            workspace_uris, busy = indexed.get(uid, ("[]", False))
            cwd = None
            try:
                workspaces = json.loads(workspace_uris or "[]")
                if (
                    isinstance(workspaces, list)
                    and workspaces
                    and isinstance(workspaces[0], str)
                ):
                    cwd = workspaces[0]
            except (TypeError, ValueError, RecursionError):
                pass
            sessions[uid] = Session(
                tool=self.name,
                id=uid,
                title=display_title(conversation),
                last_active=last_active,
                cwd=cwd,
                meta={"store": "native", "service": client, "updated": updated},
                rename_block_reason=(
                    "Antigravity conversation is still running"
                    if busy or state.get("runState") != "RUN_STATE_IDLE" else None
                ),
            )
        return list(sessions.values())

    def _build_session(
        self, *, uid: str, inner: bytes, since: float, meta: dict
    ) -> Session | None:
        try:
            summary_bytes = _summary_field(inner, _F_SUMMARY) or b""
            try:
                title = summary_bytes.decode("utf-8")
            except UnicodeDecodeError:
                title = ""
            last_active = _proto.timestamp_to_epoch(
                _summary_field(inner, _F_LAST_USER_INPUT)
                or _summary_field(inner, _F_LAST_MODIFIED)
                or b""
            )
            if last_active and last_active < since:
                return None
            cwd = _first_workspace_uri(_summary_field(inner, _F_WORKSPACES))
        except (ValueError, IndexError) as exc:
            self.discovery_warning(exc)
            return None
        return Session(
            tool=self.name,
            id=uid,
            title=title or None,
            last_active=last_active,
            cwd=cwd,
            meta={**meta, "original": inner},
        )

    def _discover_vscdb(self, since: float) -> list[Session]:
        db = _state_vscdb()
        if not db:
            return []
        try:
            with connect_read(db) as con:
                row = con.execute(
                    "SELECT value FROM ItemTable WHERE key = ?", (_KEY,)
                ).fetchone()
        except (sqlite3.Error, OSError) as exc:
            self.discovery_warning(exc)
            return []
        if not row or not row[0]:
            return []
        out: list[Session] = []
        try:
            entries = _parse_vscdb_entries(row[0])
            if not entries:
                self.discovery_warning("no readable IDE summaries")
        except (ValueError, IndexError) as exc:
            self.discovery_warning(exc)
            return []
        for uid, inner in entries:
            sess = self._build_session(
                uid=uid,
                inner=inner,
                since=since,
                meta={"store": "vscdb", "db": str(db)},
            )
            if sess is not None:
                out.append(sess)
        return out

    def _discover_companion(self, since: float) -> list[Session]:
        pb = _companion_pb()
        if not pb:
            return []
        try:
            data = util.read_regular(pb)
        except OSError as exc:
            self.discovery_warning(exc)
            return []
        out: list[Session] = []
        entries = _parse_pb_entries(data)
        if data and not entries:
            self.discovery_warning("no readable companion summaries")
        for uid, inner in entries:
            sess = self._build_session(
                uid=uid,
                inner=inner,
                since=since,
                meta={"store": "companion", "pb": str(pb)},
            )
            if sess is not None:
                out.append(sess)
        return out

    def read_transcript(self, session: Session) -> list[Message]:
        # The raw chat is encrypted (see module docstring), but Antigravity's
        # agent leaves plain-text working artifacts in
        # ~/.gemini/antigravity/brain/<uuid>/. Use those as the transcript so
        # the namer has real material when Antigravity's own auto-title goes
        # stale. Each artifact's .metadata.json carries a short ``summary``;
        # the .md alongside is the full document. We treat them as ``user``
        # turns so the heuristic namer (which only inspects user messages) can
        # use them too.
        if (not session.id or session.id.endswith((".", " ")) or "\x00" in session.id
                or Path(session.id).name != session.id):
            return []
        brain = _BRAIN_DIR / session.id
        if brain.is_symlink() or not brain.is_dir():
            return []

        msgs: list[Message] = []

        # 1) Short, agent-authored summaries first — high signal density.
        for meta in sorted(brain.glob("*.metadata.json")):
            try:
                data = util.json_object(util.read_regular(meta))
            except (OSError, ValueError, RecursionError):
                continue
            summary = data.get("summary")
            if not isinstance(summary, str) or not summary.strip():
                continue
            artifact_type = data.get("artifactType")
            kind = (
                artifact_type.removeprefix("ARTIFACT_TYPE_").lower()
                if isinstance(artifact_type, str) else ""
            )
            label = kind or meta.name.removesuffix(".metadata.json")
            msgs.append(Message(role="user", text=f"[{label}] {summary.strip()}"))

        # 2) Full markdown bodies — fuller context for LLM namers.
        for md in sorted(brain.glob("*.md")):
            try:
                with util.open_regular(md) as source:
                    text = source.read(4 * (_MAX_MD_CHARS + 1)).decode("utf-8", "replace").strip()
            except OSError:
                continue
            if not text:
                continue
            if len(text) > _MAX_MD_CHARS:
                text = text[:_MAX_MD_CHARS].rstrip() + "…"
            msgs.append(Message(role="user", text=text))

        return msgs[-_MAX_MSGS:]

    def set_title(self, session: Session, title: str) -> None:
        if session.rename_block_reason:
            raise RuntimeError(session.rename_block_reason)
        store = session.meta.get("store", "vscdb")
        if store == "native":
            session.meta["service"].set_title(
                session.id, title, session.title, session.meta["updated"]
            )
        elif _NATIVE_DB.is_file():
            raise RuntimeError("Antigravity switched to the native store during rename")
        elif store == "companion":
            self._set_title_companion(session, title)
        else:
            self._set_title_vscdb(session, title)

    def _set_title_vscdb(self, session: Session, title: str) -> None:
        db = session.meta["db"]
        with connect_write(db) as con:
            row = con.execute(
                "SELECT value FROM ItemTable WHERE key = ?", (_KEY,)
            ).fetchone()
            if not row or not row[0]:
                raise RuntimeError("trajectorySummaries row missing")
            new_value = _rewrite_vscdb_summary(
                row[0], session.id, title, session.meta.get("original"),
            )
            _confirm_summary(_parse_vscdb_entries(new_value), session.id, title)
            r = con.execute(
                "UPDATE ItemTable SET value = ? WHERE key = ?", (new_value, _KEY)
            )
            if r.rowcount != 1:
                raise RuntimeError("expected one trajectorySummaries row")

    def _set_title_companion(self, session: Session, title: str) -> None:
        # Atomic-rename write: build new bytes, write to sibling tmp, replace.
        # If anyone (the running Companion App, mostly) holds an exclusive
        # handle on the file on Windows, the replace can fail — see module
        # caveat. We don't try to open the original for writing, only read it.
        pb_path = Path(session.meta["pb"])
        data = util.read_regular(pb_path)
        new_data = _rewrite_pb_summary(data, session.id, title, session.meta.get("original"))
        _confirm_summary(_parse_pb_entries(new_data), session.id, title)
        util.atomic_write(pb_path, new_data, expected=data)
