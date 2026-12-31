"""Bounded waits and deterministic transactions for live session stores."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from .. import util

_TIMEOUT = 5.0


def _open(path: Path | str, mode: str) -> sqlite3.Connection:
    # URI modes never create a database if it vanished since discovery.
    file = Path(path)
    try:
        info = util.regular_info(file)
    except FileNotFoundError as exc:
        raise sqlite3.OperationalError(f"missing database: {file}") from exc
    if mode == "rw" and info.st_nlink > 1:
        raise OSError(f"refusing to write a hard-linked database: {file}")
    uri = file.absolute().as_uri()
    # SQLite accepts UNC hosts in the path, but rejects remote URI authorities.
    authority = uri.removeprefix("file://").partition("/")[0]
    if authority and authority.lower() != "localhost":
        uri = "file://" + uri.removeprefix("file:")
    return sqlite3.connect(uri + "?mode=" + mode, uri=True, timeout=_TIMEOUT)


@contextmanager
def connect_read(path: Path | str) -> Iterator[sqlite3.Connection]:
    with closing(_open(path, "ro")) as con:
        con.execute("PRAGMA query_only=ON")
        yield con


@contextmanager
def connect_write(path: Path | str) -> Iterator[sqlite3.Connection]:
    # Acquire the writer lock before reading either copy of a title.
    # The inner context commits or rolls back. The outer closes even if BEGIN fails.
    with closing(_open(path, "rw")) as con, con:
        con.execute("BEGIN IMMEDIATE")
        yield con
