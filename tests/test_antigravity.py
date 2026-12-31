"""Native loopback protocol and legacy summary integrity."""

import base64
import json
import os
import sqlite3
from contextlib import closing
from unittest.mock import Mock

import pytest

from rename.adapters import _antigravity_native as native
from rename.adapters import _proto
from rename.adapters import antigravity as ag
from rename.models import Session


def test_daemon_descriptors_pagination_and_connection_cleanup(tmp_path, monkeypatch):
    daemon = tmp_path / "daemon"
    daemon.mkdir()
    for i, data in enumerate((
        None, {}, {"httpPort": True, "csrfToken": "bad"},
        {"httpPort": 42, "csrfToken": "bad\nheader"},
        {"httpPort": 42, "csrfToken": "non-ascii-中"},
        {"httpPort": 43, "csrfToken": "old"},
        {"httpPort": 44, "csrfToken": "current"},
    )):
        (daemon / f"hub_{i}.json").write_text(json.dumps(data))
    (daemon / "hub_00.json").write_text("[" * 10000)
    connections = []
    replies = iter([
        (500, {}), (200, {"conversations": [{"id": "first"}], "nextPageToken": "more"}),
        (200, {"conversations": [{"id": "second"}]}),
    ])

    def connect(host, port, timeout):
        assert host == "127.0.0.1" and port in (43, 44) and timeout == 3
        status, payload = next(replies)
        con = Mock()
        con.getresponse.return_value.status = status
        con.getresponse.return_value.read.return_value = json.dumps(payload).encode()
        connections.append(con)
        return con

    monkeypatch.setattr(native.http.client, "HTTPConnection", connect)
    client, items = native.discover_conversations(tmp_path)
    assert [i["id"] for i in items] == ["first", "second"]
    assert client.port == 44 and "current" not in repr(client)
    for con in connections:
        con.close.assert_called_once()
        con.getresponse.return_value.close.assert_called_once()
    method, endpoint, body, headers = connections[-1].request.call_args.args
    assert method == "POST" and endpoint.endswith("/ListConversations")
    assert headers["x-antigravity-csrf-token"] == "current"
    assert json.loads(body) == {"pageSize": 100, "pageToken": "more"}


@pytest.mark.parametrize("bad", [
    {"nextPageToken": "repeat"}, {"nextPageToken": [1]}, {"conversations": None},
])
def test_pagination_rejects_bad_or_repeated_tokens(monkeypatch, bad):
    request = Mock(side_effect=[bad, bad])
    monkeypatch.setattr(native.ConversationService, "request", request)
    with pytest.raises((ValueError, RuntimeError)):
        native.ConversationService(42, "token").list_conversations()


def test_native_rechecks_identity_metadata_and_save_confirmation(monkeypatch):
    client = native.ConversationService(42, "token")
    current = {"id": "abc", "state": {"runState": "RUN_STATE_IDLE", "summary": "old"}}
    for bad in ({"id": "other"}, {**current, "state": None}, {**current, "annotations": []},
                {**current, "annotations": {"archived": True}},
                {**current, "annotations": {"title": "manual"}}):
        request = Mock(return_value={"conversation": bad})
        monkeypatch.setattr(native.ConversationService, "request", request)
        with pytest.raises(RuntimeError):
            client.set_title("abc", "new", "old", None)
        assert request.call_count == 1
    monkeypatch.setattr(native.ConversationService, "request", Mock(side_effect=[current, {}]))
    with pytest.raises(RuntimeError, match="confirm"):
        client.set_title("abc", "new", "old", None)
    assert native.display_title({"annotations": None, "state": None}) is None


def test_native_mixed_rows_and_busy_index(monkeypatch):
    ag._NATIVE_DB.parent.mkdir(parents=True)
    with closing(sqlite3.connect(ag._NATIVE_DB)) as con, con:
        con.execute("CREATE TABLE conversation_summaries"
                    "(conversation_id, workspace_uris, not_fully_idle)")
        con.executemany("INSERT INTO conversation_summaries VALUES(?,?,?)",
                        [("busy", '["file:///project"]', 1), ("idle", "{", 0)])
    state = {"runState": "RUN_STATE_IDLE", "updateTime": "2025-01-01T00:00:00"}
    rows = [1, {}, {"id": []}, {"id": "broken", "state": 3},
            {"id": "bad_date", "state": {"updateTime": "?"}},
            {"id": "archived", "state": state, "annotations": {"archived": True}},
            {"id": "idle", "state": state, "metadata": 4},
            {"id": "busy", "state": state}]
    monkeypatch.setattr(ag, "discover_conversations", lambda _: (None, rows))
    adapter = ag.AntigravityAdapter()
    sessions = {s.id: s for s in adapter.discover(1)}
    assert set(sessions) == {"busy", "idle"}
    assert sessions["busy"].cwd == "file:///project"
    assert not sessions["idle"].rename_block_reason
    with pytest.raises(RuntimeError, match="running"):
        adapter.set_title(sessions["busy"], "new")


@pytest.mark.parametrize("bad", [
    b"\x80", b"\x80" * 9 + b"\x02", b"\x00", b"\x0a\x04abc",
    b"\x09" + b"x" * 7, b"\x0d" + b"x" * 3,
])
def test_truncated_fields_cannot_be_rewritten(bad):
    with pytest.raises(ValueError):
        list(_proto.iter_fields(bad))
    with pytest.raises(ValueError):
        ag._rewrite_pb_summary(bad, "id", "title")


def test_proto_limits_unknown_fields_and_workspace():
    for n in (-1, 1 << 64):
        with pytest.raises(ValueError):
            _proto.write_varint(n)
    assert _proto.timestamp_to_epoch(b"\x08\x02\x10\x01") == pytest.approx(2.000000001)
    fixed = b"\x19abcdefgh\x25wxyz"
    assert ag._rewrite_inner_summary(fixed, b"a") == b"\x0a\x01a" + fixed
    field = _proto.encode_len_field
    assert ag._first_workspace_uri(b"\x80") is None
    folder = b"\x08\x01" + field(1, b"\xff") + field(2, b"file:///repo")
    workspaces = b"\x08\x01" + field(1, b"\x80") + field(1, folder)
    assert ag._first_workspace_uri(workspaces) == "file:///repo"
    assert ag._first_workspace_uri(field(1, field(1, b"invalid"))) is None


def test_companion_skips_bad_entries_and_rejects_truncated_rewrite():
    field = _proto.encode_len_field
    pb = ag._COMPANION_PB
    pb.parent.mkdir(parents=True)
    entry = field(1, b"abc") + field(2, field(1, b"\xff") + field(3, b"\x08\x05"))
    bad = field(1, b"bad") + field(2, b"\x08\x01")
    pb.write_bytes(b"\x10\x01" + field(1, bad) + field(1, b"\x80") + field(1, entry))
    adapter = ag.AntigravityAdapter()
    [s] = adapter.discover(0)
    assert s.id == "abc" and s.title is None and adapter.discover(6) == []
    pb.write_bytes(field(1, entry))
    pb.chmod(0o640)
    adapter.set_title(s, "updated")
    if os.name != "nt":
        assert pb.stat().st_mode & 0o777 == 0o640
    [s] = adapter.discover(0)
    assert s.title == "updated"
    broken = pb.read_bytes() + b"\x0a\x02\x08"
    pb.write_bytes(broken)
    with pytest.raises(ValueError):
        adapter.set_title(s, "ignored")
    assert pb.read_bytes() == broken
    assert not list(pb.parent.glob("*.tmp"))


def test_ide_corrupt_envelope_and_missing_row(monkeypatch, isolated_home):
    monkeypatch.setenv("APPDATA", str(isolated_home))
    db = isolated_home / "Antigravity/User/globalStorage/state.vscdb"
    db.parent.mkdir(parents=True)
    adapter = ag.AntigravityAdapter()
    s = Session("antigravity", "abc", None, 0, meta={"db": db})
    with closing(sqlite3.connect(db)) as con:
        con.execute("CREATE TABLE ItemTable(key PRIMARY KEY,value)")
        assert adapter.discover(0) == []
        with pytest.raises(RuntimeError, match="missing"):
            adapter.set_title(s, "missing")
        con.execute("INSERT INTO ItemTable VALUES(?,?)", (ag._KEY, base64.b64encode(b"\x80")))
        con.commit()
        assert adapter.discover(0) == [] and adapter.discovery_incomplete
        with pytest.raises(ValueError):
            adapter.set_title(s, "broken")
    field = _proto.encode_len_field
    key = field(1, b"abc")
    envelope = b"\x10\x01" + field(1, key) + field(1, key + field(2, b""))
    envelope += field(1, key + field(2, field(1, b"bad!")))
    assert ag._parse_vscdb_entries(base64.b64encode(envelope)) == []


def test_brain_skips_links_invalid_metadata_and_parent_ids(make_symlink):
    root = ag._BRAIN_DIR / "abc"
    root.mkdir(parents=True)
    (root / "long.md").write_text("x" * 2000)
    (root / "empty.md").touch()
    (root / "bad.metadata.json").write_bytes(b"\xff")
    (root / "none.metadata.json").write_text("null")
    make_symlink(root / "link.md", root / "long.md")
    make_symlink(root / "link.metadata.json", root / "none.metadata.json")
    (ag._BRAIN_DIR.parent / "outside.md").write_text("outside")
    adapter = ag.AntigravityAdapter()
    assert adapter.read_transcript(Session("antigravity", "..", None, 0)) == []
    [msg] = adapter.read_transcript(Session("antigravity", "abc", None, 0))
    assert msg.text == "x" * ag._MAX_MD_CHARS + "…"


def test_null_annotations_use_summary_during_native_update(monkeypatch):
    client = native.ConversationService(42, "token")
    current = {"id": "abc", "annotations": None,
               "state": {"runState": "RUN_STATE_IDLE", "summary": "old"}}
    request = Mock(side_effect=[current, {"id": "abc", "annotations": {"title": "new"}}])
    monkeypatch.setattr(native.ConversationService, "request", request)
    client.set_title("abc", "new", "old", None)
    request.assert_called_with("UpdateConversation", {
        "conversationId": "abc", "annotations": {"title": "new"},
    })


def test_companion_refuses_link_before_parsing(tmp_path, make_symlink):
    target = tmp_path / "unrelated"
    target.write_bytes(b"\xff")
    link = tmp_path / "companion.pb"
    make_symlink(link, target)
    session = Session("antigravity", "chat", None, 0, meta={"store": "companion", "pb": link})
    with pytest.raises(OSError, match="symlink"):
        ag.AntigravityAdapter().set_title(session, "new")
    assert target.read_bytes() == b"\xff"


@pytest.mark.parametrize("store", ["companion", "vscdb"])
@pytest.mark.parametrize("change", ["manual", "conflicting_id", "duplicate", "native"])
def test_legacy_update_rechecks_exact_conversation(tmp_path, monkeypatch, store, change):
    field = _proto.encode_len_field

    def entry(uid, title):
        summary = field(1, title)
        if store == "vscdb":
            summary = field(1, base64.b64encode(summary))
        return field(1, uid + field(2, summary))

    db = tmp_path / "state.vscdb"
    pb = tmp_path / "summaries.pb"
    adapter = ag.AntigravityAdapter()
    uid = field(1, b"target")
    original = entry(uid, b"old")
    changed = {
        "manual": entry(uid, b"manual"),
        "conflicting_id": original + entry(uid + field(1, b"other"), b"unrelated"),
        "duplicate": original * 2,
        "native": original,
    }[change]
    with closing(sqlite3.connect(db)) as con:
        if store == "companion":
            monkeypatch.setattr(ag, "_companion_pb", lambda: pb)

            def write(data):
                pb.write_bytes(data)

            def read():
                return pb.read_bytes()
        else:
            monkeypatch.setattr(ag, "_state_vscdb", lambda: db)
            con.execute("CREATE TABLE ItemTable(key PRIMARY KEY,value)")

            def write(data):
                con.execute("INSERT OR REPLACE INTO ItemTable VALUES(?, ?)",
                            (ag._KEY, base64.b64encode(data).decode()))
                con.commit()

            def read():
                return base64.b64decode(con.execute("SELECT value FROM ItemTable").fetchone()[0])

        write(original)
        [session] = adapter.discover(0)
        write(changed)
        if change == "native":
            ag._NATIVE_DB.parent.mkdir(parents=True)
            ag._NATIVE_DB.touch()
        with pytest.raises((RuntimeError, ValueError)):
            adapter.set_title(session, "stale")
        assert read() == changed


def test_linked_hub_descriptor_is_ignored(tmp_path, monkeypatch, make_symlink):
    daemon = tmp_path / "daemon"
    daemon.mkdir()
    target = tmp_path / "other.json"
    target.write_text('{"httpPort":42,"csrfToken":"fixture"}')
    make_symlink(daemon / "hub_link.json", target)
    request = Mock(return_value=[])
    monkeypatch.setattr(native.ConversationService, "list_conversations", request)
    assert native.discover_conversations(tmp_path) is None
    request.assert_not_called()
