import time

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


class _SelectiveNamer(Namer):
    """Returns no title for sessions whose user text matches `mute`."""

    name = "fake"

    def __init__(self, mute="newer", title="Fresh"):
        self.mute = mute
        self.title = title
        self.calls: list[str] = []

    def generate(self, messages, *, old_title=None, cwd=None, tool=None):
        text = messages[0].text
        self.calls.append(text)
        if self.mute and self.mute in text:
            return ""
        return self.title


def _two_idle_sessions():
    now = time.time()
    sessions = [
        Session("fake", "newer", "Old newer", last_active=now - 600),
        Session("fake", "older", "Old older", last_active=now - 900),
    ]
    transcripts = {
        "newer": [Message("user", "newer task")],
        "older": [Message("user", "older task")],
    }
    return sessions, transcripts


def test_empty_namer_title_does_not_starve_older_candidates(tmp_path):
    """A session whose namer keeps returning nothing must not hold the batch
    forever: the next pass has to reach the older candidate."""
    sessions, transcripts = _two_idle_sessions()
    adapter = FakeAdapter(sessions, transcripts)
    namer = _SelectiveNamer()
    eng = _engine(tmp_path, adapter, namer, batch_size=1)

    renamed, total = eng.tick()
    assert (renamed, total) == (0, 2)
    assert adapter.writes == []
    assert namer.calls == ["newer task"]

    renamed, total = eng.tick()
    assert renamed == 1
    assert adapter.writes == [("older", "Fresh")]
    assert namer.calls == ["newer task", "older task"]


def test_empty_namer_title_is_retried_after_cooldown(tmp_path):
    """The cooldown delays a failed session; it never drops it for good."""
    sessions, transcripts = _two_idle_sessions()
    adapter = FakeAdapter(sessions, transcripts)
    namer = _SelectiveNamer()
    eng = _engine(tmp_path, adapter, namer, batch_size=1)

    eng.tick()  # newer misses and cools down
    eng.tick()  # older gets renamed
    namer.mute = ""  # namer recovers
    eng.cfg.namer_retry_seconds = 0  # cooldown elapsed

    renamed, total = eng.tick()
    assert (renamed, total) == (1, 1)
    assert ("newer", "Fresh") in adapter.writes


def test_cooldown_expires_on_its_own(tmp_path):
    """A miss older than the cooldown is eligible again without a config change."""
    sessions, transcripts = _two_idle_sessions()
    adapter = FakeAdapter(sessions, transcripts)
    namer = _SelectiveNamer()
    eng = _engine(tmp_path, adapter, namer, batch_size=1)

    eng.tick()  # newer misses and cools down
    entry = eng.state.get("fake", "newer")
    cooldown = getattr(eng.cfg, "namer_retry_seconds", 300)
    entry["last_miss_ts"] = time.time() - cooldown - 1
    namer.mute = ""

    # The never-attempted older session gets its turn first...
    eng.tick()
    assert adapter.writes == [("older", "Fresh")]
    # ...and the cooled-down session is still retried, not dropped.
    renamed, _ = eng.tick()
    assert renamed == 1
    assert ("newer", "Fresh") in adapter.writes


def test_namer_exception_does_not_starve_older_candidates(tmp_path):
    """A namer that raises is backed off exactly like an empty title."""

    class RaisingNamer(Namer):
        name = "fake"

        def __init__(self):
            self.calls: list[str] = []

        def generate(self, messages, *, old_title=None, cwd=None, tool=None):
            text = messages[0].text
            self.calls.append(text)
            if "newer" in text:
                raise RuntimeError("namer boom")
            return "Fresh"

    sessions, transcripts = _two_idle_sessions()
    adapter = FakeAdapter(sessions, transcripts)
    namer = RaisingNamer()
    eng = _engine(tmp_path, adapter, namer, batch_size=1)

    assert eng.tick() == (0, 2)
    assert adapter.writes == []
    assert eng.tick() == (1, 1)
    assert adapter.writes == [("older", "Fresh")]


def test_five_failing_sessions_do_not_starve_older_candidate(tmp_path, monkeypatch):
    """Several failing newer sessions must not cycle forever ahead of an older
    never-attempted candidate.

    With batch_size=1 and the default cooldown, five newer sessions that always
    return an empty title used to refill the single slot every pass, so an older
    session that could be named was never tried. A never-attempted candidate now
    takes its turn ahead of ones already being retried."""
    import rename.util as util

    base = 1_000_000.0
    clock = {"t": base}
    monkeypatch.setattr(util, "now", lambda: clock["t"])

    sessions = [
        Session("fake", f"f{i}", f"Old f{i}", last_active=base - 600 - i)
        for i in range(1, 6)
    ]
    sessions.append(Session("fake", "target", "Old target", last_active=base - 900))
    transcripts = {f"f{i}": [Message("user", f"fail{i} task")] for i in range(1, 6)}
    transcripts["target"] = [Message("user", "target task")]

    adapter = FakeAdapter(sessions, transcripts)
    namer = _SelectiveNamer(mute="fail")
    eng = _engine(tmp_path, adapter, namer, batch_size=1)

    for _ in range(15):
        before = len(namer.calls)
        eng.tick()
        assert len(namer.calls) - before <= 1  # per-pass call limit preserved
        if adapter.writes:
            break
        clock["t"] += eng.cfg.poll_seconds

    assert ("target", "Fresh") in adapter.writes
    assert "target task" in namer.calls


def test_least_recently_attempted_retry_wins_after_cooldown(tmp_path, monkeypatch):
    """The least recently attempted eligible retry goes first.

    With batch_size=1 and the default cooldown, five newer sessions that always
    fail used to refill the single slot in recency order, so an older session
    that had already failed once (and would succeed on its next attempt) was
    never retried. Retries are now ordered least-recently-attempted first.
    The old session was the first to miss, so once every candidate has missed
    once and the cooldown has elapsed it is the next one picked.
    """
    import rename.util as util

    base = 1_000_000.0
    clock = {"t": base}
    monkeypatch.setattr(util, "now", lambda: clock["t"])

    sessions = [
        Session("fake", f"f{i}", f"Old f{i}", last_active=base - 600 - i)
        for i in range(1, 6)
    ]
    sessions.append(Session("fake", "target", "Old target", last_active=base - 900))
    transcripts = {f"f{i}": [Message("user", f"fail{i} task")] for i in range(1, 6)}
    transcripts["target"] = [Message("user", "target task")]

    adapter = FakeAdapter(sessions, transcripts)
    # The five newer sessions always fail; the target fails once and then
    # succeeds, so once the retries rotate fairly it is named on its second try.
    class _ThenSucceed(Namer):
        name = "fake"

        def __init__(self):
            self.calls: list[str] = []
            self.missed: set[str] = set()

        def generate(self, messages, *, old_title=None, cwd=None, tool=None):
            text = messages[0].text
            self.calls.append(text)
            if "fail" in text:
                return ""
            if text not in self.missed:
                self.missed.add(text)
                return ""
            return "Fresh"

    namer = _ThenSucceed()
    eng = _engine(tmp_path, adapter, namer, batch_size=1)

    # First passes give every never-attempted candidate a turn (most-recent
    # first), so all six miss once. Then retries rotate least-recently-attempted
    # first; the target was attempted first, so it is the one picked after the
    # cooldown, and its second attempt succeeds.
    for _ in range(40):
        before = len(namer.calls)
        renamed, _ = eng.tick()
        assert len(namer.calls) - before <= 1  # per-pass call limit preserved
        clock["t"] += eng.cfg.poll_seconds
        if renamed:
            break

    assert ("target", "Fresh") in adapter.writes
    assert "target task" in namer.calls


def test_explicit_session_rename_ignores_cooldown(tmp_path, monkeypatch):
    """A manual --session rename is not silently dropped by the cooldown.

    ``rename list`` keeps proposing a session that is still cooling down, so
    an explicit ``--session`` request must not be a no-op for the same reason
    the automatic pass skips it.
    """
    import rename.util as util

    base = 1_000_000.0
    clock = {"t": base}
    monkeypatch.setattr(util, "now", lambda: clock["t"])

    sessions = [
        Session("fake", "newer", "Old newer", last_active=base - 600),
        Session("fake", "older", "Old older", last_active=base - 900),
    ]
    transcripts = {
        "newer": [Message("user", "newer task")],
        "older": [Message("user", "older task")],
    }
    adapter = FakeAdapter(sessions, transcripts)
    namer = _SelectiveNamer()
    eng = _engine(tmp_path, adapter, namer, batch_size=1)

    eng.tick()  # newer misses and starts cooling down
    namer.mute = ""  # the namer recovers; the cooldown is still running

    # The user explicitly asks to rename the cooled-down session. Without the
    # cooldown bypass the session would be skipped and nothing written.
    renamed, total = eng.tick(session_filter={"newer"})
    assert total == 1
    assert renamed == 1
    assert adapter.writes == [("newer", "Fresh")]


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
    time.sleep(0.05)  # nudge clock so last_active > baseline unambiguously
    s.last_active = time.time()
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

    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE threads (id TEXT PRIMARY KEY, title TEXT, rollout_path TEXT, "
        "updated_at_ms INTEGER, cwd TEXT, archived INTEGER, first_user_message TEXT)"
    )
    con.execute(
        "INSERT INTO threads VALUES (?,?,?,?,?,?,?)",
        (tid, "Check git status", str(rollout), old_ms, str(tmp_path), 0, "Check git status"),
    )
    con.commit()
    con.close()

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
        con = sqlite3.connect(root / "state_5.sqlite")
        con.execute(
            "UPDATE threads SET title = ?, updated_at_ms = ? WHERE id = ?",
            (p["name"], int(time.time() * 1000), p["threadId"]),
        )
        con.commit()
        con.close()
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
    con = sqlite3.connect(db)
    assert con.execute("SELECT title FROM threads WHERE id=?", (tid,)).fetchone()[0] == first_title
    con.close()

    # 2. Even after thread/name/set bumped updated_at_ms and idle window passes,
    # content signature prevents redundant re-rename.
    bumped_old_ms = int((time.time() - 600) * 1000)
    con = sqlite3.connect(db)
    con.execute("UPDATE threads SET updated_at_ms = ? WHERE id = ?", (bumped_old_ms, tid))
    con.commit()
    con.close()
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
    con = sqlite3.connect(db)
    con.execute("UPDATE threads SET updated_at_ms = ? WHERE id = ?", (newer_idle_ms, tid))
    con.commit()
    con.close()

    renamed2, _ = eng.tick()
    assert renamed2 == 1
    refreshed = adapter.discover(0)[0].title
    assert refreshed != "My manual Codex title"
    assert "postgres" in refreshed.lower() or "billing" in refreshed.lower()
    assert codex._indexed_titles(idx)[tid] == refreshed
