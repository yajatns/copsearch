"""CLI entry point for copsearch."""

from __future__ import annotations

import argparse
import os
import shlex
import subprocess
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path

from copsearch.filters import filter_sessions
from copsearch.session import Session, load_sessions
from copsearch.tui import TUI

SUBCOMMANDS = {"view", "render", "index", "cache", "fork", "repair-forks", "search"}


def _throwaway_nudge(sessions: list[Session]) -> str | None:
    """One-line reminder if there are accumulated throw-away forks.

    Returns the message to print, or None if no nudge is warranted.
    Threshold: at least 3 throw-aways present.

    "Oldest" is measured by ``forked_at`` (falling back to ``created_at``),
    not ``updated_at`` — otherwise resuming an old throw-away would make it
    look newly created and understate cleanup pressure.
    """
    throws = [s for s in sessions if s.throwaway]
    if len(throws) < 3:
        return None

    def _fork_age(s: Session):
        return s.forked_at or s.created_at

    oldest_age = "?"
    with_age = [s for s in throws if _fork_age(s) is not None]
    if with_age:
        now = datetime.now(timezone.utc)
        oldest = min(with_age, key=_fork_age)
        delta = now - _fork_age(oldest)
        if delta.days > 30:
            oldest_age = f"{delta.days // 30}mo"
        elif delta.days > 0:
            oldest_age = f"{delta.days}d"
        else:
            hours = delta.seconds // 3600
            oldest_age = f"{hours}h" if hours > 0 else f"{delta.seconds // 60}m"
    return f"🗑️  {len(throws)} throw-away forks (oldest {oldest_age}) — copsearch -T to review"


def print_table(sessions: list[Session]) -> None:
    """Print sessions as a formatted table to stdout."""
    if not sessions:
        print("No sessions found.")
        return

    w_age = 5
    w_msgs = 4
    w_proj = max(len(s.project) for s in sessions[:50])
    w_proj = min(max(w_proj, 8), 20)
    w_branch = max((len(s.branch) for s in sessions[:50] if s.branch), default=6)
    w_branch = min(max(w_branch, 6), 30)

    hdr = (
        f"  {'Age':<{w_age}} {'Msgs':>{w_msgs}} "
        f"{'Project':<{w_proj}} {'Branch':<{w_branch}} Summary"
    )
    print(f"\033[1m{hdr}\033[0m")
    print("─" * min(len(hdr) + 30, 120))

    for s in sessions:
        indicator = "\033[32m●\033[0m" if s.is_active else " "
        age = s.age_str
        msgs = s.depth_str
        proj = s.project[:w_proj]
        br = (s.branch or "—")[:w_branch]
        summ = s.display_summary[:60]
        print(
            f"{indicator} {age:<{w_age}} {msgs:>{w_msgs}} "
            f"{proj:<{w_proj}} {br:<{w_branch}} {summ}"
        )

    active_count = sum(1 for s in sessions if s.is_active)
    suffix = f"  ({active_count} active)" if active_count else ""
    print(f"\n{len(sessions)} session(s){suffix}")


def main() -> None:
    """Main entry point."""
    # Force UTF-8 on stdout/stderr so unicode glyphs (─ ↳ 🗑️) don't crash
    # on Windows consoles defaulting to cp1252. Python 3.7+ supports this.
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if reconf is not None:
            try:
                reconf(encoding="utf-8")
            except Exception:
                pass

    # Subcommand mode: copsearch view <id>, copsearch render <id>, etc.
    # Anything else falls through to the legacy flag-only interface.
    if len(sys.argv) > 1 and sys.argv[1] in SUBCOMMANDS:
        return _dispatch_subcommand(sys.argv[1], sys.argv[2:])
    _legacy_main()


def _legacy_main() -> None:
    """Original flag-only interface — preserved for backward compatibility."""
    parser = argparse.ArgumentParser(
        prog="copsearch",
        description="Browse, filter, and resume GitHub Copilot CLI sessions.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=textwrap.dedent("""\
            examples:
              copsearch                          # interactive TUI
              copsearch --list                   # print all sessions
              copsearch --active                 # show only running sessions
              copsearch -p webapp                # filter by project
              copsearch -b 'feat/*'              # filter by branch glob
              copsearch --since 7d               # last 7 days
              copsearch -q "database migration"  # search in summaries/plans
              copsearch -p webapp --since 3d     # combined filters

              copsearch view <id>                # render a session in the terminal
              copsearch render <id>              # render a session as HTML
              copsearch fork <id>                # fork a session (throw-away by default)
              copsearch fork <id> --name "X"     # named persistent fork
              copsearch index --since 7d         # pre-warm the cache
              copsearch cache stats              # cache size + orphans
        """),
    )
    parser.add_argument("-l", "--list", action="store_true", help="Non-interactive table output")
    parser.add_argument("-p", "--project", default="", help="Filter by project name (substring)")
    parser.add_argument("-b", "--branch", default="", help="Filter by branch (glob pattern)")
    parser.add_argument("--since", default="", help="Filter by age (e.g. 7d, 24h, 2026-04-01)")
    parser.add_argument("-q", "--query", default="", help="Search summaries, plans, branches")
    parser.add_argument(
        "--id", default="", help="Print resume command for a specific session ID (prefix match)"
    )
    parser.add_argument(
        "-a", "--active", action="store_true", help="Show only active (running) sessions"
    )
    parser.add_argument(
        "-T", "--throwaway", action="store_true",
        help="Show only throw-away forks (sessions marked for cleanup)",
    )
    parser.add_argument(
        "-V", "--version", action="store_true", help="Print version and exit"
    )
    args = parser.parse_args()

    if args.version:
        from copsearch import __version__

        print(f"copsearch {__version__}")
        sys.exit(0)

    sessions = load_sessions()
    if not sessions:
        print("No sessions found in ~/.copilot/session-state/")
        sys.exit(1)

    # Quick ID lookup mode
    if args.id:
        matches = [s for s in sessions if s.id.startswith(args.id)]
        if not matches:
            print(f"No session matching ID prefix: {args.id}")
            sys.exit(1)
        s = matches[0]
        print(f"cd {s.cwd} && copilot --resume {s.id}")
        sys.exit(0)

    filtered = filter_sessions(
        sessions, args.project, args.branch, args.since, args.query,
        throwaway_only=args.throwaway,
    )
    if args.active:
        filtered = [s for s in filtered if s.is_active]

    has_any_filter = (
        args.project or args.branch or args.since or args.query
        or args.active or args.throwaway
    )

    nudge = _throwaway_nudge(sessions)

    if args.list or has_any_filter:
        # In scripted/filtered output we deliberately suppress the nudge —
        # it would be noise (and break tools parsing the table).
        print_table(filtered)
    else:
        # Pass into TUI as the initial status message; printing before
        # curses starts is invisible (curses wipes the screen on entry).
        tui = TUI(sessions, initial_message=nudge or "")
        tui.run()


# ── Subcommand dispatcher ────────────────────────────────────────────────────


def _dispatch_subcommand(cmd: str, argv: list[str]) -> None:
    if cmd == "view":
        return _cmd_view(argv)
    if cmd == "render":
        return _cmd_render(argv)
    if cmd == "index":
        return _cmd_index(argv)
    if cmd == "cache":
        return _cmd_cache(argv)
    if cmd == "fork":
        return _cmd_fork(argv)
    if cmd == "repair-forks":
        return _cmd_repair_forks(argv)
    if cmd == "search":
        return _cmd_search(argv)
    print(f"Unknown subcommand: {cmd}", file=sys.stderr)
    sys.exit(2)


def _cmd_repair_forks(argv: list[str]) -> None:
    """Backfill .copsearch.json sidecars for sessions whose fork markers were
    wiped by Copilot CLI rewriting workspace.yaml."""
    parser = argparse.ArgumentParser(
        prog="copsearch repair-forks",
        description=(
            "Scan ~/.copilot/session-state for sessions whose first event "
            "carries a different sessionId than their directory name "
            "(unmistakable fingerprint of a fork) and write a sidecar "
            "pinning forked_from. Idempotent; sessions that already have a "
            "sidecar are skipped."
        ),
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Report what would be changed without writing sidecars",
    )
    args = parser.parse_args(argv)

    from copsearch.session import DEFAULT_SESSION_DIR, _infer_forked_from
    from copsearch.sidecar import read_sidecar, update_sidecar

    base = DEFAULT_SESSION_DIR
    if not base.exists():
        print(f"No session directory: {base}")
        return

    fixed = skipped = examined = 0
    for d in sorted(base.iterdir()):
        if not d.is_dir():
            continue
        if d.name.startswith(".fork-") and d.name.endswith(".tmp"):
            continue
        ws = d / "workspace.yaml"
        if not ws.exists():
            continue
        examined += 1
        sidecar = read_sidecar(d)
        if sidecar.get("forked_from"):
            continue
        inferred = _infer_forked_from(d, d.name)
        if not inferred:
            continue
        skipped += 1
        if args.dry_run:
            print(f"would repair {d.name[:12]} → forked_from={inferred[:12]}")
            continue
        ok = update_sidecar(d, forked_from=inferred)
        if ok:
            fixed += 1
            print(f"repaired   {d.name[:12]} → forked_from={inferred[:12]}")
        else:
            print(f"failed     {d.name[:12]}", file=sys.stderr)

    if args.dry_run:
        print(f"\nExamined {examined} sessions; {skipped} would be repaired.")
    else:
        print(f"\nExamined {examined} sessions; repaired {fixed}.")


def _resolve_session(id_prefix: str) -> Session:
    """Look up a session by ID prefix. Exit with a helpful error if not found."""
    sessions = load_sessions()
    if not sessions:
        print("No sessions found in ~/.copilot/session-state/", file=sys.stderr)
        sys.exit(1)
    matches = [s for s in sessions if s.id.startswith(id_prefix)]
    if not matches:
        print(f"No session matching ID prefix: {id_prefix}", file=sys.stderr)
        sys.exit(1)
    if len(matches) > 1:
        print(
            f"Ambiguous prefix '{id_prefix}' — matches {len(matches)} sessions:",
            file=sys.stderr,
        )
        for m in matches[:10]:
            print(f"  {m.id}  {m.display_summary[:60]}", file=sys.stderr)
        sys.exit(1)
    return matches[0]


# ── view subcommand ──────────────────────────────────────────────────────────


def _cmd_view(argv: list[str]) -> None:
    """copsearch view <id> — render a session as ANSI text in the terminal."""
    parser = argparse.ArgumentParser(
        prog="copsearch view",
        description="Render a Copilot session as ANSI-colored text in the terminal.",
    )
    parser.add_argument("id", help="Session ID (or unique prefix)")
    parser.add_argument(
        "--tools",
        choices=["none", "brief", "full"],
        default="brief",
        help="Tool-call detail level (default: brief)",
    )
    parser.add_argument(
        "--max-output",
        type=int,
        default=0,
        metavar="N",
        help="Cap each tool result to N lines (0 = unlimited, default)",
    )
    parser.add_argument(
        "--turn",
        type=int,
        default=None,
        metavar="N",
        help="Only show user turn N and its assistant response",
    )
    parser.add_argument(
        "--grep", default="", metavar="PATTERN", help="Filter to turns matching pattern"
    )
    parser.add_argument(
        "--no-system", action="store_true", help="Hide session-start/skill/shutdown markers"
    )
    parser.add_argument("--plain", action="store_true", help="Disable ANSI colors")
    parser.add_argument(
        "--no-pager",
        action="store_true",
        help="Skip the interactive viewer and dump rendered text to stdout",
    )
    parser.add_argument(
        "--less",
        action="store_true",
        help="Use $PAGER (less) instead of the built-in interactive viewer",
    )
    parser.add_argument(
        "--no-cache", action="store_true", help="Force re-parse, don't read or write the cache"
    )
    parser.add_argument(
        "-w",
        "--width",
        type=int,
        default=0,
        help="Terminal width (default: autodetect)",
    )
    args = parser.parse_args(argv)

    from copsearch import cache as cache_mod
    from copsearch.render_cli import RenderOptions, detect_color_support, iter_lines

    session = _resolve_session(args.id)
    ns = cache_mod.get(session, use_cache=not args.no_cache)

    use_color = (not args.plain) and detect_color_support(sys.stdout)
    opts = RenderOptions(
        color=use_color,
        tools=args.tools,
        max_output_lines=args.max_output,
        only_turn=args.turn,
        grep=args.grep,
        show_system_events=not args.no_system,
        width=args.width,
    )

    if args.no_pager or not sys.stdout.isatty():
        for line in iter_lines(ns, opts):
            print(line)
        return

    if args.less:
        _print_via_pager(iter_lines(ns, opts))
        return

    # Default: interactive curses viewer with persistent help bar.
    from copsearch.view_tui import view_in_curses

    view_in_curses(ns, opts)


def _print_via_pager(lines) -> None:
    """Pipe lines into ``$PAGER`` (or ``less -R``). Falls back to direct print."""
    pager = os.environ.get("PAGER") or "less"
    # Use shell-style splitting so quoted args and paths-with-spaces survive,
    # e.g. ``PAGER='bat --paging=always --style="numbers"'``.
    try:
        pager_argv = shlex.split(pager)
    except ValueError:
        # Malformed quoting — fall back to naive split.
        pager_argv = pager.split()
    pager_basename = os.path.basename(pager_argv[0]) if pager_argv else ""
    if pager_basename == "less":
        # -R: pass ANSI through. -F: quit if output fits one screen.
        # -X: don't init/deinit. -K: handle Ctrl-C cleanly.
        # Don't add flags the user already set themselves.
        existing_short = "".join(
            a for a in pager_argv[1:]
            if a.startswith("-") and not a.startswith("--")
        )
        for flag in ("-R", "-F", "-X"):
            if flag[1] not in existing_short:
                pager_argv.append(flag)
    try:
        proc = subprocess.Popen(
            pager_argv,
            stdin=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
    except (OSError, FileNotFoundError):
        for line in lines:
            print(line)
        return
    # try/finally so an exception in ``lines`` (the generator) doesn't leave
    # the pager as a zombie. We must always close stdin and wait().
    try:
        assert proc.stdin is not None
        for line in lines:
            try:
                proc.stdin.write(line + "\n")
            except (BrokenPipeError, OSError):
                # User pressed q before we finished writing — stop sending.
                break
    finally:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        proc.wait()


# ── render subcommand (HTML) ─────────────────────────────────────────────────


def _cmd_render(argv: list[str]) -> None:
    """copsearch render <id> — write the session as a self-contained HTML file."""
    parser = argparse.ArgumentParser(
        prog="copsearch render",
        description="Render a Copilot session as a self-contained HTML file.",
    )
    parser.add_argument("id", help="Session ID (or unique prefix)")
    parser.add_argument(
        "-o",
        "--output",
        default="",
        metavar="PATH",
        help="Output file (default: ~/.copsearch/renders/<id>.html)",
    )
    parser.add_argument(
        "--no-open", action="store_true", help="Don't try to open the file in a browser"
    )
    parser.add_argument(
        "--no-cache", action="store_true", help="Force re-parse, don't read or write the cache"
    )
    parser.add_argument(
        "--print", dest="to_stdout", action="store_true", help="Write HTML to stdout instead"
    )
    args = parser.parse_args(argv)

    from copsearch import cache as cache_mod
    from copsearch.render_html import render_html

    session = _resolve_session(args.id)
    ns = cache_mod.get(session, use_cache=not args.no_cache)
    html = render_html(ns)

    if args.to_stdout:
        sys.stdout.write(html)
        return

    if args.output:
        out_path = Path(args.output).expanduser().resolve()
    else:
        out_path = Path.home() / ".copsearch" / "renders" / f"{session.id}.html"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    # Atomic write: a render-in-progress shouldn't leave a half-written
    # file on disk. The browser may be holding the previous version open;
    # we want either the old or the new, never a partial.
    tmp_path = out_path.with_suffix(out_path.suffix + ".tmp")
    tmp_path.write_text(html, encoding="utf-8")
    os.replace(tmp_path, out_path)
    print(f"Wrote {out_path}")

    if not args.no_open:
        _open_in_browser(out_path)


def _open_in_browser(path: Path) -> None:
    """Open ``path`` in the user's default browser. Best effort; never raises."""
    try:
        if sys.platform == "darwin":
            subprocess.run(["open", str(path)], check=False)
        elif sys.platform == "win32":
            os.startfile(str(path))  # type: ignore[attr-defined]
        else:
            subprocess.run(["xdg-open", str(path)], check=False)
    except (OSError, FileNotFoundError):
        pass


# ── index subcommand ─────────────────────────────────────────────────────────


def _cmd_index(argv: list[str]) -> None:
    """copsearch index [<id> | --all | --since 7d] — pre-warm the normalize cache."""
    parser = argparse.ArgumentParser(
        prog="copsearch index",
        description="Pre-normalize one or more sessions into the cache.",
    )
    parser.add_argument("id", nargs="?", default="", help="Session ID prefix to index (optional)")
    parser.add_argument("--all", action="store_true", help="Index every idle session on disk")
    parser.add_argument(
        "--since", default="", help="Only index sessions updated within this window (e.g. 7d)"
    )
    parser.add_argument("--force", action="store_true", help="Re-index even if cache is fresh")
    parser.add_argument("-q", "--quiet", action="store_true", help="No per-session output")
    args = parser.parse_args(argv)

    from copsearch import cache as cache_mod

    if args.id:
        session = _resolve_session(args.id)
        targets = [session]
    else:
        sessions = load_sessions()
        if args.since:
            sessions = filter_sessions(sessions, since=args.since)
        if not args.all and not args.since:
            print(
                "Specify a session ID, --all, or --since <window>. "
                "Refusing to index everything implicitly.",
                file=sys.stderr,
            )
            sys.exit(2)
        targets = sessions

    indexed = 0
    skipped_active = 0
    skipped_fresh = 0
    skipped_no_events = 0
    for s in targets:
        if s.is_active:
            skipped_active += 1
            if not args.quiet:
                print(f"  skip (active):  {s.id[:8]}  {s.display_summary[:50]}")
            continue
        events_path = s.session_dir / "events.jsonl"
        if not events_path.exists():
            skipped_no_events += 1
            continue
        if not args.force and cache_mod.is_fresh(s):
            skipped_fresh += 1
            if not args.quiet:
                print(f"  skip (fresh):   {s.id[:8]}  {s.display_summary[:50]}")
            continue
        ns = cache_mod.get(s, use_cache=False)  # parse from disk...
        cache_mod.store(s, ns)  # ...then write cache
        indexed += 1
        if not args.quiet:
            print(f"  indexed:        {s.id[:8]}  {len(ns.turns)} turns  {s.display_summary[:40]}")

    print(
        f"\nIndexed {indexed} session(s)."
        f"  {skipped_fresh} already fresh."
        f"  {skipped_active} active."
        f"  {skipped_no_events} without events."
    )


# ── cache subcommand ─────────────────────────────────────────────────────────


def _cmd_cache(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(
        prog="copsearch cache",
        description="Inspect or clean the on-disk normalize cache.",
    )
    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("stats", help="Show cache size and orphan count")

    p_clear = sub.add_parser("clear", help="Delete cache entries")
    p_clear.add_argument("--id", default="", help="Clear just this session's cache")
    p_clear.add_argument(
        "--orphans", action="store_true", help="Clear caches whose source session is gone"
    )
    p_clear.add_argument("--yes", action="store_true", help="Skip confirmation prompt")

    args = parser.parse_args(argv)

    from copsearch import cache as cache_mod

    if args.action == "stats":
        sessions = load_sessions()
        st = cache_mod.stats(sessions=sessions)
        print(f"Cache directory: {st.cache_dir}")
        print(f"Entries:         {st.entries}")
        print(f"Total size:      {_humanize_bytes(st.total_bytes)}")
        if st.orphan_ids:
            print(f"Orphan entries:  {len(st.orphan_ids)} (source session deleted)")
            for oid in st.orphan_ids[:10]:
                print(f"  {oid}")
            if len(st.orphan_ids) > 10:
                print(f"  … and {len(st.orphan_ids) - 10} more")
            print("\nRun 'copsearch cache clear --orphans' to remove them.")
        return

    if args.action == "clear":
        if args.id:
            full_id = _resolve_cached_id(args.id, cache_mod)
            removed = cache_mod.clear(session_id=full_id)
            print(f"Removed {removed} cache entr{'y' if removed == 1 else 'ies'}.")
            return
        if args.orphans:
            sessions = load_sessions()
            removed = cache_mod.clear(orphans_only=True, sessions=sessions)
            print(f"Removed {removed} orphan{'' if removed == 1 else 's'}.")
            return
        if not args.yes:
            try:
                resp = input(
                    f"Wipe entire cache at {cache_mod.DEFAULT_CACHE_DIR}? [y/N] "
                ).strip().lower()
            except (EOFError, KeyboardInterrupt):
                print("\nCancelled.")
                return
            if resp not in ("y", "yes"):
                print("Cancelled.")
                return
        removed = cache_mod.clear()
        print(f"Removed {removed} cache entr{'y' if removed == 1 else 'ies'}.")


def _resolve_cached_id(id_prefix: str, cache_mod) -> str:
    """Resolve ``id_prefix`` to a full session ID against existing cache entries.

    Mirrors the prefix-matching behaviour the rest of the CLI offers (``--id``,
    ``view``, ``render``) so ``copsearch cache clear --id 884bb`` works.
    Returns the original prefix if nothing in the cache directory matches —
    the underlying ``clear()`` will then no-op (no cache entry removed).
    """
    base = cache_mod.DEFAULT_CACHE_DIR
    if not base.exists():
        return id_prefix
    matches = [
        d.name for d in base.iterdir()
        if d.is_dir() and d.name.startswith(id_prefix)
    ]
    if not matches:
        return id_prefix
    if len(matches) > 1:
        print(
            f"Ambiguous prefix '{id_prefix}' — matches {len(matches)} cached sessions:",
            file=sys.stderr,
        )
        for m in matches[:10]:
            print(f"  {m}", file=sys.stderr)
        sys.exit(1)
    return matches[0]


def _humanize_bytes(n: int) -> str:
    units = ["B", "KB", "MB", "GB"]
    val = float(n)
    for unit in units:
        if val < 1024:
            return f"{val:.1f} {unit}"
        val /= 1024
    return f"{val:.1f} TB"


# ── fork subcommand ──────────────────────────────────────────────────────────


def _cmd_fork(argv: list[str]) -> None:
    """copsearch fork <id> — clone a session into a fresh UUID."""
    parser = argparse.ArgumentParser(
        prog="copsearch fork",
        description=(
            "Fork a Copilot session: copy events + artifacts into a new "
            "session directory with a fresh UUID. The source is untouched."
        ),
        epilog=textwrap.dedent("""\
            examples:
              copsearch fork 3910a1c3                   # quick fork (throw-away)
              copsearch fork 3910a1c3 --name "Try X"    # named persistent fork
              copsearch fork 3910a1c3 --keep            # persistent without a name
              copsearch fork 3910a1c3 --resume          # fork and launch copilot
              copsearch fork 3910a1c3 --json            # machine-readable output
        """),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("id", help="Source session ID (or unique prefix)")
    parser.add_argument("--name", default=None, help="Name the fork (implies --keep)")
    parser.add_argument(
        "--keep", action="store_true",
        help="Persistent fork (default: throw-away unless --name is given)",
    )
    parser.add_argument(
        "--throwaway", action="store_true",
        help="Force throw-away even if --name is given",
    )
    parser.add_argument(
        "--resume", action="store_true",
        help="After forking, exec `copilot --resume=<new-id>` in this terminal",
    )
    parser.add_argument(
        "--json", action="store_true", help="Print result as JSON",
    )
    args = parser.parse_args(argv)

    from copsearch.fork import ForkError, fork_session

    src = _resolve_session(args.id)

    # Default rule: throw-away unless --keep or --name is given.
    if args.throwaway:
        throwaway = True
    elif args.keep or args.name:
        throwaway = False
    else:
        throwaway = True

    try:
        new_dir = fork_session(
            src.session_dir, name=args.name, throwaway=throwaway,
        )
    except ForkError as exc:
        print(f"Fork failed: {exc}", file=sys.stderr)
        sys.exit(1)

    new_id = new_dir.name
    if args.json:
        import json
        print(json.dumps({
            "new_id": new_id,
            "new_dir": str(new_dir),
            "source_id": src.id,
            "throwaway": throwaway,
            "name": args.name,
        }))
    else:
        marker = "🗑️  " if throwaway else ""
        print(f"{marker}Forked {src.id[:12]} → {new_id}")
        print(f"  Resume: copilot --resume={new_id}")

    if args.resume:
        # Match TUI._resume_session: chdir to the session's cwd so the
        # resumed copilot sees the same working directory as the source
        # (workspace.yaml carries the source cwd verbatim). Fall back to
        # $HOME if the directory is gone / inaccessible so we never leave
        # the user stranded in a deleted dir.
        target = src.cwd
        home_dir = os.path.expanduser("~")
        try:
            os.chdir(target)
        except (FileNotFoundError, NotADirectoryError, PermissionError, OSError) as exc:
            print(
                f"⚠ Cannot enter {target} ({exc}); resuming from {home_dir}",
                file=sys.stderr,
            )
            os.chdir(home_dir)
        os.execvp("copilot", ["copilot", f"--resume={new_id}"])


# ── search subcommand ───────────────────────────────────────────────────────


def _cmd_search(argv: list[str]) -> None:
    """copsearch search <query> | --rebuild | --stats | --vacuum

    Manage the SQLite FTS5 full-text index over session conversations.

    Without flags, runs a one-shot search and prints session ids ranked by
    BM25 relevance. ``--rebuild`` wipes and re-indexes; ``--stats`` shows
    size; ``--vacuum`` drops rows for sessions that no longer exist on disk.
    """
    parser = argparse.ArgumentParser(
        prog="copsearch search",
        description="Manage / query the full-text search index.",
    )
    parser.add_argument("query", nargs="?", default="", help="Search terms")
    parser.add_argument(
        "--rebuild", action="store_true", help="Wipe and re-index every session"
    )
    parser.add_argument(
        "--refresh", action="store_true",
        help="Index any stale or missing sessions (cheap, default for normal use)",
    )
    parser.add_argument("--stats", action="store_true", help="Show index size and freshness")
    parser.add_argument(
        "--vacuum", action="store_true",
        help="Garbage-collect rows for sessions no longer on disk",
    )
    parser.add_argument("--limit", type=int, default=20, help="Max search results")
    parser.add_argument("-q", "--quiet", action="store_true", help="No progress output")
    args = parser.parse_args(argv)

    from copsearch.search_index import SearchIndex, refresh_index

    index = SearchIndex()
    sessions = load_sessions()
    by_id = {s.id: s for s in sessions}

    if args.rebuild:
        print(f"Rebuilding index over {len(sessions)} session(s)…")
        total = index.rebuild(sessions)
        print(f"Indexed {total} messages.")
        return

    if args.refresh:
        def cb(done: int, total: int, sid: str) -> None:
            if not args.quiet:
                s = by_id.get(sid)
                summary = s.display_summary[:50] if s else ""
                print(f"  [{done}/{total}] {sid[:8]}  {summary}")
        n = refresh_index(sessions, index, progress_cb=cb)
        print(f"Refreshed {n} session(s).")
        return

    if args.vacuum:
        removed = index.gc(s.id for s in sessions)
        print(f"Removed {removed} orphan session(s) from index.")
        return

    if args.stats:
        st = index.stats(sessions)
        print(f"Index database: {st.db_path}")
        print(f"Sessions indexed: {st.sessions}")
        print(f"Messages indexed: {st.messages}")
        print(f"Database size:    {_humanize_bytes(st.db_bytes)}")
        print(f"Stale sessions:   {st.stale_sessions} (need re-index)")
        return

    if not args.query:
        parser.print_help()
        return

    # One-shot search: ensure freshness first so results aren't stale.
    refresh_index(sessions, index)
    hits = index.search(args.query, limit=args.limit)
    if not hits:
        print("No results.")
        return
    for sid in hits:
        s = by_id.get(sid)
        if s is None:
            continue
        when = s.updated_at.strftime("%Y-%m-%d %H:%M") if s.updated_at else "—"
        print(f"  {sid[:8]}  {when}  {s.project[:20]:20s}  {s.display_summary[:60]}")


if __name__ == "__main__":
    main()
