# Release notes -- hermes-oracle-memory 1.1.502

**Date:** 2026-12-24
**Type:** Feature release: a diagnostic report a host can hand over (GitLab #19), and updates through Hermes's own plugin updater (GitLab #20). No tool and no hook is added or changed, so a host that follows releases takes this one unattended. The memory table is not changed. One small table is created beside it.

## What shipped

- **`hermes oracle diag`** (and `scripts/diag.py` from any shell) writes one JSON report about a deployment: how the plugin is installed and what the install follows, every setting in force and where it comes from, what the database holds, what a running provider counts, and the plugin's log lines, counted. It is made to be sent: it holds no password, no connection string, no name of the database or its user, and no line of a log. `--public` also leaves out the host name and paths.
- **The report is made when the database cannot be reached.** That section then holds the error codes, and every other section is written.
- **The hosts of one database see each other.** `hermes oracle diag --fleet` prints one line a host and names the columns in which the hosts differ: version, embedding window, model, scope mode, what the install follows. Each host keeps its own line current by itself, once a day.
- **Installs follow a release feed.** `plugin.yaml` names the feed; Hermes's plugin updater moves an install made without `--ref` to the one commit the feed names. The feed is changed in a merge request of its own after a release is tagged, so a release reaches the hosts when that is merged.

[CHANGELOG.md](CHANGELOG.md) has each change. The README section "Sending a diagnostic report" and the INSTALL.md section "Following releases" say how each works.

## Upgrade notes

1. **A host that was installed with `--ref` stays on its commit.** It does not follow the feed until it is installed again without `--ref`: `hermes plugins remove oracle`, then `hermes plugins install xl3v3r/hermes-oracle-memory --yes-deps --enable`, then a restart of the gateway. `remove` empties `memory.provider` and `--enable` sets it again; `.env` is not touched. Hermes has no command that unpins, and `install --force` without `--ref` leaves a pinned install pinned. Once per host.
2. **A host that follows `master` today** (installed without `--ref`, on 1.1.501 or older) is moved to 1.1.502 by Hermes as before. From then on its update check says `manifest declares update_url ... but no url was saved at install`, and it takes no further update until `hermes plugins trust-update-url oracle` is run on it. Once per host.
3. **This release moves no host by itself.** The feed names 1.1.501 and no commit until the first roll-out is merged.
4. **A table appears beside the memory table:** `<table>_HOSTS`, one row a host, created when a host first stores its report. Under `HERMES_ORACLE_SCHEMA_POLICY=REQUIRE_EXISTING` it is not created: INSTALL.md has the statement, and until it is run the provider says once a day in the log that the table is missing. Nothing else depends on it.
5. **Each host writes its report by itself:** when a Hermes session starts a provider and the stored report is a day old, or was made by another version. It is `HERMES_ORACLE_CAPTURE`'s fourth kind, `host_report`, and it is on while the setting is unset. A profile that set a list (`turn,session`) gets none until it adds the name. To turn it off where the setting is unset, set `HERMES_ORACLE_CAPTURE=turn,session`.
6. **An update changes files; a running gateway keeps the code it loaded.** After an unattended update the new release runs from that host's next gateway restart. `hermes oracle diag --fleet` names the hosts that wait for one.
7. **A desktop app on another machine** keeps the copy of the Oracle Memory page it was given. This release does not change `desktop/plugin.js`, so no copy is out of date by it.
8. **Hosts on an older version** of the plugin on the same table run as before. They store no report and are not in the `--fleet` table.

## Measured and not measured

Measured on the branch:

- Unit suite in an empty environment with a sandboxed home: 2776 passed, 36 skipped, 2031 subtests, with and without `HERMES_HOME` exported and with the machine's uptime clock set to about 30 seconds (Python 3.13.5, oracledb 26.1.0). 1.1.501: 2684 passed, 33 skipped.
- `ruff check .` and `black --check .` clean (111 files); every file compiles on Python 3.11.
- Against a throwaway Oracle AI Database Free container: `tests/verify_provider.py --strict` 14 of 14, and the opt-in live tests 48 passed. Among them: the report against a real database; `--store` twice for one host leaves one row; `--fleet` names the column in which two hosts differ; a provider stores its host's report through its own pool and then finds it not due. By hand in the same container: the report on a schema that has none of the plugin's tables.
- A one-shot process that starts a provider with a platform, makes one call and exits: 8 of 8 runs ended with exit code 0 and the report stored. Before `shutdown()` waited for the report, such a command printed its answer and ended with a segmentation fault (seen once, in the live tests).
- **The report on a production table, read-only, one run:** 64,717 rows, database 23.26.4.1.0, `medium` service: 6.7 s for the whole report, 15 statements, none in error. The slowest: the count of long rows 2.5 s, the two embedding calls 1.8 s and 1.1 s, rows by role and kind 0.4 s. Each statement has a limit of 8 s.
- Wheel and sdist build; the wheel installs into a clean environment, carries `cli.py` and `scripts/diag.py`, and `tests/check_wheel.py` passes from an empty directory.
- `hermes plugins validate` of Hermes 1.1.0 ends "Validation passed", security scan "safe".
- **Hermes 1.1.0 in a scratch home, with the HTTPS fetch of the feed replaced by a local file and a local Git repository as the source, one run each:** an install without `--ref` records `pinned: false` and the feed address; the feed as this release ships it offers no update; a feed that names a later commit moves the install there unattended (12 s, tree clean, record at the new commit) and back when the feed moves back; a commit that adds a tool comes back "needs review" and nothing changes; a `min_hermes` above the host's Hermes is skipped with that reason; a local change in the plugin folder refuses the update; `hermes oracle diag` runs through Hermes's own CLI. The two upgrade paths of notes 1 and 2 were run there as well.
- **In one process that held a live provider while that update ran:** the session that was open went on working, and a provider started afterwards in the same process was still the earlier version. That is note 6.

Not measured:

- **The feed over HTTPS from the public copy.** It exists there only after this release is merged.
- **A real gateway through an update:** the process above was a script that did what a gateway's update pass does, not a gateway with chats open.
- **Windows.** The report was not run there; the live tests and every scratch run were on Linux.
- **Hermes older than 1.1.0:** whether it offers a memory provider's `cli.py`, whether it reads a feed, and what it makes of `update_url` in the manifest.
- **`hermes oracle diag` where `plugins.isolation` is `host`.** Hermes's code refuses a memory provider's commands there; `scripts/diag.py` is the way on such a host. Read, not run.
- **What `hermes plugins remove` does to the values the options page saved.**
- **The report on a table much larger than the one measured.** A statement that passes its limit is named in its place by its error code, and the rest of the report is written.
- **macOS.** Those jobs run on the GitHub copy's workflow after the mirrored push.
