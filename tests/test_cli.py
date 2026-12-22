import argparse
import json
import time
from types import SimpleNamespace

import pytest

from rename import cli
from rename.config import Config
from rename.models import Message, RenamePlan, Session


class FakeAdapter:
    name = "fake"
    label = "FakeTool"

    def __init__(self, sessions, transcripts=None):
        self._sessions = sessions
        self._t = transcripts or {}

    def discover(self, since):
        return [s for s in self._sessions if s.last_active >= since]

    def read_transcript(self, s):
        return self._t.get(s.id, [])


def _args(**kw):
    base = dict(
        query="", content=False, tool=None, days=90, limit=30, verbose=False, json=False
    )
    base.update(kw)
    return argparse.Namespace(**base)


def test_search_by_title(capsys, monkeypatch):
    now = time.time()
    sessions = [
        Session("fake", "s1", "Fix the deploy script", last_active=now - 100),
        Session("fake", "s2", "Add dark mode toggle", last_active=now - 200),
    ]
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter(sessions)])
    rc = cli.cmd_search(_args(query="deploy"))
    out = capsys.readouterr().out
    assert rc == 0
    assert "Fix the deploy script" in out
    assert "Add dark mode toggle" not in out
    assert "1 match" in out


def test_search_is_case_insensitive(capsys, monkeypatch):
    now = time.time()
    sessions = [Session("fake", "s1", "Deploy To Production", last_active=now)]
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter(sessions)])
    cli.cmd_search(_args(query="DEPLOY"))
    assert "Deploy To Production" in capsys.readouterr().out


def test_search_no_match(capsys, monkeypatch):
    now = time.time()
    sessions = [Session("fake", "s1", "Hello world", last_active=now)]
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter(sessions)])
    rc = cli.cmd_search(_args(query="zzz"))
    out = capsys.readouterr().out
    assert rc == 0
    assert "No sessions matching" in out


def test_search_content_flag(capsys, monkeypatch):
    now = time.time()
    sessions = [Session("fake", "s1", "Generic title", last_active=now)]
    transcripts = {"s1": [Message("user", "we should migrate to postgres next sprint")]}
    monkeypatch.setattr(
        cli, "get_adapters", lambda cfg: [FakeAdapter(sessions, transcripts)]
    )

    # title alone does not match "postgres"
    cli.cmd_search(_args(query="postgres", content=False))
    assert "No sessions matching" in capsys.readouterr().out

    # --content searches the transcript and finds it
    cli.cmd_search(_args(query="postgres", content=True))
    out = capsys.readouterr().out
    assert "Generic title" in out
    assert "postgres" in out  # snippet shown


def test_search_respects_days_window(capsys, monkeypatch):
    now = time.time()
    sessions = [Session("fake", "s1", "old deploy notes", last_active=now - 100 * 86400)]
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter(sessions)])
    cli.cmd_search(_args(query="deploy", days=30))  # 100 days ago > 30d window
    assert "No sessions matching" in capsys.readouterr().out


def test_search_json_output(capsys, monkeypatch):
    now = time.time()
    sessions = [
        Session("fake", "s1", "Deploy stuff", last_active=now - 50, cwd="/home/me/proj")
    ]
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter(sessions)])
    cli.cmd_search(_args(query="deploy", json=True))
    data = json.loads(capsys.readouterr().out)
    assert data[0]["tool"] == "fake"
    assert data[0]["id"] == "s1"
    assert data[0]["title"] == "Deploy stuff"
    assert data[0]["cwd"] == "/home/me/proj"


@pytest.mark.parametrize(
    ("flag", "value"), [("--days", "-1"), ("--days", "-90"), ("--limit", "-1")]
)
def test_search_rejects_negative_values_before_discovery(
    flag, value, monkeypatch, capsys
):
    discovered = []
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: discovered.append(True) or [])
    with pytest.raises(SystemExit) as exit:
        cli.main(["search", "deploy", flag, value])
    assert exit.value.code == 2
    assert flag in capsys.readouterr().err
    assert discovered == []


def test_search_accepts_zero_days_and_zero_limit(capsys, monkeypatch):
    now = time.time()
    sessions = [Session("fake", "s1", "deploy notes", last_active=now)]
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter(sessions)])

    args = cli.build_parser().parse_args(["search", "deploy", "--days", "0", "--limit", "0"])
    assert (args.days, args.limit) == (0, 0)
    assert cli.cmd_search(args) == 0
    out = capsys.readouterr().out
    assert "1 match" in out  # --days 0 searched all history
    assert "deploy notes" not in out  # --limit 0 shows no rows


def test_stats_json(capsys, monkeypatch):
    now = time.time()
    sessions = [
        Session("fake", "s1", "Has a title", last_active=now - 1000),  # stale
        Session("fake", "s2", None, last_active=now - 10),  # untitled, active
        Session("fake", "s3", "", last_active=now - 9999),  # untitled, stale
    ]
    monkeypatch.setattr(cli.config_mod, "load", lambda path=None: Config(idle_seconds=300))
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter(sessions)])
    cli.cmd_stats(_args(days=0, json=True))
    data = json.loads(capsys.readouterr().out)
    assert data["total"]["sessions"] == 3
    assert data["total"]["untitled"] == 2
    assert data["total"]["stale"] == 2  # s1 + s3 (idle > 300s)
    assert data["tools"][0]["tool"] == "fake"


def test_stats_table(capsys, monkeypatch):
    now = time.time()
    sessions = [Session("fake", "s1", "Title", last_active=now - 1000)]
    monkeypatch.setattr(cli.config_mod, "load", lambda path=None: Config(idle_seconds=300))
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter(sessions)])
    rc = cli.cmd_stats(_args(days=0))
    out = capsys.readouterr().out
    assert rc == 0
    assert "FakeTool" in out
    assert "Total" in out
    assert "additional eligibility rules apply" in out
    assert "rename list" in out
    assert "rename will rename these" not in out


def _stub_list(monkeypatch, plans, now):
    adapter = FakeAdapter([])
    engine = SimpleNamespace(plan=lambda: ([(adapter, p) for p in plans], None, None))
    monkeypatch.setattr(cli.config_mod, "load", lambda path=None: Config())
    monkeypatch.setattr(cli, "_build", lambda cfg: ([adapter], None, None, engine))
    monkeypatch.setattr(cli.util, "now", lambda: now)


def test_list_json_preview(capsys, monkeypatch):
    now = 1_700_000_000
    plans = [
        RenamePlan(
            Session("fake", "rename-1", "Old title", now - 370, cwd="/example/project"),
            "rename",
            new_title="修复部署流程",
            reason="idle 6m",
        ),
        RenamePlan(
            Session("fake", "skip-2", "Current title", now - 481),
            "skip",
            new_title="Current title",
            reason="already current",
        ),
    ]
    _stub_list(monkeypatch, plans, now)

    assert cli.cmd_list(_args(json=True)) == 0
    assert json.loads(capsys.readouterr().out) == [
        {
            "tool": "fake",
            "id": "rename-1",
            "title": "Old title",
            "proposed_title": "修复部署流程",
            "action": "rename",
            "reason": "idle 6m",
            "idle_seconds": 370,
            "cwd": "/example/project",
        },
        {
            "tool": "fake",
            "id": "skip-2",
            "title": "Current title",
            "proposed_title": None,
            "action": "skip",
            "reason": "already current",
            "idle_seconds": 481,
            "cwd": None,
        },
    ]


def test_list_json_empty_preview(capsys, monkeypatch):
    _stub_list(monkeypatch, [], 1_700_000_000)

    assert cli.cmd_list(_args(json=True)) == 0
    assert json.loads(capsys.readouterr().out) == []
