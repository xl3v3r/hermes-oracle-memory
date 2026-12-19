# Release notes -- hermes-oracle-memory 1.1.404

**Date:** 2026-12-19
**Type:** Feature and fix release. No schema changes. A host that keeps its `.env` runs as before.

## What shipped

- **Options page.** The plugin's settings are on a page of Hermes (**Settings > Plugins > oracle**, and `hermes plugins config oracle`): 35 fields, of which the 4 credentials are saved to the profile's `.env` and the other 31 to `config.yaml`. An environment variable wins over the page.
- **Memory view.** **Oracle Memory**, a page of the Hermes desktop app and web app that draws the newest memories, the shared skills and their tags as a constellation, with three read-only routes behind it. Shared memory only; it writes nothing.
- **A tag may have 128 characters** (was 64), the limit of a `memory_id`. A write tagged `session:<id>` with the id of a desktop session (78 characters) is no longer refused.
- **`hermes plugins validate` passes**: the manifest declares the plugin's eight tools.
- **The embedding scripts** (`reembed_embeddings.py`, `audit_embeddings.py`) read the table, the model and the window after `--env-file` is loaded, and the audit recomputes over the provider's window instead of a fixed 4,000 characters.
- **GitLab pipeline**: the checks of the GitHub workflow (unit suite on two Python versions, version check, package build, database smoke test, pinned linters), except the macOS jobs.

[CHANGELOG.md](CHANGELOG.md) has each change with its issue.

## Upgrade notes

1. **The credentials leave the shell of agent commands.** The manifest now declares `OCI_DB_USER`, `OCI_DB_PASSWORD`, `OCI_DB_DSN` and `OCI_WALLET_PASSWORD` as secrets of the plugin, and from Hermes 1.0.7 a plugin's declared secrets are removed from the environment of the commands an agent runs. The provider is not affected. A command an agent runs that needs them takes them from a file (the plugin's scripts: `--env-file <profile>/.env`), or the names go under `terminal.env_passthrough` in `config.yaml`.
2. **Three kinds of setting need a restart to change.** The embedding window and the recall wait are read when a Hermes process loads the plugin, and the five pool settings when a process opens its pool. A change of one of them on the page takes effect at the next start of that process.
3. **Tags of one row together: at most 4,000 bytes as JSON.** In ASCII, the most an earlier version accepted (32 tags of 64 characters) is about 2,200 bytes and fits. A write past the bound is refused and names the size; rows already stored are not changed.
4. **Restart long-lived processes** (the gateway, the desktop app) after the install: a process started before it keeps the earlier code.

Nothing has to be set. No setting changed its default.

## Measured and not measured

Measured on the release commit:

- Unit suite in an empty environment with a sandboxed home: 2477 passed, 26 skipped, 1945 subtests, with and without `HERMES_HOME` exported (Python 3.13.5, oracledb 26.1.0, pytest 9.2.0). 1.1.403: 2385 passed, 27 skipped.
- `ruff check .` and `black --check .` clean (105 files).
- Against a throwaway Oracle AI Database Free container: `tests/verify_provider.py --strict` 14 of 14, and the opt-in live tests (`tests/test_provider_live.py`, `tests/test_smoke_db_tools.py`) 38 passed.
- Wheel and sdist build; the wheel installs into a clean environment, `tests/check_wheel.py` passes from an empty directory, and the wheel carries the page and the three files of its backend.
- `hermes plugins validate` of Hermes 1.0.7 ends "Validation passed". It still warns about five imports of Hermes internals (one in `__init__.py`, four in `scripts/doctor.py`); the published plugin API has no entry for what they ask (GitLab #14).

Measured on the branch of each change, before the merge:

- **Tags**, against the container: a write with a 78-character session tag is stored, found by that tag and read back with it; a tag of 128 characters is stored and found, one of 129 refused; 30 tags of 128 characters (3,931 bytes as JSON) are stored and all returned by a search; 32 such tags are refused by `oracle_add` and by `oracle_update`.
- **Options page**, with the code of Hermes 1.0.7 in a sandbox home: its field builder renders the 35 fields, its writer saves values and refuses a secret, a value outside a list, a wrong type and an undeclared key, and the plugin reads the saved values. The provider's window and the window the audit recomputes over were the same in each of four cases: 3000 from the profile's `.env`, 3000 from the page alone, 2000 from a variable over a page that says 3000, and 1200 with nothing set.
- **Memory view**: the backend through Hermes 1.0.7's own discovery and mounting, in a sandbox home against the container, with rows written through the provider; the page in a browser with a stand-in for the plugin SDK and a payload from the backend's own graph builder, at 11 viewport sizes from 360 to 1920 px.

Not measured:

- **The production database.** The container has no vector index and a small stand-in for the embedding model.
- **The options page and the memory view inside a running Hermes desktop app.** Both need the release installed on a host.
- **The memory view with real rows**: how the clusters and the lines between related rows look on real memory.
- **macOS.** Those jobs run on the GitHub copy's workflow after the mirrored push.
