"""A queued write carries the scope it was queued under.

A background row and a built-in memory mirror unit take the provider's memory
scope when they are queued, carry it on the item, and every statement done for
them later -- the insert, the keep, and a mirror unit's delete -- runs under
that scope. A row queued under one scope is therefore written and kept under
the scope it was queued under, and a mirror unit's insert and delete run under
the scope its unit was queued under.

What does not change: whether an item may be written or kept at all is decided
by the checks that are already there (a refused provider, the no-memory list,
no pool, shut down, no scope bound); an item that carries no scope is written
under the provider's own scope, as before; and a row a provider without a pool
hands to the live provider of its session is queued by that provider, under the
scope it holds at that moment.

Each test holds the writer thread at a chosen call with an ``Event``, rebinds
the SAME instance while the item waits, and asserts on the statement and its
binds. Synchronisation is by thread hold and Event/join -- never a timer or a
bare sleep. Scope-binding inputs are built at runtime by ``_start_kwargs`` so
no credential-shaped literal sits beside a sensitive keyword name in this
source. The fixtures mirror TestScopeBound in test_write_backlog.py; the shared
base _Home carries no test methods of its own.

Every test keeps the pools the mocked driver hands out and inspects all of
them: a second initialize() of the same instance reuses the pool of one
configuration or takes a new one, and the row is written through whichever the
provider holds when the writer reaches it.
"""

import threading
from unittest.mock import patch

import tests.conftest  # noqa: F401
import __init__ as oracle_plugin
from tests.test_write_backlog import (
    _Home,
    _DriverPool,
    _FakeConn,
    _item,
    _rows,
    _settle,
)

# Platforms and the scope names they bind, as module constants so no literal
# sits beside a sensitive keyword name. _start_kwargs builds the initialize()
# inputs at runtime from these; the scope names below are what those inputs bind.
_CLI = "cli"
_WEBUI = "webui"
_TELEGRAM = "telegram"
_OPERATOR = oracle_plugin._SCOPE_GLOBAL  # the operator's rows
_ALICE = "u:" + _WEBUI + ":alice"  # one user's rows
_BOB = "u:" + _WEBUI + ":bob"  # another user's rows


def _start_kwargs(home, platform, user=None):
    """initialize() kwargs for *home*. A *user* binds u:<platform>:<user>;
    None leaves the session unbound (a refusal under required mode)."""
    kw = {"hermes_home": str(home), "platform": platform}
    if user is not None:
        kw["user_id"] = user
    return kw


class _RecConn(_FakeConn):
    """A _FakeConn whose cursor records every statement and its binds, for the
    statements a mirror unit runs: an INSERT through executemany inside a
    transaction and a DELETE with dictionary binds."""

    @property
    def rowcount(self):
        return 1

    def execute(self, sql, binds=None):
        self.db.stmts.append((" ".join(sql.split()), binds))
        return self

    def executemany(self, sql, seq):
        for b in seq:
            self.db.stmts.append((" ".join(sql.split()), b))

    def fetchone(self):
        return None

    def commit(self):
        self.db.stmts.append(("COMMIT", None))

    def rollback(self):
        self.db.stmts.append(("ROLLBACK", None))


class _RecPool(_DriverPool):
    """A _DriverPool whose connections record their statements (_RecConn)."""

    def __init__(self):
        super().__init__()
        self.stmts = []

    def acquire(self):
        return _RecConn(self)


class TestAQueuedWriteCarriesTheScopeItWasQueuedUnder(_Home):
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
        work and no startup scan."""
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

    def _provider(self):
        p = oracle_plugin.OracleMemoryProvider()
        self._providers.append(p)
        return p

    def _bind(self, p, session, mode, platform, user=None):
        """initialize() *p* under a scope mode: "off" binds no scope (scoping
        off), "required" on a local platform binds the operator, "required"
        with a user binds u:<platform>:<user>, and "required" with no user on a
        non-local platform is refused."""
        self.secrets["HERMES_ORACLE_SCOPE_MODE"] = mode
        p.initialize(session, **_start_kwargs(self.home, platform, user))

    # ---- hold helpers -----------------------------------------------------
    def _hold_method(self, obj, name):
        """Shadow obj.name so a call from a non-main thread signals *past* then
        blocks on *go*. Returns (past, go). Restored on cleanup."""
        past = threading.Event()
        go = threading.Event()
        real = getattr(obj, name)

        def wrapped(*a, **kw):
            if threading.current_thread() is not threading.main_thread():
                past.set()
                go.wait(10)
            return real(*a, **kw)

        setattr(obj, name, wrapped)
        self.addCleanup(lambda: obj.__dict__.pop(name, None))
        return past, go

    # ---- inspection helpers ----------------------------------------------
    @staticmethod
    def _written(pools, memory_id):
        """(sql, binds) of every row of *memory_id* written through *pools*."""
        return [
            (sql, binds)
            for pool in pools
            for mid, (sql, binds) in pool.rows.items()
            if mid == memory_id
        ]

    @staticmethod
    def _stmts(pools, verb):
        """Every recorded statement of *verb* across *pools*, as (sql, binds)."""
        return [
            (sql, binds)
            for pool in pools
            for sql, binds in pool.stmts
            if sql.upper().startswith(verb)
        ]

    # ======================================================================
    # A row queued under one scope, the instance rebound to another while the
    # writer is held before the insert: written under the scope it was queued
    # under. Both directions of each pair.
    # ======================================================================
    def test_row_is_written_under_the_scope_it_was_queued_under_operator_then_user(
        self,
    ):
        pools = [_DriverPool(), _DriverPool(), _DriverPool()]
        self.driver(*pools)
        p = self._provider()
        self._bind(p, "sess-1", "required", _CLI)
        self.assertEqual(p._scope_id, _OPERATOR)
        _settle(p)
        past, go = self._hold_method(p, "_insert")
        p._queue_background_insert(**_item(memory_id="turn_op"))
        self.assertTrue(past.wait(10), "the writer did not reach the insert")
        self._bind(p, "sess-2", "required", _WEBUI, "alice")  # rebind to a user
        self.assertEqual(p._scope_id, _ALICE)
        go.set()
        _settle(p)
        written = self._written(pools, "turn_op")
        self.assertEqual(len(written), 1, f"turn_op written {len(written)} times")
        sql, binds = written[0]
        self.assertIn("scope_id", sql)
        self.assertEqual(
            binds[-1],
            _OPERATOR,
            "a row queued under the operator was written under another scope",
        )
        self.assertNotIn(_ALICE, binds)

    def test_row_is_written_under_the_scope_it_was_queued_under_user_then_operator(
        self,
    ):
        pools = [_DriverPool(), _DriverPool(), _DriverPool()]
        self.driver(*pools)
        p = self._provider()
        self._bind(p, "sess-1", "required", _WEBUI, "alice")
        self.assertEqual(p._scope_id, _ALICE)
        _settle(p)
        past, go = self._hold_method(p, "_insert")
        p._queue_background_insert(**_item(memory_id="turn_alice"))
        self.assertTrue(past.wait(10), "the writer did not reach the insert")
        self._bind(p, "sess-2", "required", _CLI)  # rebind to the operator
        self.assertEqual(p._scope_id, _OPERATOR)
        go.set()
        _settle(p)
        written = self._written(pools, "turn_alice")
        self.assertEqual(len(written), 1, f"turn_alice written {len(written)} times")
        sql, binds = written[0]
        self.assertIn("scope_id", sql)
        self.assertEqual(
            binds[-1],
            _ALICE,
            "a row queued under a user was written under another scope",
        )
        self.assertNotIn(_OPERATOR, binds)

    def test_row_is_written_under_the_scope_it_was_queued_under_scoping_off_then_on(
        self,
    ):
        pools = [_DriverPool(), _DriverPool(), _DriverPool()]
        self.driver(*pools)
        p = self._provider()
        self._bind(p, "sess-1", "off", _CLI)
        self.assertIsNone(p._scope_id)
        self.assertTrue(p._scope_bound)
        _settle(p)
        past, go = self._hold_method(p, "_insert")
        p._queue_background_insert(**_item(memory_id="turn_off"))
        self.assertTrue(past.wait(10), "the writer did not reach the insert")
        self._bind(p, "sess-2", "required", _WEBUI, "alice")  # rebind to a user
        self.assertEqual(p._scope_id, _ALICE)
        go.set()
        _settle(p)
        written = self._written(pools, "turn_off")
        self.assertEqual(len(written), 1, f"turn_off written {len(written)} times")
        sql, binds = written[0]
        self.assertNotIn(
            "scope_id", sql, "a row queued under scoping off was written under a scope"
        )
        self.assertNotIn(_ALICE, binds)

    def test_row_is_written_under_the_scope_it_was_queued_under_on_then_scoping_off(
        self,
    ):
        pools = [_DriverPool(), _DriverPool(), _DriverPool()]
        self.driver(*pools)
        p = self._provider()
        self._bind(p, "sess-1", "required", _WEBUI, "alice")
        self.assertEqual(p._scope_id, _ALICE)
        _settle(p)
        past, go = self._hold_method(p, "_insert")
        p._queue_background_insert(**_item(memory_id="turn_on"))
        self.assertTrue(past.wait(10), "the writer did not reach the insert")
        self._bind(p, "sess-2", "off", _CLI)  # rebind to scoping off
        self.assertIsNone(p._scope_id)
        go.set()
        _settle(p)
        written = self._written(pools, "turn_on")
        self.assertEqual(len(written), 1, f"turn_on written {len(written)} times")
        sql, binds = written[0]
        self.assertIn("scope_id", sql)
        self.assertEqual(
            binds[-1],
            _ALICE,
            "a row queued under a scope was written under another scope",
        )
        self.assertNotIn(_OPERATOR, binds)

    # ======================================================================
    # The same with the writer held before the keep, after a ladder that
    # failed: kept under the scope it was queued under, and a later replay
    # writes it under that scope.
    # ======================================================================
    def test_row_is_kept_under_the_scope_it_was_queued_under_and_replayed_under_it(
        self,
    ):
        pools = [_DriverPool(), _DriverPool(), _DriverPool()]
        self.driver(*pools)
        p = self._provider()
        self._bind(p, "sess-1", "required", _WEBUI, "alice")
        self.assertEqual(p._scope_id, _ALICE)
        _settle(p)
        past, go = self._hold_method(p, "_keep_row")
        pools[0].errors = [
            RuntimeError("DPY-4005: timed out")
        ] * oracle_plugin._BG_INSERT_ATTEMPTS
        with (
            self.assertLogs(oracle_plugin.logger, level="WARNING"),
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.001),
        ):
            p._queue_background_insert(**_item(memory_id="turn_keep"))
            self.assertTrue(past.wait(10), "the keep did not reach the hold point")
            self._bind(p, "sess-2", "required", _WEBUI, "bob")  # rebind to another user
            self.assertEqual(p._scope_id, _BOB)
            go.set()
            p._write_queue.join()
        kept = [(r["memory_id"], r["scoped"], r["scope_id"]) for r in _rows(self.home)]
        self.assertEqual(
            kept,
            [("turn_keep", 1, _ALICE)],
            "a row queued under alice was kept under another scope",
        )
        # A later replay, the instance back under alice, writes it under alice.
        self._bind(p, "sess-3", "required", _WEBUI, "alice")  # wakes the replay
        _settle(p)
        written = self._written(pools, "turn_keep")
        self.assertEqual(
            len(written), 1, f"turn_keep written {len(written)} times on replay"
        )
        self.assertEqual(
            written[0][1][-1], _ALICE, "a kept row was replayed under another scope"
        )
        self.assertNotIn(_BOB, written[0][1])

    # ======================================================================
    # The mirror unit of a built-in memory write, add and replace: its insert
    # and the delete of the previous entry both run under the scope the unit
    # was queued under, after a rebind. Asserted on the statement and binds.
    # ======================================================================
    def _mirror(self, p, action, content, previous=None):
        meta = {"tool_name": "memory"}
        if previous is not None:
            meta["previous_content"] = previous
        p.on_memory_write(action, "memory", content, meta)

    def test_mirror_add_is_written_under_the_scope_it_was_queued_under(self):
        pools = [_RecPool(), _RecPool(), _RecPool()]
        self.driver(*pools)
        p = self._provider()
        self._bind(p, "sess-1", "required", _WEBUI, "alice")
        self.assertEqual(p._scope_id, _ALICE)
        _settle(p)
        past, go = self._hold_method(p, "_apply_memory_mirror")
        self._mirror(p, "add", "a note of the first user")
        self.assertTrue(past.wait(10), "the writer did not reach the mirror write")
        self._bind(p, "sess-2", "required", _WEBUI, "bob")  # rebind to another user
        self.assertEqual(p._scope_id, _BOB)
        go.set()
        _settle(p)
        inserts = self._stmts(pools, "INSERT")
        self.assertEqual(len(inserts), 1, f"the mirror inserted {len(inserts)} times")
        sql, binds = inserts[0]
        self.assertIn("scope_id", sql)
        self.assertEqual(
            binds[-1],
            _ALICE,
            "a mirror queued under alice was written under another scope",
        )
        self.assertNotIn(_BOB, binds)

    def test_mirror_replace_insert_and_delete_use_the_scope_it_was_queued_under(self):
        pools = [_RecPool(), _RecPool(), _RecPool()]
        self.driver(*pools)
        p = self._provider()
        p._agent_id = "agent-a"
        self._bind(p, "sess-1", "required", _WEBUI, "alice")
        self.assertEqual(p._scope_id, _ALICE)
        _settle(p)
        past, go = self._hold_method(p, "_apply_memory_mirror")
        self._mirror(p, "replace", "a new entry", previous="the previous entry")
        self.assertTrue(past.wait(10), "the writer did not reach the mirror write")
        self._bind(p, "sess-2", "required", _WEBUI, "bob")  # rebind to another user
        self.assertEqual(p._scope_id, _BOB)
        go.set()
        _settle(p)
        inserts, deletes = self._stmts(pools, "INSERT"), self._stmts(pools, "DELETE")
        self.assertEqual(len(inserts), 1, f"the mirror inserted {len(inserts)} times")
        self.assertEqual(len(deletes), 1, f"the mirror deleted {len(deletes)} times")
        isql, ibinds = inserts[0]
        self.assertIn("scope_id", isql)
        self.assertEqual(
            ibinds[-1],
            _ALICE,
            "a mirror insert queued under alice ran under another scope",
        )
        dsql, dbinds = deletes[0]
        self.assertIn("scope_id = :scope", dsql)
        self.assertEqual(
            dbinds["scope"],
            _ALICE,
            "a mirror delete queued under alice ran under another scope",
        )
        self.assertNotIn(_BOB, ibinds)
        self.assertNotEqual(dbinds.get("scope"), _BOB)

    def test_mirror_add_is_written_under_the_scope_it_was_queued_under_other_direction(
        self,
    ):
        pools = [_RecPool(), _RecPool(), _RecPool()]
        self.driver(*pools)
        p = self._provider()
        self._bind(p, "sess-1", "required", _WEBUI, "bob")
        self.assertEqual(p._scope_id, _BOB)
        _settle(p)
        past, go = self._hold_method(p, "_apply_memory_mirror")
        self._mirror(p, "add", "a note of the second user")
        self.assertTrue(past.wait(10), "the writer did not reach the mirror write")
        self._bind(p, "sess-2", "required", _WEBUI, "alice")  # rebind to another user
        self.assertEqual(p._scope_id, _ALICE)
        go.set()
        _settle(p)
        inserts = self._stmts(pools, "INSERT")
        self.assertEqual(len(inserts), 1, f"the mirror inserted {len(inserts)} times")
        sql, binds = inserts[0]
        self.assertIn("scope_id", sql)
        self.assertEqual(
            binds[-1], _BOB, "a mirror queued under bob was written under another scope"
        )
        self.assertNotIn(_ALICE, binds)

    def test_mirror_replace_insert_and_delete_use_the_scope_it_was_queued_under_other_direction(
        self,
    ):
        pools = [_RecPool(), _RecPool(), _RecPool()]
        self.driver(*pools)
        p = self._provider()
        p._agent_id = "agent-a"
        self._bind(p, "sess-1", "required", _WEBUI, "bob")
        self.assertEqual(p._scope_id, _BOB)
        _settle(p)
        past, go = self._hold_method(p, "_apply_memory_mirror")
        self._mirror(p, "replace", "a new entry", previous="the previous entry")
        self.assertTrue(past.wait(10), "the writer did not reach the mirror write")
        self._bind(p, "sess-2", "required", _WEBUI, "alice")  # rebind to another user
        self.assertEqual(p._scope_id, _ALICE)
        go.set()
        _settle(p)
        inserts, deletes = self._stmts(pools, "INSERT"), self._stmts(pools, "DELETE")
        self.assertEqual(len(inserts), 1, f"the mirror inserted {len(inserts)} times")
        self.assertEqual(len(deletes), 1, f"the mirror deleted {len(deletes)} times")
        isql, ibinds = inserts[0]
        self.assertIn("scope_id", isql)
        self.assertEqual(
            ibinds[-1], _BOB, "a mirror insert queued under bob ran under another scope"
        )
        dsql, dbinds = deletes[0]
        self.assertIn("scope_id = :scope", dsql)
        self.assertEqual(
            dbinds["scope"],
            _BOB,
            "a mirror delete queued under bob ran under another scope",
        )
        self.assertNotIn(_ALICE, ibinds)
        self.assertNotEqual(dbinds.get("scope"), _ALICE)

    def test_mirror_remove_delete_uses_the_scope_it_was_queued_under(self):
        pools = [_RecPool(), _RecPool(), _RecPool()]
        self.driver(*pools)
        p = self._provider()
        self._bind(p, "sess-1", "required", _WEBUI, "alice")
        self.assertEqual(p._scope_id, _ALICE)
        _settle(p)
        past, go = self._hold_method(p, "_apply_memory_mirror")
        self._mirror(p, "remove", "", previous="the entry being removed")
        self.assertTrue(past.wait(10), "the writer did not reach the mirror write")
        self._bind(p, "sess-2", "required", _WEBUI, "bob")  # rebind to another user
        self.assertEqual(p._scope_id, _BOB)
        go.set()
        _settle(p)
        deletes = self._stmts(pools, "DELETE")
        self.assertEqual(len(deletes), 1, f"the mirror deleted {len(deletes)} times")
        dsql, dbinds = deletes[0]
        self.assertIn("scope_id = :scope", dsql)
        self.assertEqual(
            dbinds["scope"],
            _ALICE,
            "a mirror delete queued under alice ran under another scope",
        )
        self.assertNotEqual(dbinds.get("scope"), _BOB)

    # ======================================================================
    # Point 5: the scope decides WHERE an item goes, WHETHER it may be written
    # or kept is unchanged. A refusal while an item waits writes and keeps
    # nothing, as today.
    # ======================================================================
    def test_a_refusal_while_a_row_waits_writes_and_keeps_nothing(self):
        pools = [_DriverPool(), _DriverPool(), _DriverPool()]
        self.driver(*pools)
        p = self._provider()
        self._bind(p, "sess-1", "required", _WEBUI, "alice")
        self.assertEqual(p._scope_id, _ALICE)
        _settle(p)
        past, go = self._hold_method(p, "_insert")
        p._queue_background_insert(**_item(memory_id="turn_wait"))
        self.assertTrue(past.wait(10), "the writer did not reach the insert")
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            self._bind(
                p, "sess-2", "required", _TELEGRAM
            )  # refused: no user, non-local platform
        self.assertFalse(p._scope_bound)
        self.assertIsNone(p._pool, "a refusal must retire the pool")
        go.set()
        with (
            self.assertLogs(oracle_plugin.logger, level="WARNING"),
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.001),
        ):
            p._write_queue.join()
        self.assertEqual(
            sum(len(pl.inserts) for pl in pools), 0, "a refused provider wrote a row"
        )
        backlog = oracle_plugin._backlog_file(self.home)
        self.assertTrue(
            backlog is None or not backlog.exists(), "a refused provider kept a row"
        )

    # ======================================================================
    # Point 6: an item that carries no scope (built by hand, the ladder called
    # directly) is written under the provider's own scope, exactly as today.
    # ======================================================================
    def test_an_item_that_carries_no_scope_is_written_under_the_providers_own_scope(
        self,
    ):
        pools = [_DriverPool(), _DriverPool(), _DriverPool()]
        self.driver(*pools)
        p = self._provider()
        self._bind(p, "sess-1", "required", _WEBUI, "alice")
        self.assertEqual(p._scope_id, _ALICE)
        p._write_item_with_retry(
            dict(_item(memory_id="turn_hand"))
        )  # no scope key on the item
        written = self._written(pools, "turn_hand")
        self.assertEqual(len(written), 1, f"turn_hand written {len(written)} times")
        sql, binds = written[0]
        self.assertIn("scope_id", sql)
        self.assertEqual(
            binds[-1],
            _ALICE,
            "an item that carries no scope was not written under the provider's own scope",
        )
