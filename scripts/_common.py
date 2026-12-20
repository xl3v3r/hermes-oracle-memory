"""Helpers shared by the scripts in this directory.

- load_env:       KEY=VALUE settings from a file the user named with --env-file.
- hermes_home:    the active Hermes home (profile-aware inside Hermes).
- wallet_dir:     where the Oracle wallet is, if there is one.
- connect_kwargs: arguments for oracledb.connect() from the OCI_* settings.
- load_plugin:    the provider module, also outside a Hermes process.
- unembedded_by_design_sql: the rows that have no embedding on purpose.

A script loads this module by path (see load_common in each script), so it
works when the script is run directly, imported as scripts.<name>, or loaded
by the plugin under another module name.
"""

from __future__ import annotations

import importlib.util
import logging
import math
import os
import sys
import types
from pathlib import Path
from typing import Any

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
_PLUGIN_MODULE = "hermes_oracle_memory_plugin"


def load_env(env_file: str | os.PathLike[str] | None) -> None:
    """Load KEY=VALUE settings from *env_file*, only when the user passed
    --env-file. Values already in the environment win. No script reads a
    credentials file on its own.

    Then the settings of the plugin's options page (load_settings), which a
    value from the file or the environment wins over as well: a script reads
    a setting from the places the provider reads it from, in the same order."""
    if env_file:
        for line in (
            Path(env_file).expanduser().read_text(encoding="utf-8").splitlines()
        ):
            line = line.strip()
            if line.startswith("export "):
                line = line[len("export ") :].strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    load_settings()
    _note_unread_settings()


# The plugin's id in Hermes and the variable each field of its options page
# mirrors. The same pairs as _SETTING_KEYS of the provider (tests hold them
# together): this module must work before, and without, loading the provider.
PLUGIN_ID = "oracle"
SETTING_KEYS: dict[str, str] = {
    "OCI_WALLET_LOCATION": "wallet_location",
    "HERMES_ORACLE_TABLE": "table",
    "HERMES_ORACLE_ONNX_MODEL": "onnx_model",
    "HERMES_ORACLE_EMBED_TEXT_CHARS": "embed_text_chars",
    "HERMES_ORACLE_EMBED_PARTS": "embed_parts",
    "HERMES_ORACLE_SCHEMA_POLICY": "schema_policy",
    "HERMES_ORACLE_OPTIONAL_RULES": "optional_rules",
    "HERMES_ORACLE_STANDING_INDEX_CHARS": "standing_index_chars",
    "HERMES_ORACLE_CAPTURE": "capture",
    "HERMES_ORACLE_ADD_SIMILAR_MIN": "add_similar_min",
    "HERMES_ORACLE_TRASH_DAYS": "trash_days",
    "HERMES_ORACLE_RESULT_CHARS": "result_chars",
    "HERMES_ORACLE_SYNC_SKILLS_TOOL": "sync_skills_tool",
    "HERMES_ORACLE_SKILL_FETCH_MAX_CHUNKS": "skill_fetch_max_chunks",
    "HERMES_ORACLE_SCOPE_MODE": "scope_mode",
    "HERMES_ORACLE_SCOPE_API_SESSION": "scope_api_session",
    "HERMES_ORACLE_SCOPE_SERVICE": "scope_service",
    "HERMES_ORACLE_NO_MEMORY_PLATFORMS": "no_memory_platforms",
    "HERMES_ORACLE_CRON_UNSCHEDULED_MEMORY": "cron_unscheduled_memory",
    "HERMES_ORACLE_RANKING": "ranking",
    "HERMES_ORACLE_TOPIC_BOOST": "topic_boost",
    "HERMES_ORACLE_RECALL_MIN_SCORE": "recall_min_score",
    "HERMES_ORACLE_MIN_CANDIDATE_POOL": "min_candidate_pool",
    "HERMES_ORACLE_MAX_CHUNKS_PER_SKILL": "max_chunks_per_skill",
    "HERMES_ORACLE_RECENCY_FLOOR": "recency_floor",
    "HERMES_ORACLE_RECENCY_SCALE_DAYS": "recency_scale_days",
    "HERMES_ORACLE_TELEMETRY_WEIGHT": "telemetry_weight",
    "HERMES_ORACLE_DISABLE_RERANK": "disable_rerank",
    "HERMES_ORACLE_APPROX_VECTOR_SEARCH": "approx_vector_search",
    "HERMES_ORACLE_SEARCH_TIMEOUT_MS": "search_timeout_ms",
    "HERMES_ORACLE_INGEST_TIMEOUT": "ingest_timeout",
    "HERMES_ORACLE_PREFETCH_WAIT": "prefetch_wait",
    "HERMES_ORACLE_POOL_MIN": "pool_min",
    "HERMES_ORACLE_POOL_MAX": "pool_max",
    "HERMES_ORACLE_POOL_INCREMENT": "pool_increment",
    "HERMES_ORACLE_POOL_WAIT_TIMEOUT_MS": "pool_wait_timeout_ms",
    "HERMES_ORACLE_POOL_IDLE_TIMEOUT": "pool_idle_timeout",
}
_SETTING_UNSET_CHOICES = {"HERMES_ORACLE_SCHEMA_POLICY": frozenset({"create_missing"})}
# What the last load_settings() found: "read" (through Hermes), "none" (there
# is no config.yaml in the Hermes home) or "unreadable" (there is one, and
# this interpreter has no Hermes to read it with).
SETTINGS_STATE = ""
# The variables the last load_settings() set from the page, and the ones the
# page holds a value for that the environment won over (names, never values).
SETTINGS_APPLIED: list[str] = []
SETTINGS_OVERRIDDEN: list[str] = []
SETTINGS_UNREADABLE = (
    "the settings of the plugin's options page are not read: this interpreter has no Hermes "
    "(hermes_cli), so what the page saved in config.yaml is not applied here. Run the script "
    "with the interpreter of the plugin's own environment, or give the values as environment "
    "variables."
)


_SETTINGS_NOTE_SAID = False


def _note_unread_settings() -> None:
    """Say once in a process, as a WARNING, that the options page could not
    be read: the last load_settings() found a config.yaml and no Hermes to
    read it with. A script then runs on the environment and the defaults, and
    its user must be able to see that."""
    global _SETTINGS_NOTE_SAID
    if SETTINGS_STATE == "unreadable" and not _SETTINGS_NOTE_SAID:
        _SETTINGS_NOTE_SAID = True
        logging.getLogger(__name__).warning("%s", SETTINGS_UNREADABLE)


def _setting_text(value: Any) -> str:
    """A saved value of the options page as the text its variable would
    carry; the provider's _setting_text, kept the same by the tests."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return ""
        return str(int(value)) if value.is_integer() else repr(value)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (list, tuple)):
        return ",".join(
            item.strip() for item in value if isinstance(item, str) and item.strip()
        )
    return ""


def plugin_settings() -> tuple[dict[str, Any], str]:
    """(settings, state): what the options page saved for the active profile
    (plugins.entries.oracle.settings of its config.yaml) and how it was
    found, as SETTINGS_STATE says. Read through Hermes only, the way the
    provider reads it; nothing here parses the file."""
    try:
        from hermes_cli.config import load_config_readonly  # type: ignore[import-not-found]
    except Exception:
        try:
            exists = (hermes_home() / "config.yaml").is_file()
        except OSError:
            exists = False
        return {}, "unreadable" if exists else "none"
    try:
        node: Any = load_config_readonly()
        for part in ("plugins", "entries", PLUGIN_ID, "settings"):
            node = node.get(part) if isinstance(node, dict) else None
    except Exception:
        return {}, "unreadable"
    return (node if isinstance(node, dict) else {}), "read"


def load_settings() -> list[str]:
    """Put the options page's settings into the environment under the names
    of the variables they mirror, for the code that reads os.environ. A value
    already in the environment wins. Returns the names that were set, and
    leaves how the page was found in SETTINGS_STATE."""
    global SETTINGS_STATE, SETTINGS_APPLIED, SETTINGS_OVERRIDDEN
    settings, SETTINGS_STATE = plugin_settings()
    applied: list[str] = []
    overridden: list[str] = []
    for name, key in SETTING_KEYS.items():
        text = _setting_text(settings.get(key))
        if not text or text.lower() in _SETTING_UNSET_CHOICES.get(name, ()):
            continue
        if (os.environ.get(name) or "").strip():
            # A second call finds its own first values there: still the page's.
            (applied if name in SETTINGS_APPLIED else overridden).append(name)
        else:
            os.environ[name] = text
            applied.append(name)
    SETTINGS_APPLIED, SETTINGS_OVERRIDDEN = applied, overridden
    return applied


def embed_window_chars() -> int:
    """The provider's embedding window, read the way the provider reads it:
    HERMES_ORACLE_EMBED_TEXT_CHARS (after load_env, which also brings the
    options page's value). A value that is not a positive finite number is
    no value, and the default holds, as it does for the provider
    (_env_number_opt): zero and a negative number are not clamped up to the
    smallest window. A valid value is clamped to the provider's bounds
    (100-8000). Read at use, never at import: a script and the provider must
    not disagree about how many characters a vector covers."""
    raw = os.environ.get("HERMES_ORACLE_EMBED_TEXT_CHARS", "").strip()
    try:
        value = float(raw) if raw else 0.0
    except ValueError:
        value = 0.0
    if not math.isfinite(value) or value <= 0:
        return 1200
    return int(max(100.0, min(8000.0, value)))


def embed_parts() -> int:
    """How many embedding windows the provider embeds a long row in, the
    first included (HERMES_ORACLE_EMBED_PARTS, 1-64, default 16), read the
    way embed_window_chars reads the window. 1: the first window only."""
    raw = os.environ.get("HERMES_ORACLE_EMBED_PARTS", "").strip()
    try:
        value = float(raw) if raw else 0.0
    except ValueError:
        value = 0.0
    if not math.isfinite(value) or value <= 0:
        return 16
    return int(max(1.0, min(64.0, value)))


def part_starts(length: int, windows: int, window: int | None = None) -> list[int]:
    """Where the windows after the first begin in a text of *length*
    characters, counted from 0: the provider's _part_starts, for a script
    that must cut the windows the provider cuts. Windows share a tenth of
    their length, and the last one ends where the text ends."""
    win = window or embed_window_chars()
    step = win - win // 10
    starts: list[int] = []
    for k in range(1, max(1, int(windows))):
        if (k - 1) * step + win >= length:
            break
        starts.append(min(k * step, length - win))
    return starts


def parts_ddl(table: str) -> str:
    """CREATE TABLE for the parts of memory table *table*: the provider's
    _parts_ddl, to the byte (tests/test_issue11.py compares them)."""
    parts = f"{table}_PARTS"
    return (
        f"CREATE TABLE {parts} (\n"
        "    memory_id VARCHAR2(128) NOT NULL,\n"
        "    part_index NUMBER(5) NOT NULL,\n"
        "    embedding VECTOR,\n"
        "    embedding_model VARCHAR2(64),\n"
        "    row_stamp TIMESTAMP(6),\n"
        f"    CONSTRAINT {parts}_PK PRIMARY KEY (memory_id, part_index)\n"
        ")"
    )


def hermes_home() -> Path:
    """The active Hermes home. Inside Hermes this honours the profile
    override; standalone it is $HERMES_HOME, else ~/.hermes."""
    try:
        from hermes_constants import get_hermes_home

        return Path(get_hermes_home())
    except Exception:
        pass
    env = (os.environ.get("HERMES_HOME") or "").strip()
    return Path(os.path.expanduser(env)) if env else Path.home() / ".hermes"


def wallet_dir(home: str | os.PathLike[str] | None = None) -> str:
    """The wallet directory: OCI_WALLET_LOCATION, then TNS_ADMIN, then the
    first of ~/.oci/wallet and <Hermes home>/oracle_wallet that holds a
    wallet. "" when there is none (a plain TCP connection)."""
    for name in ("OCI_WALLET_LOCATION", "TNS_ADMIN"):
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    base = Path(home) if home else hermes_home()
    for candidate in (Path.home() / ".oci" / "wallet", base / "oracle_wallet"):
        try:
            if (candidate / "cwallet.sso").exists() or (
                candidate / "tnsnames.ora"
            ).exists():
                return str(candidate)
        except OSError:
            continue
    return ""


def connect_kwargs() -> dict[str, Any]:
    """Arguments for oracledb.connect() / create_pool() from OCI_DB_USER,
    OCI_DB_PASSWORD, OCI_DB_DSN and the wallet settings. Raises RuntimeError
    naming the settings that are missing."""
    missing = [
        k
        for k in ("OCI_DB_USER", "OCI_DB_PASSWORD", "OCI_DB_DSN")
        if not os.environ.get(k)
    ]
    if missing:
        raise RuntimeError(
            f"Missing {' / '.join(missing)}: export them or pass --env-file"
        )
    kwargs: dict[str, Any] = {
        "user": os.environ["OCI_DB_USER"],
        "password": os.environ["OCI_DB_PASSWORD"],
        "dsn": os.environ["OCI_DB_DSN"],
    }
    wallet = wallet_dir()
    if wallet:
        kwargs["config_dir"] = wallet
        kwargs["wallet_location"] = wallet
        password = os.environ.get("OCI_WALLET_PASSWORD")
        if password:
            kwargs["wallet_password"] = password
    return kwargs


def unembedded_by_design_sql(alias: str = "") -> str:
    """A SQL condition that holds for a row the provider stored without an
    embedding on purpose: the turn, session and skill-use rows it writes
    without a tool call. No search reads those rows, so they are never
    embedded, and the embedding scripts neither report their NULLs nor fill
    them. *alias* is the table alias of the statement, if it has one. The
    condition is never NULL, so NOT (...) keeps every other row."""
    col = f"{alias}." if alias else ""
    return (
        f"({col}embedding IS NULL AND (NVL({col}role, 'fact') IN ('turn', 'session') "
        f"OR NVL(DBMS_LOB.SUBSTR({col}content, 13, 1), 'x') = '[skill_usage]'))"
    )


def install_host_shims() -> None:
    """Outside Hermes there is no `agent` or `tools` package. Provide the few
    names the plugin imports, backed by the process environment. Inside
    Hermes (or a test that already provides them) nothing is replaced."""
    try:
        import agent.memory_provider  # noqa: F401
        import agent.secret_scope  # noqa: F401
    except ImportError:
        agent_mod = types.ModuleType("agent")
        mp_mod = types.ModuleType("agent.memory_provider")

        class MemoryProvider:
            pass

        class RecallStatus:
            def __init__(self, provider_label: str, count: int) -> None:
                self.provider_label = provider_label
                self.count = count

        setattr(mp_mod, "MemoryProvider", MemoryProvider)
        setattr(mp_mod, "RecallStatus", RecallStatus)
        setattr(mp_mod, "is_trivial_prompt", lambda prompt: False)
        sec_mod = types.ModuleType("agent.secret_scope")
        setattr(
            sec_mod, "get_secret", lambda k, default=None: os.environ.get(k, default)
        )
        setattr(agent_mod, "memory_provider", mp_mod)
        setattr(agent_mod, "secret_scope", sec_mod)
        sys.modules.update(
            {
                "agent": agent_mod,
                "agent.memory_provider": mp_mod,
                "agent.secret_scope": sec_mod,
            }
        )
    try:
        import tools.registry  # noqa: F401
    except ImportError:
        import json

        tools_mod = types.ModuleType("tools")
        reg_mod = types.ModuleType("tools.registry")
        setattr(
            reg_mod, "tool_error", lambda msg, *a, **k: json.dumps({"error": str(msg)})
        )
        setattr(tools_mod, "registry", reg_mod)
        sys.modules.update({"tools": tools_mod, "tools.registry": reg_mod})


def load_plugin() -> Any:
    """The provider module (the plugin's __init__.py), loaded once by path."""
    cached = sys.modules.get(_PLUGIN_MODULE)
    if cached is not None:
        return cached
    install_host_shims()
    spec = importlib.util.spec_from_file_location(
        _PLUGIN_MODULE, PLUGIN_ROOT / "__init__.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load the plugin from {PLUGIN_ROOT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_PLUGIN_MODULE] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(_PLUGIN_MODULE, None)
        raise
    return module
