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

Companion to issues #40/#42 in `xl3v3r/hermes-oracle-memory`: the plugin now reports every unavoidable write drop at WARNING and counts it in `health()`; this skill recovers what older plugin versions lost silently, by scanning what the sessions recorded.

## When to use

- After seeing `DPY-4005`, `ORA-*`, "pool not initialized" or "provider not initialized" errors around `oracle_add` / `oracle_update` / `oracle_chunk` calls.
- After a host was down, restarted mid-session, or ran with an unreachable database for a period.
- When switching devices and facts established on one device never show up on another.
- On a schedule (cron) to proactively detect gaps between what sessions attempted and what Oracle holds.

## Quick start

```bash
# Offline scan + gap report (default; touches nothing but the read of state.db)
python3 scripts/audit_write_gaps.py

# Machine-readable output for automation
python3 scripts/audit_write_gaps.py --format json --output audit.json

# Verify memory_ids against Oracle (read-only SELECTs; needs oracledb + credentials)
python3 scripts/audit_write_gaps.py --check-live
```

The script sits next to this file (`scripts/audit_write_gaps.py`). `--db` overrides the state.db location (default `$HERMES_HOME/state.db`, else `~/.hermes/state.db`).

## What it scans

| Source | Signal |
|---|---|
| Assistant `tool_calls` in `messages` | `oracle_add` / `oracle_update` / `oracle_chunk` / `oracle_delete` / `oracle_import` calls, with parsed `memory_id`, `tags`, `content` |
| Any message content | Failure signatures: `ORA-\d+`, `DPY-\d+` (e.g. DPY-4005 pool timeouts), provider/pool-not-initialized errors, the plugin's own `background insert dropped/failed` and `on_skill_lifecycle: dropping` warnings, ONNX embedding failures, `write_drops`/`write_failures` counter mentions |
| Prose in message text | Write calls quoted but never executed as tool calls (e.g. swallowed by context compaction between plan and act) |

Writes are de-duplicated by `memory_id` (latest attempt wins for content; all attempts counted). A failure hit within the same session, at or after a write call, is attached to that call as evidence.

## Gap levels

| Level | Meaning |
|---|---|
| **CRITICAL** | `oracle_add`/`oracle_sync` with a `memory_id`, confirmed missing or backed by failure evidence |
| **HIGH** | `oracle_update` / `oracle_chunk` / `oracle_import` confirmed missing or backed by failure evidence |
| **MEDIUM** | Live check ran but could not decide the id; or a call quoted in prose with a recoverable `memory_id` |
| **LOW** | Failure signature with no matching write call; `oracle_delete` that did not land |

Writes with no failure evidence and no live confirmation are not gaps: their ids are listed under `verify_memory_ids` (text report: "VERIFY THESE … MEMORY_IDS") for `oracle_get` confirmation.

## Live cross-check (optional, read-only)

`--check-live` verifies each unique `memory_id` with `SELECT COUNT(*) FROM <table> WHERE memory_id = :1`. It imports `oracledb` lazily, issues SELECTs only, and degrades to offline analysis with a warning when the driver or credentials are unavailable. Connection settings come from flags or the standard environment: `OCI_DB_DSN`, `OCI_DB_USER`, password from `--password-env` (default `OCI_DB_PASSWORD`), optional wallet via `--wallet-location` / `OCI_WALLET_LOCATION`, table via `--table` / `HERMES_ORACLE_TABLE` (default `hermes_agent_memory`). Table names are validated against `[A-Za-z0-9_]+` before use.

## Recovery (opt-in, user confirms)

The script never writes. For CRITICAL/HIGH/MEDIUM gaps with recoverable content it prints a recovery plan: the exact `oracle_add(memory_id=..., tags=[...], content=...)` calls to re-issue. To recover:

1. Run the audit and read the plan (reports contain content excerpts — treat them as sensitive).
2. Present each entry to the user; recover only what they confirm.
3. Re-issue the confirmed calls through the `oracle_*` tools. Rows written with their original `memory_id` update in place, so a re-run is idempotent.
4. In offline mode, verify first with `oracle_get(memory_id='...')` per entry — the report lists the exact calls.

## Design notes

- Read-only everywhere: `state.db` opens as a SQLite read-only URI; Oracle sees SELECTs only.
- Standard library only for scanning; `oracledb` is optional and imported lazily.
- Defensive schema handling: missing or renamed columns degrade to warnings, not crashes.
- Generalizes the earlier device-local `hermes-conversation-audit` approach, whose detection centered on ORA-4000 — an error class field evidence shows never occurs; real losses arrive as DPY-4005 pool timeouts, uncoded provider-state errors, and ORA-04036-style resource limits.