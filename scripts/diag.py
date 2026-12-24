#!/usr/bin/env python3
"""One report about a Hermes Oracle memory deployment, in a form that is safe
to send: how the plugin is installed, every setting in force and where it
comes from, what the database holds, what a running provider counts, and what
the log says. One host makes it; anybody who debugs that host reads it.

    python3 scripts/diag.py                write the report, print a summary
    python3 scripts/diag.py --stdout       print the report (JSON) and nothing else
    python3 scripts/diag.py --public       leave out host name, user name and paths
    python3 scripts/diag.py --no-database  do not connect
    python3 scripts/diag.py --store        also keep it in the database, one row a host
    python3 scripts/diag.py --fleet        compare the stored reports of every host

Inside Hermes the same report is `hermes oracle diag` (cli.py) and the route
/api/plugins/oracle/diag (dashboard/plugin_api.py), and a provider keeps its
host's row current by itself (HERMES_ORACLE_CAPTURE, kind host_report).

What the report never holds, by how it is built and not by a filter over it:
a password, a connection string, the name of the database, of its host or of
the database user, and any line of a log. A credential is "set", "unset" or
"placeholder"; the parts of a connection string are short hashes, so two
reports can be compared without either naming its database; the log is counted.

Everything here only reads, except --store and the provider's own refresh,
which write one row of <table>_HOSTS. A database that cannot be reached is a
finding of the report, not a failure of it: every other section is written
all the same. Exit codes: 0 the report was made, 1 a step that was asked for
(--store, --fleet) could not be done, 2 the report itself could not be made.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess  # nosec B404 - one fixed `git status` of the plugin's own folder
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

# The report's format. A reader that knows a lower number reads what it knows.
FORMAT = 1
# Where a report is written, under the Hermes home.
REPORT_DIR = "oracle-diag"
# The table of the hosts' reports: <memory table>_HOSTS, one row a host id.
HOSTS_SUFFIX = "_HOSTS"
# Every statement of the report gives up after this long; so does the connect.
QUERY_TIMEOUT_MS = 8000
CONNECT_TIMEOUT_SECS = 8.0
# The newest part of the log that is counted: more than Hermes keeps by
# default (agent.log and three older files of 5 MB each).
LOG_BYTES = 24 * 1024 * 1024
LOG_DAYS = 14
# A provider stores its host's report when the last one is older than this,
# or was made by another version of the plugin.
REFRESH_SECS = 24 * 3600

_CODE_RE = re.compile(r"\b(?:ORA|DPY|DPI|TNS)-\d{3,5}\b")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_WORD_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:+\-]{0,127}")
_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+\-_ ()]{0,63}")
# What the value of a setting looks like: a number, a switch, a name or a
# list of names.
_SETTING_VALUE_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:,+\- ]{0,119}")
_LANES = ("low", "medium", "high", "tpurgent", "tp")
_SECRETS = ("OCI_DB_USER", "OCI_DB_PASSWORD", "OCI_DB_DSN", "OCI_WALLET_PASSWORD")
_WALLET_FILES = (
    "cwallet.sso",
    "ewallet.pem",
    "ewallet.p12",
    "tnsnames.ora",
    "sqlnet.ora",
)
# Values an operator's file holds in place of a secret: what a redacting
# reader showed, or what a guide printed. None of them is a credential.
_PLACEHOLDER_WORDS = frozenset(
    {
        "redacted",
        "[redacted]",
        "<redacted>",
        "changeme",
        "password",
        "yourpassword",
        "yourwalletpassword",
        "youradminpassword",
    }
)
# The plugin's own WARNING and ERROR lines, by how they begin (README, "When a
# row is not written", and the start-up lines). A line that begins otherwise
# is counted as "other": its text is never copied.
_LOG_BEGINNINGS = (
    "oracle background insert dropped:",
    "oracle background insert failed:",
    "oracle memory mirror dropped:",
    "oracle memory mirror failed:",
    "on_skill_lifecycle:",
    "oracle write loss at session end:",
    "oracle write loss at shutdown:",
    "oracle write backlog:",
    "Oracle memory schema:",
    "Oracle memory pool failed:",
    "Oracle memory is off",
    "Oracle memory:",
    "In-database ONNX",
    "ONNX cooldown",
    "embed backfill",
)
_LOG_LINE_RE = re.compile(
    r"^(\d{4}-\d\d-\d\d) (\d\d:\d\d:\d\d)(?:[,.]\d+)? ([A-Z]+) (?:\[[^\]]*\] )?([\w.$\-]+): (.*)$"
)


# -- values a report may hold -------------------------------------------------


def error_name(exc: BaseException) -> str:
    """An error as a report may state it: its class and its ORA-, DPY-, DPI-
    and TNS- codes. The driver's own message can name the connection string
    or the wallet, so it is never passed on."""
    codes = list(dict.fromkeys(_CODE_RE.findall(str(exc))))
    return f"{type(exc).__name__}{' ' + ', '.join(codes) if codes else ''}"


def _codes(text: Any) -> list[str]:
    return sorted(set(_CODE_RE.findall(text if isinstance(text, str) else "")))


def _word(value: Any, limit: int = 128) -> str | None:
    """*value* when it is a plain name (letters, digits, _ . : + -), else None."""
    if isinstance(value, str) and len(value) <= limit and _WORD_RE.fullmatch(value):
        return value
    return None


def _version(value: Any) -> str | None:
    text = value.strip() if isinstance(value, str) else ""
    return text if text and _VERSION_RE.fullmatch(text) else None


def _int(value: Any) -> int | None:
    """*value* as a whole number; None for anything that is not one (a bool,
    a mock, a string)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value == value and abs(value) != float("inf"):
        return int(value)
    return None


def short_hash(text: Any) -> str | None:
    """Twelve hex digits that are the same for the same name on every host,
    for comparing two reports."""
    if not isinstance(text, str) or not text.strip():
        return None
    return hashlib.sha256(text.strip().lower().encode("utf-8")).hexdigest()[:12]


def secret_state(value: Any) -> str:
    """ "unset", "placeholder" or "set". A placeholder is a value that stands
    where a secret should be: asterisks or bullets a redacting reader put
    there, a <template>, a word a guide printed."""
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        return "unset"
    if set(text) <= set("*•●·") or text.lower() in _PLACEHOLDER_WORDS:
        return "placeholder"
    if re.fullmatch(r"<[^<>]*>", text) or re.search(r"<[a-z][a-z \-_]*>", text):
        return "placeholder"
    return "set"


def _iso(value: Any) -> str | None:
    """A timestamp as ISO 8601 in UTC, to the second."""
    if isinstance(value, datetime):
        stamp = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return stamp.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        try:
            return datetime.fromtimestamp(value, timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
        except (OverflowError, OSError, ValueError):
            return None
    return None


def _file_hash(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return None


def _first_line(path: Path) -> str:
    try:
        with path.open(encoding="utf-8", errors="replace") as handle:
            return handle.readline().strip()
    except OSError:
        return ""


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


def _repo_url(value: Any) -> str | None:
    """An https address without credentials, query or fragment; "set" for
    any other value that is there, None for none. An install record can hold
    the address somebody typed, token included."""
    text = value.strip() if isinstance(value, str) else ""
    if not text:
        return None
    found = re.fullmatch(r"https://([A-Za-z0-9.\-]+)(/[A-Za-z0-9._~/\-]*)?", text)
    return text if found else "set"


def _section(build: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """One section of the report. A section that fails says so in its place
    and the others are written all the same."""
    try:
        return build()
    except Exception as exc:  # noqa: BLE001 - a report is never lost to one section
        return {"error": error_name(exc)}


# -- settings -----------------------------------------------------------------


def _secret(plugin: Any, name: str) -> str:
    """A credential as the provider reads it: the profile's secret scope,
    then the process environment."""
    value: Any = None
    getter = getattr(plugin, "get_secret", None)
    if callable(getter):
        try:
            value = getter(name)
        except Exception:  # noqa: BLE001 - no scope: the environment is what there is
            value = None
    if not (isinstance(value, str) and value.strip()):
        value = os.environ.get(name)
    return value.strip() if isinstance(value, str) else ""


def _table_name(plugin: Any, provider: Any = None) -> str:
    """The memory table's name as the provider uses it."""
    held = getattr(provider, "_table", None) if provider is not None else None
    if isinstance(held, str) and re.fullmatch(r"[A-Za-z0-9_]+", held):
        return held
    raw = plugin._setting("HERMES_ORACLE_TABLE")
    return re.sub(r"[^a-zA-Z0-9_]", "", raw or "") or "hermes_agent_memory"


def _model_name(plugin: Any) -> tuple[str, str]:
    """The embedding model's name as it is set and as the provider uses it.
    The two differ when the value holds a character outside letters, digits
    and _ (a schema in front of the name, for one)."""
    raw = plugin._setting("HERMES_ORACLE_ONNX_MODEL") or "BGE_BASE_EN_V1_5"
    return raw, re.sub(r"[^a-zA-Z0-9_]", "", raw)


def _env_file_names(home: Path) -> list[str]:
    """The names of the plugin's and the database's variables that the
    profile's .env sets. Names only: no value of that file is read out."""
    names: list[str] = []
    try:
        lines = (home / ".env").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return names
    for line in lines.splitlines():
        found = re.match(
            r"\s*(?:export\s+)?((?:HERMES_ORACLE_|OCI_)[A-Z0-9_]+|HERMES_HOST_ID|TNS_ADMIN)\s*=",
            line,
        )
        if found and found.group(1) not in names:
            names.append(found.group(1))
    return sorted(names)


def tns_alias(wallet: str, alias: str) -> str:
    """The connect descriptor tnsnames.ora of *wallet* gives *alias*, or ""."""
    try:
        text = (Path(wallet) / "tnsnames.ora").read_text(
            encoding="utf-8", errors="replace"
        )
    except OSError:
        return ""
    found = re.search(
        rf"(?im)^[ \t]*{re.escape(alias)}[ \t]*=[ \t]*(\(.*?)(?=^[ \t]*[\w.\-]+[ \t]*=|\Z)",
        text,
        re.S,
    )
    return " ".join(found.group(1).split()) if found else ""


def dsn_facts(dsn: Any, wallet: str = "") -> dict[str, Any]:
    """What a report says of a connection string: its form, the service
    lane, whether it retries, and short hashes of the database and host it
    names. The string itself, and no name in it, is passed on."""
    text = dsn.strip() if isinstance(dsn, str) else ""
    state = secret_state(text)
    if state != "set":
        return {"state": state}
    out: dict[str, Any] = {"state": "set"}
    described = text
    if text.startswith("("):
        out["form"] = "descriptor"
    elif "/" in text or ":" in text:
        out["form"] = "easy connect"
    else:
        out["form"] = "alias"
        described = tns_alias(wallet, text) if wallet else ""
        out["alias_resolved"] = bool(described)
        described = described or text
    service = host = ""
    if described.startswith("("):
        found = re.search(r"(?i)service_name\s*=\s*([^)\s]+)", described)
        service = found.group(1) if found else ""
        found = re.search(r"(?i)\bhost\s*=\s*([^)\s]+)", described)
        host = found.group(1) if found else ""
        found = re.search(r"(?i)protocol\s*=\s*(tcps?)\b", described)
        if found:
            out["protocol"] = found.group(1).lower()
        for key in ("retry_count", "retry_delay"):
            found = re.search(rf"(?i)\(\s*{key}\s*=\s*(\d+)\s*\)", described)
            if found:
                out[key] = int(found.group(1))
    elif out["form"] == "easy connect":
        found = re.match(r"(?i)(?:(tcps?)://)?([^:/?]+)(?::\d+)?/([^?\s]+)", text)
        if found:
            if found.group(1):
                out["protocol"] = found.group(1).lower()
            host, service = found.group(2), found.group(3)
    else:
        service = described
    label = service.split(".")[0].lower()
    lane = next((x for x in _LANES if label.endswith("_" + x)), "")
    database = label[: -len(lane) - 1] if lane else label
    out["lane"] = lane or None
    # The provider never connects to the high lane: it reads it as low.
    if lane == "high":
        out["lane_used"] = "low"
    out["database"] = short_hash(database)
    out["host"] = short_hash(host)
    return out


def _settings(plugin: Any, home: Path, public: bool) -> dict[str, Any]:
    wallet = _wallet_dir(home)
    credentials = {name: secret_state(_secret(plugin, name)) for name in _SECRETS}
    out: dict[str, Any] = {
        "credentials": credentials,
        "connection": dsn_facts(_secret(plugin, "OCI_DB_DSN"), wallet),
        "wallet": _wallet_facts(wallet, credentials["OCI_WALLET_PASSWORD"], public),
        "env_file": _env_file_names(home),
    }
    # The user's name is a short word on most databases, so its hash alone
    # could be looked up: it is hashed together with the database's.
    user = _secret(plugin, "OCI_DB_USER")
    out["database_user"] = (
        short_hash(f"{out['connection'].get('database')}/{user}") if user else None
    )
    values: dict[str, Any] = {}
    for name in sorted(getattr(plugin, "_SETTING_KEYS", {})):
        value = plugin._setting(name)
        source = plugin._setting_source(name) or "default"
        if not value:
            shown = None
        elif name == "OCI_WALLET_LOCATION":
            shown = "set" if public else value[:200]
        else:
            # Numbers, switches and names. A value of any other shape is in
            # the wrong field, and is said to be set and not shown.
            shown = value if _SETTING_VALUE_RE.fullmatch(value) else "set, not shown"
        values[name] = {"value": shown, "source": source}
    out["values"] = values
    for name in ("HERMES_HOST_ID", "TNS_ADMIN"):
        out.setdefault("host_variables", {})[name] = (
            "set" if (os.environ.get(name) or "").strip() else "unset"
        )
    raw_model, used_model = _model_name(plugin)
    out["in_force"] = {
        "table": _table_name(plugin).upper(),
        "model": used_model,
        "model_as_set_differs": raw_model != used_model,
        "embed_window_chars": _int(getattr(plugin, "_EMBED_TEXT_CHARS", None)),
        "schema_policy": (plugin._setting("HERMES_ORACLE_SCHEMA_POLICY") or "").upper()
        or "CREATE_MISSING",
        "scope_mode": (plugin._setting("HERMES_ORACLE_SCOPE_MODE") or "off").lower(),
    }
    out["in_force"].update(_tuning(plugin))
    return out


def _tuning(plugin: Any) -> dict[str, Any]:
    """The limits and switches the provider computes from its settings, as
    numbers, words and lists of words."""
    out: dict[str, Any] = {}
    try:
        tuning = plugin._read_tuning()
    except Exception:  # noqa: BLE001
        return out
    for key, value in sorted(tuning.items()):
        if isinstance(value, (frozenset, set, tuple, list)):
            out[key] = sorted(x for x in value if _word(x))
        elif isinstance(value, bool) or value is None:
            out[key] = value
        elif isinstance(value, (int, float)):
            out[key] = value
        elif _word(value):
            out[key] = value
    try:
        listing = plugin._no_memory_list()
        out["no_memory_platforms"] = sorted(x for x in listing[0] if _word(x))
        out["no_memory_list_valid"] = not listing[1]
    except Exception:  # noqa: BLE001
        pass
    return out


def _wallet_dir(home: Path) -> str:
    try:
        return str(_common().wallet_dir(home) or "")
    except Exception:  # noqa: BLE001
        return ""


def _wallet_facts(wallet: str, password_state: str, public: bool) -> dict[str, Any]:
    out: dict[str, Any] = {"found": bool(wallet)}
    if not wallet:
        return out
    if not public:
        out["location"] = wallet
    files = [name for name in _WALLET_FILES if (Path(wallet) / name).is_file()]
    out["files"] = files
    # Thin mode reads ewallet.pem, which is encrypted: without the password
    # the driver asks for a pass phrase where nobody can answer.
    out["pem_without_password"] = "ewallet.pem" in files and password_state != "set"
    return out


# -- how the plugin is installed ----------------------------------------------


def _git_dir(root: Path) -> Path | None:
    marker = root / ".git"
    if marker.is_dir():
        return marker
    if marker.is_file():
        line = _first_line(marker)
        if line.startswith("gitdir:"):
            target = Path(line[7:].strip())
            return target if target.is_absolute() else (root / target).resolve()
    return None


def git_head(root: Path) -> tuple[str | None, str | None]:
    """(commit, branch) of the checkout at *root*, read from its files. The
    branch is None for a detached head; both are None without a checkout."""
    git = _git_dir(root)
    if git is None:
        return None, None
    head = _first_line(git / "HEAD")
    if _SHA_RE.fullmatch(head):
        return head, None
    if not head.startswith("ref:"):
        return None, None
    ref = head[4:].strip()
    branch = ref[len("refs/heads/") :] if ref.startswith("refs/heads/") else ref
    common = git
    pointer = _first_line(git / "commondir")
    if pointer:
        common = (git / pointer).resolve()
    for base in (git, common):
        value = _first_line(base / ref)
        if _SHA_RE.fullmatch(value):
            return value, _word(branch)
    try:
        packed = (common / "packed-refs").read_text(encoding="utf-8", errors="replace")
    except OSError:
        packed = ""
    for line in packed.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1] == ref and _SHA_RE.fullmatch(parts[0]):
            return parts[0], _word(branch)
    return None, _word(branch)


def _git_executable(home: Path) -> str | None:
    found = shutil.which("git")
    if found:
        return found
    # Hermes brings its own git where the system has none (Windows).
    for pattern in ("tools/git-*/cmd/git.exe", "tools/git-*/bin/git"):
        for candidate in sorted(home.glob(pattern), reverse=True):
            if candidate.is_file():
                return str(candidate)
    return None


def _local_changes(root: Path, home: Path) -> int | None:
    """How many paths of the checkout differ from its commit, or None when
    that cannot be told (no git program, not a checkout, git refuses)."""
    if _git_dir(root) is None:
        return None
    git = _git_executable(home)
    if not git:
        return None
    try:
        done = subprocess.run(  # nosec B603 - fixed arguments, the plugin's own folder
            [git, "-C", str(root), "status", "--porcelain"],
            capture_output=True,
            timeout=15,
            check=False,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return len([line for line in done.stdout.splitlines() if line.strip()])


def _manifest_field(root: Path, key: str) -> str:
    """A top-level text field of plugin.yaml, read without a YAML parser."""
    try:
        text = (root / "plugin.yaml").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    found = re.search(rf"(?m)^{re.escape(key)}:[ \t]*(.+?)[ \t]*$", text)
    return found.group(1).strip().strip("\"'") if found else ""


def _plugin_names(plugin: Any) -> tuple[str, ...]:
    """The names Hermes's configuration may know the plugin by: its folder,
    then its id. The install record and the desktop copy go by the folder
    alone: a clone outside the plugins folder has neither."""
    folder = Path(plugin.__file__).resolve().parent.name
    own = getattr(plugin, "_PLUGIN_ID", None)
    return tuple(dict.fromkeys(n for n in (folder, own) if isinstance(n, str) and n))


def _install_record(home: Path, root: Path) -> dict[str, Any]:
    """What Hermes recorded when it installed the plugin, and what follows
    from it for updates: a pinned commit never moves; an install with an
    update_url follows the release feed; any other follows the head of the
    source's default branch."""
    head, _branch = git_head(root)
    data = _read_json(home / "plugins" / ".install-metadata.json")
    row = data.get(root.name) if isinstance(data, dict) else None
    manifest_url = _manifest_field(root, "update_url")
    if not isinstance(row, dict):
        return {
            "recorded": False,
            "follows": "self-cloned checkout" if head else "hand copy",
            "manifest_update_url": _repo_url(manifest_url),
        }
    revision = row.get("revision")
    revision = (
        revision if isinstance(revision, str) and _SHA_RE.fullmatch(revision) else None
    )
    saved_url = row.get("update_url") if isinstance(row.get("update_url"), str) else ""
    out: dict[str, Any] = {
        "recorded": True,
        "pinned": row.get("pinned") is True,
        "revision": revision,
        "revision_is_head": bool(head and revision and head == revision),
        "source": _repo_url(row.get("source")),
        "update_url": _repo_url(saved_url),
        "manifest_update_url": _repo_url(manifest_url),
        # Hermes refuses every update while the two differ, until somebody
        # runs `hermes plugins trust-update-url`.
        "update_url_matches_manifest": (saved_url or "") == (manifest_url or ""),
    }
    if not head:
        out["follows"] = "record without a checkout"
    elif isinstance(row.get("catalog"), dict) or row.get("catalog_name"):
        out["follows"] = "catalog"
    elif out["pinned"]:
        out["follows"] = "pinned commit"
    elif saved_url:
        out["follows"] = "release feed"
    else:
        out["follows"] = "branch head"
    return out


def _hermes_facts() -> dict[str, Any]:
    """The Hermes this interpreter runs: its release and its commit. The
    release is asked of Hermes itself where it can say (it derives it from
    its checkout, and the installed package's number can lag behind that);
    the package's number stands in on a Hermes that cannot."""
    out: dict[str, Any] = {"version": None, "commit": None}
    try:
        spec = importlib.util.find_spec("hermes_cli")
    except Exception:  # noqa: BLE001
        spec = None
    if spec is None or not spec.origin:
        out["note"] = "not read: this interpreter is not the one Hermes runs on"
        return out
    try:
        from hermes_cli.version_info import get_version_info  # type: ignore[import-not-found]

        info = get_version_info()
        out["version"] = _version(str(getattr(info, "base_version", "") or ""))
        commit = getattr(info, "commit", None)
        if isinstance(commit, str) and _SHA_RE.fullmatch(commit):
            out["commit"] = commit
    except Exception:  # noqa: BLE001 - an older Hermes
        pass
    if out["version"] in (None, "unknown"):
        try:
            out["version"] = _version(importlib.metadata.version("hermes-agent"))
        except Exception:  # noqa: BLE001
            out["version"] = None
    if out["commit"] is None:
        try:
            out["commit"] = git_head(Path(spec.origin).resolve().parent.parent)[0]
        except Exception:  # noqa: BLE001
            pass
    return out


def _driver_facts() -> dict[str, Any]:
    try:
        import oracledb
    except Exception as exc:  # noqa: BLE001
        return {"imports": False, "error": type(exc).__name__}
    out: dict[str, Any] = {
        "imports": True,
        "version": _version(str(oracledb.__version__)),
    }
    try:
        out["thin"] = bool(oracledb.is_thin_mode())
    except Exception:  # noqa: BLE001
        pass
    return out


def _desktop_facts(home: Path, root: Path) -> dict[str, Any]:
    """The page the plugin ships and the copy this host's desktop app loads.
    A desktop app on another machine has a copy of its own, which only a
    report made on that machine can see."""
    shipped = root / "desktop" / "plugin.js"
    installed = home / "desktop-plugins" / root.name
    marker = _read_json(installed / ".hermes-package.json")
    out: dict[str, Any] = {
        "shipped": _file_hash(shipped),
        "installed": _file_hash(installed / "plugin.js"),
    }
    out["same"] = (
        out["shipped"] == out["installed"]
        if out["shipped"] and out["installed"]
        else None
    )
    if isinstance(marker, dict):
        out["installed_version"] = _version(marker.get("version"))
    return out


def host_id(plugin: Any) -> str:
    """The id this host's rows carry: the plugin's own, profile included."""
    for name in ("get_host_id", "_bare_host_id"):
        getter = getattr(plugin, name, None)
        if callable(getter):
            try:
                value = getter()
            except Exception:  # noqa: BLE001
                continue
            if _word(value):
                return str(value)
    return "hermes"


def _install(plugin: Any, home: Path, public: bool) -> dict[str, Any]:
    root = Path(plugin.__file__).resolve().parent
    head, branch = git_head(root)
    own = host_id(plugin)
    running = _version(str(getattr(plugin, "__version__", "")))
    on_disk = _version(_first_line(root / "VERSION"))
    out: dict[str, Any] = {
        # The code this process runs, and the files as they are now. An
        # update moves the files; a process that had loaded the provider
        # keeps running the code it loaded until it is restarted.
        "plugin_version": running,
        "version_file": on_disk,
        "restart_pending": bool(running and on_disk and running != on_disk),
        "manifest_version": _version(_manifest_field(root, "version")),
        "commit": head,
        "branch": branch,
        "local_changes": _local_changes(root, home),
        "under_home_plugins": root.parent == (home / "plugins").resolve(),
        "record": _install_record(home, root),
        "desktop": _desktop_facts(home, root),
        "hermes": _hermes_facts(),
        "python": _version(platform.python_version()),
        "driver": _driver_facts(),
        "os": {
            "system": _word(platform.system()),
            "release": _version(platform.release()),
            "machine": _word(platform.machine()),
        },
        "host_id": short_hash(own) if public else own,
    }
    try:
        profile = plugin._active_profile_name()
        out["profile"] = (
            (short_hash(profile) if public else _word(profile)) if profile else None
        )
    except Exception:  # noqa: BLE001
        pass
    if not public:
        out["path"] = str(root)
        out["home"] = str(home)
    return out


# -- Hermes -------------------------------------------------------------------


def _config(home: Path) -> dict[str, Any] | None:
    """The profile's config.yaml as a dict; {} when it cannot be read, and
    None when this interpreter has no YAML reader at all."""
    load = None
    for name in ("yaml", "hermes_yaml"):
        try:
            load = __import__(name).safe_load
            break
        except Exception:  # noqa: BLE001
            continue
    if load is None:
        return None
    try:
        data = load(
            (home / "config.yaml").read_text(encoding="utf-8", errors="replace")
        )
    except Exception:  # noqa: BLE001 - no file, or not YAML: nothing to state
        return {}
    return data if isinstance(data, dict) else {}


def _update_check(home: Path, names: tuple[str, ...]) -> dict[str, Any]:
    """What Hermes's own update check last said of the plugin."""
    folder = home / "plugin-update-checks"
    out: dict[str, Any] = {"last_run": None}
    try:
        out["last_run"] = _iso(float((folder / "last-run").read_text().strip()))
    except (OSError, ValueError):
        pass
    rows = _read_json(folder / "results.json")
    rows = rows.get("results") if isinstance(rows, dict) else rows
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or row.get("name") not in names:
            continue
        reason = row.get("reason") if isinstance(row.get("reason"), str) else ""
        kind = next(
            (
                known
                for known in (
                    "pinned",
                    "feed fetch failed",
                    "feed unparseable",
                    "ls-remote failed",
                    "no provenance",
                    "provenance drift",
                    "removed from catalog",
                )
                if reason.startswith(known)
            ),
            "other" if reason else None,
        )
        latest = row.get("latest")
        out["result"] = {
            "class": _word(row.get("class")),
            "update_available": (
                row.get("update_available")
                if isinstance(row.get("update_available"), bool)
                else None
            ),
            "needs_fixing": bool(row.get("needs_fixing")),
            "reason": kind,
            "latest": latest if isinstance(latest, str) and _version(latest) else None,
        }
        break
    return out


def _hermes(plugin: Any, home: Path) -> dict[str, Any]:
    names = _plugin_names(plugin)
    out: dict[str, Any] = {"update_check": _update_check(home, names)}
    config = _config(home)
    if config is None:
        out["config"] = "not read: no YAML parser in this interpreter"
        return out
    memory = config.get("memory") if isinstance(config.get("memory"), dict) else {}
    plugins = config.get("plugins") if isinstance(config.get("plugins"), dict) else {}
    enabled = plugins.get("enabled") if isinstance(plugins.get("enabled"), list) else []
    hours = plugins.get("auto_update_check_hours", 24)
    entries = plugins.get("entries") if isinstance(plugins.get("entries"), dict) else {}
    entry = entries.get(getattr(plugin, "_PLUGIN_ID", "oracle"))
    saved = entry.get("settings") if isinstance(entry, dict) else None
    out["config"] = {
        "memory_provider": _word(memory.get("provider")),
        "memory_enabled": bool(memory.get("memory_enabled", False)),
        "user_profile_enabled": bool(memory.get("user_profile_enabled", False)),
        "plugin_enabled": any(name in enabled for name in names),
        "isolation": _word(plugins.get("isolation")) or "in_process",
        # Unattended updates: on unless the profile turned them off.
        "auto_apply": plugins.get("auto_apply", True) is not False,
        "auto_update_check_hours": hours if isinstance(hours, (int, float)) else 24,
        "options_page_fields": sorted(
            key for key in (saved if isinstance(saved, dict) else {}) if _word(key)
        ),
    }
    return out


# -- the database -------------------------------------------------------------


def hosts_ddl(table: str) -> str:
    """CREATE TABLE for the reports of the hosts of memory table *table*:
    one row a host id, replaced each time that host stores its report. No
    statement that reads memory names this table, so no report is in a search
    or a recall. INSTALL.md lists the same statement."""
    hosts = f"{table}{HOSTS_SUFFIX}"
    return (
        f"CREATE TABLE {hosts} (\n"
        "    host_id VARCHAR2(128) NOT NULL,\n"
        "    updated_at TIMESTAMP(6) DEFAULT SYSTIMESTAMP NOT NULL,\n"
        "    plugin_version VARCHAR2(64),\n"
        "    report CLOB,\n"
        f"    CONSTRAINT {hosts}_PK PRIMARY KEY (host_id),\n"
        f"    CONSTRAINT {hosts}_JSON CHECK (report IS JSON)\n"
        ")"
    )


def _connect_kwargs(plugin: Any, home: Path) -> dict[str, Any]:
    """Arguments for a connection of the report's own: the provider's
    credentials and wallet, a connect that gives up in seconds, and none of
    the retries a connection string asks for (a wallet's descriptor retries
    for a minute before it says that the database is not there)."""
    user = _secret(plugin, "OCI_DB_USER") or "ADMIN"
    password = _secret(plugin, "OCI_DB_PASSWORD")
    dsn = _secret(plugin, "OCI_DB_DSN")
    if not password or not dsn:
        raise LookupError("OCI_DB_PASSWORD or OCI_DB_DSN is not set")
    dsn = re.sub(r"(?i)\(\s*retry_count\s*=\s*\d+\s*\)", "(RETRY_COUNT=0)", dsn)
    kwargs: dict[str, Any] = {
        "user": user,
        "password": password,
        "dsn": dsn,
        "tcp_connect_timeout": CONNECT_TIMEOUT_SECS,
    }
    wallet = _wallet_dir(home)
    if wallet:
        kwargs["config_dir"] = wallet
        kwargs["wallet_location"] = wallet
        wallet_password = _secret(plugin, "OCI_WALLET_PASSWORD")
        if wallet_password:
            kwargs["wallet_password"] = wallet_password
    return kwargs


@contextlib.contextmanager
def direct_connection(plugin: Any, home: Path) -> Iterator[Any]:
    """A connection of the report's own, closed when the block ends. No
    provider is started for it: a provider's start creates what the schema
    lacks, and a report must leave the database as it found it."""
    import oracledb

    conn = oracledb.connect(**_connect_kwargs(plugin, home))
    try:
        yield conn
    finally:
        with contextlib.suppress(Exception):
            conn.close()


def _opener(plugin: Any, home: Path, provider: Any) -> Callable[[], Any]:
    """How the report gets a connection: from the pool of a live provider,
    else by connecting itself."""
    if provider is not None and getattr(provider, "_pool", None) is not None:
        return provider._acquire_checked
    return lambda: direct_connection(plugin, home)


def _fetch(conn: Any, sql: str, binds: dict[str, Any] | None = None) -> list[Any]:
    with conn.cursor() as cur:
        cur.execute(sql, binds or {})
        rows = cur.fetchall()
    return list(rows) if isinstance(rows, (list, tuple)) else []


def _ask(conn: Any, out: dict[str, Any], key: str, work: Callable[[], Any]) -> None:
    """Put the answer of one read under *key*, or the error it ended in."""
    try:
        out[key] = work()
    except Exception as exc:  # noqa: BLE001 - each read stands for itself
        out[key] = {"error": error_name(exc)}


def _exists(conn: Any, table: str) -> bool:
    try:
        _fetch(
            conn, f"SELECT /*+ NO_PARALLEL */ 1 FROM {table} WHERE 1 = 0"
        )  # nosec B608
        return True
    except Exception as exc:  # noqa: BLE001
        if "ORA-00942" in str(exc):
            return False
        raise


def _count(conn: Any, table: str) -> int | None:
    rows = _fetch(
        conn, f"SELECT /*+ NO_PARALLEL */ COUNT(*) FROM {table}"
    )  # nosec B608
    return _int(rows[0][0]) if rows and rows[0] else None


def _identity(conn: Any) -> dict[str, Any]:
    rows = _fetch(
        conn,
        "SELECT SYS_CONTEXT('USERENV', 'DB_UNIQUE_NAME'), SYS_CONTEXT('USERENV', 'CON_NAME'), "
        "SYS_CONTEXT('USERENV', 'SERVICE_NAME'), SYS_CONTEXT('USERENV', 'CURRENT_SCHEMA') FROM DUAL",
    )
    row = rows[0] if rows and len(rows[0]) == 4 else (None, None, None, None)
    name, container, service, schema = (x if isinstance(x, str) else "" for x in row)
    label = service.split(".")[0].lower()
    return {
        # The same on every host that is connected to this database, however
        # its connection string is written.
        "database": short_hash(f"{name}/{container}") if name or container else None,
        "schema": short_hash(f"{name}/{container}/{schema}") if schema else None,
        "lane": next((x for x in _LANES if label.endswith("_" + x)), None),
    }


def _model(conn: Any, model: str, window: int) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not re.fullmatch(r"[A-Za-z0-9_]+", model or ""):
        return {"error": "no usable model name"}
    _ask(
        conn,
        out,
        "in_own_schema",
        lambda: bool(
            _int(
                _fetch(
                    conn,
                    "SELECT COUNT(*) FROM user_mining_models WHERE model_name = UPPER(:m)",
                    {"m": model},
                )[0][0]
            )
        ),
    )
    _ask(
        conn,
        out,
        "dimensions",
        lambda: _int(
            _fetch(
                conn,
                f"SELECT VECTOR_DIMENSION_COUNT(VECTOR_EMBEDDING({model} USING 'probe' AS DATA)) "  # nosec B608
                "FROM DUAL",
            )[0][0]
        ),
    )
    # One window of dense text (ids, paths, numbers run at about three
    # characters a token). A model that cuts its input answers; one that
    # refuses input past its limit ends in ORA-54401, and every write of
    # such a row then costs a second, shorter call.
    dense = ("id-4f2a9c /var/lib/x1 2026-01-01T00:00:00Z 3.14159 " * 200)[
        : max(100, min(8000, window or 1200))
    ]

    def long_input() -> str:
        try:
            _fetch(
                conn,
                f"SELECT VECTOR_DIMENSION_COUNT(VECTOR_EMBEDDING({model} USING :t AS DATA)) FROM DUAL",  # nosec B608
                {"t": dense},
            )
            return "accepted"
        except Exception as exc:  # noqa: BLE001
            if "ORA-54401" in str(exc):
                return "refused"
            raise

    if isinstance(out.get("dimensions"), int):
        _ask(conn, out, "one_window_of_dense_text", long_input)
    return out


def _row_groups(conn: Any, table: str) -> dict[str, Any]:
    rows = _fetch(
        conn,
        "SELECT /*+ NO_PARALLEL */ NVL(role, 'fact'), JSON_VALUE(metadata, '$.kind'), COUNT(*), "
        "SUM(CASE WHEN embedding IS NULL THEN 1 ELSE 0 END), MAX(created_at) "
        f"FROM {table} GROUP BY NVL(role, 'fact'), JSON_VALUE(metadata, '$.kind')",  # nosec B608
    )
    groups = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 5:
            continue
        groups.append(
            {
                "role": _word(row[0], 64) or "other",
                "kind": _word(row[1], 64),
                "rows": _int(row[2]) or 0,
                "no_embedding": _int(row[3]) or 0,
                "newest": _iso(row[4]),
            }
        )
    groups.sort(key=lambda g: (-g["rows"], g["role"], g["kind"] or ""))
    return {"total": sum(g["rows"] for g in groups), "groups": groups[:40]}


def _long_rows(conn: Any, table: str, window: int, parts: bool) -> dict[str, Any]:
    rows = _fetch(
        conn,
        "SELECT /*+ NO_PARALLEL */ COUNT(*) "
        f"FROM {table} WHERE embedding IS NOT NULL AND NVL(role, 'fact') <> 'skill' "  # nosec B608
        "AND DBMS_LOB.GETLENGTH(content) > :w",
        {"w": window},
    )
    out: dict[str, Any] = {"window": window, "longer_than_window": _int(rows[0][0])}
    if parts:
        rows = _fetch(
            conn,
            f"SELECT /*+ NO_PARALLEL */ COUNT(DISTINCT memory_id) FROM {table}_PARTS",  # nosec B608
        )
        out["with_later_windows"] = _int(rows[0][0])
    return out


def _indexes(conn: Any, table: str) -> list[dict[str, Any]]:
    upper = table.upper()
    rows = _fetch(
        conn,
        "SELECT table_name, index_name, index_type, status, domidx_status, domidx_opstatus "
        "FROM user_indexes WHERE table_name IN (:a, :b, :c, :d) AND index_type <> 'LOB' "
        "ORDER BY table_name, index_name",
        {
            "a": upper,
            "b": upper + "_PARTS",
            "c": upper + "_TRASH",
            "d": upper + HOSTS_SUFFIX,
        },
    )
    out = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 6:
            continue
        out.append(
            {
                "table": _word(row[0]),
                "name": _word(row[1]),
                "type": _version(row[2]) if isinstance(row[2], str) else None,
                "status": _word(row[3]),
                "domain_status": _word(row[4]),
                "domain_op_status": _word(row[5]),
            }
        )
    return out[:60]


def _columns(conn: Any, plugin: Any, table: str) -> dict[str, Any]:
    rows = _fetch(
        conn,
        "SELECT column_name FROM user_tab_columns WHERE table_name = UPPER(:t)",
        {"t": table},
    )
    have = {row[0].upper() for row in rows if row and isinstance(row[0], str)}
    ddl = getattr(plugin, "TABLE_DDL", "")
    want = [
        name.upper()
        for name in re.findall(
            r"(?m)^\s{4}(\w+)\s", ddl if isinstance(ddl, str) else ""
        )
    ]
    return {
        "count": len(have),
        "missing": sorted(name for name in want if name not in have),
        "scope_column": "SCOPE_ID" in have,
    }


def _database(
    plugin: Any, home: Path, provider: Any, opener: Callable[[], Any] | None
) -> dict[str, Any]:
    out: dict[str, Any] = {"reached": False}
    table = _table_name(plugin, provider)
    model = _model_name(plugin)[1]
    window = _int(getattr(plugin, "_EMBED_TEXT_CHARS", None)) or 1200
    opener = opener or _opener(plugin, home, provider)
    out["through"] = (
        "the provider's pool"
        if provider is not None and getattr(provider, "_pool", None) is not None
        else "a connection of the report's own"
    )
    started = time.monotonic()
    try:
        manager = opener()
        conn = manager.__enter__()
    except Exception as exc:  # noqa: BLE001 - not reached is a finding
        out["error"] = error_name(exc)
        out["seconds"] = round(time.monotonic() - started, 1)
        return out
    try:
        out["reached"] = True
        out["connect_seconds"] = round(time.monotonic() - started, 1)
        with contextlib.suppress(Exception):
            conn.call_timeout = QUERY_TIMEOUT_MS
        version = getattr(conn, "version", None)
        out["version"] = _version(version) if isinstance(version, str) else None
        _ask(conn, out, "identity", lambda: _identity(conn))
        _ask(conn, out, "model", lambda: _model(conn, model, window))
        tables: dict[str, Any] = {}
        out["tables"] = tables
        names = {
            "memory": table,
            "parts": table + "_PARTS",
            "trash": table + "_TRASH",
            "hosts": table + HOSTS_SUFFIX,
        }
        there: dict[str, bool] = {}
        for key, name in names.items():
            try:
                there[key] = _exists(conn, name)
                tables[key] = {"exists": there[key]}
            except Exception as exc:  # noqa: BLE001
                there[key] = False
                tables[key] = {"error": error_name(exc)}
        for key in ("parts", "trash", "hosts"):
            if there.get(key):
                _ask(conn, tables[key], "rows", lambda k=key: _count(conn, names[k]))
        if there.get("memory"):
            memory = tables["memory"]
            _ask(conn, memory, "columns", lambda: _columns(conn, plugin, table))
            _ask(conn, memory, "rows", lambda: _row_groups(conn, table))
            _ask(
                conn,
                memory,
                "long_rows",
                lambda: _long_rows(conn, table, window, there.get("parts", False)),
            )
        _ask(conn, out, "indexes", lambda: _indexes(conn, table))
        out["seconds"] = round(time.monotonic() - started, 1)
    finally:
        with contextlib.suppress(Exception):
            manager.__exit__(None, None, None)
    return out


# -- a running provider -------------------------------------------------------


def _running(plugin: Any, home: Path, provider: Any) -> dict[str, Any]:
    """The counts a provider keeps. Of a live provider when the report is
    made inside one; otherwise only what is on disk: the store of rows that
    wait to be written again."""
    out: dict[str, Any] = {"provider": "live" if provider is not None else "none"}
    if provider is None:
        blank = plugin.OracleMemoryProvider()
        blank._hermes_home = home
        try:
            backlog = blank._backlog_health()
        except Exception as exc:  # noqa: BLE001
            backlog = {"error": error_name(exc)}
        out["write_backlog"] = _plain(backlog)
        return out
    health = provider.health()
    error = health.get("init_error")
    warnings = health.get("schema_warnings")
    warnings = warnings if isinstance(warnings, list) else []
    out.update(
        {
            "pool": bool(health.get("pool")),
            "pool_holders": _int(health.get("pool_holders")),
            "rows_capped": _int(health.get("rows")),
            "last_write": _word(health.get("last_write"), 40),
            "init_error": {
                "set": bool(error),
                "codes": _codes(error),
            },
            "schema_warnings": {
                "count": len(warnings),
                "codes": sorted({c for w in warnings for c in _codes(w)}),
            },
            "vector_index": _word(health.get("vector_index"), 32),
            "scope": _word(health.get("scope"), 16),
            "write_drops": _plain(health.get("write_drops")),
            "write_failures": _int(health.get("write_failures")),
            "write_backlog": _plain(health.get("write_backlog")),
        }
    )
    return out


def _plain(value: Any) -> Any:
    """A dict of counts and short words, as a report may hold it."""
    if not isinstance(value, dict):
        return None
    out: dict[str, Any] = {}
    for key, item in value.items():
        if not _word(key, 48):
            continue
        if isinstance(item, bool) or item is None:
            out[key] = item
        elif isinstance(item, (int, float)):
            out[key] = item
        elif isinstance(item, str):
            out[key] = (
                item if _word(item, 48) else {"codes": _codes(item)} if item else ""
            )
        elif isinstance(item, dict):
            out[key] = _plain(item)
    return out


# -- the log ------------------------------------------------------------------


def _log_tail(home: Path) -> Iterator[str]:
    """The lines of the newest LOG_BYTES of the agent log, oldest file
    first. Rotated files are agent.log.1, agent.log.2, ..."""
    folder = home / "logs"
    files = [folder / "agent.log"] + [folder / f"agent.log.{n}" for n in range(1, 6)]
    left = LOG_BYTES
    chosen: list[tuple[Path, int]] = []
    for path in files:
        try:
            size = path.stat().st_size
        except OSError:
            continue
        take = min(size, left)
        if take <= 0:
            break
        chosen.append((path, size - take))
        left -= take
    for path, offset in reversed(chosen):
        try:
            with path.open("rb") as handle:
                handle.seek(offset)
                if offset:
                    handle.readline()  # the rest of a line that was cut
                for raw in handle:
                    yield raw.decode("utf-8", errors="replace")
        except OSError:
            continue


def _log(home: Path) -> dict[str, Any]:
    """Counts over the plugin's own lines of the agent log: by level, by
    error code and day, by how a warning begins. No line is copied."""
    levels: dict[str, int] = {}
    codes: dict[str, dict[str, int]] = {}
    beginnings: dict[str, int] = {}
    ready = {"count": 0, "last": None}
    first = last = None
    lines = 0
    for line in _log_tail(home):
        found = _LOG_LINE_RE.match(line)
        if not found:
            continue
        day, clock, level, logger, message = found.groups()
        first = first or day
        last = day
        if "oracle" not in logger.lower():
            continue
        lines += 1
        levels[level] = levels.get(level, 0) + 1
        if "memory pool ready" in message:
            ready["count"] += 1
            ready["last"] = f"{day}T{clock}"
        for code in set(_CODE_RE.findall(message)):
            per_day = codes.setdefault(code, {})
            per_day[day] = per_day.get(day, 0) + 1
        if level in ("WARNING", "ERROR", "CRITICAL"):
            begin = next((b for b in _LOG_BEGINNINGS if message.startswith(b)), "other")
            beginnings[begin] = beginnings.get(begin, 0) + 1
    return {
        "from": first,
        "to": last,
        "plugin_lines": lines,
        "levels": {k: levels[k] for k in sorted(levels) if _word(k, 12)},
        "pool_ready": ready,
        "codes": {
            code: {
                "total": sum(days.values()),
                "by_day": {d: days[d] for d in sorted(days)[-LOG_DAYS:]},
            }
            for code, days in sorted(codes.items())
        },
        "warnings_by_beginning": {k: beginnings[k] for k in sorted(beginnings)},
    }


# -- the report ---------------------------------------------------------------


def build_report(
    plugin: Any,
    *,
    home: str | os.PathLike[str],
    provider: Any = None,
    opener: Callable[[], Any] | None = None,
    database: bool = True,
    public: bool = False,
) -> dict[str, Any]:
    """The report as a dict that json.dumps takes. *provider*: a live
    provider of this process, whose pool and counts are then read; without
    one the report connects by itself. *public*: no host name, user name or
    path."""
    home_path = Path(home)
    report: dict[str, Any] = {
        "format": FORMAT,
        "made_at": _iso(time.time()),
        "public": bool(public),
        "install": _section(lambda: _install(plugin, home_path, public)),
        "settings": _section(lambda: _settings(plugin, home_path, public)),
        "hermes": _section(lambda: _hermes(plugin, home_path)),
        "database": (
            _section(lambda: _database(plugin, home_path, provider, opener))
            if database
            else {"reached": False, "skipped": True}
        ),
        "running": _section(lambda: _running(plugin, home_path, provider)),
        "log": _section(lambda: _log(home_path)),
    }
    return report


def summary_lines(report: dict[str, Any]) -> list[str]:
    """The report in some twenty lines, for a terminal."""

    def at(*keys: str, default: Any = None) -> Any:
        value: Any = report
        for key in keys:
            value = value.get(key) if isinstance(value, dict) else None
        return default if value is None else value

    record = at("install", "record", default={})
    lines = [
        f"plugin: {at('install', 'plugin_version', default='?')}"
        + (
            f" running, {at('install', 'version_file')} on disk (restart the gateway to load it),"
            if at("install", "restart_pending")
            else ""
        )
        + f" at {(at('install', 'commit') or 'no checkout')[:12]}"
        + (
            f", {at('install', 'local_changes')} local change(s)"
            if at("install", "local_changes")
            else ""
        ),
        f"updates: follows {record.get('follows', '?')}"
        + (
            ""
            if record.get("update_url_matches_manifest", True)
            else "; update_url differs from the manifest (hermes plugins trust-update-url)"
        ),
        f"hermes: {at('install', 'hermes', 'version', default='not read')}; "
        f"python {at('install', 'python', default='?')}; "
        f"driver {at('install', 'driver', 'version', default='missing')}",
        f"host id: {at('install', 'host_id', default='?')}",
    ]
    # Worded so that a terminal that masks what follows "password:" or
    # "credentials:" still shows it.
    states = at("settings", "credentials", default={})
    wrong = [
        f"{name} is {state}"
        for name, state in sorted(states.items())
        if state == "placeholder"
        or (state == "unset" and name != "OCI_WALLET_PASSWORD")
    ]
    lines.append(
        "database settings: "
        + (
            "; ".join(wrong)
            if wrong
            else "user, password and connection string are set"
        )
    )
    force = at("settings", "in_force", default={})
    lines.append(
        f"in force: table {force.get('table')}, model {force.get('model')}, "
        f"window {force.get('embed_window_chars')}, parts {force.get('embed_parts')}, "
        f"scope {force.get('scope_mode')}, schema {force.get('schema_policy')}"
    )
    lines.append(f"capture: {', '.join(force.get('capture') or []) or 'none'}")
    database = at("database", default={})
    if database.get("skipped"):
        lines.append("database: not asked (--no-database)")
    elif not database.get("reached"):
        lines.append(f"database: NOT REACHED ({database.get('error', 'no reason')})")
    else:
        model = database.get("model") if isinstance(database.get("model"), dict) else {}
        lines.append(
            f"database: reached in {database.get('connect_seconds')} s, version {database.get('version')}, "
            f"id {at('database', 'identity', 'database')}"
        )
        lines.append(
            "model: "
            + (
                f"{model.get('dimensions')} dimensions"
                if isinstance(model.get("dimensions"), int)
                else f"NOT USABLE ({(model.get('dimensions') or {}).get('error', model.get('error', '?'))})"
            )
            + (
                f"; one window of dense text is {model.get('one_window_of_dense_text')}"
                if isinstance(model.get("one_window_of_dense_text"), str)
                else ""
            )
        )
        tables = (
            database.get("tables") if isinstance(database.get("tables"), dict) else {}
        )
        memory = tables.get("memory") if isinstance(tables.get("memory"), dict) else {}
        rows = memory.get("rows") if isinstance(memory.get("rows"), dict) else {}
        long_rows = (
            memory.get("long_rows") if isinstance(memory.get("long_rows"), dict) else {}
        )
        lines.append(
            "memory table: "
            + (
                f"{rows.get('total', '?')} rows"
                if memory.get("exists")
                else "NOT THERE"
            )
            + (
                f"; {long_rows.get('longer_than_window')} longer than the window"
                + (
                    f", {long_rows.get('with_later_windows')} with later windows"
                    if "with_later_windows" in long_rows
                    else ""
                )
                if isinstance(long_rows.get("longer_than_window"), int)
                else ""
            )
        )
        lines.append(
            "side tables: "
            + ", ".join(
                f"{key} {'there' if (tables.get(key) or {}).get('exists') else 'not there'}"
                for key in ("parts", "trash", "hosts")
            )
        )
    running = at("running", default={})
    if running.get("provider") == "live":
        lines.append(
            f"provider: pool {'open' if running.get('pool') else 'none'}, scope {running.get('scope')}, "
            f"write failures {running.get('write_failures')}, drops {running.get('write_drops')}"
        )
    backlog = running.get("write_backlog") if isinstance(running, dict) else None
    if isinstance(backlog, dict):
        lines.append(
            f"rows kept to be written again: {backlog.get('waiting', 0)} waiting, "
            f"{backlog.get('parked', 0)} parked"
        )
    log = at("log", default={})
    found = log.get("codes") if isinstance(log.get("codes"), dict) else {}
    lines.append(
        f"log {log.get('from')} to {log.get('to')}: {log.get('plugin_lines', 0)} lines of the plugin, "
        + (
            ", ".join(f"{code} x{found[code]['total']}" for code in list(found)[:8])
            or "no error code"
        )
    )
    return lines


def write_report(report: dict[str, Any], home: str | os.PathLike[str]) -> Path:
    """Write *report* under the Hermes home and return the file."""
    folder = Path(home) / REPORT_DIR
    folder.mkdir(parents=True, exist_ok=True)
    name = report.get("install", {}).get("host_id") or "host"
    stamp = (report.get("made_at") or "").replace(":", "").replace("-", "")
    path = folder / f"{_word(name) or 'host'}-{stamp or 'report'}.json"
    path.write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    with contextlib.suppress(OSError):
        path.chmod(0o600)
    return path


# -- the reports of the hosts of one database ---------------------------------


def store_report(
    conn: Any, table: str, report: dict[str, Any], *, policy: str = ""
) -> dict[str, Any]:
    """Keep *report* as the row of its host in <table>_HOSTS, replacing the
    one that host stored before. The table is created when it is missing,
    except under REQUIRE_EXISTING: the answer then carries the statement."""
    if report.get("public"):
        return {
            "stored": False,
            "why": "a public report names no host to store it under",
        }
    own = report.get("install", {}).get("host_id")
    if not _word(own):
        return {"stored": False, "why": "the report has no host id"}
    hosts = f"{table}{HOSTS_SUFFIX}"
    ddl = hosts_ddl(table.upper())
    if not _exists(conn, hosts):
        if (policy or "").upper() == "REQUIRE_EXISTING":
            return {
                "stored": False,
                "why": f"no table {hosts.upper()}, and HERMES_ORACLE_SCHEMA_POLICY=REQUIRE_EXISTING forbids creating it",
                "ddl": ddl,
            }
        try:
            with conn.cursor() as cur:
                cur.execute(ddl)
        except Exception as exc:  # noqa: BLE001
            if "ORA-00955" not in str(exc):  # another host made it meanwhile
                return {
                    "stored": False,
                    "why": f"{hosts.upper()} could not be created ({error_name(exc)})",
                    "ddl": ddl,
                }
    binds = {
        "h": own,
        "v": str(report.get("install", {}).get("plugin_version") or "")[:64],
        "r": json.dumps(report, sort_keys=True),
    }
    update = (
        f"UPDATE /*+ NO_PARALLEL */ {hosts} SET updated_at = SYSTIMESTAMP, plugin_version = :v, report = :r "  # nosec B608
        "WHERE host_id = :h"
    )
    insert = f"INSERT /*+ NO_PARALLEL */ INTO {hosts} (host_id, plugin_version, report) VALUES (:h, :v, :r)"  # nosec B608
    with conn.cursor() as cur:
        cur.execute(update, binds)
        if not _int(getattr(cur, "rowcount", 0)):
            try:
                cur.execute(insert, binds)
            except Exception as exc:  # noqa: BLE001
                if "ORA-00001" not in str(exc):  # the same host, twice at once
                    raise
                cur.execute(update, binds)
    conn.commit()
    return {"stored": True, "host_id": own, "table": hosts.upper()}


def fleet_reports(conn: Any, table: str) -> list[dict[str, Any]]:
    """The stored report of every host, by host id. A row whose text is not
    a report is listed with report None."""
    hosts = f"{table}{HOSTS_SUFFIX}"
    if not _exists(conn, hosts):
        return []
    rows = _fetch(
        conn,
        f"SELECT /*+ NO_PARALLEL */ host_id, updated_at, plugin_version, report FROM {hosts} ORDER BY host_id",  # nosec B608
    )
    out = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            continue
        # A column with an IS JSON check comes back as the object itself, as
        # its text or as a LOB, by the driver's version and the database's.
        report = row[3].read() if hasattr(row[3], "read") else row[3]
        if isinstance(report, (bytes, bytearray)):
            report = report.decode("utf-8", errors="replace")
        if isinstance(report, str):
            try:
                report = json.loads(report)
            except ValueError:
                report = None
        out.append(
            {
                "host_id": _word(row[0]) or "?",
                "updated_at": _iso(row[1]),
                "plugin_version": _version(row[2]) if isinstance(row[2], str) else None,
                "report": report if isinstance(report, dict) else None,
            }
        )
    return out


# What the table of hosts shows, and where each value is in a report.
_FLEET_COLUMNS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("plugin", ("install", "plugin_version")),
    ("on disk", ("install", "version_file")),
    ("commit", ("install", "commit")),
    ("follows", ("install", "record", "follows")),
    ("hermes", ("install", "hermes", "version")),
    ("window", ("settings", "in_force", "embed_window_chars")),
    ("parts", ("settings", "in_force", "embed_parts")),
    ("model", ("settings", "in_force", "model")),
    ("scope", ("settings", "in_force", "scope_mode")),
    ("schema", ("settings", "in_force", "schema_policy")),
    ("table", ("settings", "in_force", "table")),
)


def fleet_lines(entries: list[dict[str, Any]]) -> list[str]:
    """One line a host, and below them the columns in which the hosts
    differ. Hosts on one table must agree on window, parts and model: a
    vector another host wrote is read with this host's settings."""
    if not entries:
        return ["No host has stored a report in this database."]

    def cell(entry: dict[str, Any], path: tuple[str, ...]) -> str:
        value: Any = entry.get("report")
        for key in path:
            value = value.get(key) if isinstance(value, dict) else None
        if value is None:
            return "-"
        text = str(value)
        return text[:12] if path[-1] == "commit" else text[:24]

    header = ["host", "stored"] + [name for name, _path in _FLEET_COLUMNS]
    rows = [
        [entry["host_id"], (entry.get("updated_at") or "-")[:16]]
        + [cell(entry, path) for _name, path in _FLEET_COLUMNS]
        for entry in entries
    ]
    widths = [max(len(r[i]) for r in [header] + rows) for i in range(len(header))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(header, widths)).rstrip()]
    lines += [
        "  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip() for row in rows
    ]
    differ = [
        header[i] for i in range(2, len(header)) if len({row[i] for row in rows}) > 1
    ]
    lines.append("")
    lines.append(
        f"{len(entries)} host(s). "
        + (
            f"The hosts differ in: {', '.join(differ)}."
            if differ
            else "No column differs."
        )
    )
    waiting = [
        entry["host_id"]
        for entry in entries
        if isinstance(entry.get("report"), dict)
        and (entry["report"].get("install") or {}).get("restart_pending")
    ]
    if waiting:
        lines.append(
            "Updated on disk, running the older code until the gateway restarts: "
            + ", ".join(waiting)
            + "."
        )
    return lines


# -- a provider keeps its host's row current ----------------------------------


def _stamp_text(plugin: Any, provider: Any) -> str:
    root = Path(plugin.__file__).resolve().parent
    return " ".join(
        [
            str(getattr(plugin, "__version__", "")),
            git_head(root)[0] or "-",
            _table_name(plugin, provider).upper(),
            short_hash(getattr(provider, "_pool_fingerprint", "") or "-") or "-",
        ]
    )


def refresh_due(
    plugin: Any, provider: Any, home: Path, now: float | None = None
) -> bool:
    """Whether this host's stored report is due: none was stored from this
    home, the last is a day old, or it was made by another version, on
    another table or for another database."""
    stamp = home / REPORT_DIR / "last-store"
    try:
        age = (time.time() if now is None else now) - stamp.stat().st_mtime
        text = stamp.read_text(encoding="utf-8").strip()
    except OSError:
        return True
    return not 0 <= age < REFRESH_SECS or text != _stamp_text(plugin, provider)


def refresh(plugin: Any, provider: Any, home: str | os.PathLike[str]) -> str:
    """Store this host's report when it is due, through *provider*'s pool.
    Returns what was done, in a few words. For the provider's own use, on a
    background thread: nothing here raises."""
    home_path = Path(home)
    try:
        if not refresh_due(plugin, provider, home_path):
            return "not due"
        report = build_report(plugin, home=home_path, provider=provider)
        policy = getattr(provider, "_schema_policy", None) or ""
        with provider._acquire_checked() as conn:
            with contextlib.suppress(Exception):
                conn.call_timeout = QUERY_TIMEOUT_MS
            done = store_report(
                conn, _table_name(plugin, provider), report, policy=policy
            )
        # Stamped also when the database will not take the row (no table
        # under REQUIRE_EXISTING): asked again in a day, not at every start.
        folder = home_path / REPORT_DIR
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "last-store").write_text(
            _stamp_text(plugin, provider) + "\n", encoding="utf-8"
        )
        return "stored" if done.get("stored") else str(done.get("why") or "not stored")
    except Exception as exc:  # noqa: BLE001 - a report never breaks a session
        return f"not stored ({error_name(exc)})"


# -- the command --------------------------------------------------------------


_COMMON: Any = None


def _common() -> Any:
    """scripts/_common.py, loaded by path: this file is run as a script,
    loaded by the provider under another name, and imported by tests."""
    global _COMMON
    if _COMMON is None:
        name = "hermes_oracle_scripts_common"
        module = sys.modules.get(name)
        if module is None:
            spec = importlib.util.spec_from_file_location(
                name, Path(__file__).resolve().with_name("_common.py")
            )
            if spec is None or spec.loader is None:
                raise ImportError("scripts/_common.py is missing")
            module = importlib.util.module_from_spec(spec)
            sys.modules[name] = module
            try:
                spec.loader.exec_module(module)
            except BaseException:
                sys.modules.pop(name, None)
                raise
        _COMMON = module
    return _COMMON


def add_arguments(parser: argparse.ArgumentParser, *, env_file: bool = True) -> None:
    """The flags of the report, for this script and for `hermes oracle diag`."""
    if env_file:
        parser.add_argument(
            "--env-file",
            default=None,
            help="load OCI_DB_* settings from this KEY=VALUE file (default: environment only)",
        )
    parser.add_argument(
        "--stdout",
        action="store_true",
        help="print the report as JSON and write no file",
    )
    parser.add_argument(
        "--public",
        action="store_true",
        help="leave out the host name, the user name and every path",
    )
    parser.add_argument(
        "--no-database", action="store_true", help="do not connect to the database"
    )
    parser.add_argument(
        "--store",
        action="store_true",
        help="also keep the report in the database, as this host's row of <table>_HOSTS",
    )
    parser.add_argument(
        "--fleet",
        action="store_true",
        help="read the stored reports of every host of this database and compare them",
    )


def run(args: argparse.Namespace, plugin: Any, home: Path) -> int:
    """Make the report *args* ask for. *plugin*: the provider module."""
    out = sys.stdout
    if args.store and args.public:
        print(
            "--store keeps the report under its host id: not with --public.",
            file=sys.stderr,
        )
        return 2
    if args.fleet:
        try:
            with direct_connection(plugin, home) as conn:
                with contextlib.suppress(Exception):
                    conn.call_timeout = QUERY_TIMEOUT_MS
                entries = fleet_reports(conn, _table_name(plugin))
        except Exception as exc:  # noqa: BLE001
            print(
                f"The stored reports could not be read ({error_name(exc)}).",
                file=sys.stderr,
            )
            return 1
        if args.stdout:
            print(json.dumps(entries, indent=2, sort_keys=True), file=out)
        else:
            print("\n".join(fleet_lines(entries)), file=out)
        return 0
    try:
        report = build_report(
            plugin, home=home, database=not args.no_database, public=args.public
        )
    except Exception as exc:  # noqa: BLE001
        print(f"The report could not be made ({error_name(exc)}).", file=sys.stderr)
        return 2
    code = 0
    stored = None
    if args.store:
        try:
            with direct_connection(plugin, home) as conn:
                with contextlib.suppress(Exception):
                    conn.call_timeout = QUERY_TIMEOUT_MS
                stored = store_report(
                    conn,
                    _table_name(plugin),
                    report,
                    policy=plugin._setting("HERMES_ORACLE_SCHEMA_POLICY"),
                )
        except Exception as exc:  # noqa: BLE001
            stored = {
                "stored": False,
                "why": f"the database refused it ({error_name(exc)})",
            }
        code = 0 if stored.get("stored") else 1
    if args.stdout:
        print(json.dumps(report, indent=2, sort_keys=True), file=out)
        return code
    path = write_report(report, home)
    print("\n".join(summary_lines(report)), file=out)
    print(f"report: {path}", file=out)
    if stored is not None:
        if stored.get("stored"):
            print(f"stored: row {stored['host_id']} of {stored['table']}", file=out)
        else:
            print(f"NOT STORED: {stored.get('why')}", file=sys.stderr)
            if stored.get("ddl"):
                print("Create it: " + " ".join(stored["ddl"].split()), file=sys.stderr)
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Write one report about this host's Oracle memory deployment, safe to send.",
        epilog="Exit codes: 0 the report was made, 1 --store or --fleet could not be done, "
        "2 the report could not be made.",
    )
    add_arguments(parser)
    args = parser.parse_args(argv)
    common = _common()
    common.load_env(args.env_file)
    plugin = common.load_plugin()
    return run(args, plugin, Path(common.hermes_home()))


if __name__ == "__main__":
    sys.exit(main())
