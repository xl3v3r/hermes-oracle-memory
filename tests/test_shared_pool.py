"""#28 part 3: one session pool per process and configuration.

Providers whose connection configuration is identical share a single pool,
reference-counted: the first one builds it, the last one to release it closes
it. The schema bootstrap and the startup backfill scan run once per process
and configuration, also when several providers initialize at the same moment.
Mock-based like the other pool tests; no database needed."""

import gc
import os
import sys
import threading
import time
import unittest
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
import __init__ as oracle_plugin

Provider = oracle_plugin.OracleMemoryProvider
POOL_VARS = (
    "HERMES_ORACLE_POOL_MIN",
    "HERMES_ORACLE_POOL_MAX",
    "HERMES_ORACLE_POOL_INCREMENT",
    "HERMES_ORACLE_POOL_WAIT_TIMEOUT_MS",
    "HERMES_ORACLE_POOL_IDLE_TIMEOUT",
    "HERMES_ORACLE_SEARCH_TIMEOUT_MS",
    "HERMES_ORACLE_SEARCH_TIMEOUT",
    "HERMES_ORACLE_INGEST_TIMEOUT",
    "HERMES_ORACLE_SCHEMA_POLICY",
    "HERMES_ORACLE_SCOPE_MODE",
)


def _raw_pool(name="pool"):
    """A driver pool double with real numbers where the plugin compares them."""
    pool = MagicMock(name=name)
    pool.busy, pool.max = 0, 6
    return pool


def _statements(raw):
    """SQL run on the connections *raw* handed out."""
    cur = raw.acquire.return_value.cursor.return_value.__enter__.return_value
    return [c.args[0] for c in cur.execute.call_args_list]


def _registry():
    with oracle_plugin._POOL_REGISTRY_LOCK:
        return list(oracle_plugin._POOL_REGISTRY.values())


class SharedPoolCase(unittest.TestCase):
    def setUp(self):
        self.secrets = {
            "OCI_DB_USER": "ADMIN",
            "OCI_DB_PASSWORD": "first-secret",
            "OCI_DB_DSN": "dsn_shared",
        }
        clean = {k: v for k, v in os.environ.items() if k not in POOL_VARS}
        env = patch.dict(os.environ, clean, clear=True)
        env.start()
        self.addCleanup(env.stop)
        get_secret = patch.object(
            oracle_plugin,
            "get_secret",
            side_effect=lambda k, d=None: self.secrets.get(k, d),
        )
        get_secret.start()
        self.addCleanup(get_secret.stop)
        oracle_plugin._reset_pool_registry()
        self.addCleanup(oracle_plugin._reset_pool_registry)
        self.addCleanup(self._clear_live)

    @staticmethod
    def _clear_live():
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    @contextmanager
    def driver(self, *pools, ensure=None, record=True):
        """Mock the driver: SessionPool hands out *pools* in order (an
        exception instance is raised instead). Yields (SessionPool mock,
        _ensure_schema mock); the startup scan is switched off. With
        record=False the bootstrap is a plain no-op instead of a mock, which
        would keep every provider it was called on alive."""
        bootstrap = (
            patch.object(Provider, "_ensure_schema", autospec=True, side_effect=ensure)
            if record
            else patch.object(Provider, "_ensure_schema", lambda self: None)
        )
        with (
            patch("oracledb.SessionPool", side_effect=list(pools)) as session_pool,
            bootstrap as ensure_schema,
            patch.object(Provider, "_start_backfill_scan", lambda self: None),
        ):
            yield session_pool, ensure_schema

    def started(self, session="s"):
        p = Provider()
        p.initialize(session)
        return p


class TestReferenceCounting(SharedPoolCase):
    def test_n_providers_share_one_pool_and_the_last_release_closes_it(self):
        raw = _raw_pool()
        with self.driver(raw) as (session_pool, _):
            providers = [self.started(f"s{i}") for i in range(3)]
        self.assertEqual(session_pool.call_count, 1)
        self.assertTrue(
            all(p._initialized and p._pool is providers[0]._pool for p in providers)
        )
        self.assertEqual(len(_registry()), 1)
        self.assertEqual([p.health()["pool_holders"] for p in providers], [3, 3, 3])

        providers[0].shutdown()
        providers[1].shutdown()
        raw.close.assert_not_called()  # still held by the third provider
        self.assertIsNone(providers[0]._pool)
        self.assertIsNotNone(providers[2]._pool)
        self.assertEqual(providers[2].health()["pool_holders"], 1)

        providers[2].shutdown()
        raw.close.assert_called_once_with()  # reference count 0: sessions go back
        self.assertEqual(_registry(), [])

    def test_shutdown_twice_releases_once(self):
        raw = _raw_pool()
        with self.driver(raw):
            a, b = self.started("a"), self.started("b")
        a.shutdown()
        a.shutdown()
        self.assertEqual(b.health()["pool_holders"], 1)
        raw.close.assert_not_called()

    def test_initialize_again_with_the_same_configuration_takes_no_second_reference(
        self,
    ):
        raw = _raw_pool()
        with self.driver(raw) as (session_pool, _):
            a = self.started("a")
            a.initialize("a-again")
        self.assertEqual(session_pool.call_count, 1)
        self.assertEqual(a.health()["pool_holders"], 1)
        a.shutdown()
        raw.close.assert_called_once_with()

    def test_a_new_pool_is_built_after_the_last_release(self):
        first, second = _raw_pool("first"), _raw_pool("second")
        with self.driver(first, second) as (session_pool, _):
            self.started("a").shutdown()
            b = self.started("b")
        self.assertEqual(session_pool.call_count, 2)
        first.close.assert_called_once_with()
        self.assertIs(b._pool._p, second)
        second.close.assert_not_called()

    def test_changed_configuration_moves_the_reference(self):
        """A provider that re-initializes with another configuration gives up
        its reference on the old pool; a peer keeps that pool open."""
        old, new = _raw_pool("old"), _raw_pool("new")
        with self.driver(old, new):
            a, b = self.started("a"), self.started("b")
            self.secrets["OCI_DB_DSN"] = "dsn_other"
            a.initialize("a2")
            old.close.assert_not_called()  # b still holds it
            self.assertIs(a._pool._p, new)
            self.assertEqual(
                (a.health()["pool_holders"], b.health()["pool_holders"]), (1, 1)
            )
            b.shutdown()
        old.close.assert_called_once_with()
        new.close.assert_not_called()

    def test_scope_failure_releases_the_reference(self):
        raw = _raw_pool()
        with self.driver(raw):
            a, b = self.started("a"), self.started("b")
            a._fail_closed("no usable scope")
            self.assertIsNone(a._pool)
            self.assertEqual(b.health()["pool_holders"], 1)
            raw.close.assert_not_called()
            b._fail_closed("no usable scope")
        raw.close.assert_called_once_with()

    def test_busy_shutdown_keeps_the_reference_until_the_writer_finishes(self):
        raw = _raw_pool()
        with self.driver(raw):
            a = self.started("a")
        release = threading.Event()
        writer = threading.Thread(target=release.wait, daemon=True)
        writer.start()
        a._write_worker = writer
        real_join = writer.join
        caller = threading.current_thread()

        def join(timeout=None):
            # Only the wait shutdown() makes on this thread is cut short. The
            # deferred finisher joins the same writer from its own thread, and
            # may get there before this block ends: it keeps its real budget.
            return real_join(0.01 if threading.current_thread() is caller else timeout)

        with patch.object(writer, "join", side_effect=join):
            a.shutdown()
        raw.close.assert_not_called()
        self.assertEqual(
            len(_registry()), 1
        )  # still handed out: a later provider joins it
        release.set()
        for t in threading.enumerate():
            if t.name == "oracle-shutdown-finish":
                t.join(5)
        raw.close.assert_called_once_with()
        self.assertEqual(_registry(), [])

    def test_a_pool_set_by_hand_is_closed_directly(self):
        """No registry reference (tests, older call sites): shutdown() closes
        the pool itself, as it always did."""
        p = Provider()
        p._pool = raw = _raw_pool()
        self.assertEqual(p.health()["pool_holders"], 1)
        p.shutdown()
        raw.close.assert_called_once_with()


class TestFingerprintSeparation(SharedPoolCase):
    def test_different_sizing_means_different_pools(self):
        small, large = _raw_pool("small"), _raw_pool("large")
        with self.driver(small, large) as (session_pool, _):
            a = self.started("a")
            with patch.dict(
                os.environ,
                {"HERMES_ORACLE_POOL_MIN": "0", "HERMES_ORACLE_POOL_MAX": "3"},
            ):
                b = self.started("b")
        self.assertEqual(session_pool.call_count, 2)
        self.assertEqual([c.kwargs["min"] for c in session_pool.call_args_list], [2, 0])
        self.assertEqual([c.kwargs["max"] for c in session_pool.call_args_list], [6, 3])
        self.assertIsNot(a._pool, b._pool)
        self.assertNotEqual(a._pool_fingerprint, b._pool_fingerprint)
        self.assertEqual(len(_registry()), 2)
        a.shutdown()
        small.close.assert_called_once_with()
        large.close.assert_not_called()

    def test_every_sizing_and_timeout_knob_separates(self):
        knobs = {
            "HERMES_ORACLE_POOL_MIN": "1",
            "HERMES_ORACLE_POOL_MAX": "9",
            "HERMES_ORACLE_POOL_INCREMENT": "2",
            "HERMES_ORACLE_POOL_WAIT_TIMEOUT_MS": "5000",
            "HERMES_ORACLE_POOL_IDLE_TIMEOUT": "60",
            "HERMES_ORACLE_INGEST_TIMEOUT": "900",
        }
        with self.driver(*[_raw_pool(f"p{i}") for i in range(len(knobs) + 1)]) as (
            session_pool,
            _,
        ):
            self.started("default")
            for name, value in knobs.items():
                with patch.dict(os.environ, {name: value}):
                    self.started(name)
        self.assertEqual(session_pool.call_count, len(knobs) + 1)
        self.assertEqual(len(_registry()), len(knobs) + 1)

    def test_table_user_and_dsn_separate(self):
        with self.driver(*[_raw_pool(f"p{i}") for i in range(4)]) as (session_pool, _):
            self.started("base")
            for key, value in (
                ("HERMES_ORACLE_TABLE", "other_table"),
                ("OCI_DB_USER", "OTHER"),
                ("OCI_DB_DSN", "dsn_elsewhere"),
            ):
                saved = self.secrets.get(key)
                self.secrets[key] = value
                self.started(key)
                if saved is None:
                    del self.secrets[key]
                else:
                    self.secrets[key] = saved
        self.assertEqual(session_pool.call_count, 4)

    def test_other_credentials_never_share_a_pool(self):
        """Same user, DSN and table but another password: a profile must not
        borrow sessions it could not have opened with its own settings."""
        first, second = _raw_pool("first"), _raw_pool("second")
        with self.driver(first, second) as (session_pool, _):
            a = self.started("a")
            self.secrets["OCI_DB_PASSWORD"] = "second-secret"
            b = self.started("b")
        self.assertEqual(session_pool.call_count, 2)
        self.assertEqual(a._pool_fingerprint, b._pool_fingerprint)
        self.assertIsNot(a._pool, b._pool)

    def test_registry_key_does_not_carry_the_credentials(self):
        key = oracle_plugin._pool_registry_key(
            "U@dsn:t", "first-secret", "/wallet", "wallet-secret"
        )
        self.assertTrue(key.startswith("U@dsn:t#"))
        self.assertNotIn("secret", key)
        self.assertNotIn("/wallet", key)
        self.assertEqual(
            key,
            oracle_plugin._pool_registry_key(
                "U@dsn:t", "first-secret", "/wallet", "wallet-secret"
            ),
        )
        self.assertNotEqual(
            key,
            oracle_plugin._pool_registry_key(
                "U@dsn:t", "other", "/wallet", "wallet-secret"
            ),
        )


class TestSchemaBootstrapOnce(SharedPoolCase):
    def test_second_provider_does_not_repeat_the_bootstrap(self):
        raw = _raw_pool()

        def ensure(provider):
            provider._schema_warnings = ["no vector index on T.EMBEDDING"]
            provider._vector_index_kind = "none"

        with self.driver(raw, ensure=ensure) as (_, ensure_schema):
            a, b = self.started("a"), self.started("b")
        self.assertEqual(ensure_schema.call_count, 1)
        # The provider that skipped it made one round trip instead ...
        self.assertEqual(_statements(raw), ["SELECT 1 FROM DUAL"])
        # ... and the result is every provider's, as when each ran the bootstrap itself.
        self.assertEqual(b._schema_warnings, a._schema_warnings)
        self.assertEqual(b._vector_index_kind, "none")
        b._schema_warnings.append("local")
        self.assertEqual(len(a._schema_warnings), 1)  # copies, not one shared list

    def test_concurrent_initializers_run_one_build_and_one_bootstrap(self):
        raw = _raw_pool()
        calls = []
        gate = threading.Barrier(8)

        def slow_pool(**_kwargs):
            time.sleep(0.05)
            return raw

        def ensure(provider):
            calls.append(provider)
            time.sleep(0.2)

        providers = [Provider() for _ in range(8)]

        def start(p):
            gate.wait(5)
            p.initialize("race")

        with (
            patch("oracledb.SessionPool", side_effect=slow_pool) as session_pool,
            patch.object(Provider, "_ensure_schema", autospec=True, side_effect=ensure),
            patch.object(Provider, "_start_backfill_scan"),
        ):
            threads = [threading.Thread(target=start, args=(p,)) for p in providers]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(session_pool.call_count, 1)
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(p._initialized and p._init_error == "" for p in providers))
        self.assertEqual(len({id(p._pool) for p in providers}), 1)
        self.assertEqual(providers[0].health()["pool_holders"], 8)

    def test_waiting_providers_share_a_failed_bootstrap_and_the_next_one_retries(self):
        raw, raw_retry = _raw_pool("raw"), _raw_pool("retry")
        waiting = []
        release = threading.Event()

        class _CountedEvent(threading.Event):
            def wait(self, timeout=None):
                if not self.is_set():
                    waiting.append(threading.current_thread().name)
                return super().wait(timeout)

        class _Bootstrap(oracle_plugin._SchemaBootstrap):
            def __init__(self):
                super().__init__()
                self.done = _CountedEvent()

        calls = []

        def ensure(provider):
            calls.append(provider)
            if len(calls) == 1:
                release.wait(5)
                raise RuntimeError("ORA-01031: insufficient privileges")

        providers = [Provider() for _ in range(4)]
        with (
            patch.object(oracle_plugin, "_SchemaBootstrap", _Bootstrap),
            self.driver(raw, raw_retry, ensure=ensure) as (session_pool, _),
        ):
            threads = [
                threading.Thread(target=p.initialize, args=("race",)) for p in providers
            ]
            for t in threads:
                t.start()
            deadline = time.monotonic() + 5
            while len(waiting) < 3 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(waiting), 3)  # three joined the bootstrap in flight
            release.set()
            for t in threads:
                t.join(10)
            self.assertEqual(len(calls), 1)  # nobody repeated it
            self.assertEqual(session_pool.call_count, 1)
            for p in providers:
                self.assertFalse(p._initialized)
                self.assertIsNone(p._pool)
                self.assertIn("ORA-01031", p._init_error)
                self.assertNotIn(p, oracle_plugin._LIVE_PROVIDERS)
            self.assertEqual(raw.close.call_count, 1)  # nobody holds it: closed, once
            self.assertEqual(_registry(), [])
            # A failed bootstrap is not remembered: the next initialize() runs it.
            again = self.started("later")
        self.assertEqual(len(calls), 2)
        self.assertTrue(again._initialized)
        self.assertIs(again._pool._p, raw_retry)

    def test_bootstrap_is_not_repeated_for_a_rebuilt_pool_but_the_database_is_checked(
        self,
    ):
        first, second = _raw_pool("first"), _raw_pool("second")
        with self.driver(first, second) as (session_pool, ensure_schema):
            self.started("a").shutdown()
            b = self.started("b")
        self.assertEqual(session_pool.call_count, 2)
        self.assertEqual(
            ensure_schema.call_count, 1
        )  # once per process and configuration
        self.assertTrue(b._initialized)
        self.assertEqual(_statements(second), ["SELECT 1 FROM DUAL"])

    def test_rebuilt_pool_that_cannot_connect_fails_closed(self):
        first, second = _raw_pool("first"), _raw_pool("second")
        second.acquire.side_effect = RuntimeError(
            "ORA-12541: Cannot connect. No listener"
        )
        with self.driver(first, second):
            self.started("a").shutdown()
            b = self.started("b")
        self.assertFalse(b._initialized)
        self.assertIsNone(b._pool)
        self.assertIn("ORA-12541", b._init_error)
        second.close.assert_called_once_with(force=True)
        self.assertEqual(_registry(), [])

    def test_schema_policy_and_scope_have_their_own_bootstrap(self):
        """REQUIRE_EXISTING verifies instead of creating, and a bound scope
        adds its column: neither may be skipped because another kind ran."""
        raw = _raw_pool()
        with self.driver(raw) as (session_pool, ensure_schema):
            self.started("auto")
            with patch.dict(
                os.environ, {"HERMES_ORACLE_SCHEMA_POLICY": "REQUIRE_EXISTING"}
            ):
                self.started("verify-only")
                self.started("verify-only-2")
            scoped = Provider()
            with patch.dict(os.environ, {"HERMES_ORACLE_SCOPE_MODE": "auto"}):
                scoped.initialize("scoped", gateway_session_key="user-1")
        self.assertEqual(session_pool.call_count, 1)  # one pool for all of them
        self.assertTrue(scoped._initialized, scoped._init_error)
        self.assertIsNotNone(scoped._scope_id)
        self.assertEqual(ensure_schema.call_count, 3)

    def test_startup_scan_runs_once_under_a_race(self):
        raw = _raw_pool()
        self.secrets["OCI_DB_DSN"] = "dsn_scan_race_%d" % id(self)
        gate = threading.Barrier(6)
        providers = [Provider() for _ in range(6)]

        def start(p):
            gate.wait(5)
            p.initialize("race")

        with (
            patch("oracledb.SessionPool", return_value=raw),
            patch.object(Provider, "_ensure_schema", autospec=True),
            patch.object(
                Provider, "_requeue_null_embeddings", autospec=True, return_value=0
            ) as scan,
        ):
            threads = [threading.Thread(target=start, args=(p,)) for p in providers]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            for p in providers:
                if p._backfill_scan_thread is not None:
                    p._backfill_scan_thread.join(5)
        self.addCleanup(
            oracle_plugin._BACKFILL_SCANNED.discard,
            (providers[0]._pool_fingerprint, oracle_plugin.get_host_id()),
        )
        self.assertTrue(all(p._initialized for p in providers))
        self.assertEqual(scan.call_count, 1)


class TestRevive(SharedPoolCase):
    def test_revive_after_the_last_release_builds_one_pool_and_holds_one_reference(
        self,
    ):
        first, second = _raw_pool("first"), _raw_pool("second")
        with self.driver(first, second) as (session_pool, ensure_schema):
            a = self.started("a")
            a.shutdown()
            first.close.assert_called_once_with()
            self.assertTrue(a._revive_with_last_config())
            self.assertTrue(
                a._revive_with_last_config()
            )  # already live: nothing more to take
        self.assertEqual(session_pool.call_count, 2)
        self.assertEqual(ensure_schema.call_count, 1)
        self.assertIs(a._pool._p, second)
        self.assertEqual(a.health()["pool_holders"], 1)
        self.assertIn(a, oracle_plugin._LIVE_PROVIDERS)
        a.shutdown()
        second.close.assert_called_once_with()
        self.assertEqual(_registry(), [])

    def test_revive_joins_the_live_pool_of_its_configuration(self):
        """No second pool behind the fingerprint's back: a peer already holds
        the pool this provider's last configuration names."""
        raw = _raw_pool()
        with self.driver(raw) as (session_pool, _):
            a, b = self.started("a"), self.started("b")
            a.shutdown()
            self.assertEqual(b.health()["pool_holders"], 1)
            self.assertTrue(a._revive_with_last_config())
        self.assertEqual(session_pool.call_count, 1)
        self.assertIs(a._pool, b._pool)
        self.assertEqual(b.health()["pool_holders"], 2)
        a.shutdown()
        raw.close.assert_not_called()
        self.assertEqual(b.health()["pool_holders"], 1)
        b.shutdown()
        raw.close.assert_called_once_with()

    def test_revive_keeps_the_sizing_of_the_environment(self):
        with (
            patch.dict(
                os.environ,
                {"HERMES_ORACLE_POOL_MIN": "0", "HERMES_ORACLE_POOL_MAX": "3"},
            ),
            self.driver(_raw_pool("first"), _raw_pool("second")) as (session_pool, _),
        ):
            a = self.started("a")
            fingerprint = a._pool_fingerprint
            a.shutdown()
            self.assertTrue(a._revive_with_last_config())
            self.assertEqual(a._pool_fingerprint, fingerprint)
        self.assertEqual(
            [(c.kwargs["min"], c.kwargs["max"]) for c in session_pool.call_args_list],
            [(0, 3), (0, 3)],
        )

    def test_revive_during_a_busy_shutdown_re_arms_without_a_second_reference(self):
        raw = _raw_pool()
        with self.driver(raw) as (session_pool, _):
            a = self.started("a")
            a._write_stop.set()  # busy shutdown(): writer stopped, pool kept for the stragglers
            with oracle_plugin._LIVE_PROVIDERS_LOCK:
                oracle_plugin._LIVE_PROVIDERS.discard(a)
            self.assertTrue(a._revive_with_last_config())
        self.assertEqual(session_pool.call_count, 1)
        self.assertEqual(a.health()["pool_holders"], 1)
        a._finish_shutdown_when_idle(
            [], a._pool
        )  # the deferred teardown finds it re-armed
        raw.close.assert_not_called()
        self.assertIsNotNone(a._pool)

    def test_failed_revive_leaves_no_reference_behind(self):
        with self.driver(
            _raw_pool("first"), RuntimeError("ORA-12541: Cannot connect. No listener")
        ):
            a = self.started("a")
            a.shutdown()
            self.assertFalse(a._revive_with_last_config())
        self.assertIsNone(a._pool)
        self.assertIsNone(a._pool_ref)
        self.assertEqual(_registry(), [])


class TestFailurePolicy(SharedPoolCase):
    def test_build_error_fails_closed_and_is_not_remembered(self):
        good = _raw_pool("good")
        with self.driver(
            RuntimeError("ORA-12541: Cannot connect. No listener"), good
        ) as (session_pool, _):
            a = self.started("a")
            self.assertFalse(a._initialized)
            self.assertIn("ORA-12541", a._init_error)
            self.assertEqual(_registry(), [])
            b = self.started("b")
        self.assertEqual(session_pool.call_count, 2)
        self.assertTrue(b._initialized)

    def test_init_error_never_shows_the_password(self):
        with self.driver(RuntimeError("ORA-01017: invalid credential first-secret")):
            a = self.started("a")
        self.assertNotIn("first-secret", a._init_error)

    def test_failed_bootstrap_of_a_joined_pool_leaves_it_to_its_holders(self):
        """A provider that fails on a pool others hold gives its reference
        back; the pool is not closed under them."""
        raw = _raw_pool()

        def ensure(provider):
            if provider._schema_policy == "REQUIRE_EXISTING":
                raise RuntimeError("ORA-00942: table or view does not exist")

        with self.driver(raw, ensure=ensure):
            a = self.started("a")
            with patch.dict(
                os.environ, {"HERMES_ORACLE_SCHEMA_POLICY": "REQUIRE_EXISTING"}
            ):
                b = self.started("b")
        self.assertFalse(b._initialized)
        self.assertIn("ORA-00942", b._init_error)
        raw.close.assert_not_called()
        self.assertEqual(a.health()["pool_holders"], 1)

    def test_dead_shared_pool_is_evicted_not_joined(self):
        """A pool that can no longer open a session must not be pinned by the
        providers still holding it: the next one gets a fresh pool."""
        dead, fresh = _raw_pool("dead"), _raw_pool("fresh")
        with self.driver(dead, fresh) as (session_pool, _):
            a = self.started("a")
            dead.acquire.side_effect = RuntimeError(
                "DPY-4005: timed out waiting for the connection pool"
            )
            with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
                b = self.started("b")
            c = self.started("c")
        self.assertTrue(any("liveness check" in line for line in logs.output))
        self.assertEqual(session_pool.call_count, 2)
        self.assertTrue(b._initialized)
        self.assertIs(b._pool._p, fresh)
        self.assertIs(c._pool, b._pool)  # the fresh pool is the registry's now
        self.assertIs(a._pool._p, dead)  # its holder keeps it until it lets go
        dead.close.assert_not_called()
        a.shutdown()
        dead.close.assert_called_once_with()
        fresh.close.assert_not_called()
        self.assertEqual(len(_registry()), 1)

    def test_holder_of_an_evicted_pool_moves_over_on_its_next_initialize(self):
        dead, fresh = _raw_pool("dead"), _raw_pool("fresh")
        with self.driver(dead, fresh) as (session_pool, _):
            a = self.started("a")
            dead.acquire.side_effect = RuntimeError(
                "DPY-4005: timed out waiting for the connection pool"
            )
            b = self.started("b")
            a.initialize("a-next-session")
        self.assertEqual(session_pool.call_count, 2)
        self.assertIs(a._pool, b._pool)
        dead.close.assert_called_once_with()
        self.assertEqual(b.health()["pool_holders"], 2)

    def test_one_stale_session_is_dropped_and_the_pool_is_kept(self):
        """A pooled session the server closed says nothing about the pool:
        drop it and check once more, as a search does."""
        raw = _raw_pool()
        with self.driver(raw, _raw_pool("unused")) as (session_pool, _):
            a = self.started("a")
            stale, healthy = MagicMock(name="stale"), MagicMock(name="healthy")
            stale.cursor.return_value.__enter__.return_value.execute.side_effect = (
                RuntimeError("ORA-03113: end-of-file on communication channel")
            )
            raw.acquire.side_effect = [stale, healthy]
            b = self.started("b")
        self.assertEqual(session_pool.call_count, 1)
        self.assertTrue(b._initialized)
        self.assertIs(a._pool, b._pool)
        raw.drop.assert_called_once_with(stale)

    def test_saturated_pool_is_busy_not_dead(self):
        raw = _raw_pool()
        with self.driver(raw, _raw_pool("unused")) as (session_pool, _):
            a = self.started("a")
            raw.busy = 6  # every session borrowed
            raw.acquire.side_effect = RuntimeError(
                "DPY-4005: timed out waiting for the connection pool"
            )
            b = self.started("b")
        self.assertEqual(session_pool.call_count, 1)
        self.assertTrue(b._initialized)
        self.assertIs(a._pool, b._pool)

    def test_unreachable_database_fails_closed_on_the_fresh_pool_too(self):
        dead, also_dead = _raw_pool("dead"), _raw_pool("also_dead")
        with self.driver(dead, also_dead):
            a = self.started("a")
            for raw in (dead, also_dead):
                raw.acquire.side_effect = RuntimeError(
                    "ORA-12541: Cannot connect. No listener"
                )
            b = self.started("b")
        self.assertFalse(b._initialized)
        self.assertIn("ORA-12541", b._init_error)
        also_dead.close.assert_called_once_with(force=True)
        self.assertIsNotNone(a._pool)  # untouched
        self.assertEqual(_registry(), [])

    def test_dropped_provider_cannot_pin_the_pool(self):
        """A provider collected without shutdown() gives its reference back at
        the next registry operation; its private pool used to go with it."""
        raw = _raw_pool()
        with self.driver(raw, _raw_pool("next"), record=False):
            a = self.started("a")
            b = self.started("b")
            self._clear_live()
            del a
            gc.collect()
            self.assertEqual(b.health()["pool_holders"], 2)  # not yet released
            b.shutdown()  # a registry operation: the orphan is released too
            raw.close.assert_called_once_with()
            self.assertEqual(_registry(), [])

    def test_only_reference_dropped_is_reclaimed_by_the_next_initialize(self):
        raw, nxt = _raw_pool("raw"), _raw_pool("next")
        with self.driver(raw, nxt, record=False) as (session_pool, _):
            a = self.started("a")
            self._clear_live()
            del a
            gc.collect()
            self.assertEqual(len(_registry()), 1)
            b = self.started("b")
        raw.close.assert_called_once_with()
        self.assertEqual(session_pool.call_count, 2)
        self.assertIs(b._pool._p, nxt)

    def test_waiting_for_a_build_that_never_ends_fails_closed(self):
        key = oracle_plugin._pool_registry_key("fp", "pw")
        building = threading.Event()
        finish = threading.Event()

        def slow_build():
            building.set()
            finish.wait(5)
            return _raw_pool()

        holder_a, holder_b = Provider(), Provider()
        refs = []
        builder = threading.Thread(
            target=lambda: refs.append(
                oracle_plugin._acquire_shared_pool(key, slow_build, 5.0, holder_a)
            )
        )
        builder.start()
        self.assertTrue(building.wait(5))
        with self.assertRaises(oracle_plugin._SharedBootstrapFailed):
            oracle_plugin._acquire_shared_pool(
                key, lambda: self.fail("second build"), 0.05, holder_b
            )
        finish.set()
        builder.join(5)
        self.assertEqual(len(refs), 1)
        self.assertEqual(
            len(refs[0].shared.tokens), 1
        )  # the waiter left nothing behind


class TestDeadPoolEvictionFaultInjection(SharedPoolCase):
    """#59: the dead-pool eviction path, forced end to end.

    PR #55 covered the path with unit tests; during its verification the
    driver never exercised it, because the throwaway Oracle Free container
    replaced killed sessions automatically, so no eviction was ever needed.
    These tests spoof a connection-error response at the driver boundary --
    the mocked SessionPool hands out a pool whose acquire() raises -- and
    drive the whole contract through the public initialize()/shutdown()
    surface: the failed liveness round trip evicts the pool, the pool is
    rebuilt exactly once, holders keep theirs until release and move over on
    their next initialize, and the WARNING stays password-scrubbed.

    No sleep synchronizes anything: every step runs on this thread and
    completes before the next begins, and the fault is armed between two
    initialize() calls by setting the dead pool's acquire side effect.
    Nothing else touches the pool in between (the fixture switches the
    startup scan off), so the ordering is forced, not waited for.
    """

    def test_connection_error_at_the_driver_boundary_evicts_rebuilds_once_and_moves_holders_over(
        self,
    ):
        dead, fresh = _raw_pool("dead"), _raw_pool("fresh")
        # The spoofed response: a connection error where the driver would
        # answer, carrying the password the way an echoed connect string
        # would, so the WARNING's scrubbing is exercised as well.
        fault = RuntimeError(
            "ORA-12541: TNS:cannot connect; credential first-secret rejected"
        )
        with self.driver(dead, fresh) as (session_pool, ensure_schema):
            a = self.started("a")  # builds the pool and runs the bootstrap
            c = self.started("c")  # joins it: a second holder
            self.assertEqual(session_pool.call_count, 1)
            self.assertIs(a._pool._p, dead)
            self.assertIs(c._pool._p, dead)

            # Arm the fault: from here the dead pool cannot open a session.
            dead.acquire.side_effect = fault

            with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
                b = self.started(
                    "b"
                )  # joins the dead pool, fails its liveness round trip

            # The failed round trip evicted the dead pool and rebuilt once.
            self.assertTrue(b._initialized, b._init_error)
            self.assertEqual(
                session_pool.call_count, 2
            )  # the rebuild happened exactly once
            self.assertEqual(
                ensure_schema.call_count, 1
            )  # ... and repeated no bootstrap
            self.assertIs(b._pool._p, fresh)
            self.assertEqual(len(_registry()), 1)
            self.assertIs(_registry()[0], b._pool_ref.shared)
            self.assertTrue(a._pool_ref.shared.retired)  # the holder sees it evicted
            # The rebuilt pool passed its own liveness round trip.
            self.assertEqual(_statements(fresh), ["SELECT 1 FROM DUAL"])

            # The WARNING names the failure and stays password-scrubbed.
            warnings = [line for line in logs.output if "liveness check" in line]
            self.assertEqual(len(warnings), 1)
            self.assertIn("ORA-12541", warnings[0])
            self.assertIn("******", warnings[0])
            self.assertNotIn("first-secret", "\n".join(logs.output))

            # Holders keep the dead pool until they let go of it.
            self.assertIs(a._pool._p, dead)
            self.assertIs(c._pool._p, dead)
            dead.close.assert_not_called()

            # The registry never hands the dead pool out again: the next
            # provider joins the fresh one, and still exactly two builds.
            d = self.started("d")
            self.assertEqual(session_pool.call_count, 2)
            self.assertIs(d._pool, b._pool)

            # A holder moves over on its next initialize, giving the dead
            # pool up then; the last holder to let go closes it.
            a.initialize("a-next-session")
            self.assertIs(a._pool, b._pool)
            self.assertEqual(session_pool.call_count, 2)
            self.assertEqual(b.health()["pool_holders"], 3)  # b, d and a
            dead.close.assert_not_called()  # c still holds it
            c.shutdown()
            dead.close.assert_called_once_with()
            fresh.close.assert_not_called()

            b.shutdown()
            d.shutdown()
            fresh.close.assert_not_called()  # a still holds the fresh pool
            a.shutdown()
        fresh.close.assert_called_once_with()
        self.assertEqual(_registry(), [])


if __name__ == "__main__":
    unittest.main()
