# Release Notes — v1.1.306

## Version 1.1.306 (2026-12-11) — Embedding window configuration and documentation fixes

No schema changes; backward-compatible enhancements.

### Changed
- **Embedding window configurable** (#61, PR #143): `HERMES_ORACLE_EMBED_TEXT_CHARS` environment variable now controls the embedding text window (default 1,200 characters, range 100–8,000). Previously hardcoded at 1,200 in `__init__.py:1153`.
- **Documentation corrections**: Fixed false comments claiming 4,000 character window; updated README table formatting (double pipe to single); corrected version references across all files.
- Version bumped to 1.1.306 across all files (plugin.yaml, VERSION, pyproject.toml, README.md, INSTALL.md, skills/*.md)
- Test suite updated to expect version 1.1.306 in consistency tests

### Files changed
- `__init__.py`: Made `_EMBED_TEXT_CHARS` configurable via environment variable
- `README.md`: Corrected embedding window documentation and table formatting
- `CHANGELOG.md`: Added 1.1.306 entry
- All version references updated from 1.1.305 to 1.1.306

---

For previous releases, see [CHANGELOG.md](CHANGELOG.md).
