# Release Notes — v1.1.402

## Version 1.1.402 (2026-12-11) — upsert tag honesty, script/provider window parity, completed version sweep

One provider reply changes — the upsert's, and only on rows whose metadata is a document the tag transform cannot write into — the re-embed script and the provider now read the embedding window identically, and every version reference moves to 1.1.402. No schema change, no new setting.

### Shipped
- **`oracle_add` upsert names the metadata shape instead of claiming tags** (#140): the upsert's tag write is the same `JSON_TRANSFORM` transform `oracle_update` uses, which lands nothing in a document that is not an object and says nothing about it. The shape is now read back inside the statement's transaction and named in the reply (`tags not applied: the metadata of <id> is a JSON <shape>, ...`), mirroring the #138/#139 fix for `oracle_update`. The stored content is unaffected; only the claim about the tags changes. Reachable only from a document written directly to the table by something other than the provider.
- **Re-embed script window parity** (GitLab #4): `scripts/reembed_embeddings.py` reads `HERMES_ORACLE_EMBED_TEXT_CHARS` with the provider's invalid-value fallback and its 100–8000 clamp, so script and provider can never disagree about the embedding window.
- **Settings-table row for `HERMES_ORACLE_EMBED_TEXT_CHARS`**: the provider has read the variable since 1.1.401; the docs test requires a row for every setting the code reads.
- **Version sweep**: the 1.1.401 release moved `VERSION` alone. This release brings `__init__.py`, `plugin.yaml` (version and badge), `pyproject.toml`, both bundled skills, README and INSTALL badges and current-release lines, and the expectations in `tests/test_oracle.py` into line — the three consistency-test failures the 1.1.401 tree carried are fixed by this sweep.

### Upgrade notes
- Drop-in upgrade: no schema changes, no new settings.
- Hosts whose installed copy predates 1.1.401: reinstall to pick up `HERMES_ORACLE_EMBED_TEXT_CHARS` support (GitLab #3 — the code has honoured the variable since 1.1.401; an installed copy predating it does not read it).
- Existing vectors are not changed by this release. Rows stored under a narrower window keep their vectors until re-embedded; `scripts/reembed_embeddings.py` — now reading the same window as the provider — is the tool for that, and running it on live rows is an operator decision (GitLab #5 tracks the known affected rows).

### Not measured here
- No live-database operation was performed for this release. The suite ran in a clean container matching the CI image; corpus-wide window measurements remain open work (GH #144, GitLab #1).
