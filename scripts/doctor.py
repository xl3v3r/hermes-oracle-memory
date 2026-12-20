#!/usr/bin/env python3
"""One-command health check for a Hermes Oracle memory deployment.

Reports, in order:
  1. the plugin version (from the VERSION file)
  2. whether the oracledb driver imports in this interpreter
  3. which OCI_DB_* settings are set (names only, never values), and what
     the plugin's options page (Settings > Plugins > oracle) contributes:
     the settings in force from the page, and the ones the page holds a value
     for that an environment variable overrides
  4. a SELECT 1 probe against the database, when the settings resolve
  5. from the Hermes configuration: memory.provider and both built-in memory
     switches (memory.memory_enabled, memory.user_profile_enabled)
  6. the optional rules in force (HERMES_ORACLE_OPTIONAL_RULES, as the
     provider reads it)
  7. the platforms whose sessions get no memory from the plugin (its
     no-memory list), and where the list comes from: the default or
     HERMES_ORACLE_NO_MEMORY_PLATFORMS
  8. per platform, as Hermes resolves it for a new session: the `memory`
     toolset, the plugin's own `oracle` toolset, and whether the oracle_*
     tools reach the platform (yes / only through the tool catalog / no);
     for a platform on the no-memory list, that its sessions get no memory

Points 5 and 8 need the interpreter Hermes itself runs on. With any other one
the script says so, says how to run it there, and does not end with OK.

The last line is the verdict, and the exit code goes with it:
  0  doctor: OK          everything was checked and is fine
  0  doctor: ATTENTION   as OK, but no oracle_* tool reaches the platforms named
  1  doctor: FAILED      a problem was found (one PROBLEM line each, on stderr)
  3  doctor: INCOMPLETE  what was checked is fine; the checks named were not made

Nothing printed carries a setting's value, a connect string, a wallet
directory or a row: names, error codes and fixed words only.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path
from typing import Any

try:  # helpers shared by the scripts (scripts/_common.py)
    from . import _common as common
except ImportError:  # run as a script, or imported with this directory on sys.path
    import _common as common  # type: ignore[no-redef]

load_env = common.load_env

_REQUIRED = ("OCI_DB_USER", "OCI_DB_PASSWORD", "OCI_DB_DSN")
_OPTIONAL = ("OCI_WALLET_LOCATION", "OCI_WALLET_PASSWORD", "TNS_ADMIN")
_ALL = _REQUIRED + _OPTIONAL + ("HERMES_ORACLE_TABLE",)

# The name Hermes knows this plugin's provider by (OracleMemoryProvider.name).
_PROVIDER = "oracle"
EXIT_OK, EXIT_FAILED, EXIT_INCOMPLETE = 0, 1, 3
# A name that may be printed as it stands: a platform key, a provider name.
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Sessions of these kinds can run on the toolsets of another platform; which
# one is the plugin's answer (_toolset_platform).
_SESSION_KINDS = ("tui", "desktop")
# What the plugin Hermes loads must have for the toolset report.
_RESOLVERS = (
    "_toolset_platform",
    "_toolset_off",
    "_oracle_tools_fix",
    "_TOOLSET_REGISTERED",
)

_NEEDS_HERMES = (
    "memory.provider",
    "the built-in memory switches",
    "the toolsets of each platform",
)
_HOW_TO_RUN = (
    "  To read it, run this script with the Python of the environment Hermes is installed in:",
    "    <that python> scripts/doctor.py --env-file <path to the env file>",
    '  `hermes doctor` names the environment under "Python Environment"; where it says',
    '  "Runtime venv staged (<directory>)", the interpreter is <directory>/bin/python; where it says',
    '  "Virtual environment active", it is the python of that virtual environment.',
)


class _Findings:
    """What the run found: problems (exit 1), checks that were not made
    (exit 3) and platforms no oracle_* tool reaches (named in the verdict)."""

    def __init__(self) -> None:
        self.problems: list[str] = []
        self.not_checked: list[str] = []
        self.unreached: list[str] = []


def _version() -> str:
    version_file = common.PLUGIN_ROOT / "VERSION"
    try:
        return version_file.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return f"unreadable ({type(exc).__name__})"


def _driver_ok() -> tuple[bool, str]:
    try:
        import oracledb  # noqa: F401

        return True, "imports"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)


def _error_codes(exc: BaseException) -> str:
    """The database error codes of *exc* and its type, never its text: the
    driver's message can name the host, the service and the wallet directory."""
    codes = list(
        dict.fromkeys(re.findall(r"\b(?:ORA|DPY|DPI|TNS)-\d{3,5}\b", str(exc)))
    )
    return f"{', '.join(codes) if codes else 'no error code'} ({type(exc).__name__})"


def _probe() -> tuple[bool, str]:
    import oracledb

    try:
        conn = oracledb.connect(**common.connect_kwargs())
    except Exception as exc:  # noqa: BLE001
        return False, f"connect failed: {_error_codes(exc)}"
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM DUAL")
            cur.fetchone()
    except Exception as exc:  # noqa: BLE001
        conn.close()
        return False, f"SELECT 1 failed: {_error_codes(exc)}"
    conn.close()
    return True, "SELECT 1 ok"


def _hermes_api() -> dict[str, Any]:
    """Hermes's own functions that the report asks. ImportError with an
    interpreter that is not the one Hermes runs on."""
    from hermes_cli.config import load_config
    from hermes_cli.tools_config import PLATFORMS, _get_platform_tools
    from plugins.memory import load_memory_provider
    from tools.memory_tool import get_builtin_memory_store_flags

    return {
        "load_config": load_config,
        "platforms": PLATFORMS,
        "platform_tools": _get_platform_tools,
        "load_memory_provider": load_memory_provider,
        "memory_switches": get_builtin_memory_store_flags,
    }


def _read_hermes(found: _Findings) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Hermes's functions and its configuration. None when they cannot be
    had: that is said, with how to run the script so that it can read them."""
    try:
        api = _hermes_api()
    except ImportError as exc:
        top = exc.name.split(".")[0] if isinstance(exc.name, str) else ""
        module = top if _PLAIN_NAME.fullmatch(top) else "?"
        print(
            f"hermes configuration: NOT READ: this interpreter cannot import Hermes (no module {module})"
        )
        for line in _HOW_TO_RUN:
            print(line)
        found.not_checked.extend(_NEEDS_HERMES)
        return None
    try:
        config = api["load_config"]()
        if not isinstance(config, dict):
            raise TypeError("not a mapping")
    except Exception as exc:  # noqa: BLE001
        print(
            f"hermes configuration: NOT READ: Hermes could not load it ({type(exc).__name__}); "
            "`hermes doctor` checks the file"
        )
        found.not_checked.extend(_NEEDS_HERMES)
        return None
    return api, config


def _check_provider(config: dict[str, Any], found: _Findings) -> bool:
    """memory.provider: whether a session loads this plugin at all. An empty
    value is the built-in store alone (Hermes 0.21.6 and 0.23.6)."""
    section = config.get("memory")
    raw = section.get("provider") if isinstance(section, dict) else None
    name = raw.strip() if isinstance(raw, str) else ""
    if name == _PROVIDER:
        print(f"memory.provider: {name}")
        return True
    fix = f"run `hermes config set memory.provider {_PROVIDER}`, then restart Hermes"
    if not name:
        print(
            "memory.provider: not set: Hermes runs on its built-in memory alone and loads no memory plugin"
        )
        found.problems.append(
            f"memory.provider is not set, so no session loads this plugin: {fix}"
        )
        return False
    shown = (
        f"`{name}`"
        if _PLAIN_NAME.fullmatch(name)
        else "a value that is not a provider name"
    )
    print(f"memory.provider: {shown}: Hermes loads that provider, not this plugin")
    found.problems.append(
        f"memory.provider is {shown}, not `{_PROVIDER}`, so no session loads this plugin: {fix}"
    )
    return False


def _check_switches(
    api: dict[str, Any], config: dict[str, Any], found: _Findings
) -> None:
    """Both built-in memory switches, as Hermes reads them."""
    try:
        memory_on, profile_on = api["memory_switches"](config)
    except Exception as exc:  # noqa: BLE001
        print(
            f"memory.memory_enabled, memory.user_profile_enabled: NOT READ ({type(exc).__name__})"
        )
        found.not_checked.append("the built-in memory switches")
        return
    print(f"memory.memory_enabled: {'on' if memory_on else 'off'}")
    print(f"memory.user_profile_enabled: {'on' if profile_on else 'off'}")


def _session_plugin(api: dict[str, Any], found: _Findings) -> Any:
    """The plugin module as Hermes loads it for a session. Loading it the way
    Hermes does also registers the plugin's own toolset in this process, as in
    a session's. None when Hermes does not load it: that is a problem."""
    try:
        provider, why = api["load_memory_provider"](_PROVIDER), ""
    except Exception as exc:  # noqa: BLE001
        provider, why = None, f" ({type(exc).__name__})"
    if provider is None:
        print(f"plugin as Hermes loads it: NOT LOADED{why}")
        found.problems.append(
            f"Hermes does not load a memory provider named `{_PROVIDER}`: it is not installed under that "
            "name, is switched off, or fails to load; `hermes memory status` shows which"
        )
        return None
    plugin = sys.modules.get(type(provider).__module__)
    version = getattr(plugin, "__version__", None)
    shown = (
        version
        if isinstance(version, str) and re.fullmatch(r"[0-9A-Za-z.+-]{1,32}", version)
        else "unknown"
    )
    try:
        same = (
            Path(getattr(plugin, "__file__")).resolve()
            == (common.PLUGIN_ROOT / "__init__.py").resolve()
        )
    except (TypeError, OSError):
        same = False
    print(
        f"plugin as Hermes loads it: version {shown}"
        + ("" if same else " (another copy than the one this script belongs to)")
    )
    return plugin


def _report_options_page(found: _Findings) -> None:
    """What the options page contributes, from the load that load_env made:
    names of variables only. A page that could not be read is a check that
    was not made."""
    state = common.SETTINGS_STATE
    if state == "unreadable":
        print(
            "options page: NOT READ (this interpreter has no Hermes to read config.yaml with); "
            "settings saved on the page are not in this report"
        )
        found.not_checked.append("the options page")
        return
    if state != "read":
        print("options page: no config.yaml in the Hermes home")
        return
    applied, overridden = common.SETTINGS_APPLIED, common.SETTINGS_OVERRIDDEN
    if not applied and not overridden:
        print("options page: read; no setting is saved on it")
        return
    print(
        f"options page: read; in force from the page: {', '.join(applied) if applied else '(none)'}"
    )
    if overridden:
        print(
            "options page: saved on the page but overridden by the environment (the variable "
            f"wins; remove it there to use the page): {', '.join(overridden)}"
        )


def _report_rules(plugin: Any, found: _Findings) -> None:
    """The optional rules in force, from the reader the provider itself uses
    when a session starts."""
    try:
        plugin = plugin if hasattr(plugin, "_read_tuning") else common.load_plugin()
        in_force = plugin._read_tuning()["optional_rules"]
        names = [rule for rule in plugin._OPTIONAL_RULES if rule in in_force]
        raw = plugin._setting("HERMES_ORACLE_OPTIONAL_RULES")
        unset = not raw
        asked = set(raw.lower().replace("-", "_").replace(",", " ").split())
        retired = [r for r in getattr(plugin, "_RETIRED_RULES", ()) if r in asked]
    except Exception as exc:  # noqa: BLE001
        print(f"optional rules in force: NOT READ ({type(exc).__name__})")
        found.not_checked.append("the optional rules")
        return
    note = " (HERMES_ORACLE_OPTIONAL_RULES is not set here)" if unset else ""
    if retired:
        # A profile may still name a group that no longer exists: say so, or
        # "none" reads as a setting that was not picked up.
        note += f" ({', '.join(retired)} is retired and adds no rule)"
    print(f"optional rules in force: {', '.join(names) if names else 'none'}{note}")


def _report_no_memory(plugin: Any, found: _Findings) -> tuple[Any, ...] | None:
    """The plugin's no-memory list in force and where it comes from, read by
    the reader the provider itself uses when a session starts. Returns what
    that reader returned, for the report per platform; None when it was not
    read. *plugin* is the copy Hermes loads, None when there is none and this
    script's own copy is asked. A loaded copy without the list applies none,
    so this script's copy is not asked in its place."""
    try:
        if plugin is not None and not hasattr(plugin, "_no_memory_list"):
            print(
                "platforms without memory: NOT CHECKED: the plugin Hermes loads has no such list "
                "(another version of the plugin)"
            )
            found.not_checked.append("the platforms without memory")
            return None
        plugin = plugin if plugin is not None else common.load_plugin()
        listing = plugin._no_memory_list()
        platforms, error, from_setting = listing
        setting, default = plugin._NO_MEMORY_SETTING, plugin._NO_MEMORY_DEFAULT
    except Exception as exc:  # noqa: BLE001
        print(f"platforms without memory: NOT READ ({type(exc).__name__})")
        found.not_checked.append("the platforms without memory")
        return None
    if error:
        print(
            f"platforms without memory: every platform: {setting} is not valid ({error})"
        )
        found.problems.append(
            f"{setting} is not valid ({error}), so no session of any platform gets memory: correct it in the "
            "profile's .env and restart Hermes"
        )
        return listing
    source = (
        f"from {setting}"
        if from_setting
        else f"the default list; {setting} is not set here"
    )
    print(
        f"platforms without memory: {', '.join(platforms) if platforms else 'none'} ({source})"
    )
    missing = [name for name in default if name not in platforms]
    if missing:
        print(
            f"  note: the default list has {', '.join(missing)}: sessions of {'it' if len(missing) == 1 else 'them'} "
            "get memory because the setting says so"
        )
    return listing


def _report_toolsets(
    api: dict[str, Any],
    config: dict[str, Any],
    plugin: Any,
    selected: bool,
    found: _Findings,
    no_memory: tuple[Any, ...] | None = None,
) -> None:
    """Per platform: the two toolsets as Hermes resolves them for a new
    session, and whether the oracle_* tools reach it.

    The facts are Hermes's, asked through the function the plugin's own check
    calls, for the platform the plugin maps a session to. Where the plugin's
    check answers otherwise, one more line says so. The fix is the plugin's
    text for operators (_oracle_tools_fix).

    A platform the plugin gives no memory (*no_memory* is its list as
    _report_no_memory read it; the plugin's own _no_memory_refusal is asked
    for each platform) has that as its consequence: the tools answer with the
    refusal there, whatever the toolsets are, so it is not counted as a
    platform the tools do not reach."""
    if any(not hasattr(plugin, name) for name in _RESOLVERS):
        print(
            "toolsets: NOT CHECKED: what Hermes loaded for the provider does not have the checks this script "
            "asks (another version of the plugin, or one that runs outside this process)"
        )
        found.not_checked.append("the toolsets of each platform")
        return
    registered = bool(plugin._TOOLSET_REGISTERED)
    if not registered:
        print(
            "oracle toolset: did not register in this process: the tools reach a platform "
            "through the `memory` toolset only"
        )
    saved = config.get("platform_toolsets")
    saved = saved if isinstance(saved, dict) else {}
    # Every platform Hermes knows (a session of one without a saved list runs
    # on its defaults), and every platform that has a saved list.
    # And every platform of the no-memory list: Hermes's registry need not hold it.
    names = sorted(
        {
            name
            for name in (
                *api["platforms"],
                *saved,
                *(no_memory[0] if no_memory else ()),
            )
            if isinstance(name, str) and _PLAIN_NAME.fullmatch(name)
        }
    )
    print(
        "toolsets, as Hermes resolves them for a new session"
        + ("" if selected else f" (they apply once memory.provider is {_PROVIDER})")
        + ":"
    )
    unreached: dict[str, list[str]] = {}
    for name in names:
        try:
            resolve = plugin._toolset_platform(name)
            enabled = api["platform_tools"](
                config, resolve, include_default_mcp_servers=True
            )
            on = {"memory": "memory" in enabled, "oracle": "oracle" in enabled}
            plugin_off = {
                toolset: bool(plugin._toolset_off(name, toolset)) for toolset in on
            }
            refused = bool(no_memory) and bool(
                plugin._no_memory_refusal(name, no_memory)
            )
        except Exception as exc:  # noqa: BLE001
            print(f"platform {name}: NOT RESOLVED ({type(exc).__name__})")
            found.not_checked.append(f"the toolsets of {name}")
            continue
        oracle_on = registered and on["oracle"]
        reach = (
            "yes"
            if on["memory"]
            else "only through the tool catalog" if oracle_on else "no"
        )
        notes = [
            "saved list" if isinstance(saved.get(resolve), list) else "no saved list"
        ]
        kinds = [
            kind
            for kind in _SESSION_KINDS
            if kind != name and plugin._toolset_platform(kind) == name
        ]
        if kinds:
            notes.append(f"{' and '.join(kinds)} sessions run on it")
        if refused:
            why = (
                f"{plugin._NO_MEMORY_SETTING} is not valid"
                if no_memory[1]
                else f"it is on the plugin's no-memory list ({plugin._NO_MEMORY_SETTING})"
            )
            print(
                f"platform {name} ({'; '.join(notes)}): memory {'on' if on['memory'] else 'off'}, "
                f"oracle {'on' if oracle_on else 'off'}; no memory for a session of this platform: {why}"
            )
            continue
        print(
            f"platform {name} ({'; '.join(notes)}): memory {'on' if on['memory'] else 'off'}, "
            f"oracle {'on' if oracle_on else 'off'}; the oracle_* tools reach it: {reach}"
        )
        differs = [
            toolset for toolset in on if not on[toolset] and not plugin_off[toolset]
        ]
        if differs:
            meaning = (
                "a session of this platform is sent no rules digest and no notice about missing tools"
                if "memory" in differs
                else "the plugin's texts in a session of this platform say that the tools are offered"
            )
            print(
                f"  note: Hermes resolves no {' and no '.join(f'`{t}`' for t in differs)} toolset here, and the "
                f"plugin's own check does not count that as switched off: {meaning}"
            )
        if reach == "no":
            unreached.setdefault(
                "disabled" if registered else "unregistered", []
            ).append(name)
            found.unreached.append(name)
    for state, platforms in unreached.items():
        fix = (
            plugin._oracle_tools_fix(state, platforms[0])
            if len(platforms) == 1
            else plugin._oracle_tools_fix(state)
        )
        print(f"to get the tools back on {', '.join(platforms)}: {fix}")


def _verdict(found: _Findings) -> tuple[str, int]:
    """The last line and the exit code."""
    extra = []
    if found.not_checked:
        extra.append(f"not checked: {', '.join(dict.fromkeys(found.not_checked))}")
    if found.unreached:
        extra.append(f"no oracle_* tool reaches {', '.join(found.unreached)}")
    if found.problems:
        many = "s" if len(found.problems) != 1 else ""
        head = f"doctor: FAILED: {len(found.problems)} problem{many}, see the PROBLEM line{many}"
        return "; ".join([head, *extra]), EXIT_FAILED
    if found.not_checked:
        return (
            f"doctor: INCOMPLETE: {'; '.join(extra)}; what was checked is fine",
            EXIT_INCOMPLETE,
        )
    if found.unreached:
        return (
            f"doctor: ATTENTION: {extra[0]}; everything else that was checked is fine",
            EXIT_OK,
        )
    return "doctor: OK", EXIT_OK


def run(args: argparse.Namespace) -> int:
    load_env(getattr(args, "env_file", None))

    found = _Findings()
    print(f"version: {_version()}")

    driver, detail = _driver_ok()
    print(f"driver: {'ok' if driver else 'MISSING'} ({detail})")
    if not driver:
        found.problems.append("oracledb does not import in this interpreter")

    set_now = [name for name in _ALL if os.environ.get(name)]
    missing = [name for name in _REQUIRED if not os.environ.get(name)]
    print(f"settings set: {', '.join(set_now) if set_now else '(none)'}")
    if missing:
        print(f"settings missing: {', '.join(missing)}")
        found.problems.append(f"missing required settings: {', '.join(missing)}")
    _report_options_page(found)

    if not missing and driver:
        ok, msg = _probe()
        print(f"probe: {msg}")
        if not ok:
            found.problems.append("database probe failed")

    hermes = _read_hermes(found)
    plugin, selected = None, False
    if hermes is not None:
        selected = _check_provider(hermes[1], found)
        _check_switches(*hermes, found)
        plugin = _session_plugin(hermes[0], found)
    _report_rules(plugin, found)
    no_memory = _report_no_memory(plugin, found)
    if hermes is not None and plugin is not None:
        _report_toolsets(*hermes, plugin, selected, found, no_memory)

    # The verdict is the last line also where both streams end in one file.
    sys.stdout.flush()
    for p in found.problems:
        print(f"PROBLEM: {p}", file=sys.stderr)
    sys.stderr.flush()
    line, code = _verdict(found)
    print(line)
    return code


def main() -> None:
    p = argparse.ArgumentParser(
        description="Check a Hermes Oracle memory deployment and report what is missing.",
        epilog="Exit codes: 0 OK (or ATTENTION: a platform without oracle_* tools), 1 a problem was found, "
        "3 INCOMPLETE: a check was not made (run it with the interpreter Hermes runs on).",
    )
    p.add_argument(
        "--env-file",
        default=None,
        help="load OCI_DB_* settings from this KEY=VALUE file (default: environment only)",
    )
    args = p.parse_args()
    sys.exit(run(args))


if __name__ == "__main__":
    main()
