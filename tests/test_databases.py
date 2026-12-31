"""Synthetic stores for contention, rollback and malformed row tests."""

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest

from rename.adapters import _sqlite, antigravity, codex, cursor, is_available, windsurf
from rename.config import Config
from rename.engine import Engine
from rename.models import Session
from rename.namers import HeuristicNamer
from rename.state import StateStore


def test_connections_never_create_close_and_rollback(tmp_path):
    db = tmp_path / ("store #%.sqlite" if os.name == "nt" else "store ?#%.sqlite")
    for connect in (_sqlite.connect_read, _sqlite.connect_write):
        with pytest.raises(sqlite3.OperationalError), connect(db):
            pytest.fail("missing store created")
    assert not db.exists()
    with closing(sqlite3.connect(db)) as seed:
        seed.execute("CREATE TABLE test(id)")
    with pytest.raises(RuntimeError), _sqlite.connect_write(db) as writer:
        writer.execute("INSERT INTO test VALUES(1)")
        raise RuntimeError()
    with _sqlite.connect_read(db) as reader:
        assert reader.execute("SELECT * FROM test").fetchall() == []
        assert reader.execute("PRAGMA busy_timeout").fetchone() == (5000,)
        with pytest.raises(sqlite3.OperationalError):
            reader.execute("INSERT INTO test VALUES(1)")
    for con in (writer, reader):
        with pytest.raises(sqlite3.ProgrammingError):
            con.execute("SELECT 1")


def test_linked_databases_refused(tmp_path, make_symlink):
    db = tmp_path / "store"
    db.touch()
    link = tmp_path / "linked"
    make_symlink(link, db)
    with pytest.raises(OSError), _sqlite.connect_write(link):
        pytest.fail("linked database updated")


@pytest.mark.parametrize("adapter,mod,lookup", [
    (codex.CodexAdapter(), codex, "_find_state_db"),
    (cursor.CursorAdapter(), cursor, "_vscdb"),
    (windsurf.WindsurfAdapter(), windsurf, "_vscdb"),
    (antigravity.AntigravityAdapter(), antigravity, "_state_vscdb"),
])
def test_unreadable_or_corrupt_store_never_prunes(tmp_path, monkeypatch, adapter, mod, lookup):
    db = tmp_path / "store"
    monkeypatch.setattr(mod, lookup, lambda: db)
    state = StateStore(tmp_path / "state")
    state.update(adapter.name, "previous", renamed_at=7)
    engine = Engine(Config(), [adapter], HeuristicNamer(), state)
    for payload in (None, b"not a database", b""):
        if payload is not None:
            db.write_bytes(payload)
        assert adapter.discover(0) == [] and adapter.discovery_incomplete
        assert engine.tick() == (0, 0)
        assert engine.last_pass_failed
        assert StateStore(state.path).get(adapter.name, "previous") == {"renamed_at": 7}


@pytest.mark.parametrize("root_kind", ["missing", "file"])
def test_codex_unavailable_home_is_quiet(tmp_path, monkeypatch, capsys, root_kind):
    root = tmp_path / "codex"
    if root_kind == "file":
        root.touch()
    monkeypatch.setenv("CODEX_HOME", str(root))
    adapter = codex.CodexAdapter()

    assert adapter.available() is False
    assert is_available(adapter) is False
    assert adapter.discover(0) == []
    assert not adapter.discovery_incomplete
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("filename", ["state_1.sqlite", "state.sqlite"])
def test_codex_skips_dangling_state_link(tmp_path, monkeypatch, make_symlink, capsys, filename):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    make_symlink(tmp_path / filename, tmp_path / "missing")
    db = tmp_path / "state_5.sqlite"
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("CREATE TABLE threads(id, title, rollout_path, updated_at_ms)")
        con.execute("INSERT INTO threads VALUES('abc', 'title', NULL, 1000)")

    adapter = codex.CodexAdapter()
    assert adapter.available() is True
    [session] = adapter.discover(0)
    assert session.id == "abc" and session.meta["db"] == str(db)
    assert not adapter.discovery_incomplete
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("method,filename", [
    ("iterdir", "state.sqlite"), ("stat", "state.sqlite"), ("stat", "state_5.sqlite"),
])
def test_codex_scan_error_preserves_tracked_state(tmp_path, monkeypatch, method, filename):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    db = tmp_path / filename
    with closing(sqlite3.connect(db)) as con:
        con.execute("CREATE TABLE threads(id, title, rollout_path, updated_at_ms)")
    adapter = codex.CodexAdapter()
    assert adapter.available()
    state = StateStore()
    state.update("codex", "saved", content_sig="manual")
    state.save()
    engine = Engine(Config(), [adapter], HeuristicNamer(), state)
    denied = tmp_path if method == "iterdir" else db
    original = getattr(Path, method)

    def fail(path, *args, **kwargs):
        if path == denied:
            raise PermissionError("Codex data unavailable")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, method, fail)
        with pytest.raises(PermissionError):
            adapter.available()
        assert engine.tick() == (0, 0)
        assert engine.last_pass_failed and adapter.discovery_incomplete
        assert StateStore().get("codex", "saved") == {"content_sig": "manual"}
    assert adapter.discover(0) == [] and not adapter.discovery_incomplete


def test_lock_recovery_and_deleted_thread(tmp_path, monkeypatch):
    db = tmp_path / "state.sqlite"
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(_sqlite, "_TIMEOUT", 0.0)
    adapter = codex.CodexAdapter()
    s = Session("codex", "abc", "old", 1, meta={"db": db})
    with closing(sqlite3.connect(db)) as owner:
        owner.execute("CREATE TABLE threads(id, title, rollout_path, updated_at_ms)")
        owner.execute("INSERT INTO threads VALUES('abc', 'old', NULL, 1000)")
        owner.commit()
        owner.execute("BEGIN EXCLUSIVE")
        assert adapter.discover(0) == [] and adapter.discovery_incomplete
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            adapter.set_title(s, "new")
        owner.rollback()
        assert adapter.discover(0)[0].title == "old" and not adapter.discovery_incomplete
        owner.execute("DELETE FROM threads")
        owner.commit()
        with pytest.raises(RuntimeError, match="expected one"):
            adapter.set_title(s, "new")


def test_codex_partial_schema_bad_rollouts_and_index(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    adapter = codex.CodexAdapter()
    (tmp_path / "state_bad.sqlite").touch()
    assert not adapter.available() and adapter.discover(0) == []
    (tmp_path / "state_2.sqlite").touch()
    db = tmp_path / "state_10.sqlite"
    rollout = tmp_path / "events"
    rollout.write_text(
        '["message"]\n{"message"\n{"type":"message"}\n'
        '{"type":"response_item","payload":["message"]}\n'
        '{"type":"response_item","payload":{"type":"message","role":"system"}}\n'
        '{"type":"response_item","payload":{"type":"message","role":"user",'
        '"content":[{"text":5},{"text":"last task"}]}}\n', "utf-8",
    )
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("CREATE TABLE threads(id,title,rollout_path,updated_at_ms,archived)")
        con.executemany("INSERT INTO threads VALUES(?,?,?,?,?)", [
            ("hidden", "", None, 1000, 1), (None, "", None, 1, 0),
            ("invalid", "", None, "not a number", 0),
            ("ok", b"not text", str(rollout), 1234, 0),
        ])
    [session] = adapter.discover(0)
    assert session.id == "ok" and session.title is None
    assert adapter.read_transcript(session)[0].text == "last task"
    session.meta["rollout_path"] = "\x00"
    assert adapter.read_transcript(session) == []
    index = tmp_path / "session_index.jsonl"
    index.touch()
    monkeypatch.setattr(codex, "_find_codex_executable", lambda: None)
    with pytest.raises(RuntimeError, match="Codex CLI"):
        adapter.set_title(session, "title")


def test_codex_linked_index_refused(tmp_path, make_symlink):
    session = Session("codex", "abc", None, 1, meta={"db": tmp_path / "state.sqlite"})
    make_symlink(tmp_path / "session_index.jsonl", tmp_path / "missing")
    with pytest.raises(OSError):
        codex.CodexAdapter().set_title(session, "title")


@pytest.mark.parametrize(("product", "adapter"), [
    ("Cursor", cursor.CursorAdapter()), ("Windsurf", windsurf.WindsurfAdapter()),
])
def test_composer_discovery_rich_text_and_rollback(product, adapter, isolated_home, monkeypatch):
    monkeypatch.setenv("APPDATA", str(isolated_home))
    db = isolated_home / product / "User/globalStorage/state.vscdb"
    db.parent.mkdir(parents=True)
    assert not adapter.available() and adapter.discover(0) == []
    lookup = cursor._vscdb
    with closing(sqlite3.connect(db)) as con:
        con.execute("CREATE TABLE ItemTable(key PRIMARY KEY,value)")
        con.execute("CREATE TABLE cursorDiskKV(key PRIMARY KEY,value)")
        assert adapter.available() and adapter.discover(0) == []
        con.execute("INSERT INTO ItemTable VALUES (?,?)", (cursor._HEADERS_KEY,
                                                           '{"allComposers":1}'))
        con.commit()
        assert adapter.discover(0) == [] and adapter.discovery_incomplete
        headers = {"allComposers": [
            None, {}, {"isArchived": True}, {"composerId": []},
            {"composerId": "old", "createdAt": "bad"},
            {"composerId": "bad", "createdAt": "NaN"},
            {"composerId": "id", "name": 7, "createdAt": 123,
             "workspaceIdentifier": {"uri": {"path": "/repo"}}},
        ]}
        con.execute("UPDATE ItemTable SET value=?", (json.dumps(headers),))
        con.commit()
        [s] = adapter.discover(100)
        assert not adapter.discovery_incomplete and cursor._vscdb is lookup
        assert s.tool == product.lower() and s.title is None and s.cwd == "/repo"
        assert adapter.read_transcript(s) == []
        for bad in (b"\xff", "null", '{"fullConversationHeadersOnly":3}'):
            con.execute("INSERT OR REPLACE INTO cursorDiskKV VALUES ('composerData:id',?)",
                        (bad,))
            con.commit()
            assert adapter.read_transcript(s) == []
        blob = {"fullConversationHeadersOnly": [None, {}, *[
            {"bubbleId": str(i)} for i in range(6)
        ]]}
        con.execute("UPDATE cursorDiskKV SET value=?", (json.dumps(blob),))
        bubbles = [
            "[]", "{", '{"text":1}',
            json.dumps({"type": 1, "richText": json.dumps({"root": {
                "children": [{"text": "rich"}, {"text": "text", "children": 1}],
            }})}),
            json.dumps({"richText": "plain reply"}),
        ]
        con.executemany("INSERT INTO cursorDiskKV VALUES(?,?)",
                        [(f"bubbleId:id:{i}", b) for i, b in enumerate(bubbles)])
        con.execute("CREATE TRIGGER reject BEFORE UPDATE ON cursorDiskKV "
                    "BEGIN SELECT RAISE(IGNORE); END")
        con.commit()
        assert [m.text for m in adapter.read_transcript(s)] == ["rich text", "plain reply"]
        with pytest.raises(RuntimeError, match="no rows"):
            adapter.set_title(s, "rollback")
        assert json.loads(con.execute("SELECT value FROM ItemTable").fetchone()[0]) == headers
        con.execute("DROP TRIGGER reject")
        adapter.set_title(s, "saved")
        assert adapter.discover(100)[0].title == "saved"
        con.execute("UPDATE ItemTable SET value='{}'")
        con.commit()
        with pytest.raises(RuntimeError, match="not in composerHeaders"):
            adapter.set_title(s, "missing")


@pytest.mark.parametrize("mode", ["ro", "rw"])
def test_sqlite_unc_uri_keeps_host_in_path(monkeypatch, tmp_path, mode):
    unc = "file://server/share/folder%20%23/db%25.sqlite"
    if os.name == "nt":
        unc = Path(r"\\server\share\folder #\db%.sqlite").as_uri()
    monkeypatch.setattr(Path, "as_uri", lambda _: unc)
    connect = Mock()
    monkeypatch.setattr(sqlite3, "connect", connect)
    (tmp_path / "db").touch()
    _sqlite._open(tmp_path / "db", mode)
    connect.assert_called_once_with(
        f"file:////server/share/folder%20%23/db%25.sqlite?mode={mode}",
        uri=True, timeout=_sqlite._TIMEOUT,
    )


def test_windsurf_tolerates_missing_table_but_reports_locks(tmp_path, monkeypatch):
    monkeypatch.setattr(_sqlite, "_TIMEOUT", 0)
    db = tmp_path / "state.vscdb"
    session = Session("windsurf", "id", None, 1, meta={"db": db})
    adapter = windsurf.WindsurfAdapter()
    with closing(sqlite3.connect(db)) as con:
        con.execute("CREATE TABLE ItemTable(key PRIMARY KEY,value)")
        assert adapter.read_transcript(session) == []
        with pytest.raises(sqlite3.OperationalError, match="no such table"):
            cursor.CursorAdapter().read_transcript(session)
        con.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            adapter.read_transcript(session)


@pytest.mark.parametrize("indexed", [True, False])
@pytest.mark.parametrize("change", ["title", "updated_at_ms", "archived"])
def test_codex_changed_thread_never_renamed(tmp_path, monkeypatch, indexed, change):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    db = tmp_path / "state.sqlite"
    if indexed:
        (tmp_path / "session_index.jsonl").touch()
    rpc = Mock()
    monkeypatch.setattr(codex, "_find_codex_executable", lambda: "codex")
    monkeypatch.setattr(codex, "_set_indexed_title", rpc)
    with closing(sqlite3.connect(db)) as con:
        con.execute("CREATE TABLE threads(id,title,rollout_path,updated_at_ms,archived)")
        con.execute("INSERT INTO threads VALUES('id', 'old', NULL, 1000, 0)")
        con.commit()
        adapter = codex.CodexAdapter()
        [session] = adapter.discover(0)
        con.execute(f"UPDATE threads SET {change} = ?", ("manual" if change == "title" else 1,))
        con.commit()
        with pytest.raises(RuntimeError, match="changed"):
            adapter.set_title(session, "stale")
        rpc.assert_not_called()
        assert con.execute("SELECT title FROM threads").fetchone()[0] != "stale"


@pytest.mark.parametrize("change", ["edited", "deleted"])
def test_codex_changed_index_cannot_be_overridden(tmp_path, monkeypatch, change):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    rpc = Mock()
    monkeypatch.setattr(codex, "_find_codex_executable", lambda: "codex")
    monkeypatch.setattr(codex, "_set_indexed_title", rpc)
    index = tmp_path / "session_index.jsonl"
    index.write_text('{"id":"id","thread_name":"old"}')
    with closing(sqlite3.connect(tmp_path / "state.sqlite")) as con:
        con.execute("CREATE TABLE threads(id,title,rollout_path,updated_at_ms)")
        con.execute("INSERT INTO threads VALUES('id', 'old', NULL, 1000)")
        con.commit()
        adapter = codex.CodexAdapter()
        [session] = adapter.discover(0)
        if change == "edited":
            index.write_text('{"id":"id","thread_name":"manual"}')
        else:
            index.unlink()
        with pytest.raises(RuntimeError, match="changed"):
            adapter.set_title(session, "stale")
        assert con.execute("SELECT title FROM threads").fetchone()[0] == "old"
        rpc.assert_not_called()


@pytest.mark.parametrize("kind", ["external", "link", "relative"])
def test_codex_rollouts_stay_inside_the_session_store(tmp_path, make_symlink, kind):
    root = tmp_path / "codex"
    root.mkdir()
    other = tmp_path / "other.jsonl"
    other.write_text(json.dumps({"type": "response_item", "payload": {
        "type": "message", "role": "user", "content": "unrelated project",
    }}))
    rollout = other
    if kind == "link":
        rollout = root / "chat.jsonl"
        make_symlink(rollout, other)
    elif kind == "relative":
        rollout = root / ".." / other.name
    session = Session("codex", "id", None, 0, meta={
        "db": root / "state.sqlite", "rollout_path": str(rollout), "first_user_message": "local",
    })
    assert [m.text for m in codex.CodexAdapter().read_transcript(session)] == ["local"]


@pytest.mark.parametrize("change", ["name", "isArchived", "lastUpdatedAt", "blob_id", "blob_name"])
def test_composer_changed_during_naming_rolls_back(tmp_path, monkeypatch, change):
    db = tmp_path / "state.vscdb"
    adapter = cursor.CursorAdapter()
    monkeypatch.setattr(cursor, "_vscdb", lambda: db)
    header = {"composerId": "id", "name": "old", "lastUpdatedAt": 1000}
    blob = {"composerId": "id", "name": "old"}
    with closing(sqlite3.connect(db)) as con:
        con.execute("CREATE TABLE ItemTable(key PRIMARY KEY,value)")
        con.execute("CREATE TABLE cursorDiskKV(key PRIMARY KEY,value)")

        def save():
            con.execute("INSERT OR REPLACE INTO ItemTable VALUES (?, ?)",
                        (cursor._HEADERS_KEY, json.dumps({"allComposers": [header]})))
            con.execute("INSERT OR REPLACE INTO cursorDiskKV VALUES ('composerData:id', ?)",
                        (json.dumps(blob),))
            con.commit()

        save()
        [session] = adapter.discover(0)
        adapter.read_transcript(session)
        if change == "blob_id":
            blob["composerId"] = "another"
        elif change == "blob_name":
            blob["name"] = "manual"
        else:
            header[change] = "manual" if change == "name" else 1
        save()
        with pytest.raises(RuntimeError):
            adapter.set_title(session, "stale")
        assert json.loads(cursor._item(con, cursor._HEADERS_KEY))["allComposers"] == [header]
        assert json.loads(cursor._kv(con, "composerData:id")) == blob


def test_codex_new_rollout_activity_before_index_catches_up(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    rollout = tmp_path / "chat.jsonl"
    rollout.touch()
    with closing(sqlite3.connect(tmp_path / "state.sqlite")) as con:
        con.execute("CREATE TABLE threads(id,title,rollout_path,updated_at_ms)")
        con.execute("INSERT INTO threads VALUES ('id', 'old', ?, 1000)", (str(rollout),))
        con.commit()
        adapter = codex.CodexAdapter()
        [session] = adapter.discover(0)
        adapter.read_transcript(session)
        rollout.write_bytes(b'{"type":"response_item"}\n')
        with pytest.raises(RuntimeError, match="changed"):
            adapter.set_title(session, "stale")
        assert con.execute("SELECT title FROM threads").fetchone()[0] == "old"


@pytest.mark.parametrize("mode", ["ro", "rw"])
def test_sqlite_rejects_special_paths_before_connect(tmp_path, monkeypatch, mode):
    connect = Mock()
    monkeypatch.setattr(sqlite3, "connect", connect)
    with pytest.raises(OSError):
        _sqlite._open(tmp_path, mode)
    connect.assert_not_called()


def test_hardlinked_database_cannot_be_updated_via_alias(tmp_path):
    db = tmp_path / "store.db"
    db.touch()
    alias = tmp_path / "alias.db"
    os.link(db, alias)
    with pytest.raises(OSError, match="hard-linked"), _sqlite.connect_write(alias):
        pytest.fail("opened a second journal path for the same database")
