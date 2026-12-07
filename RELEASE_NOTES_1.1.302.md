# Release Notes — v1.1.302

## Version 1.1.302 (2026-12-07) — the reliability release: shared pool, bounded retry, no silent loss

### Summary

The eleven approved fix PRs (#44, #46, #49, #50, #52, #53, #54, #55, #56, #57,
#62), merged under owner approvals on 2026-12-06–07. There is no schema change.
[CHANGELOG.md](CHANGELOG.md) has the full list; this file carries the upgrade
notes.

### What changes on upgrade without any setting

| Area | 1.1.301 | 1.1.302 |
|---|---|---|
| Session pools in one process | one per provider instance, each holding its floor (min 2 idle) | one shared per process and configuration; measured at defaults: 5 providers go from 10 idle / 30 peak sessions to 2 idle / 6 peak |
| Pool sizing | hardcoded min 2, max 6, increment 1 | configurable (`HERMES_ORACLE_POOL_MIN` / `_MAX` / `_INCREMENT`); defaults preserve the old behaviour exactly |
| Skill-corpus write under a deadlock or pool-wait timeout | logged and lost | bounded jittered retry (at most 4 attempts, worst case 3.5 s of waiting); every drop counted in `health()` → `write_drops.lifecycle` |
| Background inserts under DPY-4005 bursts | single attempt; a failure could pass a log line and be lost | bounded 3-attempt retry ladder tuned for DPY-4005 bursts, with revive/reroute before giving up; every unavoidable drop counted (`write_drops` / `write_failures`) and reported by memory_id/session/kind, never content |
| Turn / session / skill-use capture rows | embedded, vector-indexed, never read back | written with a NULL embedding: one INSERT, no index entry, the model never consulted |
| `oracle_sync_skills` (toolset copy) | offered | offered on request only |
| Hybrid search default ranking | `weighted` | `rrf` (reciprocal-rank fusion); exact identifiers rank with the best semantic hits instead of below them |
| API-server memory scope | per-chat route | per-user when `HERMES_ORACLE_SCOPE_API_SESSION` is set; unset keeps today's behaviour |
| Skill-corpus row identity | bare host id | `<host>-<profile>` for named profiles; migration command included |
| Gated session whose oracle tools cannot register | digest asserted availability anyway | loud warning naming the situation, the fix and what not to do; also to `agent.log` |
| Test suite on a configured host | failed on ambient `HERMES_*` / `OCI_*` variables | isolated at import and around every test; passes identically to a clean CI runner |

### Settings introduced (all optional; defaults preserve 1.1.301 behaviour)

| Setting | Default | Meaning |
|---|---|---|
| `HERMES_ORACLE_SCOPE_API_SESSION` | unset | per-user scope for API-server sessions: a named preset (`owui`) or `re:<regex>` |
| `HERMES_ORACLE_POOL_MIN` | `2` | minimum sessions held per shared pool; `0` allowed (fully lazy floor) |
| `HERMES_ORACLE_POOL_MAX` | `6` | maximum sessions per shared pool (clamped 1–64) |
| `HERMES_ORACLE_POOL_INCREMENT` | `1` | sessions added per growth step (clamped 1–max) |

Invalid values fall back to the default or clamp, with a WARNING — the policy
of the rest of the `HERMES_ORACLE_POOL_*` family. When min > max, max wins.

### Upgrade notes

- **Restart long-lived agent processes after upgrading.** The shared pool
  collapses the idle footprint at the first `initialize()` of the new code;
  processes started before the install keep their per-provider pools until
  they restart. Verify after the restart that idle sessions per process are
  about the pool floor (2 at defaults), not providers × floor.
- **Named-profile hosts may want the corpus migration:**
  `scripts/sync_skills.py --relabel-profile NAME` (repeatable; dry run unless
  `--apply`). It relabels this host's skill-corpus rows to the new
  `<host>-<profile>` identity; built-in memory mirror rows keep the bare host
  id and are not touched.
- **Behaviour change to expect:** hybrid search now defaults to `rrf`. Set
  `HERMES_ORACLE_RANKING=weighted` to opt out for a deployment.
- Nothing else needs an operator action. No schema change, no reindex, no
  data migration beyond the optional profile relabel above.

### Not in this release

The remaining #29 items (explicit approximate search, the 1,200-character
embedding window, the two indexes) and the database validation of the #29
remainder (#61); the PGA limit raise (#45, deferred — service-managed on the
database service); the shared-pool eviction fault-injection test (#59,
queued); and the post-release rollout itself (#58).