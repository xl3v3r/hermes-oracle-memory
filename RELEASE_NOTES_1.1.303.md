# Release Notes — v1.1.303

## Version 1.1.303 (2026-12-09) — the reporting release: losses kept and said, refusals quiet, no silent degradation

### Summary

The twenty-seven approved fix PRs (#81, #82, #83, #84, #86, #88, #89, #92, #93,
#94, #95, #98, #99, #100, #101, #102, #105, #106, #107, #109, #110, #111, #114,
#115, #118, #119, #120), merged under owner approvals on 2026-12-07–09. There is
no schema change: `TABLE_DDL` is byte-identical to 1.1.302's and no statement of
the bootstrap alters a column. [CHANGELOG.md](CHANGELOG.md) has the full list;
this file carries the upgrade notes.

### What changes on upgrade without any setting

| Area | 1.1.302 | 1.1.303 |
|---|---|---|
| A background row that cannot be stored | reported and counted, then thrown away | kept in a local store and written again once writes work; `scripts/write_backlog.py` lists, replays and clears it |
| A lost write | a WARNING and a count on some paths, silence on three | one WARNING per row, one loss summary at session end and at shutdown, and a `write_loss` key on every `oracle_*` reply while a count is above zero |
| Built-in memory mirror write | one attempt on the caller's thread | queued and written by the background writer through the retry ladder; a `replace` is one transaction, so a failed delete cannot leave the old row |
| Hybrid search when the database refuses the embedding | the whole statement failed, and the next 60 s were answered by the text leg with no mark | the text leg answers in the same call, and every text-only answer carries a `degraded` field naming why the vector leg did not run |
| Sessions of `webhook` and `msgraph_webhook` | served like any other: recall, capture, working tools | no memory at all — no recall, no capture, no working `oracle_*` tool — unless `HERMES_ORACLE_NO_MEMORY_PLATFORMS` says otherwise |
| An API-server session that arrives with no session key | a scope of its own in `auto`, refused in `required` | no memory in `auto` as well; refused in `required` until `HERMES_ORACLE_SCOPE_API_SESSION` is set |
| A session refused for its scope or its platform | counted turns it could never store, and its prompt said the tools fail "until it is reachable" | queues no row, keeps none, counts nothing; the prompt says the tools fail in it and retrying does not help |
| Start-up schema work | sent the whole DDL sequence at every start | sends only the statements whose object is missing; a statement that loses a DDL race is retried once after a second instead of failing |
| A `memory_id` longer than the column | reached the database and failed with `ORA-12899`, writing nothing | refused by the client before any statement, with the column's real width named; columns narrower than the DDL are listed in `health()["schema_warnings"]` |
| `scripts/doctor.py` | exit 0 or 1, and `OK` for a check it had not made | reports both toolsets, the optional rules and the memory switches per platform; a check it skipped ends `INCOMPLETE`, exit 3 |
| Skill events at a user-scoped provider | could be lost silently, or reopen the pool of a provider that was shutting down | routed to a live provider that is not user-scoped, else a WARNING and a count under `write_drops["lifecycle"]` |
| Profile relabel collisions | listed under `collisions`, nothing removed, no next step named | `--drop-superseded` removes the superseded bare-id copies inside the relabel; a report that lists collisions carries a hint |
| Driver floor | `oracledb>=4.0.2` | `oracledb>=26.1.0` |

### Settings introduced

| Setting | Default | Meaning |
|---|---|---|
| `HERMES_ORACLE_NO_MEMORY_PLATFORMS` | `webhook,msgraph_webhook` | Platforms whose sessions get no memory from the plugin: platform names separated by commas (the value replaces the default list, so name the defaults again to keep them), or `none` for no platform |

It is the only new setting. Every other behaviour above happens with the
configuration a 1.1.302 host already has.

### Upgrade notes

Actions an operator has to take, in the order they matter.

- **`HERMES_ORACLE_SCOPE_MODE=required` with an API-server frontend.** Before
  this change, `required` without `HERMES_ORACLE_SCOPE_API_SESSION` gave every
  API-server chat a scope of its own. Now those sessions are refused: they run,
  but they have no memory until the setting is set. For Open WebUI, add this
  line to the profile's `$HERMES_HOME/.env` and restart the gateway:

  ```
  HERMES_ORACLE_SCOPE_API_SESSION=owui
  ```

  For another frontend, use `re:<pattern>` (README "Per-user scope"). Rows the
  per-chat scopes wrote earlier stay in the table under those scopes and are not
  moved, so a user starts with an empty scope of their own. In `auto` mode a
  session that comes with a route keeps a per-chat scope and the provider logs
  one WARNING per process naming the setting; a session that comes with no key
  has no memory in either mode. README carries the same note as an upgrade
  block, and INSTALL Step 4 states it beside the `.env` template.

- **Sessions of the webhook platforms lose memory.** Hermes treats what a
  webhook delivers as untrusted third-party content and gives that platform no
  `memory` toolset; the plugin now follows that in everything it does. A session
  of `webhook` or `msgraph_webhook` — and any agent such a session starts — gets
  no recall, no capture of its turns or session note, no skill events, no mirror
  of a built-in memory write, and no `oracle_*` tool that works. Before this
  change such a session was served like any other. An install that relies on
  memory in these sessions has to switch it back on in the profile's
  `$HERMES_HOME/.env` and restart Hermes:

  ```bash
  HERMES_ORACLE_NO_MEMORY_PLATFORMS=none      # every platform gets memory, as before
  HERMES_ORACLE_NO_MEMORY_PLATFORMS=webhook   # or: only Microsoft Graph notification sessions get it back
  ```

  What it gives up by doing so is what the rule is for: sessions that work on
  third-party content then read and write the same memory as every other
  session. The doctor prints the list in force. README "Platforms without
  memory" has the value syntax and what such a session is told; INSTALL Step 6
  carries the same upgrade block.

- **Raise the driver.** The floor is now `oracledb>=26.1.0` in `pyproject.toml`
  and `plugin.yaml`, so an environment rebuild can no longer keep python-oracledb
  26.0.1, whose pool background thread dies and leaves the pool answering
  DPY-4005 until restart. Check the environment Hermes imports from and upgrade
  the driver if it is older; `scripts/doctor.py` reports the version it imports.

- **A new local file holds conversation text.** A turn, session or skill-use row
  that failed its retries, or had no provider to write it, is now kept in
  `<Hermes home>/oracle_backlog/backlog.db` — one SQLite file per profile, next
  to `oracle_wallet`, directory mode `0700` and file mode `0600` — and written
  again by the background writer once writes work. **It holds the rows as they
  would have been stored**, bounded at 5,000 rows and 32 MB of row data; when a
  new row does not fit, the oldest waiting one is evicted with one WARNING.
  Nothing is created until a row has to be kept. Mirror writes and skill events
  are not kept: the memory file and the `SKILL.md` on disk stay the source.
  **Empty the store before pointing a profile at another database if its kept
  rows must not follow** — the store does not record where a row was first meant
  to go. From a shell: `python3 scripts/write_backlog.py list`, then `replay`
  and `clear`, both dry runs unless `--apply`. README "Rows kept to be written
  again" has the whole contract.

- **Under `oracle_only`, review the standing instructions.** A section after the
  rules now carries the profile's rows tagged `global` and `instruction` to
  every session of that scope, at most 20 rows and 400 characters each. A row
  longer than 400 characters as shown is never sent, whatever it says, so a
  standing rule that is longer has to be shortened or split to reach a session.
  Review them with
  `oracle_get(tags=["global", "instruction"])`; keep the `instruction` tag for
  rules, not for records. README "Standing instructions under `oracle_only`"
  states the limits and the order.

- **A script that reads the doctor's exit code has to know about exit 3.**
  `doctor: INCOMPLETE: not checked: …` is new and means "what was checked is
  fine, and the checks named were not made" — typically a run with an
  interpreter that cannot import Hermes. A script that treated every non-zero
  exit as "problem" keeps working; one that ran the doctor with a plain
  interpreter and relied on exit 0 now gets 3. Run it with the Python of the
  environment Hermes is installed in, as INSTALL Step 5 and README "Checking a
  deployment" say. Exit 1 stays "a problem was found", and a platform the tools
  do not reach is `ATTENTION` with exit 0, because a toolset that is off can be
  the operator's choice.

- **Named-profile hosts that missed the 1.1.302 relabel order.** Run the relabel
  after the upgrade and *before* the named profile first starts on it. If a
  profile started first, the relabel finds its target id taken and reports the
  bare-id row under `collisions`; `--relabel-profile NAME --drop-superseded`
  now removes those superseded copies inside the relabel itself (dry run unless
  `--apply`). Until they are removed the corpus holds two copies of the skill
  from one machine and `oracle_load_skill` fetch answers `multiple_variants` for
  it. README "Profile Relabel" states the order and what to do when it was
  missed.

- **A table narrower than this version's DDL.** Start-up now reads the width of
  every `VARCHAR2` column and warns once per process about each one narrower
  than the DDL declares, listing them in `health()["schema_warnings"]`. On such
  a table a `memory_id` that fits the DDL's width but not the column is refused
  by the client with the limit named, before any statement runs; before, the same
  call failed in the database and wrote nothing, so no write that used to succeed
  is refused. In a user-scoped session the limit is the column width minus the
  scope prefix. The provider never changes a column width. Whether to widen
  `MEMORY_ID` and `ROLE` to the DDL's widths, or keep them and document the
  lower limit, is still an open decision (#77); this release adapts to either,
  and after a widening the limit follows the column with no code change.

- **Two additive keys in replies, for callers that parse them.** A hybrid search
  answered without its vector leg carries `degraded` (`not_run`, `reason`,
  `code`, `answered_by`); an `oracle_*` reply from a provider with a count above
  zero carries `write_loss`. Both are appended to the reply's own text and every
  existing key keeps its name, its value and its bytes; a normal hybrid answer,
  and a `text` or `vector` search, have no `degraded` field, and no reply has
  `write_loss` while every count is zero. No tool schema, tool description or
  prompt text changed.

- **Restart long-lived agent processes after upgrading.** The write queue, the
  local store and the refusal registries are per process; a process started
  before the install keeps the old behaviour until it restarts. Verify after the
  restart that `health()` reports `write_backlog.store` as `ok` (or `none` while
  no row has been kept) and that no `PROBLEM:` line appears.

Nothing else needs an operator action. No schema change, no reindex, no data
migration beyond the optional profile relabel above.

### Not in this release

The post-release rollout itself (#58); a webhook route that fires
a cron job, which the no-memory list cannot tell from a scheduled run (#117);
the recurring IO errors on the live database (#78); and the #29 remainder —
approximate search, the 1,200-character embedding window and the session and
tag indexes (#112, #113, #61, #60) — with the PGA limit raise (#45) deferred as
service-managed on the database service.
