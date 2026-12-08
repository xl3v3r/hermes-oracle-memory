"""#69: which rows the start-up scan re-queues, and how often it runs.

The scan (_requeue_null_embeddings) claims rows left without an embedding by
two conditions, and each uses its own id:

- the skill-corpus prefix skill:<id>: uses the profile's own id
  (get_host_id(): <host>-<profile> for a named profile);
- the metadata.host tag uses the bare host id (_bare_host_id()), the tag the
  mirror rows of the built-in memory tool carry on every profile (#14).

For the default profile and for an explicit HERMES_HOST_ID the two ids are
the same. The scan runs once per process for each pair of pool configuration
and host id, so every profile a process serves gets its own.
Fully mocked; no database.
"""

import os
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402

Provider = oracle_plugin.OracleMemoryProvider
IDENTITY_VARS = ("HERMES_HOST_ID", "HOSTNAME", "HERMES_HOME")
USER = "what is the schedule of the billing export"
MESSAGES = [{"role": "user", "content": "a message long enough to be kept as session notes"}]


def _provider():
    p = Provider()
    p._table = "HERMES_AGENT_MEMORY"
    p._onnx_model = "BGE_BASE_EN_V1_5"
    p._session_id = "sess-1"
    p._agent_context = "primary"
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = 1
    cur.fetchall.return_value = []
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    return p, conn, cur


@contextmanager
def _identity(hostname="TestBox.example.net", profile=None, explicit=None):
    """The environment of one Hermes profile on a host called *hostname*:
    the default profile, or the named one; *explicit* sets HERMES_HOST_ID."""
    env = {k: v for k, v in os.environ.items() if k not in IDENTITY_VARS}
    env["HOSTNAME"] = hostname
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        if profile:
            home = root / "profiles" / profile
            home.mkdir(parents=True)
            env["HERMES_HOME"] = str(home)
        if explicit:
            env["HERMES_HOST_ID"] = explicit
        with patch.dict(os.environ, env, clear=True), \
                patch.dict(sys.modules, {"hermes_constants": None}), \
                patch("pathlib.Path.home", return_value=root):
            yield


def _scan_binds(p, cur, **kwargs):
    p._requeue_null_embeddings(**kwargs)
    return cur.execute.call_args[0][1]


def _mirror_tag(p):
    """The metadata.host tag of the row a write of the built-in memory tool
    is mirrored to, read when the hook is called."""
    with patch.object(p, "_queue_memory_mirror") as queued:
        p.on_memory_write("add", "memory", "likes tea")
    return queued.call_args[0][0]["insert"]["metadata"]["host"]


class TestWhichIdEachConditionBinds(unittest.TestCase):
    def test_named_profile_binds_the_bare_id_for_the_tag_and_its_own_id_for_the_prefix(self):
        p, _, cur = _provider()
        with _identity(profile="work"):
            binds = _scan_binds(p, cur)
            tag = _mirror_tag(p)
            self.assertEqual(oracle_plugin.get_host_id(), "testbox-work")
        self.assertEqual(binds, {
            "n": oracle_plugin._BACKFILL_STARTUP_LIMIT,
            "host": "testbox",
            "skill_pfx": "skill:testbox-work:%",
        })
        # The id the scan asks for is the id the profile's mirror rows carry.
        self.assertEqual(binds["host"], tag)

    def test_default_profile_binds_one_id_for_both(self):
        p, _, cur = _provider()
        with _identity():
            binds = _scan_binds(p, cur)
            tag = _mirror_tag(p)
        self.assertEqual(binds, {
            "n": oracle_plugin._BACKFILL_STARTUP_LIMIT,
            "host": "testbox",
            "skill_pfx": "skill:testbox:%",
        })
        self.assertEqual(binds["host"], tag)

    def test_explicit_host_id_is_bound_verbatim_for_both_under_a_named_profile(self):
        p, _, cur = _provider()
        with _identity(hostname="Other", profile="work", explicit="Box-1"):
            binds = _scan_binds(p, cur)
            tag = _mirror_tag(p)
        self.assertEqual(binds, {
            "n": oracle_plugin._BACKFILL_STARTUP_LIMIT,
            "host": "Box-1",
            "skill_pfx": "skill:Box-1:%",
        })
        self.assertEqual(binds["host"], tag)

    def test_the_statement_keeps_its_two_conditions(self):
        p, _, cur = _provider()
        with _identity(profile="work"):
            p._requeue_null_embeddings(limit=7)
        sql = " ".join(cur.execute.call_args[0][0].split())
        self.assertIn(
            "WHERE embedding IS NULL AND content IS NOT NULL "
            "AND (memory_id LIKE :skill_pfx ESCAPE '\\' "
            "OR JSON_VALUE(JSON_QUERY(metadata, '$' RETURNING JSON), '$.host') = :host) "
            "ORDER BY created_at DESC FETCH FIRST :n ROWS ONLY",
            sql,
        )
        self.assertEqual(cur.execute.call_args[0][1]["n"], 7)

    def test_ids_handed_in_are_bound_as_given(self):
        # The start-up scan hands in both ids, resolved where it was
        # scheduled; neither is resolved again.
        p, _, cur = _provider()
        with patch.object(oracle_plugin, "get_host_id") as profile_id, \
                patch.object(oracle_plugin, "_bare_host_id") as bare_id:
            binds = _scan_binds(p, cur, host_id="hosta-work", bare_host_id="hosta")
        self.assertEqual(binds["host"], "hosta")
        self.assertEqual(binds["skill_pfx"], "skill:hosta-work:%")
        profile_id.assert_not_called()
        bare_id.assert_not_called()

    def test_an_id_not_handed_in_is_resolved_on_its_own(self):
        # One id says nothing about the other: a caller that names only the
        # profile's id does not get it as the tag, and the other way round.
        p, _, cur = _provider()
        with patch.object(oracle_plugin, "get_host_id", return_value="hostb-dev"), \
                patch.object(oracle_plugin, "_bare_host_id", return_value="hostb"):
            only_profile = dict(_scan_binds(p, cur, host_id="hosta-work"))
            only_bare = dict(_scan_binds(p, cur, bare_host_id="hosta"))
        self.assertEqual((only_profile["skill_pfx"], only_profile["host"]), ("skill:hosta-work:%", "hostb"))
        self.assertEqual((only_bare["skill_pfx"], only_bare["host"]), ("skill:hostb-dev:%", "hosta"))

    def test_wildcards_are_escaped_in_the_prefix_and_left_alone_in_the_tag(self):
        # The prefix is a LIKE pattern, the tag an equality: an explicit
        # HERMES_HOST_ID is used verbatim, so only the pattern needs escaping.
        p, _, cur = _provider()
        binds = _scan_binds(p, cur, host_id="Box%1_a", bare_host_id="Box%1_a")
        self.assertEqual(binds["skill_pfx"], "skill:Box\\%1\\_a:%")
        self.assertEqual(binds["host"], "Box%1_a")


class TestCaptureRowsMatchNeitherCondition(unittest.TestCase):
    """#28: the turn, session and skill-use rows are stored without an
    embedding on purpose. They carry no host tag and no skill-corpus id, so
    neither condition of the scan can claim them, under any profile."""

    def _capture_rows(self, p):
        p._tuning = dict(oracle_plugin._read_tuning(use_module_values=True),
                         capture=frozenset({"turn", "session", "skill_usage"}))
        p._queue_background_insert = MagicMock()
        p.sync_turn(USER, "it runs nightly")
        p.on_session_end(MESSAGES)
        p._on_skill_lifecycle_impl(action="used", skill_name="pdf", session_id="sess-1")
        return [c.kwargs for c in p._queue_background_insert.call_args_list]

    def test_no_capture_row_carries_a_host_tag_or_a_skill_corpus_id(self):
        for profile, explicit in ((None, None), ("work", None), ("work", "Box-1")):
            with self.subTest(profile=profile, explicit=explicit):
                p, _, cur = _provider()
                with _identity(profile=profile, explicit=explicit):
                    binds = _scan_binds(p, cur)
                    rows = self._capture_rows(p)
                self.assertEqual(len(rows), 3)
                # The pattern is the literal prefix and one trailing wildcard.
                prefix = binds["skill_pfx"][:-1]
                self.assertTrue(prefix.startswith("skill:") and prefix.endswith(":"), prefix)
                self.assertNotIn("%", prefix)
                for row in rows:
                    self.assertFalse(row["embed"], row)
                    # metadata.host is absent: the tag condition compares NULL.
                    self.assertNotIn("host", row["metadata"], row)
                    self.assertFalse(row["memory_id"].startswith("skill:"), row)

    def test_a_mirror_row_is_what_the_tag_condition_is_for(self):
        # The contrast: the one row kind the provider writes with a host tag
        # outside the skill corpus, and the tag is the one the scan binds.
        p, _, cur = _provider()
        with _identity(profile="work"):
            binds = _scan_binds(p, cur)
            with patch.object(p, "_queue_memory_mirror") as queued:
                p.on_memory_write("add", "memory", "likes tea")
        row = queued.call_args[0][0]["insert"]
        self.assertTrue(row["memory_id"].startswith("md_"))
        self.assertEqual(row["metadata"]["host"], binds["host"])
        self.assertNotIn("embed", row)  # embedded like any explicit write


def _scan_provider(fingerprint):
    """A started provider as _start_backfill_scan sees it, with the scan
    itself replaced by a recorder."""
    p = Provider()
    p._pool = MagicMock()
    p._onnx_model = "BGE_BASE_EN_V1_5"
    p._agent_context = "primary"
    p._pool_fingerprint = fingerprint
    return p


class TestOnceForEachPoolConfigurationAndHostId(unittest.TestCase):
    def setUp(self):
        self.fingerprint = "fp-scan-key-%d" % id(self)
        self.addCleanup(self._forget)

    def _forget(self):
        with oracle_plugin._BACKFILL_SCANNED_LOCK:
            for key in [k for k in oracle_plugin._BACKFILL_SCANNED if self.fingerprint in k[0]]:
                oracle_plugin._BACKFILL_SCANNED.discard(key)

    def _start(self, scan, host_id, bare_host_id, fingerprint=None):
        """One provider's _start_backfill_scan under the given ids; returns
        once its scan thread, if one was started, has finished."""
        p = _scan_provider(fingerprint or self.fingerprint)
        with patch.object(oracle_plugin, "get_host_id", return_value=host_id), \
                patch.object(oracle_plugin, "_bare_host_id", return_value=bare_host_id), \
                patch.object(p, "_requeue_null_embeddings", scan):
            p._start_backfill_scan()
            if p._backfill_scan_thread is not None:
                p._backfill_scan_thread.join(5)
                self.assertFalse(p._backfill_scan_thread.is_alive())
        return p

    def test_two_profiles_on_one_pool_configuration_each_get_a_scan(self):
        scan = MagicMock(return_value=0)
        first = self._start(scan, "testbox-work", "testbox")
        second = self._start(scan, "testbox-dev", "testbox")
        self.assertIsNotNone(first._backfill_scan_thread)
        self.assertIsNotNone(second._backfill_scan_thread)
        self.assertEqual([c.kwargs for c in scan.call_args_list], [
            {"host_id": "testbox-work", "bare_host_id": "testbox"},
            {"host_id": "testbox-dev", "bare_host_id": "testbox"},
        ])

    def test_a_named_profile_after_the_default_profile_gets_its_scan(self):
        scan = MagicMock(return_value=0)
        self._start(scan, "testbox", "testbox")
        self._start(scan, "testbox-work", "testbox")
        self.assertEqual([c.kwargs for c in scan.call_args_list], [
            {"host_id": "testbox", "bare_host_id": "testbox"},
            {"host_id": "testbox-work", "bare_host_id": "testbox"},
        ])

    def test_a_second_provider_of_the_same_profile_does_not_scan_again(self):
        scan = MagicMock(return_value=0)
        first = self._start(scan, "testbox-work", "testbox")
        second = self._start(scan, "testbox-work", "testbox")
        self.assertIsNotNone(first._backfill_scan_thread)
        self.assertIsNone(second._backfill_scan_thread)
        scan.assert_called_once_with(host_id="testbox-work", bare_host_id="testbox")

    def test_the_same_provider_does_not_scan_twice(self):
        scan = MagicMock(return_value=0)
        p = _scan_provider(self.fingerprint)
        with patch.object(oracle_plugin, "get_host_id", return_value="testbox-work"), \
                patch.object(oracle_plugin, "_bare_host_id", return_value="testbox"), \
                patch.object(p, "_requeue_null_embeddings", scan):
            p._start_backfill_scan()
            thread = p._backfill_scan_thread
            self.assertIsNotNone(thread)
            thread.join(5)
            p._start_backfill_scan()
            self.assertIs(p._backfill_scan_thread, thread)
        self.assertEqual(scan.call_count, 1)

    def test_another_pool_configuration_is_another_scan_for_the_same_profile(self):
        scan = MagicMock(return_value=0)
        self._start(scan, "testbox-work", "testbox")
        self._start(scan, "testbox-work", "testbox", fingerprint=self.fingerprint + "-other-table")
        self.assertEqual(scan.call_count, 2)

    def test_subagents_and_providers_without_a_model_never_scan(self):
        scan = MagicMock(return_value=0)
        for change in ({"_agent_context": "subagent"}, {"_onnx_model": ""}):
            p = _scan_provider(self.fingerprint)
            for name, value in change.items():
                setattr(p, name, value)
            with patch.object(oracle_plugin, "get_host_id", return_value="testbox-work"), \
                    patch.object(oracle_plugin, "_bare_host_id", return_value="testbox"), \
                    patch.object(p, "_requeue_null_embeddings", scan):
                p._start_backfill_scan()
            self.assertIsNone(p._backfill_scan_thread)
        scan.assert_not_called()
        # Neither took the profile's turn: its first primary provider scans.
        self._start(scan, "testbox-work", "testbox")
        scan.assert_called_once_with(host_id="testbox-work", bare_host_id="testbox")

    def test_both_ids_are_resolved_where_the_scan_is_scheduled(self):
        # The scan thread may not see the profile of the session that
        # started it (#14, #41), so it is handed both ids and resolves none.
        resolved_on = []
        release = threading.Event()

        def profile_id():
            resolved_on.append(("profile", threading.current_thread()))
            return "testbox-work"

        def bare_id():
            resolved_on.append(("bare", threading.current_thread()))
            return "testbox"

        p, _, cur = _provider()
        p._pool_fingerprint = self.fingerprint
        run = p._requeue_null_embeddings

        def held(**kwargs):
            release.wait(5)
            return run(**kwargs)

        with patch.object(oracle_plugin, "get_host_id", profile_id), \
                patch.object(oracle_plugin, "_bare_host_id", bare_id), \
                patch.object(p, "_requeue_null_embeddings", held):
            p._start_backfill_scan()
            scheduled = list(resolved_on)
            release.set()
            thread = p._backfill_scan_thread
            self.assertIsNotNone(thread)
            thread.join(5)
        here = threading.current_thread()
        self.assertEqual(sorted(scheduled), sorted([("profile", here), ("bare", here)]))
        self.assertEqual(resolved_on, scheduled)  # nothing resolved on the scan thread
        binds = cur.execute.call_args[0][1]
        self.assertEqual((binds["skill_pfx"], binds["host"]), ("skill:testbox-work:%", "testbox"))

    def test_one_scan_for_each_profile_under_a_race(self):
        ids = {"work": ("testbox-work", "testbox"), "dev": ("testbox-dev", "testbox")}
        gate = threading.Barrier(8)
        scans, scans_lock = [], threading.Lock()
        providers = [(_scan_provider(self.fingerprint), name) for name in ("work", "dev") * 4]

        def profile_id():
            return ids[threading.current_thread().name.split(":")[1]][0]

        def bare_id():
            return ids[threading.current_thread().name.split(":")[1]][1]

        def record(self_, **kwargs):
            with scans_lock:
                scans.append(kwargs)
            return 0

        def start(p):
            gate.wait(5)
            p._start_backfill_scan()

        with patch.object(oracle_plugin, "get_host_id", profile_id), \
                patch.object(oracle_plugin, "_bare_host_id", bare_id), \
                patch.object(Provider, "_requeue_null_embeddings", record):
            threads = [threading.Thread(target=start, args=(p,), name=f"start:{name}") for p, name in providers]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            for p, _ in providers:
                if p._backfill_scan_thread is not None:
                    p._backfill_scan_thread.join(5)
        self.assertEqual(sorted(s["host_id"] for s in scans), ["testbox-dev", "testbox-work"])
        self.assertEqual({s["bare_host_id"] for s in scans}, {"testbox"})
        self.assertEqual(sum(p._backfill_scan_thread is not None for p, _ in providers), 2)


class TestEveryProfileAProcessStartsGetsItsScan(unittest.TestCase):
    """The same through initialize(): providers of two profiles with one
    database configuration share one pool, and each profile's first provider
    runs the scan with that profile's ids."""

    def setUp(self):
        self.secrets = {
            "OCI_DB_USER": "ADMIN", "OCI_DB_PASSWORD": "first-secret",
            "OCI_DB_DSN": "dsn_scan_profiles_%d" % id(self),
        }
        get_secret = patch.object(oracle_plugin, "get_secret", side_effect=lambda k, d=None: self.secrets.get(k, d))
        get_secret.start()
        self.addCleanup(get_secret.stop)
        oracle_plugin._reset_pool_registry()
        self.addCleanup(oracle_plugin._reset_pool_registry)
        self.addCleanup(self._clear)

    def _clear(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()
        with oracle_plugin._BACKFILL_SCANNED_LOCK:
            for key in [k for k in oracle_plugin._BACKFILL_SCANNED if self.secrets["OCI_DB_DSN"] in k[0]]:
                oracle_plugin._BACKFILL_SCANNED.discard(key)

    def test_two_profiles_one_pool_two_scans(self):
        raw = MagicMock(name="pool")
        raw.busy, raw.max = 0, 6
        started = []

        def start(profile):
            p = Provider()
            with _identity(profile=profile):
                p.initialize(f"session-{profile or 'default'}-{len(started)}")
            if p._backfill_scan_thread is not None:
                p._backfill_scan_thread.join(5)
            started.append(p)
            return p

        with patch("oracledb.SessionPool", return_value=raw) as session_pool, \
                patch.object(Provider, "_ensure_schema", autospec=True), \
                patch.object(Provider, "_requeue_null_embeddings", autospec=True, return_value=0) as scan:
            work, dev, default, work_again = start("work"), start("dev"), start(None), start("work")
        self.assertTrue(all(p._initialized for p in started), [p._init_error for p in started])
        self.assertEqual(session_pool.call_count, 1)  # one pool configuration, one pool
        self.assertEqual(len({p._pool_fingerprint for p in started}), 1)
        self.assertEqual([(c.args[0], c.kwargs) for c in scan.call_args_list], [
            (work, {"host_id": "testbox-work", "bare_host_id": "testbox"}),
            (dev, {"host_id": "testbox-dev", "bare_host_id": "testbox"}),
            (default, {"host_id": "testbox", "bare_host_id": "testbox"}),
        ])
        self.assertIsNone(work_again._backfill_scan_thread)


if __name__ == "__main__":
    unittest.main()
