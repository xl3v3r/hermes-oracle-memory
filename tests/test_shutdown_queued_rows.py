"""#108: rows still queued when shutdown finds no writer are written or reported.

When the background writer thread could not be started, a row queued for it
stays in the queue so a later write can try again. If the provider shuts down
before any writer has ever started, shutdown() must not lose those rows in
silence. It tries once more to start the writer -- within the join budget it
already waits, so shutdown does not wait longer than it can today -- and a
writer that starts drains the queue through the normal path, so its rows get
the normal success, failure and loss handling. Whatever is still queued after
that (the start failed again, or the writer could not drain it) is reported:
one WARNING per row naming its kind, memory_id and session, never its content,
and each row counted as a loss.

A row that was never written lands in the counter a row the provider could not
deliver lands in everywhere else: write_drops["background"] (#40/#42, and a
mirror without a pool in #64). write_failures is reserved for a row whose insert
raised after the retry ladder, which never happened here.

A refused or no-memory session queues nothing (the queue paths check for that),
so shutting one down writes no loss WARNING and counts nothing. A provider whose
pool reference was already released does not start a writer that would use it;
its rows are reported as losses instead. Fully mocked; no database.
"""

import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
import __init__ as oracle_plugin

ZERO = {"background": 0, "lifecycle": 0}
# Text that must never reach a loss line: the report names identifiers only.
CONTENT_MARK = "the deploy window is Tuesday and nobody may read it here"


def _tuning(*capture):
    return dict(
        oracle_plugin._read_tuning(use_module_values=True), capture=frozenset(capture)
    )


def _pooled(*capture):
    """A provider with a mocked pool, as a successful initialize() leaves one."""
    p = oracle_plugin.OracleMemoryProvider()
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = 1
    cur.fetchall.return_value = []
    cur.fetchone.return_value = None
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    p._initialized = True
    p._session_id = "sess-1"
    p._tuning = _tuning(*(capture or ("turn", "session")))
    return p


def _row_id(i):
    return f"turn_{i:016x}"


def _queue_rows(p, n=2):
    """Queue n background rows without starting a writer (the start is a no-op,
    as when it could not run): they stay in the queue and no writer exists."""
    with patch.object(p, "_ensure_write_worker"):
        for i in range(n):
            p._queue_background_insert(
                memory_id=_row_id(i),
                session_id="sess-1",
                role="fact",
                content=CONTENT_MARK,
                target="memory",
                metadata={"kind": "turn"},
                embed=False,
            )
    assert p._write_queue.qsize() == n, p._write_queue.qsize()
    assert p._write_worker is None


def _mirror_unit():
    return {
        "action": "add",
        "target": "memory",
        "session_id": "sess-1",
        "host": "h",
        "insert": {
            "memory_id": "md_00000000000000aa",
            "session_id": "sess-1",
            "role": "fact",
            "content": CONTENT_MARK,
            "target": "memory",
            "metadata": {"kind": "builtin"},
        },
        "delete": None,
    }


def _queue_mirror(p):
    """Queue one built-in memory mirror unit without starting a writer."""
    with patch.object(p, "_ensure_write_worker"):
        p._queue_memory_mirror(_mirror_unit())
    assert p._write_queue.qsize() == 1
    assert p._write_worker is None


def _messages(cm):
    return [r.getMessage() for r in cm.records]


def _dropped(cm, family):
    return [m for m in _messages(cm) if m.startswith(family)]


class TestTheWriterStartsAtShutdownAndDrains(unittest.TestCase):
    """The second start succeeds: the writer drains the queue through the normal
    path, the rows are written, and nothing is reported or counted."""

    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def test_queued_background_rows_are_written_and_nothing_is_reported(self):
        p = _pooled()
        _queue_rows(p, 2)
        with (
            patch.object(p, "_insert") as ins,
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p.shutdown()
        self.assertEqual(ins.call_count, 2)
        self.assertTrue(p._write_queue.empty())
        h = p.health()
        self.assertEqual(h["write_drops"], ZERO)
        self.assertEqual(h["write_failures"], 0)

    def test_a_queued_mirror_unit_is_applied_and_nothing_is_reported(self):
        p = _pooled()
        _queue_mirror(p)
        with (
            patch.object(p, "_apply_memory_mirror") as apply_mirror,
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p.shutdown()
        apply_mirror.assert_called_once()
        self.assertTrue(p._write_queue.empty())
        h = p.health()
        self.assertEqual(h["write_drops"], ZERO)
        self.assertEqual(h["write_failures"], 0)

    def test_shutdown_with_an_empty_queue_starts_no_writer(self):
        # Nothing is queued, so there is no row to drain: shutdown starts no
        # writer. The queue-non-empty guard is what keeps it from one.
        p = _pooled()
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p.shutdown()
        self.assertIsNone(p._write_worker)


class TestTheSecondStartFailsEveryRowIsReported(unittest.TestCase):
    """The start fails again: every row left in the queue is one WARNING with its
    kind, memory_id and session (never its content) and one count."""

    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def test_each_queued_background_row_is_reported_and_counted(self):
        p = _pooled()
        _queue_rows(p, 3)
        with (
            patch.object(
                p,
                "_ensure_write_worker",
                side_effect=RuntimeError("can't start new thread"),
            ),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.shutdown()
        dropped = _dropped(cm, "oracle background insert dropped:")
        self.assertEqual(len(dropped), 3, _messages(cm))
        for i, m in enumerate(dropped):
            self.assertIn(_row_id(i), m)
            self.assertIn("kind=turn", m)
            self.assertIn("session=sess-1", m)
            self.assertNotIn(CONTENT_MARK, m)
        h = p.health()
        self.assertEqual(h["write_drops"]["background"], 3)
        self.assertEqual(h["write_failures"], 0)
        self.assertIsNone(p._write_worker)  # no writer was started

    def test_a_queued_mirror_unit_is_reported_and_counted(self):
        p = _pooled()
        _queue_mirror(p)
        with (
            patch.object(
                p,
                "_ensure_write_worker",
                side_effect=RuntimeError("can't start new thread"),
            ),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.shutdown()
        dropped = _dropped(cm, "oracle memory mirror dropped:")
        self.assertEqual(len(dropped), 1, _messages(cm))
        m = dropped[0]
        self.assertIn("kind=builtin", m)
        self.assertIn("action=add", m)
        self.assertIn("target=memory", m)
        self.assertIn("memory_id=md_00000000000000aa", m)
        self.assertIn("session=sess-1", m)
        self.assertNotIn(CONTENT_MARK, m)
        self.assertEqual(p.health()["write_drops"]["background"], 1)

    def test_shutdown_does_not_raise_when_the_second_start_fails(self):
        p = _pooled()
        _queue_rows(p, 1)
        with patch.object(
            p,
            "_ensure_write_worker",
            side_effect=RuntimeError("can't start new thread"),
        ):
            p.shutdown()  # must not raise into the caller


class TestTheBudgetRunningOut(unittest.TestCase):
    """The writer starts but cannot drain the queue: the rows left behind are
    reported. A writer that is still alive is left to drain, not misreported."""

    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def test_a_writer_that_ends_without_draining_reports_the_rows(self):
        p = _pooled()
        _queue_rows(p, 2)
        # The writer starts at shutdown but ends without writing a single row.
        with (
            patch.object(p, "_write_worker_loop", lambda: None),
            patch.object(p, "_insert") as ins,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.shutdown()
        ins.assert_not_called()
        dropped = _dropped(cm, "oracle background insert dropped:")
        self.assertEqual(len(dropped), 2, _messages(cm))
        self.assertEqual(p.health()["write_drops"]["background"], 2)

    def test_a_busy_writer_past_the_join_budget_is_not_reported_as_lost(self):
        p = _pooled()
        _queue_rows(p, 2)
        busy = MagicMock()
        busy.is_alive.return_value = True  # still draining when the budget runs out
        p._write_worker = busy
        with (
            patch.object(oracle_plugin, "_spawn_thread"),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.shutdown()
        # In-flight rows belong to the live writer: no false loss, teardown deferred.
        self.assertEqual(_dropped(cm, "oracle background insert dropped:"), [])
        self.assertEqual(p.health()["write_drops"], ZERO)
        self.assertEqual(p.health()["write_failures"], 0)


class TestRefusedAndNoMemoryAreQuiet(unittest.TestCase):
    """A refused or no-memory session queues nothing, so shutting its provider
    down writes no loss WARNING and counts nothing (#85: the refusal is the report)."""

    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def _assert_quiet(self, flag):
        p = _pooled()
        setattr(p, flag, True)
        p._queue_background_insert(
            memory_id=_row_id(0),
            session_id="sess-1",
            role="fact",
            content=CONTENT_MARK,
            target="memory",
            metadata={"kind": "turn"},
            embed=False,
        )
        p._queue_memory_mirror(_mirror_unit())
        self.assertTrue(p._write_queue.empty())  # nothing was queued
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p.shutdown()
        h = p.health()
        self.assertEqual(h["write_drops"], ZERO)
        self.assertEqual(h["write_failures"], 0)

    def test_a_refused_provider_shuts_down_quietly(self):
        self._assert_quiet("_refused")

    def test_a_no_memory_provider_shuts_down_quietly(self):
        self._assert_quiet("_no_memory")


class TestAReleasedPoolIsNotUsed(unittest.TestCase):
    """A provider whose pool reference was already released does not start a
    writer that would use it; its queued rows are reported as losses instead."""

    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def test_a_gone_pool_reports_the_rows_without_starting_a_writer(self):
        p = _pooled()
        _queue_rows(p, 2)
        p._pool = None  # the pool reference was released; the pool is gone
        with (
            patch.object(p, "_ensure_write_worker") as ensure,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.shutdown()
        ensure.assert_not_called()
        self.assertEqual(len(_dropped(cm, "oracle background insert dropped:")), 2)
        self.assertEqual(p.health()["write_drops"]["background"], 2)
        self.assertIsNone(p._write_worker)

    def test_a_retired_pool_reference_reports_the_rows_without_starting_a_writer(self):
        p = _pooled()
        _queue_rows(p, 2)
        p._pool_ref = SimpleNamespace(shared=SimpleNamespace(retired=True))
        with (
            patch.object(oracle_plugin, "_release_pool_ref"),
            patch.object(p, "_ensure_write_worker") as ensure,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.shutdown()
        ensure.assert_not_called()
        self.assertEqual(len(_dropped(cm, "oracle background insert dropped:")), 2)
        self.assertEqual(p.health()["write_drops"]["background"], 2)
        self.assertIsNone(p._write_worker)


if __name__ == "__main__":
    unittest.main()
