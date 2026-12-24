# Changelog — `hermes-oracle-memory`

All notable changes to this project are documented in this file.

## [1.1.502] - 2026-12-24

A diagnostic report that a host can hand over (GitLab #19), and updates through Hermes's own plugin updater (GitLab #20). No tool is added or changed, and no hook. The memory table is not changed; one small table is created beside it.

### Added
- **`hermes oracle diag` and `scripts/diag.py`: one report about a deployment, made to be sent.** One JSON document: how the plugin is installed and what the install follows, every setting with its value and where it comes from, what the database holds (the model, the tables, rows by role and kind, long rows against the embedding window, index states), what a running provider counts, and the plugin's lines of the agent log, counted. It is written to `<HERMES_HOME>/oracle-diag/` with a summary on the terminal; `--stdout`, `--public` (no host name, no paths) and `--no-database` change that. README, "Sending a diagnostic report".
- **Nothing secret is in a report, by how it is built.** A credential is `set`, `unset` or `placeholder`; a password that is only asterisks, or a `<template>`, is a placeholder. The names of a connection string are short hashes that are equal on two hosts of one database. An error is its class and its `ORA-`, `DPY-` and `TNS-` codes. No line of a log is copied. A setting's value that is not a number, a switch or a name is said to be set and is not shown.
- **The report is made when the database cannot be reached,** with the codes in place of the database section. A connection of the report's own gives up after 8 seconds and does not use the retries of the connection string. It starts no provider and creates nothing.
- **The hosts of one database see each other.** `--store` keeps the report as the host's row of `<table>_HOSTS`, replaced each time; `--fleet` reads every host's and prints one line a host, with the columns in which they differ (version, window, model, scope mode, what the install follows). A provider keeps its host's row current by itself, in the background: when it starts and the stored report is a day old or was made by another version (`HERMES_ORACLE_CAPTURE`, kind `host_report`). No search, recall or tool reads that table.
- **`cli.py`:** the plugin's first command in the Hermes CLI, offered while `oracle` is the memory provider.
- **The route `/api/plugins/oracle/diag`** serves the same report to the app, on the provider's own pool.
- **A release feed for Hermes's plugin updater.** `plugin.yaml` names `update_url`; `release-feed.yml` names the one release, and its commit, that installs without `--ref` are moved to. The feed is changed in a merge request of its own after a release is tagged: merging that is the roll-out. `tests/check_release_feed.py` holds the rules (the commit is in the history, is the release the feed says, and its manifest names the same address and Hermes floor), and a pipeline job runs it on the full history, on GitLab and on the GitHub copy. INSTALL.md, "Following releases".
- **Docs:** what a pinned host needs once to follow the feed; what no unattended update accepts; that a running gateway keeps the code it loaded until it restarts; that a desktop app on another machine has a copy of the page of its own (README, "Memory view").

### Changed
- **`HERMES_ORACLE_CAPTURE` has a fourth kind, `host_report`, and it is on while the setting is unset.** A profile that set a list keeps exactly its list: with `turn,session` no report is stored until the name is added. `all` now includes it and `none` excludes it.
- **An install made without `--ref` follows the release feed** and no longer the head of `master`: it runs the commit a roll-out named, not a merge that no release names yet.

## [1.1.501] - 2026-12-19

The fifteen findings of a review of eleven working sessions (GitLab #11): deletes that can be undone, one call to store a fact, long rows found by any part, results that fit, and what a session works on ranked first. The memory table is not changed. Two tables are created beside it, `<table>_PARTS` and `<table>_TRASH`; an older version of the plugin on the same table runs as before. The release notes name what to do once after the upgrade.

### Added
- **Deleted rows can be restored for 30 days.** `oracle_delete` copies a row to `<table>_TRASH` in the transaction that deletes it, with the session, agent and host that deleted it and when. The row is in no search and no recall. `oracle_delete(restore=true)` brings back one row (`memory_id`), the rows of a session (`session_id`) or everything a session deleted (`deleted_by`), with `dry_run` and `max_rows` as on a purge; `oracle_get(deleted=true)` reads what can be restored. An id that is stored again is not overwritten. A row keeps its scope through a delete and a restore. `HERMES_ORACLE_TRASH_DAYS` (default `30`; `0` = deletes are final, as before). The table is created at the first delete; under `REQUIRE_EXISTING`, or when the account may not create it, deletes stay final and the reply says so (`"restorable_days": 0`).
- **A delete of a write-ahead staging row warns when no other row holds its text.** The reply carries `warning` and says how to restore the row. Facts were lost this way while the staging rule was in force.
- **A long row is embedded in several windows.** One vector covers one embedding window; a longer row was found by meaning through its first window alone. The windows after the first are now embedded too (up to `HERMES_ORACLE_EMBED_PARTS` windows a row, default `16`; `1` = as before), their vectors are kept in `<table>_PARTS`, and a search by meaning takes each row at the distance of its nearest window and returns the row once. Written by `oracle_add`, `oracle_update`, `oracle_chunk`, the backfill and a restore. The `embedding_window` note of a write now appears only when part of the text is covered by no vector. `scripts/reembed_embeddings.py --mode parts` embeds the rows that are already stored (`--dry-run` counts), and `scripts/audit_embeddings.py` says how many long rows are embedded in several windows.
- **`oracle_update` can add to a row, and can refuse a lost update.** `append` adds text to the end of a row without sending the rest again; two sessions that append to one row both land. `if_unchanged_since` takes the row's `updated_at` from `oracle_get`: the write is made only if the row was not written since, and the reply to a refused write says when it was written and by which session.
- **`oracle_add(supersedes=[...])`** marks up to ten older rows as replaced by the new fact: each keeps its text, gets the tag `superseded` and names its successor (`superseded_by`, shown by `oracle_get`). A superseded row is left out of automatic recall, ranks at half its score in a search and is not offered as a duplicate.
- **A size budget for results.** One `oracle_get` or `oracle_search` result carries at most `HERMES_ORACLE_RESULT_CHARS` characters of row text (default `20000`; `0` = no budget). Rows come whole while they fit; the rest are listed by id and first line (`"compact": true`), and a row asked for by its id always comes whole. `oracle_get` takes `offset`, and a reply that stopped short has `next_offset`.
- **An index of the standing instructions.** Under `oracle_only`, when not every row tagged `global` and `instruction` fits the prompt in full, the section goes on with an index of all of them by id, grouped by the beginning their ids share (`HERMES_ORACLE_STANDING_INDEX_CHARS`, default `6000`; `0` = no index). A session sees which instructions exist and reads the ones its task needs.
- **The session's own topic first.** The tags with a namespace that a session writes or asks for (`project:x`, `session:<id>`) are its topics. A row that shares none of them, and that the session did not write, ranks 15 % lower (`HERMES_ORACLE_TOPIC_BOOST`; `0` = off). `HERMES_ORACLE_RECALL_MIN_SCORE` adds a floor for automatic recall; it is off by default.
- **Six settings on the options page** for the above (41 fields).

### Changed
- **`oracle_add` reads back what it wrote, and the write-ahead rule is retired.** The reply says `"confirmed": true` when every row of the call is in the table with the text that was sent, so a fact needs one call instead of the four of the staging rule (stage, search, write again, delete). Rule 7 is no longer sent; a profile that still names the group `write_ahead` starts as before and receives no rule for it, and `scripts/doctor.py` says so. Once in a session the reply lists staging rows older than a day that an earlier session left behind (`staging_leftovers`).
- **`similar` on `oracle_add` compares within a topic.** A stored row is listed as a near-duplicate when it shares a topic tag with the new fact, or reads all but the same; a fact of another project that merely reads alike is no longer listed, and the caller's own staging row never is. The reply names the id to update (`similar_action`).
- **A missing id is answered with the ids that look like it**, by `oracle_get` (`near`), `oracle_update` and `oracle_delete`.
- **`oracle_add` with a `memory_id` and two facts says how to send them** instead of only refusing.
- **A skill's text in a search result is labelled** (`"source": "skill:<name>"`), so reference text of a skill is not read as a stored fact.
- **Tool descriptions.** The new arguments are described in what the 1.1.2 descriptions took: a default session is sent 11,544 characters of rules and tool schemas (1.1.2: 11,545; 1.1.404: 10,863). Two sentences were removed to make room: `oracle_add`'s list of the three ways to pass facts, and `oracle_get`'s handoff example, which rule 10 gives. The `oracle_chunk` sentence about the embedding window no longer says that only the first window is embedded.
- **Version references completed for 1.1.501**: `VERSION`, `__init__.py`, `plugin.yaml` (version and badge), `pyproject.toml`, `dashboard/manifest.json`, both bundled skills, README and INSTALL badges and current-release lines, and the expectations in `tests/test_oracle.py`.

## [1.1.404] - 2026-12-19

An options page for the settings, a memory view, the GitHub checks on GitLab, and three fixes. No schema changes. A host that keeps its `.env` runs as before; the release notes name two things to know when upgrading.

### Added
- **Options page** (GitLab #7): `plugin.yaml` declares `config_schema` with 35 fields, so Hermes shows the plugin's settings under **Settings > Plugins > oracle** and `hermes plugins config oracle` edits them in a terminal. 31 settings are saved to `plugins.entries.oracle.settings` in `config.yaml`; the 4 credentials are `secret` fields saved to the profile's `.env`. Each setting is read from the profile's `.env`, then the process environment, then the page, then its default: an environment variable wins over the page. The scripts read the page too (`scripts/_common.py`), and `scripts/doctor.py` reports which settings the page holds, by name.
- **Memory view** (GitLab #13, the plugin's own view): **Oracle Memory**, a page of the Hermes desktop app and web app (`desktop/plugin.js`) that draws the newest fact rows, the skills of the shared corpus and the tags that group them as a constellation that can be turned, with clusters by most common tag and a scrubber through time. Three read-only routes serve it under `/api/plugins/oracle/` (`/status`, `/graph`, `/row`; `dashboard/plugin_api.py`, `dashboard/memory_view.py`). It reads at most 1000 rows, shared memory only: with `HERMES_ORACLE_SCOPE_MODE` at `auto` or `required` it answers "not available" and reads nothing. The built-in Memory Graph of Hermes is not touched.
- **GitLab pipeline** (GitLab #8, first gap): `.gitlab-ci.yml` runs what the GitHub workflow runs except the macOS jobs: the unit suite on Python 3.11 and 3.13 with `HOME` sandboxed and once with `HERMES_HOME` exported, a version check, a wheel and sdist build with `tests/check_wheel.py`, and the database smoke test against Oracle AI Database Free, started inside docker-in-docker. `ruff` and `black` are pinned and fail the pipeline.

### Fixed
- **A tag may be as long as a `memory_id`: 128 characters** (GitLab #10). The limit was 64. The rules ask for a tag `session:<id>`, and with the id of a desktop session that tag has 78 characters, so a write that followed the rule was refused whole. One bound comes with it: `oracle_add` and `oracle_update` refuse tags that together exceed 4,000 bytes as JSON, because a search reads a row's tags as one text of that size and would return a row past it without its tags.
- **`hermes plugins validate` passes** (GitLab #14): the manifest declares the eight `oracle_*` tools under `provides_tools`. The availability check of `oracle_sync_skills`, which answers for a setting and not for credentials, is marked with Hermes's `no_cache_check_fn`, so Hermes's Plugins page shows no sign-in notice on a host whose credentials are in place.
- **The embedding scripts read a setting after it is loaded** (found with the options page): `scripts/reembed_embeddings.py` and `scripts/audit_embeddings.py` took the table and the model as argument defaults and the window at import, before `--env-file` was read, so a value given only in the env file was ignored. `audit_embeddings.py` recomputed over a fixed 4,000 characters whatever the provider's window was; it now recomputes over the provider's window. A window of zero or less is "not set" for the scripts, as it is for the provider. `scripts/sync_skills.py`, when the provider starts it, runs on the provider's ingest timeout.

### Changed
- **Version references completed for 1.1.404**: `VERSION`, `__init__.py`, `plugin.yaml` (version and badge), `pyproject.toml`, `dashboard/manifest.json`, both bundled skills, README and INSTALL badges and current-release lines, and the expectations in `tests/test_oracle.py`, which now also hold the manifest of the memory view to the version.

## [1.1.403] - 2026-12-11

Lint-hygiene release. No schema changes; no provider behaviour changes; drop-in upgrade.

### Changed
- **Black formatting**: the tree is now formatted with black 26.12.0 (98 files reformatted). Formatting only -- the test suite is byte-identical in outcome (2366 passed / 41 skipped, same skip reasons as before).
- **Ruff correctness baseline**: added `[tool.ruff.lint] select = ["E9", "F"]` to `pyproject.toml`. CI's `ruff check .` now enforces syntax errors (E9) and pyflakes (F: undefined names, unused imports/variables) and passes clean. The broader opinionated ruleset ruff applies by default (~720 further findings across BLE001/S110/I001/SIM/RUF/UP/...) is deliberately not enforced project-wide: the provider's broad exception handling is intentional database-resilience design, and the test suite depends on side-effect import ordering (`tests.conftest` stubbing) that isort would reorder. Tracked as deferred lint debt for incremental adoption.
- **Pyflakes cleanup**: fixed all 35 F-violations under the new baseline -- 17 side-effect imports annotated `# noqa: F401` (conftest driver-availability probes and `tests.conftest` stubbing imports), 10 dead imports removed, 8 unused locals underscore-prefixed. No behaviour change.

### Fixed
- **CI lint jobs green**: `lint:black` and `lint:ruff` (both `allow_failure: true`, red since the pipeline was introduced) now pass. `test:pytest` was already green and remains so.

## [1.1.402] - 2026-12-11

- **#140**: `oracle_add` with a caller-chosen id no longer reports tags it did not apply. The upsert writes tags with the same `JSON_TRANSFORM` transform `oracle_update` uses; handed a `metadata` document that is not an object — an array, a scalar, a JSON null, reachable only from something writing the table itself — the server applies nothing, raises nothing, and still reports the row as changed. The shape is now read back inside the statement's transaction and named in the reply, mirroring the #138/#139 fix for `oracle_update`. The stored content is unaffected; only the claim about the tags changes. Tests: `tests/test_upsert_metadata_shape.py`.
- **GitLab #4**: `scripts/reembed_embeddings.py` reads `HERMES_ORACLE_EMBED_TEXT_CHARS` with the same invalid-value fallback and the same 100–8000 clamp the provider applies, so the script and the plugin can never disagree about the embedding window.
- **Docs**: the settings table names `HERMES_ORACLE_EMBED_TEXT_CHARS`; the provider has read it since 1.1.401, and the docs test requires a table row for every setting the code reads.
- **Version references completed for 1.1.402**: `VERSION`, `__init__.py`, `plugin.yaml` (version and badge), `pyproject.toml`, both bundled skills, README and INSTALL badges and current-release lines, and the expectations in `tests/test_oracle.py`. The 1.1.401 release moved `VERSION` alone; this sweep brings every reference into line, which is what the consistency tests had been reporting since.

## [1.1.401] - 2026-12-11

Recorded retrospectively. The embedding window became configurable via `HERMES_ORACLE_EMBED_TEXT_CHARS` (bounds 100–8000, default 1200), and `scripts/reembed_embeddings.py` was aligned to the same variable. The release was committed directly to both remotes (GitHub `c0b62b9`, GitLab `95839bc`) without a CHANGELOG section or a version-reference sweep; 1.1.402 completes the sweep.

## [1.1.400] - 2026-12-11

GitLab CI/CD integration and version-reference consistency. No schema changes; no provider behaviour changes; drop-in upgrade.

### Added
- **GitLab CI/CD pipeline** (`.gitlab-ci.yml`, now tracked): pytest with JUnit XML reporting plus lint jobs, mirroring the GitHub Actions workflow. `PIP_CACHE_DIR` is set outside the checkout (`/tmp/pip-cache`) so the sterile-tree scan does not flag cached wheel metadata; this supersedes the pre-install cache clean-up hotfix, which could not hold because pip repopulates the cache afterwards.
- **`.cache/`** excluded from the sterile-tree check and gitignored.

### Changed
- **Mirror reconciliation**: the GitLab master's migration-day chain was merged back into GitHub master; both remotes now carry identical trees, and the fast-forward-only mirror sync reports IN_SYNC for this repository.
- **Version references completed for 1.1.400**: `VERSION`, `__init__.py`, `plugin.yaml` (version and badge), `pyproject.toml`, both bundled skills, README and INSTALL badges and current-release lines, and the expectations in `tests/test_oracle.py`.

## [1.1.305] - 2026-12-11

Fixes from four merged PRs (#139, #137, #135, #134) plus new OCI configuration consistency diagnostic tooling (#129). No schema changes; all backward-compatible bug fixes and enhancements.

### Added
- **OCI config consistency diagnostic** (#129): New script `scripts/check_oci_config_consistency.py` compares OCI_DB_USER/PASSWORD/DSN between process environment and .env file to detect configuration drift. Exit codes: 0 (consistent), 1 (divergent), 2 (error). Masks values in output for security.

### Fixed
- **oracle_update shape handling** (#138, PR #139): JSON number decoding in metadata improved; shape now read from document not SQL query; oracle_update no longer reports tags it did not apply.
- **Secret digit-only absence checks** (#136, PR #137): Tests pin digit-only absence check through helper; secret that is a number is absent as whole token.
- **Embedding requeue for failed tool-written facts** (#133, PR #135): Tool-written fact whose embedding failed is re-queued by host's next start; warning says what failed, not cause code cannot know.
- **Shutdown keep behavior documentation** (#131, PR #134): Keep runs on shutdown thread clarified; README documents which rows shutdown keeps and which are still lost.

### Changed
- Version bumped to 1.1.305 across all files (plugin.yaml, VERSION, pyproject.toml, README.md, INSTALL.md, skills/*.md)
- Test suite updated to expect version 1.1.305 in consistency tests
- Release notes created: RELEASE_NOTES_1.1.305.md

---

## [1.1.304] - 2026-12-09

Seven approved fix PRs (#122, #123, #126, #127, #128, #130, #132), merged 2026-12-09 and 2026-12-10 under owner merge approvals. No schema change: `TABLE_DDL` is byte-identical to 1.1.303's and no statement of the bootstrap alters a column.

### Changed
- **A cron run gets memory only when the schedule started it** (#117): the provider reads Hermes's own record of the run (`cron.execution_identity.current_cron_execution()`) when a session of the `cron` platform starts. A run the scheduler's tick fired is served as before (`source` `builtin` with the scheduled instant); a run started by a signed webhook delivery with `cron_job`, by `hermes cron run`, or by the API server's run endpoint is refused like a session of a platform on the no-memory list — no recall, no capture, no working `oracle_*` tool, and the agents it starts get no memory either. The API server's endpoint records `source` `builtin` with no scheduled instant (it only marks the job due and the tick fires it), which is why both fields are read. A record that is not bound (a Hermes version without the API, or a session outside a run) serves as before. New setting `HERMES_ORACLE_CRON_UNSCHEDULED_MEMORY` (`1`, `true`, `yes` or `on`) serves unscheduled runs as they were served before; off by default, and a value that is not one of its on-words leaves the rule on. The no-memory list still wins when it names `cron`. The refusal is kept in the existing refused-session registry, so a tool call that reaches another provider, a skill event and a delegated child of the refused run are refused too. The rule accepts only the built-in scheduler's name: a profile whose `cron.provider` fires through another scheduler provider (Hermes ships `chronos`, `plugins/cron_providers/chronos`) records that provider's name as the run's `source`, so even a run fired for its scheduled slot is refused there, and `HERMES_ORACLE_CRON_UNSCHEDULED_MEMORY` serves every refused run and gives such an install its memory back.

### Added
- **An approximate vector fetch that can use the vector index** (#112, #126): `HERMES_ORACLE_APPROX_VECTOR_SEARCH`, off by default, makes the vector leg of a search fetch its nearest rows approximately — `FETCH APPROX FIRST`, ordered by distance alone, with `DYNAMIC_SAMPLING(4)` beside `NO_PARALLEL` — so the optimizer can use the HNSW vector index instead of a full table scan. Equal distances are ordered newest first after the fetch, in Python, for the vector rows only, which is the order the exact scan's `ORDER BY` produced. With the setting off, the vector leg, the text leg and the hybrid statement are byte for byte what they were, and a test pins each against the previous text. The text leg, the `oracle_add` duplicate lookup and the standalone scripts are unchanged. Recall has not been measured, and an approximate fetch can return fewer or other rows under narrow filters (one session, one tag), so it stays off unless an operator turns it on.
- **A service scope for the local sessions of a process** (#124, #128): `HERMES_ORACLE_SCOPE_SERVICE=<name>` binds the service scope `s:<name>` for a session whose key is a local route — `agent:<agent>:local:dm:local-<id>`, a new key at every Kanban worker run — or that has no key and runs on a local platform (`cli`, `tui`, `cron`, `local`, `curator`). Without it, each run's rows are scoped to a key nothing recalls, so nothing one run stored is read by the next. The `s:` prefix keeps the scope apart from every user scope (`u:…`) and from `global`, whatever the name is. Unchanged: API-server sessions (their rules stay as #74/#100 left them), sessions of a messaging platform, forks (a fork takes its parent's scope) and mode `off`. A value that is not a valid scope name (lower-case letters, digits, `.`, `_`, `-`; at most 63 characters; starting with a letter or digit) fails closed for the sessions it would apply to: no memory, and `health()["init_error"]` says the setting is not a scope name, without repeating the value. The scope key stays the session's own key, so a tool call's caller key keeps matching. No migration: rows already written under per-run scopes stay where they are.

### Fixed
- **A session served again after a scope refusal is no longer treated as refused** (#116, #122, #123): `initialize()` ends a session's scope-refusal record where it decides to serve that session — `_scope_refusal_forget`, the counterpart of `_scope_refusal_note`, as `_no_memory_forget` is of `_no_memory_note`. A session that was refused, and is then served after the missing setting or key is supplied without restarting Hermes, keeps its provider: its `oracle_*` tools answer from it instead of with the refusal, and the next turn no longer fails it closed. The refusal record is also taken off the served-session record and off any parent-provenance record of its own in the same acquisition of the lock, so a session refused for its scope is not still kept as served. A refusal that fails again keeps its record and its place in the queue; only a served session leaves it. A session that never successfully re-initializes stays refused on every path, and a child announced under a refused parent stays refused.
- **Rows still queued when the provider is stopped are written or reported, never silently lost** (#108, #127): when the writer thread could not be started and no writer is running, the provider's stop path now tries once more to start it, within the join budget it already waits, so it does not wait longer than before. A writer that starts drains the queue through the normal path, so those rows get the normal success, failure and loss handling; a pool whose reference was already released is not used by a writer started here, and those rows are reported instead. Whatever is still queued after that gets one WARNING per row naming its kind, `memory_id` and session — never its content — in the existing `oracle background insert dropped:` and `oracle memory mirror dropped:` families, and is counted in `write_drops["background"]`, the counter a row that was never written lands in everywhere else. `write_failures` is untouched, because no insert was attempted. A refused or memory-less session queues nothing, so its stop stays silent.
- **A write longer than the embedding window now says how much the vector does not cover** (#113, #130): the full text of every row is stored and the text index covers all of it, but the embedding model sees only the first 1,200 characters. The replies of `oracle_add`, `oracle_update` and `oracle_chunk` now carry an `embedding_window` key when any of the text a call stored was longer than the window: for one stored text it says how many characters the vector does not cover and that the full text is stored and found by text search; for a batch it says how many of the stored facts or chunks are over the window and how many characters the longest leaves outside its vector. The key is absent when nothing was cut, it carries fixed words and counts only — never row content, an id or an error text — and every existing reply key keeps its value. The `oracle_chunk` tool description says the same. Capture, mirror, skill-corpus and backfill writes still cut without a note, because no reply reaches a caller.

## [1.1.303] - 2026-12-09

The twenty-seven approved fix PRs (#81, #82, #83, #84, #86, #88, #89, #92, #93, #94, #95, #98, #99, #100, #101, #102, #105, #106, #107, #109, #110, #111, #114, #115, #118, #119, #120), merged 2026-12-07–09 under owner merge approvals. No schema change: `TABLE_DDL` is byte-identical to 1.1.302's and no statement of the bootstrap alters a column.

### Changed
- **Sessions of the webhook platforms get no memory unless the operator switches it on** (#110, #119): new setting `HERMES_ORACLE_NO_MEMORY_PLATFORMS`, default `webhook,msgraph_webhook`; the value replaces the default list and `none` removes it. A session of a listed platform, and the agents it starts, gets no recall, no capture of its turns, session note, skill events or built-in memory writes, and its `oracle_*` tools stay listed but answer with one fixed sentence. The list is decided before the scope rules, so this holds in every `HERMES_ORACLE_SCOPE_MODE`. Follow-ups: the session of a skill event is checked again where the event is carried out and where it is handed to another provider, the rule read from one helper so the gate and the second check cannot drift apart; and a serving provider that a hook call stops says so at WARNING, with one announcement from a served parent undoing a refusal recorded through a refused parent.
- **An API-server session with no session key gets no memory, and `required` refuses API-server sessions until the per-user setting is set** (#74, #100, #115): on platform `api_server` in every mode but `off`, the user id is never the identity. A route with `HERMES_ORACLE_SCOPE_API_SESSION` unset is refused in `required` with a message naming the setting, and keeps a per-chat scope with one WARNING per process in `auto`; a session that arrives without a key is refused in `required` and has no memory in `auto` as well. Every memory path is refused for such a session — its tool calls, its first-turn digest, its skill-use rows, and the agents it starts — and a session served after a refusal is no longer treated as refused. Scope refusals are kept in a registry of their own, so a flood of short-lived API-server refusals never evicts a no-memory-platform refusal.
- **Hybrid search answers from the text leg when the database refuses the embedding, and says so** (#70, #82, #84): an embedding-side error on the fused statement sends the call to the text leg in the same call, through the statement and the scoring the `ORA-51815` degradation already uses. Every text-only answer to a hybrid request carries a `degraded` field (`not_run`, `reason`, `code`, `answered_by`) in all three places it can happen — embedding failure, ONNX cooldown, `ORA-51815` exhaustion — and a text-only empty reply reads "No relevant memories found (text search only: the vector leg did not run)." Recall runs through the same search and logs one WARNING naming the recall. `ORA-04036` joins `ORA-04031` in the transient class, so a write that hit it is stored with a NULL embedding instead of refused. A `vector` search during the cooldown raises a policy error and returns its connection to the pool.
- **Write losses are reported where they happen, and a row that cannot be stored is kept to be written again** (#64, #83, #86, #63, #99): the three paths that lost a row with no WARNING and no count — the turn and session-end note on a provider without a pool, the built-in memory mirror, a skill event whose roots cannot be resolved — now log and count, and `on_session_end` and `shutdown` log one loss summary with the counts by kind. While a count is above zero, every `oracle_*` reply that provider answers carries one more key, `write_loss`, holding the counts and fixed words only: no content, no memory id, no session id, no error text. The built-in memory mirror is written by the background writer through the retry ladder instead of once on the caller's thread. A turn, session or skill-use row that exhausted the ladder or had no provider is kept in `<Hermes home>/oracle_backlog/backlog.db` — SQLite, one file per profile, directory `0700`, file `0600` — and written again by the background writer once writes work, with the values and the scope it was kept with; new `health()["write_backlog"]` and `scripts/write_backlog.py` (`list`, `replay`, `clear`; dry run unless `--apply`). Mirror writes and skill events are not kept: the memory file and the `SKILL.md` on disk stay the source.
- **Under `oracle_only`, standing instructions are sent with every session** (#72, #98): a section after the rules carries the profile's rows tagged `global` and `instruction`, filtered on the rows themselves by role, scope and tags, at most 20 rows and 400 characters each (2,000 in total); a row is shown whole or not at all. A read that fails adds one line to the prompt and one WARNING per session. A built-in memory write that happens although `oracle_only` is on keeps its copy and logs one WARNING naming the kind, action, target, file and session — never the content — and is not counted as a loss.
- **Recall and the bundled skills name an `oracle_*` tool only when it reaches the session** (#71, #101): where the `oracle` toolset is off for the platform or did not register, the skills heading says the rows are listed for reference and cannot be loaded, and one line above them says they are cut to a fixed length. The documented way to switch the toolset is the one Hermes resolves: `hermes tools enable oracle` is refused on every supported Hermes, because general plugin discovery does not load a memory-provider plugin, so the texts name `agent.disabled_toolsets` and `platform_toolsets.<platform>` in the Hermes config, and `hermes tools enable memory --platform <p>` where the toolset did not register. The instruction is written for the operator: the agent-facing form tells the model not to make that change itself.
- **The doctor reports both toolsets, the optional rules and the memory switches per platform, and never says OK for a check it skipped** (#73, #106): every platform Hermes knows is listed with what Hermes resolves for a new session, whether the `oracle_*` tools reach it, and the no-memory list in force. A run that cannot read the Hermes configuration ends `doctor: INCOMPLETE: not checked: …` with **exit 3** (new) and says how to run it with Hermes's interpreter; a platform the tools do not reach ends `doctor: ATTENTION: …` with exit 0. Exit 1 stays "a problem was found".
- **A `memory_id` is refused at the width the table really has, and drift is detected at start-up** (#77, #81): `_verify_schema()` reads the width of every `VARCHAR2` column of the live table and compares it with `TABLE_DDL`; every narrower column is logged at WARNING once per process and kept in `health()["schema_warnings"]`. The limit is the width that read found, not a constant: `oracle_add` answers a too-long caller-chosen id before any statement runs, naming the column and both widths, and every insert path checks the ids the plugin builds itself. The width is read once more before an id is refused, so a column widened after start-up stops refusing without a restart. No statement alters a column width and there is no migration.
- **Start-up sends only the DDL that is missing, and a lost race is not a failure** (#76, #88): the bootstrap reads the data dictionary for the columns and indexes the table has and sends exactly the statements whose object is missing — none on a table at the current schema, the whole sequence on no table. A statement answered `ORA-14411` or `ORA-00054` re-reads the dictionary: the object there is success (one INFO line, nothing counted), still missing means one retry after a 1-second wait, and only an object still missing after that is a WARNING naming the race. The waits of one start add up to at most 3 seconds.
- **The driver floor is `oracledb>=26.1.0`** (#104, #105): raised in `pyproject.toml` and `plugin.yaml`, so an environment rebuild can no longer keep python-oracledb 26.0.1, whose pool background thread dies and leaves the pool answering DPY-4005 until restart. Two lines, no code change; CI already installs 26.1.0.

### Fixed
- **Skill events reach the right provider and are reported honestly** (#66, #92; #91 and #96, #109): `_live_provider_for(..., skill_events=True)` no longer returns a user-scoped provider as the peer, and `on_skill_lifecycle` does not revive one, so an event with no session of its own goes to the newest live provider that is not user-scoped, has an open pool and has not begun to shut down; with no eligible peer it is a WARNING and a count under `write_drops["lifecycle"]` instead of a silent loss or a pool opened on a shut-down provider. `_schedule_skill_lifecycle` keeps the first line of a start that raised and logs one WARNING per reason, including `the writer thread could not be started (<error>)`; the loss summary and the `write_loss` note leave `lifecycle` out for a user-scoped provider, whose lifecycle counts are the operator's.
- **The start-up backfill scan claims mirror rows by the host id they carry** (#69, #93): the NULL-embedding scan gains a third condition for `md_*` rows whose `metadata.host` is the bare host id, so a named profile's scan also claims the mirror rows written under the bare id. The two existing conditions and their binds are unchanged.
- **A built-in memory mirror replace is one transaction** (#87, #107): the INSERT of the new entry and the DELETE of the previous one take one checked connection and commit once; on any error the unit rolls back and the retry ladder runs the whole unit again. A retry still cannot store a second copy: the id is fixed when the unit is queued and an attempt after one that raised looks the id up first.
- **A refused or by-design memory-less session no longer reports lost rows or an outage** (#85, #103, #111): both refusals end in `_fail_closed`, so the quiet path is one flag. A refused session queues no row, keeps none, mirrors no built-in write, logs no per-turn line and counts nothing — the ERROR of the refusal is the report. A queued row whose writer could not be started stays queued and is stored by the next write that starts one: one WARNING, no count, nothing raised, so the false count stops at its source. The prompt for a refused session says the tools fail in it and retrying does not help, instead of "until it is reachable"; an outage reads as before.
- **The scope bound flag and the scope id are published as one value** (#97, #118): `initialize()` and `_fail_closed()` assign `_scope_state = (bound, scope_id)` in a single step; `_scope_id` and `_scope_bound` remain property views over it, and the backlog readers copy the pair into a local and use only that copy, never a second live read. `_replay_row` threads each row's captured scope down the insert chain, so a replayed row is written back under the scope it was kept under.
- **A queued write carries the scope it was queued under** (#97, #120): a background row and a built-in memory mirror unit take the provider's memory scope when they are queued and carry it on the item, and everything done for that item later uses the scope it carries — every attempt of the writer's ladder, the keep, and every statement of a mirror unit. Whether an item may be written or kept is decided by the checks already there and stays live; the scope decides where an item goes, not whether. A start that derives no scope publishes no scope of its own: the unbound value is published only once the instance is shut.
- **The write-audit skill matches each call to its own result** (#65, #94): a `memory_id` is followed through its whole history, oldest first, before a gap is declared — a row whose last call is an `oracle_delete`, a row whose session was purged afterwards, and a staging row (`wal_` prefix or tag) whose final row exists are expected to be absent. A write the plugin refused before any statement ran is listed under `refused_writes` with the name of the refusal, not as a gap; a test asserts every refusal fragment occurs in `__init__.py`, so a reworded refusal fails a test. Background and lifecycle losses are read from the plugin's own WARNING lines and the local store, scoped ids are classified before a gap is declared, and the report groups by source and profile.
- **The profile relabel resolves its own collisions** (#68, #95): `--relabel-profile NAME --drop-superseded` deletes the superseded bare-id copy in the relabel itself (dry run unless `--apply`, one transaction, reports `dropped` and `not_dropped`); a report that lists collisions carries a `hint`, printed as one `Hint:` line on stderr so stdout stays one JSON document. README "Profile Relabel" states the order, what a collision is and what to do when the order was missed.

### Added
- `scripts/write_backlog.py` (#63, #99): `list`, `replay` and `clear` over the local store, dry run unless `--apply`, `--parked` for the rows the database refuses, `--home` for a profile other than the active one.
- Tests: `tests/test_id_width.py` (33) (#81); `tests/test_search_degraded.py` (#82) and two opt-in live tests (#84); `tests/test_write_loss_report.py` (#83) and `tests/test_write_loss_note.py` (#86); `tests/test_startup_ddl.py` (#88); `tests/test_lifecycle_drop_reporting.py` (#89); `tests/test_skill_event_scope_routing.py` (#92); `tests/test_backfill_scan.py` (#93); `tests/test_standing_instructions.py` (#98); `tests/test_write_backlog.py` and `tests/test_write_backlog_script.py` (#99); `tests/test_scope.py` extended (#100); `tests/test_doctor.py` and `tests/test_memory_cli.py` (#106); `tests/test_memory_mirror_writer.py` (#107); `tests/test_no_memory_platforms.py` (#110); `tests/test_refused_session.py` (#111); dead-pool eviction fault injection in `tests/test_shared_pool.py` (#114); `tests/test_scope_refused_sessions.py` (#115); `tests/test_scope_publication.py` (#118); `tests/test_skill_event_second_check.py` (19 threaded tests) (#119); `tests/test_queued_write_carries_its_scope.py` and `tests/test_refused_start_publishes_no_scope.py` (#120); the busy-shutdown join corrected in `tests/test_lifecycle_robustness.py` and `tests/test_shared_pool.py` (#102).

Not in this release: the post-release rollout itself (#58); a webhook route that fires a cron job, which the no-memory list cannot tell from a scheduled run (#117); the recurring IO errors on the live database (#78); and the #29 remainder — approximate search, the 1,200-character embedding window and the session and tag indexes (#112, #113, #61, #60) — with the PGA limit raise (#45) deferred as service-managed.

## [1.1.302] - 2026-12-07

The eleven approved fix PRs (#44, #46, #49, #50, #52, #53, #54, #55, #56, #57, #62), merged 2026-12-06–07 under owner merge approvals. No schema change.

### Changed
- **Hybrid search default ranking is now rrf** (#29, #44): unset or invalid `HERMES_ORACLE_RANKING` resolves to reciprocal-rank fusion; `weighted` stays fully supported as an opt-out. Behaviour change: exact identifiers (error codes, host names, ticket ids) now rank with the best semantic hits instead of below them.
- **Per-user memory scope for API-server sessions** (#43, #46): new setting `HERMES_ORACLE_SCOPE_API_SESSION` takes a named preset (`owui`) or a custom pattern (`re:<regex>`); the stored scope id becomes per-user while the scope key stays the full route. Modes off/auto/required fail closed on invalid settings; unconfigured required keeps the per-chat scope.
- **Skill-corpus rows are isolated per Hermes profile** (#14 option B, #49): `get_host_id()` derives `<host>-<profile>` for named profiles (the default profile keeps the bare id; an explicit `HERMES_HOST_ID` is used verbatim). New migration command `scripts/sync_skills.py --relabel-profile NAME` (repeatable, dry run unless `--apply`). Built-in memory mirror rows keep the bare host id.
- **One shared session pool per process and configuration** (#28 part 3, #55): providers whose connection fingerprint (user, DSN, table, timeouts, sizing) and credential digest match share one pool instead of each holding its own floor, with reference counting and schema bootstrap once per process and configuration (in-flight dedupe). Measured in a throwaway container at defaults: 5 providers go from 5 pools / 10 idle / 30 peak sessions to 1 pool / 2 idle / 6 peak. `health()` gains `pool_holders`. A long-lived host's idle footprint drops structurally at rollout.
- **Pool sizing is configurable per deployment** (#48, #53): `HERMES_ORACLE_POOL_MIN` (default `2`, `0` allowed), `HERMES_ORACLE_POOL_MAX` (default `6`, clamped 1–64), `HERMES_ORACLE_POOL_INCREMENT` (default `1`, clamped 1–max). Defaults preserve the previous behaviour exactly; invalid values fall back or clamp with a WARNING (the policy of the rest of the pool family); when min > max, max wins. The sizing segment joins the pool fingerprint, so a long-lived process rebuilds its pool when the env changes.
- **Capture rows are written without an embedding** (#28 parts 1, 2 and 4, #57): turn, session and skill-use rows queue with `embed=False` — one INSERT with a NULL embedding, no vector-index entry, the model never consulted, and the startup backfill scan does not claim them; `oracle_get` is unaffected (it reads by id, session or tag). `queue_prefetch` stays a no-op (already since 1.1.3; one more test pins it). The toolset copy of `oracle_sync_skills` is offered on request only.

### Fixed
- **No silent write loss** (#40, #42, #50): skill-lifecycle events revive a dead hook-bound provider or route once more through the live set before giving up; every unavoidable drop logs at WARNING each time and is counted in `health()` (`write_drops` / `write_failures`); background inserts get a bounded 3-attempt retry ladder tuned for DPY-4005 bursts, with final failures reported by memory_id/session/kind (never content). Corpus writes route by eligibility; user-data writes keep the same-scope filter.
- **Bounded, jittered retry for skill-corpus writes** (#41 Package B, #56): one ladder, `_transient_write_retry()` — at most 4 attempts, the wait before attempt n+1 is `0.5 s * 2**(n-1)` capped at 4 s with equal jitter (worst case 3.5 s), retried errors are only ORA-00060 deadlock victims and pool-wait timeouts (DPY-4005 / DPI-1040), never call timeouts; the wait is shutdown-aware. Lifecycle ingest retries the whole operation (re-reads the SKILL.md, re-checks the stored hash, replaces this host's rows under their deterministic ids — a retry cannot duplicate rows or write older text over newer); bulk sync retries through the provider hook (a direct connection keeps its single attempt); the backfill backoff is jittered inside its existing bounds. A lifecycle write still failing after the ladder is now counted in `health()` → `write_drops.lifecycle` (before, it was a WARNING only). Closes the measured baseline class: 6 lifecycle writes lost beyond a log line and 1 bulk sync surfaced as `partial`, out of 18 ORA-00060 occurrences.
- **Structural deadlock mitigations for the embedding backfill** (#41 Package A, #54): per-row backfill commits remove the batch-wide row locks held across concurrent multi-row skill DELETEs (the cycle all 15 baseline deadlock graphs captured); the startup NULL-embedding scan is host-scoped — it claims only `skill:<host>:` ids and rows tagged `metadata.host`.
- **Oracle is never silently lost in a gated session** (#38 residual, #52): the withheld-block digest no longer asserts tool availability it has not checked — when the `oracle` toolset is operator-disabled or registration failed, the first-turn digest carries a loud warning naming the situation, the fix (`hermes tools enable oracle`) and what not to do; the same warning goes to `agent.log`. `register()` logs a missing `PluginContext.register_tool` or a partial failure at WARNING instead of debug. New mirror `_oracle_toolset_disabled(platform)` resolves platform toolsets the way Hermes does; unknown is not off.
- **The test suite is isolated from the ambient environment** (#51, #62): `tests/conftest.py` drops every `HERMES_*` and `OCI_*` variable plus `TNS_ADMIN` and `HOSTNAME` at import and around every test; all 11 `_clean_env` call sites pass `clear=True`; the release-tag consistency check asks git (`rev-parse`, `merge-base --is-ancestor`) instead of comparing loose ref files. Plugin code unchanged. On a configured host the suite went from 12 failures (five planted variables) / 43 (a fuller deployment) to none; 18 new tests.

### Added
- **`skills/oracle-write-audit`** (#42, #50): standalone read-only audit/recovery skill — scans local `state.db` for executed versus quoted-but-unexecuted Oracle write calls and the real field failure signatures, classifies gaps CRITICAL/HIGH/MEDIUM/LOW, optional read-only `--check-live` cross-check, opt-in recovery plan (idempotent by memory_id; the script never writes).
- Tests: `tests/test_ingest_retry.py` (22 tests) plus one in `test_lifecycle_robustness.py` (#56); `tests/test_ambient_env.py` (9) and companions, 18 total (#62); pool-sharing race and measurement tests (#55); sizing validation tests (#53); toolset edge tests (#52); backfill and host-scoped scan tests (#54).

Not in this release: the remaining #29 items (explicit approximate search, the 1,200-character embedding window, the two indexes) and the database validation of the #29 remainder (#61), the PGA limit raise (#45, deferred — service-managed), the shared-pool eviction fault-injection test (#59, queued), and the post-release rollout itself (#58).

## [1.1.301] - 2026-11-20

Findings of #38: an `oracle_only` deployment that disables the `memory` toolset lost its `oracle_*` tools and the memory rules. There is no schema change.

### Added
- **The `oracle` toolset (#38)**: the eight `oracle_*` tools are also registered under the plugin's own `oracle` toolset, which resolves separately from `memory` and is on by default. The tools now stay available when the `memory` toolset is disabled. Registry handlers route to the live provider of the caller's session, else to the registering provider, else return a clean "not available" error; an availability check reports the driver and settings state without opening a connection.
- **`pre_llm_call` hook (#38)**: injects the memory rules on the first turn when Hermes withheld the provider's system-prompt block because `memory` is off (and does nothing when the block is present).
- **`pre_tool_call` hook (#38)**: under `HERMES_ORACLE_OPTIONAL_RULES=oracle_only`, refuses the built-in `memory` tool and `write_file` / `patch` writes to `MEMORY.md` and `USER.md`.
- **`scripts/doctor.py`**: standalone diagnostics (version, driver, which `OCI_DB_*` are set without values, a `SELECT 1` probe, the toolset gate and `memory.memory_enabled` when the Hermes config is readable). Exit 0/1.
- **`scripts/memory_cli.py`**: add / search / get / delete for operators, running the same handlers as the tools, out of process.
- Tests: `tests/test_toolset.py`.

### Fixed
- **#38**: the `oracle_*` tools and the rule block no longer vanish when the `memory` toolset is disabled.

### Documentation
- README and INSTALL gain "Tools and the memory toolset" (#38).
- New `POSTMORTEM.md` (#38).

## [1.1.3] - 2026-11-18

Findings of the 1.1.1.5 review that 1.1.2 left open (#23, #28, #29, #30, #31, #33, #34). Not in this release: one connection pool per provider (#28), and from #29 the explicit approximate search, the 1,200-character embedding window and the two indexes.

### Changed
- **Memory rules in the system prompt (#30, #28)**: rules 5, 6 and 7 (Oracle-only store, unavailability, write-ahead) are sent only where the profile sets `HERMES_ORACLE_OPTIONAL_RULES` (`oracle_only`, `write_ahead`, `confidence_tags`, a list, `all` or `none`). Rules 11 to 18 are new and always sent; rule 19 (confidence tags) is optional. A rule keeps its number on every host. A default session is sent 10,625 characters of rules and tool schemas (1.1.2: 11,545).
- **Rows written without a tool call (#28)**: new setting `HERMES_ORACLE_CAPTURE` (`turn`, `session`, `skill_usage`, a list, `all` or `none`; default `turn,session`). `[skill_usage]` rows are no longer written unless asked for.
- **Recall (#31)**: up to six memories and, in a block of their own, up to three skills of the shared corpus. A skill is listed by name and description; its body chunks are no longer recalled. Skills installed in the profile are left out.
- **`oracle_load_skill` (#31)**: new action `search`; `list` returns 50 names per page (was 500).
- **`oracle_sync_skills` (#31)**: offered only where the profile sets `HERMES_ORACLE_SYNC_SKILLS_TOOL`, and never to a user-scoped session.
- **`oracle_add` (#30)**: a single fact is compared with the stored rows first (one vector query, at most 3 seconds). Rows at or above `HERMES_ORACLE_ADD_SIMILAR_MIN` (default `0.9`; `0` turns the lookup off) are listed under `similar` in the reply. A fact that this session already stored with the same text, target and tags is not written again: the reply carries `duplicate: true` and the id of the stored row. A call with a `memory_id` always writes; a batch is stored without the lookup.
- **`queue_prefetch` (#28)** starts no search. Its result was used only when the next turn repeated the same message.

### Added
- **`HERMES_ORACLE_RANKING` (#29)**: `weighted` (default, the 1.1.2 ranking) or `rrf`: reciprocal-rank fusion of the two legs of a hybrid search, with the text leg searching for the longest words of the query instead of the first eight.
- Tests: `test_sterile.py`, `test_docs.py`, `test_skill_routing.py`, `test_add_similar.py`, `test_queue_prefetch.py`, `test_capture.py`, `test_prompt_rules.py`, `test_fusion.py`, `test_reembed.py`.

### Fixed
- **Hybrid search (#29)**: the merge of the vector rows and the text rows depended on the order in which the database returned them. It no longer does.
- **Hybrid and text search (#29)**: a query without a usable word searched for the literal word `memory`. It now has no text leg.
- **Search filter (#29)**: ids such as `testing-1` were hidden together with `test_` ids, because `_` is a wildcard in `LIKE`.
- **Missing driver (#23)**: the message names the command that fixes it (`hermes plugins enable oracle`, then a restart).
- `scripts/reembed_embeddings.py` no longer assumes a table size for its progress line.

### Documentation
- One install path, through the Hermes plugin manager: `hermes plugins install xl3v3r/hermes-oracle-memory --yes-deps --enable` (#23).
- README and INSTALL corrected against the code; a test compares the table of environment variables with the settings the provider reads (#33).

### Removed
- Development-tool files and strings specific to one site (#34). A test keeps them out.
- `LICENSE`, `CLA.md` and `pyproject.toml` name the licensor as "Taylor Ripley".

## [1.1.2] - 2026-11-18

Fixes from the 1.1.1.5 review (#14, #16 to #22, #24 to #27, #32).

### Added
- **Per-user memory scope (#17)**: `HERMES_ORACLE_SCOPE_MODE` = `off` (default), `auto` or `required`. In `auto` and `required` a session is bound at start to a scope derived from the gateway session key (`X-Hermes-Session-Key`) or from platform and user id; reads are limited to the caller's rows plus the shared skill corpus, and writes, updates and deletes to the caller's rows. `required` refuses to start on a network platform without an identity. A caller-chosen `memory_id` is stored per scope. A user-scoped session has no `oracle_sync_skills`, no `oracle_chunk(file_path=...)` and no automatic turn capture. `health()` reports `scope`.
- Column `scope_id VARCHAR2(300) DEFAULT 'global' NOT NULL` and index `<table>_SCOPE_IDX`, added at start-up only when the mode is `auto` or `required`. In `off` no statement names the column.
- `oracle_delete(session_id=...)`: `dry_run` and `max_rows` (#16).
- `tests/verify_provider.py` removes the rows it wrote; live tests are opt-in; a CI job bootstraps an empty schema in Oracle AI Database Free (#18, #19).
- Tests: `test_scope.py`.

### Fixed
- **Text index (#18)**: created as a plain search index. The `FOR JSON` index that 1.1.1 to 1.1.1.5 created on the CLOB column ended `FAILED` and rejected every write (`ORA-29861`); it is dropped and created again at start-up. DDL failures are logged.
- **Recall (#16)**: the recalled memory body is escaped.
- **`oracle_sync_skills` (#21)**: broad scan roots are judged by identity and by system-root ancestry.
- **Profiles (#24)**: home, settings and threads are bound to the profile the provider was initialized for.
- **Scripts (#20, #26, #32)**: one importer, shared helpers, no external embedding API, `--help` without Hermes; `setup_onnx_model.py` tolerates a database without `DBMS_CLOUD`.
- **Packaging (#25)**: the wheel carries `scripts/` and no compiled files; CI installs it and checks it.
- **Tests (#19, #22, #14)**: the unit suite cannot reach a database, drops an inherited `HERMES_HOME`, resolves temp dirs, and runs on macOS in CI.
- **Docs and prompt (#27)**: the vector index is HNSW, not IVF.

### Changed
- `handle_tool_call` dispatches to one method per tool; one INSERT builder and one search filter builder; dead embedding paths removed (#32).
- **Version bumps**: `1.1.1.5` → `1.1.2` across `VERSION`, `plugin.yaml`, `pyproject.toml`, `__version__`, README/INSTALL badges, both `skills/*/SKILL.md` pins, `AGENTS.md` and `NEEDS.md`. Release notes rotated to `RELEASE_NOTES_1.1.2.md`.

### Not in this release
- #16: agents and profiles that share one identity still share memory. #14 item 1 (profile isolation for a shared host id), #23, #28 to #31, #33 and #34 are open.

## [1.1.1.5] - 2026-11-15

Follow-ups to the 1.1.1.4 review (#14).

### Added
- `replace_foreign`: `oracle_sync_skills(replace_foreign=true)`, `sync_skills.py --replace-foreign` and `sync_skills_library(replace_foreign=True)` replace this host's copies stored from SKILL.md files outside the profile's skill dirs, after a warning. A sync that skipped such copies returns a `hint`.
- `scripts/sync_skills.py`: `walk_skill_tree()`, `is_live_skill_file()`, `profile_skill_roots()` and `IGNORED_SUBDIRS`, shared by the bulk sync and the lifecycle hook.
- Tests: `test_skill_followups.py`, `test_link_guard.py`; a runtime link guard in `tests/conftest.py`.

### Fixed
- **Foreign copies**: the bulk sync judges ownership against the profile's own skill dirs (its defaults plus `dirs`), not just the dirs a run scans, so a sync over a `--dirs` subset updates the copies it stored from the other dirs instead of skipping them as foreign. A `--dirs` run outside the default dirs does not take over a copy stored from a live default skill (it would be foreign to every later default sync); such entries carry `reason: default_dir` in `foreign_skills`, and the hint advises a sync without `--dirs` for them.
- **Lifecycle lookup**: a SKILL.md that resolves into an ignored tree (`.archive/`, `.git/` ...) is not live, so an archive event no longer keeps rows for a skill reached through a link into `.archive/`, and an ingest event no longer indexes it. The lookup walks any depth and enters each real directory once (it stopped at six levels); discovery ends on link loops the same way.
- **Backfill**: once shutdown has begun, rows not confirmed written are logged instead of re-read and re-queued, so retries no longer use up the drain budget; the startup scan picks them up. When the driver cannot report per-row counts, the whole group is re-checked instead of dropped silently.
- **Test guard**: while the suite runs, `os.symlink` and `os.link` (and so `Path.symlink_to` / `Path.hardlink_to`, including Python 3.10's pathlib accessor) refuse a link whose location or target lies outside the temp dir, and every link when the temp dir contains the user's real home, overlaps its installed plugin dir (after resolving links) or lies inside `$HERMES_HOME/plugins`. The source scan parses the `_link_in_tmp` helper (a comment no longer satisfies it) and flags `os.link`, aliased calls, `hardlink_to`, `from os import symlink` and shell `ln -s` / `-fs` / `--symbolic` / `/bin/ln`.

### Changed
- **Version bumps**: `1.1.1.4` → `1.1.1.5` across `VERSION`, `plugin.yaml`, `pyproject.toml`, `__version__`, README/INSTALL badges, both `skills/*/SKILL.md` pins, `AGENTS.md` and `NEEDS.md`. Release notes rotated to `RELEASE_NOTES_1.1.1.5.md`.

## [1.1.1.4] - 2026-11-14

### Added
- `oracle_sync_skills`: `prune`, `prune_limit` and `dry_run`; `oracle_load_skill fetch`: `host`; `list` reports `copies`.
- `scripts/sync_skills.py`: `--prune`, `--list-local`, `--migrate-host-identity --listing <file>` (dry run unless `--apply`) and `--reverse-host-identity`.
- Embedding backfill with exponential backoff (2–300 s, 8 attempts) and a startup scan that re-queues rows with a NULL embedding (#7).
- Tests: `test_lifecycle_robustness.py`, `test_recall_path.py`, `test_tool_surface.py`, `test_skill_identity.py`, `test_skill_ownership.py`, `test_script_hygiene.py`.

### Fixed
- **Cross-host skill deletes (#5)**: skill rows are `skill:<host>:<name>:c<N>`; sync, lifecycle and prune delete only this host's id prefix (LIKE wildcards escaped), never other hosts' copies or the host-less shared corpus. Each changed skill is replaced in its own transaction; a failed skill is rolled back and reported (`status: "partial"`) while the rest continue. `get_host_id()` gives the same id with or without `HOSTNAME` in the environment.
- **Lifecycle hook (#6)**: work moved off the caller's thread (one writer per skill and table in the process), events during a write are coalesced instead of dropped, the skill roots follow the active profile's Hermes home, the event name is validated, and the stored identity is the parsed skill name (as in the bulk sync). The writer key is fixed at scheduling time, and coalesced events run on the provider they reached. Skills are found up to six levels below a root. A copy whose stored SKILL.md is live outside the scanned skill dirs is not replaced, and `archived` keeps any copy whose stored SKILL.md still exists (unless it is the archived symlink's target). Profiles sharing a host id are not fully isolated (#14).
- **Writes lost during an ONNX cooldown (#7)**: the row is written with a NULL embedding and backfilled; `shutdown()` drains the backfill within its budget. The backfill keeps only a row's latest text and writes a vector only while the row has none and still holds that text; rows the guard skips are re-read and re-queued with their stored text (bounded). Short text is bound as a string, longer text as a temporary CLOB released at the commit.
- **Pool lifecycle (#8)**: the old pool is retired on re-init and failed init; `shutdown()` does not close the pool while a worker is still busy.
- **Transactional insert (#9)**: savepoint per attempt inside a caller's transaction, no retry inside a broken transaction; `ORA-00060` is a data error.
- **Recall path (#10)**: fresh cursor per `ORA-51815` retry, CLOBs as strings in one round trip (`fetch_lobs=False`; the `DB_TYPE_LONG` output handlers are gone), sized `arraysize`/`prefetchrows`, ranking before the `top_k` cut, one hybrid text weight, timeouts classified by error code.
- **Tool surface (#11)**: `oracle_add` ≤ 100 facts × 32,000 chars, all-or-nothing; `oracle_get` limit enforced; search results capped at 4,000 chars with tags; `max_words` 10–1000; `skill:` rows read-only for generic tools (`oracle_delete` included); case-insensitive tags; memory mirror handles `replace`/`remove`.
- `oracle_load_skill`: `fetch` bounds rows per copy in SQL and keys copies by (host, path); `list` pages over distinct names (no repeated names, no short pages) and its filter is a literal substring; Oracle NUMBER metadata serialises.
- Bulk sync: `mode="full"` passed as a keyword was overridden by the positional default and ran a meta sync; another host's identical copy no longer counts as current; a meta-only copy is not current for a full sync; a copy is current only when it records the skill's present path; a same-host copy whose SKILL.md is live in another profile is never replaced (`skipped_foreign`).
- Stored SKILL.md paths are in-root (unresolved), so skill dirs symlinked into a root are archived and pruned correctly; `--list-local` listings carry both the in-root and the resolved path, and the migration matches legacy rows on either.

### Changed
- **Helper scripts (#12)** read `OCI_*` from the environment and load a KEY=VALUE file only with `--env-file`; nothing is read at import time.
- `pyproject.toml`: `license = "BUSL-1.1"` (SPDX) with `license-files`; build requires `setuptools>=77`. CLA allowlist names its bots instead of `*[bot]`.
- `scripts/sync_skills.py --migrate-host-tags` (path-prefix relabel) replaced by `--migrate-host-identity`.
- **Version bumps**: `1.1.1.3` → `1.1.1.4` across `VERSION`, `plugin.yaml`, `pyproject.toml`, `__version__`, README/INSTALL badges, both `skills/*/SKILL.md` pins, `AGENTS.md` and `NEEDS.md` (stale since 1.1.0.1; now covered by the version test).

### Notes
- No schema change. Single-current-notes convention maintained: this is `RELEASE_NOTES_1.1.1.4.md`; the v1.1.1.3 notes file was removed.
- Test suite: 450 passed / 3 skipped.

## [1.1.1.3] - 2026-11-14

### Added
- **Handoff rows**: `oracle_add` accepts an optional caller-chosen `memory_id` (upsert) and `tags` (stored lower-cased in `metadata.tags`); `oracle_update` can replace tags without re-embedding (`content` now optional); `oracle_search` filters by `tags` with `tag_match` `all`/`any` in every mode.
- **`oracle_get` tool**: exact read by `memory_id`(s) and/or tags, newest first, with `missing` ids reported; no embedding, so it works during an ONNX cooldown.
- System-prompt rule 10 (HANDOFFS) describing the `handoff:<project>:<topic>` convention.
- `tests/test_handoff.py`, timeout-consolidation tests, and a `tests.yml` CI workflow (Python 3.11/3.13, sandboxed `HOME`, version-drift check).

### Fixed
- **ONNX cooldown misclassification**: session/connection errors (`ORA-00028/01001/01002/03113/03114/03135`, `DPY-4005/4011/4024`), data/constraint errors (`ORA-00001`, `ORA-01400`, `ORA-12899`, …), and non-Oracle Python exceptions no longer start the 60 s process-wide ONNX cooldown.
- **Stale `call_timeout` on reused connections**: `_CallTimeoutPool` re-applies the default budget on every acquire (writes no longer inherit a read clamp → `DPY-4024`).
- **Poisoned pooled sessions**: connections that raised a session-level or non-Oracle error are dropped, not returned; search retries once on a broken session.
- **`on_skill_lifecycle` after provider shutdown**: the hook and background writer route to a live provider in the process instead of failing with `pool not initialized`; `shutdown()` no longer closes the pool under an active writer.
- **Unbounded pool wait**: pool uses `POOL_GETMODE_TIMEDWAIT` (20 s, `HERMES_ORACLE_POOL_WAIT_TIMEOUT_MS`) instead of blocking forever.
- **Search timeout env ignored**: `HERMES_ORACLE_SEARCH_TIMEOUT_MS` now drives the per-query clamp (default raised 13 s → 30 s); float values for `HERMES_ORACLE_INGEST_TIMEOUT` no longer crash `initialize()` / `scripts/sync_skills.py`.
- **Destructive tests**: the drift test no longer copies over `~/.hermes/plugins/oracle` and profile copies (now read-only, opt-in via `HERMES_ORACLE_DRIFT_DIR`); `tests/test_skill_bundles.py` (wrote into `~/.hermes/skills`) removed; the version test no longer deletes files.
- CLA workflow allowlist syntax (comma-separated).
- **Credential exfiltration via `oracle_chunk(file_path=...)`** (security): the tool read any file the model named and stored it in the shared database. Credential and system paths (`.env*`, `auth.json`, `.netrc`, `.ssh`/`.aws`/`.oci`/`.gnupg`/… directories, `*.pem`/`*.key`/wallets, `/etc`, `/proc`, `/root`, …) are refused after `resolve()`, so `..` and symlinks cannot bypass the check (macOS `/private/...` roots included; token stores such as `.config/gcloud`, `.config/gh`, `.envrc` and shell history too). The user's home and `HERMES_HOME` are exempt from the system-root check only, so root/service installs keep working (a home that is itself a system root such as `/etc` or `/var/lib` exempts nothing).
- **`oracle_delete` thread purge could wipe shared data**: `session_id="skills"` deleted the whole skill corpus and `"none"` unrelated rows. Reserved ids are refused, a purge never deletes `role='skill'` rows, and passing both `memory_id` and `session_id` is an error.
- **`oracle_sync_skills` argument handling**: a string `dirs` was iterated per character (scanning `/`); `force="false"` meant true. `dirs` accepts a string or list, refuses `/`, `$HOME`, system and credential dirs; `force` parses text; `mode`/`batch_size` validated.
- **Skill-lifecycle sync never ran in-process**: `from scripts.sync_skills import …` resolves to the host's own `scripts` package inside Hermes and failed silently. The module is now loaded by path and cached; importing it no longer reads the Hermes `.env`, re-execs, or edits `sys.path` (CLI only).
- **Archived skills never pruned**: lookups ignored hidden trees, so the `.archive/` copy no longer counts as "still present".
- **Connections reused after a call timeout**: a timed-out session (`DPY-4024`, `DPI-1067`, …) is dropped instead of returned to the pool; reusing it was the likely source of `ORA-01002` / `'NoneType' object is not iterable` on later searches. `_search` never retries a timeout.
- **Prefetch start race**: two concurrent prefetches could `start()` the same thread (`threads can only be started once`).
- **Failed `initialize()` looked ready**: on any init error the new pool is closed, `_initialized` cleared and the provider unregistered from the hook registry.
- **Busy `shutdown()` then re-`initialize()`** left background writes stopped/unregistered; the reuse path now re-arms the provider. **Skill-lifecycle upsert is atomic**: the DELETE of a skill's rows and the re-INSERT now commit in one transaction (`_insert_many(tx_conn=...)`, savepoint per attempt, embedding backfill queued after commit), so a failed or interrupted insert leaves the previous rows instead of removing the skill from every host. Lifecycle writers are started and recorded under one lock and refused once `shutdown()` has begun. `shutdown()` waits for in-flight skill-lifecycle writers like the other writers, gives a read-only prefetch 3 s, and if a connection is still borrowed closes the pool in the background once it returns (forced only after every call budget has expired) instead of leaking it or killing the call. A provider is registered for hooks only after schema setup succeeds.
- **`oracle_get`**: a string `memory_ids` is no longer split into characters (accepts one id, comma/space list, or JSON array); results cut off by `limit` report `truncated` instead of listing existing rows as `missing`; id lookups combined with tags default the limit to the id count.
- **Upsert race with a concurrent delete** returned `upserted: true` with nothing written; it now returns an error. `_update_row` and the `oracle_delete` purge drop broken sessions like other paths; the hook fallback picks the newest provider by registration order (WeakSet order is arbitrary).
- `scripts/sync_skills.py` parses `HERMES_ORACLE_INGEST_TIMEOUT` with the plugin's clamp (30–7200 s; bad/≤0 → 600 s) instead of crashing or disabling the timeout.

### Changed
- `created_at` projected in the search SQL; the secondary per-search query is gone (from PR #3).
- Pool idle timeout 5 s → 300 s (`HERMES_ORACLE_POOL_IDLE_TIMEOUT`); prefetch wait 0.5 s → 3 s (`HERMES_ORACLE_PREFETCH_WAIT`); pool fingerprint includes both.
- **Version bumps**: `1.1.1.2` → `1.1.1.3` across `VERSION`, `plugin.yaml`, `pyproject.toml`, `__init__.py.__version__`, README/INSTALL badges, and both `skills/*/SKILL.md` version pins.

### Notes
- No schema change. Single-current-notes convention maintained: this is `RELEASE_NOTES_1.1.1.3.md`; the v1.1.1.2 notes file was removed.
- Test suite: 323 passed / 3 skipped (new `tests/test_audit_fixes.py`).

## [1.1.1.2] - 2026-11-10

### Fixed
- **Search-timeout default corrected 10x**: `HERMES_ORACLE_SEARCH_TIMEOUT_MS` now defaults to `13000` (13 s), the true timeout budget used by the read-path fail-fast clamp (`_SEARCH_TIMEOUT_MS`, derived from the `13.0` s `HERMES_ORACLE_SEARCH_TIMEOUT`). The previous `1300` (1.3 s) value was an undetected 10x typo in `initialize()`'s env-read; it was inert in practice because `pool_call_timeout = max(search_ms, ingest_ms)` is always dominated by the 600 s ingest default, but the fingerprint and the pool's declared budget silently disagreed with the documented 13 s.
- **Single timeout read in `initialize()`**: the ingest/search timeout values are now computed from the environment at one point (below the pool-reuse check) and reused for both the pool fingerprint and the pool construction, eliminating the duplicated env-read block that previously recomputed the same three values inside the `try:` immediately before building `pool_kwargs`.

### Changed
- **`INSTALL.md`**: the ADB connection sample now uses the real TCP/TLS port (`1522`, the tcps port), replacing the generic `1521` placeholder.
- **README/INSTALL env tables**: now name the variable the code actually reads — `HERMES_ORACLE_SEARCH_TIMEOUT_MS` (default `13000`) — instead of the undocumented `HERMES_ORACLE_SEARCH_TIMEOUT`/`1300` the code never reads.
- **Version bumps**: `1.1.1` → `1.1.1.2` across `VERSION`, `plugin.yaml`, `pyproject.toml`, `__init__.py.__version__`, README/INSTALL badges, and both `skills/*/SKILL.md` version pins.

### Notes
- Single-current-notes convention maintained: this is `RELEASE_NOTES_1.1.1.2.md`; the v1.1.1 notes file was removed.
- Test suite unchanged at 241 passed / 2 skipped (the timeout tests already encode the corrected 13000 ms values).

## [1.1.1] - 2026-11-07

### Changed
- **Sterile distribution / identifier scrub** (no provider, sync, or search behavior change): removed every environment-specific and person-specific identifier from the shipped tree — the two fleet hostnames (and any reference to the decommissioned third host), system / contributor usernames and their absolute build-home paths, the production OCI region + ADB service descriptors, and a guessed default DB-user value in docs. Docs and test fixtures now use placeholders and synthetic hosts (`hosta`/`hostb`/`hostc`, `/srv/fixtures/`). No credentials were ever in the tree; this removes their *appearance* plus all origin identifiers so the plugin is installable on any host without leaking where it came from.

### Fixed
- **Clean install-scan verdict** — the tree now clears the in-process Hermes plugin security scanner (plugin-guard-v12) with a **`safe` verdict: 0 critical, 0 high** (was `caution`, 2 high). The two HIGH findings were (1) the `md_link_exfil` pattern tripped by GitHub-Expressions interpolation inside a markdown link in `.github/workflows/cla.yml` (a prompt-injection/exfil trip-wire on a workflow file), and (2) a `hardcoded_secret` pattern tripped by a credential-shaped placeholder literal in `INSTALL.md`. Both removed; the remaining 30 findings are medium/low informational (reading own `.env`, self `git clone`, self `pip install`, `subprocess` interpreter probe, deliberate hostile-string test fixtures) and do not gate installation.

### Notes
- Single-current-notes convention maintained: this is `RELEASE_NOTES_1.1.1.md`; the v1.1.0.1 notes file was removed.
- Test suite unchanged at 241 passed / 2 skipped (fixture renames are assertion-consistent).
- Git *history* (40 pre-1.1.1 commits) still contains the old identifiers — only the installed/distributed tree (what the scanner reads) is scrubbed.

## [1.1.0.1] - 2026-11-07

### Fixed
- **Sync re-exec guard (interpreter selection)**: `scripts/sync_skills.py` now re-execs into a venv whose path provides `oracledb` (import probe, not realpath comparison), instead of failing with `Oracle memory pool failed: No module named 'oracledb'` when launched from a bare system/`tools`-python interpreter. Guarded by the `_HERMES_ORACLE_SYNC_REEXEC` env flag to prevent re-exec loops.
- **Canonical skill meta-row ID**: `format_skill_payload(mode="meta")` now emits `memory_id = skill:{host}:{name}:c0` (with `chunk_index: 0`) — identical to the full-mode chunk-0 row. The previous bare `skill:{host}:{name}` ID was invisible to the sync dedup select, the list predicate, and the lifecycle idempotency check, causing `ORA-00001` unique-constraint failures and broken idempotency on the second sync run.
- **DPY-4024 on bulk writes (call-timeout clamp)**: `_session_callback` previously set `conn.call_timeout = _SEARCH_TIMEOUT_MS` (13 s) on *every* pooled connection — including the fresh connections `_insert_many` acquisitions — so a single in-DB ONNX batch embedding that exceeded 13 s was killed with `DPY-4024` and the whole sync rolled back. The default per-connection budget is now `max(_SEARCH_TIMEOUT_MS, _INGEST_TIMEOUT_MS)`; read paths (health, search, skill fetch, list) set their tight 13 s window themselves after acquire, so interactive recall keeps fast-fail.
- **ONNX transient-error fallback**: embedding errors other than `ORA-51815`/`ORA-54401` (e.g. `ORA-01013`, `ORA-04031`, PGA/parallelism/OOM-class server hiccups) previously hit `_onnx_mark_failed()` (60 s process-wide cooldown + lost row) in the `_insert`/`_insert_many` ladders. They now degrade to the existing NULL-embedding + background-backfill path. The same transient gate now also covers the `oracle_update` (UPDATE ladder), which previously still had only the shape-error variant — the last write path missing it.
- **Pool fingerprint includes timeout config**: `initialize()` fingerprint is now `user@dsn:table:ct=<call_timeout_ms>` so long-lived processes re-create the pool when `HERMES_ORACLE_INGEST_TIMEOUT` / `HERMES_ORACLE_SEARCH_TIMEOUT_MS` change, instead of silently serving connections with a stale `call_timeout`.
- **Self-deadlock in live sync (`scripts/sync_skills.py`)**: the sync's main connection `DELETE`s replaced skill rows, then the provider's `_insert_many()` re-`INSERT`s the same `memory_id`s on a *second* pool connection, blocking on the first connection's own uncommitted delete locks (the first is parked inside the `_insert_many` call and never commits). Deletes are now committed before `_insert_many`, and any in-database error rolls the connection back before release so no uncommitted delete transaction leaks to the next run.

### Cleanup
- **Code audit / slop-removal pass**: three anachronistic `Tuple[str, dict]` annotations in `__init__.py` (undefined name — only safe because `from __future__ import annotations` defers evaluation — now builtin `tuple`), a dead `nonlocal` binding in the fallback YAML parser, and two unused `import sys` in maintenance scripts. Every one of the 72 broad `except` handlers was classified and confirmed best-effort with a functional fallback; all 30+ pool-acquire sites audited for nested holds (none); no redundant DB round-trips found in the search path.

### Tests
- `test_oracle.py` version-consistency test updated to 1.1.0.1 (VERSION, `__init__.py`, `plugin.yaml`, `pyproject.toml`, `skills/oracle-import/SKILL.md`, README, INSTALL, single current `RELEASE_NOTES_1.1.0.1.md`, `v1.1.0.1` tag-vs-master check, install-metadata revision).
- `test_sync_skills.py` meta-mode assertion updated to the canonical `skill:{name}:c0` ID.

## [1.1.0] - 2026-11-06

### Added
- **Shared-Corpus Read Path (`oracle_load_skill`)**:
  - Full skill discovery and reconstruction path (`action="fetch"` / `action="list"`) allowing any Hermes host to discover and load any skill in the shared corpus dynamically at runtime without local disk installation.
  - Word-accurate chunk reassembly reproducing source documents from 80-word, 10-word overlap chunks including bundled reference files.
  - Multi-variant resolution with explicit path and variant disambiguation.
  - Cost guard capped via `HERMES_ORACLE_SKILL_FETCH_MAX_CHUNKS` (default: 400).
- **Live Lifecycle Ingestion (`on_skill_lifecycle`)**:
  - In-process hook integration syncing skills into Oracle 26ai ADB immediately upon `created`, `edited`, `patched`, `installed`, or `restored` events.
  - SHA256 hash idempotency preventing redundant DB round-trips when skill contents are unchanged.
  - Safe retirement on `archived` events when local files are removed.
- **Zombie-Safe Host-Scoped Pruning (`scripts/sync_skills.py`)**:
  - Host-scoped pruning keyed on `(skill_name, metadata.path LIKE host_root)` pairs—foreign-host skills are strictly preserved, while locally deleted skills are cleaned up up to `--prune-limit`.
  - Host-tagged `memory_id` and `conv_ref` convention (`skill:{host}:{name}:cN`) preventing accidental sibling host overwrites.
  - Dead SQL leg 3 removed (`OR memory_id LIKE :3`); one-shot migration utility (`--migrate-host-tags`).
- **Resilient & Idempotent Initialization**:
  - Idempotent `initialize()` preventing duplicate connection pools and eliminating `pool not initialized` warnings during multi-context instantiation.
  - Stale connection detection and automatic re-acquisition for ADB restart recovery.
  - Provider health diagnostic reporting (`health()`).
- **Separated Ingest Timeout**:
  - Autonomous ingestion timeout (`HERMES_ORACLE_INGEST_TIMEOUT`, default 600s) decoupled from query search timeouts (`HERMES_ORACLE_SEARCH_TIMEOUT_MS`, default 1300ms).
- **New Skill**:
  - Added `skills/oracle-skill-corpus/SKILL.md` registered via `register(ctx)`.

### Docs
- Bumped canonical version to `1.1.0` across `VERSION`, `__init__.py`, `plugin.yaml`, `pyproject.toml`, `README.md`, `INSTALL.md`, `AGENTS.md`, `NEEDS.md`, `CHANGELOG.md`, `skills/oracle-import/SKILL.md`, and `skills/oracle-skill-corpus/SKILL.md`.
- Maintained single current release notes file `RELEASE_NOTES_1.1.0.md`.

## [1.0.9.6] - 2026-11-01

### Fixed
- **Skill Retrieval Starvation (P0)**:
  - Removed `ORDER BY CASE WHEN role = 'fact' THEN 1 ELSE 2 END ASC` from the top-k cut of `_build_hybrid_search_sql` (both ONNX and fallback branches), `_build_vector_search_sql` (both branches), and `_build_text_search_sql`.
  - Root cause: the role key sorted ahead of the similarity key before `FETCH FIRST :k`, so with ≈1,379 `role='fact'` rows and `k = 2 * top_k = 10`, the candidate window was always filled by facts and **no `role='skill'` row could ever be returned** — 31,734 skill chunks across 2,301 skills were unreachable in hybrid, vector and text mode.
  - Candidates are now selected purely by similarity (`ORDER BY distance ASC` / `ORDER BY txt_score DESC`), so the skill index participates in retrieval again.
- **Post-Fusion Role Weighting (P1)**:
  - Role preference moved fully into `_WEIGHT_ROLE`, which is applied after candidate selection.
  - Added `skill: 0.85` (below `fact: 1.0`, above `turn: 0.75`): a clearly closer skill chunk outranks a weaker fact, while at comparable relevance first-person facts still win — no starvation, no skill flooding of factual recalls.
- **Wider Candidate Pool (P1)**:
  - `_search` now requests at least 50 candidates per branch (`_MIN_CANDIDATE_POOL`, env `HERMES_ORACLE_MIN_CANDIDATE_POOL`) instead of `2 * top_k`.
  - Rationale: role weighting, prefix boosting and diversification all run after the cut, so a narrow window let the corpus densest in embedding space monopolise results — the structural cause behind the starvation bug (a bare `HANDOFF` query returned seven chunks of one unrelated skill).
- **Per-Source Diversification (P1)**:
  - Added `_diversify_rows()` and `_MAX_CHUNKS_PER_SOURCE` (env `HERMES_ORACLE_MAX_CHUNKS_PER_SKILL`, default 2): a single skill may contribute at most 2 chunks per result set.
  - Source identity comes from `conv_ref` when present, otherwise from the `[skill_ingest] [skill:<name>]` prefix; rows with neither (facts, turns) are never capped.

### Tests
- **Regression Coverage (P1)**:
  - `test_sql_builders_select_candidates_by_similarity_not_role` — asserts no builder ranks by role before `FETCH FIRST`, and that every branch orders by its similarity key.
  - `test_skill_rows_weighted_below_facts_but_never_starved` — asserts skill weighting sits between fact and turn, that a closer skill chunk wins, and that facts still win at equal relevance.
  - `tests/verify_provider.py` gained a live skill-reachability guard: a skill query must return `[skill_ingest]` rows or verification fails.
  - `test_skill_bundles` now skips (instead of failing) on hosts where the curated bundles were never deployed.
- **Test Script Consolidation (P2)**:
  - Removed the duplicate `scripts/run_tests.py`; `tests/run_tests.py` is the single test runner.
  - Moved `scripts/verify_provider.py` → `tests/verify_provider.py`; `scripts/` now holds operational utilities only.
  - `test_all_test_scripts_directory_structure` enforces that test/verification scripts live in `tests/` and not in `scripts/`.

### Docs
- Bumped canonical version to `1.0.9.6` across `VERSION`, `__init__.py`, `plugin.yaml`, `pyproject.toml`, `README.md`, `INSTALL.md`, `AGENTS.md`, `NEEDS.md`, `CHANGELOG.md`, and `skills/oracle-import/SKILL.md`.
- Refreshed the criticality notices, the "What's new" section, and the verification instructions (now `python3 tests/verify_provider.py`).
- Rewrote `NEEDS.md` to reflect resolved items 1-6 and the one remaining per-host deployment decision.
- Maintained single current release notes file `RELEASE_NOTES_1.0.9.6.md`.

## [1.0.9.5] - 2026-11-01

### Fixed & Fortified
- **Read Path ORA-51815 Retry & Graceful Degradation (P1)**:
  - Added 3-attempt backoff with 0.5s increments (`_51815_BACKOFF_SECS * (attempt + 1)`) for `_execute_hybrid_search` and `search(mode="vector")` on transient snapshot conflicts (`ORA-51815`).
  - Gracefully degrades hybrid search to Oracle Text search on exhausted retries rather than raising `RuntimeError`.
- **Vector Index Maintenance Path & DDL (P1)**:
  - Added canonical `VECTOR_INDEX_DDL` constant in `__init__.py`.
  - Provided `scripts/rebuild_index.py` maintenance utility to cleanly drop and recreate vector indexes with `DBMS_STATS.GATHER_TABLE_STATS` stats gathering.
  - Documented that `ORA-51815` requires waiting/retrying rather than rebuilding.
- **Batched DELETE Pre-Pass (P2)**:
  - Collapsed serial delete queries into `executemany` batches of 500 records.
  - Scoped deletions strictly to existing DB skills in the target sync set, preventing round-trip latency and protecting external corpora.
- **Exposed Ingestion Batch Size (P2)**:
  - Exposed `--batch-size` (default 50) across `scripts/sync_skills.py` CLI, `OracleMemoryProvider.sync_skills()`, tool dispatcher, and tool schema.
- **References Directory Chunking (`references/`) (P2)**:
  - Discovers text reference files (`.md`, `.txt`, `.rst`) under `references/` alongside `SKILL.md`.
  - Sequentially chunks reference files with `conv_ref=skill.name` continuing after body chunks and computes composite SHA-256 hashes.
- **Local Skills Full Sync & Verification (P1)**:
  - Fully ingested `~/.hermes/skills`, verifying the chunk count of a skill that has a reference file.
  - Added verification checks comparing DB chunk counts against `format_skill_payload(skill, mode='full')`.
- **Curated Bundle Manifest Symlinks (P1)**:
  - Created curated symlinks under `~/.hermes/skills/` for the skills referenced by the manifests in `~/.hermes/skill-bundles/*.yaml`.

### Added
- Dedicated unit tests for read path ORA-51815 retry and degradation, vector index DDL, rebuild script execution, reference directory indexing, and batch delete chunking.

### Changed
- Bumped canonical version to `1.0.9.5` across `VERSION`, `__init__.py`, `plugin.yaml`, `pyproject.toml`, `README.md`, `CHANGELOG.md`, `INSTALL.md`, and `skills/oracle-import/SKILL.md`.
- Enforced 100% zero drift between the build checkout, `~/.hermes/plugins/oracle`, and all profile environments.
- Maintained single current release notes file `RELEASE_NOTES_1.0.9.5.md`.

## [1.0.9.4.1] - 2026-10-30

### Fixed & Fortified
- **Retrieval Weighting & Re-Ranking**:
  - Implemented dynamic post-retrieval weighting (`_apply_weights`) incorporating exponential recency decay (`0.85 + 0.15 * exp(-age_days / 120)`), role weighting (`fact: 1.0`, `user: 0.9`, `session: 0.9`, `turn: 0.75`, `assistant: 0.75`), telemetry dampening (`0.05` for `[skill_usage]`, `[skill_vectorization*]`), and short content penalty (`< 25 chars -> 0.9`).
  - Added candidate `created_at` batch PK resolution chunked at 500 records with clean unweighted fallback on database errors, robust cursor lifecycle management on pool connection acquisition, and flexible support for `datetime.date`, ISO strings, and unix epoch timestamps.
  - Hardened sorting against `NoneType` and invalid scores, non-dict elements, and tuple input collections.
  - Hardened `_JUNK` filter across text, vector, and hybrid SQL query builders with telemetry filter to keep lifecycle telemetry out of retrieval candidate sets.
- **Test Harness Robustness**:
  - Guarded `test_zero_drift_with_installed_plugin` against `repo_dir.resolve() == plugin_dir.resolve()` to prevent `shutil.SameFileError` when tests run directly from the installed plugin directory.
  - Hardened file synchronization across repository, installed plugin, and profile environments to track and sync all files including `CLAUDE.md`.

### Added
- Comprehensive unit tests in `tests/test_oracle.py` verifying recency decay, role weighting, telemetry penalty, short content penalty, batch database lookup, date and unix timestamp support, none/corrupt score sorting resilience, cursor lifecycle, and graceful error fallback.

### Changed
- Bumped canonical version to `1.0.9.4.1` across `VERSION`, `__init__.py`, `plugin.yaml`, `pyproject.toml`, `README.md`, `CHANGELOG.md`, `INSTALL.md`, and `skills/oracle-import/SKILL.md`.
- Enforced 100% zero drift between the build checkout, `~/.hermes/plugins/oracle`, and all profile environments.

## [1.0.9.4] - 2026-10-30

### Fixed & Fortified
- **Search Ranking & Turn Noise Filtering**:
  - Prioritizes durable `role='fact'` entries over generic noise and sorts by recency (`created_at DESC`) across all text, vector, and hybrid search SQL queries.
  - Normalizes text score against standard Oracle Text max score (`min(1.0, txt / 100.0)`).
  - Implements exact prefix match boosting (`_is_prefix_match`) with word-boundary and stop-word validation, adding a `+0.15` relevancy boost to memories whose titles or content prefixes match the search query across hybrid, text, and vector recall modes.
  - Hardens `_JUNK` filter with `NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')` to prevent conversation turn and session noise from polluting retrieval results.
- **In-Database ONNX Insert & Update Fortification**:
  - Retries transient snapshot conflicts (`ORA-51815`) in `_insert`, `_insert_many`, and `oracle_update` up to `_EMBED_MAX_RETRIES` with progressive backoff.
  - Retries sequence length violations (`ORA-54401`) with a conservative token clamp (`_CONSERVATIVE_EMBED_CHARS = 400`), guaranteeing tokens stay safely below 512 across `_insert`, `_insert_many`, `oracle_update`, and `_embed_many_tagged`.
  - Enqueues rows into `_queue_embed_backfill` on any fallback insert/update with NULL embedding to guarantee asynchronous background embedding computation without turn loss.

### Added
- Unit tests covering ORA-54401 conservative token clamp retry and success, ORA-51815 transient snapshot conflict retry and success, oracle_update fortification, vector search prefix boosting, and background backfill queueing on null fallback in `tests/test_oracle.py`.
- Automated live verification checks for prefix ranking and turn noise exclusion in `scripts/verify_provider.py`.

### Changed
- Bumped version to `1.0.9.4` across `__init__.py`, `VERSION`, `plugin.yaml`, `pyproject.toml`, `skills/oracle-import/SKILL.md`, `README.md`, `INSTALL.md`, and test suites.
- Enforced 100% zero drift across repository, installed plugin (`~/.hermes/plugins/oracle`), and all profile environments.
- Replaced previous release notes with `RELEASE_NOTES_1.0.9.4.md` per release documentation policy.

## [1.0.9.3.2] - 2026-10-29

### Fixed
- **Defect 1 (`plugin_root` structural discovery)**: Replaced static 3-level parent traversal with `_find_plugin_root` upward directory scanning for `plugin.yaml` and `__init__.py` in `skills/oracle-import/scripts/import_conversations.py`. Restores bulk conversation and archive migration without `FileNotFoundError`.
- **Defect 2 (Provider import fallback chain)**: Fortified provider dynamic import fallback chain in `import_conversations.py` to catch all exceptions, verify file existence, and emit diagnostic path logging.

### Added
- Unit test suite `TestOracleImportScript` in `tests/test_oracle_import.py` for structural discovery and fallback error branches.

### Changed
- Bumped version to `1.0.9.3.2` across `__init__.py`, `VERSION`, `plugin.yaml`, `pyproject.toml`, `skills/oracle-import/SKILL.md`, `README.md`, `INSTALL.md`, and test suites.
- Purged previous historical release notes files prior to v1.0.9.3.2 per release policy.
