---
name: oracle-write-audit
description: Use when Oracle memory writes may have been lost.
version: 1.0.0
author: Hermes Community
metadata:
  hermes:
    tags: [memory, oracle, audit, recovery, gap-detection, state-db]
---

# Oracle Write Audit

Audit local Hermes session state for Oracle memory writes that failed or were dropped, report the gaps, and plan opt-in recovery. Standalone and read-only: it works on any device, needs no Hermes-core changes, and never writes to `state.db` or to Oracle without explicit confirmation.

Companion to issues #40/#42 in `xl3v3r/hermes-oracle-memory`: the plugin now reports every unavoidable write drop at WARNING and counts it in `health()`. This skill finds the tool-call writes that failed, from what the sessions recorded, and reads the plugin's WARNINGs for the rows it lost on its own.

## When to use

- After seeing `DPY-4005`, `ORA-*`, "pool not initialized" or "provider not initialized" errors around `oracle_add` / `oracle_update` / `oracle_chunk` calls.
- After a host was down, restarted mid-session, or ran with an unreachable database for a period.
- When switching devices and facts established on one device never show up on another.
- On a schedule (cron) to proactively detect gaps between what sessions attempted and what Oracle holds.

## If the `oracle_*` tools are missing

A session can be without them: the `memory` toolset is off for its platform, and the plugin's own `oracle` toolset is off too or did not register. That can be the operator's choice. The audit script needs no tool and runs all the same; the recovery steps that re-issue or verify a call through an `oracle_*` tool cannot run from that session.

- **Who can get them back**: An operator or the user can switch the tools back on: where the plugin's `oracle` toolset is switched off, by taking `oracle` out of `agent.disabled_toolsets` in the Hermes config.yaml and, where the list `platform_toolsets.<platform>` exists, adding `oracle` to it; where it did not register, by running `hermes tools enable memory --platform <platform>`. A session started after that has them. Do not make this change yourself: tell the user when the missing tools matter for what they asked, and change the Hermes configuration only if the user asks you to.
- **What not to do**: do not import the plugin in a side process to reach the database, and do not write the facts to `MEMORY.md` instead. Say what is missing and stop.

## Quick start

```bash
# Offline scan + gap report (default; touches nothing but the read of state.db)
python3 scripts/audit_write_gaps.py

# Machine-readable output for automation; the only report that holds memory content
python3 scripts/audit_write_gaps.py --format json --output audit.json

# Verify memory_ids against Oracle (read-only SELECTs; needs oracledb + credentials)
python3 scripts/audit_write_gaps.py --check-live

# Also read the plugin's drop and failure WARNINGs from the log files
python3 scripts/audit_write_gaps.py --logs "$LOG_DIR"
```

The script sits next to this file (`scripts/audit_write_gaps.py`). `--db` overrides the state.db location (default `$HERMES_HOME/state.db`, else `~/.hermes/state.db`).

The log directory is the `logs` directory of the Hermes home, next to `state.db`.

The plugin's local store of rows kept to be written again (`oracle_backlog/backlog.db` next to `state.db`) is listed whenever it exists; `--backlog FILE` names another one. See [Rows kept by the plugin](#rows-kept-by-the-plugin).

## What it scans

| Source | Signal |
|---|---|
| Assistant `tool_calls` in `messages` | `oracle_add` / `oracle_update` / `oracle_chunk` / `oracle_delete` / `oracle_import` calls, with parsed `memory_id`, `tags`, `content` |
| The tool result of each call | Whether that call was stored, failed or was refused. A result is matched by its tool call id where the session data has one, else by order within the session |
| Any other message content | Failure signatures: `ORA-\d+`, `DPY-\d+` (e.g. DPY-4005 pool timeouts), provider/pool-not-initialized errors, ONNX embedding failures, `write_drops`/`write_failures` counter mentions. Reported as mentions, never as evidence against a call |
| Prose in message text | Write calls quoted but never executed as tool calls (e.g. swallowed by context compaction between plan and act) |
| Log files, with `--logs DIR` | The plugin's own WARNING for every row or event it lost in the background (see below) |

**Which rows are read.** The live rows of `messages`, and the rows a context compaction or a prune archived (`active = 0`, `compacted = 1`): their calls ran and their results are the real ones. A call or result the store holds in several copies is judged once, and a result that was pruned to a stub is judged by its archived original; a stub with no original is never read as stored. Rows removed by rewind, undo or replace (`active = 0`, `compacted = 0`) are not judged: the report counts the write calls in them (`rows_read`; text report: "Not judged"), because such a call may have run. A store without the `compacted` column (an older Hermes) is read as before: its live rows.

## How a write is judged

A call is judged by its own tool result. A result that reports success is not a gap; a result that is an error is one, with or without a caller-chosen `memory_id`. An error code in another message of the session changes nothing.

Writes with a `memory_id` are followed through the whole history, oldest first, before a gap is declared:

- **Deleted later.** A row whose last recorded call is an `oracle_delete` (or the purge of its session) is expected to be absent. A row that is still present after a delete is the gap.
- **Staging rows.** A `wal_` row is expected to be absent once its final row exists: the final row (a later write of the same content under another id) is the one checked. Sessions on 1.1.501 and later are not told to stage (`oracle_add` reads back what it wrote); older sessions in the store still have such rows.
- **Refused by design.** A write the plugin refused before any statement ran (a reserved `skill:` id, a read-only skill row, a caller of another scope, an id that does not fit, invalid arguments) is listed as refused. It is not lost, and it is not planned: the same call would be refused again.
- **Retried.** A failed write followed by a stored write of the same id (or, without an id, of the same content in the same session) is not a gap. Only a write that is shown as stored clears a failure before it: a retry with no shown outcome (no result recorded, an empty one, a result pruned to a stub with no original) does not, and neither does a refused one.
- **No shown outcome.** A write with a `memory_id` and no shown outcome is listed for verification, or checked live. A write without a `memory_id` has no id to verify, so it is reported at MEDIUM as "Outcome not shown", unless a write of the same content in the session is shown as stored.
- **Quoted, not called.** A call quoted in conversation text is reported only when its id has no tool call anywhere in the history: an id with real calls is judged by them.

Everything that was looked at and is not a gap is counted under `accounted_for` and `refused_writes` (text report: "ACCOUNTED FOR").

## Gap levels

| Level | Meaning |
|---|---|
| **CRITICAL** | `oracle_add`/`oracle_sync` whose own result is an error, or whose row is confirmed missing |
| **HIGH** | `oracle_update` / `oracle_chunk` / `oracle_import` whose own result is an error, or whose row is confirmed missing |
| **MEDIUM** | The row could not be decided: the live check did not reach the id, the session may be user-scoped in a way its data does not record, a staging row is absent with no final row in the history, or the row is present but its latest write failed. Also a write without a `memory_id` whose outcome the store does not show, and a call quoted in prose with a `memory_id` |
| **LOW** | A row still present after its `oracle_delete`, or a delete that reported an error; failure signatures in messages that are no call's result and not next to a failed call (one entry per session) |

Writes whose own result is no error and that have no live confirmation are not gaps: their ids are listed under `verify_memory_ids` (text report: "VERIFY THESE … MEMORY_IDS") for `oracle_get` confirmation. A delete with no recorded result is listed under `verify_absent_ids`.

The report groups sessions by source and, where the session data records one, by profile (`sessions_by_source`, `by_profile`; each gap names its `profile`).

## Live cross-check (optional, read-only)

`--check-live` verifies each unique `memory_id` with `SELECT COUNT(*) FROM <table> WHERE memory_id = :1`. It imports `oracledb` lazily, issues SELECTs only, and degrades to offline analysis with a warning when the driver or credentials are unavailable. Connection settings come from flags or the standard environment: `OCI_DB_DSN`, `OCI_DB_USER`, password from `--password-env` (default `OCI_DB_PASSWORD`), optional wallet via `--wallet-location` / `OCI_WALLET_LOCATION`, table via `--table` / `HERMES_ORACLE_TABLE` (default `hermes_agent_memory`). Table names are validated against `[A-Za-z0-9_]+` before use. A connection error is reported by its class and its `ORA-`/`DPY-` code only: the driver's message can name the DSN or the wallet and is never printed.

**User-scoped sessions.** With `HERMES_ORACLE_SCOPE_MODE` on, a session bound to one user stores a caller-chosen id under a scope prefix. The live check therefore looks for an id as given and under the prefix of every scope its session may have had: the session key and the platform with the user id, as the session data records them, including a forked session's parents. Where the session data cannot say (an API-server session, whose user a deployment setting takes from the session id, or a session with no row), an id that is not found is reported as "cannot be verified this way" at MEDIUM, not as missing, and is left out of the plan. `--scope-id SCOPE` (repeatable) names such a scope, e.g. `u:<session key>`.

## Background and lifecycle losses (`--logs DIR`)

Rows the provider writes on its own (turns, session notes, skill use, the built-in memory mirror, skill events) are not tool calls, so `state.db` does not record them. The plugin reports each lost one with a WARNING, and `--logs DIR` reads those lines from the `*.log` files of the directory and their rotations (`agent.log.1` …; `--logs` can be repeated, and a file is read as it is):

| Reported as | WARNING line starts with |
|---|---|
| `background-insert-dropped`, `background-insert-failed` | `oracle background insert dropped:` / `failed:` |
| `memory-mirror-dropped`, `memory-mirror-failed` | `oracle memory mirror dropped:` / `failed:` |
| `lifecycle-event-dropped` | `on_skill_lifecycle: dropping`, `on_skill_lifecycle: provider closed; dropping`, `on_skill_lifecycle: provider shutting down; dropping` |
| `lifecycle-write-failed` | `on_skill_lifecycle: <operation> of '<skill>' failed:` |
| `backlog-row-evicted` | `oracle write backlog: evicted the oldest waiting row to make room;` |
| loss summaries | `oracle write loss at session end:` / `at shutdown:` |

Each event is reported by kind, session and `memory_id` where the line carries them, with the row kind, the skill and action, and the `ORA-`/`DPY-` codes of the error. The error text itself is not copied. A line in any other shape is ignored, never guessed at; a line found in two logs (`agent.log` and `errors.log` both receive every WARNING) is one event.

A `background insert` line ends with `kept=yes` or `kept=no (<why>)`: whether the plugin put the row into its local store to write it again. The event carries it (`kept`, `not_kept_reason`), the report counts the kept ones apart, and a loss summary carries `kept_for_retry`. A line of an older plugin says neither, and its event has `kept` empty. Two WARNINGs of the store are not losses and are not read: `oracle write backlog: row parked after ...` (the row stays in the store) and `oracle write backlog: the local store cannot be used ...` (every row it could not keep says so on its own line).

**These rows have no content to recover**: the log names them and never carries their content. The report says so and plans nothing for them. A tool reply that carried the provider's `write_loss` note is listed too: it says that such rows were lost in that session, and the log says which.

## Rows kept by the plugin

A turn, session or skill-use row the plugin could not write is kept in `oracle_backlog/backlog.db` in the Hermes home, and the plugin writes it again on its own once writes work. The audit lists what is there: rows waiting and parked, bytes, counts by kind and by error code, and one line per row with its kind, `memory_id`, session, whether it has a memory scope, the time it was kept and its attempts.

- The file is opened read-only, and only identifiers, times, counts and codes are read. A row's text, its metadata, its scope and its error text are never read, in the text report and in the JSON report alike.
- These rows are not gaps and get no recovery plan: the plugin replays them, each under the scope it was kept for. A parked row is one the database refused three times; `scripts/write_backlog.py` of the plugin lists the store, replays it (`replay --parked --apply` for parked rows) or empties it.
- A file that cannot be read (damaged, or written by a plugin version with another schema) is reported as a problem and left as it is.

## Recovery (opt-in, user confirms)

The script never writes. For CRITICAL/HIGH/MEDIUM gaps with recoverable content it builds a recovery plan: the calls to re-issue. The text report lists each call with its `memory_id`, its tags and the size of its content, and **prints no memory content**. The content of every entry is in the JSON report only (`--format json --output FILE`); treat that file as sensitive. `--output` creates the file readable by its owner only (mode 0600) where the platform has file modes, and brings an existing file to that mode. To recover:

1. Run the audit with `--format json --output FILE` and read the plan.
2. Present each entry to the user; recover only what they confirm.
3. Re-issue the confirmed calls through the `oracle_*` tools. Rows written with their original `memory_id` update in place, so a re-run is idempotent. An entry with a `scope_note` belongs to a session that may be user-scoped: re-issue it in a session of the same user.
4. In offline mode, verify first with `oracle_get(memory_id='...')` per entry — the report lists the exact calls.

An entry whose `note` says that the outcome of the original call is not shown may have been stored: it has no `memory_id`, a call that is issued again adds new rows, so search for its content first.

A lost `oracle_chunk` is planned as `oracle_chunk`, with the whole document and its `max_words`/`overlap`, not as one `oracle_add` cut at a length limit. A document that was read from a file is planned with its `file_path`: its text is not in the session state. When the recorded call arguments end early, the entry says `truncated`, with the number of characters recovered; how many are missing is not recorded.

## Design notes

- Read-only everywhere: `state.db` opens as a SQLite read-only URI; Oracle sees SELECTs only; log files are only read.
- Standard library only for scanning; `oracledb` is optional and imported lazily.
- Defensive schema handling: missing or renamed columns degrade to warnings, not crashes.
- Generalizes the earlier device-local `hermes-conversation-audit` approach, whose detection centered on ORA-4000 — an error class field evidence shows never occurs; real losses arrive as DPY-4005 pool timeouts, uncoded provider-state errors, and ORA-04036-style resource limits.