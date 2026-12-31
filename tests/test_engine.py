import time
from contextlib import closing

import pytest

from rename.adapters.base import Adapter
from rename.config import Config
from rename.engine import Engine
from rename.models import Message, Session
from rename.namers.base import Namer
from rename.state import StateStore


class FakeAdapter(Adapter):
    name = "fake"
    label = "Fake"

    def __init__(self, sessions, transcripts):
        self._sessions = sessions
        self._transcripts = transcripts
        self.writes: list[tuple[str, str]] = []

    def available(self):
        return True

    def discover(self, since):
        return [s for s in self._sessions if s.last_active >= since]

    def read_transcript(self, session):
        return self._transcripts[session.id]

    def set_title(self, session, title):
        self.writes.append((session.id, title))
        session.title = title


class FakeNamer(Namer):
    name = "fake"

    def __init__(self, title="Generated Title"):
        self._title = title

    def generate(self, messages, *, old_title=None, cwd=None, tool=None):
        return self._title


def _engine(tmp_path, adapter, namer, **cfg_kw):
    cfg = Config(idle_seconds=300, max_age_days=30, min_user_messages=1, **cfg_kw)
    state = StateStore(tmp_path / "state.json")
    # Tests exercise the default rename path, which in production is gated by
    # the first-run baseline. Backdate it so test sessions (which sit "10
    # minutes ago") count as new activity rather than historical backlog.
    state.set_baseline(0.0)
    return Engine(cfg, [adapter], namer, state)


def _idle_session(sid="s1", title="Old"):
    return Session("fake", sid, title, last_active=time.time() - 600)


TRANSCRIPT = {"s1": [Message("user", "Build the billing export feature")]}


def test_renames_idle_changed_session(tmp_path):
    adapter = FakeAdapter([_idle_session()], TRANSCRIPT)
    eng = _engine(tmp_path, adapter, FakeNamer("Billing export"))
    renamed, total = eng.tick()
    assert renamed == 1
    assert adapter.writes == [("s1", "Billing export")]


def test_skips_namer_prompt_title_without_calling_namer(tmp_path):
    """CLI namer side-effect sessions must not be fed back into the namer."""
    s = _idle_session(
        title="You name coding-assistant sessions. Read the conversation and reply"
    )
    adapter = FakeAdapter(
        [s],
        {"s1": [Message("user", "You name coding-assistant sessions. Read the conversation")]},
    )
    namer = FakeNamer("Should not run")
    calls = {"n": 0}
    orig = namer.generate

    def wrapped(*a, **k):
        calls["n"] += 1
        return orig(*a, **k)

    namer.generate = wrapped
    eng = _engine(tmp_path, adapter, namer)
    renamed, _ = eng.tick()
    assert renamed == 0
    assert adapter.writes == []
    assert calls["n"] == 0


def test_skips_claude_tab_title_artifact_by_transcript(tmp_path):
    s = _idle_session(title="Untitled")
    adapter = FakeAdapter(
        [s],
        {
            "s1": [
                Message(
                    "user",
                    "Generate a concise tab title for this coding chat. Rules: - 2 to 5 words.",
                )
            ]
        },
    )
    namer = FakeNamer("Should not run")
    calls = {"n": 0}
    orig = namer.generate

    def wrapped(*a, **k):
        calls["n"] += 1
        return orig(*a, **k)

    namer.generate = wrapped
    eng = _engine(tmp_path, adapter, namer)
    renamed, _ = eng.tick()
    assert renamed == 0
    assert adapter.writes == []
    assert calls["n"] == 0


def test_skips_active_session(tmp_path):
    s = Session("fake", "s1", "Old", last_active=time.time())  # just now
    adapter = FakeAdapter([s], TRANSCRIPT)
    eng = _engine(tmp_path, adapter, FakeNamer())
    renamed, _ = eng.tick()
    assert renamed == 0
    assert adapter.writes == []


def test_idempotent_no_double_rename(tmp_path):
    adapter = FakeAdapter([_idle_session()], TRANSCRIPT)
    eng = _engine(tmp_path, adapter, FakeNamer("Billing export"))
    eng.tick()
    eng.tick()  # nothing changed -> must not rename again
    assert len(adapter.writes) == 1


def test_respects_manual_edit_until_content_changes(tmp_path):
    s = _idle_session()
    adapter = FakeAdapter([s], TRANSCRIPT)
    eng = _engine(tmp_path, adapter, FakeNamer("Billing export"))
    eng.tick()  # -> "Billing export"
    # user renames by hand; content (and last_active) unchanged
    s.title = "My custom name"
    eng.tick()
    assert s.title == "My custom name"  # not overwritten
    assert len(adapter.writes) == 1


def test_renames_again_after_new_content(tmp_path):
    s = _idle_session()
    transcripts = {"s1": [Message("user", "first task")]}
    adapter = FakeAdapter([s], transcripts)
    eng = _engine(tmp_path, adapter, FakeNamer("First"))
    eng.tick()
    # new activity arrives
    transcripts["s1"] = [Message("user", "first task"), Message("user", "second task")]
    s.last_active = time.time() - 400  # advanced, still idle
    eng.namer = FakeNamer("Second")
    eng.tick()
    assert adapter.writes == [("s1", "First"), ("s1", "Second")]


def test_dry_run_writes_nothing(tmp_path):
    adapter = FakeAdapter([_idle_session()], TRANSCRIPT)
    eng = _engine(tmp_path, adapter, FakeNamer(), dry_run=True)
    renamed, _ = eng.tick()
    assert renamed == 0
    assert adapter.writes == []


@pytest.mark.parametrize(
    ("session_filter", "expected"),
    [(None, {"s1", "s2"}), ({"s1"}, {"s1"}), ({"missing"}, set()), (set(), set())],
)
def test_session_filter_preserves_unrelated_history(tmp_path, session_filter, expected):
    sessions = [_idle_session("s1"), _idle_session("s2")]
    adapter = FakeAdapter(sessions, {s.id: TRANSCRIPT["s1"] for s in sessions})
    eng = _engine(tmp_path, adapter, FakeNamer())
    for sid in ("s1", "s2", "gone"):
        eng.state.update("fake", sid, title="Old", renamed_at=1)

    eng.tick(session_filter=session_filter)

    assert {sid for sid, _ in adapter.writes} == expected
    saved = StateStore(eng.state.path)
    for s in sessions:
        entry = saved.get("fake", s.id)
        if s.id in expected:
            assert entry["title"] == "Generated Title"
        else:
            assert entry == {"title": "Old", "renamed_at": 1}
    assert (saved.get("fake", "gone") is None) == (session_filter is None)


def test_discover_failure_preserves_state(tmp_path):
    """If an adapter's discover() throws, its state must NOT be pruned —
    otherwise the next pass treats every session as new and could clobber
    titles the user edited by hand."""
    adapter = FakeAdapter([_idle_session()], TRANSCRIPT)
    eng = _engine(tmp_path, adapter, FakeNamer("Billing export"))
    eng.tick()
    assert eng.state.get("fake", "s1") is not None
    assert eng.state.get("fake", "s1").get("content_sig")

    def boom(_since):
        raise RuntimeError("database is locked")

    adapter.discover = boom
    eng.tick()  # discover fails this pass
    assert eng.state.get("fake", "s1") is not None  # state survived
    assert eng.state.get("fake", "s1").get("content_sig")


def test_skips_reread_when_no_activity(tmp_path):
    """Once evaluated, an unchanged session is skipped without re-reading."""
    s = _idle_session()
    reads = {"n": 0}
    transcripts = {"s1": [Message("user", "Build the billing export feature")]}

    class CountingAdapter(FakeAdapter):
        def read_transcript(self, session):
            reads["n"] += 1
            return transcripts[session.id]

    adapter = CountingAdapter([s], transcripts)
    eng = _engine(tmp_path, adapter, FakeNamer("Billing export"))
    eng.tick()
    eng.tick()
    eng.tick()
    assert reads["n"] == 1  # only the first pass read the transcript


def test_tick_limit_renames_most_recent_first(tmp_path):
    now = time.time()
    sessions = [
        Session("fake", f"s{i}", f"old{i}", last_active=now - 600 - i) for i in range(5)
    ]
    transcripts = {f"s{i}": [Message("user", f"build feature number {i}")] for i in range(5)}
    adapter = FakeAdapter(sessions, transcripts)
    eng = _engine(tmp_path, adapter, FakeNamer("Fresh"))
    renamed, total = eng.tick(limit=2)
    assert total == 5  # all are candidates
    assert renamed == 2  # but only 2 renamed this pass
    assert {sid for sid, _ in adapter.writes} == {"s0", "s1"}  # most recent first


def test_batch_size_caps_renames_per_pass(tmp_path):
    now = time.time()
    sessions = [
        Session("fake", f"s{i}", f"o{i}", last_active=now - 600 - i) for i in range(5)
    ]
    transcripts = {f"s{i}": [Message("user", f"task {i}")] for i in range(5)}
    adapter = FakeAdapter(sessions, transcripts)
    eng = _engine(tmp_path, adapter, FakeNamer("X"), batch_size=3)
    renamed, total = eng.tick()  # no explicit limit -> uses batch_size
    assert total == 5
    assert renamed == 3


def test_end_to_end_real_claude_adapter(tmp_path, monkeypatch):
    """Full path: real ClaudeCodeAdapter + real Engine + real file I/O."""
    import json
    import os

    from rename.adapters import claude_code
    from rename.namers.heuristic import HeuristicNamer

    projects = tmp_path / "projects"
    proj = projects / "-Users-me-proj"
    proj.mkdir(parents=True)
    sid = "22222222-2222-2222-2222-222222222222"
    f = proj / f"{sid}.jsonl"
    rows = [
        {
            "type": "last-prompt",
            "lastPrompt": "Implement CSV export for the reports page",
            "sessionId": sid,
        },
        {"type": "ai-title", "aiTitle": "Initial topic", "sessionId": sid},
    ]
    f.write_text(
        "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n",
        encoding="utf-8",
    )
    old = time.time() - 600  # idle 10 minutes
    os.utime(f, (old, old))

    monkeypatch.setattr(claude_code, "_projects_root", lambda: projects)
    eng = _engine(tmp_path, claude_code.ClaudeCodeAdapter(), HeuristicNamer())
    renamed, _ = eng.tick()

    assert renamed == 1
    new_title = claude_code._last_ai_title(f)
    assert new_title != "Initial topic"
    assert "csv" in new_title.lower()


# --------------------------------------------------------------------------- #
# Historical baseline: pre-install sessions must not be auto-renamed.
# --------------------------------------------------------------------------- #
def _historical_engine(tmp_path, adapter, namer):
    """Same as `_engine`, but with NO pre-set baseline — so the engine will
    record one on its first tick, and historical sessions get skipped."""
    cfg = Config(idle_seconds=300, max_age_days=30, min_user_messages=1)
    state = StateStore(tmp_path / "state.json")
    return Engine(cfg, [adapter], namer, state)


def test_first_tick_records_baseline_and_skips_old_sessions(tmp_path):
    """A fresh install must NOT retroactively rename pre-existing chats."""
    s = _idle_session()  # last_active = 10 minutes ago
    adapter = FakeAdapter([s], TRANSCRIPT)
    eng = _historical_engine(tmp_path, adapter, FakeNamer("Billing export"))
    renamed, _ = eng.tick()
    assert renamed == 0          # historical, skipped
    assert adapter.writes == []  # never renamed
    assert eng.state.baseline() is not None  # baseline recorded


def test_historical_flag_lets_user_opt_in(tmp_path):
    """The "Rename historical sessions" path renames the backlog on request."""
    s = _idle_session()
    adapter = FakeAdapter([s], TRANSCRIPT)
    eng = _historical_engine(tmp_path, adapter, FakeNamer("Billing export"))
    eng.tick()  # records baseline, skips
    renamed, _ = eng.tick(include_historical=True)
    assert renamed == 1
    assert adapter.writes == [("s1", "Billing export")]


def test_baseline_does_not_block_new_activity(tmp_path):
    """After baseline is set, a session that becomes active later still
    gets renamed — only the pre-existing backlog is held back."""
    s = _idle_session()
    adapter = FakeAdapter([s], TRANSCRIPT)
    eng = _historical_engine(tmp_path, adapter, FakeNamer("Billing export"))
    eng.tick()  # baseline set ≈ now, s is historical, skipped
    # Simulate the user touching the session right now — its last_active
    # moves well past the baseline.
    s.last_active = eng.state.baseline() + 1
    eng.cfg.idle_seconds = 0  # otherwise "active" gate keeps it out
    renamed, _ = eng.tick()
    assert renamed == 1
    assert adapter.writes == [("s1", "Billing export")]


def test_codex_indexed_title_persists_and_refreshes_end_to_end(tmp_path, monkeypatch):
    """Full synthetic Codex lifecycle: rename persists to session_index.jsonl
    and SQLite, survives updated_at_ms bump without double-renaming, respects
    manual edits, and refreshes when new messages arrive."""
    import json
    import sqlite3
    import sys

    from rename import service
    from rename.adapters import codex
    from rename.namers.heuristic import HeuristicNamer

    codex_home = tmp_path / ".codex"
    codex_home.mkdir(parents=True)
    db = codex_home / "state_5.sqlite"
    idx = codex_home / "session_index.jsonl"
    rollout = codex_home / "sessions" / "rollout.jsonl"
    rollout.parent.mkdir(parents=True)

    tid = "019e0000-0000-7000-8000-000000000099"
    old_ms = int((time.time() - 900) * 1000)

    with closing(sqlite3.connect(db)) as con:
        con.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, rollout_path TEXT, "
            "updated_at_ms INTEGER, cwd TEXT, archived INTEGER, first_user_message TEXT)"
        )
        con.execute(
            "INSERT INTO threads VALUES (?,?,?,?,?,?,?)",
            (tid, "Check git status", str(rollout), old_ms, str(tmp_path), 0, "Check git status"),
        )
        con.commit()

    rollout.write_text(
        json.dumps({"type": "session_meta", "payload": {"id": tid}}) + "\n"
        + json.dumps({
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Fix Stripe webhook verification"}],
            },
        }) + "\n",
        encoding="utf-8",
    )
    idx.write_text(
        json.dumps({"id": tid, "thread_name": "Check git status"}) + "\n",
        encoding="utf-8",
    )

    # Synthetic codex app-server mirroring real Codex: updates session_index.jsonl,
    # threads.title, and bumps threads.updated_at_ms.
    server_script = tmp_path / "codex_server.py"
    server_script.write_text(
        """\
import json, os, sqlite3, sys, time
from contextlib import closing
from pathlib import Path

root = Path(os.environ["CODEX_HOME"])
for raw in sys.stdin:
    if not raw.strip():
        continue
    msg = json.loads(raw)
    method, rid = msg.get("method"), msg.get("id")
    if method == "initialize":
        print(json.dumps({"id": rid, "result": {"codexHome": str(root)}}), flush=True)
    elif method == "thread/name/set":
        p = msg["params"]
        with (root / "session_index.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"id": p["threadId"], "thread_name": p["name"]}) + "\\n")
        with closing(sqlite3.connect(root / "state_5.sqlite")) as con, con:
            con.execute(
                "UPDATE threads SET title = ?, updated_at_ms = ? WHERE id = ?",
                (p["name"], int(time.time() * 1000), p["threadId"]),
            )
        print(json.dumps({"id": rid, "result": {}}), flush=True)
""",
        encoding="utf-8",
    )

    real_popen = codex.subprocess.Popen
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(codex.shutil, "which", lambda _: "/synthetic/codex")
    monkeypatch.setattr(
        codex.subprocess,
        "Popen",
        lambda argv, **kw: real_popen([sys.executable, str(server_script), *argv[1:]], **kw),
    )

    assert service._passthrough_env()["CODEX_HOME"] == str(codex_home)

    adapter = codex.CodexAdapter()
    eng = _engine(tmp_path, adapter, HeuristicNamer())

    # 1. Initial rename persists to both session_index.jsonl and SQLite
    renamed, _ = eng.tick(include_historical=True)
    assert renamed == 1
    first_title = adapter.discover(0)[0].title
    assert first_title and "stripe" in first_title.lower()
    assert codex._indexed_titles(idx)[tid] == first_title
    with closing(sqlite3.connect(db)) as con:
        row = con.execute("SELECT title FROM threads WHERE id=?", (tid,)).fetchone()
        assert row[0] == first_title

    # 2. Even after thread/name/set bumped updated_at_ms and idle window passes,
    # content signature prevents redundant re-rename.
    bumped_old_ms = int((time.time() - 600) * 1000)
    with closing(sqlite3.connect(db)) as con:
        con.execute("UPDATE threads SET updated_at_ms = ? WHERE id = ?", (bumped_old_ms, tid))
        con.commit()
    assert eng.tick() == (0, 0)

    # 3. Manual title edit in session_index.jsonl is respected when no new content
    with idx.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"id": tid, "thread_name": "My manual Codex title"}) + "\n")
    assert adapter.discover(0)[0].title == "My manual Codex title"
    assert eng.tick() == (0, 0)
    assert adapter.discover(0)[0].title == "My manual Codex title"

    # 4. New conversation turn arrives and goes idle -> title refreshes automatically
    with rollout.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{
                        "type": "input_text",
                        "text": "Now migrate billing invoices to Postgres",
                    }],
                },
            }) + "\n"
        )
    newer_idle_ms = int((time.time() - 400) * 1000)
    with closing(sqlite3.connect(db)) as con:
        con.execute("UPDATE threads SET updated_at_ms = ? WHERE id = ?", (newer_idle_ms, tid))
        con.commit()

    renamed2, _ = eng.tick()
    assert renamed2 == 1
    refreshed = adapter.discover(0)[0].title
    assert refreshed != "My manual Codex title"
    assert "postgres" in refreshed.lower() or "billing" in refreshed.lower()
    assert codex._indexed_titles(idx)[tid] == refreshed


def test_preview_all_assessment_gates_is_read_only(tmp_path):
    from rename import util

    now = 10_000_000
    sessions = [
        Session("fake", name, name, now - 600)
        for name in ("blocked", "seen", "thin", "artifact", "unchanged", "missing",
                     "same", "candidate", "error")
    ]
    sessions[0].rename_block_reason = "busy"
    sessions.extend([
        Session("fake", "old", "old", now - 800),
        Session("fake", "ancient", "ancient", 1),
        Session("fake", "active", None, now),
    ])
    messages = {s.id: TRANSCRIPT["s1"] for s in sessions if s.id != "error"}
    messages["thin"] = [Message("user", "ok")]
    messages["artifact"] = [Message("user", "You name coding-assistant sessions")]
    adapter = FakeAdapter(sessions, messages)
    namer = FakeNamer()
    namer.generate = lambda msgs, old_title, **kw: {
        "same": "Same", "missing": None,
    }.get(old_title, "new")
    eng = _engine(tmp_path, adapter, namer)
    broken = FakeAdapter([], {})
    broken.name = "broken"
    broken.discover = lambda _: 1 / 0
    eng.adapters.insert(0, broken)
    eng.state.set_baseline(now - 700)
    eng.state.update("fake", "seen", seen_active=now - 600)
    eng.state.update("fake", "unchanged", content_sig=util.signature(TRANSCRIPT["s1"]))
    plans, alive, healthy = eng.plan(now)
    assert healthy == {"fake"} and ("fake", "error") in alive
    reasons = {p.session.id: p.reason for _, p in plans}
    assert "ancient" not in reasons and "error" not in reasons
    for key, prefix in {
        "old": "pre-existing", "active": "active", "blocked": "busy",
        "seen": "no activity", "artifact": "namer/CLI", "thin": "no substantive",
        "unchanged": "unchanged", "missing": "namer returned", "same": "already",
        "candidate": "idle",
    }.items():
        assert reasons[key].startswith(prefix)
    assert ("fake", "ancient") in eng.plan(now, include_historical=True)[1]
    assert not adapter.writes and not eng.state.path.exists()


def test_pass_isolates_read_name_write_failures(tmp_path, capsys):
    names = ["read", "name", "write", "empty", "same", "success", "blocked"]
    sessions = [Session("fake", name, name, 10_000 - i) for i, name in enumerate(names)]
    sessions[-1].rename_block_reason = "busy"
    adapter = FakeAdapter(sessions, {k: TRANSCRIPT["s1"] for k in names[1:]})
    eng = _engine(tmp_path, adapter, FakeNamer())

    def generate(msgs, old_title, **kw):
        if old_title == "name":
            raise TimeoutError()
        return {"empty": "", "same": "Same"}.get(old_title, "Title")

    def write(session, title):
        if session.id == "write":
            raise PermissionError()
        adapter.writes.append((session.id, title))

    eng.namer.generate = generate
    adapter.set_title = write
    assert eng.tick(include_historical=True, progress=True) == (1, 5)
    assert adapter.writes == [("success", "Title")] and eng.last_pass_failed
    saved = StateStore(eng.state.path)
    for name in names[:4]:
        assert saved.get("fake", name) is None
    assert saved.renamed_count("fake") == 1
    assert saved.get("fake", "same")["content_sig"]
    assert "seen_active" not in saved.get("fake", "blocked")
    assert "rename write failed" in capsys.readouterr().err


def test_targeted_pass_reaches_beyond_lookback_and_reports_missing(tmp_path):
    adapter = FakeAdapter([Session("fake", "s1", None, 1)], TRANSCRIPT)
    eng = _historical_engine(tmp_path, adapter, FakeNamer())
    assert eng.tick(session_filter={"s1", "gone"}) == (1, 1)
    assert eng.state.baseline() is None and eng.last_pass_failed
    assert eng.tick(session_filter={"s1"}) == (0, 0)
    assert not eng.last_pass_failed
    with pytest.raises(ValueError):
        eng.tick(limit=-1)


def test_dry_run_never_seeds_baseline_or_marks_seen(tmp_path, monkeypatch, capsys):
    from rename import util

    monkeypatch.setattr(util, "now", lambda: 1000)
    adapter = FakeAdapter([Session("fake", "s1", "old", 100)], TRANSCRIPT)
    eng = _historical_engine(tmp_path, adapter, FakeNamer())
    eng.cfg.dry_run = True
    assert eng.tick() == (0, 0)
    assert eng.tick(include_historical=True) == (0, 1)
    assert "[dry-run]" in capsys.readouterr().out
    assert eng.state.baseline() is None and eng.state.get("fake", "s1") is None
    assert not eng.state.path.exists() and adapter.writes == []


def test_watch_continues_after_failure_without_sleeping_on_stop(tmp_path, monkeypatch, capsys):
    from unittest.mock import Mock

    eng = _engine(tmp_path, FakeAdapter([], {}), FakeNamer())
    eng.tick = Mock(side_effect=[PermissionError("state denied"), (1, 2)])
    sleep = Mock()
    monkeypatch.setattr(time, "sleep", sleep)
    eng.run_forever(stop=lambda: eng.tick.call_count == 2)
    sleep.assert_called_once_with(eng.cfg.poll_seconds)
    captured = capsys.readouterr()
    assert "state denied" in captured.err and "1 more queued" in captured.out


def test_failed_state_save_retries_bookkeeping_without_reapplying(tmp_path, monkeypatch):
    from rename import util

    adapter = FakeAdapter([_idle_session()], TRANSCRIPT)
    eng = _engine(tmp_path, adapter, FakeNamer())
    eng.state.save()
    initial = eng.state.path.read_bytes()
    with monkeypatch.context() as mp:
        def fail(*args):
            raise PermissionError()

        mp.setattr(util.os, "replace", fail)
        with pytest.raises(PermissionError):
            eng.tick()
    assert eng.state.path.read_bytes() == initial and not list(tmp_path.glob("*.tmp"))
    assert eng.tick() == (0, 0)
    assert len(adapter.writes) == 1 and StateStore(eng.state.path).renamed_count("fake") == 1


def test_preview_uses_stable_start_until_first_apply(tmp_path, monkeypatch):
    from rename import util

    now = 1000
    monkeypatch.setattr(util, "now", lambda: now)
    session = Session("fake", "s1", None, 500)
    adapter = FakeAdapter([session], TRANSCRIPT)
    eng = _historical_engine(tmp_path, adapter, FakeNamer())
    eng.cfg.dry_run = True
    assert eng.tick() == (0, 0)
    session.last_active = 1100
    now = 1500
    assert eng.tick() == (0, 1)
    assert eng.state.baseline() is None and not eng.state.path.exists()
    eng.cfg.dry_run = False
    assert eng.tick() == (0, 0)
    assert eng.state.baseline() == 1500 and not adapter.writes


def test_target_reassesses_thin_session_but_protects_manual_edits(tmp_path):
    session = _idle_session()
    adapter = FakeAdapter([session], TRANSCRIPT)
    eng = _engine(tmp_path, adapter, FakeNamer())
    eng.cfg.min_user_messages = 2
    assert eng.tick() == (0, 0)
    assert eng.state.get("fake", "s1")["seen_active"] == session.last_active
    eng.cfg.min_user_messages = 0
    assert eng.tick(session_filter={"s1"}) == (1, 1)
    session.title = "Manual"
    assert eng.tick(session_filter={"s1"}) == (0, 0)
    assert session.title == "Manual"


def test_daemon_observes_new_state_and_refuses_stale_save(tmp_path):
    adapter = FakeAdapter([_idle_session()], TRANSCRIPT)
    daemon = _engine(tmp_path, adapter, FakeNamer())
    daemon.state.save()
    manual = StateStore(daemon.state.path)
    manual.update("fake", "s1", seen_active=adapter._sessions[0].last_active)
    manual.save()
    with pytest.raises(OSError, match="state changed"):
        daemon.state.save()
    assert daemon.tick() == (0, 0)
    assert daemon.state.get("fake", "s1")["seen_active"] == adapter._sessions[0].last_active


def test_targeted_pass_ignores_unrelated_failure_but_reports_target_failure(tmp_path):
    other = FakeAdapter([], {})
    other.name = "other"
    other.discover = lambda _: 1 / 0
    target = FakeAdapter([_idle_session()], TRANSCRIPT)
    eng = _engine(tmp_path, target, FakeNamer())
    eng.adapters.insert(0, other)
    assert eng.tick(session_filter={"s1"}) == (1, 1)
    assert not eng.last_pass_failed
    assert eng.tick(session_filter={"missing"}) == (0, 0)
    assert eng.last_pass_failed
    target._sessions[0].rename_block_reason = "offline"
    assert eng.tick(session_filter={"s1"}) == (0, 0)
    assert eng.last_pass_failed


def test_lookback_cannot_forget_manual_title(tmp_path):
    session = _idle_session()
    session.last_active -= 60 * 86400
    adapter = FakeAdapter([session], TRANSCRIPT)
    eng = _engine(tmp_path, adapter, FakeNamer())
    assert eng.tick(include_historical=True) == (1, 1)
    session.title = "My title"
    assert eng.tick() == (0, 0)  # this scan does not cover the session
    assert eng.tick(include_historical=True) == (0, 0)
    assert session.title == "My title"


def test_disappearing_store_does_not_erase_history(tmp_path):
    adapter = FakeAdapter([_idle_session()], TRANSCRIPT)
    eng = _engine(tmp_path, adapter, FakeNamer())
    assert eng.tick() == (1, 1)
    adapter._sessions.clear()
    adapter.available = lambda: False
    assert eng.tick() == (0, 0)
    assert StateStore(eng.state.path).renamed_count("fake") == 1
    adapter.available = lambda: True
    assert eng.tick() == (0, 0)
    assert StateStore(eng.state.path).renamed_count("fake") == 0


def test_namer_miss_fails_one_shot_but_remains_retryable(tmp_path):
    adapter = FakeAdapter([_idle_session()], TRANSCRIPT)
    eng = _engine(tmp_path, adapter, FakeNamer(None))
    assert eng.tick() == (0, 1)
    assert eng.last_pass_failed and eng.state.get("fake", "s1") is None
    eng.namer = FakeNamer()
    assert eng.tick() == (1, 1)
    assert not eng.last_pass_failed


@pytest.mark.parametrize("same_tool", [True, False])
def test_ambiguous_target_never_renames_multiple_conversations(tmp_path, same_tool):
    first = FakeAdapter([_idle_session()], TRANSCRIPT)
    other = FakeAdapter([_idle_session()], TRANSCRIPT)
    eng = _engine(tmp_path, first, FakeNamer())
    if same_tool:
        first._sessions.extend(other._sessions)
        plans, _, _ = eng.plan(limit=1)
        assert len(plans) == 1 and plans[0][1].reason == "ambiguous session ID"
        assert eng.tick() == (0, 0) and eng.last_pass_failed
    else:
        other.name = "other"
        eng.adapters.append(other)
    assert eng.tick(session_filter={"s1"}) == (0, 0)
    assert eng.last_pass_failed and not first.writes and not other.writes
    assert StateStore(eng.state.path).tracked_count() == 0
