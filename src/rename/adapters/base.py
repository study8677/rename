"""Adapter contract. One concrete adapter per supported tool.

An adapter is the only thing that knows a tool's on-disk format. The engine
asks it to *discover* recent sessions, *read* a transcript for naming, and
*write* a new title back — nothing else.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Iterator
from os import stat_result
from pathlib import Path

from .. import util
from ..models import Message, Session


class Adapter(ABC):
    #: stable identifier used in config/state, e.g. "claude-code"
    name: str = ""
    #: human-facing label, e.g. "Claude Code"
    label: str = ""

    # A partial result is useful for listing, but unsafe for state pruning.
    discovery_incomplete = False
    # A closed app can prevent a complete scan without a storage failure.
    discovery_offline = False
    # Only an exhaustive store index can establish that a session is gone.
    prune_missing = True

    def discovery_warning(self, error: Exception | str) -> None:
        self.discovery_incomplete = True
        util.log(f"{self.name}: incomplete discovery: {error}", level="warn")

    def _entries(self, root: Path, suffix: str = "") -> Iterator[tuple[Path, stat_result]]:
        """Unlike glob and is_file, surface scan and stat errors before pruning."""
        try:
            for path in root.iterdir():
                if suffix and path.suffix != suffix:
                    continue
                try:
                    info = path.lstat()
                except OSError as exc:
                    self.discovery_warning(exc)
                    continue
                yield path, info
        except OSError as exc:
            self.discovery_warning(exc)

    @abstractmethod
    def available(self) -> bool:
        """True if this tool's data is present on the current machine."""

    @abstractmethod
    def discover(self, since: float) -> list[Session]:
        """Return sessions whose last activity is at or after ``since`` (epoch)."""

    @abstractmethod
    def read_transcript(self, session: Session) -> list[Message]:
        """Return the conversation messages for ``session``, oldest first."""

    @abstractmethod
    def set_title(self, session: Session, title: str) -> None:
        """Persist ``title`` as the session's display name."""
