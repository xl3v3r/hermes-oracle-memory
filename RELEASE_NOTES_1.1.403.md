# Release notes -- hermes-oracle-memory 1.1.403

**Date:** 2026-12-11
**Type:** Lint-hygiene release. No schema changes; no provider behaviour changes; drop-in upgrade.

## What shipped

- **Black formatting** (black 26.12.0): 98 files reformatted. Formatting only -- the test suite outcome is identical (2366 passed / 41 skipped, same skip reasons).
- **Ruff correctness baseline**: `[tool.ruff.lint] select = ["E9", "F"]` added to `pyproject.toml`. CI's `ruff check .` now enforces syntax + pyflakes and passes clean. The broader opinionated ruleset (~720 further findings) is deferred lint debt, documented in the CHANGELOG -- the provider's broad excepts are intentional resilience design and the test suite relies on side-effect import ordering.
- **Pyflakes cleanup**: all 35 F-violations fixed (17 side-effect imports noqa'd, 10 dead imports removed, 8 unused locals underscore-prefixed).
- **CI lint jobs green**: `lint:black` and `lint:ruff` (previously `allow_failure: true`, red since introduction) now pass alongside the already-green `test:pytest`.

## Upgrade notes

Drop-in. No configuration, schema, or behaviour changes. The version-reference sweep completes 1.1.402's pattern: `VERSION`, `__init__.py`, `plugin.yaml` (version + badge), `pyproject.toml`, both bundled skills, README/INSTALL badges and current-release lines, and the expectations in `tests/test_oracle.py`.

## Measured vs. unmeasured

- **Measured**: black --check clean (100 files); ruff check . passes (E9,F); pytest 2366 passed / 41 skipped / 1767 subtests, identical to the pre-lint-fix baseline (the 2358/49 seen in one container was missing-git, not a regression -- confirmed by baseline-vs-current diff under identical conditions).
- **Unmeasured**: live-database behaviour (no schema/behaviour change, so none expected); the deferred opinionated-ruleset debt (tracked, not adopted).
