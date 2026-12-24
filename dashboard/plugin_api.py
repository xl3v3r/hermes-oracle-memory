"""Backend routes of the memory view, mounted by Hermes under
/api/plugins/oracle/ while the plugin is enabled, behind the app's sign-in.

    GET /status          whether the view can be served here, and why not
    GET /graph           nodes and edges (limit, days)
    GET /row?id=...      one fact row with its text
    GET /diag            this host's diagnostic report (scripts/diag.py)

Every route only reads. The work is in memory_view.py next to this file;
this module finds the provider module Hermes already loaded, so the view
runs on the connection pool of the process, and answers a refusal or a
database error as data the page can show, never as a stack trace.

The handlers are plain functions: Hermes runs them on a worker thread, so a
slow statement never holds the gateway's event loop.
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
from pathlib import Path
from typing import Any

from fastapi import APIRouter

logger = logging.getLogger(__name__)

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parent
_VIEW_MODULE = "hermes_oracle_memory_view"

router = APIRouter()


def _view() -> Any:
    """memory_view.py, loaded once by path: Hermes imports this file on its
    own, not as part of a package."""
    cached = sys.modules.get(_VIEW_MODULE)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(
        _VIEW_MODULE, _HERE / "memory_view.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("cannot load memory_view.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[_VIEW_MODULE] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(_VIEW_MODULE, None)
        raise
    return module


def _plugin() -> Any:
    """The provider module. The copy Hermes loaded when there is one in this
    process (its pool and its registries are the live ones); else the
    plugin loaded by path, as the scripts load it."""
    init = _ROOT / "__init__.py"
    for module in list(sys.modules.values()):
        path = getattr(module, "__file__", None)
        if not path or not hasattr(module, "OracleMemoryProvider"):
            continue
        try:
            if Path(path).resolve() == init:
                return module
        except OSError:
            continue
    scripts = str(_ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    import _common  # type: ignore[import-not-found]

    return _common.load_plugin()


def _home() -> str:
    try:
        from hermes_constants import get_hermes_home  # type: ignore[import-not-found]

        return str(get_hermes_home())
    except Exception:
        return os.environ.get("HERMES_HOME") or str(Path.home() / ".hermes")


def _answer(work: Any) -> dict[str, Any]:
    """Run *work(view, plugin, provider)* and answer with its result, or with
    available: false and a reason the page can show."""
    view = _view()
    try:
        plugin = _plugin()
        provider = view.provider_for(plugin, _home())
        return {"available": True, **work(view, plugin, provider)}
    except view.Unavailable as refusal:
        return {"available": False, "reason": str(refusal)}
    except Exception as exc:
        logger.warning("memory view: %s", view.error_name(exc))
        return {
            "available": False,
            "reason": f"Oracle memory could not be read ({view.error_name(exc)}).",
        }


@router.get("/status")
def status() -> dict[str, Any]:
    return _answer(
        lambda view, plugin, provider: {
            "version": getattr(plugin, "__version__", ""),
            "default_limit": view.DEFAULT_LIMIT,
            "max_limit": view.MAX_LIMIT,
        }
    )


@router.get("/graph")
def graph(limit: int = 300, days: int = 0) -> dict[str, Any]:
    return _answer(
        lambda view, plugin, provider: view.graph(
            plugin, provider, limit=limit, days=days
        )
    )


@router.get("/row")
def row(id: str = "") -> dict[str, Any]:  # noqa: A002 - the query parameter's name
    def work(view: Any, plugin: Any, provider: Any) -> dict[str, Any]:
        found = view.row(plugin, provider, id)
        return {"found": found is not None, "row": found}

    return _answer(work)


@router.get("/diag")
def diag(database: bool = True) -> dict[str, Any]:
    """This host's diagnostic report, made in this process: on the pool of
    its provider when there is one, and all the same when there is none, for
    a database that cannot be reached is what such a report is asked for.
    Refused, like the view, on a host that keeps a memory per user."""
    view = _view()
    try:
        plugin = _plugin()
        refusal = view.scope_refusal(plugin)
        if refusal:
            return {"available": False, "reason": refusal}
        home = _home()
        try:
            provider = view.provider_for(plugin, home)
        except view.Unavailable:
            provider = None
        report = plugin._diag_module().build_report(
            plugin, home=home, provider=provider, database=bool(database)
        )
        return {"available": True, "report": report}
    except Exception as exc:
        logger.warning("diagnostic report: %s", view.error_name(exc))
        return {
            "available": False,
            "reason": f"The report could not be made ({view.error_name(exc)}).",
        }
