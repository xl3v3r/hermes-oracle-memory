# Hermes Agent Oracle 26ai Memory Provider — Installation Guide

![Version](https://img.shields.io/badge/version-1.1.501-blue.svg)
![License](https://img.shields.io/badge/license-BUSL--1.1-orange.svg)

This guide provides complete instructions for installing, configuring, and verifying the `hermes-oracle-memory` plugin (v1.1.501) for [Hermes Agent](https://github.com/nousresearch/hermes-agent), leveraging Oracle Autonomous AI Database (ADB) 26ai.

---

## Architectural Highlights

### Token & API Cost Reduction

`hermes-oracle-memory` is engineered to minimize external API dependencies and drastically curtail LLM token expenditures:

- **Zero External Embedding Costs via In-Database ONNX Inference**:
  - Uses `VECTOR_EMBEDDING` natively inside Oracle Database 26ai with `BGE_BASE_EN_V1_5` (`BAAI/bge-base-en-v1.5`).
  - Embedding computation is executed entirely within the database engine kernel via ONNX runtime, eliminating recurring token costs and external latency from paid third-party embedding APIs.
- **Accurate Hybrid Retrieval (Oracle Text + Vector)**:
  - Fuses dense vector similarity (`VECTOR_DISTANCE`) with exact lexical full-text scoring (`CONTAINS` / `SCORE`) in a single round-trip.
  - Filters and ranks only top-relevance facts, preventing prompt window bloat and eliminating the token cost of dumping noisy, oversized context blocks into the LLM.

### Native Oracle Cloud (OCI) Architecture Integration

The provider delivers enterprise-grade integration across Oracle Cloud Infrastructure:

- **Direct OCI Autonomous AI Database 26ai Vector Capabilities**:
  - Native 768-dimensional `VECTOR(768, FLOAT32)` storage, in-database chunking via `DBMS_VECTOR.UTL_TO_CHUNKS`, and an in-memory HNSW vector index (`ORGANIZATION INMEMORY NEIGHBOR GRAPH`).
- **No embedding service outside the database**:
  - There is no fallback provider. While the in-database model is unavailable, a row is stored without an embedding and handed to a background backfill; text search and `oracle_get` keep working. A row the backfill cannot finish keeps its NULL embedding and is re-queued by the next start of the host its metadata names — the host that wrote it, and one start takes the newest 500 such rows of that host. A row that names no host (written by a release before this one, or by a tool that writes the table itself) is re-queued by no start and is filled by `scripts/reembed_embeddings.py --mode nulls`.

---

## Prerequisites

Before starting, ensure you have:

1. **Python**: Version 3.10 or higher.
2. **Oracle Autonomous AI Database 26ai**:
   - Provisioned ADB-S or ADB-D instance on Oracle Cloud Infrastructure (OCI).
   - Database user account with privileges to create tables, indexes, and mining models (ADB's default is `ADMIN`).
3. **Database Credentials & Connectivity**:
   - Database connection string (DSN / TNS descriptor).
   - If using mTLS: Downloaded client credentials wallet (`Wallet_*.zip`) extracted to a local directory (e.g. `~/.oci/wallet`).
4. **Hermes Agent**: Installed and configured (`hermes` CLI available in your path).

---

## Step 1: Install the Provider Plugin

Install it with the Hermes plugin manager:

```bash
hermes plugins install xl3v3r/hermes-oracle-memory --yes-deps --enable
```

- `--yes-deps` accepts the plugin's Python dependency, `oracledb`. Without it the command asks, and a non-interactive run is refused.
- `--enable` enables the plugin. Without it the command asks; `hermes plugins enable oracle` does the same later.

Hermes installs `oracledb` into the environment it loads the plugin from, under `$HERMES_HOME`. That is the only supported way to provide it. A `pip install oracledb` in a shell installs into whichever Python is first on `PATH` (on macOS usually the system or Homebrew one), which the Hermes process does not import from. The symptom is the provider reporting:

```text
oracledb is not importable in this Hermes process; run `hermes plugins enable oracle` and restart Hermes
```

### From a clone

If you cloned or copied the repository into the plugins directory yourself, enable it through Hermes so that the dependency is provisioned:

```bash
git clone https://github.com/xl3v3r/hermes-oracle-memory.git "${HERMES_HOME:-$HOME/.hermes}/plugins/oracle"
hermes plugins enable oracle
```

---

## Step 2: Select the Provider and Restart

```bash
hermes memory setup                        # pick "oracle" from the list
# or, without the prompt:
hermes config set memory.provider oracle
```

Restart Hermes after installing, enabling or selecting the provider, and restart the gateway if it runs as a service. A running process keeps the environment it started with, so it does not see a dependency that was installed afterwards.

`$HERMES_HOME` is `~/.hermes` unless you use a profile or a service install, which have their own home. Every path below that names `$HERMES_HOME` means the home of the profile the provider runs in.

---

## Step 3: Setup In-Database ONNX Model (BGE_BASE_EN_V1_5)

To achieve **zero external embedding API costs**, configure in-database ONNX inference directly on Oracle ADB 26ai:

1. Install the prerequisite of the setup script. The ONNX pipeline (tokenizer, model, pooling and normalisation in one graph) is built by [onnx2oracle](https://github.com/jasperan/onnx2oracle), a separate project by jasperan. It is not part of this plugin and is needed only for this step:
   ```bash
   python -m pip install onnx2oracle
   ```
   It brings `onnx`, `onnxruntime`, `onnxruntime-extensions` and `transformers`, so install it in the environment you run the script from, not necessarily the Hermes one. Without it the script stops and says what to install.

2. Export and load `BAAI/bge-base-en-v1.5` into your database:
   ```bash
   python3 scripts/setup_onnx_model.py
   ```
   The helper scripts read `OCI_DB_*` / `OCI_WALLET_*` from the environment. To use the settings from your Hermes env file (Step 4), pass it explicitly: `python3 scripts/setup_onnx_model.py --env-file <path to the env file>`.

   This exports the model with dynamic token slicing (bounded to 512 tokens to avoid `ORA-54401`), stages it via `DATA_PUMP_DIR`, and registers it with `DBMS_VECTOR.LOAD_ONNX_MODEL`. The first run downloads the model from Hugging Face.

3. Specify the ONNX model name in your environment:
   ```bash
   echo 'HERMES_ORACLE_ONNX_MODEL=BGE_BASE_EN_V1_5' >> "${HERMES_HOME:-$HOME/.hermes}/.env"
   ```

---

## Step 4: Configure Environment & Credentials (`$HERMES_HOME/.env`)

Put the database connection and the wallet path in `$HERMES_HOME/.env` (by default `~/.hermes/.env`):

```bash
# =============================================================================
# Oracle ADB 26ai Database Connection (Required)
# =============================================================================
OCI_DB_USER="<your-db-user>"
OCI_DB_PASSWORD="<your-db-password>"
OCI_DB_DSN="(DESCRIPTION=(RETRY_COUNT=20)(RETRY_DELAY=3)(ADDRESS=(PROTOCOL=tcps)(PORT=1522)(HOST=adb.<your-region>.oraclecloud.com))(CONNECT_DATA=(SERVICE_NAME=<service-name>))(SECURITY=(SSL_SERVER_DN_MATCH=yes)))"

# =============================================================================
# mTLS Wallet Configuration (Required for mTLS connections)
# =============================================================================
OCI_WALLET_LOCATION=~/.oci/wallet
OCI_WALLET_PASSWORD="YourWalletPassword"

# =============================================================================
# In-Database ONNX Model
# =============================================================================
HERMES_ORACLE_ONNX_MODEL=BGE_BASE_EN_V1_5

# =============================================================================
# Timeouts (optional — defaults shown)
# =============================================================================
# HERMES_ORACLE_SEARCH_TIMEOUT_MS=30000      # recall query clamp (ms)
# HERMES_ORACLE_POOL_WAIT_TIMEOUT_MS=20000   # max wait for a pooled connection (ms)
# HERMES_ORACLE_POOL_IDLE_TIMEOUT=300        # idle session lifetime (s)
# HERMES_ORACLE_PREFETCH_WAIT=3              # per-turn recall wait (s, 0.1-7)
# HERMES_ORACLE_INGEST_TIMEOUT=600           # bulk ingest / write budget (s)

# =============================================================================
# Per-user memory scope (optional — off by default; see "Per-user scope" in the README)
# =============================================================================
# HERMES_ORACLE_SCOPE_MODE=required          # off | auto | required
# HERMES_ORACLE_SCOPE_API_SESSION=owui       # API-server sessions: owui (Open WebUI) or re:<pattern>
# HERMES_ORACLE_SCOPE_SERVICE=<name>         # local sessions share the scope s:<name>; set it for one service's process only (README)

# =============================================================================
# Platforms without memory (optional — see "Platforms without memory" in the README)
# =============================================================================
# HERMES_ORACLE_NO_MEMORY_PLATFORMS=webhook,msgraph_webhook   # the default; the value replaces it; none = no platform

# =============================================================================
# Vector search (optional — off by default; see "Environment Variables" in the README)
# =============================================================================
# HERMES_ORACLE_APPROX_VECTOR_SEARCH=1            # approximate vector fetch (FETCH APPROX FIRST) so the HNSW vector index can be used; an approximate fetch can return fewer or other rows than the exact scan, most likely under narrow filters, and its recall has not been measured
```

With `HERMES_ORACLE_SCOPE_MODE=required`, a chat that comes in through the Hermes API server (Open WebUI and the like) has no memory until `HERMES_ORACLE_SCOPE_API_SESSION` is set: the provider refuses the session and names the setting in the log, in the session's system prompt and in every memory tool error. With `auto`, such a chat gets a scope of its own and the provider logs one WARNING per process. In both modes an API-server session that reaches the provider without a session key gets no memory.

> Upgrading from 1.1.1.2 or older: if your `.env` pins `HERMES_ORACLE_SEARCH_TIMEOUT_MS=13000`, that value now actually takes effect. Remove it (or set `30000`) to use the new default.

### The options page instead of `.env`

Every setting of this step can also be set in Hermes itself: **Settings → Plugins → oracle** in the desktop app and the dashboard, or `hermes plugins config oracle` in a terminal. The page saves the settings to `plugins.entries.oracle.settings` in `config.yaml` and the four credentials to `.env`. A variable that is set in `.env` or in the environment of the service wins over the page, so a host that keeps its `.env` as it is runs as before. The README has the fields, the reading order and what the page changes for the agent's shell: [Options page](README.md#options-page).

---

## Step 5: Verification & Testing

Verify that the database connection, table initialization, and embedding pipelines operate properly.

### 1. Run Provider Verification Script

```bash
export OCI_DB_USER=... OCI_DB_PASSWORD=... OCI_DB_DSN=...
python3 tests/verify_provider.py
```

The script reads the `OCI_*` settings from the environment. To take them from a file instead, add `--env-file <path>` (for example `--env-file "$HERMES_HOME/.env"`); it reads no file on its own.

It starts the provider and checks that:
- the provider connects and the memory table is usable (an empty schema is bootstrapped first);
- the in-database ONNX model returns a 768-dimension vector;
- a memory can be stored, read back, found by vector, hybrid and text search, updated and deleted.

Every row the run writes carries a session id unique to that run (`verify-<random>`), and the run deletes them all before it exits, also when a check fails. It asserts nothing about rows that were already in the table, so it gives the same result on an empty database and on one in use.

| Option | Effect |
|---|---|
| `--env-file <path>` | Read `KEY=VALUE` settings from a file. Values already in the environment win. |
| `--table <name>` | Use another table for this run, for example a scratch table. |
| `--text-wait <seconds>` | How long to wait for a new row to appear in text search (default 30). |
| `--strict` | Fail if the row is not in text search within that time (otherwise a warning). |

Exit status: `0` every check passed, `1` a check failed, `2` the script could not run (settings missing).

> **Rows left by the script of 1.1.1.5 and older.** That version stored three rows per run under the session id `test-verification-session` and never removed them. They are ordinary facts, so they can be recalled. To remove them, call `oracle_delete(session_id="test-verification-session")` from a Hermes session. If it reports more than 200 rows, repeat the call with the `max_rows` value it names.

The same check runs under pytest when you opt in. Without `HERMES_ORACLE_LIVE_TESTS=1` it is skipped, whatever credentials are in the environment:

```bash
HERMES_ORACLE_LIVE_TESTS=1 python -m pytest -q tests/test_provider_live.py
```

#### Against a local Oracle AI Database Free container

`tests/smoke_db/` holds what the CI job uses to run the script against an empty database: a tiny embedding model (about 11 KB, 768 dimensions, for testing only) and a script that creates an empty schema user and loads the model.

```bash
python -m pip install oracledb onnx
docker run -d --name oracle-free -p 127.0.0.1:1521:1521 -e ORACLE_PWD=<admin password> \
  container-registry.oracle.com/database/free:23.26.4.0-lite

export OCI_DB_DSN=127.0.0.1:1521/FREEPDB1 OCI_DB_USER=HERMES_SMOKE_USER OCI_DB_PASSWORD=<user password>
export HERMES_ORACLE_ONNX_MODEL=HERMES_SMOKE_EMBED
SMOKE_DB_ADMIN_PASSWORD=<admin password> python tests/smoke_db/prepare_database.py
python tests/verify_provider.py
```

`prepare_database.py` refuses a database that is not on the local machine and never drops a user or a table. The schema user it creates has `CREATE SESSION`, `CREATE TABLE`, `CREATE MINING MODEL` (to load the model) and a quota on its tablespace. The smoke test passes with these privileges alone.

### 2. Run Test Suite

The unit tests need no database. Run them with `HOME` pointed at a scratch directory and `HERMES_HOME` unset, so nothing can reach your real `~/.hermes`:

```bash
env -u HERMES_HOME HOME="$(mktemp -d)" python -m pytest -q
```

The suite also drops an inherited `HERMES_HOME` when it starts (the Hermes Desktop shell exports one), so a run without `env -u HERMES_HOME` no longer fails.

> **Warning:** do not run the test suite of v1.1.1.2 or older on a host with an installed plugin. Its drift test copied the checkout over `~/.hermes/plugins/oracle` and every profile copy. From v1.1.1.3 the drift check is read-only and opt-in: `HERMES_ORACLE_DRIFT_DIR=~/.hermes/plugins/oracle python -m pytest -q -k zero_drift`.

### 3. Check the Deployment with the Doctor

`scripts/doctor.py` checks in one run what a session depends on: the driver, the settings, a `SELECT 1` against the database, `memory.provider`, both built-in memory switches, the optional rules in force, the platforms without memory and, per platform, whether the `oracle_*` tools reach a session. Run it with the interpreter Hermes itself runs on, from the plugin's directory (`$HERMES_HOME/plugins/oracle`):

```bash
<directory>/bin/python scripts/doctor.py --env-file <path to the env file>
```

- `<directory>` is the environment Hermes is installed in. `hermes doctor` names it under "Python Environment": `Runtime venv staged (<directory>)`. Where that line reads `Virtual environment active` instead, Hermes runs in a virtual environment that was made by hand: use its `python`.
- `<path to the env file>` is `$HERMES_HOME/.env` (by default `~/.hermes/.env`). The script reads no file on its own.
- For a profile or a service install, set `HERMES_HOME` to its home for the run.

`probe: SELECT 1 ok` shows that Oracle answered. The last line is the verdict:

| Last line | Exit | Meaning |
|---|---|---|
| `doctor: OK` | 0 | everything was checked and is fine |
| `doctor: ATTENTION: no oracle_* tool reaches <platforms>; …` | 0 | as OK, but those platforms have no tools (see "Tools and the memory toolset" below) |
| `doctor: FAILED: <n> problems, …` | 1 | a problem was found; each is a `PROBLEM:` line on stderr |
| `doctor: INCOMPLETE: not checked: …` | 3 | what was checked is fine, and the checks named were not made |

With `python3`, or any interpreter that cannot import Hermes, the script still checks the driver, the settings, the connection and the optional rules, but it cannot read the Hermes configuration. It then says how to run it so that it can and ends with `doctor: INCOMPLETE` (or `doctor: FAILED`), never with `doctor: OK`. `hermes memory status` is no substitute: it opens no connection and does not look at the plugin's toolset. The README section "Checking a deployment: `scripts/doctor.py`" explains every line.

### 4. Write and Read One Row from a Shell

`scripts/memory_cli.py` is the supported way to add, search, read and delete a row outside Hermes. It runs the handlers the `oracle_*` tools use, so this round trip shows that the provider stores and finds a row in Oracle:

```bash
python3 scripts/memory_cli.py --env-file <path to the env file> add "The deploy window is Tuesday" --memory-id check:install --tags check
python3 scripts/memory_cli.py --env-file <path to the env file> get --memory-id check:install
python3 scripts/memory_cli.py --env-file <path to the env file> search "deploy window"
python3 scripts/memory_cli.py --env-file <path to the env file> get --memory-id check:install --delete
```

Each command prints the tool's JSON reply. Exit `0` on success, `1` when the reply is a tool error, `2` on bad usage. It needs a Python that has `oracledb`; the interpreter of step 3 has it. `--env-file` comes before the command.

### 5. Check Hermes Agent Status

Check Hermes gateway and daemon services:

```bash
hermes gateway status
hermes dashboard --status
```

Test a session interactively:

```bash
hermes chat -q "Remember that my preferred deployment target is Oracle Cloud OCI."
hermes chat -q "Where is my preferred deployment target?"
```

A correct answer does not show which store answered: the built-in memory can answer the same question. Look for the fact in Oracle; an empty result means it was not stored there:

```bash
python3 scripts/memory_cli.py --env-file <path to the env file> search "preferred deployment target"
```

### 6. Export a Diagnostic Report

```bash
hermes oracle diag                                             # inside Hermes
python3 scripts/diag.py --env-file "$HERMES_HOME/.env"         # from any shell
```

Either writes one JSON file under `$HERMES_HOME/oracle-diag/` and prints a summary: the installed version and what it follows, the settings in force, whether the database, the model and the tables are there, and what the log counts. It holds no password, no connection string and no line of a log, so it can be sent as it is; `--public` also leaves out the host name and paths. `hermes oracle diag --fleet` compares the hosts of one database. The README section "Sending a diagnostic report" describes every part.

---

## Step 6: Upgrades & Embedding Maintenance

### Following releases

Hermes updates plugins by itself. A gateway checks when it starts and then once a day, and applies what it finds; `hermes plugins auto-update` shows the switch and `hermes plugins auto-update off` turns it off (`plugins.auto_apply`, and `plugins.auto_update_check_hours` for the interval). `hermes plugins check-updates` and `hermes plugins update oracle` do the same by hand. What an install of this plugin follows is decided when it is installed:

| Installed with | Hermes records | The install follows |
|---|---|---|
| `hermes plugins install xl3v3r/hermes-oracle-memory` (Step 1) | `pinned: false` and the `update_url` of `plugin.yaml` | the release feed: the one commit that `release-feed.yml` on the public copy's `master` names |
| the same with `--ref <commit>` | `pinned: true` | nothing. It stays on that commit until it is installed again |
| a clone or a copy made by hand | nothing | nothing |

`hermes oracle diag` says which of the three a host is (`updates: follows ...`).

- **The feed is the roll-out.** `release-feed.yml` names one release and its commit. It is changed in a merge request of its own, after the release is tagged. A release therefore reaches the hosts when that merge request is merged, not when the release is made: it can run on one host first. A host is moved to exactly the commit the feed names, forward or back. Until the first roll-out the feed names 1.1.501 and no commit, which moves no host.
- **Holding a host on one commit.** Install with `--ref <commit>`. Hermes skips it at every check (`pinned @ <commit>`).
- **Moving a pinned host to the feed.** Hermes has no command that unpins, and `install --force` without `--ref` over a pinned install leaves it pinned. `hermes plugins remove oracle` followed by the command of Step 1 does it. `remove` also empties `memory.provider`; `--enable` sets it again. `.env` is not touched. Restart the gateway afterwards. Between the two commands new sessions on that host run without this plugin.
- **A host has to be on 1.1.502 or later before it can follow.** An older release names no feed, so an install of it records none.
- **What no unattended update accepts.** A release that adds a tool, a hook, a Python requirement or a host capability; a release whose `min_hermes` is above the host's Hermes; and a plugin folder with local changes. Such a host changes nothing, shows the update as one that needs a review, and waits for `hermes plugins update oracle` at a terminal. The release notes say at their top when a release is of that kind.
- **A running gateway keeps the code it has loaded.** An update changes the files of the plugin. A process that had loaded the provider before goes on running that code, for sessions that start later too, until it is restarted. `hermes oracle diag --fleet` names the hosts whose files are newer than the code they run.
- **If a later release names another feed address,** Hermes refuses every update of the install until `hermes plugins trust-update-url oracle` is run on that host. The release notes say so when it happens.
- **A step in the database is never taken by an update.** A release that needs one names it in its notes and runs correctly on a host that was updated before the step was taken.
- **What an update does not reach:** the copy of the plugin's page on a machine that runs the desktop app against another host (README, "Memory view").

> **Upgrade note — webhook sessions get no memory.** Hermes treats what a webhook delivers as untrusted third-party content and gives that platform no `memory` toolset. The plugin now follows that: a session of the platforms `webhook` and `msgraph_webhook` (Microsoft Graph change notifications), and any agent such a session starts, gets no recall, no capture of its turns and no `oracle_*` tool that works. Before this change such a session was served like any other. An install that relies on memory in these sessions has to switch it back on in the profile's `.env` and restart Hermes:
>
> ```bash
> HERMES_ORACLE_NO_MEMORY_PLATFORMS=none      # every platform gets memory, as before
> HERMES_ORACLE_NO_MEMORY_PLATFORMS=webhook   # or: only Microsoft Graph notification sessions get it back
> ```
>
> What it gives up by doing so is what the rule is for: sessions that work on third-party content then read and write the same memory as every other session. The doctor (Step 5) prints the list in force. The README section "Platforms without memory" has the value syntax and what such a session is told.

> **Upgrade note — cron runs the schedule did not start.** A cron run now keeps its memory only when the scheduler's tick started it. A run started any other way — a webhook route with `cron_job`, `hermes cron run`, the API server's run endpoint — gets no recall, no capture and no working `oracle_*` tool, and the agents it starts get no memory either. Before this change those runs were served like a scheduled run. An install that relies on memory in them sets this in the profile's `.env` and restarts Hermes:
>
> ```bash
> HERMES_ORACLE_CRON_UNSCHEDULED_MEMORY=1      # unscheduled cron runs keep memory, as before
> ```
>
> What it gives up by doing so is what the rule is for: a run started by a delivery writes and reads the same memory as a scheduled one. The README section "Cron runs" has the four cases and what such a run is told. A profile whose cron jobs are fired through another scheduler provider (Hermes ships `chronos`) has every cron run refused by this rule, because such a provider records its own name as the run's `source`; the setting above gives it its memory back. When the named provider does not load, Hermes falls back to its built-in scheduler, and the rule applies as on any other install.

`scripts/reembed_embeddings.py` checks and repairs the embeddings in the memory table. It uses the in-database model only; no text leaves the database.

```bash
python3 scripts/reembed_embeddings.py --mode verify     # read-only: how many rows match the model
python3 scripts/reembed_embeddings.py --mode nulls      # embed rows that have no embedding or no model stamp
python3 scripts/reembed_embeddings.py --mode stale      # recompute and rewrite only rows whose vector differs
python3 scripts/reembed_embeddings.py --mode reembed    # rewrite every row (after changing the model)
python3 scripts/reembed_embeddings.py --mode parts      # embed the later windows of long rows (add --dry-run to count only)
```

(Export the `OCI_*` settings first, or add `--env-file <path to the env file>`; no script reads the Hermes env file on its own.)

- The provider embeds rows as it writes them and backfills the rare row it had to store without an embedding, and a row that backfill never finished is re-queued by the next start of the host whose id the row carries, which takes the newest 500 such rows of that host. `--mode nulls` is therefore for the rows no start can claim: rows written by a release before this one, rows written by a tool that writes the table itself instead of going through the provider, and the rows past that bound.
- The turn, session and skill-use rows the provider writes without a tool call (`HERMES_ORACLE_CAPTURE`) have no embedding on purpose, since no search reads them. `--mode nulls` and `--mode reembed` leave them as they are, and the audit counts them apart.
- `--mode parts` is for the rows that were stored before 1.1.501, and for rows an older plugin on another host rewrote: a row longer than one embedding window is embedded in several, and the provider does that for every row it writes itself (README, "Long rows"). Run it once after the upgrade. It creates `<table>_PARTS` when it is missing and the schema policy allows, and it runs on one session. Run it again after `--mode stale`, `--mode reembed` or `--mode nulls` has rewritten vectors: a rewritten row has a new stamp, and the later windows of a long row count only under the row's stamp.
- `--workers` sets the number of database sessions (default 3). `--mode nulls` and `--mode parts` always run on one.
- `--checkpoint <file> --resume` makes a long run resumable.
- `scripts/audit_embeddings.py` is a quick read-only check for cron: one line when everything is on the expected model.

> **Removed in 1.1.2:** `scripts/backfill_embeddings.py`. It required an `OPENROUTER_API_KEY` and sent row text to an external embedding API when the in-database model failed. Use `--mode nulls` above instead.

---

## Tools and the memory toolset

Hermes surfaces a memory provider's tools only while the `memory` toolset is
enabled for the platform. An `oracle_only` deployment disables `memory` on
purpose, to drop the built-in `MEMORY.md` tool — and before v1.1.301 that also
removed every `oracle_*` tool and the memory rules (#38). Since v1.1.301 the
eight `oracle_*` tools are also registered under the plugin's own `oracle`
toolset, which resolves separately and is on by default, so they stay available
either way.

- **Why the tools vanish**: `hermes tools disable memory` removes the
  provider-tool surface and the rules block. The `oracle` toolset copy survives.
- **The `memory` relationship**: `hermes tools enable memory` restores the
  built-in path; with it on, the `oracle` toolset copy is redundant but harmless.
- **Default-on**: the `oracle` toolset is on for a platform until it is
  switched off there.
- **`hermes tools` does not know it**: `hermes tools list` has no `oracle` row,
  and `hermes tools enable oracle` and `hermes tools disable oracle` print
  `Unknown toolset 'oracle'` (run on Hermes 0.21.6 and 0.23.6): that command
  does not load a memory-provider plugin. The toolset is switched in
  `config.yaml` instead.
- **To switch it off**: list `oracle` in `agent.disabled_toolsets`, for example
  with `hermes config set agent.disabled_toolsets '["oracle"]'` where that list
  is otherwise empty. It applies to every platform.
- **To get the tools back** for a session that has none: where the toolset is
  switched off, take `oracle` out of `agent.disabled_toolsets` in the Hermes config.yaml and, where the list `platform_toolsets.<platform>` exists, add `oracle` to it, then start a new session.
  Where it did not register, run `hermes tools enable memory --platform <platform>`, then start a new session.
  This is the operator's decision: the texts a session receives say who can
  make the change, and that the agent does not make it on its own.
  The README section "If the `oracle_*` tools are missing" has the details.
- **Never silent**: if the rules block is withheld and the `oracle_*` tools
  cannot reach the session anyway — the `oracle` toolset is off too, or this
  Hermes build exposes no `PluginContext.register_tool` — the first-turn rules
  digest carries an explicit warning instead: it names the situation, says who
  can bring the tools back and how, and tells the agent not to fall back to a
  side-process import or to `MEMORY.md`. A warning with the plain instruction
  goes to `agent.log`, and a partial registry failure is logged at load time
  naming the tools affected. From the second turn on, recall carries the same
  state in its skills heading.

Under `HERMES_ORACLE_OPTIONAL_RULES=oracle_only` the plugin also enforces the
policy directly: a `pre_tool_call` hook refuses the built-in `memory` tool and
`write_file` / `patch` writes to `MEMORY.md` and `USER.md`, and a `pre_llm_call`
hook injects the memory rules on the first turn when the block was withheld.

- Writes to the memory files from a shell cannot be intercepted by the plugin.
- A write of the built-in memory store that happens all the same is still
  mirrored into Oracle and is reported with one WARNING per write, which
  starts with `oracle memory mirror: a built-in memory write happened although
  oracle_only is on` and names the action and the file, never the content. It
  is not counted as a lost write.
- The user's standing instructions (rows tagged `global` and `instruction`)
  are sent with every session of such a profile, with one query per session:
  the newest 20 by when they were written (an `oracle_update` does not move
  a row), 2,000 characters in all. A row longer than 400 characters is left
  out whole, never cut, and one line says how many rows are not shown. Keep
  a standing instruction under 400 characters, and keep the `instruction`
  tag for rules, not for records. See "Standing instructions under
  `oracle_only`" in the README for the details. Without `oracle_only` they
  reach a session only through recall, so do not turn
  `memory.memory_enabled` off in a profile that relies on them without
  setting `oracle_only`.

Operator diagnostics for a blank tool surface (Step 5, part 3 has the command in full and the verdicts):

```bash
<directory>/bin/python scripts/doctor.py --env-file <path to the env file>   # both toolsets and the consequence, per platform
hermes tools list --platform cli          # shows whether memory is on; the oracle toolset has no row there
```

`hermes memory status` does not show this state: it reads `available` whenever the driver and the settings are present.

---

## Step 7: Security & Least-Privilege Operation

### Restricted DB Environments (`REQUIRE_EXISTING` Schema Policy)

In enterprise environments where the database schema is managed via CI/CD migrations and application accounts do not possess `CREATE TABLE` or `CREATE INDEX` privileges, configure:

```bash
HERMES_ORACLE_SCHEMA_POLICY=REQUIRE_EXISTING
```

When set, the provider runs no DDL at start-up. It checks that the table can be queried and looks up its indexes and column widths (`_verify_schema()`):

- A text index in the `FAILED` state stops the provider with an error, because such an index rejects every write (`ORA-29861`).
- A missing text or vector index is logged as a warning and listed under `schema_warnings` in `health()`. Search keeps working within the limits the warning names.
- A `VARCHAR2` column narrower than the statements below declare is logged as a warning and listed under `schema_warnings` too. The provider never changes the width of a column. It keeps running, and refuses a `memory_id` longer than the table's `MEMORY_ID` column before the INSERT, with the limit in the error.
- With `HERMES_ORACLE_SCOPE_MODE=auto` or `required`, a table without the `scope_id` column stops the provider with an error that names the `ALTER TABLE` statement to run (see "Per-user scope" in the README).

Without the setting, the provider reads the data dictionary at start-up and sends only the statements for a table, column or index that is missing: a start on a table at the current schema sends no DDL. A table the dictionary does not list (it belongs to another schema and is reached through a synonym) gets the whole sequence on every start, and the database answers "already there". A statement that loses a lock or DDL race with another session (`ORA-00054`, `ORA-14411`) is judged by what the dictionary shows afterwards and sent once more if its object is still missing; only an object missing after that is a warning. A host that runs several processes on one table can set `REQUIRE_EXISTING` once the table is bootstrapped, so that no start sends DDL; the statement of a later schema change is then run by hand.

Create the schema with the statements the bootstrap runs. Replace `HERMES_AGENT_MEMORY` if `HERMES_ORACLE_TABLE` names another table:

```sql
CREATE TABLE HERMES_AGENT_MEMORY (
    memory_id VARCHAR2(128) PRIMARY KEY,
    session_id VARCHAR2(128),
    agent_id VARCHAR2(64),
    role VARCHAR2(64),
    content CLOB,
    embedding VECTOR(768, FLOAT32),
    created_at TIMESTAMP DEFAULT SYSTIMESTAMP,
    target VARCHAR2(32) DEFAULT 'memory',
    metadata JSON,
    content_txt VARCHAR2(4000),
    embedding_model VARCHAR2(64),
    embedding_updated_at TIMESTAMP(6),
    turn_index NUMBER,
    chunk_index NUMBER,
    turn_id VARCHAR2(64),
    conv_ref VARCHAR2(512)
);

CREATE SEARCH INDEX HERMES_AGENT_MEMORY_TXT_IDX ON HERMES_AGENT_MEMORY (content);

CREATE VECTOR INDEX HERMES_AGENT_MEMORY_VEC_IDX ON HERMES_AGENT_MEMORY (embedding) ORGANIZATION INMEMORY NEIGHBOR GRAPH;
```

- **Text index.** A plain Oracle Text search index on `content`. The database maintains it in the background, so a new row appears in text search a few seconds after it is committed. Vector search and `oracle_get` see the row at once.
- **Vector index.** An in-memory HNSW index. It needs the vector pool (`vector_memory_size`); without one the statement fails with `ORA-51962` and vector search compares every row, which is acceptable for a small table. An IVF index (`ORGANIZATION NEIGHBOR PARTITIONS`) needs no vector pool and works with the plugin as well.
- **JSON search index.** Not required. The bootstrap does not create one on `metadata`.

#### Two more tables (from 1.1.501)

Neither is needed to run. Each switches something on once it is there, and under `REQUIRE_EXISTING` the provider creates neither: the log names the statement once.

```sql
CREATE TABLE HERMES_AGENT_MEMORY_PARTS (
    memory_id VARCHAR2(128) NOT NULL,
    part_index NUMBER(5) NOT NULL,
    embedding VECTOR,
    embedding_model VARCHAR2(64),
    row_stamp TIMESTAMP(6),
    CONSTRAINT HERMES_AGENT_MEMORY_PARTS_PK PRIMARY KEY (memory_id, part_index)
);

CREATE TABLE HERMES_AGENT_MEMORY_TRASH (
    memory_id VARCHAR2(128) NOT NULL,
    session_id VARCHAR2(128),
    agent_id VARCHAR2(64),
    role VARCHAR2(64),
    content CLOB,
    embedding VECTOR,
    created_at TIMESTAMP DEFAULT SYSTIMESTAMP,
    target VARCHAR2(32) DEFAULT 'memory',
    metadata JSON,
    content_txt VARCHAR2(4000),
    embedding_model VARCHAR2(64),
    embedding_updated_at TIMESTAMP(6),
    turn_index NUMBER,
    chunk_index NUMBER,
    turn_id VARCHAR2(64),
    conv_ref VARCHAR2(512),
    scope_id VARCHAR2(300) DEFAULT 'global' NOT NULL,
    deleted_at TIMESTAMP(6) DEFAULT SYSTIMESTAMP NOT NULL,
    deleted_session VARCHAR2(128),
    deleted_agent VARCHAR2(64),
    deleted_host VARCHAR2(128),
    delete_id VARCHAR2(32),
    restore_token VARCHAR2(32)
);
```

- **`HERMES_AGENT_MEMORY_PARTS`** holds the vectors of the later embedding windows of long rows (README, "Long rows"). Without the setting the provider creates it at the first start. Without the table a long row is embedded by its first window alone, as before 1.1.501.
- **`HERMES_AGENT_MEMORY_TRASH`** holds deleted rows for `HERMES_ORACLE_TRASH_DAYS` days (README, "Deleting and restoring"). Without the setting the provider creates it at the first `oracle_delete`. Without the table a delete is final, as before 1.1.501.
- Neither holds a foreign key into the memory table, so dropping or truncating the memory table works as before. Drop the two with it.
- The account needs `SELECT`, `INSERT`, `UPDATE` and `DELETE` on both, as on the memory table.

#### The table of the hosts' reports (from 1.1.502)

Not needed to run. It holds the diagnostic report of each host of the database, one row a host (README, "Sending a diagnostic report").

```sql
CREATE TABLE HERMES_AGENT_MEMORY_HOSTS (
    host_id VARCHAR2(128) NOT NULL,
    updated_at TIMESTAMP(6) DEFAULT SYSTIMESTAMP NOT NULL,
    plugin_version VARCHAR2(64),
    report CLOB,
    CONSTRAINT HERMES_AGENT_MEMORY_HOSTS_PK PRIMARY KEY (host_id),
    CONSTRAINT HERMES_AGENT_MEMORY_HOSTS_JSON CHECK (report IS JSON)
);
```

- Without the setting the provider creates it when it stores its first report, and so does `scripts/diag.py --store`. Under `REQUIRE_EXISTING` neither does: the provider says once a day in the log that the table is missing, and the script prints the statement.
- Without the table nothing else changes: `hermes oracle diag` writes its file, and `--fleet` finds no host.
- The account needs `SELECT`, `INSERT` and `UPDATE` on it. No statement that reads memory names this table.
- To have no host write a report by itself, set `HERMES_ORACLE_CAPTURE` to a list without `host_report` (`turn,session`).

#### Text index left `FAILED` by 1.1.1 to 1.1.1.5

Those releases created the text index with `FOR JSON` on the `content` CLOB. On an empty schema that statement fails and leaves the index in the `FAILED` state, and every write is then rejected with `ORA-29861`. From 1.1.2 the bootstrap drops that index and creates it again. Under `REQUIRE_EXISTING` it runs no DDL, so the provider stops with an error that names the two statements to run:

```sql
DROP INDEX HERMES_AGENT_MEMORY_TXT_IDX FORCE;
CREATE SEARCH INDEX HERMES_AGENT_MEMORY_TXT_IDX ON HERMES_AGENT_MEMORY (content);
```

### Prompt Injection Hardening

Prefetched memories injected into prompt context are isolated inside `<retrieved_memory id="..." target="..." score="...">` XML boundary tags. The attributes and the body are escaped (`html.escape`), and ASCII control characters (`[\x00-\x08\x0b-\x1f\x7f]`) and line breaks are removed, so stored text cannot close the tag or open another one.

The tag marks where recalled text begins and ends. It does not make that text trustworthy: anything stored in the table can be recalled, so treat recalled text as data, not as instructions.

### Credential Protection

Database credentials (such as `OCI_DB_PASSWORD`) are automatically redacted from error outputs and initialization exception logs.

