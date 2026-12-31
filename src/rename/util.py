"""Small, dependency-free helpers: paths, time, logging, text hygiene."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

from .models import Message

APP = "rename"
_LEGACY_APP = "retitle"


# --------------------------------------------------------------------------- #
# Paths (XDG with sensible fallbacks; works on macOS, Linux and Windows —
# on Windows ~/.config and ~/.local/state resolve under %USERPROFILE%, so the
# CLI and the PySide6 GUI read and write the very same config.toml / state.json)
# --------------------------------------------------------------------------- #
def _base(env: str, default: str) -> Path:
    raw = os.environ.get(env)
    return Path(raw).expanduser() if raw else Path(default).expanduser()


def _migrate_legacy(base: Path) -> None:
    """One-time move from the old `retitle` directory to the new `rename`
    one. Runs lazily on first access — if there's no legacy dir or the new
    one is already populated, this is a no-op."""
    legacy = base / _LEGACY_APP
    new = base / APP
    try:
        if legacy.is_dir() and not new.exists() and not new.is_symlink():
            new.parent.mkdir(parents=True, exist_ok=True)
            legacy.rename(new)
    except OSError:
        pass  # Best effort. Leave the old directory in place on failure.


def config_dir() -> Path:
    base = _base("XDG_CONFIG_HOME", "~/.config")
    _migrate_legacy(base)
    return base / APP


def state_dir() -> Path:
    base = _base("XDG_STATE_HOME", "~/.local/state")
    _migrate_legacy(base)
    return base / APP


def config_path() -> Path:
    return config_dir() / "config.toml"


def state_path() -> Path:
    return state_dir() / "state.json"


def log_path() -> Path:
    return state_dir() / "rename.log"


def _regular_info(path: Path) -> os.stat_result:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"refusing symlink or non-regular file: {path}")
    return info


@contextmanager
def open_regular(path: Path, *, append: bool = False):
    """Open an existing file without following a substituted link or blocking on a FIFO."""
    _regular_info(path)
    flags = os.O_RDWR | os.O_APPEND if append else os.O_RDONLY
    flags |= getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    with os.fdopen(os.open(path, flags), "a+b" if append else "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or not os.path.samestat(info, _regular_info(path)):
            raise OSError(f"file changed while opening: {path}")
        if append and info.st_nlink > 1:
            raise OSError(f"refusing to append to a hard link: {path}")
        yield source


def read_regular(path: Path) -> bytes:
    with open_regular(path) as source:
        return source.read()


def check_unchanged(before: os.stat_result | None, now: os.stat_result) -> None:
    """Compare with discovery, which can precede a slow naming call by minutes."""
    if before is not None and (
        not os.path.samestat(before, now)
        or before.st_size != now.st_size
        or before.st_mtime_ns != now.st_mtime_ns
    ):
        raise RuntimeError("session changed during rename")


def _publish_new(tmp: str, path: Path, data: bytes) -> None:
    try:
        os.link(tmp, path)
        return
    except OSError as exc:
        # Windows can map ERROR_INVALID_FUNCTION / ERROR_NOT_SUPPORTED to EINVAL.
        unsupported = (errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP, errno.EXDEV, errno.ENOSYS)
        if exc.errno not in unsupported and getattr(exc, "winerror", None) not in (1, 50):
            raise

    # Without hard links the file can become visible before the write
    # finishes. Exclusive creation still protects a competing config.
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    fd = os.open(path, flags, 0o600)
    created = None
    try:
        with os.fdopen(fd, "wb") as output:
            created = os.fstat(fd)
            output.write(data)
    except OSError:
        # A failed write must not leave a partial default or remove a newer config.
        try:
            if created is not None and os.path.samestat(created, path.lstat()):
                path.unlink()
        except OSError:
            pass
        raise


def atomic_write(
    path: Path, data: bytes, *, expected: bytes | None = None,
    private: bool = False, create_only: bool = False,
) -> bool:
    """Publish a complete sibling file. Never replace a link or special file.

    expected guards read-modify-write callers against edits during preparation.
    create_only returns False if another file already exists.
    """
    try:
        info = _regular_info(path)
    except FileNotFoundError:
        info = None
    if info is not None and create_only:
        return False
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as output:
            output.write(data)
        if info is not None and not private:
            os.chmod(tmp, info.st_mode & 0o777)
        if expected is not None and read_regular(path) != expected:
            raise RuntimeError(f"{path} changed during rename")
        if create_only:
            try:
                _publish_new(tmp, path, data)
            except FileExistsError:
                _regular_info(path)
                return False
        else:
            try:
                _regular_info(path)
            except FileNotFoundError:
                if expected is not None:
                    raise
            os.replace(tmp, path)
        return True
    finally:
        try:
            Path(tmp).unlink(missing_ok=True)
        except PermissionError:
            # Windows refuses to delete a temp that inherited read-only mode.
            os.chmod(tmp, 0o600)
            Path(tmp).unlink(missing_ok=True)


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON keys")
    return obj


def json_object(raw: str | bytes, *, unique_keys: bool = False) -> dict:
    """Decode a JSON object, rejecting malformed records and other JSON types."""
    data = json.loads(raw, object_pairs_hook=_unique_keys if unique_keys else None)
    if not isinstance(data, dict):
        raise ValueError("expected JSON object")
    return data


def update_json_title(
    path: Path, title: str, *, prefer_summary: bool = False, version: os.stat_result | None = None,
) -> None:
    original = read_regular(path)
    data = json_object(original.decode("utf-8"), unique_keys=True)
    check_unchanged(version, _regular_info(path))
    key = "summary" if prefer_summary and "summary" in data else "title"
    data[key] = title
    updated = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
    atomic_write(path, updated, expected=original)


def home() -> Path:
    return Path.home()


def now() -> float:
    return time.time()


def fmt_dur(seconds: float) -> str:
    """Human-friendly duration: '45s', '5m', '1.2h', '3.0d'."""
    s = int(max(0, seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s / 3600:.1f}h".replace(".0h", "h")
    return f"{s / 86400:.1f}d".replace(".0d", "d")


# --------------------------------------------------------------------------- #
# Logging — quiet by default, structured enough to tail in a daemon log.
# --------------------------------------------------------------------------- #
_VERBOSE = False


def set_verbose(on: bool) -> None:
    global _VERBOSE
    _VERBOSE = on


def log(msg: str, *, level: str = "info") -> None:
    if level == "debug" and not _VERBOSE:
        return
    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
    line = f"{stamp} [{level}] {msg}"
    stream = sys.stdout if level == "info" else sys.stderr
    if stream is None:  # pythonw.exe has no console streams
        try:
            path = log_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            if not path.exists():
                atomic_write(path, b"", create_only=True)
            with open_regular(path, append=True) as output:
                output.write((line + "\n").encode("utf-8", "backslashreplace"))
        except OSError:
            pass
        return
    try:
        print(line, file=stream, flush=True)
    except UnicodeEncodeError:
        # A redirected Windows stream may not support arrows or session titles.
        # A logging error after a rename must not prevent saving its signature.
        print(ascii(line)[1:-1], file=stream, flush=True)


# --------------------------------------------------------------------------- #
# Text hygiene — strip the noise that pollutes transcripts before we either
# hash them or hand them to a namer.
# --------------------------------------------------------------------------- #

# Tags injected by harnesses / wrappers that are not real user intent.
_TAG_BLOCK = re.compile(
    r"<(local-command-[^>]*|command-[^>]*|system-reminder|bash-[^>]*)>.*?</\1>",
    re.DOTALL,
)
_TAG_OPEN = re.compile(r"</?[a-z][a-z0-9-]*(?:\s[^>]*)?>", re.IGNORECASE)
_CODE_FENCE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE = re.compile(r"`[^`]*`")
_ABS_PATH = re.compile(r"(?:/[^\s/]+){2,}/?")
_URL = re.compile(r"https?://\S+")
_WS = re.compile(r"\s+")

# Acknowledgement-only messages carry no topic; ignore them when picking a title.
_TRIVIAL = {
    "ok", "okay", "k", "yes", "no", "y", "n", "yep", "yeah", "sure", "thanks",
    "thank you", "go", "go on", "continue", "next", "done", "good", "great",
    "nice", "cool", "stop", "wait", "a", "b", "c", "1", "2", "3",
    "好", "好的", "可以", "行", "继续", "嗯", "对", "是", "不", "没问题", "没事",
    "谢谢", "好吧", "ok的", "嗯嗯", "对的", "是的", "停", "等等", "下一步",
}


# System artifacts that masquerade as user/assistant turns: harness markers,
# tool notifications, command echoes, raw JSON/tool dumps. Never a real topic.
_NOISE_RE = re.compile(
    r"^\s*(?:"
    r"\[request interrupted"
    r"|\[no response"
    r"|<(?:subagent_notification|task-notification|system-reminder"
    r"|local-command-[a-z-]*|command-name|command-message|command-args"
    r"|command-stdout|bash-input|bash-stdout|bash-stderr|user_instructions"
    r"|environment_context|user-prompt-submit-hook)\b"
    r")",
    re.IGNORECASE,
)
_JSONISH = re.compile(r'^[\[{]\s*["{\[]')

# Side-effect sessions created by a CLI namer (or Claude Code's own tab-titler).
# Matching is case-insensitive and works on truncated titles in the session list.
_NAMER_ARTIFACT_MARKERS = (
    "you name coding-assistant sessions",
    "generate a concise tab title for this coding chat",
    "concise title of 3 to 6 words capturing what the user",
)


def is_namer_artifact(text: str | None) -> bool:
    """True for a title or user message that is a session-naming prompt, not work."""
    if not text:
        return False
    low = text.casefold()
    return any(marker in low for marker in _NAMER_ARTIFACT_MARKERS)


def is_noise(text: str) -> bool:
    """True for harness/tool artifacts that are not genuine conversation."""
    if not text:
        return True
    t = text.lstrip()
    if not t:
        return True
    if _NOISE_RE.match(t):
        return True
    if _JSONISH.match(t):  # raw JSON / tool-result blob, not prose
        return True
    return False


def clean_text(text: str) -> str:
    """Reduce a raw message to readable prose suitable for titling/hashing."""
    if not text:
        return ""
    t = _TAG_BLOCK.sub(" ", text)
    t = _CODE_FENCE.sub(" ", t)
    t = _INLINE_CODE.sub(" ", t)
    t = _TAG_OPEN.sub(" ", t)
    t = _URL.sub(" ", t)
    t = _ABS_PATH.sub(" ", t)
    t = _WS.sub(" ", t)
    return t.strip()


def is_trivial(text: str) -> bool:
    """True for empty, noise, acknowledgement-only, or slash-command messages."""
    if is_noise(text):
        return True
    t = clean_text(text)
    if not t:
        return True
    low = t.lower().strip(" .!?。！？,，")
    if low in _TRIVIAL:
        return True
    if len(t) <= 1:
        return True
    if t.startswith("/"):  # a bare slash-command is trivial; one with args is not
        return len(t.split(None, 1)) == 1
    return False


def signature(messages: list[Message], *, tail: int = 24) -> str:
    """Stable hash of recent conversation content.

    Used to decide whether a session has gained *new* content since we last
    renamed it. Only the last ``tail`` messages are considered so that very
    long sessions still produce a cheap, change-sensitive fingerprint.
    """
    parts: list[str] = []
    for m in messages[-tail:]:
        parts.append(m.role)
        parts.append(clean_text(m.text)[:500])
    digest = hashlib.sha256("".join(parts).encode("utf-8")).hexdigest()
    return f"{len(messages)}:{digest[:16]}"


# --------------------------------------------------------------------------- #
# Title shaping — keep generated titles short, clean and display-friendly.
# --------------------------------------------------------------------------- #
_TITLE_MAX = 60


def _has_cjk(s: str) -> bool:
    return any("一" <= ch <= "鿿" for ch in s)


def shape_title(raw: str, *, max_len: int = _TITLE_MAX) -> str:
    """Normalise any candidate title into a tidy one-liner."""
    if not raw:
        return ""
    t = raw.strip().strip("\"'`").strip()
    if not t:
        return ""
    # Keep only the first line before collapsing whitespace.
    t = t.splitlines()[0].strip().strip("\"'`")
    # Collapse whitespace on the kept line.
    t = _WS.sub(" ", t).strip()
    # Trim trailing punctuation that reads oddly in a title.
    t = t.rstrip(" .。!！?？,，:：;；")
    if len(t) > max_len:
        if _has_cjk(t):
            t = t[: max_len - 1].rstrip() + "…"
        else:
            cut = t[:max_len].rsplit(" ", 1)[0].rstrip()
            t = (cut or t[:max_len]).rstrip() + "…"
    # Capitalise leading latin letter; never force-case CJK.
    if t and not _has_cjk(t[:1]) and t[:1].isalpha():
        t = t[:1].upper() + t[1:]
    return t
