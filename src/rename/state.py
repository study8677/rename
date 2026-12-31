"""Tiny JSON-backed store remembering what we have already renamed.

The engine renames a session only when its content has changed since the last
title we wrote. That makes renaming idempotent (re-running does nothing) and
quietly respects titles a user edits by hand — until the conversation moves on.
"""

from __future__ import annotations

import json
import math
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from . import util

_META_KEY = "_meta"


class InvalidStateError(ValueError):
    """State is readable for diagnostics but cannot safely be updated."""


@contextmanager
def _save_lock(path: Path):
    # Lock a stable sibling because publishing the state replaces its inode.
    # Closing releases the lock even on a crash. Never unlink the lock file.
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path.with_name(path.name + ".lock"), flags, 0o600)
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


class StateStore:
    def __init__(self, path: Path | None = None):
        self.path = path or util.state_path()
        self._data: dict[str, Any] = {}
        self._loaded = False
        self._invalid = False
        self._version: tuple[int, int, int] | None = None

    def _disk_version(self) -> tuple[int, int, int] | None:
        try:
            info = self.path.stat()
        except FileNotFoundError:
            return None
        return info.st_ino, info.st_size, info.st_mtime_ns

    def load(self) -> None:
        self._invalid = False
        try:
            with util.open_regular(self.path) as source:
                info = os.fstat(source.fileno())
                self._version = info.st_ino, info.st_size, info.st_mtime_ns
                self._data = util.json_object(source.read().decode("utf-8"), unique_keys=True)
                # json.loads also accepts non-finite floats and lone surrogates.
                # Check round-tripping before a pass can change any titles.
                self._serialize()
        except FileNotFoundError:
            self._version = None
            self._data = {}
        except (ValueError, RecursionError) as exc:
            util.log(f"invalid state at {self.path}: {exc}", level="warn")
            self._data = {}
            self._invalid = True
        except OSError as exc:
            # Never overwrite an unreadable store with a fresh, empty one.
            util.log(f"could not read state at {self.path}: {exc}", level="warn")
            self._data = {}
            self._loaded = False
            return
        self._loaded = True

    def prepare_pass(self) -> None:
        """Pick up changes from one-shot commands between daemon passes."""
        if self._loaded and self._disk_version() != self._version:
            self.load()
        self._require_writable_store()

    def _require_writable_store(self) -> None:
        self._ensure()
        if not self._loaded or self.path.is_symlink():
            raise OSError(f"cannot safely update state at {self.path}")
        if self._invalid:
            raise InvalidStateError(f"cannot update invalid state JSON at {self.path}")

    def tracked_count(self) -> int:
        self._ensure()
        return sum(isinstance(e, dict) for b in self._tools().values() for e in b.values())

    def _ensure(self) -> None:
        if not self._loaded:
            self.load()

    # ---- Per-tool / per-session bookkeeping ---------------------------- #

    def _tools(self) -> dict[str, dict[str, dict[str, Any]]]:
        """Per-tool sub-dict, skipping the top-level ``_meta`` namespace."""
        return {k: v for k, v in self._data.items() if k != _META_KEY and isinstance(v, dict)}

    def get(self, tool: str, sid: str) -> dict[str, Any] | None:
        self._ensure()
        bucket = self._data.get(tool)
        if not isinstance(bucket, dict):
            return None
        entry = bucket.get(sid)
        return entry if isinstance(entry, dict) else None

    def renamed_count(self, tool: str) -> int:
        """How many of `tool`'s sessions rename has renamed (have renamed_at)."""
        self._ensure()
        bucket = self._data.get(tool)
        if not isinstance(bucket, dict):
            return 0
        return sum(1 for e in bucket.values() if isinstance(e, dict) and e.get("renamed_at"))

    def update(self, tool: str, sid: str, **fields: Any) -> None:
        self._ensure()
        bucket = self._data.setdefault(tool, {})
        if not isinstance(bucket, dict):
            bucket = self._data[tool] = {}
        entry = bucket.setdefault(sid, {})
        if not isinstance(entry, dict):
            entry = bucket[sid] = {}
        entry.update(fields)

    def prune(
        self, alive: set[tuple[str, str]], healthy: set[str], *, since: float = 0,
    ) -> None:
        """Drop bookkeeping for sessions no longer discoverable.

        Only prunes tools whose adapter discovered successfully this pass
        (``healthy``). If an adapter errored (e.g. its database was briefly
        locked), we keep all of its state untouched — otherwise the next pass
        would treat every one of its sessions as brand-new and could clobber
        titles the user set by hand.
        """
        self._ensure()
        for tool in list(self._data.keys()):
            if tool == _META_KEY:
                continue
            if tool not in healthy:
                continue
            bucket = self._data[tool]
            if not isinstance(bucket, dict):
                continue
            for sid, entry in list(bucket.items()):
                if (tool, sid) in alive:
                    continue
                # An age-filtered scan cannot establish that an older session
                # was deleted. Keep its signature for the next historical pass.
                seen = entry.get("seen_active") if isinstance(entry, dict) else None
                if isinstance(seen, (int, float)) and seen < since:
                    continue
                del bucket[sid]
            if not bucket:
                del self._data[tool]

    # ---- Top-level meta (baseline timestamp etc.) ---------------------- #

    def baseline(self) -> float | None:
        """Wall-clock timestamp at which the daemon first saw a session store.

        Used to skip pre-existing (historical) sessions from auto-rename:
        only conversations whose ``last_active`` is at or after the baseline
        are eligible. Returns ``None`` if no baseline has been recorded yet
        (treat as "rename anything", e.g. for the explicit historical pass).
        """
        self._ensure()
        meta = self._data.get(_META_KEY)
        if not isinstance(meta, dict):
            return None
        b = meta.get("baseline_ts")
        try:
            value = float(b)
            if not isinstance(b, bool) and math.isfinite(value) and value >= 0:
                return value
        except (TypeError, ValueError, OverflowError):
            pass
        return None

    def set_baseline(self, ts: float) -> None:
        self._ensure()
        meta = self._data.setdefault(_META_KEY, {})
        if not isinstance(meta, dict):
            meta = self._data[_META_KEY] = {}
        meta["baseline_ts"] = float(ts)

    def ensure_baseline(self, ts: float) -> float:
        """Set the baseline to ``ts`` only if it isn't already set; return the
        active value either way."""
        existing = self.baseline()
        if existing is not None:
            return existing
        self.set_baseline(ts)
        return ts

    def _serialize(self) -> bytes:
        return json.dumps(self._data, ensure_ascii=False, indent=2, allow_nan=False).encode()

    def save(self) -> None:
        self._require_writable_store()
        data = self._serialize()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _save_lock(self.path):
            if self._disk_version() != self._version:
                raise OSError(f"state changed during pass: {self.path}")
            util.atomic_write(self.path, data, private=True)
            self._version = self._disk_version()
