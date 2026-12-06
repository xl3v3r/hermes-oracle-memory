#!/usr/bin/env python3
"""Audit local Hermes session state for Oracle memory writes that never landed.

Reads the local state.db (sessions + messages tables) and never writes to it.
The optional Oracle cross-check (--check-live) issues read-only SELECTs.
Recovery is a plan, not an action: the script prints the exact oracle_add
calls to re-run, and nothing executes until a human confirms each one.

The failure signatures come from what was actually observed in the field
(issues #40/#42): DPY-4005 pool timeouts arriving in bursts, uncoded
provider-state errors ("pool/provider not initialized"), ORA-* codes
(including ORA-04036), embedding-model failures, and the plugin's own
drop warnings for background inserts and skill-lifecycle events.

Usage:
    python3 audit_write_gaps.py                     # offline scan + report
    python3 audit_write_gaps.py --format json       # machine-readable output
    python3 audit_write_gaps.py --db /path/state.db # custom state.db
    python3 audit_write_gaps.py --check-live        # verify memory_ids in Oracle
    python3 audit_write_gaps.py --output report.txt # save the report to a file
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timezone
from typing import Any

# Oracle functions that write to memory (oracle_sync kept for deployments
# whose transcripts predate the current tool set).
WRITE_FUNCTIONS = {
    "oracle_add", "oracle_update", "oracle_chunk", "oracle_delete",
    "oracle_import", "oracle_sync",
}
READ_FUNCTIONS = {"oracle_get", "oracle_search"}

DEFAULT_TABLE = "hermes_agent_memory"

# (label, pattern) for every failure signature worth reporting. Order does
# not matter; a message may carry several labels.
FAILURE_SIGNATURES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ora-error", re.compile(r"\bORA-\d{4,5}\b")),
    ("dpy-driver-error", re.compile(r"\bDPY-\d{4,5}\b")),
    ("provider-state-error", re.compile(
        r"(?i)(pool|provider|connection pool) not initialized|oracle (is )?not (initialized|available)")),
    ("background-insert-dropped", re.compile(r"(?i)background insert (dropped|failed)")),
    ("lifecycle-event-dropped", re.compile(r"(?i)on_skill_lifecycle: dropping")),
    ("embedding-failure", re.compile(r"(?i)onnx[^.\n]{0,80}(fail|unavailable|mark)")),
    ("write-loss-counter", re.compile(r"(?i)write_drops|write_failures")),
)

# A write call quoted in prose (assistant/user text) rather than executed as
# a tool call -- e.g. swallowed by context compaction between plan and act.
PROSE_CALL_RE = re.compile(
    r"oracle_(add|update|chunk|delete|import|sync)\s*\(([^)]{0,2000})",
    re.IGNORECASE | re.DOTALL,
)
MEMORY_ID_IN_PROSE_RE = re.compile(r"memory_id[\"'\s:=]+[\"']?([A-Za-z0-9_.:@/-]{2,128})")


def _as_epoch(value: Any) -> float | None:
    """Normalize a state.db timestamp (epoch number or ISO string) to epoch seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _fmt_ts(epoch: float | None) -> str:
    if not epoch:
        return "unknown"
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def default_db_path() -> str:
    home = os.environ.get("HERMES_HOME")
    if home:
        return os.path.join(os.path.expanduser(home), "state.db")
    return os.path.expanduser("~/.hermes/state.db")


def open_state_db(db_path: str) -> sqlite3.Connection:
    path = os.path.expanduser(db_path)
    if not os.path.exists(path):
        print(f"ERROR: state.db not found at {path}", file=sys.stderr)
        sys.exit(1)
    # read-only URI: the audit must never modify the session store
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _row_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def fetch_sessions(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        cur = conn.execute("SELECT * FROM sessions ORDER BY started_at DESC")
        return [_row_dict(r) for r in cur.fetchall()]
    except sqlite3.Error as e:
        print(f"WARN: cannot read sessions table ({e}); continuing with messages only", file=sys.stderr)
        return []


def fetch_messages(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        cur = conn.execute(
            "SELECT * FROM messages ORDER BY timestamp ASC"
        )
        return [_row_dict(r) for r in cur.fetchall()]
    except sqlite3.Error as e:
        print(f"ERROR: cannot read messages table: {e}", file=sys.stderr)
        sys.exit(1)


def parse_tool_calls(tool_calls_json: Any) -> list[dict[str, Any]]:
    """Parse a messages.tool_calls JSON blob into oracle-related calls."""
    if not tool_calls_json or tool_calls_json == "null":
        return []
    try:
        calls = json.loads(tool_calls_json) if isinstance(tool_calls_json, str) else tool_calls_json
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(calls, list):
        return []
    results = []
    for tc in calls:
        if not isinstance(tc, dict):
            continue
        func = tc.get("function")
        if not isinstance(func, dict):
            continue
        name = str(func.get("name") or "")
        if name not in WRITE_FUNCTIONS and name not in READ_FUNCTIONS:
            continue
        args_raw = func.get("arguments", "")
        args: dict[str, Any] = {}
        if isinstance(args_raw, str):
            try:
                parsed = json.loads(args_raw)
                args = parsed if isinstance(parsed, dict) else {"_raw": args_raw}
            except json.JSONDecodeError:
                args = {"_raw": args_raw}
        elif isinstance(args_raw, dict):
            args = args_raw
        results.append({
            "tool_call_id": str(tc.get("id") or ""),
            "function_name": name,
            "args": args,
            "is_write": name in WRITE_FUNCTIONS,
        })
    return results


def _extract_write_fields(args: dict[str, Any]) -> tuple[str | None, list[str], str]:
    memory_id = args.get("memory_id") or args.get("memory_id_") or args.get("memory_id__")
    content = args.get("content") or args.get("content_") or args.get("content__") or ""
    tags: list[str] = []
    raw_tags = args.get("tags", args.get("tags_", args.get("tags__")))
    if isinstance(raw_tags, list):
        tags = [str(t) for t in raw_tags]
    elif isinstance(raw_tags, str) and raw_tags.strip():
        tags = [raw_tags]
    if memory_id is None and "_raw" in args:
        m = MEMORY_ID_IN_PROSE_RE.search(str(args["_raw"]))
        if m:
            memory_id = m.group(1)
    if isinstance(memory_id, str) and len(memory_id) < 6:
        memory_id = None  # too short to be a real id; likely a parse artifact
    return memory_id, tags, str(content)


def collect_write_calls(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Oracle write tool calls from assistant messages, oldest first."""
    calls: list[dict[str, Any]] = []
    for msg in messages:
        role = str(msg.get("role") or "")
        if role != "assistant":
            continue
        active = msg.get("active")
        if active is not None and not int(active):
            continue  # superseded/hidden message: its calls never ran
        for call in parse_tool_calls(msg.get("tool_calls")):
            if not call["is_write"]:
                continue
            memory_id, tags, content = _extract_write_fields(call["args"])
            calls.append({
                "message_id": msg.get("id"),
                "session_id": str(msg.get("session_id") or ""),
                "function_name": call["function_name"],
                "tool_call_id": call["tool_call_id"],
                "memory_id": memory_id,
                "tags": tags,
                "content": content,
                "timestamp": _as_epoch(msg.get("timestamp")),
                "source": "tool_call",
            })
    return calls


def collect_prose_mentions(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Write calls quoted in message text but never executed as tool calls."""
    executed: set[tuple[str, str]] = set()
    for msg in messages:
        if str(msg.get("role") or "") != "assistant":
            continue
        for call in parse_tool_calls(msg.get("tool_calls")):
            if call["is_write"]:
                memory_id, _, _ = _extract_write_fields(call["args"])
                if memory_id:
                    executed.add((str(msg.get("session_id") or ""), memory_id))
    mentions: list[dict[str, Any]] = []
    for msg in messages:
        content = str(msg.get("content") or "")
        if not content or "oracle_" not in content.lower():
            continue
        for m in PROSE_CALL_RE.finditer(content):
            fn = f"oracle_{m.group(1).lower()}"
            if fn not in WRITE_FUNCTIONS:
                continue
            tail = m.group(2)
            id_match = MEMORY_ID_IN_PROSE_RE.search(tail)
            memory_id = id_match.group(1) if id_match else None
            session_id = str(msg.get("session_id") or "")
            if memory_id and (session_id, memory_id) in executed:
                continue  # the mention corresponds to a real tool call
            mentions.append({
                "message_id": msg.get("id"),
                "session_id": session_id,
                "function_name": fn,
                "memory_id": memory_id,
                "tags": [],
                "content": content[max(0, m.start() - 100):m.end() + 100],
                "timestamp": _as_epoch(msg.get("timestamp")),
                "source": "prose_mention",
            })
    return mentions


def scan_failure_hits(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every message carrying a known failure signature, oldest first."""
    hits: list[dict[str, Any]] = []
    for msg in messages:
        content = str(msg.get("content") or "")
        if not content:
            continue
        labels = [label for label, pat in FAILURE_SIGNATURES if pat.search(content)]
        if not labels:
            continue
        snippet = content.strip().replace("\n", " ")
        hits.append({
            "message_id": msg.get("id"),
            "session_id": str(msg.get("session_id") or ""),
            "role": str(msg.get("role") or ""),
            "tool_name": str(msg.get("tool_name") or "") or None,
            "labels": labels,
            "excerpt": snippet[:200],
            "timestamp": _as_epoch(msg.get("timestamp")),
        })
    return hits


def live_check(memory_ids: list[str], args: argparse.Namespace) -> tuple[dict[str, bool | None], str | None]:
    """Read-only existence check of memory_ids in Oracle. Returns
    (status_by_id, error_message); status True/False per id, None when the
    check could not run. Only SELECT COUNT(*) is ever issued."""
    try:
        import oracledb  # noqa: PLC0415 -- optional dependency, imported lazily
    except ImportError:
        return {}, "oracledb driver not importable in this Python; install it or run without --check-live"

    table = (args.table or os.environ.get("HERMES_ORACLE_TABLE") or DEFAULT_TABLE).strip()
    if not re.fullmatch(r"[A-Za-z0-9_]+", table):
        return {}, f"refusing unsafe table name {table!r}"
    user = args.user or os.environ.get("OCI_DB_USER")
    dsn = args.dsn or os.environ.get("OCI_DB_DSN")
    if not user or not dsn:
        return {}, "--check-live needs a DSN and user (flags or OCI_DB_DSN / OCI_DB_USER)"
    password_env = args.password_env or "OCI_DB_PASSWORD"
    password = os.environ.get(password_env)
    if not password:
        return {}, f"password environment variable {password_env} is not set"

    connect_kwargs: dict[str, Any] = {"user": user, "password": password, "dsn": dsn}
    wallet = args.wallet_location or os.environ.get("OCI_WALLET_LOCATION")
    if wallet:
        connect_kwargs["config_dir"] = os.path.dirname(wallet) or None
        connect_kwargs["wallet_location"] = wallet
        wallet_password = os.environ.get(args.wallet_password_env or "OCI_WALLET_PASSWORD")
        if wallet_password:
            connect_kwargs["wallet_password"] = wallet_password

    status: dict[str, bool | None] = {}
    try:
        conn = oracledb.connect(**connect_kwargs)
    except Exception as e:
        return {}, f"Oracle connection failed: {e}"
    try:
        with conn.cursor() as cur:
            for mid in memory_ids[: args.max_live_checks]:
                try:
                    cur.execute(f"SELECT COUNT(*) FROM {table} WHERE memory_id = :1", [mid])
                    row = cur.fetchone()
                    status[mid] = bool(row and int(row[0]) > 0)
                except Exception as e:
                    status[mid] = None
                    print(f"WARN: cannot check {mid}: {e}", file=sys.stderr)
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return status, None


def analyze(
    write_calls: list[dict[str, Any]],
    prose_mentions: list[dict[str, Any]],
    failure_hits: list[dict[str, Any]],
    live_status: dict[str, bool | None],
    offline: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Build the gap list. One entry per unique memory_id (latest attempt
    wins for content; every attempt is counted), plus one entry per prose
    mention and per failure hit with no write call behind it.

    Returns (gaps, verify_ids). A write whose presence could not be checked
    and which carries no failure evidence is NOT a gap: its memory_id goes
    into verify_ids for oracle_get confirmation instead."""
    gaps: list[dict[str, Any]] = []
    verify_ids: list[str] = []

    def evidence_for(call: dict[str, Any]) -> list[str]:
        labels: list[str] = []
        for hit in failure_hits:
            if hit["session_id"] != call["session_id"]:
                continue
            if hit["timestamp"] is not None and call["timestamp"] is not None:
                if hit["timestamp"] < call["timestamp"]:
                    continue
            for label in hit["labels"]:
                if label not in labels:
                    labels.append(label)
        return labels

    by_id: dict[str, list[dict[str, Any]]] = {}
    for call in write_calls:
        mid = call.get("memory_id")
        if mid:
            by_id.setdefault(mid, []).append(call)

    for mid, calls in by_id.items():
        calls.sort(key=lambda c: c["timestamp"] or 0)
        latest = calls[-1]
        evidence = sorted({lbl for c in calls for lbl in evidence_for(c)})
        exists = live_status.get(mid)
        fn = latest["function_name"]
        if exists is True:
            continue  # verified present: not a gap
        if exists is False:
            status = "MISSING from Oracle (verified)"
        elif evidence:
            status = "Failure evidence recorded; presence unverified"
        elif offline:
            verify_ids.append(mid)  # nothing suspicious about it; just unconfirmed
            continue
        else:
            status = "Oracle check unavailable for this id"
        if exists is False or evidence:
            level = {"oracle_add": "CRITICAL", "oracle_sync": "CRITICAL"}.get(fn) \
                or ("HIGH" if fn in ("oracle_update", "oracle_chunk", "oracle_import") else "LOW")
        else:
            level = "MEDIUM"
        gaps.append({
            "level": level,
            "memory_id": mid,
            "op_type": fn,
            "tags": latest.get("tags", []),
            "content_preview": str(latest.get("content", ""))[:500],
            "recovery_content": str(latest.get("content", ""))[:4000],
            "session_id": latest["session_id"],
            "message_id": latest["message_id"],
            "timestamp": latest["timestamp"],
            "status": status,
            "call_count": len(calls),
            "failure_evidence": evidence,
            "source": "tool_call",
        })

    seen_ids = {g["memory_id"] for g in gaps}
    for mention in prose_mentions:
        mid = mention.get("memory_id")
        if mid and mid in seen_ids:
            continue  # already covered by a real tool-call gap
        gaps.append({
            "level": "MEDIUM" if mid else "LOW",
            "memory_id": mid,
            "op_type": mention["function_name"],
            "tags": [],
            "content_preview": mention["content"][:500],
            "recovery_content": mention["content"][:4000],
            "session_id": mention["session_id"],
            "message_id": mention["message_id"],
            "timestamp": mention["timestamp"],
            "status": "Quoted in conversation text; no tool call recorded"
                      + (" -- memory_id unverified" if mid else ""),
            "call_count": 1,
            "failure_evidence": [],
            "source": "prose_mention",
        })

    for hit in failure_hits:
        # A hit next to a write call in the same session is already folded
        # into that gap; report only orphan failure mentions (no write call
        # within an hour of the hit).
        near_call = any(
            c["session_id"] == hit["session_id"]
            and (hit["timestamp"] is None or c["timestamp"] is None
                 or abs(hit["timestamp"] - c["timestamp"]) <= 3600)
            for c in write_calls
        )
        if near_call:
            continue
        gaps.append({
            "level": "LOW",
            "memory_id": None,
            "op_type": None,
            "tags": [],
            "content_preview": hit["excerpt"],
            "recovery_content": "",
            "session_id": hit["session_id"],
            "message_id": hit["message_id"],
            "timestamp": hit["timestamp"],
            "status": "Failure signature without a matching write call: "
                      + ", ".join(hit["labels"]),
            "call_count": 1,
            "failure_evidence": hit["labels"],
            "source": "failure_mention",
        })

    level_order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
    gaps.sort(key=lambda g: (level_order.get(g["level"], 99),
                             -g["call_count"], -(g["timestamp"] or 0)))
    return gaps, sorted(set(verify_ids))


def recovery_plan(gaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The oracle_add calls to re-run for recoverable gaps. Nothing here
    executes: an operator confirms each entry before the agent re-issues it."""
    plan = []
    for gap in gaps:
        if gap["level"] not in ("CRITICAL", "HIGH", "MEDIUM"):
            continue
        content = gap.get("recovery_content") or ""
        if not content.strip():
            continue
        if gap["source"] == "prose_mention" and not gap.get("memory_id"):
            continue  # no id and only a prose fragment: not safely recoverable
        plan.append({
            "action": "oracle_add",
            "memory_id": gap.get("memory_id"),
            "tags": gap.get("tags", []),
            "content": content,
            "gap_level": gap["level"],
            "source_session": gap.get("session_id"),
        })
    return plan


def format_report(
    db_path: str,
    sessions: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    gaps: list[dict[str, Any]],
    plan: list[dict[str, Any]],
    offline: bool,
    live_error: str | None,
    verify_ids: list[str],
) -> str:
    lines = ["=" * 60, "ORACLE WRITE AUDIT", "=" * 60]
    lines.append(f"State DB: {db_path}")
    lines.append(f"Sessions scanned: {len(sessions)}")
    lines.append(f"Messages analyzed: {len(messages)}")
    stamps = [m.get("timestamp") for m in messages]
    epochs = [e for e in (_as_epoch(s) for s in stamps) if e]
    if epochs:
        lines.append(f"Window: {_fmt_ts(min(epochs))} .. {_fmt_ts(max(epochs))}")
    sources = Counter(str(s.get("source") or "?") for s in sessions)
    if sources:
        lines.append("Session sources: " + ", ".join(f"{k}:{v}" for k, v in sources.most_common()))
    if offline:
        lines.append("Mode: offline (no Oracle cross-check; gaps need verification)")
    elif live_error:
        lines.append(f"Mode: live check requested but unavailable: {live_error}")

    lines += ["", "=" * 60, "GAPS DETECTED", "=" * 60]
    if not gaps:
        lines.append("No gaps detected. Every recorded Oracle write is accounted for.")
    else:
        summary = Counter(g["level"] for g in gaps)
        for i, gap in enumerate(gaps, 1):
            lines += [
                "",
                f"[{gap['level']}] Gap #{i}",
                f"  Memory ID: {gap.get('memory_id') or 'N/A'}",
                f"  Session: {gap['session_id'][:48]}",
                f"  Time: {_fmt_ts(gap.get('timestamp'))}",
                f"  Attempted: {gap.get('op_type') or '(none recorded)'}",
            ]
            if gap.get("tags"):
                lines.append(f"  Tags: {', '.join(gap['tags'])}")
            if gap.get("call_count", 1) > 1:
                lines.append(f"  Attempts recorded: {gap['call_count']}")
            if gap.get("failure_evidence"):
                lines.append(f"  Failure evidence: {', '.join(gap['failure_evidence'])}")
            lines.append(f"  Content: {gap.get('content_preview', '')[:160]}")
            lines.append(f"  Status: {gap['status']}")
        lines += ["", "=" * 60, "SUMMARY", "=" * 60]
        for level in ("CRITICAL", "HIGH", "MEDIUM", "LOW"):
            if summary.get(level):
                lines.append(f"  {level}: {summary[level]}")
        lines.append(f"  Total: {len(gaps)}")

    if plan:
        lines += ["", "=" * 60, "RECOVERY PLAN (opt-in; confirm before running)", "=" * 60]
        lines.append(f"Entries to recover: {len(plan)}")
        for entry in plan:
            mid = entry.get("memory_id")
            lines.append("")
            if mid:
                lines.append(f"oracle_add(memory_id={mid!r}, tags={entry.get('tags') or []!r},")
            else:
                lines.append("oracle_add(tags=%r," % (entry.get("tags") or [],))
            body = entry["content"]
            lines.append(f"           content=<{len(body)} chars recovered from session state>)")
        lines.append("")
        lines.append("Review each entry with the user, then re-issue the confirmed")
        lines.append("oracle_add calls through the oracle toolset. This script never writes.")

    if verify_ids:
        lines += ["", "=" * 60, f"VERIFY THESE {len(verify_ids)} MEMORY_IDS", "=" * 60]
        lines.append("(no failure evidence, but presence not confirmed against Oracle)")
        for mid in verify_ids:
            lines.append(f"oracle_get(memory_id='{mid}')")
    lines.append("")
    return "\n".join(lines)


def format_json(
    db_path: str,
    sessions: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    gaps: list[dict[str, Any]],
    plan: list[dict[str, Any]],
    offline: bool,
    live_error: str | None,
    verify_ids: list[str],
) -> str:
    epochs = [e for e in (_as_epoch(m.get("timestamp")) for m in messages) if e]
    result: dict[str, Any] = {
        "state_db": db_path,
        "sessions_scanned": len(sessions),
        "messages_analyzed": len(messages),
        "window": {"first": _fmt_ts(min(epochs)) if epochs else None,
                   "last": _fmt_ts(max(epochs)) if epochs else None},
        "offline_mode": offline,
        "live_check_error": live_error,
        "gaps": [{k: v for k, v in gap.items() if k != "recovery_content"} for gap in gaps],
        "summary": dict(Counter(g["level"] for g in gaps)),
        "verify_memory_ids": verify_ids,
        "recovery_plan": plan,
    }
    return json.dumps(result, indent=2, default=str)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit local session state for Oracle memory writes that never landed."
    )
    parser.add_argument("--db", default=None, help="Path to state.db (default: $HERMES_HOME/state.db or ~/.hermes/state.db)")
    parser.add_argument("--format", choices=["text", "json"], default="text")
    parser.add_argument("--output", default=None, help="Write the report to this file instead of stdout")
    parser.add_argument("--offline", action="store_true", help="Skip the Oracle cross-check (default behaviour)")
    parser.add_argument("--check-live", action="store_true",
                        help="Verify memory_ids against Oracle with read-only SELECTs")
    parser.add_argument("--dsn", default=None, help="Oracle DSN (default: $OCI_DB_DSN)")
    parser.add_argument("--user", default=None, help="Oracle user (default: $OCI_DB_USER)")
    parser.add_argument("--password-env", default=None, help="Env var holding the password (default: OCI_DB_PASSWORD)")
    parser.add_argument("--table", default=None, help=f"Memory table (default: $HERMES_ORACLE_TABLE or {DEFAULT_TABLE})")
    parser.add_argument("--wallet-location", default=None, help="Oracle wallet directory (default: $OCI_WALLET_LOCATION)")
    parser.add_argument("--wallet-password-env", default=None, help="Env var holding the wallet password (default: OCI_WALLET_PASSWORD)")
    parser.add_argument("--max-live-checks", type=int, default=200, help="Cap on memory_ids checked live (default: 200)")
    args = parser.parse_args(argv)

    db_path = os.path.expanduser(args.db) if args.db else default_db_path()
    print(f"Auditing {db_path}...", file=sys.stderr)
    conn = open_state_db(db_path)
    try:
        sessions = fetch_sessions(conn)
        messages = fetch_messages(conn)
    finally:
        conn.close()

    write_calls = collect_write_calls(messages)
    prose_mentions = collect_prose_mentions(messages)
    failure_hits = scan_failure_hits(messages)
    print(f"  {len(sessions)} sessions, {len(messages)} messages, "
          f"{len(write_calls)} oracle write calls, {len(prose_mentions)} prose mentions, "
          f"{len(failure_hits)} failure-signature hits", file=sys.stderr)

    offline = args.offline or not args.check_live
    live_status: dict[str, bool | None] = {}
    live_error: str | None = None
    if not offline:
        ids = sorted({c["memory_id"] for c in write_calls if c.get("memory_id")})
        live_status, live_error = live_check(ids, args)
        if live_error:
            print(f"WARN: {live_error}; falling back to offline analysis", file=sys.stderr)
            offline = True

    gaps, verify_ids = analyze(write_calls, prose_mentions, failure_hits, live_status, offline)
    plan = recovery_plan(gaps)

    if args.format == "json":
        output = format_json(db_path, sessions, messages, gaps, plan, offline, live_error, verify_ids)
    else:
        output = format_report(db_path, sessions, messages, gaps, plan, offline, live_error, verify_ids)

    if args.output:
        with open(args.output, "w", encoding="utf-8") as fh:
            fh.write(output)
        print(f"Report written to {args.output}", file=sys.stderr)
    else:
        print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())