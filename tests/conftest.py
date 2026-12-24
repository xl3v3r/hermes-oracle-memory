import re as _re
import sys
import types
from unittest.mock import MagicMock
from dataclasses import dataclass

agent_mock = MagicMock()


class MemoryProvider:
    pass


@dataclass
class RecallStatus:
    provider_label: str
    count: int


# We need to construct actual modules for python to import them
agent_mod = types.ModuleType("agent")
agent_memory_provider_mod = types.ModuleType("agent.memory_provider")
agent_memory_provider_mod.MemoryProvider = MemoryProvider
agent_memory_provider_mod.RecallStatus = RecallStatus
agent_memory_provider_mod.is_trivial_prompt = MagicMock(return_value=False)
agent_mod.memory_provider = agent_memory_provider_mod

agent_secret_scope_mod = types.ModuleType("agent.secret_scope")
agent_secret_scope_mod.get_secret = MagicMock(return_value=None)
agent_mod.secret_scope = agent_secret_scope_mod

sys.modules["agent"] = agent_mod
sys.modules["agent.memory_provider"] = agent_memory_provider_mod
sys.modules["agent.secret_scope"] = agent_secret_scope_mod

tools_mod = types.ModuleType("tools")
tools_registry_mod = types.ModuleType("tools.registry")


class _ErrorStr(str):
    def __eq__(self, other):
        if other == "error":
            return True
        return super().__eq__(other)


tools_registry_mod.tool_error = MagicMock(
    side_effect=lambda msg, *args, **kwargs: _ErrorStr(f"error: {msg}")
)
tools_mod.registry = tools_registry_mod

sys.modules["tools"] = tools_mod
sys.modules["tools.registry"] = tools_registry_mod

if "oracledb" not in sys.modules:
    try:
        import oracledb  # noqa: F401
    except ImportError:
        sys.modules["oracledb"] = MagicMock()

if "oci" not in sys.modules:
    try:
        import oci  # noqa: F401
    except ImportError:
        sys.modules["oci"] = MagicMock()


# ---------------------------------------------------------------------------
# No unit test connects to a database. Database settings inherited from the
# calling shell are dropped, and the driver's connect functions refuse, so a
# test that forgets a mock fails instead of reaching whatever OCI_DB_* names.
# The opt-in live test (HERMES_ORACLE_LIVE_TESTS=1) keeps both.
# ---------------------------------------------------------------------------
import os as _os_env

_LIVE_TESTS = _os_env.environ.get("HERMES_ORACLE_LIVE_TESTS") == "1"
_DATABASE_SETTINGS = ("OCI_WALLET_LOCATION", "OCI_WALLET_PASSWORD", "TNS_ADMIN")


def _refuse_database(*_args, **_kwargs):
    raise AssertionError(
        "a unit test tried to connect to a database; mock the pool, or run the live test with "
        "HERMES_ORACLE_LIVE_TESTS=1"
    )


if not _LIVE_TESTS:
    for _name in list(_os_env.environ):
        if _name.startswith("OCI_DB_") or _name in _DATABASE_SETTINGS:
            del _os_env.environ[_name]
    _driver = sys.modules["oracledb"]
    for _fn in ("connect", "create_pool", "connect_async", "create_pool_async"):
        if not getattr(getattr(_driver, _fn, None), "_hom_no_database", False):
            _refuse_database._hom_no_database = True  # type: ignore[attr-defined]
            setattr(_driver, _fn, _refuse_database)


# ---------------------------------------------------------------------------
# An inherited HERMES_HOME is dropped for the whole run. The tests build their
# homes in the temp dir (patching Path.home or setting HERMES_HOME themselves),
# and a HERMES_HOME exported by the calling shell (the Hermes Desktop shell
# does) would override them. The value is kept for the link guard below.
#
# pytest imports this file as "conftest" and the tests import it again as
# "tests.conftest", so the value lives in one shared module, not per copy.
# ---------------------------------------------------------------------------
import os as _os
import tempfile as _tempfile
from pathlib import Path as _Path

_run_state = sys.modules.setdefault(
    "_hom_test_run_state", types.ModuleType("_hom_test_run_state")
)
if not hasattr(_run_state, "inherited_hermes_home"):
    setattr(
        _run_state,
        "inherited_hermes_home",
        _os.environ.pop("HERMES_HOME", None) or None,
    )
_INHERITED_HERMES_HOME = getattr(_run_state, "inherited_hermes_home")


# ---------------------------------------------------------------------------
# The suite runs in the same environment on every host (#51). A configured
# Hermes host exports its deployment's settings (HERMES_HOST_ID,
# HERMES_ORACLE_OPTIONAL_RULES, ...) and often cloud CLI credentials (OCI_*);
# the provider reads the first kind, and a test that asserts a default would
# see the deployment's value instead. So every HERMES_* and OCI_* variable,
# and the two other names the provider reads (TNS_ADMIN, HOSTNAME), is dropped:
#
# - once here, before the plugin is imported, because it reads some settings
#   at import time (HERMES_ORACLE_OPTIONAL_RULES, HERMES_ORACLE_RANKING, ...);
# - again around each test (the autouse fixture at the end of this file), so
#   a variable one test leaves behind is never handed to the next.
#
# A test that needs one of them sets it itself, after the fixture has run.
# The switches of the test run are kept, and the opt-in live run keeps its
# whole environment: it is started on purpose, with the settings it needs.
# ---------------------------------------------------------------------------
_AMBIENT_PREFIXES = ("HERMES_", "OCI_")
_AMBIENT_NAMES = ("TNS_ADMIN", "HOSTNAME")
_RUN_SWITCHES = ("HERMES_ORACLE_LIVE_TESTS", "HERMES_ORACLE_DRIFT_DIR")


def is_ambient_setting(name):
    """True for a variable the suite must not inherit from the calling shell."""
    if name in _RUN_SWITCHES:
        return False
    return name.startswith(_AMBIENT_PREFIXES) or name in _AMBIENT_NAMES


def strip_ambient_env():
    """Remove the ambient settings from os.environ and return what was removed
    (name -> value), so the caller can put it back. Nothing on a live run."""
    if _LIVE_TESTS:
        return {}
    removed = {
        name: value for name, value in _os.environ.items() if is_ambient_setting(name)
    }
    for name in removed:
        del _os.environ[name]
    return removed


strip_ambient_env()


# ---------------------------------------------------------------------------
# Runtime link guard: while the suite runs, os.symlink and os.link (and so
# Path.symlink_to / Path.hardlink_to, which call them) refuse a link whose
# location or target lies outside the temp dir. No test can link into the
# installed plugin or the checkout, however the call is spelled.
# ---------------------------------------------------------------------------


def _real_home():
    try:
        import pwd

        return _Path(pwd.getpwuid(_os.getuid()).pw_dir).resolve()
    except (ImportError, KeyError, AttributeError, OSError):
        return None


def check_link_paths(target, link, target_relative_to_link=True):
    """Raise AssertionError unless the link's directory and its target both
    resolve inside tempfile.gettempdir(), and that temp dir is a safe one:

    - It does not contain the user's real home. HOME may be faked, so the
      real home comes from the passwd entry.
    - It does not overlap an installed plugin dir, in either direction. The
      installed plugin dirs are ``.hermes/plugins`` under the real home, and
      ``$HERMES_HOME/plugins`` for the HERMES_HOME the run was started with
      (conftest drops that variable; ``_INHERITED_HERMES_HOME`` keeps it).
    - It does not lie inside ``$HERMES_HOME/plugins`` for a HERMES_HOME set
      during the run. That home is a test's fake, built in the temp dir, so
      the temp dir may contain it.
    """
    tmp = _Path(_tempfile.gettempdir()).resolve()
    home = _real_home()
    if home is not None and home.is_relative_to(tmp):
        raise AssertionError(
            f"the temp dir {tmp} contains the home dir {home}; set TMPDIR to a dedicated directory"
        )
    checks = (
        [((home / ".hermes" / "plugins").resolve(), True)] if home is not None else []
    )
    if _INHERITED_HERMES_HOME:
        checks.append(
            ((_Path(_INHERITED_HERMES_HOME).expanduser() / "plugins").resolve(), True)
        )
    if _os.environ.get("HERMES_HOME"):
        checks.append(
            ((_Path(_os.environ["HERMES_HOME"]) / "plugins").resolve(), False)
        )
    for plugins, both_ways in checks:
        if tmp.is_relative_to(plugins) or (both_ways and plugins.is_relative_to(tmp)):
            raise AssertionError(
                f"the temp dir {tmp} overlaps the installed plugin dir {plugins}; "
                "set TMPDIR to a dedicated directory"
            )
    link_dir = _Path(_os.path.abspath(_os.fsdecode(link))).parent.resolve()
    tgt = _Path(_os.fsdecode(target))
    if not tgt.is_absolute():
        tgt = (link_dir if target_relative_to_link else _Path.cwd()) / tgt
    for p in (link_dir, tgt.resolve()):
        if not p.is_relative_to(tmp):
            raise AssertionError(
                f"test tried to create a link outside the temp dir: {link} -> {target}"
            )


def _install_link_guard():
    if getattr(_os.symlink, "_hom_link_guard", False):
        return  # conftest imported a second time (as tests.conftest)
    real_symlink, real_link = _os.symlink, _os.link

    def symlink(src, dst, target_is_directory=False, *, dir_fd=None):
        if dir_fd is not None:
            raise AssertionError("tests may not create links relative to a dir_fd")
        check_link_paths(src, dst)
        return real_symlink(src, dst, target_is_directory)

    def link(src, dst, *, src_dir_fd=None, dst_dir_fd=None, follow_symlinks=True):
        if src_dir_fd is not None or dst_dir_fd is not None:
            raise AssertionError("tests may not create links relative to a dir_fd")
        check_link_paths(src, dst, target_relative_to_link=False)
        if follow_symlinks:
            return real_link(src, dst)
        return real_link(src, dst, follow_symlinks=False)

    symlink._hom_link_guard = True  # type: ignore[attr-defined]
    link._hom_link_guard = True  # type: ignore[attr-defined]
    _os.symlink, _os.link = symlink, link
    # Python 3.10's pathlib keeps its own references to os.symlink / os.link
    # (Path.symlink_to / hardlink_to call them through _NormalAccessor).
    import pathlib as _pathlib

    accessor = getattr(_pathlib, "_NormalAccessor", None)
    if accessor is not None:
        if hasattr(accessor, "symlink"):
            accessor.symlink = staticmethod(symlink)
        if hasattr(accessor, "link"):
            accessor.link = staticmethod(link)


_install_link_guard()


# ---------------------------------------------------------------------------
# Where a release tag stands relative to the local master, asked of git (#51).
# Reading .git/refs/... files misses packed refs and linked worktrees, and a
# master that moved on after the release is no defect of the release.
# ---------------------------------------------------------------------------
import subprocess as _subprocess


def release_tag_state(repo_dir, tag, branch="master"):
    """One of:

    - ``"unknown"``: the clone lacks the tag or the branch, is not a git
      checkout, or git is missing; or the commits differ in a shallow clone,
      whose history cannot show which came first.
    - ``"same"``: the tag is the branch's commit (a clone made right after the
      release).
    - ``"branch-ahead"``: the branch has moved on from the tag (later merges).
    - ``"branch-behind"``: the local branch is older than the tag (not pulled).
    - ``"diverged"``: the tag is not on the branch's line at all.
    """
    env = {k: v for k, v in _os.environ.items() if not k.startswith("GIT_")}

    def git(*args):
        try:
            return _subprocess.run(
                ["git", "-C", str(repo_dir), *args],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                env=env,
            )
        except (OSError, _subprocess.SubprocessError):
            return None

    def commit(ref):
        proc = git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
        out = proc.stdout.strip() if proc is not None and proc.returncode == 0 else ""
        return out if len(out) >= 40 else ""

    def is_ancestor(older, newer):
        proc = git("merge-base", "--is-ancestor", older, newer)
        return (
            None
            if proc is None or proc.returncode not in (0, 1)
            else proc.returncode == 0
        )

    tag_commit, branch_commit = commit(f"refs/tags/{tag}"), commit(
        f"refs/heads/{branch}"
    )
    if not tag_commit or not branch_commit:
        return "unknown"
    if tag_commit == branch_commit:
        return "same"
    shallow = git("rev-parse", "--is-shallow-repository")
    if shallow is None or shallow.stdout.strip() != "false":
        return "unknown"
    ahead, behind = is_ancestor(tag_commit, branch_commit), is_ancestor(
        branch_commit, tag_commit
    )
    if ahead is None or behind is None:
        return "unknown"
    if ahead:
        return "branch-ahead"
    return "branch-behind" if behind else "diverged"


# ---------------------------------------------------------------------------
# Secrets a report must not carry (#136). A test gives a fixture a value no
# output may repeat -- a row's text, a scope, a connect string -- and then
# asserts the value is absent. A secret that is only digits is a trap: it can
# turn up inside a number the report legitimately prints, and the check then
# fails although nothing leaked. The report of the local write backlog prints
# raw epoch times, and the secret 4471 sits inside the epoch 1796944712.82;
# the same digits turn up in a byte count, in an id and in the random name of
# a temporary directory a report names.
#
# So a secret that is only digits is looked for as a whole token: the digits
# with no letter, digit or underscore beside them. A leak of the value itself
# still matches wherever it sits ("code is 4471", "scope=u:telegram:4242",
# '"4471"'), so the check is as strict as a substring was for a real leak.
# Every other secret carries letters, which no number can swallow, and is
# still looked for as a plain substring.
# ---------------------------------------------------------------------------


def secret_is_in(text, secret):
    """True when *secret* is in *text*: a whole token for a secret that is
    only digits, a plain substring for every other."""
    if secret.isdigit():
        return _re.search(rf"\b{_re.escape(secret)}\b", text) is not None
    return secret in text


def assert_no_secrets(case, text, secrets):
    """Fail the test unless none of *secrets* is in *text* (see secret_is_in).
    The one way this suite asserts that a number is absent from a report.

    *text* must be a str: the report itself, as it is written. A list of
    lines or a parsed object is refused rather than searched, because ``in``
    over a container compares whole elements and would silently miss a
    secret sitting inside one; join or dump it first. An empty secret is
    refused too: it is in every text, so a list holding one asserts nothing
    about the rest of it.

    A new secret should carry letters (``v4471q``, not ``4471``). A secret
    that is only digits is looked for as a whole token, so it is not found
    where those digits are glued inside an identifier -- ``turn_4471`` holds
    the secret ``4471`` and no whole-token check sees it. A check whose
    report can print such an identifier is then weaker than it reads.
    """
    if not isinstance(text, str):
        raise TypeError(
            f"assert_no_secrets needs the text as a str, not {type(text).__name__}; "
            "join the lines or dump the object first"
        )
    for secret in secrets:
        if not secret:
            raise ValueError(
                "assert_no_secrets was given an empty secret, which is in every text; "
                "every secret must be a value the report must not carry"
            )
        if secret_is_in(text, secret):
            case.fail(f"{secret!r} unexpectedly found in {text!r}")


# ---------------------------------------------------------------------------
# Session pools are shared process-wide, keyed by configuration (#28), and most
# tests initialize a provider on a mocked driver with the same few settings.
# Every test starts from an empty registry, so a pool (or a recorded schema
# bootstrap) left behind by one test is never handed to the next.
# ---------------------------------------------------------------------------
import pytest as _pytest


@_pytest.fixture(autouse=True)
def _empty_pool_registry():
    reset = getattr(sys.modules.get("__init__"), "_reset_pool_registry", None)
    if reset is not None:
        reset()
    yield


# ---------------------------------------------------------------------------
# No test inherits an ambient setting (#51; see strip_ambient_env above). What
# is in os.environ when a test starts was put there by an earlier test, a
# module at import or a setUpClass: it is taken out for the test and put back
# afterwards, and what the test itself left behind is dropped.
# ---------------------------------------------------------------------------
@_pytest.fixture(autouse=True)
def _no_ambient_env():
    removed = strip_ambient_env()
    yield
    strip_ambient_env()
    _os.environ.update(removed)


# ---------------------------------------------------------------------------
# The local write backlog (#63) is a file in the profile's Hermes home, and a
# provider replays what it finds there. No test may create, read or empty the
# store of a real profile: a provider built here would keep a test's row in
# it, or "write" the real rows into a mock and remove them. For the length of
# every test a store path outside the temp dir resolves to no store at all
# (the row is then lost as before the store existed), in every loaded copy of
# the plugin, and sqlite3.connect refuses such a path whatever asks for it.
# Tests that exercise the store use a temporary directory as the profile home.
# ---------------------------------------------------------------------------
import sqlite3 as _sqlite3

_PLUGIN_SOURCE = _os.path.realpath(
    _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..", "__init__.py")
)


def _under_tmp(path) -> bool:
    try:
        resolved = _os.path.realpath(str(path))
        tmp = _os.path.realpath(_tempfile.gettempdir())
        return _os.path.commonpath([resolved, tmp]) == tmp
    except (OSError, ValueError):
        return False


def _plugin_copies():
    """Every loaded copy of the plugin module: the tests import it as
    __init__, the scripts load it under a name of their own."""
    for module in list(sys.modules.values()):
        source = (
            getattr(module, "__file__", None)
            if isinstance(module, types.ModuleType)
            else None
        )
        if (
            isinstance(source, str)
            and source.endswith("__init__.py")
            and _os.path.realpath(source) == _PLUGIN_SOURCE
            and callable(getattr(module, "_backlog_file", None))
        ):
            yield module


@_pytest.fixture(autouse=True)
def _no_host_report_on_its_own(monkeypatch):
    """A provider that starts keeps its host's diagnostic report current on a
    background thread (HERMES_ORACLE_CAPTURE, kind host_report). In the suite
    that thread would send statements of its own through the mocked pool of
    whichever test started a provider, and tests count statements. So no
    provider starts it here; a test of the feature calls the real method,
    which stays reachable as `_start_host_report_for_tests`."""
    for module in _plugin_copies():
        provider = getattr(module, "OracleMemoryProvider", None)
        real = getattr(provider, "_start_host_report", None)
        if provider is None or real is None:
            continue
        if not hasattr(provider, "_start_host_report_for_tests"):
            provider._start_host_report_for_tests = real
        monkeypatch.setattr(provider, "_start_host_report", lambda self: None)


@_pytest.fixture(autouse=True)
def _no_backlog_outside_tmp(monkeypatch):
    for module in _plugin_copies():
        real = module._backlog_file

        def guarded(home, _real=real):
            path = _real(home)
            return path if path is not None and _under_tmp(path) else None

        monkeypatch.setattr(module, "_backlog_file", guarded)
    real_connect = _sqlite3.connect

    def connect(database, *args, **kwargs):
        name = (
            _os.fspath(database)
            if isinstance(database, (str, bytes, _os.PathLike))
            else ""
        )
        name = name.decode("utf-8", "replace") if isinstance(name, bytes) else name
        if name.startswith("file:"):  # a URI, as a read-only open uses
            name = name[len("file:") :].split("?", 1)[0]
        if _os.path.basename(
            _os.path.dirname(name)
        ) == "oracle_backlog" and not _under_tmp(name):
            raise _sqlite3.OperationalError("unable to open database file")
        return real_connect(database, *args, **kwargs)

    monkeypatch.setattr(_sqlite3, "connect", connect)
    yield
