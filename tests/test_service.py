"""Exercise service managers with real local files and simulated platform commands."""

import os
import plistlib
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from rename import service


@pytest.fixture
def manager(tmp_path, monkeypatch):
    executable = str(tmp_path / "O'Brien & ‘a’‚b‛ $test %u" / "python.exe")
    system = SimpleNamespace(platform="linux", executable=executable)
    run = Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
    monkeypatch.setattr(service, "sys", system)
    monkeypatch.setattr(service.subprocess, "run", run)
    monkeypatch.setenv("OPENAI_API_KEY", "key<&>")
    return system, run


def test_launchd_roundtrip_and_exact_status(manager, monkeypatch, tmp_path):
    system, run = manager
    system.platform = "darwin"
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state & logs"))
    assert "not installed" in service.status_line()
    assert service.uninstall() == 0 and not run.called
    assert service.install() == 0
    plist = service._launch_agent_plist()
    if os.name != "nt":
        assert stat.S_IMODE(plist.stat().st_mode) == 0o600
    data = plistlib.loads(plist.read_bytes())
    assert data["ProgramArguments"] == [system.executable, "-m", "rename", "run"]
    assert data["EnvironmentVariables"]["OPENAI_API_KEY"] == "key<&>"
    assert data["StandardErrorPath"] == str(service.util.log_path())
    assert run.call_args.args[0] == ["launchctl", "load", "-w", str(plist)]
    run.return_value.stdout = f"1 0 {service.LABEL}-other\n- 0 {service.LABEL}"
    assert "not running" in service.status_line()
    run.return_value.stdout = f"123\t0\t{service.LABEL}"
    assert service.status_line() == "daemon: running (launchd)"
    assert service.uninstall() == 0 and not plist.exists()


def test_systemd_escaping_private_modes_and_order(manager, monkeypatch):
    system, run = manager
    unit = service._systemd_unit()
    assert "not installed" in service.status_line()
    assert service.uninstall() == 0 and not run.called
    monkeypatch.setenv("CODEX_HOME", 'a "quote" \\ %i $x\nExecStart=oops')
    unit.parent.mkdir(parents=True)
    unit.touch(mode=0o644)
    assert service.install() == 0
    if os.name != "nt":
        assert stat.S_IMODE(unit.stat().st_mode) == 0o600
    lines = unit.read_text("utf-8").splitlines()
    expected = system.executable.replace("\\", "\\\\").replace("%", "%%")
    assert f'ExecStart=":/usr/bin/env" "{expected}" "-m" "rename" "run"' in lines
    assert r'Environment="CODEX_HOME=a \"quote\" \\ %%i $x\x0aExecStart=oops"' in lines
    assert sum(line.startswith("ExecStart=") for line in lines) == 1
    assert [c.args[0][2:] for c in run.call_args_list] == [
        ["daemon-reload"], ["enable", "--now", "rename.service"],
    ]
    run.return_value = subprocess.CompletedProcess([], 3, "inactive\n", "")
    assert "inactive" in service.status_line()
    run.return_value = subprocess.CompletedProcess([], 0, "active\n", "")
    assert service.uninstall() == 0 and not unit.exists()
    assert run.call_args.args[0][-1] == "daemon-reload"


@pytest.mark.parametrize("control", ["\x01", "\t", "\n", "\x1f", "\x7f"])
def test_systemd_wraps_control_characters_in_executable(manager, control):
    system, _ = manager
    system.executable = f"/opt/a{control}b/python"
    assert service.install() == 0
    lines = service._systemd_unit().read_text("utf-8").splitlines()
    escaped = f"/opt/a\\x{ord(control):02x}b/python"
    assert f'ExecStart=":/usr/bin/env" "{escaped}" "-m" "rename" "run"' in lines


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_manager_failures(manager, platform, capsys):
    system, run = manager
    system.platform = platform
    path = {"linux": service._systemd_unit, "darwin": service._launch_agent_plist,
            "win32": service._windows_shortcut}[platform]()
    run.return_value = subprocess.CompletedProcess([], 1, "", "unavailable")
    assert service.install() == 1
    assert "unavailable" in capsys.readouterr().err
    if platform == "linux":
        assert run.call_count == 1  # failed reload must prevent enable
    path.touch()
    assert service.status_line() == "daemon: unknown"
    assert service.uninstall() == 1
    assert path.exists()
    run.side_effect = FileNotFoundError("missing manager")
    assert service.uninstall() == 1
    run.side_effect = subprocess.TimeoutExpired("manager", 30)
    assert service.status_line() == "daemon: unknown"
    assert run.call_args.kwargs["timeout"] == 30


def test_windows_shortcut_and_process_filter(manager, tmp_path, monkeypatch):
    system, run = manager
    system.platform = "win32"
    assert service._pythonw() == system.executable
    pyw = Path(system.executable).with_name("pythonw.exe")
    pyw.parent.mkdir()
    pyw.touch()
    assert service._pythonw() == str(pyw)
    assert service._startup_dir().is_relative_to(Path.home() / "AppData")
    monkeypatch.setenv("APPDATA", str(tmp_path / "O'Brien ‘a’‚b‛"))
    assert "not installed" in service.status_line()
    assert service.uninstall() == 0 and not run.called
    lnk = service._windows_shortcut()
    scripts = []
    count = "0"

    def powershell(argv, **kwargs):
        assert argv[0] == "powershell"
        script = argv[-1]
        scripts.append(script)
        env = kwargs["env"]
        assert "Brien" not in script and "‘a’‚b‛" not in script
        if "CreateShortcut" in script:
            assert "CreateShortcut($env:RENAME_LNK)" in script
            assert "$env:RENAME_PYW" in script and env["RENAME_PYW"] == str(pyw)
            assert "$env:RENAME_HOME" in script and env["RENAME_HOME"] == str(Path.home())
            assert "'-m rename run'" in script
            temp = Path(env["RENAME_LNK"])
            assert temp.parent.parent == lnk.parent
            temp.write_bytes(b"shortcut")
        if "Start-Process" in script:
            assert "$env:RENAME_LNK" in script and env["RENAME_LNK"] == str(lnk)
        return subprocess.CompletedProcess(argv, 0, count, "")

    run.side_effect = powershell
    assert service.install() == 0
    assert list(lnk.parent.iterdir()) == [lnk]
    assert lnk.read_bytes() == b"shortcut"
    assert "Start-Process" in scripts[-1]
    assert "starts at sign-in" in service.status_line()
    count = "2"
    assert service.install() == 0
    assert sum("Start-Process" in script for script in scripts) == 1
    assert "running" in service.status_line()
    count = "garbage"
    assert service.status_line() == "daemon: unknown"
    assert service.uninstall() == 0 and not lnk.exists()
    assert "SessionId" in scripts[-1] and "Stop-Process" in scripts[-1]
    assert "-ErrorAction SilentlyContinue" in scripts[-1]
    assert "-match" in scripts[-1] and "-like" not in scripts[-1]


def test_linked_unit(manager, tmp_path, make_symlink):
    system, run = manager
    unit = service._systemd_unit()
    unit.parent.mkdir(parents=True)
    make_symlink(unit, tmp_path / "missing")
    assert service.install() == 1
    assert unit.is_symlink() and not unit.exists()
    run.assert_not_called()


def test_unsupported_system(manager):
    system, run = manager
    system.platform = "other"
    assert service.install() == 1
    assert service.uninstall() == 0
    assert "manual" in service.status_line()
    run.assert_not_called()


@pytest.mark.skipif(
    not sys.platform.startswith("linux") or not shutil.which("systemd-analyze"),
    reason="requires Linux systemd-analyze",
)
@pytest.mark.parametrize("folder", [
    "space $test %u", "O'Brien", 'double"quote', r"back\slash", "line\nbreak", "del\x7f",
])
def test_real_systemd_verify(tmp_path, monkeypatch, folder):
    exe = tmp_path / folder / "python"
    exe.parent.mkdir()
    exe.touch(mode=0o700)
    monkeypatch.setattr(service, "sys", SimpleNamespace(platform="linux", executable=str(exe)))
    monkeypatch.setattr(service, "_run", Mock(return_value=subprocess.CompletedProcess([], 0)))
    runtime = tmp_path / "runtime"
    runtime.mkdir(mode=0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(runtime))
    assert service.install() == 0
    unit = service._systemd_unit()
    result = subprocess.run(
        ["systemd-analyze", "--user", "verify", str(unit)], capture_output=True,
        text=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert service._unit_quote(str(exe)) in unit.read_text("utf-8") or (
        service._unit_quote(":" + str(exe)) in unit.read_text("utf-8")
    )


@pytest.mark.parametrize("loaded", [True, False])
def test_launchd_unload_failure_checks_for_paused_agent(manager, loaded):
    system, run = manager
    system.platform = "darwin"
    plist = service._launch_agent_plist()
    plist.parent.mkdir(parents=True)
    plist.touch()
    listing = f"- 0 {service.LABEL}" + ("" if loaded else "-other")
    run.side_effect = [
        subprocess.CompletedProcess([], 1, "", "unload failed"),
        subprocess.CompletedProcess([], 0, listing, ""),
    ]
    assert service.uninstall() == int(loaded)
    assert plist.exists() == loaded
    assert run.call_args.args[0] == ["launchctl", "list"]


@pytest.mark.parametrize("code,status,enabled,remove", [
    (4, "unknown", "disabled", True),
    (3, "inactive", "disabled", True),
    (0, "active", "disabled", False),
    (3, "inactive", "enabled", False),
])
def test_systemd_disable_failure_checks_partial_install(manager, code, status, enabled, remove):
    _, run = manager
    unit = service._systemd_unit()
    unit.parent.mkdir(parents=True)
    unit.touch()
    run.side_effect = [
        subprocess.CompletedProcess([], 1, "", "disable failed"),
        subprocess.CompletedProcess([], code, status, ""),
        subprocess.CompletedProcess([], int(enabled == "disabled"), enabled, ""),
        subprocess.CompletedProcess([], 0, "", ""),
    ]
    assert service.uninstall() == int(not remove)
    assert unit.exists() != remove
    if remove:
        assert run.call_args.args[0][-1] == "daemon-reload"


def test_windows_uninstall_retains_shortcut_if_daemon_cannot_stop(manager):
    system, run = manager
    system.platform = "win32"
    shortcut = service._windows_shortcut()
    shortcut.parent.mkdir(parents=True)
    shortcut.touch()
    run.return_value = subprocess.CompletedProcess([], 1, "", "Access denied")
    assert service.uninstall() == 1
    assert shortcut.exists()
    script = run.call_args.args[0][-1]
    assert "Stop-Process -Id" in script
    assert "-Force -ErrorAction SilentlyContinue" not in script
    assert "throw" in script


@pytest.mark.parametrize("platform", ["linux", "darwin", "win32"])
def test_linked_service_is_never_passed_to_manager(platform, manager, tmp_path, make_symlink):
    system, run = manager
    system.platform = platform
    path = {"linux": service._systemd_unit, "darwin": service._launch_agent_plist,
            "win32": service._windows_shortcut}[platform]()
    target = tmp_path / "unrelated"
    target.touch()
    path.parent.mkdir(parents=True)
    make_symlink(path, target)
    assert service.uninstall() == 1
    assert path.is_symlink() and target.exists()
    run.assert_not_called()


def test_launchd_refuses_redirected_log(manager, tmp_path, make_symlink):
    system, run = manager
    system.platform = "darwin"
    log = service.util.log_path()
    log.parent.mkdir(parents=True)
    make_symlink(log, tmp_path / "unrelated")
    assert service.install() == 1
    run.assert_not_called()
    assert log.is_symlink() and not service._launch_agent_plist().exists()
