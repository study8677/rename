"""Atomic publication, corrupt inputs and local session formats."""

import errno
import json
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock

import pytest

from rename import cli, config, util
from rename.adapters import aider, claude_code, continue_dev, zed
from rename.engine import Engine
from rename.models import Session
from rename.namers import HeuristicNamer
from rename.state import StateStore


def test_config_creation_is_private_and_never_overwrites(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    assert config.load(path) == config.Config()
    assert config.ensure_default(path) == path
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert config.load(path).namer_options("claude")["model"] == "haiku"
    path.write_text('namer = "offline"', "utf-8")
    config.ensure_default(path)
    assert config.load(path).namer == "offline"
    path.unlink()

    def competing_create(src, dest):
        path.write_text('namer = "heuristic"', "utf-8")
        raise FileExistsError()

    monkeypatch.setattr(os, "link", competing_create)
    config.ensure_default(path)
    assert config.load(path).namer == "heuristic"
    assert not list(tmp_path.glob("*.tmp"))


def test_config_invalid_fields_and_ranges(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("""
idle_seconds = true
batch_size = -5
poll_seconds = 0
max_age_days = 999999999999999999
min_user_messages = 0.1
dry_run = "false"
namer = []
tools = ["zed", 2, "bad", "zed", "aider"]
openai = false
""", "utf-8")
    cfg = config.load(path)
    assert (cfg.idle_seconds, cfg.batch_size, cfg.poll_seconds) == (300, 25, 60)
    assert (cfg.max_age_days, cfg.min_user_messages) == (7, 1)
    assert cfg.dry_run and cfg.namer == "heuristic"
    assert cfg.tools == ("zed", "aider") and cfg.namer_options("openai") == {}
    for tools in ('"zed"', '[]'):
        path.write_text(f'tools = {tools}\nidle_seconds = 0\nbatch_size = 0', "utf-8")
        cfg = config.load(path)
        assert cfg.tools == () and cfg.idle_seconds == cfg.batch_size == 0


@pytest.mark.parametrize("payload", [b"\xff", b"[]", b"{"])
def test_malformed_config_and_state_are_readable(tmp_path, payload, capsys):
    file = tmp_path / "data"
    file.write_bytes(payload)
    assert config.load(file) == config.Config()
    store = StateStore(file)
    assert store.baseline() is None and store.get("zed", "id") is None
    assert "invalid state" in capsys.readouterr().err


def test_state_bad_buckets_entries_baseline_and_reload(tmp_path):
    file = tmp_path / "state.json"
    store = StateStore(file)
    for bad in ("NaN", "inf", -1, True, {}, 10**400):
        file.write_text(json.dumps({"_meta": {"baseline_ts": bad}}))
        store.load()
        assert store.baseline() is None
    file.write_text('{"_meta": 5, "a": null, "b": {"id": []}, "c": 0}')
    store.load()
    assert store.get("b", "id") is None
    assert store.ensure_baseline(3) == store.ensure_baseline(4) == 3
    store.update("a", "sid", title="manual")
    store.update("b", "id", renamed_at=3)
    assert store.tracked_count() == 2 and store.renamed_count("b") == 1
    store.prune(set(), {"a", "c"})
    store.save()
    assert StateStore(file).tracked_count() == 1
    file.unlink()
    store.load()
    assert store.tracked_count() == 0 and store.baseline() is None


def test_unreadable_state_cannot_be_replaced(tmp_path, monkeypatch):
    file = tmp_path / "state.json"
    file.write_text('{"previous":{}}')
    store = StateStore(file)
    with monkeypatch.context() as mp:
        mp.setattr(os, "open", Mock(side_effect=PermissionError()))
        assert store.get("a", "b") is None
        assert config.load(file) == config.Config()
        with pytest.raises(OSError):
            store.save()
    assert file.read_bytes() == b'{"previous":{}}'


@pytest.mark.parametrize("failure", ["replace", "chmod"])
def test_atomic_failure_preserves_original_and_cleans_up(tmp_path, monkeypatch, failure):
    file = tmp_path / "existing"
    file.write_bytes(b"old")
    monkeypatch.setattr(os, failure, Mock(side_effect=PermissionError()))
    with pytest.raises(PermissionError):
        util.atomic_write(file, b"new")
    assert file.read_bytes() == b"old"
    assert not list(tmp_path.glob("*.tmp"))


def test_atomic_check_detects_concurrent_change(tmp_path, monkeypatch):
    file = tmp_path / "session.json"
    file.write_bytes(b'{"title":"old"}')
    chmod = os.chmod

    def competing_edit(tmp, mode):
        assert Path(tmp).parent == file.parent
        file.write_bytes(b'{"title":"manual"}')
        chmod(tmp, mode)

    monkeypatch.setattr(os, "chmod", competing_edit)
    with pytest.raises(RuntimeError, match="changed"):
        util.update_json_title(file, "generated")
    assert file.read_bytes() == b'{"title":"manual"}'
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("payload", [None, b'{"summary":"keep"}', b"not JSON"])
def test_session_links_refused_and_not_replaced(tmp_path, payload, make_symlink):
    target = tmp_path / "real"
    if payload is not None:
        target.write_bytes(payload)
    link = tmp_path / "alias"
    make_symlink(link, target)
    s = Session("fake", "s", None, 0, meta={"path": link, "file": link, "sidecar": link})
    for adapter in (aider.AiderAdapter(), claude_code.ClaudeCodeAdapter(),
                    continue_dev.ContinueAdapter(), zed.ZedAdapter()):
        with pytest.raises(OSError):
            adapter.set_title(s, "changed")
    with pytest.raises(OSError):
        StateStore(link).save()
    if payload is None:
        with pytest.raises(OSError):
            config.ensure_default(link)
    assert link.is_symlink() and target.exists() == (payload is not None)
    if payload is not None:
        assert target.read_bytes() == payload


@pytest.mark.parametrize("tool", ["continue", "zed"])
def test_json_sessions_mixed_records_and_permissions(tool, isolated_home, monkeypatch):
    monkeypatch.setenv("APPDATA", str(isolated_home))
    if tool == "zed":
        adapter = zed.ZedAdapter()
        root = isolated_home / "Zed/conversations"
        field = "messages"
        message = {"role": "user", "content": "A question"}
    else:
        adapter = continue_dev.ContinueAdapter()
        root = continue_dev._SESSIONS_DIR
        field = "history"
        message = {"message": {"role": "user", "content": "A question"}}
    root.mkdir(parents=True)
    file = root / "valid.json"
    data = {field: [None, {}, {"role": "tool"}, message], "sessionId": {}, "title": "old",
            "project": {"root": "/tmp"}}
    file.write_text(json.dumps(data), "utf-8")
    file.chmod(0o640)
    for n, bad in enumerate((b"\xff", b"null", b"[]", b"{")):
        (root / f"{n}.json").write_bytes(bad)
    assert adapter.available()
    [session] = adapter.discover(0)
    assert session.id == "valid" and adapter.discovery_incomplete
    assert adapter.discover(session.last_active + 1) == []
    assert [m.text for m in adapter.read_transcript(session)] == ["A question"]
    adapter.set_title(session, "新")
    if os.name != "nt":
        assert stat.S_IMODE(file.stat().st_mode) == 0o640
    assert json.loads(file.read_text("utf-8")) == {**data, "title": "新"}
    for bad in (json.dumps({field: 1}).encode(), b"[]", b"\xff"):
        file.write_bytes(bad)
        assert adapter.read_transcript(session) == []
    with pytest.raises(ValueError):
        adapter.set_title(session, "ignored")
    assert file.read_bytes() == b"\xff"
    file.unlink()
    assert adapter.read_transcript(session) == []


def test_claude_truncated_tail_invalid_types_and_append(isolated_home):
    adapter = claude_code.ClaudeCodeAdapter()
    assert not adapter.available() and adapter.discover(0) == []
    root = isolated_home / ".claude/projects"
    proj = root / "demo"
    proj.mkdir(parents=True)
    (root / "ignored").touch()
    file = proj / "chat.jsonl"
    title = b'{"type":"ai-title","aiTitle":"Good"}'
    lines = [
        b'["assistant"]', b'{"type":"assistant","message":7}',
        b'{"type":"last-prompt","lastPrompt":{}}',
        b'{"type":"last-prompt","lastPrompt":"valid task"}',
        b'{"type":"assistant","message":{"content":[{"type":"text","text":3}]}}',
        b'{"type":"assistant","message":{"content":"answer"}}',
        title, b'{"type":"ai-title","aiTitle":false}', b'{"type":"ai-title",',
    ]
    original = b"\n".join(lines)
    file.write_bytes(original)
    file.chmod(0o640)
    [s] = adapter.discover(0)
    assert adapter.discover(s.last_active + 1) == []
    assert s.title == "Good"
    assert claude_code._last_ai_title(file, window=len(b"\n".join(lines[-3:]))) == "Good"
    assert [m.text for m in adapter.read_transcript(s)] == ["valid task", "answer"]
    adapter.set_title(s, "new")
    assert file.read_bytes().startswith(original + b"\n{")
    if os.name != "nt":
        assert stat.S_IMODE(file.stat().st_mode) == 0o640
    assert claude_code._last_ai_title(file) == "new"
    file.unlink()
    assert claude_code._last_ai_title(file) is None
    assert adapter.read_transcript(s) == []
    with pytest.raises(FileNotFoundError):
        adapter.set_title(s, "ghost")


def test_aider_walk_bounds_and_corrupt_sidecar(isolated_home, monkeypatch):
    chat = isolated_home / ".aider.chat.history.md"
    chat.write_text("x" * 18000 + "recent")
    for sub in ("node_modules", ".cache-abc", "a/b"):
        directory = isolated_home / sub
        directory.mkdir(parents=True)
        (directory / chat.name).touch()
    sidecar = chat.with_suffix(".md.title")
    sidecar.write_bytes(b"\xff")
    sidecar.chmod(0o640)
    monkeypatch.setattr(aider, "_MAX_DEPTH", 1)
    adapter = aider.AiderAdapter()
    assert adapter.available()
    [s] = adapter.discover(0)
    assert s.title is None
    assert adapter.discover(s.last_active + 1) == []
    [msg] = adapter.read_transcript(s)
    assert len(msg.text) == 16000 and msg.text.endswith("recent")
    adapter.set_title(s, "new")
    if os.name != "nt":
        assert stat.S_IMODE(sidecar.stat().st_mode) == 0o640
    assert sidecar.read_text() == "new"
    chat.unlink()
    assert adapter.read_transcript(s) == []
    monkeypatch.setattr(aider, "_MAX_DIRS_WALKED", 0)
    assert aider._walk_for_aider_chats(isolated_home) == []
    assert aider._walk_for_aider_chats(chat) == []


def test_legacy_migration_and_windowless_log(isolated_home, monkeypatch):
    old = isolated_home / ".config/retitle"
    old.mkdir(parents=True)
    (old / "config.toml").touch()
    assert util.config_path().is_file() and not old.exists()
    with monkeypatch.context() as mp:
        mp.setattr(util.sys, "stdout", None)
        util.log("background event")
    assert "background event" in util.log_path().read_text("utf-8")


def test_first_preview_and_apply_use_same_config(tmp_path):
    path = tmp_path / "config.toml"
    preview = config.load(path, preview=True)
    assert not path.exists()
    assert preview == config.load(config.ensure_default(path))


@pytest.mark.parametrize("expected", [None, b"old"])
def test_link_appearing_while_writing_is_preserved(tmp_path, monkeypatch, make_symlink, expected):
    path = tmp_path / "data"
    path.write_bytes(b"old")
    target = tmp_path / "missing"
    chmod = os.chmod

    def substitute_link(temp, mode):
        chmod(temp, mode)
        path.unlink()
        make_symlink(path, target)

    monkeypatch.setattr(os, "chmod", substitute_link)
    with pytest.raises(OSError, match="symlink"):
        util.atomic_write(path, b"new", expected=expected)
    assert path.is_symlink() and not target.exists()
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("adapter", [continue_dev.ContinueAdapter(), zed.ZedAdapter()])
def test_json_adapter_will_not_read_linked_sessions(isolated_home, adapter, make_symlink):
    root = (isolated_home / ".config/Zed/conversations" if adapter.name == "zed"
            else continue_dev._SESSIONS_DIR)
    root.mkdir(parents=True)
    target = isolated_home / "target.json"
    target.write_text('{"messages":[{"role":"user","text":"other"}]}')
    link = root / "chat.json"
    make_symlink(link, target)
    assert adapter.discover(0) == []
    assert adapter.read_transcript(Session("fake", "id", None, 0, meta={"file": link})) == []


def test_aider_skips_linked_chats(isolated_home, make_symlink):
    target = isolated_home / "other"
    target.touch()
    make_symlink(isolated_home / ".aider.chat.history.md", target)
    assert not aider.AiderAdapter().available()


def test_claude_binary_append_preserves_exact_bytes(tmp_path, monkeypatch):
    path = tmp_path / "chat.jsonl"
    original = b'{}\r\n\x1a'
    path.write_bytes(original)
    session = Session("claude-code", "chat", None, 0, meta={"path": path})
    real_open = os.open
    binary = getattr(os, "O_BINARY", 1 << 29)
    monkeypatch.setattr(os, "O_BINARY", binary, raising=False)

    def check_flags(name, flags):
        assert flags & binary
        return real_open(name, flags if os.name == "nt" else flags & ~binary)

    monkeypatch.setattr(os, "open", check_flags)
    claude_code.ClaudeCodeAdapter().set_title(session, "test")
    assert path.read_bytes() == (
        original + b'\n{"type":"ai-title","aiTitle":"test","sessionId":"chat"}\n'
    )


def test_claude_first_title_at_window_boundary(tmp_path):
    path = tmp_path / "chat.jsonl"
    data = b'{"type":"ai-title","aiTitle":"First"}\n{}\n'
    path.write_bytes(data)
    assert claude_code._last_ai_title(path, window=len(data) - 1) == "First"
    assert claude_code._last_ai_title(path, window=len(data) - 2) is None


@pytest.mark.parametrize("adapter,folder", [
    (claude_code.ClaudeCodeAdapter(), ".claude/projects"),
    (claude_code.ClaudeCodeAdapter(), ".claude/projects/denied"),
    (continue_dev.ContinueAdapter(), ".continue/sessions"),
    (zed.ZedAdapter(), ".config/Zed/conversations"),
])
def test_scan_error_preserves_state_and_fails_cli(
    isolated_home, monkeypatch, capsys, adapter, folder,
):
    denied = isolated_home / folder
    denied.mkdir(parents=True)
    iterdir = Path.iterdir

    def scan(path):
        if path == denied:
            raise PermissionError("scan denied")
        return iterdir(path)

    assert adapter.available()
    store = StateStore()
    store.update(adapter.name, "saved", content_sig="manual")
    store.save()
    engine = Engine(config.Config(), [adapter], HeuristicNamer(), store)
    with monkeypatch.context() as mp:
        mp.setattr(Path, "iterdir", scan)
        assert engine.tick() == (0, 0)
        assert engine.last_pass_failed and adapter.discovery_incomplete
        assert StateStore().get(adapter.name, "saved") == {"content_sig": "manual"}
        for args in (["list"], ["stats"], ["search", "query"]):
            assert cli.main([*args, "--tool", adapter.name, "--json"]) == 1
            assert "scan denied" in capsys.readouterr().err
    assert adapter.discover(0) == [] and not adapter.discovery_incomplete


@pytest.mark.parametrize("delete", [True, False])
def test_state_version_tracks_the_opened_file(tmp_path, monkeypatch, delete):
    path = tmp_path / "state.json"
    path.write_text('{"tool":{"old":{}}}')
    store = StateStore(path)
    store.load()
    replacement = tmp_path / "new"
    replacement.write_text('{"tool":{"new":{"title":"manual"}}}')
    original = os.open

    def race(file, *args, **kwargs):
        if delete:
            path.unlink()
        else:
            replacement.replace(path)
        return original(file, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(os, "open", race)
        store.load()
    assert store.get("tool", "old") is None
    store.update("tool", "mine", title="latest")
    store.save()
    assert StateStore(path).get("tool", "new") == (None if delete else {"title": "manual"})


def test_partial_project_scan_keeps_readable_sessions(isolated_home, monkeypatch):
    project = isolated_home / ".claude/projects/project"
    project.mkdir(parents=True)
    denied = project / "denied.jsonl"
    denied.touch()
    (project / "valid.jsonl").touch()
    (project / "ignore.txt").touch()
    (project / "directory.jsonl").mkdir()
    lstat = Path.lstat

    def check(path):
        if path == denied:
            raise PermissionError("access denied")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", check)
    adapter = claude_code.ClaudeCodeAdapter()
    assert [s.id for s in adapter.discover(0)] == ["valid"]
    assert adapter.discovery_incomplete


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_nonfinite_state_never_published(tmp_path, constant):
    path = tmp_path / "state.json"
    original = ('{"tool":{"old":{"last_seen":' + constant + '}}}').encode()
    path.write_bytes(original)
    store = StateStore(path)
    store.update("tool", "new", title="new")
    with pytest.raises(ValueError, match="JSON"):
        store.save()
    assert path.read_bytes() == original


@pytest.mark.parametrize("error", [errno.EPERM, errno.ENOTSUP, errno.EXDEV, errno.ENOSYS])
@pytest.mark.parametrize("race", [True, False])
def test_exclusive_config_fallback(tmp_path, monkeypatch, error, race):
    path = tmp_path / "config.toml"

    def no_links(tmp, dest):
        if race:
            path.write_bytes(b"manual")
        raise OSError(error, "no hard links")

    monkeypatch.setattr(os, "link", no_links)
    config.ensure_default(path)
    assert path.read_bytes() == (b"manual" if race else config.DEFAULT_TOML.encode())
    if not race and os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.parametrize("replaced", [False, True])
def test_failed_config_fallback_cleans_only_its_own_file(tmp_path, monkeypatch, replaced):
    path = tmp_path / "config.toml"
    other = tmp_path / "other"
    other.write_bytes(b"manual")
    fdopen = os.fdopen

    @contextmanager
    def fail_on_close(fd, mode):
        with fdopen(fd, mode) as output:
            yield output
        if path.exists():
            if replaced:
                other.replace(path)
            raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(os, "link", Mock(side_effect=OSError(errno.EPERM, "no links")))
    monkeypatch.setattr(os, "fdopen", fail_on_close)
    with pytest.raises(OSError, match="disk full"):
        config.ensure_default(path)
    assert path.exists() == replaced
    if replaced:
        assert path.read_bytes() == b"manual"
    assert not list(tmp_path.glob("*.tmp"))


def test_read_only_temp_cleanup_preserves_replace_error(tmp_path, monkeypatch):
    file = tmp_path / "existing"
    file.write_bytes(b"old")
    unlink = Path.unlink
    calls = []

    def deny_first(temp, **kwargs):
        calls.append(temp)
        if len(calls) == 1:
            raise PermissionError("read-only")
        unlink(temp, **kwargs)

    chmod = Mock(wraps=os.chmod)
    monkeypatch.setattr(Path, "unlink", deny_first)
    monkeypatch.setattr(os, "chmod", chmod)
    monkeypatch.setattr(os, "replace", Mock(side_effect=OSError("original failure")))
    with pytest.raises(OSError, match="original failure"):
        util.atomic_write(file, b"new")
    assert len(calls) == 2 and calls[0] == calls[1]
    chmod.assert_called_with(str(calls[0]), 0o600)
    assert file.read_bytes() == b"old" and not list(tmp_path.glob("*.tmp"))


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_special_permissions_are_not_copied(tmp_path):
    file = tmp_path / "existing"
    file.touch()
    file.chmod(0o7640)
    util.atomic_write(file, b"new")
    assert stat.S_IMODE(file.stat().st_mode) == 0o640


def test_special_file_substitution_before_replace(tmp_path, monkeypatch):
    path = tmp_path / "data"
    path.write_bytes(b"old")
    read = util.read_regular

    def substitute(file):
        original = read(file)
        file.unlink()
        file.mkdir()
        return original

    replace = Mock()
    monkeypatch.setattr(util, "read_regular", substitute)
    monkeypatch.setattr(os, "replace", replace)
    with pytest.raises(OSError, match="non-regular"):
        util.atomic_write(path, b"new", expected=b"old")
    replace.assert_not_called()
    assert not list(tmp_path.glob("*.tmp"))


def test_concurrent_state_publishers_cannot_both_commit(tmp_path, monkeypatch):
    path = tmp_path / "state.json"
    first, second = StateStore(path), StateStore(path)
    first.update("tool", "one", title="first")
    second.update("tool", "two", title="second")
    publish = util.atomic_write

    def interleave(*args, **kwargs):
        # Both stores initially saw an absent file. Start a second save
        # after the first writer checked the version but before publication.
        monkeypatch.setattr(util, "atomic_write", publish)
        with pytest.raises(OSError):
            second.save()
        publish(*args, **kwargs)

    monkeypatch.setattr(util, "atomic_write", interleave)
    first.save()
    with pytest.raises(OSError, match="state changed"):
        second.save()
    second.prepare_pass()
    second.update("tool", "two", title="second")
    second.save()
    assert StateStore(path).tracked_count() == 2


@pytest.mark.parametrize("tool,relative", [
    ("continue", ".continue/sessions/chat.json"),
    ("zed", ".config/Zed/conversations/chat.json"),
    ("claude-code", ".claude/projects/project/chat.jsonl"),
    ("aider", ".aider.chat.history.md"),
])
def test_file_edits_during_naming_are_not_overwritten(isolated_home, tool, relative):
    file = isolated_home / relative
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_bytes(b'{"title":"old"}\n')
    adapter = cli.get_adapters(config.Config(tools=(tool,)))[0]
    [session] = adapter.discover(0)
    target = file.with_suffix(".md.title") if tool == "aider" else file
    manual = b'{"type":"ai-title","aiTitle":"Manual","title":"Manual"}\n'
    target.write_bytes(manual)
    with pytest.raises(RuntimeError, match="changed"):
        adapter.set_title(session, "stale")
    assert target.read_bytes() == manual


@pytest.mark.parametrize("name,relative", [
    ("claude-code", ".claude/projects/project/chat.jsonl"),
    ("aider", ".aider.chat.history.md"),
])
def test_substituted_transcript_is_not_read(isolated_home, make_symlink, name, relative):
    path = isolated_home / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()
    [adapter] = cli.get_adapters(config.Config(tools=(name,)))
    [session] = adapter.discover(0)
    other = isolated_home / "other"
    other.write_bytes(b'{"type":"last-prompt","lastPrompt":"different project"}')
    path.unlink()
    make_symlink(path, other)
    assert adapter.read_transcript(session) == []


def test_claude_never_appends_to_hardlinked_files(tmp_path):
    target = tmp_path / "other"
    target.write_bytes(b"original")
    path = tmp_path / "chat.jsonl"
    os.link(target, path)
    session = Session("claude-code", "id", None, 0, meta={"path": path})
    with pytest.raises(OSError):
        claude_code.ClaudeCodeAdapter().set_title(session, "new")
    assert target.read_bytes() == b"original"


def test_duplicate_json_keys_cannot_silently_drop_transcript(tmp_path):
    path = tmp_path / "s.json"
    original = b'{"history":[{"message":"important"}],"history":[],"title":"old"}'
    path.write_bytes(original)
    with pytest.raises(ValueError, match="duplicate"):
        util.update_json_title(path, "new")
    assert path.read_bytes() == original


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX named pipes")
def test_special_config_and_state_rejected_before_open(tmp_path, monkeypatch):
    path = tmp_path / "pipe"
    os.mkfifo(path)
    with monkeypatch.context() as mp:
        mp.setattr(os, "open", Mock(side_effect=AssertionError("unsafe open")))
        mp.setattr(Path, "open", Mock(side_effect=AssertionError("unsafe open")))
        with pytest.raises(OSError, match="non-regular"):
            config.load(path, strict=True)
        with pytest.raises(OSError, match="cannot safely"):
            StateStore(path).prepare_pass()


def test_config_symlink_resolves_only_to_readable_settings(tmp_path, make_symlink):
    path = tmp_path / "config.toml"
    target = tmp_path / "dotfile"
    make_symlink(path, target)
    with pytest.raises(OSError, match="config"):
        config.load(path, strict=True, preview=True)
    target.write_text('namer = "heuristic"')
    assert config.load(path, strict=True).namer == "heuristic"


def test_windowless_logging_cannot_append_to_other_files(tmp_path, monkeypatch):
    target = tmp_path / "other"
    target.write_bytes(b"original")
    log = util.log_path()
    log.parent.mkdir(parents=True)
    os.link(target, log)
    with monkeypatch.context() as mp:
        mp.setattr(util.sys, "stdout", None)
        util.log("daemon event")
    assert target.read_bytes() == b"original"


def test_bounded_aider_walk_cannot_prune_unvisited_sessions(isolated_home, monkeypatch):
    adapter = aider.AiderAdapter()
    for folder in (isolated_home, isolated_home / "project"):
        folder.mkdir(exist_ok=True)
        (folder / ".aider.chat.history.md").write_text("Fix report export")
    sessions = adapter.discover(0)
    assert len(sessions) == 2
    state = StateStore()
    for session in sessions:
        state.update("aider", session.id, content_sig="manual", seen_active=session.last_active)
    state.save()
    monkeypatch.setattr(aider, "_MAX_DIRS_WALKED", 1)
    assert len(adapter.discover(0)) == 1
    engine = Engine(config.Config(), [adapter], HeuristicNamer(), state)
    assert engine.tick() == (0, 0)
    assert StateStore().tracked_count() == 2


def test_aider_walk_stays_under_home(tmp_path, monkeypatch):
    # A directory junction can appear as a normal directory to os.walk.
    outside = tmp_path / ".aider.chat.history.md"
    outside.touch()
    monkeypatch.setattr(aider, "_walk_for_aider_chats", lambda _: [outside])
    assert aider._discover_chats() == []
