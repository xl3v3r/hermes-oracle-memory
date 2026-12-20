# Release notes -- hermes-oracle-memory 1.1.501

**Date:** 2026-12-19
**Type:** Feature release: the fifteen findings of GitLab #11. The memory table is not changed. Two tables are created beside it. An older version of the plugin on the same table runs as before.

## What shipped

- **Deleted rows can be restored for 30 days.** `oracle_delete` keeps the row in `<table>_TRASH`, with who deleted it and when; `oracle_delete(restore=true)` brings back one row, the rows of a session, or everything a session deleted; `oracle_get(deleted=true)` reads what can be restored.
- **One call to store a fact.** `oracle_add` reads back what it wrote and says `"confirmed": true`. The write-ahead rule (rule 7: stage, search, write again, delete) is retired and no longer sent.
- **A long row is found by any part.** A row longer than one embedding window is embedded in up to 16 windows; a search by meaning takes the nearest one and returns the row once. The later vectors are in `<table>_PARTS`.
- **`oracle_update` can add to a row** (`append`) and can refuse a write when the row was written since it was read (`if_unchanged_since`).
- **Results fit.** One result carries at most 20,000 characters of row text; rows past that are listed by id and first line, and `oracle_get` pages with `offset`.
- **The session's own topic first.** Rows that share no topic tag with the session, and that it did not write, rank 15 % lower.
- **An index of the standing instructions** under `oracle_only`, when not all of them fit the prompt in full.
- **`oracle_add(supersedes=[...])`** marks the rows a fact replaces. They are no longer recalled.
- **Smaller things:** a missing id is answered with the ids that look like it; `similar` compares within a topic and names the id to update; a delete of a staging row warns when no other row holds its text; a skill's text in a search result is labelled.

[CHANGELOG.md](CHANGELOG.md) has each change. The README sections "Deleting and restoring", "Long rows", "Result size", "Changing a row" and "What `oracle_add` answers" say how each works.

## Upgrade notes

1. **Run once, after the first start on 1.1.501: `python3 scripts/reembed_embeddings.py --mode parts`.** Rows that are already stored have no later windows until then. `--dry-run` counts the rows and windows first. Each window is one embedding in the database.
2. **Two tables appear beside the memory table.** `<table>_PARTS` is created when a Hermes process first starts on this version, `<table>_TRASH` at the first `oracle_delete`. Under `HERMES_ORACLE_SCHEMA_POLICY=REQUIRE_EXISTING` neither is created: INSTALL.md has the two statements, and until they are run long rows are embedded by their first window and deletes are final, as before.
3. **A deleted row stays in the database for 30 days.** `HERMES_ORACLE_TRASH_DAYS=0` makes deletes final again. What a script deletes in SQL, and what the skill sync replaces, is not kept.
4. **Rule 7 is gone from the prompt.** A profile that names `write_ahead` in `HERMES_ORACLE_OPTIONAL_RULES` starts as before and receives no rule for it. A standing instruction of your own that asks for staging still asks for it: remove it. Staging rows an earlier session left behind are listed in the reply to the first `oracle_add` of a session (`staging_leftovers`).
5. **The order of search results changes** for a session that has named a topic (a tag such as `project:x` that it wrote or asked for). `HERMES_ORACLE_TOPIC_BOOST=0` gives the earlier order.
6. **A large result is cut to a budget.** A caller that read every row of a long listing now finds rows marked `"compact": true` past 20,000 characters. `HERMES_ORACLE_RESULT_CHARS=0` turns the budget off.
7. **A write of a very long row takes longer**: one more embedding in the database for each later window. `HERMES_ORACLE_EMBED_PARTS=1` embeds the first window only, as before.
8. **Hosts on an older version** of the plugin on the same table keep working. A row they rewrite loses its later windows until this version writes it again or `--mode parts` runs, and a row they delete is not kept.
9. **Restart long-lived processes** (the gateway, the desktop app) after the install: a process started before it keeps the earlier code.

## Measured and not measured

Measured on the release commit:

- Unit suite in an empty environment with a sandboxed home: 2684 passed, 33 skipped, 1963 subtests, with and without `HERMES_HOME` exported (Python 3.13.5, oracledb 26.1.0, pytest 9.2.0). 1.1.404: 2477 passed, 26 skipped.
- `ruff check .` and `black --check .` clean (106 files).
- Against a throwaway Oracle AI Database Free container, on a schema without the two new tables: `tests/verify_provider.py --strict` 14 of 14, and the opt-in live tests (`tests/test_provider_live.py`, `tests/test_smoke_db_tools.py`) 45 passed. Among them: a deleted row restored with the text, tags, dates and vector it had; a purged session restored by session and by who deleted it; a row deleted and restored by a session without scoping that keeps its user's scope; a write refused because the row was written since it was read; an append; a row of three windows found by a later window after its own vector was moved away, and found once; parts left unread after a rewrite that moved the row's stamp; `reembed_embeddings.py --mode parts` on a row without parts.
- Wheel and sdist build; the wheel installs into a clean environment and `tests/check_wheel.py` passes from an empty directory.
- `hermes plugins validate` of Hermes 1.0.7 ends "Validation passed".
- What a default session is sent: 11,544 characters of rules and tool schemas (1.1.2: 11,545; 1.1.404: 10,863).

Not measured:

- **How well a search by meaning ranks with the later windows.** The container's embedding model is a small stand-in that cannot tell two texts apart; the tests show that the nearest window decides and that the row comes back once, not that the right row comes first.
- **The production database.** The container has no vector index, and the statements of the search ran there only. With the approximate vector fetch the query is named twice in the statement; whether the database then embeds it twice was not measured.
- **How long a write of a very long row takes** on a production database. One window was measured earlier at about 185 ms on a 2 OCPU Autonomous Database, which puts a row of 16 windows near 3 seconds.
- **The topic ranking and the index of standing instructions on real sessions.** Both are tested against rows made for the tests.
- **macOS.** Those jobs run on the GitHub copy's workflow after the mirrored push.
