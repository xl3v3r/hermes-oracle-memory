# Release Notes — v1.1.400

## Version 1.1.400 (2026-12-11) — GitLab CI/CD integration, mirror reconciliation, version consistency

Repository-integration release: the GitLab mirror gained a tracked CI pipeline, the two remotes were reconciled to identical trees, and every version reference moved to 1.1.400. No provider behaviour, settings or schema changed.

### Shipped
- **GitLab CI/CD pipeline, tracked in the repository** (`.gitlab-ci.yml`): pytest with JUnit XML reporting plus lint jobs, mirroring the GitHub Actions workflow. `PIP_CACHE_DIR` points outside the checkout (`/tmp/pip-cache`), so the sterile-tree scan no longer flags cached wheel metadata as site-specific shapes; this supersedes the pre-install cache clean-up hotfix, which could not hold because pip repopulates the cache afterwards.
- **`.cache/` excluded from the sterile-tree check** and gitignored.
- **Mirror reconciliation**: the GitLab master carried a migration-day chain that GitHub did not. The histories were merged; GitHub and GitLab masters now carry identical trees, and the fast-forward-only mirror sync reports IN_SYNC for this repository.
- **Version references completed**: `VERSION`, `__init__.py`, `plugin.yaml` (version and badge), `pyproject.toml`, both bundled skills (`oracle-import`, `oracle-skill-corpus`), README and INSTALL badges and current-release lines, and the expectations in `tests/test_oracle.py`.

### Upgrade notes
- Drop-in upgrade: no schema changes, no new settings, no behaviour changes. Install as usual (`hermes plugins install xl3v3r/hermes-oracle-memory --force --ref <merge commit> --yes-deps --enable`).
- The GitLab mirror project has merge gating enabled (`pipelines_must_succeed`): merge requests there wait for a green pipeline.

### Measured, and not measured
- The version-consistency suite, the sterile-tree scan and the pytest matrix run in CI on the merge commit.
- The database scripts were **not** re-run for this release: no file of the database layer changed between v1.1.305 and this tag. Nothing here claims a database gate.

*Previous release: [v1.1.305](RELEASE_NOTES_1.1.305.md)*