"""The bound flag and the scope are published as one value and read once (#97).

initialize() and _fail_closed assign ``_scope_state`` -- ``(bound, scope_id)``
-- in a single step. The backlog readers (``_keep_row``, ``_replay_pass``) read
that one value into a local and use only what they read, so a row is kept under
the scope the reader saw, and a replayed row is written back under the scope it
was kept under rather than whatever the provider's scope happens to be when the
insert runs.

Each test here holds a keep or a replay pass between the check and the use
while a second ``initialize()`` of the SAME instance is refused or binds a
different scope, then asserts nothing is kept or written under another scope,
no pool is opened by the refusal, and nothing is reported or counted that is
not a loss. Synchronisation is by thread hold and Event/join -- never a timer
or a bare sleep.

Scope-binding inputs are built at runtime by ``_start_kwargs`` so no
credential-shaped literal sits beside a sensitive keyword name in this source.
The fixtures mirror TestScopeBound in test_write_backlog.py; they are restated
here (inheriting that class would re-run its tests under this module) and the
shared base _Home carries no test methods of its own.
"""

import threading
from unittest.mock import patch

import tests.conftest  # noqa: F401
import __init__ as oracle_plugin
from tests.test_write_backlog import _Home, _DriverPool, _item, _rows, _settle

# Non-local platforms: a user_id binds u:<platform>:<user>; required mode with
# no user_id/key fails closed (a scope refusal). Module constants so the literal
# never appears beside a sensitive keyword name.
_WEBUI = "webui"
_TELEGRAM = "telegram"


def _start_kwargs(home, platform, user=None):
    """initialize() kwargs for *home*. A *user* binds u:<platform>:<user>;
    None leaves the session unbound (a refusal under required mode)."""
    kw = {"hermes_home": str(home), "platform": platform}
    if user is not None:
        kw["user_id"] = user
    return kw


class TestScopePublishedAsOneValue(_Home):
    # ---- fixtures (restated from TestScopeBound; _Home has no tests) ------
    def setUp(self):
        super().setUp()
        self.secrets = {
            "OCI_DB_USER": "MEM",
            "OCI_DB_PASSWORD": "pw",
            "OCI_DB_DSN": "db_low",
        }
        get_secret = patch.object(
            oracle_plugin,
            "get_secret",
            side_effect=lambda k, d=None: self.secrets.get(k, d),
        )
        get_secret.start()
        self.addCleanup(get_secret.stop)
        oracle_plugin._reset_pool_registry()
        self.addCleanup(oracle_plugin._reset_pool_registry)

    def driver(self, *pools):
        """Mock the driver: SessionPool hands out *pools* in order; no schema
        work and no startup scan. Returns the SessionPool mock."""
        for target, attribute, value in (
            (oracle_plugin.OracleMemoryProvider, "_ensure_schema", lambda self: None),
            (
                oracle_plugin.OracleMemoryProvider,
                "_start_backfill_scan",
                lambda self: None,
            ),
        ):
            patcher = patch.object(target, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("oracledb.SessionPool", side_effect=list(pools))
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _waiting_without_a_scope(self):
        keeper = self.provider(pool=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            keeper._queue_background_insert(**_item(memory_id="turn_a"))
        rows = _rows(self.home)
        self.assertEqual(
            [
                (r["memory_id"], r["scoped"], r["attempts"], r["claim_owner"])
                for r in rows
            ],
            [("turn_a", 0, 0, None)],
        )
        return rows

    # ---- hold helpers -----------------------------------------------------
    def _hold_method(self, obj, name, *, thread_name=None):
        """Shadow obj.name so a call from a non-main thread (or *thread_name*)
        signals *past* then blocks on *go*. Returns (past, go). Restored on
        cleanup."""
        past = threading.Event()
        go = threading.Event()
        real = getattr(obj, name)

        def wrapped(*a, **kw):
            t = threading.current_thread()
            hold = (
                (t is not threading.main_thread())
                if thread_name is None
                else (t.name == thread_name)
            )
            if hold:
                past.set()
                go.wait(10)
            return real(*a, **kw)

        had_attr = name in obj.__dict__
        setattr(obj, name, wrapped)

        def restore():
            if had_attr:
                obj.__dict__[name] = real
            else:
                obj.__dict__.pop(name, None)

        self.addCleanup(restore)
        return past, go

    def _hold_logger_error(self, thread_name):
        """Hold oracle_plugin.logger.error when called from *thread_name*."""
        past, go = threading.Event(), threading.Event()
        real_error = oracle_plugin.logger.error

        def held(msg, *a, **kw):
            if threading.current_thread().name == thread_name:
                past.set()
                go.wait(10)
            return real_error(msg, *a, **kw)

        patcher = patch.object(oracle_plugin.logger, "error", held)
        patcher.start()
        self.addCleanup(patcher.stop)
        return past, go

    def _required_mode_provider(self):
        self.secrets["HERMES_ORACLE_SCOPE_MODE"] = "required"
        p = oracle_plugin.OracleMemoryProvider()
        self._providers.append(p)
        return p

    # ---- shape (a1): replay in flight, refusal COMPLETES, pool gone -------
    def test_completed_refusal_retires_the_pool_and_nothing_is_written(self):
        waiting = self._waiting_without_a_scope()
        first, second = _DriverPool(), _DriverPool()
        self.driver(first, second)
        p = self._required_mode_provider()
        p.initialize("sess-1", **_start_kwargs(self.home, _WEBUI, "alice"))
        self.assertEqual((p._scope_id, p._scope_bound), ("u:webui:alice", True))
        _settle(p)  # drain the wake-up replay pass
        past, go = self._hold_method(p, "_backlog_store")
        holder = threading.Thread(target=p._replay_backlog, name="probe-replay")
        holder.start()
        self.assertTrue(past.wait(10), "replay did not reach the hold point")
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            p.initialize("sess-2", **_start_kwargs(self.home, _TELEGRAM))
        self.assertFalse(p._scope_bound)
        self.assertIsNone(p._pool)  # refusal retired the pool
        go.set()
        holder.join(10)
        # Nothing written through any pool; the scoping-off row waits.
        self.assertEqual((first.inserts, second.inserts), ([], []))
        self.assertEqual(_rows(self.home), waiting)
        self.assertEqual(p._backlog_health()["written_again"], 0)

    # ---- shape (a2): replay in flight, refusal HELD mid fail-closed -------
    def test_replay_held_during_a_refusal_window_writes_nothing(self):
        """#111 removed the skill-event reopen, but a pass in flight could still
        write a scoping-off row through the NOT-yet-retired pool while a refusal
        is mid-_fail_closed (marked refused, pool still open). It must not: the
        pass reads the scope once and claims only under that scope."""
        waiting = self._waiting_without_a_scope()
        first, second = _DriverPool(), _DriverPool()
        self.driver(first, second)
        p = self._required_mode_provider()
        p.initialize("sess-1", **_start_kwargs(self.home, _WEBUI, "alice"))
        _settle(p)
        past_pass, go_pass = self._hold_method(p, "_backlog_store")
        holder = threading.Thread(target=p._replay_backlog, name="probe-replay")
        holder.start()
        self.assertTrue(past_pass.wait(10), "replay did not reach the hold point")

        refuse_past, refuse_go = self._hold_logger_error("probe-refuse")
        refuser = threading.Thread(
            target=lambda: p.initialize(
                "sess-2", **_start_kwargs(self.home, _TELEGRAM)
            ),
            name="probe-refuse",
        )
        refuser.start()
        self.assertTrue(refuse_past.wait(10), "refusal did not reach the hold point")
        # State now: marked refused, the OLD pool still open, and the scope still
        # the earlier start's -- _fail_closed clears it only after it retires the pool.
        self.assertEqual(p._scope_id, "u:webui:alice")
        self.assertIsNotNone(
            p._pool, "precondition: pool must still be open in this window"
        )
        go_pass.set()  # let the pass claim+write
        holder.join(10)
        refuse_go.set()
        refuser.join(10)
        # The scoping-off row was NOT written through the old pool.
        self.assertEqual(
            first.inserts,
            [],
            "a pass in flight wrote a scoping-off row during the refusal window",
        )
        self.assertEqual(
            _rows(self.home), waiting, "the waiting scoping-off row changed"
        )
        self.assertEqual(p._backlog_health()["written_again"], 0)

    # ---- shape (b): keep in flight, instance REFUSED ----------------------
    def test_keep_held_during_a_refusal_is_not_filed_as_scoping_off(self):
        first = _DriverPool()
        self.driver(first)
        p = self._required_mode_provider()
        p.initialize("sess-1", **_start_kwargs(self.home, _WEBUI, "alice"))
        past, go = self._hold_method(p, "_backlog_store")
        first.errors = [
            RuntimeError("DPY-4005: timed out")
        ] * oracle_plugin._BG_INSERT_ATTEMPTS
        with (
            self.assertLogs(oracle_plugin.logger, level="WARNING"),
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.001),
        ):
            p._queue_background_insert(**_item(memory_id="turn_alice"))
            self.assertTrue(past.wait(10), "keep did not reach the hold point")
            with self.assertLogs(oracle_plugin.logger, level="ERROR"):
                p.initialize("sess-2", **_start_kwargs(self.home, _TELEGRAM))
            go.set()
            p._write_queue.join()
        rows = _rows(self.home)
        # Kept UNDER alice (the scope it was captured under), not scoping-off.
        self.assertEqual(
            [(r["memory_id"], r["scoped"], r["scope_id"]) for r in rows],
            [("turn_alice", 1, "u:webui:alice")],
            "a row captured under a scope was kept as scoping-off",
        )

    # ---- shape (c1): keep in flight, rebind to a DIFFERENT scope ----------
    def test_keep_held_during_a_rebind_keeps_the_captured_scope(self):
        first = _DriverPool()
        self.driver(first)
        p = self._required_mode_provider()
        p.initialize("sess-1", **_start_kwargs(self.home, _WEBUI, "alice"))
        past, go = self._hold_method(p, "_backlog_store")
        first.errors = [
            RuntimeError("DPY-4005: timed out")
        ] * oracle_plugin._BG_INSERT_ATTEMPTS
        with (
            self.assertLogs(oracle_plugin.logger, level="WARNING"),
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.001),
        ):
            p._queue_background_insert(**_item(memory_id="turn_alice"))
            self.assertTrue(past.wait(10))
            p.initialize(
                "sess-2", **_start_kwargs(self.home, _WEBUI, "bob")
            )  # NOT refused; binds bob
            self.assertEqual(p._scope_id, "u:webui:bob")
            go.set()
            p._write_queue.join()
        rows = _rows(self.home)
        self.assertEqual(
            [(r["memory_id"], r["scope_id"]) for r in rows],
            [("turn_alice", "u:webui:alice")],
            "a row captured under alice was kept under bob",
        )

    # ---- shape (c2): replay in flight, rebind to a DIFFERENT scope --------
    def test_replay_held_during_a_rebind_writes_the_captured_scope(self):
        # A row kept under alice by a separate keeper.
        keeper = self.provider(pool=False, scope="u:webui:alice")
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            keeper._queue_background_insert(**_item(memory_id="turn_alice"))
        self.assertEqual(
            [(r["memory_id"], r["scoped"], r["scope_id"]) for r in _rows(self.home)],
            [("turn_alice", 1, "u:webui:alice")],
        )

        first, second = _DriverPool(), _DriverPool()
        self.driver(first, second)
        p = self._required_mode_provider()
        # Arm the hold BEFORE initialize(): initialize() ends with
        # _wake_backlog_replay(), whose pass claims turn_alice under alice and
        # reaches _replay_row, where it is held -- after the claim, before the
        # insert. (_settle() first would let that pass drain the row.)
        past, go = self._hold_method(p, "_replay_row")
        p.initialize("sess-1", **_start_kwargs(self.home, _WEBUI, "alice"))
        self.assertTrue(past.wait(10), "replay did not reach the hold point")
        # Rebind to bob while the pass sits between the claim and the write.
        p.initialize(
            "sess-2", **_start_kwargs(self.home, _WEBUI, "bob")
        )  # NOT refused; binds bob
        self.assertEqual(p._scope_id, "u:webui:bob")
        go.set()
        _settle(p)  # event-based: no timer/sleep
        written = [
            (pool_name, binds)
            for pool_name, pool in (("first", first), ("second", second))
            for mid, (_sql, binds) in pool.rows.items()
            if mid == "turn_alice"
        ]
        self.assertEqual(
            len(written), 1, f"turn_alice written {len(written)} times: {written}"
        )
        _pool_name, binds = written[0]
        # Written under alice (the scope it was kept under), not bob.
        self.assertIn(
            "u:webui:alice",
            binds,
            f"a row kept under alice was written under another scope: {binds[-3:]}",
        )
        self.assertNotIn("u:webui:bob", binds)

    # ---- the one value is published atomically ----------------------------
    def test_scope_state_is_one_immutable_value_readers_see_together(self):
        """_scope_id and _scope_bound are views over _scope_state; a publisher
        assigns the tuple in one step, so a reader never sees half-updated."""
        p = self._required_mode_provider()
        p.initialize("sess-1", **_start_kwargs(self.home, _WEBUI, "alice"))
        self.assertEqual(p._scope_state, (True, "u:webui:alice"))
        self.assertEqual(p._scope_id, p._scope_state[1])
        self.assertEqual(p._scope_bound, p._scope_state[0])
        # A refusal publishes (False, None) in one assignment.
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            p.initialize("sess-2", **_start_kwargs(self.home, _TELEGRAM))
        self.assertEqual(p._scope_state, (False, None))
        self.assertIsNone(p._scope_id)
        self.assertFalse(p._scope_bound)

    def test_later_successful_initialize_of_the_same_instance_works(self):
        """A second initialize() that serves binds the new scope and the
        instance keeps working as before (#97 must not break re-init)."""
        first = _DriverPool()
        self.driver(first)
        p = self._required_mode_provider()
        p.initialize("sess-1", **_start_kwargs(self.home, _WEBUI, "alice"))
        self.assertEqual(p._scope_id, "u:webui:alice")
        p.initialize("sess-2", **_start_kwargs(self.home, _WEBUI, "bob"))
        self.assertEqual(p._scope_id, "u:webui:bob")
        self.assertTrue(p._scope_bound)
        self.assertFalse(p._refused)
        self.assertIsNotNone(p._pool)
