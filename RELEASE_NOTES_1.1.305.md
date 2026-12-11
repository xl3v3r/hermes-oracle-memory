# Release Notes — v1.1.305

## Version 1.1.305 (2026-12-11) — OCI diagnostic tooling, shape handling fixes, and embedding requeue improvements

### Summary

This release incorporates fixes from four merged PRs (#139, #137, #135, #134) plus new OCI configuration consistency diagnostic tooling (#129). All changes are bug fixes and enhancements with no schema modifications.

### What's New

| Area | Change |
|------|--------|
| **OCI Diagnostics** | New script `scripts/check_oci_config_consistency.py` compares OCI_DB_USER/PASSWORD/DSN between process environment and .env file to detect configuration drift |
| **oracle_update** | Shape handling improved: JSON number decoding in metadata, shape read from document not SQL query, no longer reports tags it did not apply (#138) |
| **Secret Detection** | Digit-only absence checks now go through helper; secret that is a number is absent as whole token (#136) |
| **Embedding Requeue** | Tool-written fact whose embedding failed is re-queued by host's next start; warning says what failed, not cause code cannot know (#133) |
| **Shutdown Keep** | Documentation clarified: keep runs on shutdown thread, README documents which rows shutdown keeps and which are still lost (#131) |

### Upgrade Notes

- **No breaking changes**: All changes are backward-compatible bug fixes and enhancements
- **New diagnostic tool**: The OCI config consistency checker is additive and doesn't affect existing functionality
- **Test coverage**: All tests updated to expect version 1.1.305

### Files Changed

- `plugin.yaml`: Version bumped to 1.1.305
- `VERSION`: Updated to 1.1.305
- `pyproject.toml`: Version updated
- `README.md`, `INSTALL.md`: Badge and references updated
- `skills/oracle-import/SKILL.md`, `skills/oracle-skill-corpus/SKILL.md`: Version updated
- `tests/test_oracle.py`: Version consistency test updated for 1.1.305
- **New**: `scripts/check_oci_config_consistency.py` - OCI configuration diagnostic tool
- **New**: `RELEASE_NOTES_1.1.305.md` - This file

### Related Issues & PRs

| Issue | PR | Description | Status |
|-------|----|-------------|--------|
| #129 | — | OCI config consistency diagnostic | ✅ Merged |
| #131 | #134 | Shutdown keep behavior | ✅ Merged |
| #133 | #135 | Embedding requeue | ✅ Merged |
| #136 | #137 | Secret digit-only checks | ✅ Merged |
| #138 | #139 | oracle_update shape handling | ✅ Merged |

---

*Previous release: [v1.1.304](RELEASE_NOTES_1.1.304.md)*

### Summary

Seven approved fix PRs (#122, #123, #126, #127, #128, #130, #132), merged
2026-12-09 and 2026-12-10 under owner merge approvals. Three of them add a
setting, all off by default; the other four change what the plugin reports,
which scope a local session gets, or which cron runs keep memory. There is no
schema change: `TABLE_DDL` is byte-identical to 1.1.303's and no statement of
the bootstrap alters a column.
[CHANGELOG.md](CHANGELOG.md) has the full list.

### What changes on upgrade without any setting

| Area | 1.1.303 | 1.1.304 |
|---|---|---|
| A session refused for its scope, then served after the missing setting or key is supplied without restarting Hermes | stayed recorded as refused: a tool call naming it got the refusal, and its next turn failed its provider closed | served: the record ends when the session is served, its `oracle_*` tools answer from its own provider, and its provider stays up |
| A session refused for its scope while it was kept as served, or kept as the parent of an announced sub-agent | the served and parent records survived the refusal | both records are cleared in the same acquisition of the lock as the refusal, so a refused session is not still kept as served |
| Rows still queued when the provider is stopped and no writer ever started | gone, with no WARNING and no count | written if a writer can still start inside the existing join budget; otherwise one WARNING per row (kind, `memory_id`, session — never content) and a count in `write_drops["background"]` |
| A write longer than 1,200 characters | stored whole and found by text search, but the vector covered only the first 1,200 characters and nothing said so | the reply of `oracle_add`, `oracle_update` or `oracle_chunk` carries an `embedding_window` key saying how many characters the vector does not cover; absent when nothing was cut |
| A cron run the scheduler did not start | kept the memory of the `cron` platform | refused like a session of a no-memory platform: no recall, no capture, no working `oracle_*` tool, one fixed sentence; a run the scheduler's tick fired is served as before; `HERMES_ORACLE_CRON_UNSCHEDULED_MEMORY=on` serves unscheduled runs as before |

The direction of the first two is the same: a refusal is a statement about a
session at a moment, and it stops applying when the session is served. A session
that never successfully re-initializes stays refused on every path, and a child
announced under a refused parent stays refused.

### Settings introduced

| Setting | Default | Meaning |
|---|---|---|
| `HERMES_ORACLE_APPROX_VECTOR_SEARCH` | unset (off) | `1`, `true`, `yes` or `on`: the vector leg of a search fetches its nearest rows approximately (`FETCH APPROX FIRST`, ordered by distance alone, with `DYNAMIC_SAMPLING(4)` beside `NO_PARALLEL`) so the optimizer can use the HNSW vector index; equal distances are then ordered newest first after the fetch, in Python, for the vector rows only. Off, the vector leg, the text leg and the hybrid statement are unchanged. **Off by default:** an approximate fetch can return fewer or other rows than the exact scan, most likely under narrow filters, and its recall has not been measured; making it the default is a later decision gated on a recall measurement |
| `HERMES_ORACLE_SCOPE_SERVICE` | unset (off) | With `HERMES_ORACLE_SCOPE_MODE` on: a scope name (lower-case letters, digits, `.`, `_`, `-`; at most 63 characters; starting with a letter or digit) that binds the service scope `s:<name>` for a session whose key is a local route (`agent:<agent>:local:dm:local-<id>`, new at every Kanban worker run) or that has no key on a local platform (`cli`, `tui`, `cron`, `local`, `curator`), so one run's rows are recalled by the next. The `s:` prefix keeps it apart from every user scope and from `global`. API-server sessions, messaging platforms, forks and mode `off` are unchanged. A value that is not a valid scope name fails closed for those sessions: no memory, and `health()["init_error"]` says so without repeating the value |
| `HERMES_ORACLE_CRON_UNSCHEDULED_MEMORY` | unset (rule on: an unscheduled cron run is refused) | `1`, `true`, `yes` or `on`: serve a cron run the schedule did not start as it was served before. Unset or any value that is not one of the on-words leaves the rule on. A run the scheduler's tick fired is served either way, and the no-memory list still wins when it names `cron` |

### Upgrade notes

- **`HERMES_ORACLE_APPROX_VECTOR_SEARCH` is a performance switch, not a fix.**
  Turning it on lets the optimizer use the vector index — on a table of about
  52,000 rows the measured effect was roughly 1,300 ms to 50 ms for the vector leg
  and 465–610 ms to 120–145 ms for hybrid — but an approximate fetch may return
  other rows than the exact scan, most likely under narrow filters. Recall has not
  been measured. Leave it off unless you measure it on your own data.
- **`HERMES_ORACLE_SCOPE_SERVICE` changes what a local session can see.** Rows
  written before it is set stay under their per-run scopes and are not recalled
  under the new service scope; there is no migration. Set it deliberately, one
  name per group of runs that should share memory.
- **`HERMES_ORACLE_CRON_UNSCHEDULED_MEMORY` is an escape hatch, not a default.**
  A cron run started by `hermes cron run`, a signed webhook route with
  `cron_job`, or the API server's run endpoint now gets no memory. Set the
  variable only if an integration relies on memory in those runs; scheduled
  runs are unaffected. A profile whose `cron.provider` is not the built-in
  scheduler records that provider's name, so even its scheduled runs are
  refused until this is set.
- Nothing else requires an action. Every other behaviour above happens with the
  configuration a 1.1.303 host already has.

### Validation

The branch suite is green on CI (7 of 7 jobs, including the Oracle AI Database
Free smoke job). Each fix carries its own tests: a session served after its scope
refusal keeps its provider answering; a refusal takes the session off the served
record; queued rows are reported or written when the provider stops, with the
count in `write_drops["background"]`; the `embedding_window` key appears only when
text was cut and names counts only; the approximate vector statement is
byte-identical to the previous one while the setting is off; the cron rule
refuses an unscheduled run and serves a scheduled one, with the setting off and
on (15 tests); and the service scope binds only the sessions it names.
