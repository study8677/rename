import argparse
import json
import time
from types import SimpleNamespace

import pytest

from rename import adapters, cli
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
    # Older than the 90-day default: ``--days 0`` must include it, proving
    # unrestricted history rather than the default window.
    sessions = [Session("fake", "s1", "deploy notes", last_active=now - 400 * 86400)]
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter(sessions)])

    args = cli.build_parser().parse_args(["search", "deploy", "--days", "0", "--limit", "0"])
    assert (args.days, args.limit) == (0, 0)
    assert cli.cmd_search(args) == 0
    out = capsys.readouterr().out
    assert "1 match" in out  # --days 0 searched all history
    assert "deploy notes" not in out  # --limit 0 shows no rows


def test_highlight_alignment_ascii_unicode_repeated_and_empty(monkeypatch):
    monkeypatch.setattr(cli, "_c", lambda s, code: f"[{s}]")

    assert cli._highlight("Istanbul API logs", "API") == "Istanbul [API] logs"
    assert cli._highlight("İstanbul API logs", "API") == "İstanbul [API] logs"
    assert (
        cli._highlight("İstanbul API and İzmir api", "API")
        == "İstanbul [API] and İzmir [api]"
    )
    assert cli._highlight("İstanbul APIAPI", "api") == "İstanbul [API][API]"
    assert cli._highlight("İstanbul İzmir", "İ") == "[İ]stanbul [İ]zmir"
    assert cli._highlight("İstanbul", "i") == "[İ]stanbul"
    assert cli._highlight("İstanbul API logs", "") == "İstanbul API logs"
    assert cli._highlight("İstanbul API logs", "zzz") == "İstanbul API logs"


def test_highlight_preserves_unstyled_and_ansi_tty(monkeypatch):
    monkeypatch.setattr(cli, "_tty", lambda: False)
    assert cli._highlight("İstanbul API logs", "API") == "İstanbul API logs"
    assert cli._highlight("İstanbul", "i") == "İstanbul"

    monkeypatch.setattr(cli, "_tty", lambda: True)
    assert cli._highlight("İstanbul API logs", "API") == "İstanbul \033[1;33mAPI\033[0m logs"


def test_search_unicode_prefix_highlight_and_json(capsys, monkeypatch):
    now = time.time()
    sessions = [Session("fake", "s1", "İstanbul API logs", last_active=now)]
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter(sessions)])

    monkeypatch.setattr(cli, "_tty", lambda: True)
    assert cli.cmd_search(_args(query="API")) == 0
    out = capsys.readouterr().out
    assert "İstanbul \033[1;33mAPI\033[0m logs" in out

    assert cli.cmd_search(_args(query="API", json=True)) == 0
    data = json.loads(capsys.readouterr().out)
    assert len(data) == 1
    assert data[0]["title"] == "İstanbul API logs"


def test_stats_rejects_negative_days_before_discovery(capsys, monkeypatch):
    def unexpected_access(*args):
        pytest.fail("stats accessed adapters or session data before validating --days")

    monkeypatch.setattr(cli.config_mod, "load", lambda: Config())
    monkeypatch.setattr(cli, "get_adapters", unexpected_access)
    monkeypatch.setattr(cli, "StateStore", unexpected_access)
    with pytest.raises(SystemExit) as exc:
        cli.main(["stats", "--days", "-1", "--json"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert "--days" in captured.err
    assert captured.out == ""


@pytest.mark.parametrize(
    ("flags", "scope", "count"),
    [([], None, 2), (["--days", "0"], None, 2), (["--days", "1"], 1, 1)],
)
def test_stats_days_json(flags, scope, count, capsys, monkeypatch, tmp_path):
    now = 1_700_000_000
    sessions = [
        Session("fake", "s1", "At cutoff", last_active=now - 86400),
        Session("fake", "s2", "Before cutoff", last_active=now - 86401),
    ]
    monkeypatch.setattr(cli.util, "now", lambda: now)
    monkeypatch.setattr(cli.util, "state_path", lambda: tmp_path / "state.json")
    monkeypatch.setattr(cli.config_mod, "load", lambda: Config())
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter(sessions)])

    assert cli.main(["stats", "--json", *flags]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["scope_days"] == scope
    assert data["total"]["sessions"] == count
    assert data["tools"][0]["sessions"] == count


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


def test_stats_all_adapters_failing_is_an_error(capsys, monkeypatch):
    monkeypatch.setattr(cli.config_mod, "load", lambda path=None: Config(idle_seconds=300))
    failing = FailingAdapter("broken", "BrokenTool", "data directory is unreadable")
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [failing])
    rc = cli.cmd_stats(_args(days=0))
    captured = capsys.readouterr()
    assert rc == 1
    assert "stats failed" in captured.err
    assert "data directory is unreadable" in captured.err
    assert "Total" not in captured.out


def test_stats_all_adapters_failing_keeps_json_output_clean(capsys, monkeypatch):
    monkeypatch.setattr(cli.config_mod, "load", lambda path=None: Config(idle_seconds=300))
    failing = FailingAdapter("broken", "BrokenTool", "data directory is unreadable")
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [failing])
    rc = cli.cmd_stats(_args(days=0, json=True))
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert "stats failed" in captured.err


def test_stats_partial_failure_keeps_successful_totals(capsys, monkeypatch):
    monkeypatch.setattr(cli.config_mod, "load", lambda path=None: Config(idle_seconds=300))
    failing = FailingAdapter("broken", "BrokenTool", "data directory is unreadable")
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter([]), failing])
    rc = cli.cmd_stats(_args(days=0, json=True))
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert rc == 0
    assert data["total"]["sessions"] == 0
    assert [t["tool"] for t in data["tools"]] == ["fake"]
    assert "stats failed" in captured.err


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


@pytest.mark.parametrize(
    ("tools", "expected"),
    [
        (["codex", "codex"], ["codex"]),
        (["cursor", "codex", "cursor", "aider", "codex"], ["cursor", "codex"]),
    ],
)
def test_repeated_tool_filters_keep_search_and_stats_unique(
    capsys, monkeypatch, tmp_path, tools, expected
):
    now = 1_700_000_000
    monkeypatch.setattr(cli.util, "now", lambda: now)
    monkeypatch.setattr(cli.config_mod, "load", lambda path=None: Config())
    monkeypatch.setattr(cli.util, "state_path", lambda: tmp_path / "state.json")
    created = []

    def adapter_class(name, available=True):
        class SyntheticAdapter(FakeAdapter):
            def __init__(self):
                created.append(name)
                self.name = self.label = name
                super().__init__([Session(name, f"{name}-1", "Deploy", now - 1000)])

            def available(self):
                return available

        return SyntheticAdapter

    monkeypatch.setattr(
        adapters,
        "_REGISTRY",
        {
            "codex": adapter_class("codex"),
            "cursor": adapter_class("cursor"),
            "aider": adapter_class("aider", available=False),
        },
    )
    flags = [arg for tool in tools for arg in ("--tool", tool)]
    assert cli.main(["search", "Deploy", "--json", *flags]) == 0
    hits = json.loads(capsys.readouterr().out)
    assert sorted((row["tool"], row["id"]) for row in hits) == sorted(
        (tool, f"{tool}-1") for tool in expected
    )

    assert cli.main(["stats", "--json", *flags]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [row["tool"] for row in data["tools"]] == expected
    assert data["total"]["sessions"] == len(expected)
    assert data["total"]["stale"] == len(expected)
    assert created == list(dict.fromkeys(tools)) * 2


def test_stats_successful_empty_history_is_not_an_error(capsys, monkeypatch):
    # A successful discovery that finds nothing must stay a normal empty result,
    # not the all-adapters-failed error.
    monkeypatch.setattr(cli.config_mod, "load", lambda path=None: Config(idle_seconds=300))
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter([])])
    rc = cli.cmd_stats(_args(days=0, json=True))
    captured = capsys.readouterr()
    data = json.loads(captured.out)
    assert rc == 0
    assert len(data["tools"]) == 1
    assert data["total"]["sessions"] == 0
    assert "stats failed" not in captured.err


def _stub_list(monkeypatch, plans, now):
    adapter = FakeAdapter([])
    engine = SimpleNamespace(plan=lambda: ([(adapter, p) for p in plans], None, None))
    monkeypatch.setattr(cli.config_mod, "load", lambda path=None: Config())
    monkeypatch.setattr(cli, "_build", lambda cfg: ([adapter], None, None, engine))
    monkeypatch.setattr(cli.util, "now", lambda: now)


@pytest.mark.parametrize("limit, shown", [(0, 0), (1, 2), (3, 3)])
def test_list_summary_counts_hidden_proposals_across_tools(capsys, monkeypatch, limit, shown):
    a, b = SimpleNamespace(label="A"), SimpleNamespace(label="B")
    plans = [
        (a, RenamePlan(Session("a", "1", "Hidden", 100), "rename", new_title="First")),
        (a, RenamePlan(Session("a", "2", "Active", 200), "skip", reason="active")),
        (b, RenamePlan(Session("b", "3", "Other", 150), "rename", new_title="Second")),
    ]
    engine = SimpleNamespace(plan=lambda: (plans, None, None))
    namer = SimpleNamespace(name="fake")
    monkeypatch.setattr(cli.config_mod, "load", lambda: Config(batch_size=1))
    monkeypatch.setattr(cli, "_build", lambda cfg: ([a, b], namer, None, engine))

    assert cli.cmd_list(_args(limit=limit)) == 0
    out = capsys.readouterr().out
    assert f"Showing {shown} of 3 sessions. Proposed renames: 2. Batch limit: 1." in out
    assert ("First" in out) == (limit >= 2)


def test_list_empty_summary_without_batch_limit(capsys, monkeypatch):
    engine = SimpleNamespace(plan=lambda: ([], None, None))
    namer = SimpleNamespace(name="fake")
    monkeypatch.setattr(cli.config_mod, "load", lambda: Config(batch_size=0))
    monkeypatch.setattr(cli, "_build", lambda cfg: ([FakeAdapter([])], namer, None, engine))

    assert cli.cmd_list(_args()) == 0
    assert "Showing 0 of 0 sessions. Proposed renames: 0. Batch limit: none." in capsys.readouterr().out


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


def test_search_content_reads_transcripts_only_for_title_misses(capsys, monkeypatch):
    class RecordingAdapter(FakeAdapter):
        def __init__(self, sessions, transcripts):
            super().__init__(sessions, transcripts)
            self.reads = []

        def read_transcript(self, s):
            self.reads.append(s.id)
            return super().read_transcript(s)

    now = time.time()
    sessions = [
        Session("fake", "s1", "Fix the deploy script", last_active=now - 100),
        Session("fake", "s2", "Add dark mode toggle", last_active=now - 200),
    ]
    transcripts = {
        "s1": [Message("user", "deploy notes for the title match")],
        "s2": [Message("user", "we should deploy postgres on friday")],
    }
    adapter = RecordingAdapter(sessions, transcripts)
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [adapter])
    monkeypatch.setattr(cli.config_mod, "load", lambda path=None: Config())

    rc = cli.cmd_search(_args(query="deploy", json=True))
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert adapter.reads == []
    assert [row["id"] for row in payload] == ["s1"]
    assert payload[0]["snippet"] is None

    rc = cli.cmd_search(_args(query="deploy", content=True, json=True))
    payload = {row["id"]: row for row in json.loads(capsys.readouterr().out)}
    assert rc == 0
    assert adapter.reads == ["s2"]
    assert payload["s1"]["snippet"] is None
    assert "deploy postgres" in payload["s2"]["snippet"]


class FailingAdapter:
    def __init__(self, name, label, message):
        self.name = name
        self.label = label
        self._message = message

    def discover(self, since):
        raise RuntimeError(self._message)


def test_search_all_adapters_failed(capsys, monkeypatch):
    adapters = [
        FailingAdapter("alpha", "Alpha", "db locked"),
        FailingAdapter("beta", "Beta", "permission denied"),
    ]
    monkeypatch.setattr(cli.config_mod, "load", lambda path=None: Config())
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: adapters)

    for argv in (["search", "deploy", "--json"], ["search", "deploy"]):
        rc = cli.main(argv)
        captured = capsys.readouterr()
        assert rc == 1
        assert captured.out == ""
        assert "alpha: search failed: db locked" in captured.err
        assert "beta: search failed: permission denied" in captured.err
        assert "session discovery failed for all tools (alpha, beta)" in captured.err
        assert "permissions" in captured.err


def test_search_json_empty_when_discovery_succeeds(capsys, monkeypatch):
    monkeypatch.setattr(cli.config_mod, "load", lambda path=None: Config())
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter([])])

    rc = cli.main(["search", "deploy", "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    assert json.loads(captured.out) == []
    assert captured.err == ""


def test_search_mixed_adapters_preserve_matches_and_empty_success(capsys, monkeypatch):
    now = time.time()
    failing = FailingAdapter("alpha", "Alpha", "db locked")
    healthy = FakeAdapter([Session("fake", "s1", "Deploy fix", last_active=now - 50)])
    monkeypatch.setattr(cli.config_mod, "load", lambda path=None: Config())
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [failing, healthy])

    rc = cli.main(["search", "deploy", "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "alpha: search failed: db locked" in captured.err
    data = json.loads(captured.out)
    assert [row["id"] for row in data] == ["s1"]

    rc = cli.main(["search", "no-such-title", "--json"])
    captured = capsys.readouterr()
    assert rc == 0
    assert "alpha: search failed: db locked" in captured.err
    assert json.loads(captured.out) == []


def test_negative_batch_limit_rejected_for_all_run_forms(capsys):
    parser = cli.build_parser()
    for argv in (
        ["once", "--limit", "-1"],
        ["run", "--once", "--limit", "-1"],
        ["run", "--limit", "-2"],
    ):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(argv)
        assert exc.value.code == 2
        assert "--limit must be 0 (unlimited) or a positive integer" in capsys.readouterr().err


def test_zero_and_positive_batch_limits_accepted_for_all_run_forms():
    parser = cli.build_parser()
    for argv, expected in (
        (["once", "--limit", "0"], 0),
        (["run", "--once", "--limit", "0"], 0),
        (["run", "--limit", "0"], 0),
        (["once", "--limit", "2"], 2),
        (["run", "--once", "--limit", "2"], 2),
        (["run", "--limit", "2"], 2),
    ):
        assert parser.parse_args(argv).limit == expected


def test_trunc_match_keeps_late_query_visible():
    assert cli.trunc_match("Deploy notes", "deploy", 50) == "Deploy notes"

    near_edge = "a" * 48 + "deploy"
    rendered_edge = cli.trunc_match(near_edge, "deploy", 50)
    assert "deploy" in rendered_edge
    assert len(rendered_edge) <= 50

    late = "x" * 55 + "deploy" + " tail"
    rendered_late = cli.trunc_match(late, "deploy", 50)
    assert "deploy" in rendered_late
    assert rendered_late.startswith("…")
    assert len(rendered_late) <= 50

    # 49-char trailing query fits in width 50 with only a leading ellipsis.
    trailing_49 = "a" * 49
    rendered_49 = cli.trunc_match("prefix " + trailing_49, trailing_49, 50)
    assert rendered_49 == "…" + trailing_49
    assert len(rendered_49) == 50

    # Expanding lowercase prefix (Turkish İ -> i + combining dot) must map back
    # to original-title offsets so the trailing match stays visible.
    dotted_prefix = "\u0130" * 50 + "deploy"
    rendered_unicode = cli.trunc_match(dotted_prefix, "deploy", 50)
    assert rendered_unicode.endswith("deploy")
    assert rendered_unicode.startswith("…")
    assert len(rendered_unicode) == 50

    # Contextual Greek final sigma lowercases differently over the whole string
    # ("ΟΣ".lower() == "ος") than per-character ("Ο".lower() + "Σ".lower() == "οσ").
    sigma_title = "x" * 55 + " \u039f\u03a3"
    rendered_sigma = cli.trunc_match(sigma_title, "\u039f\u03a3", 50)
    assert rendered_sigma.endswith(" \u039f\u03a3")
    assert rendered_sigma.startswith("…")
    assert len(rendered_sigma) == 50

    # Repeated match keeps the first occurrence visible cleanly.
    repeated = "deploy " + "x" * 60 + " deploy"
    rendered_repeated = cli.trunc_match(repeated, "deploy", 50)
    assert rendered_repeated.startswith("deploy ")
    assert rendered_repeated.endswith("…")
    assert len(rendered_repeated) == 50

    repeated_late = "a" * 55 + "deploy mid deploy"
    rendered_repeated_late = cli.trunc_match(repeated_late, "deploy", 50)
    assert "deploy" in rendered_repeated_late
    assert len(rendered_repeated_late) <= 50

    # 49-char query in the middle stays completely intact with a single ellipsis.
    mid_49 = "m" * 49
    rendered_mid_49 = cli.trunc_match("pre" + mid_49 + "post", mid_49, 50)
    assert rendered_mid_49 == "…" + mid_49
    assert len(rendered_mid_49) == 50

    # 50-char query at the start keeps the full match with no leading ellipsis.
    exact_50 = "q" * 50
    rendered_start_50 = cli.trunc_match(exact_50 + " tail", exact_50, 50)
    assert rendered_start_50 == exact_50
    assert not rendered_start_50.startswith("…")
    assert len(rendered_start_50) == 50

    # 50-char query in the middle keeps the full match with no ellipses.
    rendered_mid_50 = cli.trunc_match("pre " + exact_50 + " post", exact_50, 50)
    assert rendered_mid_50 == exact_50
    assert len(rendered_mid_50) == 50


def test_search_terminal_output_highlights_49_and_50_char_matches(capsys, monkeypatch):
    now = time.time()
    mid_49 = "m" * 49
    exact_50 = "q" * 50
    sessions = [
        Session("fake", "s1", "pre" + mid_49 + "post", last_active=now - 10),
        Session("fake", "s2", exact_50 + " trailing", last_active=now - 20),
    ]
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter(sessions)])
    monkeypatch.setattr(cli, "_tty", lambda: True)

    assert cli.cmd_search(_args(query=mid_49)) == 0
    out_49 = capsys.readouterr().out
    assert f"…\033[1;33m{mid_49}\033[0m" in out_49

    assert cli.cmd_search(_args(query=exact_50)) == 0
    out_50 = capsys.readouterr().out
    assert f"\033[1;33m{exact_50}\033[0m" in out_50
    assert f"…\033[1;33m{exact_50}" not in out_50


@pytest.mark.parametrize("command", [["list"], ["search", "deploy"], ["stats"]])
@pytest.mark.parametrize("verbose", [False, True])
def test_no_adapters_json_diagnostic(capsys, monkeypatch, tmp_path, command, verbose):
    monkeypatch.setattr(cli.config_mod, "load", lambda: Config(namer="heuristic"))
    monkeypatch.setattr(cli.util, "state_path", lambda: tmp_path / "state.json")

    def unavailable(cfg):
        cli.util.log("aider: no local data found, skipping", level="debug")
        return []

    monkeypatch.setattr(cli, "get_adapters", unavailable)
    try:
        flags = ["--verbose"] if verbose else []
        assert cli.main([*command, "--json", *flags]) == 1
        streams = capsys.readouterr()
        assert streams.out == ""
        assert streams.err.endswith(
            "No supported tools found (configured: claude-code, codex, cursor, "
            "antigravity, continue, zed, windsurf, aider).\n"
        )
        assert ("no local data found" in streams.err) is verbose
    finally:
        cli.util.set_verbose(False)


@pytest.mark.parametrize("command", [["list"], ["search", "deploy"], ["stats"]])
def test_no_adapters_text_diagnostic(capsys, monkeypatch, tmp_path, command):
    monkeypatch.setattr(cli.config_mod, "load", lambda: Config(namer="heuristic"))
    monkeypatch.setattr(cli.util, "state_path", lambda: tmp_path / "state.json")
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [])
    assert cli.main([*command, "--tool", "aider"]) == 1
    streams = capsys.readouterr()
    assert streams.err == ""
    assert streams.out == "No supported tools found (configured: aider).\n"


def test_empty_success_json_search_and_stats(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(cli.config_mod, "load", lambda: Config(namer="heuristic"))
    monkeypatch.setattr(cli.util, "state_path", lambda: tmp_path / "state.json")
    monkeypatch.setattr(cli, "get_adapters", lambda cfg: [FakeAdapter([])])
    assert cli.main(["search", "deploy", "--json"]) == 0
    streams = capsys.readouterr()
    assert json.loads(streams.out) == []
    assert streams.err == ""
    assert cli.main(["stats", "--json"]) == 0
    streams = capsys.readouterr()
    assert json.loads(streams.out)["total"] == {
        "sessions": 0, "untitled": 0, "stale": 0, "renamed": 0
    }
    assert streams.err == ""
