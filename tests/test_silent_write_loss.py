"""#40/#42: no silent write loss.

A skill-lifecycle event or a background insert that cannot reach the database
must be reported -- a WARNING every time, naming the skill and action (or the
row kind for background inserts), and counted in health() -- never dropped at
INFO or WARNING-once-then-DEBUG. Routing re-initializes a shut-down
hook-bound provider with its last configuration, and routes a refused or
stopped writer once more through the live set, before any drop is declared.
Fully mocked; no database."""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
import __init__ as oracle_plugin

_SECRETS = {
    "OCI_DB_USER": "ADMIN",
    "OCI_DB_PASSWORD": "***",
    "OCI_DB_DSN": "test_dsn_low",
    "HERMES_ORACLE_TABLE": "hermes_agent_memory",
}


def _get_secret(key, *args):
    return _SECRETS.get(key)


def _mocked_pool(fetchone=None):
    """A pool mock whose acquire() yields a connection with a cursor."""
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = 1
    cur.fetchall.return_value = []
    cur.fetchone.return_value = fetchone
    pool = MagicMock()
    pool.acquire.return_value = conn
    return pool, conn, cur


def _live_provider(sid="", scope=None):
    """A registered provider with a mocked pool, as initialize() leaves one."""
    p = oracle_plugin.OracleMemoryProvider()
    p._pool, _conn, _cur = _mocked_pool()
    p._initialized = True
    p._session_id = sid
    p._scope_id = scope
    p._tuning = dict(
        oracle_plugin._read_tuning(use_module_values=True),
        capture=frozenset({"skill_usage"}),
    )
    oracle_plugin._register_live_provider(p)
    return p


def _shut_down_provider():
    """Initialize a provider against mocked secrets and driver, then shut it
    down: what a retired hook-bound instance looks like (#40 scenario 1)."""
    p = oracle_plugin.OracleMemoryProvider()
    with (
        patch.object(oracle_plugin, "get_secret", side_effect=_get_secret),
        patch("oracledb.SessionPool", return_value=MagicMock()),
        patch.object(p, "_ensure_schema"),
    ):
        p.initialize("sess-1")
    assert p._pool is not None, p._init_error
    p.shutdown()
    assert p._pool is None
    return p


def _skill_home(td: Path, name: str) -> None:
    d = td / ".hermes" / "skills" / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: d\n---\n\nBody\n", encoding="utf-8"
    )


def _wait_for(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return bool(pred())


class TestContentEventOnDeadProvider(unittest.TestCase):
    """#40 scenario 1: a content action reaches a shut-down provider with no
    live peer. The provider must be re-initialized with its last configuration
    and the write must land, or the drop must be reported -- never INFO."""

    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def test_created_event_after_shutdown_is_revived_and_written(self):
        p = _shut_down_provider()
        self.assertNotIn(p, list(oracle_plugin._LIVE_PROVIDERS))
        pool2, _conn2, _cur2 = _mocked_pool(fetchone=None)  # no stored copy
        with tempfile.TemporaryDirectory() as td:
            _skill_home(Path(td), "revive-skill")
            with (
                patch("pathlib.Path.home", return_value=Path(td)),
                patch.dict(sys.modules, {"hermes_constants": None}),
                patch.object(oracle_plugin, "get_secret", side_effect=_get_secret),
                patch("oracledb.SessionPool", return_value=pool2),
                patch.object(p, "_ensure_schema"),
                patch.object(p, "_insert_many", return_value=[]) as ins,
            ):
                p.on_skill_lifecycle("created", "revive-skill")
                for t in list(p._sync_threads):
                    t.join(10)
                    self.assertFalse(t.is_alive())
        ins.assert_called_once()  # the skill rows were written after the revive
        self.assertGreaterEqual(len(ins.call_args[0][0]), 1)
        self.assertIn(p, list(oracle_plugin._LIVE_PROVIDERS))  # live again
        self.assertEqual(p.health()["write_drops"]["lifecycle"], 0)

    def test_created_event_without_last_config_is_reported_not_silent(self):
        # The hook-bound provider was never initialized: there is no last
        # configuration to revive. The drop must still be reported.
        p = oracle_plugin.OracleMemoryProvider()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_skill_lifecycle("created", "never-init-skill")
        self.assertIn("never-init-skill", "\n".join(cm.output))
        self.assertEqual(p.health()["write_drops"]["lifecycle"], 1)


class TestUsageEventsOnDeadProvider(unittest.TestCase):
    """#40 scenario 2: 'loaded' events on a provider with no usable pool.
    Either the usage rows are written (revive) or EVERY drop is reported;
    never one WARNING then DEBUG."""

    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def test_loaded_events_after_shutdown_are_revived_and_queued(self):
        p = _shut_down_provider()
        p._tuning = dict(
            oracle_plugin._read_tuning(use_module_values=True),
            capture=frozenset({"skill_usage"}),
        )
        pool2, _conn2, _cur2 = _mocked_pool()
        with (
            patch.object(oracle_plugin, "get_secret", side_effect=_get_secret),
            patch("oracledb.SessionPool", return_value=pool2),
            patch.object(p, "_ensure_schema"),
            patch.object(p, "_insert") as ins,
        ):
            p.on_skill_lifecycle("loaded", skill_name="probe", session_id="sess-1")
            p.on_skill_lifecycle("loaded", skill_name="probe", session_id="sess-1")
            p._write_stop.set()  # let the worker drain, then exit
            worker = p._write_worker
            if worker is None:
                self.fail("the revived provider started no write worker")
            worker.join(10)
        self.assertEqual(ins.call_count, 2)
        self.assertEqual(
            [c.kwargs["metadata"]["kind"] for c in ins.call_args_list],
            ["skill_usage", "skill_usage"],
        )
        self.assertEqual(p.health()["write_drops"]["background"], 0)

    def test_loaded_events_on_unconfigured_provider_warn_every_time(self):
        p = oracle_plugin.OracleMemoryProvider()
        p._tuning = dict(
            oracle_plugin._read_tuning(use_module_values=True),
            capture=frozenset({"skill_usage"}),
        )
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_skill_lifecycle("loaded", skill_name="probe", session_id="")
            p.on_skill_lifecycle("loaded", skill_name="probe", session_id="")
        msgs = [r.getMessage() for r in cm.records]
        self.assertEqual(len(msgs), 2)  # every drop, not once-then-DEBUG
        self.assertTrue(all("probe" in m for m in msgs))
        self.assertEqual(p.health()["write_drops"]["lifecycle"], 2)


class TestShutdownRaceReroutes(unittest.TestCase):
    """#40 scenario 3: the target is chosen while live, then shuts down
    before its writer starts. The event must be routed once more through the
    live set instead of being dropped."""

    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def test_refused_writer_start_reroutes_to_a_live_peer(self):
        a = _live_provider("sess-A")
        b = _live_provider("sess-B")
        with (
            tempfile.TemporaryDirectory() as td,
            patch("pathlib.Path.home", return_value=Path(td)),
            patch.dict(sys.modules, {"hermes_constants": None}),
            patch.object(a, "_start_sync_thread", return_value=False),
            patch.object(b, "_skill_ingest_once") as b_ingest,
        ):
            a.on_skill_lifecycle("edited", "race-skill")
            self.assertTrue(_wait_for(lambda: b_ingest.called))
            for t in list(b._sync_threads):
                t.join(10)
        b_ingest.assert_called_once()  # the event landed on the live peer
        self.assertEqual(a.health()["write_drops"]["lifecycle"], 0)
        self.assertEqual(b.health()["write_drops"]["lifecycle"], 0)


class TestScopeMismatchIsNotSilent(unittest.TestCase):
    """#40 scenario 4: a dead bound provider plus a live provider of another
    scope, event without session id. Skill events are operator-level shared
    data: they route across scopes to a peer whose hook processes them. When
    no peer is eligible, the event is reported -- never silently dropped."""

    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def _dead_bound(self, scope="scope-a"):
        dead = oracle_plugin.OracleMemoryProvider()
        dead._initialized = True
        dead._pool = None
        dead._write_stop.set()
        dead._scope_id = scope
        dead._tuning = dict(
            oracle_plugin._read_tuning(use_module_values=True),
            capture=frozenset({"skill_usage"}),
        )
        return dead

    def test_corpus_event_routes_across_scope_to_an_eligible_peer(self):
        # The bound provider is user-scoped and dead; the live peer serves the
        # operator's sessions (global scope). The corpus row is shared data,
        # so the event crosses the scope boundary instead of dying with self.
        dead = self._dead_bound("scope-a")
        b = _live_provider("sess-B", scope=oracle_plugin._SCOPE_GLOBAL)
        with (
            tempfile.TemporaryDirectory() as td,
            patch("pathlib.Path.home", return_value=Path(td)),
            patch.dict(sys.modules, {"hermes_constants": None}),
            patch.object(b, "_skill_ingest_once") as b_ingest,
        ):
            dead.on_skill_lifecycle("edited", "scoped-skill")
            self.assertTrue(_wait_for(lambda: b_ingest.called))
            for t in list(b._sync_threads):
                t.join(10)
        b_ingest.assert_called_once()  # written by the eligible other-scope peer
        self.assertEqual(dead.health()["write_drops"]["lifecycle"], 0)

    def test_usage_event_without_eligible_peer_is_reported_not_silently_dropped(self):
        # Both providers are user-scoped: the live peer's own hook skips skill
        # writes by design, so no peer can take the event. Every drop must be
        # reported, never silent.
        dead = self._dead_bound("scope-a")
        _b = _live_provider("sess-B", scope="scope-b")
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            dead.on_skill_lifecycle("loaded", skill_name="probe", session_id="")
            dead.on_skill_lifecycle("loaded", skill_name="probe", session_id="")
        msgs = [r.getMessage() for r in cm.records]
        self.assertEqual(len(msgs), 2)
        self.assertTrue(all("probe" in m for m in msgs))
        self.assertEqual(dead.health()["write_drops"]["lifecycle"], 2)


class TestBackgroundWriterVisibility(unittest.TestCase):
    """Part A item 6: every background drop and failure is visible -- a
    WARNING with the row's identifiers, every time -- and counted in
    health(). Never INFO, never once-then-DEBUG."""

    def test_drop_without_live_peer_warns_every_time_with_identifiers(self):
        b = oracle_plugin.OracleMemoryProvider()
        b._initialized = True
        b._pool = None
        b._write_stop.set()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            for i in range(3):
                b._queue_background_insert(
                    memory_id=f"m{i}",
                    session_id="s",
                    role="fact",
                    content="c",
                    target="memory",
                    metadata={"kind": "turn"},
                )
        msgs = [r.getMessage() for r in cm.records]
        self.assertEqual(len(msgs), 3)
        self.assertTrue(all(f"m{i}" in m for i, m in enumerate(msgs)))
        self.assertTrue(all("turn" in m for m in msgs))
        self.assertEqual(b.health()["write_drops"]["background"], 3)

    def test_failed_insert_retries_then_reports_with_identifiers(self):
        p = oracle_plugin.OracleMemoryProvider()
        p._pool = MagicMock()
        p._initialized = True
        calls = []

        def flaky(**item):
            calls.append(item)
            raise RuntimeError("DPY-4005: timed out waiting for the connection pool")

        item = {
            "memory_id": "mX",
            "session_id": "sX",
            "role": "fact",
            "content": "c",
            "target": "memory",
            "metadata": {"kind": "turn"},
        }
        with (
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.01),
            patch.object(p, "_insert", side_effect=flaky),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p._write_item_with_retry(item)
        self.assertEqual(len(calls), oracle_plugin._BG_INSERT_ATTEMPTS)
        msg = cm.output[-1]
        self.assertIn("mX", msg)
        self.assertIn("sX", msg)
        self.assertIn("turn", msg)
        self.assertEqual(p.health()["write_failures"], 1)

    def test_shutdown_drain_reports_without_retrying(self):
        # Shutdown began: a failing row is reported at once, not retried into
        # the teardown budget.
        p = oracle_plugin.OracleMemoryProvider()
        p._pool = MagicMock()
        p._initialized = True
        p._write_stop.set()
        calls = []

        def flaky(**item):
            calls.append(item)
            raise RuntimeError("pool not initialized")

        item = {
            "memory_id": "mY",
            "session_id": "sY",
            "role": "session",
            "content": "c",
            "target": "memory",
            "metadata": {"kind": "session_end"},
        }
        with (
            patch.object(p, "_insert", side_effect=flaky),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p._write_item_with_retry(item)
        self.assertEqual(len(calls), 1)
        self.assertIn("mY", cm.output[-1])
        self.assertEqual(p.health()["write_failures"], 1)


if __name__ == "__main__":
    unittest.main()
