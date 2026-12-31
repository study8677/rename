"""The rename engine: decide which idle sessions need a fresh title, and apply.

Per-session decision (see `_assess`, which never calls the namer):

  1. Idle gate — skip if used within `idle_seconds` (still in use).
  2. No-activity short-circuit — skip if `last_active` is unchanged since we last
     evaluated it (cheap: no transcript read needed).
  3. Namer-artifact — skip sessions whose title or user text is the naming
     prompt itself (a CLI namer / auto-titler side-effect, not real work).
  4. Substance — skip if too few real user messages.
  5. Unchanged — skip if the content hash matches the title we last wrote.
  6. Otherwise it's a *candidate*: ask the namer for a title and write it back
     if it differs.

Assessment (fast, local) is deliberately separated from naming (slow — it shells
out to `claude`/`codex` or an API). A pass sorts candidates most-recent-first and
renames at most `limit` of them, so the background daemon stays responsive even
with thousands of old sessions, and `rename once --limit N` renames just a batch.
"""

from __future__ import annotations

import time
from collections import Counter
from collections.abc import Callable

from . import util
from .adapters import is_available
from .adapters.base import Adapter
from .config import Config
from .models import RenamePlan, Session
from .namers.base import Namer
from .state import StateStore


class Engine:
    def __init__(
        self,
        cfg: Config,
        adapters: list[Adapter],
        namer: Namer,
        state: StateStore,
    ):
        self.cfg = cfg
        self.adapters = adapters
        self.namer = namer
        self.state = state
        self._preview_start: float | None = None
        self.last_pass_failed = False

    # -- assessment (never calls the namer) -------------------------------- #
    def _assess(
        self,
        adapter: Adapter,
        s: Session,
        now_ts: float,
        *,
        include_historical: bool = False,
        targeted: bool = False,
    ):
        """Return (status, sig, msgs) without naming. status is one of
        historical | active | blocked | no-activity | namer-artifact | thin | unchanged | candidate.

        ``historical`` means the session existed before the daemon's first
        run on this machine — we leave those alone so rename never
        retroactively renames the user's entire chat history without consent.
        Use the GUI's *Rename historical sessions* button (or
        ``rename once --historical``) to opt in.
        """
        if not include_historical:
            baseline = self.state.baseline()
            if baseline is not None and s.last_active < baseline:
                return ("historical", None, None)
        if s.idle_seconds(now_ts) < self.cfg.idle_seconds:
            return ("active", None, None)
        if s.rename_block_reason:
            return ("blocked", None, None)
        prev = self.state.get(adapter.name, s.id)
        # A manual pass can relax the substance gate after a previous thin
        # result. Still check content_sig below to respect manual title edits.
        if not targeted and prev and prev.get("seen_active") == s.last_active:
            return ("no-activity", None, None)
        if util.is_namer_artifact(s.title):
            return ("namer-artifact", None, None)
        msgs = adapter.read_transcript(s)
        if any(m.role == "user" and util.is_namer_artifact(m.text) for m in msgs):
            return ("namer-artifact", None, msgs)
        substantive = [
            m for m in msgs if m.role == "user" and not util.is_trivial(m.text)
        ]
        if len(substantive) < self.cfg.min_user_messages:
            return ("thin", None, msgs)
        sig = util.signature(msgs)
        if prev and prev.get("content_sig") == sig:
            return ("unchanged", sig, msgs)
        return ("candidate", sig, msgs)

    def _name(self, adapter: Adapter, s: Session, msgs: list) -> str:
        raw = self.namer.generate(
            substantive_only(msgs), old_title=s.title, cwd=s.cwd, tool=adapter.name
        )
        return util.shape_title(raw or "")

    def _record_skip(self, adapter, s, status, sig, now_ts) -> None:
        fields: dict = {"last_seen": now_ts}
        if status in ("thin", "unchanged", "namer-artifact"):
            fields["seen_active"] = s.last_active
        if status == "unchanged" and sig:
            fields["content_sig"] = sig
        self.state.update(adapter.name, s.id, **fields)

    # -- planning (used by `rename list` for preview) --------------------- #
    def _plan_one(
        self,
        adapter: Adapter,
        s: Session,
        now_ts: float,
        *,
        include_historical: bool = False,
    ) -> RenamePlan:
        status, sig, msgs = self._assess(
            adapter, s, now_ts, include_historical=include_historical
        )
        if status == "historical":
            return RenamePlan(
                s, "skip",
                reason="pre-existing (run `rename once --historical` to rename)",
            )
        if status == "active":
            return RenamePlan(
                s, "skip", reason=f"active ({util.fmt_dur(s.idle_seconds(now_ts))} idle)"
            )
        if status == "blocked":
            return RenamePlan(s, "skip", reason=s.rename_block_reason or "unavailable")
        if status == "no-activity":
            return RenamePlan(s, "skip", reason="no activity since last check")
        if status == "namer-artifact":
            return RenamePlan(
                s, "skip", mark_seen=True, reason="namer/CLI side-effect session"
            )
        if status == "thin":
            return RenamePlan(
                s, "skip", mark_seen=True, reason="no substantive user messages"
            )
        if status == "unchanged":
            return RenamePlan(
                s, "skip", content_sig=sig, mark_seen=True, reason="unchanged since last rename"
            )
        title = self._name(adapter, s, msgs)
        if not title:
            return RenamePlan(s, "skip", reason="namer returned nothing")
        if s.title and title.casefold() == s.title.casefold():
            return RenamePlan(
                s,
                "skip",
                new_title=title,
                content_sig=sig,
                mark_seen=True,
                reason="already current",
            )
        return RenamePlan(
            s,
            "rename",
            new_title=title,
            content_sig=sig,
            mark_seen=True,
            reason=f"idle {util.fmt_dur(s.idle_seconds(now_ts))}",
        )

    def plan(
        self, now_ts: float | None = None, *, include_historical: bool = False,
        limit: int | None = None,
    ):
        if limit is not None and limit < 0:
            raise ValueError("limit must be non-negative")
        now_ts = util.now() if now_ts is None else now_ts
        since = 0.0 if include_historical else now_ts - self.cfg.max_age_days * 86400
        plans: list[tuple[Adapter, RenamePlan]] = []
        alive: set[tuple[str, str]] = set()
        healthy: set[str] = set()
        for adapter in self.adapters:
            try:
                sessions = adapter.discover(since)
            except Exception as exc:
                util.log(f"{adapter.name}: discover failed: {exc}", level="warn")
                continue
            if not getattr(adapter, "discovery_incomplete", False):
                healthy.add(adapter.name)
            counts = Counter(s.id for s in sessions)
            alive.update((adapter.name, sid) for sid in counts)
            if limit is not None:
                # Never send transcripts for hidden preview rows to the namer.
                sessions = sorted(sessions, key=lambda s: s.last_active, reverse=True)[:limit]
            for s in sessions:
                if counts[s.id] > 1:
                    plans.append((adapter, RenamePlan(s, "skip", reason="ambiguous session ID")))
                    continue
                try:
                    plans.append(
                        (
                            adapter,
                            self._plan_one(
                                adapter, s, now_ts, include_historical=include_historical
                            ),
                        )
                    )
                except Exception as exc:
                    util.log(
                        f"{adapter.name}: planning {s.short_id} failed: {exc}", level="warn"
                    )
        return plans, alive, healthy

    # -- the rename pass --------------------------------------------------- #
    def tick(
        self,
        limit: int | None = None,
        progress: bool = False,
        session_filter: set[str] | None = None,
        include_historical: bool = False,
    ) -> tuple[int, int]:
        """Run one pass. Renames at most `limit` candidates, most-recent first.
        limit=None uses cfg.batch_size; limit=0 (or batch_size 0) means no cap.
        ``session_filter``, if provided, restricts the pass to sessions whose
        id is in the set — used by ``rename once --session ID`` for one-off
        manual renames from the GUI.
        ``include_historical=True`` ignores the first-run baseline so the
        engine can rename sessions that existed before the daemon started
        watching this machine (the GUI's "Rename historical sessions" button).
        Returns (renamed, total_candidates)."""
        self.last_pass_failed = False
        if limit is not None and limit < 0:
            raise ValueError("limit must be non-negative")
        if not self.cfg.dry_run:
            self.state.prepare_pass()
        now_ts = util.now()
        # On the very first pass we record a baseline so future automatic
        # passes only touch newly-active conversations. Per-session forced
        # renames and explicit historical passes bypass this.
        first_pass = (
            self.state.baseline() is None and session_filter is None and not include_historical
        )
        preview_start = None
        if first_pass:
            if not self.cfg.dry_run:
                self.state.ensure_baseline(now_ts)
            else:
                if self._preview_start is None:
                    self._preview_start = now_ts
                preview_start = self._preview_start
        since = now_ts - self.cfg.max_age_days * 86400
        if limit is None:
            limit = self.cfg.batch_size or 0

        # When the user explicitly clicks "Rename historical sessions", they
        # want the whole backlog, regardless of cfg.max_age_days.
        if include_historical or session_filter is not None:
            since = 0.0

        candidates: list[tuple[Adapter, Session, str, list]] = []
        alive: set[tuple[str, str]] = set()
        healthy: set[str] = set()
        discovered: list[tuple[Adapter, list[Session]]] = []
        targets: Counter[str] = Counter()
        for adapter in self.adapters:
            try:
                sessions = adapter.discover(since)
            except Exception as exc:
                # Targeted passes report missing IDs after checking every tool.
                if session_filter is None:
                    self.last_pass_failed = True
                util.log(f"{adapter.name}: discover failed: {exc}", level="warn")
                continue
            if not getattr(adapter, "discovery_incomplete", False):
                # A daemon may outlive a mounted store. Its disappearance
                # does not mean every previously tracked session was deleted.
                if getattr(adapter, "prune_missing", True) and (sessions or is_available(adapter)):
                    healthy.add(adapter.name)
            elif session_filter is None and not getattr(adapter, "discovery_offline", False):
                self.last_pass_failed = True
            if session_filter is not None:
                sessions = [s for s in sessions if s.id in session_filter]
                targets.update(s.id for s in sessions)
            discovered.append((adapter, sessions))

        # Automatic state is keyed by (tool, id). A manual --session ID must
        # also identify exactly one conversation across the selected tools.
        for adapter, sessions in discovered:
            counts = targets if session_filter is not None else Counter(s.id for s in sessions)
            for s in sessions:
                alive.add((adapter.name, s.id))
                if counts[s.id] > 1:
                    self.last_pass_failed = True
                    util.log(f"{adapter.name}: ambiguous session ID {s.short_id}", level="warn")
                    continue
                if preview_start is not None and s.last_active < preview_start:
                    continue
                try:
                    status, sig, msgs = self._assess(
                        adapter,
                        s,
                        now_ts,
                        # Per-session forced renames bypass the baseline gate.
                        include_historical=include_historical or session_filter is not None,
                        targeted=session_filter is not None,
                    )
                except Exception as exc:
                    self.last_pass_failed = True
                    util.log(
                        f"{adapter.name}: assessing {s.short_id} failed: {exc}", level="warn"
                    )
                    continue
                if status == "candidate":
                    candidates.append((adapter, s, sig, msgs))
                elif status == "blocked" and session_filter is not None:
                    self.last_pass_failed = True
                    util.log(f"{adapter.name}: {s.short_id}: {s.rename_block_reason}", level="warn")
                elif not self.cfg.dry_run:
                    self._record_skip(adapter, s, status, sig, now_ts)

        if session_filter is not None:
            missing = session_filter - {sid for _, sid in alive}
            if missing:
                self.last_pass_failed = True
                util.log(f"session(s) not found: {', '.join(sorted(missing))}", level="warn")

        candidates.sort(key=lambda c: c[1].last_active, reverse=True)
        total = len(candidates)
        if limit:
            candidates = candidates[:limit]
        if progress and total:
            extra = (
                f" (of {total}; use --limit N or --all for more)"
                if len(candidates) < total
                else ""
            )
            util.log(f"naming {len(candidates)} session(s){extra} via '{self.namer.name}'…")

        renamed = 0
        for i, (adapter, s, sig, msgs) in enumerate(candidates, 1):
            try:
                title = self._name(adapter, s, msgs)
            except Exception as exc:
                self.last_pass_failed = True
                util.log(f"{adapter.name}: naming {s.short_id} failed: {exc}", level="warn")
                continue
            if not title:
                self.last_pass_failed = True
                util.log(f"{adapter.name}: no title returned for {s.short_id}", level="warn")
                continue  # transient namer miss — retry next pass
            if s.title and title.casefold() == s.title.casefold():
                if not self.cfg.dry_run:
                    self.state.update(
                        adapter.name, s.id,
                        content_sig=sig, seen_active=s.last_active,
                        title=title, last_seen=now_ts,
                    )
                continue
            if self.cfg.dry_run:
                util.log(f"[dry-run] {adapter.name} {s.short_id}: {s.title!r} → {title!r}")
                continue
            try:
                adapter.set_title(s, title)
            except Exception as exc:
                self.last_pass_failed = True
                util.log(f"{adapter.name}: rename {s.short_id} failed: {exc}", level="warn")
                continue
            self.state.update(
                adapter.name, s.id,
                content_sig=sig, seen_active=s.last_active,
                title=title, renamed_at=now_ts, last_seen=now_ts,
            )
            renamed += 1
            tag = f"[{i}/{len(candidates)}] " if progress else ""
            util.log(f"{tag}{adapter.name} {s.short_id}: {s.title!r} → {title!r}")

        if not self.cfg.dry_run:
            # A targeted pass only tracks the selected sessions in alive.
            if session_filter is None:
                self.state.prune(alive, healthy, since=since)
            self.state.save()
        return renamed, total

    def run_forever(self, stop: Callable[[], bool] | None = None) -> None:
        util.log(
            f"rename started — idle={util.fmt_dur(self.cfg.idle_seconds)}, "
            f"poll={util.fmt_dur(self.cfg.poll_seconds)}, namer={self.namer.name}, "
            f"batch={self.cfg.batch_size or '∞'}, tools={[a.name for a in self.adapters]}"
            + (" [DRY-RUN]" if self.cfg.dry_run else "")
        )
        while True:
            try:
                renamed, total = self.tick()
                if renamed:
                    more = f" ({total - renamed} more queued)" if total > renamed else ""
                    util.log(f"renamed {renamed} session(s){more}")
            except Exception as exc:
                util.log(f"pass failed: {exc}", level="error")
            if stop and stop():
                break
            time.sleep(self.cfg.poll_seconds)


def substantive_only(msgs: list) -> list:
    """Drop trivial acknowledgement turns so the namer sees real intent."""
    return [m for m in msgs if not (m.role == "user" and util.is_trivial(m.text))]
