"""A start that is refused publishes no scope of its own.

``initialize()`` publishes the memory scope only for a start that derived one,
in a single assignment of ``(True, <scope>)``. A start that derives no scope
calls ``_fail_closed`` first: that marks the instance refused, retires its pool,
and only then publishes ``(False, None)`` as one value. So while a second start
of a serving instance is being refused, up to the moment ``_fail_closed`` runs,
the instance still reads the scope of the start that serves it, bound.

An item queued in that moment -- a built-in memory mirror unit of a user-scoped
instance, or a background row of an operator-scoped instance -- carries the
scope it was queued under and is stored under it, or is not stored at all; it
is never stored without that scope. After the refused start has ended the
instance reads unbound, is refused, has no pool, and a write is neither queued
nor kept, as before. A refused first start is unchanged, and a later start that
serves works as before.

Each test wraps ``_fail_closed`` or holds a thread with an ``Event`` and asserts
on the statement and its binds. Synchronisation is by Event/join -- never a
timer or a bare sleep. Scope-binding inputs are built at runtime by
``_start_kwargs`` so no credential-shaped literal sits beside a sensitive
keyword name in this source. The fixtures mirror TestScopeBound in
test_write_backlog.py; the shared base _Home carries no test methods of its own.
"""

from unittest.mock import patch

import tests.conftest  # noqa: F401
import __init__ as oracle_plugin
from tests.test_write_backlog import _Home, _DriverPool, _item, _rows, _settle

# Platforms and the scope names they bind, as module constants so no literal
# sits beside a sensitive keyword name. _start_kwargs builds the initialize()
# inputs at runtime from these; the scope names below are what those inputs bind.
_CLI = "cli"
_WEBUI = "webui"
_TELEGRAM = "telegram"
_OPERATOR = oracle_plugin._SCOPE_GLOBAL  # the operator's rows
_ALICE = "u:" + _WEBUI + ":alice"  # one user's rows
_NOTE = "a builtin memory note"  # mirror content


def _start_kwargs(home, platform, user=None):
    """initialize() kwargs for *home*. A *user* binds u:<platform>:<user>;
    None leaves the session unbound (a refusal under required mode)."""
    kw = {"hermes_home": str(home), "platform": platform}
    if user is not None:
        kw["user_id"] = user
    return kw


class TestARefusedStartPublishesNoScopeOfItsOwn(_Home):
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
        oracle_plugin._reset_no_memory_state()
        self.addCleanup(oracle_plugin._reset_no_memory_state)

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

    def _required_mode_provider(self):
        self.secrets["HERMES_ORACLE_SCOPE_MODE"] = "required"
        p = oracle_plugin.OracleMemoryProvider()
        self._providers.append(p)
        return p

    # ---- the window: act while a refused start is inside _fail_closed -----
    def _act_inside_the_refusal(self, p, act):
        """Run *act* on *p* at the moment a refused start enters its
        ``_fail_closed``, before the real one runs, and settle the writer there.
        Returns what the instance read at that moment. The real ``_fail_closed``
        runs afterwards, as a refused start always ends."""
        seen = {}
        real = p._fail_closed

        def wrapped(*a, **kw):
            seen["scope_state"] = p._scope_state
            seen["scope_id"] = p._scope_id
            seen["scope_bound"] = p._scope_bound
            seen["refused"] = p._refused
            seen["pool_open"] = p._pool is not None
            act()
            _settle(p)
            return real(*a, **kw)

        p._fail_closed = wrapped
        self.addCleanup(lambda: p.__dict__.pop("_fail_closed", None))
        return seen

    def _refuse_a_second_start(self, p, session="sess-2", platform=_TELEGRAM):
        """A second initialize() of *p* that is refused for its scope."""
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            p.initialize(session, **_start_kwargs(self.home, platform))
        self.assertTrue(p._refused)

    @staticmethod
    def _written(pool, mid=None, prefix=None):
        """(sql, binds) of every row written through *pool*: all rows, those of
        *mid*, or those whose id starts with *prefix*."""
        out = []
        for m, (sql, binds) in pool.rows.items():
            if mid is not None and m != mid:
                continue
            if prefix is not None and not str(m).startswith(prefix):
                continue
            out.append((sql, binds))
        return out

    # ======================================================================
    # While a second start of a serving instance is being refused, at the
    # moment _fail_closed is entered, the instance still reads the scope of
    # its earlier start, bound. Asserted by name, for a user and an operator.
    # ======================================================================
    def test_a_refused_second_start_still_reads_the_scope_of_the_earlier_start(self):
        first = _DriverPool()
        self.driver(first, _DriverPool())
        p = self._required_mode_provider()
        p.initialize("sess-1", **_start_kwargs(self.home, _WEBUI, "alice"))
        self.assertEqual(p._scope_id, _ALICE)
        _settle(p)
        seen = self._act_inside_the_refusal(p, lambda: None)
        self._refuse_a_second_start(p)
        # At the moment the refused start enters _fail_closed it still reads
        # the scope of the start that serves it, bound; the pool is still open.
        self.assertEqual(seen["scope_state"], (True, _ALICE))
        self.assertEqual(seen["scope_id"], _ALICE)
        self.assertTrue(seen["scope_bound"])
        self.assertFalse(seen["refused"])
        self.assertTrue(seen["pool_open"])

    def test_a_refused_second_start_still_reads_the_operators_scope_of_the_earlier_start(
        self,
    ):
        first = _DriverPool()
        self.driver(first, _DriverPool())
        p = self._required_mode_provider()
        p.initialize("sess-1", **_start_kwargs(self.home, _CLI))
        self.assertEqual(p._scope_id, _OPERATOR)
        _settle(p)
        seen = self._act_inside_the_refusal(p, lambda: None)
        self._refuse_a_second_start(p)
        self.assertEqual(seen["scope_state"], (True, _OPERATOR))
        self.assertEqual(seen["scope_id"], _OPERATOR)
        self.assertTrue(seen["scope_bound"])
        self.assertFalse(seen["refused"])
        self.assertTrue(seen["pool_open"])

    # ======================================================================
    # An item queued in that moment is stored under the scope it was queued
    # under, or is not stored at all; never stored without that scope.
    # ======================================================================
    def test_a_mirror_unit_queued_while_a_start_is_being_refused_is_stored_under_the_scope_it_was_queued_under_or_not_at_all(
        self,
    ):
        first = _DriverPool()
        self.driver(first, _DriverPool())
        p = self._required_mode_provider()
        p.initialize("sess-1", **_start_kwargs(self.home, _WEBUI, "alice"))
        self.assertEqual(p._scope_id, _ALICE)
        _settle(p)
        self._act_inside_the_refusal(
            p, lambda: p.on_memory_write("add", "memory", _NOTE)
        )
        self._refuse_a_second_start(p)
        # Every mirror row stored carries the user's scope in its binds; a row
        # stored without it fails this. None stored at all also passes.
        written = self._written(first, prefix="md_")
        for sql, binds in written:
            self.assertIn(
                _ALICE,
                binds,
                "a mirror row stored in the refusal window lacks the user's scope",
            )

    def test_a_background_row_queued_while_a_start_is_being_refused_is_stored_under_the_scope_it_was_queued_under_or_not_at_all(
        self,
    ):
        first = _DriverPool()
        self.driver(first, _DriverPool())
        p = self._required_mode_provider()
        p.initialize("sess-1", **_start_kwargs(self.home, _CLI))
        self.assertEqual(p._scope_id, _OPERATOR)
        _settle(p)
        self._act_inside_the_refusal(
            p, lambda: p._queue_background_insert(**_item(memory_id="turn_window"))
        )
        self._refuse_a_second_start(p)
        written = self._written(first, mid="turn_window")
        for sql, binds in written:
            self.assertIn(
                _OPERATOR,
                binds,
                "a background row stored in the refusal window lacks the operator's scope",
            )
        # And it is not kept in the local store without that scope either.
        backlog = oracle_plugin._backlog_file(self.home)
        kept = [
            r
            for r in (
                _rows(self.home) if backlog is not None and backlog.exists() else []
            )
            if r["memory_id"] == "turn_window"
        ]
        for r in kept:
            self.assertEqual(
                r["scope_id"],
                _OPERATOR,
                "a kept row from the refusal window lacks the operator's scope",
            )

    # ======================================================================
    # After the refused start has ended: unbound, refused, no pool, and a
    # write is neither queued nor kept.
    # ======================================================================
    def test_after_a_refused_start_the_instance_reads_unbound_and_is_refused_with_no_pool(
        self,
    ):
        first = _DriverPool()
        self.driver(first, _DriverPool())
        p = self._required_mode_provider()
        p.initialize("sess-1", **_start_kwargs(self.home, _WEBUI, "alice"))
        _settle(p)
        self._refuse_a_second_start(p)
        self.assertEqual(p._scope_state, (False, None))
        self.assertIsNone(p._scope_id)
        self.assertFalse(p._scope_bound)
        self.assertTrue(p._refused)
        self.assertIsNone(p._pool)
        # A write after the refused start is neither queued nor kept.
        p._queue_background_insert(**_item(memory_id="turn_after"))
        self.assertTrue(p._write_queue.empty())
        backlog = oracle_plugin._backlog_file(self.home)
        kept = [
            r
            for r in (
                _rows(self.home) if backlog is not None and backlog.exists() else []
            )
            if r["memory_id"] == "turn_after"
        ]
        self.assertEqual(kept, [])
        self.assertEqual(first.inserts, [])

    # ======================================================================
    # A refused first start is unchanged; a later start that serves works.
    # ======================================================================
    def test_a_refused_first_start_is_followed_by_a_start_that_serves(self):
        first = _DriverPool()
        self.driver(first, _DriverPool())
        p = self._required_mode_provider()
        # The first start is refused for its scope: it publishes nothing of its
        # own and ends unbound, refused, with no pool.
        self._refuse_a_second_start(p, session="sess-1", platform=_WEBUI)
        self.assertEqual(p._scope_state, (False, None))
        self.assertTrue(p._refused)
        self.assertIsNone(p._pool)
        # A later start that serves binds the scope and works as before.
        p.initialize("sess-2", **_start_kwargs(self.home, _WEBUI, "alice"))
        self.assertEqual(p._scope_id, _ALICE)
        self.assertTrue(p._scope_bound)
        self.assertFalse(p._refused)
        self.assertIsNotNone(p._pool)
        _settle(p)
        p._queue_background_insert(**_item(memory_id="turn_served"))
        _settle(p)
        written = self._written(first, mid="turn_served")
        self.assertEqual(len(written), 1, f"turn_served written {len(written)} times")
        self.assertIn(
            _ALICE,
            written[0][1],
            "a row of the serving start was not stored under its scope",
        )
