"""Command-line interface for rename."""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from contextlib import nullcontext, redirect_stdout

from . import __version__, service, util
from . import config as config_mod
from .adapters import all_adapters, get_adapters, is_available
from .engine import Engine
from .namers import NAMER_NAMES, get_namer
from .state import InvalidStateError, StateStore


# --------------------------------------------------------------------------- #
# tiny tty helpers (no dependencies)
# --------------------------------------------------------------------------- #
def _tty() -> bool:
    return sys.stdout.isatty()


def _c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _tty() else text


def bold(s: str) -> str:
    return _c(s, "1")


def dim(s: str) -> str:
    return _c(s, "2")


def green(s: str) -> str:
    return _c(s, "32")


def trunc(text: str, width: int) -> str:
    text = text or "—"
    text = text.replace("\n", " ")
    if len(text) > width:
        return text[: width - 1] + "…"
    return text


def _find_ci_span(text: str, query: str) -> tuple[int, int] | None:
    """Return (start, end) indices in ``text`` for a case-insensitive match of ``query``."""
    lowered = text.lower()
    q_low = query.lower()
    pos = lowered.find(q_low)
    if pos < 0:
        return None
    origins: list[int] = []
    for i, ch in enumerate(text):
        origins.extend([i] * len(ch.lower()))
    if len(origins) != len(lowered):
        return max(0, min(pos, len(text) - 1)), min(len(text), pos + len(q_low))
    return origins[pos], origins[pos + len(q_low) - 1] + 1


def trunc_match(text: str, query: str, width: int = 50) -> str:
    """Truncate ``text`` to ``width`` characters while keeping ``query`` visible."""
    text = (text or "—").replace("\n", " ")
    if len(text) <= width or not query:
        return trunc(text, width)
    span = _find_ci_span(text, query)
    if span is None:
        return trunc(text, width)
    start_idx, end_idx = span
    match_len = end_idx - start_idx
    if end_idx <= width - 1:
        return trunc(text, width)
    if len(text) - start_idx <= width - 1:
        return "…" + text[len(text) - (width - 1) :]
    if match_len == width:
        return text[start_idx:end_idx]
    if match_len == width - 1:
        if start_idx == 0:
            return text[start_idx:end_idx] + "…"
        return "…" + text[start_idx:end_idx]
    if match_len > width:
        if start_idx == 0:
            return text[: width - 1] + "…"
        return "…" + text[start_idx : start_idx + max(1, width - 2)] + "…"
    pad = (width - 2 - match_len) // 2
    start = max(0, start_idx - pad)
    end = start + width - 2
    if start == 0:
        end = min(len(text), width - 1)
    elif end >= len(text):
        end = len(text)
        start = max(0, end - (width - 1))
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return prefix + text[start:end] + suffix


# --------------------------------------------------------------------------- #
# wiring
# --------------------------------------------------------------------------- #
def _apply_overrides(cfg: config_mod.Config, args) -> config_mod.Config:
    if getattr(args, "idle", None) is not None:
        cfg.idle_seconds = args.idle
    if getattr(args, "interval", None) is not None:
        cfg.poll_seconds = args.interval
    if getattr(args, "namer", None):
        cfg.namer = args.namer
    if getattr(args, "tool", None):
        cfg.tools = tuple(args.tool)
    if getattr(args, "max_age_days", None) is not None:
        cfg.max_age_days = args.max_age_days
    if getattr(args, "dry_run", False):
        cfg.dry_run = True
    if getattr(args, "all", False) and getattr(args, "once", False):
        cfg.idle_seconds = 0  # include sessions of any age / idleness
        cfg.max_age_days = 36500
    return cfg


def _build(cfg: config_mod.Config):
    adapters = get_adapters(cfg)
    namer = get_namer(cfg)
    state = StateStore()
    return adapters, namer, state, Engine(cfg, adapters, namer, state)


def _discovery_diagnostics(args):
    """Keep discovery's verbose messages off stdout in JSON mode."""
    return redirect_stdout(sys.stderr) if getattr(args, "json", False) else nullcontext()


def _no_adapters(cfg: config_mod.Config, args) -> int:
    configured = ", ".join(dict.fromkeys(cfg.tools)) or "none"
    stream = sys.stderr if getattr(args, "json", False) else sys.stdout
    print(f"No supported tools found (configured: {configured}).", file=stream)
    return 1


# --------------------------------------------------------------------------- #
# commands
# --------------------------------------------------------------------------- #
def cmd_run(args) -> int:
    if not args.dry_run:
        config_mod.ensure_default()
    cfg = _apply_overrides(config_mod.load(preview=args.dry_run, strict=True), args)
    util.set_verbose(args.verbose)
    if getattr(args, "limit", None) is not None:
        cfg.batch_size = args.limit  # also caps the daemon's per-pass work
    session_filter: set[str] | None = None
    if getattr(args, "session", None):
        session_filter = set(args.session)
        # Per-session renames are explicit user gestures — bypass idle and
        # substance gates so they always go through (the engine still skips
        # "already current" titles, which is what we want).
        cfg.idle_seconds = 0
        cfg.min_user_messages = 0
        cfg.max_age_days = 36500
    adapters, namer, state, engine = _build(cfg)
    if not adapters:
        util.log("no supported tools found on this machine.", level="warn")
        return 1
    include_historical = bool(getattr(args, "historical", False))
    if args.once:
        all_ = getattr(args, "all", False)
        limit = (
            0
            if (all_ or session_filter or include_historical)
            else getattr(args, "limit", None)
        )
        if (all_ or include_historical) and namer.name != "heuristic" and not cfg.dry_run:
            scope = "ALL historical sessions" if include_historical else "ALL eligible sessions"
            util.log(
                f"renaming {scope} via '{namer.name}' — this can take "
                "a while and use credits. Ctrl-C to stop; add --dry-run to preview, "
                "or --namer heuristic for instant offline titles.",
                level="warn",
            )
        renamed, total = engine.tick(
            limit=limit,
            progress=True,
            session_filter=session_filter,
            include_historical=include_historical,
        )
        util.log(f"done — renamed {renamed} of {total} candidate(s)")
        return int(engine.last_pass_failed)
    try:
        engine.run_forever()
    except KeyboardInterrupt:
        util.log("stopped")
    return 0


def cmd_list(args) -> int:
    cfg = _apply_overrides(config_mod.load(preview=True, strict=True), args)
    util.set_verbose(args.verbose)
    with _discovery_diagnostics(args):
        adapters, namer, state, engine = _build(cfg)
    if not adapters:
        return _no_adapters(cfg, args)

    with _discovery_diagnostics(args):
        plans, alive, healthy = engine.plan(limit=args.limit)
    if not alive and not healthy and not any(
        getattr(adapter, "discovery_offline", False) for adapter in adapters
    ):
        util.log("list failed for all tools", level="error")
        return 1
    if getattr(args, "json", False):
        now = util.now()
        out = [
            {
                "tool": p.session.tool,
                "id": p.session.id,
                "title": p.session.title,
                "proposed_title": p.new_title if p.action == "rename" else None,
                "action": p.action,
                "reason": p.reason,
                "idle_seconds": round(p.session.idle_seconds(now)),
                "cwd": p.session.cwd,
            }
            for _a, p in plans
        ]
        print(json.dumps(out, indent=2))
        return 0
    counts = Counter(tool for tool, _sid in alive)
    by_tool: dict[str, list] = {}
    for adapter, plan in plans:
        by_tool.setdefault(adapter.name, []).append(plan)

    now = util.now()
    would_rename = 0
    print()
    for adapter in adapters:
        if not counts[adapter.name]:
            continue
        print(bold(adapter.label))
        for plan in by_tool.get(adapter.name, []):
            s = plan.session
            idle = util.fmt_dur(s.idle_seconds(now))
            cur = trunc(s.title or "—", 36)
            if plan.action == "rename":
                would_rename += 1
                right = green("→ " + (plan.new_title or ""))
            elif plan.reason.startswith("active"):
                right = dim("· active")
            else:
                right = dim("· " + plan.reason)
            print(f"  {idle:>6}  {cur:<36}  {right}")
        if counts[adapter.name] > args.limit:
            print(dim(f"  … and {counts[adapter.name] - args.limit} more"))
        print()

    print(
        dim(
            f"{would_rename} session(s) would be renamed next pass "
            f"(idle ≥ {util.fmt_dur(cfg.idle_seconds)}, namer={namer.name}). "
            "Run `rename once` to apply, or `rename install` to do it continuously."
        )
    )
    return 0


def cmd_status(args) -> int:
    cfg = config_mod.load()
    cp = util.config_path()
    sp = util.state_path()
    state = StateStore(sp)
    tracked = state.tracked_count()
    baseline_ts = state.baseline()
    resolved = get_namer(cfg).name
    enabled = set(cfg.tools)

    if getattr(args, "json", False):
        out = {
            "version": __version__,
            "config_path": str(cp),
            "config_exists": cp.exists(),
            "state_path": str(sp),
            "tracked": tracked,
            "baseline_ts": baseline_ts,
            "log_path": str(util.log_path()),
            "namer": cfg.namer,
            "namer_resolved": resolved,
            "idle_seconds": cfg.idle_seconds,
            "poll_seconds": cfg.poll_seconds,
            "max_age_days": cfg.max_age_days,
            "min_user_messages": cfg.min_user_messages,
            "batch_size": cfg.batch_size,
            "dry_run": cfg.dry_run,
            "daemon": {"status_line": service.status_line()},
            "tools": [
                {
                    "name": adapter.name,
                    "label": adapter.label,
                    "available": is_available(adapter),
                    "enabled": adapter.name in enabled,
                }
                for adapter in all_adapters()
            ],
        }
        print(json.dumps(out, indent=2))
        return 0

    print(bold(f"rename {__version__}"))
    cp_note = "" if cp.exists() else dim("  (using defaults; `rename config` to create)")
    print(f"  config : {cp}{cp_note}")
    print(f"  state  : {sp}  ({tracked} tracked)")
    print(f"  log    : {util.log_path()}")
    namer_str = cfg.namer if resolved == cfg.namer else f"{cfg.namer} → {resolved}"
    print(
        f"  config : idle={util.fmt_dur(cfg.idle_seconds)}  "
        f"poll={util.fmt_dur(cfg.poll_seconds)}  namer={namer_str}"
    )
    print(f"  {service.status_line()}")

    print(bold("  tools:"))
    for adapter in all_adapters():
        avail = green("found") if is_available(adapter) else dim("not found")
        suffix = "" if adapter.name in enabled else dim("  [disabled in config]")
        print(f"    {adapter.label:<13} {avail}{suffix}")
    return 0


def cmd_config(args) -> int:
    path = config_mod.ensure_default()
    if args.path:
        print(path)
        return 0
    print(f"# {path}\n")
    print(path.read_text("utf-8"))
    return 0


def cmd_install(args) -> int:
    config_mod.load(config_mod.ensure_default(), strict=True)
    return service.install()


def cmd_uninstall(args) -> int:
    return service.uninstall()


def _nonnegative_int(value: str, *, zero_means_unlimited: bool = False) -> int:
    """argparse type for counts and lookbacks: a negative value is a usage error.

    ``--limit -1`` used to slice all but the last row, and ``--days -1`` put the
    cutoff a day in the future, so both are rejected before any adapter runs.
    """
    try:
        number = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid int value: {value!r}") from None
    if number < 0:
        if zero_means_unlimited:
            raise argparse.ArgumentTypeError(
                f"--limit must be 0 (unlimited) or a positive integer, got {number}"
            )
        raise argparse.ArgumentTypeError("must be 0 or greater")
    if number > config_mod.MAX_COUNT:
        raise argparse.ArgumentTypeError("value too large")
    return number


def _batch_limit(value: str) -> int:
    return _nonnegative_int(value, zero_means_unlimited=True)


def _positive_int(value: str) -> int:
    number = _nonnegative_int(value)
    if not number:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def _nonblank(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be blank")
    return value


def _highlight(text: str, query: str) -> str:
    """Bold-yellow every case-insensitive occurrence of query in text."""
    if not query:
        return text
    q = query.lower()
    low_parts: list[str] = []
    index_map: list[int] = []
    for idx, ch in enumerate(text):
        lowered = ch.lower()
        low_parts.append(lowered)
        index_map.extend([idx] * len(lowered))
    low = text.lower()
    if len(low) != len(index_map):
        low = "".join(low_parts)
    out: list[str] = []
    low_pos = 0
    orig_pos = 0
    while True:
        j = low.find(q, low_pos)
        if j < 0:
            out.append(text[orig_pos:])
            return "".join(out)
        end = j + len(q)
        orig_start = index_map[j]
        orig_end = index_map[end - 1] + 1
        out.append(text[orig_pos:orig_start])
        out.append(_c(text[orig_start:orig_end], "1;33"))
        orig_pos = orig_end
        low_pos = end
        while low_pos < len(low) and index_map[low_pos] < orig_pos:
            low_pos += 1


def _content_hit(adapter, session, q: str) -> str | None:
    """A short snippet around the first message that contains q, else None."""
    try:
        msgs = adapter.read_transcript(session)
    except Exception:
        return None
    for m in msgs:
        text = util.clean_text(m.text)
        idx = text.lower().find(q)
        if idx >= 0:
            snippet = text[max(0, idx - 30) : idx + len(q) + 40].strip()
            return trunc(snippet, 80)
    return None


def _discover_sessions(adapter, since: float):
    sessions = adapter.discover(since)
    if (
        not sessions
        and getattr(adapter, "discovery_incomplete", False)
        and not getattr(adapter, "discovery_offline", False)
    ):
        raise RuntimeError("incomplete discovery")
    return sessions


def cmd_search(args) -> int:
    cfg = _apply_overrides(config_mod.load(), args)
    util.set_verbose(args.verbose)
    with _discovery_diagnostics(args):
        adapters = get_adapters(cfg)
    if not adapters:
        return _no_adapters(cfg, args)

    q = args.query.lower()
    since = util.now() - args.days * 86400 if args.days else 0.0
    now = util.now()
    hits: list[tuple] = []  # (last_active, label, session, snippet)
    failed: list[str] = []
    for adapter in adapters:
        try:
            sessions = _discover_sessions(adapter, since)
        except Exception as exc:
            failed.append(adapter.name)
            util.log(f"{adapter.name}: search failed: {exc}", level="warn")
            continue
        for s in sessions:
            if q in (s.title or "").lower():
                hits.append((s.last_active, adapter.label, s, None))
            elif args.content:
                snippet = _content_hit(adapter, s, q)
                if snippet:
                    hits.append((s.last_active, adapter.label, s, snippet))

    if len(failed) == len(adapters):
        util.log(
            f"session discovery failed for all tools ({', '.join(failed)}); "
            "check the warnings above and verify tool data access and permissions.",
            level="error",
        )
        return 1

    hits.sort(key=lambda h: h[0], reverse=True)

    if getattr(args, "json", False):
        out = [
            {
                "tool": s.tool,
                "id": s.id,
                "title": s.title,
                "idle_seconds": round(s.idle_seconds(now)),
                "cwd": s.cwd,
                "snippet": snippet,
            }
            for _la, _label, s, snippet in hits[: args.limit]
        ]
        print(json.dumps(out, indent=2))
        return 0

    if not hits:
        scope = "titles and content" if args.content else "titles"
        print(dim(f'No sessions matching "{args.query}" in {scope} (last {args.days}d).'))
        if not args.content:
            print(dim("Tip: add --content to also search message text."))
        return 0

    shown = hits[: args.limit]
    print()
    print(bold(f'🔍 "{args.query}" — {len(hits)} match{"" if len(hits) == 1 else "es"}'))
    print()
    for _last_active, label, s, snippet in shown:
        when = util.fmt_dur(s.idle_seconds(now))
        loc = dim("  " + os.path.basename(s.cwd.rstrip("/"))) if s.cwd else ""
        title = _highlight(trunc_match(s.title or "—", args.query, 50), args.query)
        print(f"  {label:<12} {when:>5}  {title}{loc}")
        if snippet:
            print(f"               {dim('…')} {_highlight(snippet, args.query)}")
    if len(hits) > len(shown):
        print(dim(f"  … and {len(hits) - len(shown)} more"))
    print()
    return 0


def cmd_stats(args) -> int:
    cfg = _apply_overrides(config_mod.load(), args)
    util.set_verbose(args.verbose)
    with _discovery_diagnostics(args):
        adapters = get_adapters(cfg)
    if not adapters:
        return _no_adapters(cfg, args)

    now = util.now()
    since = now - args.days * 86400 if args.days else 0.0
    state = StateStore()
    state.load()

    rows: list[dict] = []
    failures: list[tuple[str, str]] = []
    oldest: tuple[float, str] | None = None
    for adapter in adapters:
        try:
            sessions = _discover_sessions(adapter, since)
        except Exception as exc:
            util.log(f"{adapter.name}: stats failed: {exc}", level="warn")
            failures.append((adapter.label, str(exc)))
            continue
        untitled = sum(1 for s in sessions if not (s.title or "").strip())
        stale = sum(1 for s in sessions if s.idle_seconds(now) >= cfg.idle_seconds)
        for s in sessions:
            if oldest is None or s.last_active < oldest[0]:
                oldest = (s.last_active, adapter.label)
        rows.append(
            {
                "tool": adapter.name,
                "label": adapter.label,
                "sessions": len(sessions),
                "untitled": untitled,
                "stale": stale,
                "renamed": state.renamed_count(adapter.name),
            }
        )

    if failures and len(failures) == len(adapters):
        detail = "; ".join(f"{label}: {err}" for label, err in failures)
        util.log(
            "stats failed: every discovery adapter failed "
            f"({detail}). Check that the tool data directories exist and are readable, "
            "or run with --verbose for details.",
            level="error",
        )
        return 1

    keys = ("sessions", "untitled", "stale", "renamed")
    total = {k: sum(r[k] for r in rows) for k in keys}

    if getattr(args, "json", False):
        print(
            json.dumps(
                {
                    "scope_days": args.days or None,
                    "tools": rows,
                    "total": total,
                    "oldest_active_seconds": round(now - oldest[0]) if oldest else None,
                },
                indent=2,
            )
        )
        return 0

    scope = "all time" if not args.days else f"last {args.days}d"
    print()
    print(bold("rename stats") + dim(f"   ({scope})"))
    print()
    print(bold(f"  {'Tool':<13}{'Sessions':>10}{'Untitled':>10}{'Stale':>8}{'Renamed':>9}"))
    for r in rows:
        print(
            f"  {r['label']:<13}{r['sessions']:>10}{r['untitled']:>10}"
            f"{r['stale']:>8}{r['renamed']:>9}"
        )
    print(dim("  " + "─" * 48))
    print(
        f"  {'Total':<13}{total['sessions']:>10}{total['untitled']:>10}"
        f"{total['stale']:>8}{total['renamed']:>9}"
    )
    print()
    if oldest:
        print(dim(f"  Oldest active: {util.fmt_dur(now - oldest[0])} ago ({oldest[1]})"))
    print(
        dim(
            f"  Stale = idle ≥ {util.fmt_dur(cfg.idle_seconds)} (additional "
            "eligibility rules apply). Run `rename list` to preview or `rename once` to apply."
        )
    )
    return 0


# --------------------------------------------------------------------------- #
# argument parsing
# --------------------------------------------------------------------------- #
def _add_common(sp: argparse.ArgumentParser) -> None:
    sp.add_argument(
        "--tool",
        action="append",
        choices=config_mod.ALL_TOOLS,
        help="limit to specific tool(s); repeatable",
    )
    sp.add_argument("--namer", choices=NAMER_NAMES, help="override the namer")
    sp.add_argument("--idle", type=_nonnegative_int, metavar="SEC", help="idle threshold (seconds)")
    sp.add_argument(
        "--max-age-days",
        dest="max_age_days",
        type=_nonnegative_int,
        help="only consider sessions active within N days",
    )
    sp.add_argument("-v", "--verbose", action="store_true", help="verbose logging")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="rename",
        description="Auto-rename idle Claude Code, Codex & Cursor sessions "
        "to match what they're actually about.",
    )
    p.add_argument("-V", "--version", action="version", version=f"rename {__version__}")
    sub = p.add_subparsers(dest="cmd")

    historical_help = (
        "also include sessions that existed before rename's first run; "
        "ignores --max-age-days and the batch cap, but keeps the idle threshold "
        "(add --all for idle 0)"
    )
    pr = sub.add_parser("run", help="run the renamer (daemon by default)")
    _add_common(pr)
    pr.add_argument("--once", action="store_true", help="single pass, then exit")
    pr.add_argument(
        "--interval", type=_positive_int, metavar="SEC", help="seconds between passes"
    )
    pr.add_argument(
        "--limit", type=_batch_limit, metavar="N", help="max sessions to rename per pass"
    )
    pr.add_argument("--dry-run", action="store_true", help="log changes without writing")
    pr.add_argument(
        "--all", action="store_true", help="with --once: rename ALL eligible sessions now"
    )
    pr.add_argument(
        "--historical",
        action="store_true",
        help="with --once: " + historical_help,
    )
    pr.set_defaults(func=cmd_run)

    po = sub.add_parser("once", help="single pass, then exit (alias for `run --once`)")
    _add_common(po)
    po.add_argument("--limit", type=_batch_limit, metavar="N", help="max sessions to rename")
    po.add_argument("--dry-run", action="store_true", help="log changes without writing")
    po.add_argument(
        "--all",
        action="store_true",
        help="rename ALL eligible sessions now (idle 0, no age limit, no batch cap)",
    )
    po.add_argument(
        "--historical",
        action="store_true",
        help=historical_help,
    )
    po.add_argument(
        "--session",
        type=_nonblank,
        action="append",
        metavar="ID",
        help="rename only sessions with these ids (repeatable); bypasses idle and "
        "min-message gates so manual one-off renames work even on active or short chats",
    )
    po.set_defaults(func=cmd_run, once=True)

    pl = sub.add_parser("list", help="preview sessions and the titles rename would set")
    _add_common(pl)
    pl.add_argument("--limit", type=_nonnegative_int, default=40, help="max rows per tool")
    pl.add_argument("--json", action="store_true", help="output JSON instead of a table")
    pl.set_defaults(func=cmd_list, dry_run=True)

    psr = sub.add_parser(
        "search", help="find sessions across all tools by title (or --content)"
    )
    psr.add_argument("query", type=_nonblank, help="text to search for")
    psr.add_argument(
        "--content", action="store_true", help="also search message text (slower)"
    )
    psr.add_argument(
        "--tool",
        action="append",
        choices=config_mod.ALL_TOOLS,
        help="limit to specific tool(s); repeatable",
    )
    psr.add_argument(
        "--days",
        type=_nonnegative_int,
        default=90,
        help="how far back to search (default: 90, 0 = all)",
    )
    psr.add_argument("--limit", type=_nonnegative_int, default=30, help="max results to show")
    psr.add_argument("--json", action="store_true", help="output JSON instead of a table")
    psr.add_argument("-v", "--verbose", action="store_true", help="verbose logging")
    psr.set_defaults(func=cmd_search)

    pstat = sub.add_parser("stats", help="overview of your sessions across all tools")
    pstat.add_argument(
        "--tool",
        action="append",
        choices=config_mod.ALL_TOOLS,
        help="limit to specific tool(s); repeatable",
    )
    pstat.add_argument(
        "--days", type=_nonnegative_int, default=0, help="limit to last N days (0 = all)"
    )
    pstat.add_argument("--json", action="store_true", help="output JSON instead of a table")
    pstat.add_argument("-v", "--verbose", action="store_true", help="verbose logging")
    pstat.set_defaults(func=cmd_stats)

    ps = sub.add_parser("status", help="show config, detected tools and daemon status")
    ps.add_argument("--json", action="store_true", help="output JSON instead of text")
    ps.set_defaults(func=cmd_status)

    pc = sub.add_parser("config", help="create/show the config file")
    pc.add_argument("--path", action="store_true", help="print the config path only")
    pc.set_defaults(func=cmd_config)

    pi = sub.add_parser("install", help="install the background service")
    pi.set_defaults(func=cmd_install)

    pu = sub.add_parser("uninstall", help="remove the background service")
    pu.set_defaults(func=cmd_uninstall)

    return p


_DEFAULTS = {
    "once": False,
    "interval": None,
    "dry_run": False,
    "historical": False,
    "session": None,
    "idle": None,
    "namer": None,
    "tool": None,
    "max_age_days": None,
    "verbose": False,
    "limit": 40,
    "path": False,
    "json": False,
    "all": False,
}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "cmd", None):
        parser.print_help()
        return 0
    if args.cmd == "run" and not args.once and (args.historical or args.all):
        flags = " ".join(
            flag for flag, enabled in (("--historical", args.historical), ("--all", args.all))
            if enabled
        )
        parser.error(
            f"{flags} can only be used for a single pass; use `rename once {flags}` "
            "or add --once to rename run"
        )
    for attr, default in _DEFAULTS.items():
        if not hasattr(args, attr):
            setattr(args, attr, default)
    util.set_verbose(args.verbose)
    try:
        return args.func(args) or 0
    except (OSError, UnicodeError, InvalidStateError) as exc:
        util.log(f"{args.cmd} failed: {exc}", level="error")
        return 1
    except KeyboardInterrupt:
        return 130
    finally:
        util.set_verbose(False)


if __name__ == "__main__":
    raise SystemExit(main())
