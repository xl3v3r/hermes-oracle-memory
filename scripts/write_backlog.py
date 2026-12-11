#!/usr/bin/env python3
"""The local write backlog of the Oracle memory provider, from a shell.

A turn, session or skill-use row the provider could not write is kept in
<Hermes home>/oracle_backlog/backlog.db, and the provider writes it again on
its own once writes work. This script shows what is waiting there, writes it
now, or empties the store.

    python3 scripts/write_backlog.py [--home DIR] list
    python3 scripts/write_backlog.py [--env-file FILE] replay [--parked] [--apply]
    python3 scripts/write_backlog.py clear [--parked] [--apply]

list only reads the store and needs no database. replay and clear say what
they would do and change nothing unless --apply is given. replay --apply
connects with the settings in the environment (or --env-file) and writes the
rows through the provider, under the rules the provider follows on its own:
only rows of the scope this shell session has, each with the values it was
kept with, an id already stored counting as done. --parked takes the parked
rows as well (replay) or only those (clear).

The output names rows by kind, id and session. It never carries a row's
text, its scope or an error text. Exit 0 on success, 1 when the store or the
database cannot be used, 2 on bad usage.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Any

try:  # helpers shared by the scripts (scripts/_common.py)
    from . import _common as common
except ImportError:  # run as a script, or imported with this directory on sys.path
    import _common as common  # type: ignore[no-redef]

SESSION = "write-backlog"
# The scope of a shell session is the operator's: with scoping on it is the
# scope named global, with scoping off it is no scope at all.
PLATFORM = "cli"


def _stamp(epoch: Any) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(epoch)))


def _age(seconds: float) -> str:
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days}d{hours}h"
    if hours:
        return f"{hours}h{minutes}m"
    return f"{minutes}m" if minutes else f"{seconds}s"


def summary(rows: list[dict[str, Any]], now: float | None = None) -> dict[str, Any]:
    """Counts over the listing of a store. No row text is in *rows* at all."""
    now = time.time() if now is None else now
    waiting = [r for r in rows if not r["parked"]]
    kept = [float(r["kept_at"]) for r in rows]
    return {
        "rows": len(rows),
        "waiting": len(waiting),
        "parked": len(rows) - len(waiting),
        "bytes": sum(int(r["bytes"]) for r in rows),
        "by_kind": dict(sorted(Counter(str(r["kind"]) for r in rows).items())),
        "by_scope": {
            "without a scope": sum(1 for r in rows if not r["scoped"]),
            "with a scope": sum(1 for r in rows if r["scoped"]),
        },
        "by_error": dict(
            sorted(
                Counter(
                    str(r["replay_error"] or r["error_code"] or r["reason"])
                    for r in rows
                ).items()
            )
        ),
        "oldest_kept": _stamp(min(kept)) if kept else None,
        "newest_kept": _stamp(max(kept)) if kept else None,
        "oldest_age": _age(now - min(kept)) if kept else None,
    }


def _row_line(row: dict[str, Any], now: float) -> str:
    fields = [
        f"kind={row['kind']}",
        f"memory_id={row['memory_id']}",
        f"session={row['session_id']}",
        f"scope={'yes' if row['scoped'] else 'no'}",
        f"kept={_stamp(row['kept_at'])}",
        f"age={_age(now - float(row['kept_at']))}",
        f"error={row['replay_error'] or row['error_code'] or row['reason']}",
        f"attempts={row['attempts']}",
        f"parked={'yes' if row['parked'] else 'no'}",
    ]
    return "  " + " ".join(fields)


def _print_list(path: Path, rows: list[dict[str, Any]], as_json: bool) -> None:
    now = time.time()
    counts = summary(rows, now)
    if as_json:
        print(json.dumps({"store": str(path), **counts, "entries": rows}, indent=2))
        return
    print(f"Store: {path}")
    print(
        f"Rows waiting: {counts['waiting']}, parked: {counts['parked']}, bytes: {counts['bytes']}"
    )
    if not rows:
        return
    for title, key in (
        ("By kind", "by_kind"),
        ("By scope", "by_scope"),
        ("By error", "by_error"),
    ):
        print(
            f"{title}: "
            + ", ".join(f"{name}={count}" for name, count in counts[key].items())
        )
    print(
        f"Oldest kept: {counts['oldest_kept']} ({counts['oldest_age']} ago); newest: {counts['newest_kept']}"
    )
    print("Rows (oldest first):")
    for row in rows:
        print(_row_line(row, now))


def _own_scope(plugin: Any) -> tuple[str | None, str]:
    """The scope a provider started by this script has, and its name for the
    output. Derived as the provider derives it; no database is contacted."""
    derived = plugin._derive_scope(
        plugin._setting("HERMES_ORACLE_SCOPE_MODE"), {"platform": PLATFORM}
    )
    if derived.error:
        raise RuntimeError(derived.error)
    return derived.scope, (
        "scoping off" if derived.scope is None else f"scope {derived.scope}"
    )


def _start_provider(plugin: Any, home: Path) -> Any:
    """A provider of the profile at *home*, initialized as a shell session.
    initialize() wakes the background writer, which writes the kept rows."""
    provider = plugin.OracleMemoryProvider()
    provider.initialize(SESSION, hermes_home=str(home), platform=PLATFORM)
    return provider


def _replay(plugin: Any, store: Any, home: Path, args: argparse.Namespace) -> int:
    scope, scope_name = _own_scope(plugin)
    waiting, parked = store.count(scope), store.count(scope, parked=True)
    others = len(store.listing()) - waiting - parked
    take = waiting + (parked if args.parked else 0)
    if others:
        print(
            f"{others} row(s) belong to another scope: only a provider of that scope writes them."
        )
    if not args.apply:
        print(
            f"Dry run ({scope_name}): {take} row(s) would be written again"
            + (
                f", {parked} of them parked"
                if args.parked
                else f"; {parked} parked row(s) stay (--parked)"
            )
            + ". Nothing was changed. Run again with --apply."
        )
        return 0
    common.load_env(args.env_file)
    if args.parked:
        store.unpark(scope)
    provider = _start_provider(plugin, home)
    try:
        if provider._pool is None:
            print(
                f"No database connection: {provider._init_error or 'provider not initialized'}",
                file=sys.stderr,
            )
            return 1
        provider._write_queue.join()
        finished = provider._backlog_idle.wait(args.wait)
        counts = provider._backlog_health()
    finally:
        provider.shutdown()
    left, left_parked = store.count(scope), store.count(scope, parked=True)
    print(
        f"Written again: {counts['written_again']}; found already stored: {counts['already_stored']}; "
        f"still waiting ({scope_name}): {left}; parked: {left_parked}."
    )
    if not finished:
        print(
            f"Stopped waiting after {args.wait:g}s; the provider goes on writing the rest when it next runs."
        )
    elif left:
        print(
            "Rows are still waiting: a transient database error stopped the pass, or a row failed and "
            "will be tried again. The log says which."
        )
    return 0


def _clear(store: Any, args: argparse.Namespace) -> int:
    rows = store.listing()
    count = sum(1 for r in rows if r["parked"]) if args.parked else len(rows)
    what = "parked row(s)" if args.parked else "row(s)"
    if not args.apply:
        print(
            f"Dry run: {count} {what} would be deleted from the store, unwritten. "
            "Nothing was changed. Run again with --apply."
        )
        return 0
    deleted = store.clear(parked_only=args.parked)
    print(
        f"Deleted {deleted} {what} from the store. They were not written to the database."
    )
    return 0


def run(args: argparse.Namespace) -> int:
    plugin = common.load_plugin()
    home = Path(args.home).expanduser() if args.home else common.hermes_home()
    path = plugin._backlog_file(home)
    store = plugin._WriteBacklog(path)
    try:
        if not store.exists():
            print(
                f"Store: {path}\nNo store file: no row was ever kept for this profile."
            )
            return 0
        if args.command == "list":
            _print_list(path, store.listing(), args.json)
            return 0
        if args.command == "replay":
            return _replay(plugin, store, home, args)
        return _clear(store, args)
    except plugin._BacklogUnavailable as e:
        print(f"The store cannot be used and is left as it is: {e}", file=sys.stderr)
        return 1
    except RuntimeError as e:
        print(str(e), file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Show, write again or empty the rows the Oracle memory provider kept because it could not "
        "write them (<Hermes home>/oracle_backlog/backlog.db)."
    )
    p.add_argument(
        "--home",
        default=None,
        help="the profile's Hermes home (default: the active one)",
    )
    p.add_argument(
        "--env-file",
        default=None,
        help="file with OCI_DB_* settings, read by replay --apply; nothing is read unless this is given",
    )
    sub = p.add_subparsers(dest="command", required=True)
    list_p = sub.add_parser(
        "list", help="what is in the store: counts and identifiers, never row text"
    )
    list_p.add_argument("--json", action="store_true", help="the same as JSON")
    replay_p = sub.add_parser(
        "replay", help="write the waiting rows now (dry run unless --apply)"
    )
    replay_p.add_argument(
        "--apply",
        action="store_true",
        help="connect and write; without it nothing changes",
    )
    replay_p.add_argument(
        "--parked", action="store_true", help="try the parked rows again as well"
    )
    replay_p.add_argument(
        "--wait",
        type=float,
        default=300.0,
        help="longest wait for the writes, in seconds (default 300)",
    )
    clear_p = sub.add_parser(
        "clear",
        help="delete rows from the store without writing them (dry run unless --apply)",
    )
    clear_p.add_argument(
        "--apply", action="store_true", help="delete; without it nothing changes"
    )
    clear_p.add_argument("--parked", action="store_true", help="only the parked rows")
    return run(p.parse_args(argv))


if __name__ == "__main__":
    sys.exit(main())
