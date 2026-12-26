"""Historical one-shot flags: parser and dispatch without real sessions."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from rename import cli
from rename.config import Config


@pytest.fixture
def stub_run(monkeypatch):
    cfg = Config(namer="heuristic")
    engine = Mock(last_pass_failed=False)
    engine.tick.return_value = (0, 0)
    setup = Mock()
    load = Mock(return_value=cfg)
    build = Mock(return_value=([object()], SimpleNamespace(name="heuristic"), None, engine))
    monkeypatch.setattr(cli.config_mod, "ensure_default", setup)
    monkeypatch.setattr(cli.config_mod, "load", load)
    monkeypatch.setattr(cli, "_build", build)
    return SimpleNamespace(cfg=cfg, engine=engine, setup=setup, load=load, build=build)


@pytest.mark.parametrize("flags", [
    ["--historical"],
    ["--all"],
    ["--historical", "--all"],
])
def test_daemon_rejects_one_shot_flags(flags, stub_run, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["run", *flags, "--dry-run"])
    assert exc.value.code == 2
    assert f"rename once {' '.join(flags)}" in capsys.readouterr().err
    stub_run.setup.assert_not_called()
    stub_run.load.assert_not_called()
    stub_run.build.assert_not_called()
    stub_run.engine.run_forever.assert_not_called()
    stub_run.engine.tick.assert_not_called()


def test_daemon_keeps_ordinary_defaults(stub_run):
    assert cli.main(["run", "--dry-run"]) == 0
    assert stub_run.cfg.idle_seconds == 300
    assert stub_run.cfg.max_age_days == 7
    assert stub_run.cfg.batch_size == 25
    stub_run.engine.run_forever.assert_called_once_with()
    stub_run.engine.tick.assert_not_called()


@pytest.mark.parametrize("command", [["once"], ["run", "--once"]])
@pytest.mark.parametrize("flags,idle", [
    ([], 300),
    (["--idle", "90"], 90),
    (["--all"], 0),
])
def test_one_shot_historical_preserves_idle_choice(command, flags, idle, stub_run):
    argv = [*command, "--historical", "--dry-run", "--max-age-days", "2", "--limit", "1", *flags]
    assert cli.main(argv) == 0
    assert stub_run.cfg.dry_run is True
    assert stub_run.cfg.idle_seconds == idle
    stub_run.engine.tick.assert_called_once_with(
        limit=0, progress=True, session_filter=None, include_historical=True
    )
    stub_run.engine.run_forever.assert_not_called()


@pytest.mark.parametrize("command", ["once", "run"])
def test_historical_help_describes_idle_threshold(command, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main([command, "--help"])
    assert exc.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "keeps the idle threshold" in help_text
    assert "implies --all" not in help_text
