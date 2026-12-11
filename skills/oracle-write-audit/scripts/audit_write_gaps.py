#!/usr/bin/env python3
"""Audit local Hermes session state for Oracle memory writes that never landed.

Reads the local state.db (sessions + messages tables) and never writes to it.
The optional Oracle cross-check (--check-live) issues read-only SELECTs.
Recovery is a plan, not an action: the script lists the calls to re-run, and
nothing executes until a human confirms each one.

How a write is judged (#65):

* Each tool call is matched to its own tool result -- by tool call id where
  the session data has one, else by order within the session. A call whose
  result reports success is not a gap; a call whose result is an error is,
  with or without a caller-chosen memory_id. A failure signature elsewhere in
  the session is never evidence against a call. Only a later write that is
  shown as stored clears a failure: a retry with no recorded outcome does
  not, and a write without a memory_id and without a shown outcome is
  reported, because there is no id to verify.
* Ids are classified before a gap is declared: a row deleted later in the
  same history is expected to be absent, a staging row (wal_) is expected to
  be absent once its final row exists (the final row is checked instead), and
  a write the plugin refused by design is reported as refused, not lost.
* After an oracle_delete, a row that is still present is the gap.

Which rows of state.db are read: the live ones, and the ones a context
compaction or a prune archived (messages.active = 0, compacted = 1): their
calls ran and their results are the real ones. A call or result that the
store holds in several copies is judged once, and a result that was pruned
to a stub is judged by its archived original. Rows removed by rewind, undo or
replace (active = 0, compacted = 0) are not judged; the report counts the
write calls in them.

The rows the provider writes on its own (turn capture, session notes, skill
use, the memory mirror, skill events) are not tool calls: state.db does not
record them. The plugin reports each lost one with a WARNING in its log, and
--logs DIR reads those lines. A turn, session or skill-use row that could not
be written is kept by the plugin in a local store (oracle_backlog/backlog.db
next to state.db) and written again by the plugin itself; the report lists
what waits there, by kind, id and session, and never reads a row's text.

Usage:
    python3 audit_write_gaps.py                     # offline scan + report
    python3 audit_write_gaps.py --format json       # machine-readable output
    python3 audit_write_gaps.py --db /path/state.db # custom state.db
    python3 audit_write_gaps.py --check-live        # verify memory_ids in Oracle
    python3 audit_write_gaps.py --logs LOG_DIR      # read the plugin's loss WARNINGs
    python3 audit_write_gaps.py --backlog FILE      # the plugin's local store of kept rows
    python3 audit_write_gaps.py --output report.txt # save the report to a file

The text report prints no memory content: the content of every entry is in
the JSON report (--format json --output FILE), which is to be treated as
sensitive.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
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
    "oracle_add",
    "oracle_update",
    "oracle_chunk",
    "oracle_delete",
    "oracle_import",
    "oracle_sync",
}
READ_FUNCTIONS = {"oracle_get", "oracle_search"}

DEFAULT_TABLE = "hermes_agent_memory"

# (label, pattern) for every failure signature worth reporting. Order does
# not matter; a message may carry several labels.
FAILURE_SIGNATURES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("ora-error", re.compile(r"\bORA-\d{4,5}\b")),
    ("dpy-driver-error", re.compile(r"\bDPY-\d{4,5}\b")),
    (
        "provider-state-error",
        re.compile(
            r"(?i)(pool|provider|connection pool) not initialized|oracle (is )?not (initialized|available)"
        ),
    ),
    (
        "background-insert-dropped",
        re.compile(r"(?i)background insert (dropped|failed)"),
    ),
    ("lifecycle-event-dropped", re.compile(r"(?i)on_skill_lifecycle: dropping")),
    ("embedding-failure", re.compile(r"(?i)onnx[^.\n]{0,80}(fail|unavailable|mark)")),
    ("write-loss-counter", re.compile(r"(?i)write_drops|write_failures")),
)

# Tool errors the plugin returns by design: the call was refused before any
# statement ran, and the same call would be refused again. Such a write is
# reported as refused, never as lost, and is not planned for recovery.
# (label, fragment of the plugin's own error text); tests pin every fragment
# to the plugin source.
REFUSAL_SIGNATURES: tuple[tuple[str, str], ...] = (
    ("reserved-id-prefix", "is reserved for the skill corpus"),
    (
        "skill-row-read-only",
        "skill-corpus rows (role='skill') are written by oracle_sync_skills",
    ),
    ("scope-caller-mismatch", "Oracle memory refused this call"),
    ("id-too-long", "memory_id must be at most"),
    ("invalid-id", "memory_id must be 1-128 chars"),
    ("invalid-id", "memory_id must be a non-empty string"),
    ("fact-too-long", "store long text with oracle_chunk"),
    ("too-many-facts", "too many facts in one call"),
    ("id-with-several-facts", "memory_id can only be used with a single fact"),
    ("missing-argument", "Missing required parameter: content or facts"),
    ("missing-argument", "memory_id and content (or tags) required"),
    ("missing-argument", "memory_id or session_id required"),
    ("missing-argument", "Missing required parameter: content or file_path"),
    ("conflicting-arguments", "pass memory_id OR session_id, not both"),
    ("shared-session-id", "cannot be purged; delete individual rows by memory_id"),
    ("file-not-read", "oracle_chunk reads no file in a user-scoped session"),
    ("file-not-read", "Refusing to read"),
    ("file-not-read", "File too large to chunk"),
)
# Ids under this prefix belong to the skill sync; the generic tools refuse them.
RESERVED_ID_PREFIX = "skill:"
# Staging rows of the write-ahead rule: added, promoted to a final row, deleted.
STAGING_ID_PREFIX = "wal_"
# oracle_update / oracle_delete of a row that is not there.
NOT_FOUND_FRAGMENT = "Memory not found"

# What Hermes leaves in a tool result row when a prune or a compaction shortens
# it (its context compressor; the shapes are that code's own). The row no
# longer says what the tool returned, so a stub is never read as success.
PRUNED_PLACEHOLDER = "[Old tool output cleared to save context space]"
_STUB_DUPLICATE_PREFIX = "[Duplicate tool output"
_STUB_DEMOTED_RE = re.compile(
    r"\[[^\s\]]* output demoted at compaction \u2014 [\d,]+ chars preserved in session history\."
)
_STUB_POINTER_RE = re.compile(r" \u2014 full result: \S*cache/pruned/[A-Za-z0-9_.-]+")
_STUB_SIZE_MARKS = (" chars)", " chars result)")
_STUB_NOT_RUN_RE = re.compile(
    r"\[[^\s\]]+\].*(?:BLOCKED, not run|awaiting the user's approval, not run)"
)
# A stub keeps the outcome of a failed call after its size: " FAILED: <start of the error>".
_STUB_FAILED_RE = re.compile(
    r" chars(?: result)?\) FAILED(?:: (?P<error>.*?))?(?: \u2014 full result: \S+)?$"
)

_ERROR_CODE_RE = re.compile(r"\b(?:ORA|DPY)-\d{4,5}\b")
_TIMEOUT_RE = re.compile(r"(?i)\btim(?:ed|e)[ -]?out\b|\btimeout\b")
_TEXT_ERROR_RE = re.compile(r"(?i)^\W{0,3}(error|failed|failure|exception|traceback)\b")
_WRITE_LOSS_NOTE_RE = re.compile(r"write_drops ((?:\w+=\d+ ?)*); write_failures=(\d+)")

# A write call quoted in prose (assistant/user text) rather than executed as
# a tool call -- e.g. swallowed by context compaction between plan and act.
PROSE_CALL_RE = re.compile(
    r"oracle_(add|update|chunk|delete|import|sync)\s*\(([^)]{0,2000})",
    re.IGNORECASE | re.DOTALL,
)
MEMORY_ID_IN_PROSE_RE = re.compile(
    r"memory_id[\"'\s:=]+[\"']?([A-Za-z0-9_.:@/-]{2,128})"
)

# -- the plugin's loss WARNINGs (log scan, --logs) ---------------------------
# (kind, pattern matched at the start of the log message). The formats are the
# plugin's own; tests build every line from the format strings in its source,
# so a reworded WARNING fails a test instead of going unseen here.
LOG_LOSS_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "background-insert-dropped",
        re.compile(r"oracle background insert dropped: (?P<reason>.*)", re.DOTALL),
    ),
    (
        "background-insert-failed",
        re.compile(r"oracle background insert failed: (?P<reason>.*)", re.DOTALL),
    ),
    (
        "memory-mirror-dropped",
        re.compile(r"oracle memory mirror dropped: (?P<reason>.*)", re.DOTALL),
    ),
    (
        "memory-mirror-failed",
        re.compile(r"oracle memory mirror failed: (?P<reason>.*)", re.DOTALL),
    ),
    (
        "lifecycle-event-dropped",
        re.compile(
            r"on_skill_lifecycle: dropping (?P<action>\S+) event for skill '(?P<skill>[^']*)': (?P<reason>.*)",
            re.DOTALL,
        ),
    ),
    (
        "lifecycle-event-dropped",
        re.compile(
            r"on_skill_lifecycle: dropping (?P<action>\S+) of '(?P<skill>[^']*)': (?P<reason>.*)",
            re.DOTALL,
        ),
    ),
    (
        "lifecycle-event-dropped",
        re.compile(
            r"on_skill_lifecycle: (?P<reason>provider closed); dropping (?P<action>\S+) of '(?P<skill>[^']*)'"
        ),
    ),
    (
        "lifecycle-event-dropped",
        re.compile(
            r"on_skill_lifecycle: (?P<reason>provider shutting down); dropping coalesced (?P<action>\S+)"
            r" of '(?P<skill>[^']*)'"
        ),
    ),
    (
        "lifecycle-write-failed",
        re.compile(
            r"on_skill_lifecycle: (?P<action>\S+) of '(?P<skill>[^']*)' failed: (?P<reason>.*)",
            re.DOTALL,
        ),
    ),
    (
        "loss-summary",
        re.compile(
            r"oracle write loss at (?P<when>[^:]+): (?P<total>\d+) write\(s\) dropped or failed since this provider"
            r" started \(write_drops: (?P<drops>[^;]*); write_failures=(?P<failures>\d+)\); session=(?P<session>\S+)"
            r"(?: kept_for_retry=(?P<kept>\d+))?"
        ),
    ),
    # #63: the local store was full and its oldest kept row went, unwritten.
    (
        "backlog-row-evicted",
        re.compile(
            r"oracle write backlog: evicted the oldest waiting row to make room(?P<reason>.*)",
            re.DOTALL,
        ),
    ),
)
# WARNINGs of the plugin's local store that report no lost row (#63), and are
# therefore not read: a parked row stays in the store, and a store that
# cannot be used is named by every row it could not keep (kept=no (...)).
#   "oracle write backlog: row parked after ..."
#   "oracle write backlog: the local store cannot be used and is left as it is ..."
# A "background insert" line ends with kept=yes or kept=no (<why>) since #63.
_LOG_KEPT_RE = re.compile(r"(?:^|\s)kept=(yes|no)(?: \(([^)]*)\))?")
# The reasons the plugin states in fixed words. An error text is never copied
# into the report (a driver error can name the DSN or the wallet): the report
# carries one of these, and the ORA-/DPY- codes of the line.
LOG_REASONS: tuple[str, ...] = (
    "provider not initialized",
    "the writer thread could not be started",
    "provider shutting down and no live peer to route to",
    "provider shutting down",
    "provider shut down",
    "provider closed",
    "session note not built",
    "not queued",
    "no usable Oracle provider in this process",
    "this provider is user-scoped and no provider that writes skill events is live in this process",
    "usage row not built",
    "cannot resolve skill roots",
)
LOG_NO_CONTENT_NOTE = (
    "These rows and events were written by the provider itself (turn capture, session notes, skill use, "
    "the memory mirror, skill events), not by a tool call. The log names them and never carries their "
    "content, so there is no content to recover here: the report lists what was lost. A row marked "
    "kept=yes is in the plugin's local store, and the plugin writes it again on its own."
)
# The plugin's local store of kept rows (#63): its place next to state.db and
# the schema version this script reads (PRAGMA user_version of the file).
BACKLOG_RELATIVE_PATH = os.path.join("oracle_backlog", "backlog.db")
BACKLOG_SCHEMA_VERSION = 1
BACKLOG_NOTE = (
    "Rows in the local store are not lost: the plugin writes the waiting ones again on its own once writes "
    "work, each under the memory scope it was kept for. A parked row is not tried again on its own. "
    "scripts/write_backlog.py of the plugin lists the store, writes it now or empties it. This report "
    "reads identifiers and counts only, never a row's text."
)
_LOG_STAMP = r"(?P<ts>\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?)"
_LOG_LINE_RES = (
    # '%(asctime)s %(levelname)s%(session_tag)s %(name)s: %(message)s'
    re.compile(
        _LOG_STAMP
        + r" \[?(?P<level>[A-Z]+)\]?(?: \[(?P<tag>[^\]]*)\])? (?P<logger>[^\s:]+): (?P<msg>.*)$",
        re.DOTALL,
    ),
    # '%(asctime)s - %(name)s - %(levelname)s%(session_tag)s - %(message)s'
    re.compile(
        _LOG_STAMP
        + r" - (?P<logger>\S+) - (?P<level>[A-Z]+)(?: \[(?P<tag>[^\]]*)\])? - (?P<msg>.*)$",
        re.DOTALL,
    ),
)
_LOG_DATED_RE = re.compile(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}")
_LOG_LOSS_LEVELS = frozenset({"WARNING", "ERROR", "CRITICAL"})
_LOG_MAX_CONTINUATION = 20
_LOG_FILE_RE = re.compile(r"\.log(\.\d+)?(\.gz)?$")
_LOG_ID_RE = re.compile(r"[A-Za-z0-9_.:@/-]{1,200}")
_TEXT_EVENT_LIMIT = 40

# -- memory scope (per-user ids) ----------------------------------------------
# A user-scoped session stores a caller-chosen memory_id under a prefix made
# from its scope: "s." + 16 hex digits of sha256(scope) + ":". The scope is
# "u:<session key>", or "u:<platform>:<user id>" without a key.
_SCOPE_MAX_BYTES = 300
NO_PROFILE = "(none recorded)"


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
        print(
            f"WARN: cannot read sessions table ({e}); continuing with messages only",
            file=sys.stderr,
        )
        return []


def fetch_messages(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    try:
        # rowid breaks a tie of two timestamps: a tool result is stored after its call
        cur = conn.execute("SELECT * FROM messages ORDER BY timestamp ASC, rowid ASC")
        return [_row_dict(r) for r in cur.fetchall()]
    except sqlite3.Error as e:
        print(f"ERROR: cannot read messages table: {e}", file=sys.stderr)
        sys.exit(1)


def _pairing_id(tc: dict[str, Any]) -> str:
    """The id Hermes pairs a result with: call_id, else id, up to a "|"."""
    for raw in (tc.get("call_id"), tc.get("id")):
        value = raw.strip() if isinstance(raw, str) else ""
        if value:
            return value.split("|", 1)[0].strip() or value
    return ""


def _all_tool_calls(tool_calls_json: Any) -> list[dict[str, Any]]:
    """Every tool call of a messages.tool_calls JSON blob, in order."""
    if not tool_calls_json or tool_calls_json == "null":
        return []
    try:
        calls = (
            json.loads(tool_calls_json)
            if isinstance(tool_calls_json, str)
            else tool_calls_json
        )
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
        results.append(
            {
                "tool_call_id": str(tc.get("id") or ""),
                "call_ids": [str(v) for v in (tc.get("id"), tc.get("call_id")) if v],
                "pairing_id": _pairing_id(tc),
                "function_name": name,
                "args": args,
                "is_write": name in WRITE_FUNCTIONS,
            }
        )
    return results


def parse_tool_calls(tool_calls_json: Any) -> list[dict[str, Any]]:
    """Parse a messages.tool_calls JSON blob into oracle-related calls."""
    return [
        {k: call[k] for k in ("tool_call_id", "function_name", "args", "is_write")}
        for call in _all_tool_calls(tool_calls_json)
        if call["function_name"] in WRITE_FUNCTIONS
        or call["function_name"] in READ_FUNCTIONS
    ]


def _extract_write_fields(args: dict[str, Any]) -> tuple[str | None, list[str], str]:
    memory_id = (
        args.get("memory_id") or args.get("memory_id_") or args.get("memory_id__")
    )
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


def _content_from_raw(raw: str) -> str:
    """What is left of "content" in call arguments that are not valid JSON
    (the recorded arguments end early): the text up to where they stop."""
    m = re.search(r'"content"\s*:\s*"((?:[^"\\]|\\.)*)', raw, re.DOTALL)
    if not m:
        return ""
    body = m.group(1)
    for cut in range(0, 7):  # a cut can fall inside an escape such as \u00e9
        piece = body[: len(body) - cut] if cut else body
        try:
            return str(json.loads('"' + piece + '"', strict=False))
        except ValueError:
            continue
    return body


def _flag(value: Any, default: bool) -> bool:
    try:
        return default if value is None else bool(int(value))
    except (TypeError, ValueError):
        return default


def row_state(msg: dict[str, Any]) -> str:
    """'live', 'archived' or 'removed'.

    Hermes shows a transcript as the rows with active = 1 OR compacted = 1.
    A context compaction or a prune archives a row as active = 0,
    compacted = 1: its tool calls ran and its tool results are the real ones.
    Rewind, undo and replace leave active = 0, compacted = 0, and so does a
    compaction on the original of a row it carried forward as a copy. A store
    without the compacted column (an older Hermes) has live rows and removed
    rows only."""
    if _flag(msg.get("active"), True):
        return "live"
    return "archived" if _flag(msg.get("compacted"), False) else "removed"


def stub_kind(content: Any) -> str | None:
    """'pruned' for a tool result Hermes shortened to a stub, 'pruned-failed'
    for a stub that itself says the call failed or was not run, None for
    anything else. Only the shapes Hermes writes are recognised; any other
    text is judged as text."""
    if not isinstance(content, str):
        return None
    line = content.strip().split("\n", 1)[0]
    if not line.startswith("["):
        return None
    not_run = len(line) < 200 and _STUB_NOT_RUN_RE.match(line) is not None
    if not (
        line == PRUNED_PLACEHOLDER
        or line.startswith(_STUB_DUPLICATE_PREFIX)
        or (len(line) < 1000 and _STUB_DEMOTED_RE.match(line) is not None)
        or (len(line) < 2000 and _STUB_POINTER_RE.search(line) is not None)
        or (len(line) < 400 and any(mark in line for mark in _STUB_SIZE_MARKS))
        or not_run
    ):
        return None
    return "pruned-failed" if not_run or _STUB_FAILED_RE.search(line) else "pruned"


def _occurrence_uids(
    msg: dict[str, Any], parsed: list[dict[str, Any]]
) -> list[str | None]:
    """The uid Hermes gave each tool call of an assistant row
    (messages.tool_call_uids: {tool call id: uid}, or a list of uids when the
    row names one id several times). Tool call ids repeat within a session;
    this uid does not, and the copies of a call share it."""
    try:
        stored = json.loads(msg.get("tool_call_uids") or "{}")
    except (TypeError, ValueError):
        stored = {}
    if not isinstance(stored, dict):
        stored = {}
    seen: Counter[str] = Counter()
    uids: list[str | None] = []
    for tc in parsed:
        key = next(
            (k for k in (tc["pairing_id"], *tc["call_ids"]) if k in stored), None
        )
        value = stored.get(key) if key is not None else None
        if isinstance(value, list):
            nth = seen[key]
            seen[key] += 1
            value = value[nth] if nth < len(value) else None
        uids.append(value if isinstance(value, str) and value else None)
    return uids


def logical_rows(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The physical rows grouped into messages, in the order of the first row
    of each: {"session", "role", "members": [positions]}.

    A current Hermes store can hold one message in several rows: a prune
    rewrites a row in place and keeps its former self as an archived copy, and
    a compaction re-inserts the rows it carries forward. Two rows of a session
    with the same role are copies of one message when they carry the same
    message_uid, or the same timestamp and the same tool call id(s): a copy
    keeps all three. A row without a tool call id is tied by its message_uid
    only: a timestamp alone is no identity. A store without the compacted
    column holds no such copies, and every row there is a message of its own."""
    groups: list[dict[str, Any]] = []
    index: dict[tuple[Any, ...], dict[str, Any]] = {}
    fold = bool(messages) and "compacted" in messages[0]
    for position, msg in enumerate(messages):
        session = str(msg.get("session_id") or "")
        role = str(msg.get("role") or "")
        keys: list[tuple[Any, ...]] = []
        if fold:
            uid = msg.get("message_uid")
            if isinstance(uid, str) and uid:
                keys.append((session, role, "uid", uid))
            ids: Any = None
            if role == "assistant":
                ids = tuple(
                    tc["pairing_id"] for tc in _all_tool_calls(msg.get("tool_calls"))
                )
                ids = ids if ids and all(ids) else None
            elif role == "tool":
                ids = str(msg.get("tool_call_id") or "") or None
            if ids is not None and msg.get("timestamp") is not None:
                keys.append((session, role, "at", msg["timestamp"], ids))
        group = next((index[key] for key in keys if key in index), None)
        if group is None:
            group = {"session": session, "role": role, "members": []}
            groups.append(group)
        group["members"].append(position)
        for key in keys:
            index.setdefault(key, group)
    return groups


def read_history(messages: list[dict[str, Any]]) -> dict[str, Any]:
    """Every tool call of the live and the archived assistant rows with its
    own tool result (#65), oldest first, and what was read to get there.

    The rows are judged as messages (logical_rows), so a call or a result the
    store holds in several copies counts once. A result is matched by the uid
    of its call where the store has one, else by its tool call id, else by
    order within the session: the first call of the latest assistant message
    that still waits for a result (and has the result's tool name, when the
    result carries one). A result never crosses a session, and a user message
    ends the wait. When the copies of a result differ, one that is not a
    pruned stub decides.

    Rows removed by rewind, undo or replace are not paired and not judged:
    their calls may have run, and the count of the Oracle write calls in them
    is returned. A removed row that is a copy of a row that was read is the
    original of a carried row, and is counted apart."""
    states = [row_state(msg) for msg in messages]
    calls: list[dict[str, Any]] = []
    waiting: dict[str, list[dict[str, Any]]] = {}
    by_call_id: dict[tuple[str, str], dict[str, Any]] = {}
    by_uid: dict[tuple[str, str], dict[str, Any]] = {}
    copy_positions: set[int] = set()
    copies_counted_once = 0
    removed_only: list[dict[str, Any]] = []
    removed_copies = 0

    def removed_write_calls(
        positions: list[int],
    ) -> list[tuple[str | None, dict[str, Any]]]:
        """(uid, call) of the Oracle write calls of one removed message."""
        for position in positions:
            parsed = _all_tool_calls(messages[position].get("tool_calls"))
            uids = _occurrence_uids(messages[position], parsed)
            found = [
                (uid, tc)
                for uid, tc in zip(uids, parsed)
                if tc["function_name"] in WRITE_FUNCTIONS
            ]
            if found:
                return found
        return []

    for group in logical_rows(messages):
        session, role = group["session"], group["role"]
        members = group["members"]
        copy_positions.update(members[1:])
        visible = [i for i in members if states[i] != "removed"]
        if not visible:
            if role == "assistant":
                removed_only.append(group)
            continue
        copies_counted_once += len(visible) - 1
        if role == "assistant":
            removed_copies += len(
                removed_write_calls([i for i in members if states[i] == "removed"])
            )
            row_calls: dict[tuple[str, int], dict[str, Any]] = {}
            for position in visible:
                msg = messages[position]
                parsed = _all_tool_calls(msg.get("tool_calls"))
                slots: Counter[str] = Counter()
                for tc, uid in zip(parsed, _occurrence_uids(msg, parsed)):
                    slot = (tc["pairing_id"], slots[tc["pairing_id"]])
                    slots[tc["pairing_id"]] += 1
                    call = by_uid.get((session, uid)) if uid else None
                    if call is None:
                        call = row_calls.get(slot)
                    if call is not None:  # a copy of a call that is already known
                        call["archived_only"] = (
                            call["archived_only"] and states[position] == "archived"
                        )
                        row_calls.setdefault(slot, call)
                        continue
                    call = {
                        "message_id": msg.get("id"),
                        "message_index": position,
                        "session_id": session,
                        "timestamp": _as_epoch(msg.get("timestamp")),
                        "tool_call_id": tc["tool_call_id"],
                        "function_name": tc["function_name"],
                        "args": tc["args"],
                        "result": None,
                        "result_index": None,
                        "result_indices": [],
                        "archived_only": states[position] == "archived",
                        "stub_replaced": False,
                    }
                    calls.append(call)
                    row_calls[slot] = call
                    if uid:
                        by_uid[(session, uid)] = call
                    for call_id in tc["call_ids"]:
                        by_call_id[(session, call_id)] = call
            if row_calls:
                waiting[session] = list(row_calls.values())
        elif role == "tool":
            # the copies of one result: one that is not a pruned stub decides
            best = next(
                (i for i in visible if stub_kind(messages[i].get("content")) is None),
                visible[0],
            )
            uid = next(
                (
                    u
                    for u in (messages[i].get("tool_call_uid") for i in visible)
                    if isinstance(u, str) and u
                ),
                None,
            )
            result_id = next(
                (
                    str(messages[i]["tool_call_id"])
                    for i in visible
                    if messages[i].get("tool_call_id")
                ),
                "",
            )
            call = by_uid.get((session, uid)) if uid else None
            if call is None and result_id:
                call = by_call_id.get((session, result_id))
            if call is None:
                name = str(messages[best].get("tool_name") or "")
                call = next(
                    (
                        c
                        for c in waiting.get(session, [])
                        if c["result"] is None
                        and (not name or c["function_name"] == name)
                    ),
                    None,
                )
            if call is None:
                continue
            best_is_stub = stub_kind(messages[best].get("content")) is not None
            if call["result"] is None:
                call["result"], call["result_index"] = messages[best], best
                call["stub_replaced"] = not best_is_stub and best != visible[0]
            elif (
                stub_kind(call["result"].get("content")) is not None
                and not best_is_stub
            ):
                # another row for an answered call: it replaces a stub, and nothing else
                call["result"], call["result_index"], call["stub_replaced"] = (
                    messages[best],
                    best,
                    True,
                )
            elif not best_is_stub:
                continue  # a second answer to an answered call is left alone
            call["result_indices"] += members
        else:
            waiting.pop(session, None)

    not_judged = 0
    for group in removed_only:
        for uid, _tc in removed_write_calls(group["members"]):
            if uid and (group["session"], uid) in by_uid:
                removed_copies += (
                    1  # the call is known through another message that holds it
                )
            else:
                not_judged += 1
    counts = Counter(states)
    return {
        "calls": calls,
        "copy_positions": frozenset(copy_positions),
        "rows": {
            "archive_flag": bool(messages) and "compacted" in messages[0],
            "live": counts.get("live", 0),
            "archived": counts.get("archived", 0),
            "removed": counts.get("removed", 0),
            "copies_counted_once": copies_counted_once,
            "removed_write_calls": {
                "not_judged": not_judged,
                "copies_of_judged_calls": removed_copies,
            },
        },
    }


def pair_tool_calls(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every tool call that is judged, with its own tool result (read_history)."""
    return read_history(messages)["calls"]


def classify_result(result: dict[str, Any] | None) -> dict[str, Any]:
    """What a call's own tool result says: outcome 'success', 'error',
    'refused' (an error the plugin returns by design) or 'unknown' (no result
    recorded, an empty one, or one that was pruned to a stub: the stub does
    not say what the tool returned, unless it says the call failed). The
    error text itself is not kept: the labels of its failure signatures and
    the name of the refusal are."""
    verdict: dict[str, Any] = {
        "outcome": "unknown",
        "evidence": [],
        "refusal": None,
        "not_found": False,
        "write_loss": None,
        "stub": False,
    }
    content = result.get("content") if result else None
    if not isinstance(content, str) or not content.strip():
        return verdict
    error_text: str | None = None
    try:
        parsed = json.loads(content)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        note = parsed.get("write_loss")
        if isinstance(note, str):
            verdict["write_loss"] = note
        if parsed.get("error"):
            error_text = str(parsed["error"])
        elif parsed.get("success") is False:
            error_text = str(parsed.get("message") or "")
    elif stub_kind(content):
        verdict["stub"] = True
        if stub_kind(content) != "pruned-failed":
            return verdict
        line = content.strip().split("\n", 1)[0]
        failed = _STUB_FAILED_RE.search(line)
        error_text = (failed.group("error") or "") if failed else "not run"
    else:
        head = content.strip()[:2000]
        if (
            _TEXT_ERROR_RE.match(head)
            or re.match(r'\s*\{\s*"error"\s*:', head)
            or _TIMEOUT_RE.search(head)
            or any(pat.search(head) for label, pat in FAILURE_SIGNATURES[:3])
        ):
            error_text = head
    if error_text is None:
        verdict["outcome"] = "success"
        return verdict
    for label, fragment in REFUSAL_SIGNATURES:
        if fragment in error_text:
            verdict["outcome"], verdict["refusal"] = "refused", label
            return verdict
    verdict["outcome"] = "error"
    verdict["not_found"] = NOT_FOUND_FRAGMENT in error_text
    evidence = [label for label, pat in FAILURE_SIGNATURES if pat.search(error_text)]
    if _TIMEOUT_RE.search(error_text):
        evidence.append("timeout")
    if verdict["not_found"]:
        evidence.append("not-found")
    verdict["evidence"] = (evidence or ["tool-error"]) + (
        ["result-pruned"] if verdict["stub"] else []
    )
    return verdict


def write_calls_from(paired: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The Oracle write calls among *paired* (pair_tool_calls), each with the
    verdict of its own result."""
    calls: list[dict[str, Any]] = []
    for seq, call in enumerate(paired):
        fn = call["function_name"]
        if fn not in WRITE_FUNCTIONS:
            continue
        args = call["args"]
        memory_id, tags, content = _extract_write_fields(args)
        args_cut = "_raw" in args
        if args_cut and not content:
            content = _content_from_raw(str(args["_raw"]))
        verdict = classify_result(call["result"])
        if (
            verdict["outcome"] == "unknown"
            and isinstance(memory_id, str)
            and memory_id.lower().startswith(RESERVED_ID_PREFIX)
        ):
            # the generic tools refuse this prefix whatever the row: no result is needed to know
            verdict["outcome"], verdict["refusal"] = "refused", "reserved-id-prefix"
        facts = args.get("facts")
        facts = [str(f) for f in facts] if isinstance(facts, list) else []
        entry: dict[str, Any] = {
            "message_id": call["message_id"],
            "session_id": call["session_id"],
            "function_name": fn,
            "tool_call_id": call["tool_call_id"],
            "memory_id": memory_id,
            "tags": tags,
            "content": content.strip() if fn == "oracle_chunk" else content,
            "facts": facts,
            "timestamp": call["timestamp"],
            "source": "tool_call",
            "seq": seq,
            "outcome": verdict["outcome"],
            "result_evidence": verdict["evidence"],
            "refusal": verdict["refusal"],
            "not_found": verdict["not_found"],
            "write_loss": verdict["write_loss"],
            "args_cut": args_cut,
            "result_pruned": verdict["stub"],
            "stub_replaced": bool(call.get("stub_replaced")),
            "archived_only": bool(call.get("archived_only")),
        }
        if fn == "oracle_chunk":
            entry["chunk"] = {
                "max_words": args.get("max_words"),
                "overlap": args.get("overlap"),
                "file_path": str(args.get("file_path") or args.get("path") or "")
                or None,
            }
        if fn == "oracle_delete" and not memory_id:
            purge = str(args.get("session_id") or "").strip()
            dry = args.get("dry_run")
            if purge and not (
                dry is True or str(dry).strip().lower() in ("1", "true", "yes")
            ):
                entry["purge_session"] = purge
        calls.append(entry)
    return calls


def collect_write_calls(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Oracle write tool calls from assistant messages, oldest first, each
    with the verdict of its own tool result."""
    return write_calls_from(pair_tool_calls(messages))


def collect_prose_mentions(
    messages: list[dict[str, Any]], skip: frozenset[int] = frozenset()
) -> list[dict[str, Any]]:
    """Write calls quoted in message text but never executed as tool calls.
    *skip* holds the positions of rows that are a copy of a message already
    read (read_history)."""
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
    for index, msg in enumerate(messages):
        content = str(msg.get("content") or "")
        if index in skip or not content or "oracle_" not in content.lower():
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
            mentions.append(
                {
                    "message_id": msg.get("id"),
                    "session_id": session_id,
                    "function_name": fn,
                    "memory_id": memory_id,
                    "tags": [],
                    "content": content[max(0, m.start() - 100) : m.end() + 100],
                    "timestamp": _as_epoch(msg.get("timestamp")),
                    "source": "prose_mention",
                }
            )
    return mentions


def scan_failure_hits(
    messages: list[dict[str, Any]], skip: frozenset[int] = frozenset()
) -> list[dict[str, Any]]:
    """Every message carrying a known failure signature, oldest first.
    *skip* holds the positions of rows that are not mentions: the tool
    results already judged as the result of their own Oracle call, and the
    rows that are a copy of a message already read."""
    hits: list[dict[str, Any]] = []
    for index, msg in enumerate(messages):
        if index in skip:
            continue
        content = str(msg.get("content") or "")
        if not content:
            continue
        labels = [label for label, pat in FAILURE_SIGNATURES if pat.search(content)]
        if not labels:
            continue
        snippet = content.strip().replace("\n", " ")
        hits.append(
            {
                "message_id": msg.get("id"),
                "session_id": str(msg.get("session_id") or ""),
                "role": str(msg.get("role") or ""),
                "tool_name": str(msg.get("tool_name") or "") or None,
                "labels": labels,
                "excerpt": snippet[:200],
                "timestamp": _as_epoch(msg.get("timestamp")),
            }
        )
    return hits


def judged_result_positions(paired: list[dict[str, Any]]) -> frozenset[int]:
    """Positions of the tool results that are judged with their own Oracle
    call and are therefore no loose failure mention: the result of every
    Oracle write call, and the result of an Oracle read that did not fail
    (its text is recalled memory, which may quote any error code). Every row
    that holds the result counts: the one that decided and its copies."""
    positions: set[int] = set()
    for call in paired:
        if call["result_index"] is None:
            continue
        fn = call["function_name"]
        # a read that was pruned to a stub quotes its own arguments: no mention either
        if fn in WRITE_FUNCTIONS or (
            fn in READ_FUNCTIONS
            and classify_result(call["result"])["outcome"] in ("success", "unknown")
        ):
            positions.update(call.get("result_indices") or [call["result_index"]])
    return frozenset(positions)


def collect_write_loss_notes(
    paired: list[dict[str, Any]], sessions_by_id: dict[str, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Sessions whose oracle_* tool replies carried the provider's write-loss
    note (#64): rows it writes in the background were lost there. The note
    holds counts only -- the provider's totals since it started -- and
    state.db does not say which rows; the log does (--logs)."""
    by_session: dict[str, dict[str, Any]] = {}
    for call in paired:
        if not call["function_name"].startswith("oracle_"):
            continue
        note = classify_result(call["result"])["write_loss"]
        if not note:
            continue
        row = sessions_by_id.get(call["session_id"]) or {}
        entry = by_session.setdefault(
            call["session_id"],
            {
                "session_id": call["session_id"],
                "profile": str(row.get("profile_name") or "") or None,
                "replies": 0,
                "write_drops": {},
                "write_failures": 0,
                "last_seen": None,
            },
        )
        entry["replies"] += 1
        entry["last_seen"] = call.get("timestamp")
        m = _WRITE_LOSS_NOTE_RE.search(note)
        if m:
            drops = dict(pair.split("=") for pair in m.group(1).split())
            entry["write_drops"] = {k: int(v) for k, v in sorted(drops.items())}
            entry["write_failures"] = int(m.group(2))
    return [by_session[k] for k in sorted(by_session)]


# -- memory scope --------------------------------------------------------------


def scope_name(raw: str) -> str:
    """The plugin's scope of a session key or 'platform:user id': "u:<raw>",
    or a digest when that does not fit the scope column."""
    name = "u:" + raw
    if len(name.encode("utf-8", "surrogatepass")) > _SCOPE_MAX_BYTES:
        name = (
            "u:sha256:"
            + hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()
        )
    return name


def scope_id_prefix(scope_id: str) -> str:
    """The prefix a user-scoped session puts before a caller-chosen memory_id."""
    return (
        "s."
        + hashlib.sha256(scope_id.encode("utf-8", "surrogatepass")).hexdigest()[:16]
        + ":"
    )


def session_scopes(
    session_id: str, sessions_by_id: dict[str, dict[str, Any]]
) -> tuple[list[str], bool]:
    """(scopes, derivable) for one session, from its row and its parents'.

    scopes: every scope the session may have been bound to if the deployment
    scopes memory per user -- from the session key, and from the platform and
    user id. A forked session takes its parent's scope, so the parents are
    followed. derivable is False when the session data cannot say: there is
    no row for the session or for a parent, or it is an API-server session,
    where a deployment setting can take the user from the session id."""
    scopes: list[str] = []
    derivable = True
    seen: set[str] = set()
    current = session_id
    while current and current not in seen and len(seen) < 20:
        seen.add(current)
        row = sessions_by_id.get(current)
        if row is None:
            derivable = False
            break
        key = row.get("session_key")
        key = key.strip() if isinstance(key, str) else ""
        if key and key.rsplit(":", 1)[-1].strip():
            scopes.append(scope_name(key))
        source = str(row.get("source") or "").strip()
        user = row.get("user_id")
        user = "" if user is None or isinstance(user, bool) else str(user).strip()
        if source and user:
            scopes.append(scope_name(f"{source}:{user}"))
        if source == "api_server":
            derivable = False
        current = str(row.get("parent_session_id") or "")
    unique: list[str] = []
    for scope in scopes:
        if scope not in unique:
            unique.append(scope)
    return unique, derivable


def attach_session_info(
    calls: list[dict[str, Any]], sessions_by_id: dict[str, dict[str, Any]]
) -> None:
    """Add the profile, the source and the scope data of its session to each call."""
    for call in calls:
        row = sessions_by_id.get(call["session_id"]) or {}
        call["profile"] = str(row.get("profile_name") or "") or None
        call["session_source"] = str(row.get("source") or "") or None
        call["scopes"], call["scope_derivable"] = session_scopes(
            call["session_id"], sessions_by_id
        )


def live_id_forms(
    write_calls: list[dict[str, Any]], extra_scopes: list[str]
) -> tuple[dict[str, list[str]], set[str], list[str]]:
    """The ids the live check looks for: (forms by memory_id, memory_ids whose
    scope cannot be derived, sessions whose scope cannot be derived).

    A memory_id is looked for as given and under the scope prefix of every
    scope its session may have had (session_scopes). The scopes the operator
    named (--scope-id) are added for every session that is not plainly the
    operator's own -- one with a session key or user id, or one the data
    cannot speak for -- and are taken as the answer for the latter."""
    forms: dict[str, list[str]] = {}
    unknown_ids: set[str] = set()
    unknown_sessions: set[str] = set()
    for call in write_calls:
        mid = call.get("memory_id")
        if not mid or mid.lower().startswith(RESERVED_ID_PREFIX):
            continue
        found = forms.setdefault(mid, [mid])
        scopes = list(call.get("scopes") or [])
        if scopes or not call.get("scope_derivable", True):
            scopes += extra_scopes
        for scope in scopes:
            form = scope_id_prefix(scope) + mid
            if form not in found:
                found.append(form)
        if not call.get("scope_derivable", True) and not extra_scopes:
            unknown_ids.add(mid)
            unknown_sessions.add(call["session_id"])
    return forms, unknown_ids, sorted(unknown_sessions)


def _safe_error(err: BaseException) -> str:
    """The class and the ORA-/DPY- codes of a driver error. Never its text: a
    connection error can name the DSN, the service, the wallet directory."""
    codes = sorted(set(_ERROR_CODE_RE.findall(str(err))))
    return type(err).__name__ + (": " + ", ".join(codes) if codes else "")


def live_check(
    memory_ids: list[str], args: argparse.Namespace
) -> tuple[dict[str, bool | None], str | None]:
    """Read-only existence check of memory_ids in Oracle. Returns
    (status_by_id, error_message); status True/False per id, None when the
    check could not run. Only SELECT COUNT(*) is ever issued, and no message
    carries the DSN, the wallet location or the text of a driver error."""
    try:
        import oracledb  # noqa: PLC0415 -- optional dependency, imported lazily
    except ImportError:
        return (
            {},
            "oracledb driver not importable in this Python; install it or run without --check-live",
        )

    table = (
        args.table or os.environ.get("HERMES_ORACLE_TABLE") or DEFAULT_TABLE
    ).strip()
    if not re.fullmatch(r"[A-Za-z0-9_]+", table):
        return {}, f"refusing unsafe table name {table!r}"
    user = args.user or os.environ.get("OCI_DB_USER")
    dsn = args.dsn or os.environ.get("OCI_DB_DSN")
    if not user or not dsn:
        return (
            {},
            "--check-live needs a DSN and user (flags or OCI_DB_DSN / OCI_DB_USER)",
        )
    password_env = args.password_env or "OCI_DB_PASSWORD"
    password = os.environ.get(password_env)
    if not password:
        return {}, f"password environment variable {password_env} is not set"

    connect_kwargs: dict[str, Any] = {"user": user, "password": password, "dsn": dsn}
    wallet = args.wallet_location or os.environ.get("OCI_WALLET_LOCATION")
    if wallet:
        connect_kwargs["config_dir"] = os.path.dirname(wallet) or None
        connect_kwargs["wallet_location"] = wallet
        wallet_password = os.environ.get(
            args.wallet_password_env or "OCI_WALLET_PASSWORD"
        )
        if wallet_password:
            connect_kwargs["wallet_password"] = wallet_password

    status: dict[str, bool | None] = {}
    try:
        conn = oracledb.connect(**connect_kwargs)
    except Exception as e:
        return {}, (
            f"Oracle connection failed ({_safe_error(e)}); the driver's message is not shown, "
            "it can name the DSN or the wallet"
        )
    try:
        with conn.cursor() as cur:
            for mid in memory_ids[: args.max_live_checks]:
                try:
                    cur.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE memory_id = :1", [mid]
                    )
                    row = cur.fetchone()
                    status[mid] = bool(row and int(row[0]) > 0)
                except Exception as e:
                    status[mid] = None
                    print(
                        f"WARN: cannot check {mid}: {_safe_error(e)}", file=sys.stderr
                    )
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return status, None


# -- classification ------------------------------------------------------------


def _norm(text: Any) -> str:
    return " ".join(str(text or "").split())


def _is_staging(mid: str, calls: list[dict[str, Any]]) -> bool:
    if mid.lower().startswith(STAGING_ID_PREFIX):
        return True
    return any("wal" in [str(t).lower() for t in c.get("tags") or []] for c in calls)


def _write_level(fn: str | None) -> str:
    if fn in ("oracle_add", "oracle_sync"):
        return "CRITICAL"
    return "HIGH" if fn in ("oracle_update", "oracle_chunk", "oracle_import") else "LOW"


def _order(call: dict[str, Any]) -> tuple[float, int]:
    return (call.get("timestamp") or 0, call.get("seq") or 0)


def _gap(
    level: str,
    call: dict[str, Any],
    status: str,
    *,
    count: int = 1,
    evidence: list[str] | None = None,
    plannable: bool = True,
) -> dict[str, Any]:
    content = str(call.get("content") or "")
    return {
        "level": level,
        "memory_id": call.get("memory_id"),
        "op_type": call.get("function_name"),
        "tags": call.get("tags", []),
        "content_preview": content[:500],
        "content_chars": len(content),
        "recovery_content": content,
        "facts": call.get("facts") or [],
        "chunk": call.get("chunk"),
        "args_cut": bool(call.get("args_cut")),
        "session_id": call.get("session_id", ""),
        "profile": call.get("profile"),
        "session_source": call.get("session_source"),
        "scoped_session": bool(call.get("scopes")),
        "message_id": call.get("message_id"),
        "timestamp": call.get("timestamp"),
        "status": status,
        "call_count": count,
        "failure_evidence": sorted(set(evidence or [])),
        "plannable": plannable,
        "source": "tool_call",
    }


def classify(
    write_calls: list[dict[str, Any]],
    prose_mentions: list[dict[str, Any]],
    failure_hits: list[dict[str, Any]],
    live_status: dict[str, bool | None],
    offline: bool,
    id_forms: dict[str, list[str]] | None = None,
    scope_unknown_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Judge every recorded write. Returns the gaps and everything that was
    looked at and is not one: refused writes, rows expected to be absent, and
    the ids left to verify.

    live_status maps a stored id to True/False (None or no entry: not
    checked). id_forms lists the stored forms of a memory_id (the id as given
    first, then its scoped forms); the row is present when any form is, and
    absent only when every form was checked and is not there."""
    id_forms = id_forms or {}
    scope_unknown_ids = scope_unknown_ids or set()
    gaps: list[dict[str, Any]] = []
    verify_ids: list[str] = []
    verify_absent: list[str] = []
    refused: dict[tuple[Any, ...], dict[str, Any]] = {}
    deleted: list[str] = []
    purged: list[str] = []
    promoted: list[dict[str, str]] = []
    failed_calls: list[dict[str, Any]] = (
        []
    )  # calls behind a gap: nearby mentions are about them

    def presence(mid: str) -> bool | None:
        states = [live_status.get(form) for form in id_forms.get(mid, [mid])]
        if any(s is True for s in states):
            return True
        return False if all(s is False for s in states) else None

    def note_refused(call: dict[str, Any]) -> None:
        key = (
            call.get("memory_id"),
            call["function_name"],
            call.get("refusal"),
            call.get("session_id"),
        )
        entry = refused.setdefault(
            key,
            {
                "memory_id": call.get("memory_id"),
                "op_type": call["function_name"],
                "refusal": call.get("refusal"),
                "session_id": call.get("session_id", ""),
                "profile": call.get("profile"),
                "timestamp": call.get("timestamp"),
                "call_count": 0,
            },
        )
        entry["call_count"] += 1

    ordered = sorted(write_calls, key=_order)
    # oracle_delete(session_id=...) removes every row of that session.
    purges = [
        (c["purge_session"], c.get("timestamp") or 0)
        for c in ordered
        if c.get("purge_session") and c.get("outcome", "unknown") == "success"
    ]

    by_id: dict[str, list[dict[str, Any]]] = {}
    without_id: list[dict[str, Any]] = []
    for call in ordered:
        if call.get("outcome") == "refused":
            note_refused(call)
            continue
        mid = call.get("memory_id")
        if mid:
            by_id.setdefault(mid, []).append(call)
        else:
            without_id.append(call)

    def promoted_final(mid: str, calls: list[dict[str, Any]]) -> str | None:
        """The final row a staging row was promoted to: a later write of the
        same content under an id that is not a staging id."""
        for staged in calls:
            text = _norm(staged.get("content"))
            if staged["function_name"] == "oracle_delete" or not text:
                continue
            for other in ordered:
                other_id = other.get("memory_id")
                if (
                    not other_id
                    or other_id == mid
                    or other.get("outcome") == "refused"
                    or other["function_name"] not in ("oracle_add", "oracle_update")
                    or _order(other) < _order(staged)
                    or _is_staging(other_id, [other])
                ):
                    continue
                if _norm(other.get("content")) == text:
                    return str(other_id)
        return None

    for mid, calls in by_id.items():
        expect = "present"
        last_write: dict[str, Any] | None = None  # latest write attempt
        good_write: dict[str, Any] | None = None  # latest write that did not fail
        failed_write: dict[str, Any] | None = (
            None  # latest failed write with no stored write after it
        )
        older_write: dict[str, Any] | None = (
            None  # the write before it that did not fail, if any
        )
        failed_delete: dict[str, Any] | None = None
        last_delete: dict[str, Any] | None = None
        for call in calls:
            outcome = call.get("outcome", "unknown")
            if call["function_name"] == "oracle_delete":
                if outcome == "error" and not call.get("not_found"):
                    failed_delete = call  # the row stays where it was
                else:
                    expect, last_delete, failed_delete, failed_write = (
                        "absent",
                        call,
                        None,
                        None,
                    )
                continue
            expect, last_write, last_delete, failed_delete = "present", call, None, None
            if outcome == "error":
                failed_write, older_write = call, good_write
            elif outcome == "success":
                good_write, failed_write = call, None
            else:
                good_write = call  # no shown outcome: it clears no failure before it
        exists = presence(mid)
        attempts = len(calls)

        if (
            expect == "present"
            and not failed_write
            and not failed_delete
            and last_write is not None
        ):
            # a purge of the session that wrote the row removes it like a delete
            writes = [c for c in calls if c["function_name"] != "oracle_delete"]
            for sid, when in purges:
                if all(
                    c.get("session_id") == sid and (c.get("timestamp") or 0) <= when
                    for c in writes
                ):
                    expect = "purged"
                    break

        if expect in ("absent", "purged"):
            how = "oracle_delete" if expect == "absent" else "the purge of its session"
            reference = last_delete or last_write or calls[-1]
            if exists is True:
                failed_calls.append(reference)
                gaps.append(
                    _gap(
                        "LOW",
                        {**reference, "function_name": "oracle_delete"},
                        f"PRESENT in Oracle after {how}: the delete did not land",
                        count=attempts,
                        plannable=False,
                    )
                )
            elif (
                exists is False
                or (expect == "purged")
                or reference.get("outcome") == "success"
                or reference.get("not_found")
            ):
                (deleted if expect == "absent" else purged).append(mid)
            elif offline:
                verify_absent.append(mid)  # a delete with no recorded result
            else:
                gaps.append(
                    _gap(
                        "MEDIUM",
                        reference,
                        "Oracle check unavailable for this id",
                        count=attempts,
                        plannable=False,
                    )
                )
            continue

        if failed_delete is not None:
            if exists is False:
                deleted.append(mid)  # the row is gone whatever the reply said
                continue
            failed_calls.append(failed_delete)
            status = (
                "PRESENT in Oracle after oracle_delete: the delete reported an error and did not land"
                if exists is True
                else "oracle_delete reported an error; the row may still be present"
            )
            gaps.append(
                _gap(
                    "LOW",
                    failed_delete,
                    status,
                    count=attempts,
                    evidence=failed_delete.get("result_evidence"),
                    plannable=False,
                )
            )
            continue

        if last_write is None:
            continue  # only deletes, and each is settled above
        staging = _is_staging(mid, calls)
        if staging:
            final = promoted_final(mid, calls)
            if final:
                # the final row is judged under its own id; this one may be gone
                promoted.append({"memory_id": mid, "final_memory_id": final})
                continue
        fn = last_write["function_name"]
        if failed_write is not None:
            evidence = failed_write.get("result_evidence")
            # a later write of the id with no shown outcome: the failure stands, and
            # the latest attempt is the one reported and planned
            retried = last_write is not failed_write
            if exists is True:
                if fn != "oracle_update" and older_write is None:
                    continue  # the row is there and no older version of it is known
                failed_calls.append(failed_write)
                what = (
                    "a write reported an error and the later write has no shown outcome"
                    if retried
                    else "the latest write reported an error"
                )
                gaps.append(
                    _gap(
                        "MEDIUM",
                        last_write,
                        f"PRESENT in Oracle, but {what}: the row may hold older content",
                        count=attempts,
                        evidence=evidence,
                    )
                )
                continue
            failed_calls.append(failed_write)
            if retried:
                status = (
                    "MISSING from Oracle (verified); a tool result reported an error and the later write "
                    "has no shown outcome"
                    if exists is False
                    else "A tool result reports an error and the later write of this id has no shown outcome; "
                    "presence unverified"
                )
            else:
                status = (
                    "MISSING from Oracle (verified); the tool result reported an error"
                    if exists is False
                    else "Tool result reports an error; presence unverified"
                )
            gaps.append(
                _gap(
                    _write_level(fn),
                    last_write,
                    status,
                    count=attempts,
                    evidence=evidence,
                )
            )
            continue
        if exists is True:
            continue  # verified present: not a gap
        if exists is None:
            if offline:
                verify_ids.append(mid)  # nothing suspicious about it; just unconfirmed
            else:
                gaps.append(
                    _gap(
                        "MEDIUM",
                        last_write,
                        "Oracle check unavailable for this id",
                        count=attempts,
                    )
                )
            continue
        if mid in scope_unknown_ids:
            gaps.append(
                _gap(
                    "MEDIUM",
                    last_write,
                    "Not found under the id as given; the session may be user-scoped in a way its data does not "
                    "record, so its rows cannot be verified this way (name the scope with --scope-id)",
                    count=attempts,
                    plannable=False,
                )
            )
        elif staging:
            gaps.append(
                _gap(
                    "MEDIUM",
                    last_write,
                    "Staging row absent, and this history records neither its delete nor a final row with its content",
                    count=attempts,
                )
            )
        else:
            said = (
                "; the tool result reported success"
                if last_write.get("outcome") == "success"
                else ""
            )
            gaps.append(
                _gap(
                    _write_level(fn),
                    last_write,
                    "MISSING from Oracle (verified)" + said,
                    count=attempts,
                )
            )

    # Writes without a caller-chosen id: nothing to look up, so the call's own
    # result is all there is. The same content stored by a later call of the
    # same session is a retry that landed, and only that clears the failures
    # before it. A call with no shown outcome (no result recorded, an empty
    # one, a stub with no original) clears nothing; it is reported itself,
    # unless a call of the same content in the session is shown as stored.
    groups: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for call in without_id:
        fn = call["function_name"]
        if call.get("purge_session"):
            if call.get("outcome") == "error":
                failed_calls.append(call)
                gaps.append(
                    _gap(
                        "LOW",
                        call,
                        "oracle_delete of a whole session reported an error; its rows may still be present",
                        evidence=call.get("result_evidence"),
                        plannable=False,
                    )
                )
            continue
        if fn == "oracle_delete":
            continue
        chunk = call.get("chunk") or {}
        key = (
            call.get("session_id"),
            fn,
            _norm(call.get("content")),
            tuple(call.get("facts") or []),
            chunk.get("file_path"),
        )
        groups.setdefault(key, []).append(call)
    for calls in groups.values():
        failures: list[dict[str, Any]] = []
        unknowns: list[dict[str, Any]] = []
        stored = False
        for call in calls:
            outcome = call.get("outcome", "unknown")
            if outcome == "error":
                failures.append(call)
            elif outcome == "success":
                failures, stored = [], True
            else:
                unknowns.append(call)
        if failures:
            latest = failures[-1]
            failed_calls.append(latest)
            gaps.append(
                _gap(
                    _write_level(latest["function_name"]),
                    latest,
                    "Tool result reports an error; the call had no memory_id, so presence cannot be checked",
                    count=len(failures),
                    evidence=[
                        lbl for c in failures for lbl in c.get("result_evidence") or []
                    ],
                )
            )
        if unknowns and not stored:
            latest = unknowns[-1]
            why = (
                "its tool result was pruned to a stub and no original is stored"
                if latest.get("result_pruned")
                else "no tool result is recorded for it, or an empty one"
            )
            # MEDIUM, like a write with an id that the live check could not decide. The
            # content is planned once: a failed call of the group already carries it.
            gaps.append(
                {
                    **_gap(
                        "MEDIUM",
                        latest,
                        f"Outcome not shown: {why}; the call had no memory_id, so presence cannot be checked",
                        count=len(unknowns),
                        plannable=not failures,
                    ),
                    "outcome_unknown": True,
                }
            )

    refused_ids = {entry["memory_id"] for entry in refused.values()}
    for mention in prose_mentions:
        mid = mention.get("memory_id")
        if mid and (mid in by_id or mid in refused_ids):
            continue  # the id has real tool calls in this history, and they are judged above
        gaps.append(
            {
                **_gap(
                    "MEDIUM" if mid else "LOW",
                    mention,
                    "Quoted in conversation text; no tool call recorded"
                    + (" -- memory_id unverified" if mid else ""),
                ),
                "tags": [],
                "source": "prose_mention",
            }
        )

    # Commentary on a failed call (within an hour of it, same session) is that
    # call's gap already. The other mentions are reported once per session:
    # a message that names an error code is no lost write.
    mentions: dict[str, list[dict[str, Any]]] = {}
    for hit in failure_hits:
        near_failed_call = any(
            c.get("session_id") == hit["session_id"]
            and (
                hit["timestamp"] is None
                or c.get("timestamp") is None
                or abs(hit["timestamp"] - c["timestamp"]) <= 3600
            )
            for c in failed_calls
        )
        if not near_failed_call:
            mentions.setdefault(hit["session_id"], []).append(hit)
    for session_id, hits in mentions.items():
        first, latest = hits[0], hits[-1]
        labels = sorted({label for hit in hits for label in hit["labels"]})
        status = "Failure signature without a matching write call: " + ", ".join(labels)
        if len(hits) > 1:
            status = (
                f"Failure signatures in {len(hits)} messages of this session, none of them the result "
                "of a write call: " + ", ".join(labels)
            )
        gaps.append(
            {
                **_gap(
                    "LOW",
                    {
                        "session_id": session_id,
                        "message_id": latest["message_id"],
                        "timestamp": latest["timestamp"],
                        "content": first["excerpt"],
                        "profile": first.get("profile"),
                        "session_source": first.get("session_source"),
                    },
                    status,
                    count=len(hits),
                    evidence=labels,
                    plannable=False,
                ),
                "op_type": None,
                "recovery_content": "",
                "source": "failure_mention",
            }
        )

    level_order = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "LOW": 3}
    gaps.sort(
        key=lambda g: (
            level_order.get(g["level"], 99),
            -g["call_count"],
            -(g["timestamp"] or 0),
        )
    )
    return {
        "gaps": gaps,
        "verify_ids": sorted(set(verify_ids)),
        "verify_absent_ids": sorted(set(verify_absent)),
        "refused": sorted(
            refused.values(), key=lambda r: (r["timestamp"] or 0, str(r["memory_id"]))
        ),
        "accounted_for": {
            "deleted": sorted(set(deleted)),
            "purged_with_session": sorted(set(purged)),
            "staging_promoted": sorted(promoted, key=lambda p: p["memory_id"]),
        },
    }


def analyze(
    write_calls: list[dict[str, Any]],
    prose_mentions: list[dict[str, Any]],
    failure_hits: list[dict[str, Any]],
    live_status: dict[str, bool | None],
    offline: bool,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Build the gap list: one entry per memory_id that is not where its
    history says it should be, one per failed write without an id and one per
    write without an id whose outcome is not shown, plus one per prose
    mention and per failure mention with no failed call behind it.

    Returns (gaps, verify_ids). A write whose presence could not be checked
    and whose own result is no error is NOT a gap: its memory_id goes into
    verify_ids for oracle_get confirmation instead. See classify() for the
    rest of what was looked at."""
    result = classify(write_calls, prose_mentions, failure_hits, live_status, offline)
    return result["gaps"], result["verify_ids"]


def recovery_plan(gaps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The calls to re-run for recoverable gaps, each with the whole content
    the session state holds. Nothing here executes: an operator confirms each
    entry before the agent re-issues it."""
    plan = []
    for gap in gaps:
        if gap["level"] not in ("CRITICAL", "HIGH", "MEDIUM") or not gap.get(
            "plannable", True
        ):
            continue
        content = gap.get("recovery_content") or ""
        facts = gap.get("facts") or []
        chunk = gap.get("chunk") or {}
        from_prose = gap["source"] == "prose_mention"
        if from_prose and not gap.get("memory_id"):
            continue  # no id and only a prose fragment: not safely recoverable
        as_chunk = gap.get("op_type") == "oracle_chunk" and not from_prose
        if (
            not content.strip()
            and not facts
            and not (as_chunk and chunk.get("file_path"))
        ):
            continue
        entry: dict[str, Any] = {
            "action": "oracle_chunk" if as_chunk else "oracle_add",
            "memory_id": None if as_chunk else gap.get("memory_id"),
            "tags": [] if as_chunk else gap.get("tags", []),
            "content": content,
            "content_chars": len(content),
            "content_source": (
                "conversation_text" if from_prose else "tool_call_arguments"
            ),
            "truncated": False,
            "gap_level": gap["level"],
            "source_session": gap.get("session_id"),
        }
        if facts:
            entry["facts"] = facts
        if as_chunk:
            # A document is planned whole, as the call that lost it: one
            # oracle_add cut at a length limit would drop the rest (#65).
            for key in ("max_words", "overlap"):
                if chunk.get(key) is not None:
                    entry[key] = chunk[key]
            if chunk.get("file_path"):
                entry["file_path"] = chunk["file_path"]
                if not content:
                    entry["note"] = (
                        "the document was read from this file; its text is not in the session "
                        "state, so the call is re-issued with the file"
                    )
        if gap.get("args_cut") and not from_prose:
            entry["truncated"] = True
            entry["recovered_chars"] = len(content)
            entry["missing_chars"] = None
            entry["truncation"] = (
                f"truncated: the recorded call arguments end early. {len(content)} characters were recovered; "
                "how many are missing is not recorded in the session state"
            )
        if gap.get("outcome_unknown"):
            entry["note"] = (entry["note"] + "; " if entry.get("note") else "") + (
                "the outcome of the original call is not shown: it may have been stored. Without a memory_id "
                "a call that is issued again adds new rows, so search for the content first"
            )
        if gap.get("scoped_session"):
            entry["scope_note"] = (
                "written in a session with a session key or user id: if that session was user-scoped, "
                "re-issue the call in a session of the same user, or the row is stored for the operator"
            )
        plan.append(entry)
    return plan


# -- log scan --------------------------------------------------------------------


def _log_files(paths: list[str]) -> tuple[list[str], list[str]]:
    """The log files under *paths* (a directory: its *.log files and their
    rotations, *.log.1 ... and *.log.N.gz; a file: itself), and what was wrong."""
    files: list[str] = []
    problems: list[str] = []
    for raw in paths:
        path = os.path.expanduser(raw)
        if os.path.isdir(path):
            try:
                names = sorted(os.listdir(path))
            except OSError as e:
                problems.append(f"cannot list {raw}: {type(e).__name__}")
                continue
            files += [
                os.path.join(path, n)
                for n in names
                if _LOG_FILE_RE.search(n) and os.path.isfile(os.path.join(path, n))
            ]
        elif os.path.isfile(path):
            files.append(path)
        else:
            problems.append(f"not found: {raw}")
    return files, problems


def _split_log_line(
    line: str,
) -> tuple[str | None, str | None, str | None, str | None] | None:
    """(timestamp, level, session tag, message) of a dated log line; None for
    a line with no date (a continuation, or a bare message). A dated line in
    a shape that is not known has no message: it is not guessed at."""
    for pattern in _LOG_LINE_RES:
        m = pattern.match(line)
        if m:
            return m.group("ts"), m.group("level"), m.group("tag"), m.group("msg")
    if _LOG_DATED_RE.match(line):
        return None, None, None, None
    return None


def _match_loss(message: str) -> tuple[str, re.Match[str]] | None:
    for kind, pattern in LOG_LOSS_PATTERNS:
        m = pattern.match(message)
        if m:
            return kind, m
    return None


def _last_field(text: str, name: str) -> str | None:
    """The value of the last ' name=value' of a line: the plugin puts its
    identifiers after the error text."""
    found = re.findall(r"(?:^|[\s;(])" + name + r"=(\S+)", text)
    if not found:
        return None
    value = found[-1].rstrip(";,)")
    if value in ("", "-", "None", "?") or not _LOG_ID_RE.fullmatch(value):
        return None
    return value


def _loss_event(
    kind: str, m: re.Match[str], full: str, stamp: str | None, tag: str | None
) -> dict[str, Any]:
    groups = m.groupdict()
    if kind == "loss-summary":
        drops = {}
        for pair in groups["drops"].split():
            name, _, count = pair.partition("=")
            if count.isdigit():
                drops[name] = int(count)
        session = groups["session"]
        return {
            "kind": kind,
            "when": groups["when"],
            "total": int(groups["total"]),
            "write_drops": drops,
            "write_failures": int(groups["failures"]),
            "session": None if session == "-" else session,
            "kept_for_retry": int(groups["kept"]) if groups.get("kept") else None,
            "timestamp": stamp,
        }
    reason_text = (groups.get("reason") or "") + full[m.end() :]
    session = _last_field(full, "session")
    session_from = "line" if session else None
    if not session and tag:
        session, session_from = tag, "log tag"
    attempt = re.findall(r"(?:^|[\s;])attempt=(\d+/\d+)", full)
    kept = _LOG_KEPT_RE.findall(full)
    return {
        "kind": kind,
        "row_kind": _last_field(full, "kind"),
        "memory_id": _last_field(full, "memory_id"),
        "session": session,
        "session_from": session_from,
        "action": groups.get("action") or _last_field(full, "action"),
        "step": _last_field(full, "step"),
        "target": _last_field(full, "target"),
        "skill": groups.get("skill"),
        "attempt": attempt[-1] if attempt else None,
        # kept in the plugin's local store, to be written again (#63); None on
        # a line that does not say (an older plugin, or a write never kept)
        "kept": (kept[-1][0] == "yes") if kept else None,
        "not_kept_reason": (
            (kept[-1][1] or None) if kept and kept[-1][0] == "no" else None
        ),
        "reason": next((r for r in LOG_REASONS if r in reason_text), None),
        "error_codes": sorted(set(_ERROR_CODE_RE.findall(reason_text))),
        "timestamp": stamp,
        "source": "log",
        "recoverable": False,
    }


def scan_logs(paths: list[str]) -> dict[str, Any]:
    """Read the plugin's drop and failure WARNINGs from log files.

    Only the lines the plugin writes for a lost row or event are read, in the
    shapes of LOG_LOSS_PATTERNS at the start of a WARNING's message; any other
    line is ignored, never guessed at. agent.log and errors.log both receive
    every WARNING, so a line found in two logs is one event, while a log and
    its rotations (agent.log, agent.log.1 ...) are one stream: the same line
    twice in one stream is two events."""
    files, problems = _log_files(paths)
    # event key -> {stream: count}; the first record seen for a key is kept
    counts: dict[tuple[Any, ...], Counter[str]] = {}
    records: dict[tuple[Any, ...], dict[str, Any]] = {}
    lines_read = 0
    files_read = 0

    def close(stream: str, open_record: dict[str, Any] | None) -> None:
        if open_record is None:
            return
        full = "\n".join([open_record["message"], *open_record["more"]])
        key = (open_record["stamp"], full)
        counts.setdefault(key, Counter())[stream] += 1
        if key not in records:
            records[key] = _loss_event(
                open_record["kind"],
                open_record["match"],
                full,
                open_record["stamp"],
                open_record["tag"],
            )
            records[key]["file"] = os.path.basename(stream)

    for path in files:
        stream = re.sub(r"(\.\d+)?(\.gz)?$", "", path)
        opener: Any = gzip.open if path.endswith(".gz") else open
        try:
            with opener(path, "rt", encoding="utf-8", errors="replace") as fh:
                files_read += 1
                current: dict[str, Any] | None = None
                for raw in fh:
                    lines_read += 1
                    line = raw.rstrip("\r\n")
                    parts = _split_log_line(line)
                    if (
                        parts is None
                    ):  # no date: a bare message or the next line of an error text
                        hit = _match_loss(line)
                        if hit:
                            close(stream, current)
                            current = {
                                "kind": hit[0],
                                "match": hit[1],
                                "message": line,
                                "more": [],
                                "stamp": None,
                                "tag": None,
                            }
                        elif (
                            current is not None
                            and len(current["more"]) < _LOG_MAX_CONTINUATION
                        ):
                            current["more"].append(line)
                        continue
                    close(stream, current)
                    current = None
                    stamp, level, tag, message = parts
                    if message is None or level not in _LOG_LOSS_LEVELS:
                        continue
                    hit = _match_loss(message)
                    if hit:
                        current = {
                            "kind": hit[0],
                            "match": hit[1],
                            "message": message,
                            "more": [],
                            "stamp": stamp,
                            "tag": tag,
                        }
                close(stream, current)
        except (OSError, EOFError) as e:
            problems.append(f"cannot read {os.path.basename(path)}: {type(e).__name__}")

    events: list[dict[str, Any]] = []
    summaries: list[dict[str, Any]] = []
    for key, record in records.items():
        record["count"] = max(counts[key].values())
        (summaries if record["kind"] == "loss-summary" else events).append(record)
    order = lambda r: (r["timestamp"] is None, r["timestamp"] or "")  # noqa: E731
    events.sort(key=order)
    summaries.sort(key=order)
    by_kind: Counter[str] = Counter()
    by_session: Counter[str] = Counter()
    for event in events:
        by_kind[event["kind"]] += event["count"]
        by_session[event["session"] or "(no session on the line)"] += event["count"]
    return {
        "logs": {
            "paths": list(paths),
            "files_read": files_read,
            "lines_read": lines_read,
            "problems": problems,
        },
        "events": events,
        "events_total": sum(by_kind.values()),
        "events_kept": sum(e["count"] for e in events if e.get("kept")),
        "by_kind": dict(sorted(by_kind.items())),
        "by_session": dict(sorted(by_session.items())),
        "summaries": summaries,
    }


def _iso(epoch: Any) -> str | None:
    try:
        return datetime.fromtimestamp(float(epoch), tz=timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def read_backlog_store(path: str) -> dict[str, Any] | None:
    """What waits in the plugin's local store of kept rows (#63); None when
    there is no such file. The file is opened read-only and only identifiers,
    times, counts and error codes are selected: a row's text, its metadata,
    its scope and its error line are never read. A file that cannot be read
    is reported under "problem" and left as it is."""
    path = os.path.expanduser(path)
    if not os.path.isfile(path):
        return None
    result: dict[str, Any] = {
        "path": path,
        "problem": None,
        "rows": 0,
        "waiting": 0,
        "parked": 0,
        "bytes": 0,
        "by_kind": {},
        "by_error": {},
        "with_scope": 0,
        "entries": [],
        "note": BACKLOG_NOTE,
    }
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version != BACKLOG_SCHEMA_VERSION:
                result["problem"] = (
                    f"schema version {version}; this script reads version "
                    f"{BACKLOG_SCHEMA_VERSION}"
                )
                return result
            rows = conn.execute(
                "SELECT memory_id, kind, session_id, scoped, kept_at, reason, error_code, replay_error, "
                "attempts, parked, bytes FROM backlog ORDER BY seq"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as e:
        result["problem"] = f"cannot read the store: {type(e).__name__}"
        return result
    by_kind: Counter[str] = Counter()
    by_error: Counter[str] = Counter()
    for (
        memory_id,
        kind,
        session,
        scoped,
        kept_at,
        reason,
        code,
        replay_error,
        attempts,
        parked,
        size,
    ) in rows:
        error = str(replay_error or code or reason or "?")
        by_kind[str(kind)] += 1
        by_error[error] += 1
        result["entries"].append(
            {
                "memory_id": memory_id,
                "row_kind": kind,
                "session": session,
                "scoped": bool(scoped),
                "kept_at": _iso(kept_at),
                "error": error,
                "attempts": int(attempts or 0),
                "parked": bool(parked),
                "source": "store",
            }
        )
        result["bytes"] += int(size or 0)
        result["parked"] += 1 if parked else 0
        result["with_scope"] += 1 if scoped else 0
    result["rows"] = len(rows)
    result["waiting"] = len(rows) - result["parked"]
    result["by_kind"] = dict(sorted(by_kind.items()))
    result["by_error"] = dict(sorted(by_error.items()))
    return result


def collect_background_losses(
    log_paths: list[str] | None,
    sessions_by_id: dict[str, dict[str, Any]],
    backlog_path: str | None = None,
) -> dict[str, Any] | None:
    """What is known about the rows the provider could not write on its own,
    from every source that records them; None when none was read.

    Two sources. The log scan (--logs) names every row and event that was
    lost or kept; a log line never carries content. The plugin's local store
    (#63, *backlog_path*) holds the rows that were kept to be written again:
    it is listed under "backlog", by identifier. Those rows carry their
    content, but the plugin writes them again itself, so this script neither
    reads the content nor plans a recovery for them. Every event and entry
    names its "source"."""
    backlog = read_backlog_store(backlog_path) if backlog_path else None
    if not log_paths and backlog is None:
        return None
    result = scan_logs(log_paths or [])
    result["logs"]["read"] = bool(log_paths)
    for event in result["events"]:
        row = sessions_by_id.get(event["session"] or "")
        event["profile"] = (str(row.get("profile_name") or "") or None) if row else None
    result["sources"] = [
        name
        for name, on in (("logs", bool(log_paths)), ("store", backlog is not None))
        if on
    ]
    result["backlog"] = backlog
    result["recoverable"] = False
    result["note"] = LOG_NO_CONTENT_NOTE
    return result


# -- report ----------------------------------------------------------------------


def build_report(
    db_path: str,
    sessions: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    write_calls: list[dict[str, Any]],
    result: dict[str, Any],
    plan: list[dict[str, Any]],
    offline: bool,
    live_error: str | None,
    scope_check: dict[str, Any],
    background: dict[str, Any] | None,
    write_loss_notes: list[dict[str, Any]],
    rows_read: dict[str, Any],
) -> dict[str, Any]:
    """The whole report as one structure: the JSON report is this, and the
    text report is written from it."""
    gaps = result["gaps"]
    epochs = [e for e in (_as_epoch(m.get("timestamp")) for m in messages) if e]
    outcomes = Counter(c.get("outcome", "unknown") for c in write_calls)

    has_profiles = any(str(s.get("profile_name") or "") for s in sessions)
    by_profile: dict[str, dict[str, Any]] = {}

    def bucket(profile: Any) -> dict[str, Any]:
        return by_profile.setdefault(
            str(profile or NO_PROFILE),
            {
                "sessions": 0,
                "write_calls": 0,
                "gaps": {},
                "refused_writes": 0,
                "background_losses": 0,
            },
        )

    if has_profiles:
        for session in sessions:
            bucket(session.get("profile_name"))["sessions"] += 1
        for call in write_calls:
            bucket(call.get("profile"))["write_calls"] += 1
        for gap in gaps:
            levels = bucket(gap.get("profile"))["gaps"]
            levels[gap["level"]] = levels.get(gap["level"], 0) + 1
        for entry in result["refused"]:
            bucket(entry.get("profile"))["refused_writes"] += entry["call_count"]
        for event in (background or {}).get("events", []):
            if event.get("profile"):
                bucket(event["profile"])["background_losses"] += event["count"]

    hidden = ("recovery_content", "plannable", "scoped_session", "outcome_unknown")
    return {
        "state_db": db_path,
        "sessions_scanned": len(sessions),
        "messages_analyzed": len(messages),
        "rows_read": {
            **rows_read,
            "write_calls_archived_only": sum(
                1 for c in write_calls if c.get("archived_only")
            ),
            "pruned_results": {
                "judged_by_original": sum(
                    1 for c in write_calls if c.get("stub_replaced")
                ),
                "stub_only": sum(1 for c in write_calls if c.get("result_pruned")),
            },
        },
        "window": {
            "first": _fmt_ts(min(epochs)) if epochs else None,
            "last": _fmt_ts(max(epochs)) if epochs else None,
        },
        "sessions_by_source": dict(
            sorted(Counter(str(s.get("source") or "?") for s in sessions).items())
        ),
        "sessions_by_profile": (
            dict(
                sorted(
                    Counter(
                        str(s.get("profile_name") or NO_PROFILE) for s in sessions
                    ).items()
                )
            )
            if has_profiles
            else {}
        ),
        "write_calls": {
            "total": len(write_calls),
            "stored": outcomes.get("success", 0),
            "failed": outcomes.get("error", 0),
            "refused": outcomes.get("refused", 0),
            "no_result": outcomes.get("unknown", 0),
        },
        "offline_mode": offline,
        "live_check_error": live_error,
        "scope_check": scope_check,
        "gaps": [{k: v for k, v in gap.items() if k not in hidden} for gap in gaps],
        "summary": dict(Counter(g["level"] for g in gaps)),
        "by_profile": dict(sorted(by_profile.items())),
        "refused_writes": result["refused"],
        "accounted_for": result["accounted_for"],
        "write_loss_notes": write_loss_notes,
        "background_losses": background,
        "verify_memory_ids": result["verify_ids"],
        "verify_absent_ids": result["verify_absent_ids"],
        "recovery_plan": plan,
    }


def _counts(counter: dict[str, int]) -> str:
    return ", ".join(
        f"{k}:{v}" for k, v in sorted(counter.items(), key=lambda kv: (-kv[1], kv[0]))
    )


def _plan_lines(entry: dict[str, Any]) -> list[str]:
    """One plan entry of the text report. The content is never printed: its
    size is, and the JSON report holds the text."""
    size = f"<{entry['content_chars']} chars; text in the JSON report>"
    if entry.get("facts"):
        size = f"<{len(entry['facts'])} facts; text in the JSON report>"
    if entry["action"] == "oracle_chunk":
        parts = []
        if entry.get("content_chars"):
            parts.append(f"content={size}")
        if entry.get("file_path"):
            parts.append("file_path=<in the JSON report>")
        parts += [f"{k}={entry[k]!r}" for k in ("max_words", "overlap") if k in entry]
        lines = ["oracle_chunk(" + ", ".join(parts) + ")"]
        if not entry["truncated"] and entry.get("content_chars"):
            lines.append("  the whole document, as the session recorded it")
    else:
        head = (
            f"oracle_add(memory_id={entry['memory_id']!r}, "
            if entry.get("memory_id")
            else "oracle_add("
        )
        key = "facts" if entry.get("facts") else "content"
        lines = [
            head + f"tags={entry.get('tags') or []!r},",
            f"           {key}={size})",
        ]
    if entry["truncated"]:
        lines.append(f"  TRUNCATED: {entry['truncation']}")
    if entry.get("content_source") == "conversation_text":
        lines.append(
            "  content: the conversation text around the quoted call, not the fact itself"
        )
    if entry.get("note"):
        lines.append(f"  note: {entry['note']}")
    if entry.get("scope_note"):
        lines.append(f"  scope: {entry['scope_note']}")
    return lines


def format_report(report: dict[str, Any]) -> str:
    """The text report. It names ids, sessions, sizes and statuses, and never
    prints memory content."""
    rule = "=" * 60
    gaps = report["gaps"]
    lines = [rule, "ORACLE WRITE AUDIT", rule]
    lines.append(f"State DB: {report['state_db']}")
    lines.append(f"Sessions scanned: {report['sessions_scanned']}")
    lines.append(f"Messages analyzed: {report['messages_analyzed']}")
    rows = report["rows_read"]
    if rows["archive_flag"]:
        line = (
            f"Rows read: {rows['live']} live, {rows['archived']} archived by a compaction or a prune "
            "(their calls ran, and are judged)"
        )
        if rows["copies_counted_once"]:
            line += f"; {rows['copies_counted_once']} of them are copies of a row already read, counted once"
        lines.append(line)
    else:
        lines.append(
            f"Rows read: {rows['live']} live (this store has no archive flag: an older Hermes)"
        )
    removed = rows["removed_write_calls"]
    line = (
        f"Not judged: {removed['not_judged']} oracle write call(s) in rows removed by rewind, undo or "
        f"replace ({rows['removed']} such row(s) in all)"
    )
    if removed["not_judged"]:
        line += "; such a call may have run"
    if removed["copies_of_judged_calls"]:
        line += (
            f". {removed['copies_of_judged_calls']} more call(s) there are originals of rows a compaction "
            "carried forward, and are judged through their copy"
        )
    lines.append(line)
    pruned = rows["pruned_results"]
    if pruned["judged_by_original"] or pruned["stub_only"]:
        lines.append(
            f"Pruned results: {pruned['judged_by_original']} judged by the archived original, "
            f"{pruned['stub_only']} left as a stub only (never read as stored)"
        )
    if report["window"]["first"]:
        lines.append(
            f"Window: {report['window']['first']} .. {report['window']['last']}"
        )
    if report["sessions_by_source"]:
        lines.append("Session sources: " + _counts(report["sessions_by_source"]))
    if report["sessions_by_profile"]:
        lines.append("Profiles: " + _counts(report["sessions_by_profile"]))
    calls = report["write_calls"]
    lines.append(
        f"Oracle write calls: {calls['total']} (stored {calls['stored']}, failed {calls['failed']}, "
        f"refused {calls['refused']}, no result recorded {calls['no_result']})"
        + (
            f"; {rows['write_calls_archived_only']} of them only in archived rows"
            if rows["write_calls_archived_only"]
            else ""
        )
    )
    if report["offline_mode"] and report["live_check_error"]:
        lines.append(
            f"Mode: live check requested but unavailable: {report['live_check_error']}"
        )
    elif report["offline_mode"]:
        lines.append("Mode: offline (no Oracle cross-check; gaps need verification)")
    else:
        lines.append("Mode: live check (read-only)")
    unknown = report["scope_check"]["sessions_scope_unknown"]
    if unknown:
        lines.append(
            f"Scope: {len(unknown)} session(s) may be user-scoped in a way the session data does not record; "
            "their rows cannot be verified this way and are not reported as missing (see --scope-id)"
        )

    lines += ["", rule, "GAPS DETECTED", rule]
    if not gaps:
        lines.append("No gaps detected. Every recorded Oracle write is accounted for.")
    else:
        grouped = bool(report["by_profile"])
        profiles = (
            sorted({str(g.get("profile") or NO_PROFILE) for g in gaps})
            if grouped
            else [""]
        )
        number = 0
        for profile in profiles:
            own = [
                g
                for g in gaps
                if not grouped or str(g.get("profile") or NO_PROFILE) == profile
            ]
            if grouped:
                lines += ["", f"--- Profile: {profile} ({len(own)} gap(s)) ---"]
            for gap in own:
                number += 1
                lines += [
                    "",
                    f"[{gap['level']}] Gap #{number}",
                    f"  Memory ID: {gap.get('memory_id') or 'N/A'}",
                    f"  Session: {gap['session_id'][:48]}"
                    + (
                        f" ({gap['session_source']})"
                        if gap.get("session_source")
                        else ""
                    ),
                    f"  Time: {_fmt_ts(gap.get('timestamp'))}",
                    f"  Attempted: {gap.get('op_type') or '(none recorded)'}",
                ]
                if gap.get("tags"):
                    lines.append(f"  Tags: {', '.join(gap['tags'])}")
                if gap.get("call_count", 1) > 1:
                    what = (
                        "Messages"
                        if gap["source"] == "failure_mention"
                        else "Attempts recorded"
                    )
                    lines.append(f"  {what}: {gap['call_count']}")
                if gap.get("failure_evidence"):
                    lines.append(
                        f"  Failure evidence: {', '.join(gap['failure_evidence'])}"
                    )
                if gap.get("content_chars"):
                    lines.append(
                        f"  Content: {gap['content_chars']} chars (not printed; see the JSON report)"
                    )
                lines.append(f"  Status: {gap['status']}")
        lines += ["", rule, "SUMMARY", rule]
        for level in ("CRITICAL", "HIGH", "MEDIUM", "LOW"):
            if report["summary"].get(level):
                lines.append(f"  {level}: {report['summary'][level]}")
        lines.append(f"  Total: {len(gaps)}")

    if report["by_profile"]:
        lines += ["", rule, "BY PROFILE", rule]
        for profile, data in report["by_profile"].items():
            levels = (
                ", ".join(
                    f"{lvl} {data['gaps'][lvl]}"
                    for lvl in ("CRITICAL", "HIGH", "MEDIUM", "LOW")
                    if data["gaps"].get(lvl)
                )
                or "none"
            )
            line = (
                f"  {profile}: {data['sessions']} session(s), {data['write_calls']} write call(s), "
                f"gaps: {levels}, refused: {data['refused_writes']}"
            )
            if report["background_losses"] is not None:
                line += f", logged losses: {data['background_losses']}"
            lines.append(line)

    accounted = report["accounted_for"]
    refused = report["refused_writes"]
    if refused or any(accounted.values()):
        lines += ["", rule, "ACCOUNTED FOR (not gaps)", rule]
        if accounted["deleted"]:
            lines.append(
                f"Deleted in this history, expected to be absent: {len(accounted['deleted'])}"
            )
        if accounted["purged_with_session"]:
            lines.append(
                f"Removed with the purge of their session: {len(accounted['purged_with_session'])}"
            )
        for pair in accounted["staging_promoted"]:
            lines.append(
                f"Staging row {pair['memory_id']} was promoted to {pair['final_memory_id']} "
                "(the final row is the one checked)"
            )
        if refused:
            lines.append(
                f"Refused by the plugin by design (not lost, not planned): {len(refused)}"
            )
            for entry in refused:
                lines.append(
                    f"  {entry['op_type']}({entry.get('memory_id') or 'no memory_id'}): "
                    f"{entry['refusal']}"
                    + (f" x{entry['call_count']}" if entry["call_count"] > 1 else "")
                )

    notes = report["write_loss_notes"]
    background = report["background_losses"]
    lines += ["", rule, "BACKGROUND AND LIFECYCLE LOSSES", rule]
    for note in notes:
        drops = " ".join(f"{k}={v}" for k, v in note["write_drops"].items())
        lines.append(
            f"Session {note['session_id'][:48]}: the provider's write-loss note was on {note['replies']} "
            f"tool repl{'y' if note['replies'] == 1 else 'ies'} (write_drops {drops}; "
            f"write_failures={note['write_failures']}); the log says which rows"
        )
    if background is None or not background["logs"].get("read", True):
        lines.append(
            "The logs were not read. Rows the provider writes on its own (turns, session notes, "
            "skill use, the memory mirror, skill events) are not in state.db: the plugin reports "
            "each lost one in its log. Read them with --logs DIR."
        )
    else:
        logs = background["logs"]
        lines.append(
            f"Log files read: {logs['files_read']} ({logs['lines_read']} lines)"
        )
        for problem in logs["problems"]:
            lines.append(f"  problem: {problem}")
        if not background["events"] and not background["summaries"]:
            lines.append("No loss WARNING of the plugin in these logs.")
        else:
            lines.append(f"Rows and events reported lost: {background['events_total']}")
            if background.get("events_kept"):
                lines.append(
                    f"  of these kept in the plugin's local store, to be written again: "
                    f"{background['events_kept']}"
                )
            for kind, count in background["by_kind"].items():
                lines.append(f"  {kind}: {count}")
            lines.append("By session:")
            for session, count in background["by_session"].items():
                lines.append(f"  {session[:48]}: {count}")
            if background["events"]:
                lines.append("Events:")
            for event in background["events"][:_TEXT_EVENT_LIMIT]:
                fields = [event["timestamp"] or "(no time)", event["kind"]]
                for label, key in (
                    ("kind", "row_kind"),
                    ("memory_id", "memory_id"),
                    ("session", "session"),
                    ("skill", "skill"),
                    ("action", "action"),
                    ("step", "step"),
                    ("target", "target"),
                    ("attempt", "attempt"),
                ):
                    if event.get(key):
                        fields.append(f"{label}={event[key]}")
                if event["error_codes"]:
                    fields.append("codes=" + ",".join(event["error_codes"]))
                if event["reason"]:
                    fields.append(f"reason={event['reason']!r}")
                if event.get("kept") is not None:
                    fields.append(
                        "kept=yes"
                        if event["kept"]
                        else f"kept=no ({event['not_kept_reason'] or '?'})"
                    )
                if event["count"] > 1:
                    fields.append(f"x{event['count']}")
                lines.append("  " + " ".join(fields))
            if len(background["events"]) > _TEXT_EVENT_LIMIT:
                lines.append(
                    f"  ... {len(background['events']) - _TEXT_EVENT_LIMIT} more in the JSON report"
                )
            for summary in background["summaries"]:
                drops = " ".join(f"{k}={v}" for k, v in summary["write_drops"].items())
                lines.append(
                    f"Loss summary at {summary['when']} ({summary['timestamp'] or 'no time'}): "
                    f"{summary['total']} write(s); write_drops {drops}; "
                    f"write_failures={summary['write_failures']}; session={summary['session'] or '-'}"
                    + (
                        f"; kept for another try: {summary['kept_for_retry']}"
                        if summary.get("kept_for_retry") is not None
                        else ""
                    )
                )
            lines.append(background["note"])
    backlog = (background or {}).get("backlog")
    if backlog is not None:
        lines.append("")
        lines.append(f"Local store of kept rows: {backlog['path']}")
        if backlog["problem"]:
            lines.append(f"  problem: {backlog['problem']} (the file was not changed)")
        else:
            lines.append(
                f"  rows waiting to be written again: {backlog['waiting']}, parked: {backlog['parked']}, "
                f"with a memory scope: {backlog['with_scope']}, bytes: {backlog['bytes']}"
            )
            for title, key in (("by kind", "by_kind"), ("by error", "by_error")):
                if backlog[key]:
                    lines.append(
                        f"  {title}: "
                        + ", ".join(f"{k}={v}" for k, v in backlog[key].items())
                    )
            for entry in backlog["entries"][:_TEXT_EVENT_LIMIT]:
                lines.append(
                    f"  {entry['kept_at'] or '(no time)'} kind={entry['row_kind']} memory_id={entry['memory_id']} "
                    f"session={entry['session']} scope={'yes' if entry['scoped'] else 'no'} "
                    f"error={entry['error']} attempts={entry['attempts']}"
                    + (" parked" if entry["parked"] else "")
                )
            if len(backlog["entries"]) > _TEXT_EVENT_LIMIT:
                lines.append(
                    f"  ... {len(backlog['entries']) - _TEXT_EVENT_LIMIT} more in the JSON report"
                )
        lines.append(backlog["note"])

    plan = report["recovery_plan"]
    if plan:
        lines += ["", rule, "RECOVERY PLAN (opt-in; confirm before running)", rule]
        lines.append(f"Entries to recover: {len(plan)}")
        for entry in plan:
            lines.append("")
            lines += _plan_lines(entry)
        lines.append("")
        lines.append(
            "This report prints no memory content. The content of every entry is in the JSON"
        )
        lines.append(
            "report: run again with --format json --output FILE and treat that file as sensitive."
        )
        lines.append(
            "Review each entry with the user, then re-issue the confirmed calls through the"
        )
        lines.append("oracle toolset. This script never writes.")

    verify_ids = report["verify_memory_ids"]
    if verify_ids:
        lines += ["", rule, f"VERIFY THESE {len(verify_ids)} MEMORY_IDS", rule]
        lines.append(
            "(their own result is no error, but presence is not confirmed against Oracle)"
        )
        for mid in verify_ids:
            lines.append(f"oracle_get(memory_id='{mid}')")
    absent = report["verify_absent_ids"]
    if absent:
        lines += ["", rule, f"DELETED WITHOUT A RECORDED RESULT: {len(absent)}", rule]
        lines.append(
            "(expected to be absent; a row that oracle_get still returns was not deleted)"
        )
        for mid in absent:
            lines.append(f"oracle_get(memory_id='{mid}')")
    lines.append("")
    return "\n".join(lines)


def format_json(report: dict[str, Any]) -> str:
    return json.dumps(report, indent=2, default=str)


def write_private(path: str, text: str) -> None:
    """Write a report file that only its owner can read (mode 0600), where
    the platform has file modes: the JSON report holds memory content. A file
    that already exists is brought to that mode too."""
    fd = os.open(os.path.expanduser(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
    except OSError:
        pass  # a file system without modes: the report is still written
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit local session state for Oracle memory writes that never landed."
    )
    parser.add_argument(
        "--db",
        default=None,
        help="Path to state.db (default: $HERMES_HOME/state.db or ~/.hermes/state.db)",
    )
    parser.add_argument(
        "--format",
        choices=["text", "json"],
        default="text",
        help="text prints no memory content; json carries the content of every entry",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Write the report to this file instead of stdout (created readable by its owner only)",
    )
    parser.add_argument(
        "--offline",
        action="store_true",
        help="Skip the Oracle cross-check (default behaviour)",
    )
    parser.add_argument(
        "--check-live",
        action="store_true",
        help="Verify memory_ids against Oracle with read-only SELECTs",
    )
    parser.add_argument(
        "--logs",
        action="append",
        default=None,
        metavar="DIR",
        help="Read the plugin's drop and failure WARNINGs from the *.log files of this "
        "directory and their rotations (repeatable; a file is read as it is)",
    )
    parser.add_argument(
        "--backlog",
        default=None,
        metavar="FILE",
        help="The plugin's local store of rows kept to be written again (default: "
        "oracle_backlog/backlog.db next to state.db, when it exists); read-only, "
        "identifiers and counts only",
    )
    parser.add_argument(
        "--scope-id",
        action="append",
        default=None,
        metavar="SCOPE",
        help="A memory scope to look under in the live check, e.g. u:<session key> "
        "(repeatable): for user-scoped sessions the session data cannot identify",
    )
    parser.add_argument("--dsn", default=None, help="Oracle DSN (default: $OCI_DB_DSN)")
    parser.add_argument(
        "--user", default=None, help="Oracle user (default: $OCI_DB_USER)"
    )
    parser.add_argument(
        "--password-env",
        default=None,
        help="Env var holding the password (default: OCI_DB_PASSWORD)",
    )
    parser.add_argument(
        "--table",
        default=None,
        help=f"Memory table (default: $HERMES_ORACLE_TABLE or {DEFAULT_TABLE})",
    )
    parser.add_argument(
        "--wallet-location",
        default=None,
        help="Oracle wallet directory (default: $OCI_WALLET_LOCATION)",
    )
    parser.add_argument(
        "--wallet-password-env",
        default=None,
        help="Env var holding the wallet password (default: OCI_WALLET_PASSWORD)",
    )
    parser.add_argument(
        "--max-live-checks",
        type=int,
        default=200,
        help="Cap on memory_ids checked live (default: 200)",
    )
    args = parser.parse_args(argv)

    db_path = os.path.expanduser(args.db) if args.db else default_db_path()
    print(f"Auditing {db_path}...", file=sys.stderr)
    conn = open_state_db(db_path)
    try:
        sessions = fetch_sessions(conn)
        messages = fetch_messages(conn)
    finally:
        conn.close()
    sessions_by_id = {str(s.get("id") or ""): s for s in sessions}

    history = read_history(messages)
    paired = history["calls"]
    write_calls = write_calls_from(paired)
    attach_session_info(write_calls, sessions_by_id)
    prose_mentions = collect_prose_mentions(messages, history["copy_positions"])
    failure_hits = scan_failure_hits(
        messages, judged_result_positions(paired) | history["copy_positions"]
    )
    attach_session_info(prose_mentions, sessions_by_id)
    attach_session_info(failure_hits, sessions_by_id)
    print(
        f"  {len(sessions)} sessions, {len(messages)} messages "
        f"({history['rows']['archived']} archived, {history['rows']['removed']} removed), "
        f"{len(write_calls)} oracle write calls, {len(prose_mentions)} prose mentions, "
        f"{len(failure_hits)} failure-signature hits",
        file=sys.stderr,
    )

    offline = args.offline or not args.check_live
    live_status: dict[str, bool | None] = {}
    live_error: str | None = None
    extra_scopes = [s.strip() for s in (args.scope_id or []) if s and s.strip()]
    id_forms, unknown_ids, unknown_sessions = live_id_forms(write_calls, extra_scopes)
    if not offline:
        # the ids as given first: the cap on live checks cuts scoped forms before it cuts ids
        ids = sorted(id_forms) + sorted(
            {f for forms in id_forms.values() for f in forms[1:]}
        )
        if len(ids) > args.max_live_checks:
            print(
                f"WARN: {len(ids)} ids to check and --max-live-checks is {args.max_live_checks}: "
                "the rest is reported as not checked",
                file=sys.stderr,
            )
        live_status, live_error = live_check(ids, args)
        if live_error:
            print(
                f"WARN: {live_error}; falling back to offline analysis", file=sys.stderr
            )
            offline = True
    scope_check = {
        "scope_ids_given": len(extra_scopes),
        "ids_with_scoped_forms": sum(
            1 for forms in id_forms.values() if len(forms) > 1
        ),
        "sessions_scope_unknown": unknown_sessions,
    }

    result = classify(
        write_calls,
        prose_mentions,
        failure_hits,
        live_status,
        offline,
        id_forms,
        unknown_ids,
    )
    plan = recovery_plan(result["gaps"])
    backlog_path = args.backlog or os.path.join(
        os.path.dirname(os.path.abspath(db_path)), BACKLOG_RELATIVE_PATH
    )
    if args.backlog and not os.path.isfile(os.path.expanduser(args.backlog)):
        print(
            f"WARN: no file at --backlog {args.backlog}; the local store is not in the report",
            file=sys.stderr,
        )
    background = collect_background_losses(args.logs, sessions_by_id, backlog_path)
    if background is not None and background["logs"]["read"]:
        print(
            f"  {background['logs']['files_read']} log files, {background['events_total']} rows or events "
            "reported lost by the plugin",
            file=sys.stderr,
        )
    if background is not None and background["backlog"] is not None:
        print(
            f"  local store of kept rows: {background['backlog']['rows']} rows",
            file=sys.stderr,
        )
    report = build_report(
        db_path,
        sessions,
        messages,
        write_calls,
        result,
        plan,
        offline,
        live_error,
        scope_check,
        background,
        collect_write_loss_notes(paired, sessions_by_id),
        history["rows"],
    )

    output = format_json(report) if args.format == "json" else format_report(report)

    if args.output:
        write_private(args.output, output)
        print(f"Report written to {args.output}", file=sys.stderr)
    else:
        print(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
