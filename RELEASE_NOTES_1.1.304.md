# Release Notes — v1.1.304

## Version 1.1.304 (2026-12-09) — a served session is served again

### Summary

The two approved fix PRs (#122, #123), merged 2026-12-09 under owner merge
approvals. This is a patch release with one behaviour change and the tests that
hold it. There is no schema change: `TABLE_DDL` is byte-identical to 1.1.303's
and no statement of the bootstrap alters a column. [CHANGELOG.md](CHANGELOG.md)
has the full list.

### What changes on upgrade without any setting

| Area | 1.1.303 | 1.1.304 |
|---|---|---|
| A session refused for its scope, then served after the missing setting or key is supplied without restarting Hermes | stayed recorded as refused: a tool call naming it got the refusal, and its next turn failed its provider closed | served: the record ends when the session is served, its `oracle_*` tools answer from its own provider, and its provider stays up |
| A session refused for its scope while it was kept as served, or kept as the parent of an announced sub-agent | the served and parent records survived the refusal | both records are cleared in the same acquisition of the lock as the refusal, so a refused session is not still kept as served |

The direction of both changes is the same: a refusal is a statement about a
session at a moment, and it stops applying when the session is served. A
session that never successfully re-initializes stays refused on every path, and
a child announced under a refused parent stays refused — the enforcement that
matters is untouched.

### Upgrade notes

None. No new setting, no schema change, no action for an operator. The change
takes effect for a process the next time it initializes a provider; no restart
is needed for the plugin to behave as documented here, though a long-running
process picks it up only when it next loads the plugin.

### Validation

The branch suite is green on CI (7 of 7 jobs, including the Oracle AI Database
Free smoke job). The fix carries its own tests: a session served after its
scope refusal keeps its provider answering, a scope refusal takes the session
off the record of served sessions, a refusal stays in the scope registry on the
switch and learned-live paths, and the flood line names the bound it reached
rather than only the scope.
