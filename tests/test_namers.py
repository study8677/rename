import http.client
import io
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import Mock

import pytest

import rename.namers.cli_namer as cli_namer
from rename.config import Config
from rename.namers import ApiNamer, get_namer


def _which(*available):
    avail = set(available)
    return lambda name: f"/usr/bin/{name}" if name in avail else None


def test_auto_prefers_claude(monkeypatch):
    monkeypatch.setattr(cli_namer.shutil, "which", _which("claude", "codex"))
    assert get_namer(Config(namer="auto")).name == "claude"


def test_auto_falls_back_to_codex(monkeypatch):
    monkeypatch.setattr(cli_namer.shutil, "which", _which("codex"))
    assert get_namer(Config(namer="auto")).name == "codex"


def test_auto_falls_back_to_heuristic_without_clis(monkeypatch):
    monkeypatch.setattr(cli_namer.shutil, "which", _which())  # nothing installed
    assert get_namer(Config(namer="auto")).name == "heuristic"


def test_explicit_heuristic_ignores_clis(monkeypatch):
    monkeypatch.setattr(cli_namer.shutil, "which", _which("claude"))
    assert get_namer(Config(namer="heuristic")).name == "heuristic"


from rename.models import Message  # noqa: E402

_MSGS = [Message("user", "add CSV export to the reports page and fix pagination")]


class _Proc:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_claude_uses_fast_model_and_clean_output(monkeypatch):
    seen = {}
    monkeypatch.setattr(cli_namer.shutil, "which", _which("claude"))

    def fake_run(argv, **kw):
        seen["argv"] = argv
        seen["env"] = kw.get("env")
        seen["cwd"] = kw.get("cwd")
        # claude -p prints just the answer text
        return _Proc(stdout="Add CSV export and fix pagination\n")

    monkeypatch.setattr(cli_namer.subprocess, "run", fake_run)
    title = cli_namer.CliNamer("claude", {}).generate(_MSGS)
    assert title == "Add CSV export and fix pagination"
    assert seen["argv"][0] == "/usr/bin/claude"
    assert "--model" in seen["argv"] and "haiku" in seen["argv"]
    assert "--no-session-persistence" in seen["argv"]
    assert "--bare" in seen["argv"]
    assert seen["env"]["CLAUDE_CODE_SKIP_PROMPT_HISTORY"] == "1"
    assert seen["cwd"] and seen["cwd"].endswith("namer-scratch")


def test_claude_retries_without_ephemeral_flags_on_unknown_option(monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        if "--no-session-persistence" in argv or "--bare" in argv:
            return _Proc(returncode=1, stderr="error: unknown option '--no-session-persistence'")
        return _Proc(stdout="Billing export\n")

    monkeypatch.setattr(cli_namer.subprocess, "run", fake_run)
    title = cli_namer.CliNamer("claude", {}).generate(_MSGS)
    assert title == "Billing export"
    assert len(calls) == 2
    assert "--no-session-persistence" not in calls[1]
    assert "--bare" not in calls[1]
    assert "-p" in calls[1]


def test_claude_respects_model_override(monkeypatch):
    seen = {}
    monkeypatch.setattr(
        cli_namer.subprocess, "run",
        lambda argv, **kw: seen.update(argv=argv) or _Proc(stdout="t\n"),
    )
    cli_namer.CliNamer("claude", {"model": "sonnet"}).generate(_MSGS)
    assert "sonnet" in seen["argv"] and "haiku" not in seen["argv"]


def test_codex_uses_output_last_message_and_default_model(monkeypatch):
    """codex must read its title from --output-last-message, not stdout, and
    default to the working fast Codex model."""
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        seen["cwd"] = kw.get("cwd")
        # codex streams a noisy transcript to stdout (must be ignored)…
        out_path = argv[argv.index("--output-last-message") + 1]
        # …and writes ONLY the final message to the file:
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write("CSV Export and Pagination Fix\n")
        return _Proc(stdout="[ts] codex\n[ts] tokens used: 2347\n")

    monkeypatch.setattr(cli_namer.subprocess, "run", fake_run)
    title = cli_namer.CliNamer("codex", {}).generate(_MSGS)
    assert title == "CSV Export and Pagination Fix"  # NOT "tokens used: 2347"
    assert "--output-last-message" in seen["argv"]
    assert "-m" in seen["argv"] and "gpt-5.3-codex-spark" in seen["argv"]
    assert "--ephemeral" in seen["argv"]
    assert "--skip-git-repo-check" in seen["argv"]
    assert seen["cwd"] and seen["cwd"].endswith("namer-scratch")


def test_codex_retries_without_ephemeral_flag_on_unknown_option(monkeypatch):
    calls = []

    def fake_run(argv, **kw):
        calls.append(list(argv))
        out_path = argv[argv.index("--output-last-message") + 1]
        if "--ephemeral" in argv:
            return _Proc(returncode=1, stderr="error: unexpected argument '--ephemeral'")
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write("Ok title\n")
        return _Proc()

    monkeypatch.setattr(cli_namer.subprocess, "run", fake_run)
    title = cli_namer.CliNamer("codex", {}).generate(_MSGS)
    assert title == "Ok title"
    assert len(calls) == 2
    assert "--ephemeral" not in calls[1]
    assert "--output-last-message" in calls[1]


def test_codex_respects_model_override(monkeypatch):
    seen = {}

    def fake_run(argv, **kw):
        seen["argv"] = argv
        out_path = argv[argv.index("--output-last-message") + 1]
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write("Custom model title\n")
        return _Proc()

    monkeypatch.setattr(cli_namer.subprocess, "run", fake_run)
    title = cli_namer.CliNamer("codex", {"model": "custom-codex"}).generate(_MSGS)
    assert title == "Custom model title"
    assert "custom-codex" in seen["argv"]
    assert "gpt-5.3-codex-spark" not in seen["argv"]


def test_codex_failure_returns_none(monkeypatch):
    monkeypatch.setattr(
        cli_namer.subprocess, "run",
        lambda argv, **kw: _Proc(returncode=1, stderr="Unsupported model"),
    )
    assert cli_namer.CliNamer("codex", {"model": "bad"}).generate(_MSGS) is None


# -- bring-your-own API key (anthropic / openai) ------------------------------ #


def test_api_namer_uses_config_key(monkeypatch):
    """A key in the [anthropic] table is enough — no env var needed."""
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    cfg = Config(namer="anthropic", raw={"anthropic": {"api_key": "sk-ant-test"}})
    namer = get_namer(cfg)
    assert isinstance(namer, ApiNamer)
    assert namer.name == "anthropic"
    assert namer.available()


def test_api_namer_reads_env_when_no_config_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-env")
    namer = get_namer(Config(namer="openai"))
    assert isinstance(namer, ApiNamer)
    assert namer.name == "openai"
    assert namer.available()


def test_api_namer_without_key_falls_back_to_heuristic(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert get_namer(Config(namer="anthropic")).name == "heuristic"


def test_api_namer_config_model_override(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    cfg = Config(namer="openai", raw={"openai": {"api_key": "sk-x", "model": "gpt-4o"}})
    namer = get_namer(cfg)
    assert isinstance(namer, ApiNamer)
    assert namer.model == "gpt-4o"


@pytest.mark.parametrize(("name", "path", "response", "header", "expected"), [
    ("openai", "chat/completions", {"choices": [{"message": {"content": "  Export "}}]},
     "Authorization", "Bearer test"),
    ("anthropic", "messages", {"content": [{"text": "Export"}]}, "X-api-key", "test"),
])
def test_provider_request(name, path, response, header, expected, monkeypatch):
    body = io.BytesIO(json.dumps(response).encode())
    send = Mock(return_value=body)
    monkeypatch.setattr(urllib.request, "urlopen", send)
    namer = ApiNamer(name, {"api_key": " test ", "model": 12})
    assert namer.generate(_MSGS) == "Export"
    assert body.closed and send.call_count == 1
    req = send.call_args.args[0]
    assert req.full_url == f"https://api.{name}.com/v1/{path}"
    assert req.get_method() == "POST"
    assert req.unredirected_hdrs[header] == expected
    assert send.call_args.kwargs["timeout"] == 30
    payload = json.loads(req.data)
    assert isinstance(payload["model"], str)
    assert "pagination" in payload["messages"][-1]["content"]


@pytest.mark.parametrize("payload", [
    b"not json", b"\xff", b"null", b"[]", b"{}", b'{"choices":[]}',
    b'{"choices":[null]}', b'{"choices":[{"message":{"content":[]}}]}',
    b'{"choices":[{"message":{"content":"   "}}]}',
    b'{"content":{}}', b'{"content":[{"text":42}]}',
])
def test_api_unusable_responses(monkeypatch, payload):
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: io.BytesIO(payload))
    for name in ("openai", "anthropic"):
        assert ApiNamer(name, {"api_key": "key"}).generate(_MSGS) is None


def test_api_failures_close_response_and_do_not_print_payload(monkeypatch, capsys):
    body = io.BytesIO(b"private provider data")
    errors = [
        urllib.error.HTTPError("url", 429, "slow down", {}, body),
        urllib.error.URLError("offline"), TimeoutError(), ConnectionResetError(),
        http.client.IncompleteRead(b""),
    ]
    send = Mock(side_effect=errors)
    monkeypatch.setattr(urllib.request, "urlopen", send)
    cli_namer.util.set_verbose(True)
    for _ in errors:
        assert ApiNamer("openai", {"api_key": "key"}).generate(_MSGS) is None
    assert body.closed
    captured = capsys.readouterr()
    assert "429" in captured.err and "private" not in captured.err and captured.out == ""


def test_api_no_bad_keys_empty_prompts_or_unexpected_urls(monkeypatch):
    send = Mock(return_value=io.BytesIO(b'{"ok":true}'))
    monkeypatch.setattr(urllib.request, "urlopen", send)
    for bad in (" ", "key\nheader", ["key"], 123):
        assert ApiNamer("openai", {"api_key": bad}).generate(_MSGS) is None
    namer = ApiNamer("openai", {"api_key": "key"})
    assert namer.generate([]) is None
    for bad in ("http://api.openai.com", "https://[", "https://example.org", "file:///a"):
        assert namer._post(bad, {}, {}) is None
    send.assert_not_called()
    assert namer._post(" https://API.OPENAI.COM/v1/chat/completions/ ", {}, {}) == {"ok": True}


@pytest.mark.parametrize("name", ["codex", "claude"])
def test_cli_namer_errors_and_temp_cleanup(name, monkeypatch, capsys):
    outputs = []
    failures = iter([FileNotFoundError(), subprocess.TimeoutExpired("private prompt", 90),
                     ValueError("bad argv"), _Proc(2, stderr="denied"), _Proc(stdout=" \n")])

    def run(argv, **kwargs):
        if name == "codex":
            outputs.append(Path(argv[argv.index("--output-last-message") + 1]))
        assert kwargs["encoding"] == "utf-8" and kwargs["errors"] == "replace"
        assert kwargs["env"]["EXAMPLE"] == "kept"
        assert kwargs["timeout"] == 90 and kwargs["stdin"] is None
        assert "CSV export" in kwargs["input"]
        result = next(failures)
        if isinstance(result, Exception):
            raise result
        if outputs and not result.returncode:
            outputs[-1].unlink()
        return result

    monkeypatch.setenv("EXAMPLE", "kept")
    monkeypatch.setattr(subprocess, "run", run)
    cli_namer.util.set_verbose(True)
    namer = cli_namer.CliNamer(name, {"reasoning_effort": "low", "model": {}})
    for _ in range(5):
        assert namer.generate(_MSGS) is None
    assert namer.generate([]) is None
    assert all(not path.exists() for path in outputs)
    assert "private prompt" not in capsys.readouterr().err
    monkeypatch.setattr(cli_namer, "_scratch_cwd", Mock(side_effect=PermissionError()))
    assert namer.generate(_MSGS) is None


def test_cli_decodes_invalid_bytes_and_environment_is_local(monkeypatch):
    monkeypatch.delenv("LOCAL_ONLY", raising=False)
    proc = cli_namer._run(
        [sys.executable, "-c", "import sys;sys.stdout.buffer.write(b'abc\\xff')"],
        env={"LOCAL_ONLY": "yes"},
    )
    assert proc.stdout == "abc\ufffd"
    assert "LOCAL_ONLY" not in os.environ


def test_explicit_namer_selection(monkeypatch):
    monkeypatch.setattr(cli_namer.shutil, "which", _which("codex"))
    assert get_namer(Config(namer=" codex ")).name == "codex"
    assert get_namer(Config(namer="claude")).name == "heuristic"
    assert get_namer(Config(namer="other")).name == "heuristic"


@pytest.mark.parametrize("name", ["claude", "codex"])
def test_namer_pipes_transcript_even_when_retrying(name, monkeypatch):
    marker = 'private project "quoted" & 进度'
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert marker not in " ".join(argv)
        assert marker in kwargs["input"]
        assert kwargs.get("stdin") is None
        assert argv[-1] == ("-p" if name == "claude" else "-")
        if len(calls) == 1:
            return _Proc(1, stderr="unknown option")
        if name == "codex":
            Path(argv[argv.index("--output-last-message") + 1]).write_text("Title")
        return _Proc(stdout="Title")

    monkeypatch.setattr(subprocess, "run", run)
    assert cli_namer.CliNamer(name).generate([Message("user", marker)]) == "Title"
    assert len(calls) == 2


def test_codex_does_not_read_substituted_output(monkeypatch, tmp_path, make_symlink):
    target = tmp_path / "other"
    target.write_text("unrelated")

    def run(argv, **kwargs):
        output = Path(argv[argv.index("--output-last-message") + 1])
        output.unlink()
        make_symlink(output, target)
        return _Proc()

    monkeypatch.setattr(subprocess, "run", run)
    assert cli_namer.CliNamer("codex").generate(_MSGS) is None
    assert target.read_bytes() == b"unrelated"


def test_unicode_prompt_reaches_real_child_only_through_stdin():
    prompt = '修复导出 "reports" & charts'
    proc = cli_namer._run(
        [sys.executable, "-c",
         "import sys; assert len(sys.argv) == 1; sys.stdout.buffer.write(sys.stdin.buffer.read())"],
        prompt=prompt,
    )
    assert proc.returncode == 0 and proc.stdout == prompt
