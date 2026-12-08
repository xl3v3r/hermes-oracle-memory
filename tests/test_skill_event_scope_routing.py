"""#66: a user-scoped provider is never the target of another session's skill event.

Skill-corpus rows and usage telemetry are operator-level data (#40). A
user-scoped provider skips them by design, so it must not be where the routing
of a skill event ends, unless the event comes from that provider's own session
(then the skip is the intended outcome, with no WARNING and no count).

1. An event without a usable session id that reaches a live user-scoped
   hook-bound provider is written by an eligible live peer (not user-scoped,
   pool open, not shutting down). Without such a peer it is reported: one
   WARNING naming the skill and the action, counted under
   write_drops["lifecycle"].
2. A shut-down user-scoped provider is not revived for a skill event: no pool
   is opened to do nothing. The event is routed or reported as in 1.
3. An operator-level hook-bound provider behaves as before: it writes the
   event itself, is revived after a shutdown, or hands over to a live peer.

Every event goes in through the public hook. Fully mocked; no database.
"""

import itertools
import os
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
import __init__ as oracle_plugin

GLOBAL = oracle_plugin._SCOPE_GLOBAL
ALICE = "scope-alice"
BOB = "scope-bob"
OPERATOR_SCOPES = (GLOBAL, None)  # the operator's rows; scope mode off
ZERO = {"background": 0, "lifecycle": 0}
ONE_EVENT = {"background": 0, "lifecycle": 1}

_TABLE_SEQ = itertools.count(1)


def _capture_skill_usage():
    return dict(
        oracle_plugin._read_tuning(use_module_values=True),
        capture=frozenset({"skill_usage"}),
    )


def _live_provider(sid, scope):
    """A registered provider with a mocked pool, as initialize() leaves one."""
    p = oracle_plugin.OracleMemoryProvider()
    p._pool = MagicMock()
    p._initialized = True
    p._session_id = sid
    p._scope_id = scope
    p._tuning = _capture_skill_usage()
    oracle_plugin._register_live_provider(p)
    return p


class _Driver:
    """The mocked secrets and driver of one provider. Each has a table name of
    its own, so no other provider of the process holds a pool of the same
    configuration: re-opening this one's pool has to call the constructor."""

    def __init__(self):
        self.secrets = {
            "OCI_DB_USER": "ADMIN",
            "OCI_DB_PASSWORD": "***",
            "OCI_DB_DSN": "test_dsn_low",
            "HERMES_ORACLE_TABLE": f"scope_route_{next(_TABLE_SEQ)}",
        }
        self.pool_constructor = MagicMock(side_effect=lambda **_kwargs: MagicMock())

    @contextmanager
    def patched(self, provider):
        with patch.object(oracle_plugin, "get_secret", side_effect=lambda key, *_a: self.secrets.get(key)), \
                patch("oracledb.SessionPool", self.pool_constructor), \
                patch.object(provider, "_ensure_schema"):
            yield


def _shut_down_provider(case, sid, scope):
    """Initialize a provider against a mocked driver, bind it to *scope* and
    shut it down: a retired hook-bound instance that still has the
    configuration it started with. Returns the provider and its driver."""
    p = oracle_plugin.OracleMemoryProvider()
    driver = _Driver()
    with driver.patched(p):
        p.initialize(sid)
        case.assertIsNotNone(p._pool, p._init_error)
        p._scope_id = scope
        p._tuning = _capture_skill_usage()
        p.shutdown()
    case.assertIsNone(p._pool)
    case.assertEqual(driver.pool_constructor.call_count, 1)
    case.assertNotIn(p, list(oracle_plugin._LIVE_PROVIDERS))
    return p, driver


@contextmanager
def _skill_home(*skills):
    """A Hermes home in a temp dir that holds *skills*."""
    with tempfile.TemporaryDirectory() as td:
        home = Path(td).resolve()
        for name in skills:
            d = home / ".hermes" / "skills" / name
            d.mkdir(parents=True)
            (d / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: d\n---\n\nBody\n", encoding="utf-8"
            )
        with patch("pathlib.Path.home", return_value=home), \
                patch.dict(sys.modules, {"hermes_constants": None}):
            yield


def _join_writers(case, provider):
    """Wait for the lifecycle writers *provider* started; returns how many."""
    threads = list(provider._sync_threads)
    for t in threads:
        t.join(10)
        case.assertFalse(t.is_alive())
    return len(threads)


@contextmanager
def _usage_rows(case, provider):
    """The usage rows *provider*'s background writer stores while the block
    runs: yields the list and an Event set at the first row. The writer is
    stopped and joined on the way out."""
    rows, stored = [], threading.Event()

    def insert(**item):
        rows.append(item)
        stored.set()

    with patch.object(provider, "_insert", side_effect=insert):
        try:
            yield rows, stored
        finally:
            provider._write_stop.set()
            worker = provider._write_worker
            if worker is not None:
                worker.join(10)
                case.assertFalse(worker.is_alive())


def _messages(cm):
    return [r.getMessage() for r in cm.records]


class _LiveSetCase(unittest.TestCase):
    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            live = list(oracle_plugin._LIVE_PROVIDERS)
        for p in live:
            # Release the pool reference of a provider a test revived.
            if p._pool_ref is not None:
                p.shutdown()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def assert_reported_once(self, cm, action, skill):
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertEqual(cm.records[0].levelname, "WARNING")
        self.assertTrue(msgs[0].startswith("on_skill_lifecycle: dropping "), msgs[0])
        self.assertIn(f"dropping {action} event", msgs[0])
        self.assertIn(f"'{skill}'", msgs[0])


class TestLiveUserScopedBoundProvider(_LiveSetCase):
    """Case 1 of #66: the hook is bound to a live user-scoped provider and the
    event names no session of this process. The provider's own hook would
    skip it, so the routing must not end there."""

    def test_content_event_without_session_id_is_written_by_the_eligible_peer(self):
        for scope in OPERATOR_SCOPES:
            with self.subTest(peer_scope=scope):
                bound = _live_provider("sess-user", ALICE)
                peer = _live_provider("sess-op", scope)
                with _skill_home(), \
                        patch.object(peer, "_skill_ingest_once") as peer_ingest, \
                        patch.object(bound, "_skill_ingest_once") as bound_ingest, \
                        self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                    bound.on_skill_lifecycle("edited", "some-skill")
                    self.assertEqual(_join_writers(self, peer), 1, "the eligible peer started no writer")
                    self.assertEqual(_join_writers(self, bound), 0)
                peer_ingest.assert_called_once()
                self.assertEqual(peer_ingest.call_args[0][0], "some-skill")
                bound_ingest.assert_not_called()
                self.assertEqual(bound.health()["write_drops"], ZERO)
                self.assertEqual(peer.health()["write_drops"], ZERO)
                self.tearDown()

    def test_archive_event_without_session_id_is_run_by_the_eligible_peer(self):
        bound = _live_provider("sess-user", ALICE)
        peer = _live_provider("sess-op", GLOBAL)
        with _skill_home(), \
                patch.object(peer, "_skill_archive_once") as peer_archive, \
                patch.object(peer, "_skill_ingest_once") as peer_ingest, \
                self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            bound.on_skill_lifecycle({"action": "archived", "skill_name": "gone-skill"})
            self.assertEqual(_join_writers(self, peer), 1)
        peer_archive.assert_called_once()
        self.assertEqual(peer_archive.call_args[0][0], "gone-skill")
        peer_ingest.assert_not_called()
        self.assertEqual(bound.health()["write_drops"], ZERO)

    def test_usage_event_without_session_id_is_written_by_the_eligible_peer(self):
        bound = _live_provider("sess-user", ALICE)
        peer = _live_provider("sess-op", GLOBAL)
        with patch.object(bound, "_insert") as bound_insert, \
                self.assertNoLogs(oracle_plugin.logger, level="WARNING"), \
                _usage_rows(self, peer) as (rows, stored):
            bound.on_skill_lifecycle("loaded", skill_name="probe")
            self.assertTrue(stored.wait(10), "the eligible peer stored no usage row")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["metadata"], {"kind": "skill_usage", "skill": "probe", "action": "loaded"})
        # The row is the peer's own: its session, never the user's.
        self.assertEqual(rows[0]["session_id"], "sess-op")
        self.assertNotIn("sess-user", rows[0]["content"])
        bound_insert.assert_not_called()
        self.assertIsNone(bound._write_worker)  # the user-scoped provider queued nothing
        self.assertEqual(bound.health()["write_drops"], ZERO)
        self.assertEqual(peer.health()["write_drops"], ZERO)

    def test_event_with_a_session_id_no_live_provider_serves_goes_to_the_peer_too(self):
        bound = _live_provider("sess-user", ALICE)
        peer = _live_provider("sess-op", GLOBAL)
        with _skill_home(), \
                patch.object(peer, "_skill_ingest_once") as peer_ingest, \
                self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            bound.on_skill_lifecycle(action="patched", skill_name="some-skill", session_id="sess-ended")
            self.assertEqual(_join_writers(self, peer), 1)
        peer_ingest.assert_called_once()
        self.assertEqual(bound.health()["write_drops"], ZERO)

    def test_newest_eligible_peer_is_chosen_and_user_scoped_peers_are_passed_over(self):
        bound = _live_provider("sess-user", ALICE)
        older = _live_provider("sess-op-1", GLOBAL)
        newer = _live_provider("sess-op-2", GLOBAL)
        other_user = _live_provider("sess-user-2", BOB)  # the newest of all, not eligible
        with _skill_home(), \
                patch.object(older, "_skill_ingest_once") as older_ingest, \
                patch.object(newer, "_skill_ingest_once") as newer_ingest, \
                patch.object(other_user, "_skill_ingest_once") as user_ingest, \
                self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            bound.on_skill_lifecycle("edited", "some-skill")
            self.assertEqual(_join_writers(self, newer), 1)
        newer_ingest.assert_called_once()
        older_ingest.assert_not_called()
        user_ingest.assert_not_called()

    def test_without_an_eligible_peer_the_event_is_reported_and_counted(self):
        peers = {
            "no other provider": lambda: None,
            "a user-scoped peer": lambda: _live_provider("sess-user-2", BOB),
            "an operator peer that is shutting down": self._stopping_operator,
            "an operator peer whose pool is closed": self._closed_operator,
        }
        for name, make_peer in peers.items():
            with self.subTest(peer=name):
                bound = _live_provider("sess-user", ALICE)
                peer = make_peer()
                with _skill_home(), \
                        patch.object(bound, "_insert") as bound_insert, \
                        self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
                    bound.on_skill_lifecycle("edited", "some-skill")
                self.assert_reported_once(cm, "edited", "some-skill")
                self.assertEqual(_join_writers(self, bound), 0)
                bound_insert.assert_not_called()
                self.assertEqual(bound.health()["write_drops"], ONE_EVENT)
                if peer is not None:
                    self.assertEqual(_join_writers(self, peer), 0)
                    self.assertEqual(peer.health()["write_drops"], ZERO)
                self.tearDown()

    def _stopping_operator(self):
        p = _live_provider("sess-op", GLOBAL)
        p._write_stop.set()
        return p

    def _closed_operator(self):
        p = _live_provider("sess-op", GLOBAL)
        p._pool = None
        return p

    def test_usage_event_without_an_eligible_peer_is_reported_every_time(self):
        bound = _live_provider("sess-user", ALICE)
        _live_provider("sess-user-2", BOB)
        with patch.object(bound, "_insert") as bound_insert, \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            bound.on_skill_lifecycle("loaded", skill_name="probe", session_id="")
            bound.on_skill_lifecycle("used", skill_name="probe", session_id="")
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 2, msgs)  # every event, not once and then silence
        self.assertIn("dropping loaded event for skill 'probe'", msgs[0])
        self.assertIn("dropping used event for skill 'probe'", msgs[1])
        bound_insert.assert_not_called()
        self.assertIsNone(bound._write_worker)
        self.assertEqual(bound.health()["write_drops"], {"background": 0, "lifecycle": 2})

    def test_peer_that_cannot_start_its_writer_never_hands_the_event_back(self):
        # The one-hop limit of the existing routing: the peer's refused start
        # routes once more, to an ELIGIBLE provider only. The user-scoped
        # provider the event came through is not one, so it is reported once.
        bound = _live_provider("sess-user", ALICE)
        peer = _live_provider("sess-op", GLOBAL)
        with _skill_home(), \
                patch.object(peer, "_start_sync_thread", return_value=False) as peer_start, \
                patch.object(bound, "_schedule_skill_lifecycle") as bound_schedule, \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            bound.on_skill_lifecycle("edited", "some-skill")
        self.assertEqual(peer_start.call_count, 1)
        bound_schedule.assert_not_called()
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertIn("some-skill", msgs[0])
        self.assertIn("ingest", msgs[0])
        lost = bound.health()["write_drops"]["lifecycle"] + peer.health()["write_drops"]["lifecycle"]
        self.assertEqual(lost, 1)  # one event, counted once


class TestShutDownUserScopedBoundProvider(_LiveSetCase):
    """Case 2 of #66: the hook is bound to a user-scoped provider that has
    shut down. Re-opening its pool would serve nothing -- its hook skips skill
    events -- so it stays shut down and the event is routed or reported."""

    def test_without_an_eligible_peer_no_pool_is_opened_and_the_event_is_reported(self):
        peers = {
            "no other provider": lambda: None,
            "a user-scoped peer": lambda: _live_provider("sess-user-2", BOB),
        }
        for name, make_peer in peers.items():
            for action, skill in (("edited", "some-skill"), ("loaded", "probe")):
                with self.subTest(peer=name, action=action):
                    bound, driver = _shut_down_provider(self, "sess-user", ALICE)
                    make_peer()
                    with _skill_home("some-skill"), driver.patched(bound), \
                            patch.object(bound, "_insert_many", return_value=[]) as rows, \
                            patch.object(bound, "_insert") as usage_row, \
                            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
                        bound.on_skill_lifecycle(action, skill)
                        self.assertEqual(_join_writers(self, bound), 0)
                    self.assertEqual(driver.pool_constructor.call_count, 1)  # the start-up only
                    self.assert_reported_once(cm, action, skill)
                    rows.assert_not_called()
                    usage_row.assert_not_called()
                    self.assertEqual(bound.health()["write_drops"], ONE_EVENT)
                    self.assertIsNone(bound._pool)
                    self.assertIsNone(bound._pool_ref)
                    self.assertTrue(bound._write_stop.is_set())
                    self.assertNotIn(bound, list(oracle_plugin._LIVE_PROVIDERS))
                    self.tearDown()

    def test_with_an_eligible_peer_the_peer_writes_it_and_no_pool_is_opened(self):
        bound, driver = _shut_down_provider(self, "sess-user", ALICE)
        peer = _live_provider("sess-op", GLOBAL)
        with _skill_home(), driver.patched(bound), \
                patch.object(peer, "_skill_ingest_once") as peer_ingest, \
                self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            bound.on_skill_lifecycle("edited", "some-skill")
            self.assertEqual(_join_writers(self, peer), 1)
        peer_ingest.assert_called_once()
        self.assertEqual(driver.pool_constructor.call_count, 1)
        self.assertIsNone(bound._pool)
        self.assertNotIn(bound, list(oracle_plugin._LIVE_PROVIDERS))
        self.assertEqual(bound.health()["write_drops"], ZERO)

    def test_event_of_its_own_ended_session_is_not_a_reason_to_open_a_pool_either(self):
        # The session id on the event is the shut-down provider's own: no live
        # provider serves it, so it is not a usable id. Routed or reported.
        bound, driver = _shut_down_provider(self, "sess-user", ALICE)
        with _skill_home("some-skill"), driver.patched(bound), \
                patch.object(bound, "_insert_many", return_value=[]) as rows, \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            bound.on_skill_lifecycle(action="edited", skill_name="some-skill", session_id="sess-user")
            self.assertEqual(_join_writers(self, bound), 0)
        self.assertEqual(driver.pool_constructor.call_count, 1)
        self.assert_reported_once(cm, "edited", "some-skill")
        rows.assert_not_called()
        self.assertEqual(bound.health()["write_drops"], ONE_EVENT)
        self.assertNotIn(bound, list(oracle_plugin._LIVE_PROVIDERS))


class TestUsersOwnEventsAreSkippedByDesign(_LiveSetCase):
    """The skip that stays: an event of a user-scoped session reaches that
    session's provider, which writes nothing, logs nothing and counts nothing
    -- with or without an operator-level provider in the process."""

    EVENTS = (("edited", "some-skill"), ("archived", "some-skill"), ("loaded", "probe"), ("used", "probe"))

    def _assert_untouched(self, *providers):
        for p in providers:
            self.assertEqual(_join_writers(self, p), 0)
            self.assertIsNone(p._write_worker)
            self.assertEqual(p.health()["write_drops"], ZERO)
            self.assertEqual(p.health()["write_failures"], 0)

    def test_own_session_event_on_the_bound_provider_writes_logs_and_counts_nothing(self):
        for with_operator in (False, True):
            for action, skill in self.EVENTS:
                with self.subTest(operator_peer=with_operator, action=action):
                    bound = _live_provider("sess-user", ALICE)
                    peer = _live_provider("sess-op", GLOBAL) if with_operator else None
                    with _skill_home("some-skill"), \
                            patch.object(bound, "_insert") as bound_insert, \
                            patch.object(bound, "_insert_many") as bound_rows, \
                            self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                        bound.on_skill_lifecycle(action=action, skill_name=skill, session_id="sess-user")
                    bound_insert.assert_not_called()
                    bound_rows.assert_not_called()
                    self._assert_untouched(bound, *([peer] if peer is not None else []))
                    self.tearDown()

    def test_event_of_another_users_session_is_skipped_by_that_sessions_provider(self):
        # The hook is bound to Alice's provider; the event is from Bob's live
        # session. It reaches Bob's provider and is skipped there: the operator
        # peer does not record a user's skill activity.
        for bound_scope in (ALICE, GLOBAL):
            for action, skill in self.EVENTS:
                with self.subTest(bound_scope=bound_scope, action=action):
                    bound = _live_provider("sess-bound", bound_scope)
                    bob = _live_provider("sess-bob", BOB)
                    peer = _live_provider("sess-op", GLOBAL)
                    with _skill_home("some-skill"), \
                            patch.object(bob, "_on_skill_lifecycle_impl", wraps=bob._on_skill_lifecycle_impl) as bob_hook, \
                            self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                        bound.on_skill_lifecycle(action=action, skill_name=skill, session_id="sess-bob")
                    bob_hook.assert_called_once()
                    self._assert_untouched(bound, bob, peer)
                    self.tearDown()


class TestOperatorLevelBoundProviderIsUnchanged(_LiveSetCase):
    """An operator-level hook-bound provider (global scope, or scope mode
    off) keeps the routing of #40: itself while live, revived after a
    shutdown when no peer is live, a live eligible peer otherwise."""

    def test_live_operator_provider_writes_the_event_itself(self):
        for scope in OPERATOR_SCOPES:
            with self.subTest(scope=scope):
                bound = _live_provider("sess-op", scope)
                peer = _live_provider("sess-op-2", GLOBAL)  # newer, and not asked
                with _skill_home(), \
                        patch.object(bound, "_skill_ingest_once") as bound_ingest, \
                        patch.object(peer, "_skill_ingest_once") as peer_ingest, \
                        self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                    bound.on_skill_lifecycle("edited", "some-skill")
                    self.assertEqual(_join_writers(self, bound), 1)
                    self.assertEqual(_join_writers(self, peer), 0)
                bound_ingest.assert_called_once()
                peer_ingest.assert_not_called()
                self.assertEqual(bound.health()["write_drops"], ZERO)
                self.tearDown()

    def test_shut_down_operator_provider_is_revived_and_writes_the_event(self):
        peers = {
            "no other provider": lambda: None,
            "a user-scoped peer": lambda: _live_provider("sess-user", ALICE),
        }
        for scope in OPERATOR_SCOPES:
            for name, make_peer in peers.items():
                with self.subTest(scope=scope, peer=name):
                    bound, driver = _shut_down_provider(self, "sess-op", scope)
                    make_peer()
                    with _skill_home("some-skill"), driver.patched(bound), \
                            patch.object(bound, "_insert_many", return_value=[]) as rows, \
                            self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                        bound.on_skill_lifecycle("created", "some-skill")
                        self.assertEqual(_join_writers(self, bound), 1)
                    self.assertEqual(driver.pool_constructor.call_count, 2)  # start-up, then the revive
                    rows.assert_called_once()
                    self.assertIsNotNone(bound._pool)
                    self.assertIn(bound, list(oracle_plugin._LIVE_PROVIDERS))  # and it stays live
                    self.assertEqual(bound.health()["write_drops"], ZERO)
                    self.tearDown()

    def test_shut_down_operator_provider_hands_over_to_a_live_eligible_peer(self):
        for scope in OPERATOR_SCOPES:
            with self.subTest(scope=scope):
                bound, driver = _shut_down_provider(self, "sess-op", scope)
                peer = _live_provider("sess-op-2", GLOBAL)
                with _skill_home(), driver.patched(bound), \
                        patch.object(peer, "_skill_ingest_once") as peer_ingest, \
                        self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                    bound.on_skill_lifecycle("edited", "some-skill")
                    self.assertEqual(_join_writers(self, peer), 1)
                peer_ingest.assert_called_once()
                self.assertEqual(driver.pool_constructor.call_count, 1)  # no revive: a peer was live
                self.assertIsNone(bound._pool)
                self.assertNotIn(bound, list(oracle_plugin._LIVE_PROVIDERS))
                self.assertEqual(bound.health()["write_drops"], ZERO)
                self.tearDown()

    def test_operator_provider_without_a_configuration_still_reports_no_usable_provider(self):
        bound = oracle_plugin.OracleMemoryProvider()  # never initialized
        bound._scope_id = GLOBAL
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            bound.on_skill_lifecycle("edited", "some-skill")
        self.assert_reported_once(cm, "edited", "some-skill")
        self.assertIn("no usable Oracle provider in this process", _messages(cm)[0])
        self.assertEqual(bound.health()["write_drops"], ONE_EVENT)


class TestOnlySkillEventsLeaveAUserScopedProvider(_LiveSetCase):
    """Scope separation: the rule above is for skill events alone. A row of a
    user's memory is routed as before -- to its own provider while that is
    live, and to a provider of the same scope or to nobody after it stopped."""

    def test_memory_rows_of_a_live_user_scoped_provider_stay_with_it(self):
        bound = _live_provider("sess-user", ALICE)
        peer = _live_provider("sess-op", GLOBAL)
        self.assertIs(bound._live_provider_for("sess-user"), bound)
        self.assertIs(bound._live_provider_for(""), bound)
        self.assertIs(bound._live_provider_for("sess-op"), bound)
        self.assertIs(bound._live_provider_for("", skill_events=True), peer)

    def test_memory_row_of_a_stopped_user_scoped_provider_never_reaches_another_scope(self):
        bound, driver = _shut_down_provider(self, "sess-user", ALICE)
        operator = _live_provider("sess-op", GLOBAL)
        bob = _live_provider("sess-bob", BOB)
        self.assertIsNone(bound._live_provider_for("sess-user"))
        with driver.patched(bound), \
                patch.object(operator, "_queue_background_insert") as operator_queue, \
                patch.object(bob, "_queue_background_insert") as bob_queue, \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            bound._queue_background_insert(
                memory_id="m1", session_id="sess-user", role="user", content="private",
                target="memory", metadata={"kind": "turn"},
            )
        operator_queue.assert_not_called()
        bob_queue.assert_not_called()
        self.assertEqual(driver.pool_constructor.call_count, 1)
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertTrue(msgs[0].startswith("oracle background insert dropped:"), msgs[0])
        self.assertNotIn("private", msgs[0])
        self.assertEqual(bound.health()["write_drops"], {"background": 1, "lifecycle": 0})


if __name__ == "__main__":
    unittest.main()
