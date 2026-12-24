"""`hermes oracle ...`: the plugin's own commands in the Hermes CLI.

Hermes offers this door to the active memory provider. While it builds its
argument parser it imports this file alone, never the provider, and calls
register_cli(); `hermes oracle ...` then runs oracle_command(). Hermes has
loaded the profile's .env by then, so a command needs no --env-file.

    hermes oracle diag            write this host's diagnostic report, print a summary
    hermes oracle diag --store    also keep it in the database, as this host's row
    hermes oracle diag --fleet    compare the stored reports of every host

The work is scripts/diag.py, which is the same report from any shell. This
file adds no tool and no hook: it widens nothing an update has to ask for.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
# The name the provider loads the report module under, so one process holds
# one copy of it.
_DIAG_MODULE = "hermes_oracle_diag"


def _diag() -> Any:
    """scripts/diag.py, loaded by path: inside Hermes the top-level name
    `scripts` is the host's own package."""
    module = sys.modules.get(_DIAG_MODULE)
    if module is not None:
        return module
    spec = importlib.util.spec_from_file_location(
        _DIAG_MODULE, _HERE / "scripts" / "diag.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("scripts/diag.py is missing")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_DIAG_MODULE] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(_DIAG_MODULE, None)
        raise
    return module


def register_cli(parser: Any) -> None:
    """Build the argument tree of `hermes oracle`."""
    commands = parser.add_subparsers(dest="oracle_command", metavar="command")
    diag = commands.add_parser(
        "diag",
        help="write this host's diagnostic report, safe to send",
        description="One report about this host's Oracle memory deployment: how the plugin is "
        "installed, every setting in force, what the database holds and what the log counts. "
        "It holds no password, no connection string and no line of a log.",
    )
    _diag().add_arguments(diag, env_file=False)


def oracle_command(args: Any) -> None:
    """Run `hermes oracle <command>`. Ends the process with the command's
    exit code when that is not 0."""
    if getattr(args, "oracle_command", None) != "diag":
        print(
            "usage: hermes oracle diag [--stdout] [--public] [--no-database] [--store] [--fleet]"
        )
        raise SystemExit(2)
    diag = _diag()
    common = diag._common()
    common.load_env(None)
    code = diag.run(args, common.load_plugin(), Path(common.hermes_home()))
    if code:
        raise SystemExit(code)
