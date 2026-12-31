"""Install rename as a background service.

launchd on macOS, systemd on Linux, a login Startup shortcut on Windows.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
import tempfile
from pathlib import Path

from . import util

LABEL = "com.github.rename"
_PASS_ENV = (
    "XDG_CONFIG_HOME",
    "XDG_STATE_HOME",
    "CODEX_HOME",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
)


def _program_args() -> list[str]:
    # `-m rename` is robust regardless of where the console script landed.
    return [sys.executable, "-m", "rename", "run"]


def _launch_agent_plist() -> Path:
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _systemd_unit() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / "rename.service"


def _installed(path: Path) -> bool:
    """Never ask a service manager to unload an unrelated linked definition."""
    try:
        util.regular_info(path)
    except FileNotFoundError:
        return False
    return True


def _passthrough_env() -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")}
    for key in _PASS_ENV:
        if os.environ.get(key):
            env[key] = os.environ[key]
    return env


def _run(argv: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv, capture_output=True, text=True, errors="replace", timeout=30, env=env,
    )


def _check(result: subprocess.CompletedProcess[str], action: str) -> None:
    if result.returncode:
        detail = (result.stderr or "").strip() or result.returncode
        raise OSError(f"{action} failed: {detail}")


def _manage(installing: bool) -> int:
    try:
        if sys.platform == "darwin":
            return _install_launchd() if installing else _uninstall_launchd()
        if sys.platform.startswith("linux"):
            return _install_systemd() if installing else _uninstall_systemd()
        if sys.platform == "win32":
            return _install_windows() if installing else _uninstall_windows()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        util.log(f"service management failed: {exc}", level="error")
        return 1
    if installing:
        util.log(f"auto-install unsupported on {sys.platform}, run `rename run`.", level="warn")
        return 1
    util.log(f"nothing to uninstall on {sys.platform}")
    return 0


def install() -> int:
    return _manage(True)


def uninstall() -> int:
    return _manage(False)


# -- macOS / launchd -------------------------------------------------------- #
def _install_launchd() -> int:
    plist = _launch_agent_plist()
    plist.parent.mkdir(parents=True, exist_ok=True)
    log = util.log_path()
    log.parent.mkdir(parents=True, exist_ok=True)
    # launchd opens these paths on our behalf. Validate existing logs and
    # create new ones privately before publishing a launch agent.
    util.atomic_write(log, b"", create_only=True)
    if util.regular_info(log).st_nlink > 1:
        raise OSError(f"refusing linked log: {log}")
    spec = {
        "Label": LABEL,
        "ProgramArguments": _program_args(),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
        "EnvironmentVariables": _passthrough_env(),
    }
    util.atomic_write(plist, plistlib.dumps(spec), private=True)
    # Unload is best-effort on first installation.
    _run(["launchctl", "unload", str(plist)])
    _check(_run(["launchctl", "load", "-w", str(plist)]), "launchctl load")
    util.log(f"installed launchd agent → {plist}")
    util.log(f"logs → {log}")
    return 0


def _uninstall_launchd() -> int:
    plist = _launch_agent_plist()
    if not _installed(plist):
        util.log("no launchd agent installed")
        return 0
    result = _run(["launchctl", "unload", "-w", str(plist)])
    if result.returncode:
        # The GUI may already have unloaded it. Confirm absence before removal.
        jobs = _run(["launchctl", "list"])
        _check(jobs, "launchctl list")
        if any(line.split()[-1:] == [LABEL] for line in jobs.stdout.splitlines()):
            _check(result, "launchctl unload")
    plist.unlink()
    util.log(f"removed {plist}")
    return 0


# -- Linux / systemd -------------------------------------------------------- #
def _unit_quote(value: str) -> str:
    """One systemd word with C escapes and literal percent specifiers."""
    escapes = {'"': r'\"', '\\': r'\\', '%': '%%'}
    return '"' + "".join(
        f"\\x{ord(c):02x}" if ord(c) < 32 or ord(c) == 127 else escapes.get(c, c)
        for c in value
    ) + '"'


def _install_systemd() -> int:
    unit = _systemd_unit()
    unit.parent.mkdir(parents=True, exist_ok=True)
    # The ':' executable prefix disables systemd's $VARIABLE expansion.
    exe, *args = _program_args()
    # Even escaped quotes, backslashes and ASCII controls are invalid in argv[0].
    if any(c in "'\"\\" or ord(c) < 32 or ord(c) == 127 for c in exe):
        args.insert(0, exe)
        exe = "/usr/bin/env"
    exec_start = " ".join(_unit_quote(arg) for arg in [":" + exe, *args])
    env_lines = "\n".join(
        "Environment=" + _unit_quote(f"{k}={v}") for k, v in _passthrough_env().items()
    )
    spec = f"""[Unit]
Description=rename — auto-rename idle AI coding sessions
After=default.target

[Service]
Type=simple
ExecStart={exec_start}
{env_lines}
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
"""
    util.atomic_write(unit, spec.encode("utf-8"), private=True)
    _check(_run(["systemctl", "--user", "daemon-reload"]), "systemctl daemon-reload")
    _check(_run(["systemctl", "--user", "enable", "--now", "rename.service"]),
           "systemctl enable")
    util.log(f"installed systemd user service → {unit}")
    return 0


def _uninstall_systemd() -> int:
    unit = _systemd_unit()
    if not _installed(unit):
        util.log("no systemd user service installed")
        return 0
    ctl = ["systemctl", "--user"]
    result = _run([*ctl, "disable", "--now", unit.name])
    if result.returncode:
        # An interrupted install can leave a disabled unit unknown to the manager.
        active = _run([*ctl, "is-active", unit.name])
        enabled = _run([*ctl, "is-enabled", unit.name])
        if not (active.returncode in (3, 4) and active.stdout.strip() in ("inactive", "unknown")
                and enabled.stdout.strip() in ("disabled", "not-found")):
            _check(result, "systemctl disable")
    unit.unlink()
    _check(_run(["systemctl", "--user", "daemon-reload"]), "systemctl daemon-reload")
    util.log("removed systemd user service")
    return 0


# -- Windows / Startup shortcut --------------------------------------------- #
def _startup_dir() -> Path:
    appdata = os.environ.get("APPDATA")
    base = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    return base / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def _windows_shortcut() -> Path:
    return _startup_dir() / "rename.lnk"


def _pythonw() -> str:
    # pythonw.exe runs the daemon with no console window; fall back to python.exe.
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    return str(pyw if pyw.exists() else exe)


def _ps(script: str, **paths: str) -> subprocess.CompletedProcess[str]:
    result = _run([
        "powershell", "-NoProfile", "-NonInteractive", "-Command",
        "$ErrorActionPreference = 'Stop'; " + script,
    ], env={**os.environ, **paths})
    _check(result, "PowerShell")
    return result


def _install_windows() -> int:
    # Windows has no launchd/systemd, so we register a per-user login Startup
    # shortcut (the documented, dependency-free equivalent) and start the
    # daemon immediately — launchd's RunAtLoad / systemd's `--now`.
    startup = _startup_dir()
    startup.mkdir(parents=True, exist_ok=True)
    lnk = _windows_shortcut()
    pyw = _pythonw()
    log = util.log_path()
    log.parent.mkdir(parents=True, exist_ok=True)

    # Keep all path data (including PowerShell's Unicode quotes) out of script text.
    with tempfile.TemporaryDirectory(dir=startup) as folder:
        temp = Path(folder) / lnk.name
        _ps(
            "$ws = New-Object -ComObject WScript.Shell; "
            "$s = $ws.CreateShortcut($env:RENAME_LNK); "
            "$s.TargetPath = $env:RENAME_PYW; "
            "$s.Arguments = '-m rename run'; "
            "$s.WorkingDirectory = $env:RENAME_HOME; "
            "$s.WindowStyle = 7; "
            "$s.Description = 'rename - auto-rename idle AI coding sessions'; "
            "$s.Save()",
            RENAME_LNK=str(temp), RENAME_PYW=pyw, RENAME_HOME=str(Path.home()),
        )
        util.atomic_write(lnk, temp.read_bytes())
    # Let Windows launch the same shortcut it will use at sign-in.
    if not _running_daemon_count():
        _ps("Start-Process -FilePath $env:RENAME_LNK", RENAME_LNK=str(lnk))

    util.log(f"installed Startup shortcut → {lnk}")
    util.log("rename will start automatically when you sign in.")
    util.log(f"logs → {log}")
    return 0


# Match only our exact daemon invocation in this login session. In particular
# an unrelated Python process with the command in an argument must survive.
_DAEMONS = (
    "Get-CimInstance Win32_Process -Filter "
    "\"Name='pythonw.exe' or Name='python.exe'\" | "
    "Where-Object { $_.SessionId -eq (Get-Process -Id $PID).SessionId "
    r"""-and $_.CommandLine -match '^(?:"[^"]+"|\S+)\s+-m\s+rename\s+run\s*$' }"""
)


def _running_daemon_count() -> int:
    res = _ps(f"@({_DAEMONS}).Count")
    return int(res.stdout.strip())


def _uninstall_windows() -> int:
    lnk = _windows_shortcut()
    if not _installed(lnk):
        util.log("no Startup shortcut installed")
        return 0
    # A daemon can exit between enumeration and stop. Only suppress that
    # case. Leave the shortcut in place so an actual failure can be retried.
    _ps(_DAEMONS + " | ForEach-Object { "
        "$daemonId = $_.ProcessId; "
        "try { Stop-Process -Id $daemonId -Force -ErrorAction Stop } "
        "catch { if (Get-Process -Id $daemonId -ErrorAction SilentlyContinue) { throw } } }")
    lnk.unlink()
    util.log("removed Startup shortcut")
    return 0


def status_line() -> str:
    try:
        return _status_line()
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        util.log(f"cannot query service status: {exc}", level="warn")
        return "daemon: unknown"


def _status_line() -> str:
    if sys.platform == "darwin":
        if not _installed(_launch_agent_plist()):
            return "daemon: not installed (launchd)"
        res = _run(["launchctl", "list"])
        _check(res, "launchctl list")
        running = any(
            len(cols := line.split()) == 3 and cols[2] == LABEL and cols[0].isdigit()
            for line in res.stdout.splitlines()
        )
        return f"daemon: {'running' if running else 'installed (not running)'} (launchd)"
    if sys.platform.startswith("linux"):
        if not _installed(_systemd_unit()):
            return "daemon: not installed (systemd)"
        res = _run(["systemctl", "--user", "is-active", "rename.service"])
        if res.returncode not in (0, 3, 4):
            _check(res, "systemctl is-active")
        return f"daemon: {res.stdout.strip() or 'unknown'} (systemd)"
    if sys.platform == "win32":
        if not _installed(_windows_shortcut()):
            return "daemon: not installed (Windows Startup)"
        state = (
            "running" if _running_daemon_count() > 0 else "installed (starts at sign-in)"
        )
        return f"daemon: {state} (Windows Startup)"
    return "daemon: manual (auto-install unsupported on this platform)"
