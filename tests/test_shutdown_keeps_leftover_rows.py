"""#131: rows left queued at shutdown are kept for the next start, not lost.

Since #127, when shutdown finds background rows still queued and no writer to
drain them, it reports each one (one WARNING, ``kept=no``) and counts it in
``write_drops["background"]`` -- but the row is gone: the next start has nothing
to replay. A row whose insert *failed* during shutdown is kept in the write
backlog (#63) and replayed on the next start. #131 sends the leftover rows
through that same keep path, so the next start replays them.

A leftover background row (turn, session note, skill-use) is kept in the local
store through ``_keep_row`` -- the path a dropped row uses -- within a shutdown
keep budget (``_SHUTDOWN_KEEP_BUDGET_SECS``). Its line then says ``kept=yes``,
it lands in ``write_backlog["kept"]`` (the counter a kept failed row lands in),
and the loss summary states it as ``kept_for_retry``. It is still counted in
``write_drops["background"]``: it was never written, and ``write_failures`` is
for a row whose insert raised after the retry ladder, which never happened here.

A built-in memory mirror unit is NOT kept (#63 excludes them on purpose: a
delete and an insert replayed after later edits could bring back an entry the
user removed); it is reported and lost as before. When the keep budget runs out,
or the store is unavailable or busy, the row falls back to the report
(``kept=no``, counted) and shutdown does not wait longer than it can today.

Fully mocked; no database. The store is a temporary directory as the profile
home, as every backlog test uses (conftest refuses a store outside it).
"""

import os
import sqlite3
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
import __init__ as oracle_plugin
from tests.test_write_backlog import _Home, _db_provider, _messages, _rows, SECRETS

# Text that must never reach a loss line: the report names identifiers only.
CONTENT_MARK = "the deploy window is Tuesday and nobody may read it here"


def _queue(p, memory_id, kind, *, role=None, metadata=None):
    """Queue one background row without starting a writer (the start is a
    no-op, as when it could not run): the row stays in the queue and no writer
    exists, so shutdown finds it left over."""
    with patch.object(p, "_ensure_write_worker"):
        p._queue_background_insert(
            memory_id=memory_id, session_id="sess-1", role=role or kind,
            content=CONTENT_MARK, target="memory",
            metadata={"kind": kind} if metadata is None else metadata, embed=False,
        )


def _mirror_unit():
    return {
        "action": "add", "target": "memory", "session_id": "sess-1", "host": "h",
        "insert": {"memory_id": "md_00000000000000aa", "session_id": "sess-1", "role": "fact",
                   "content": CONTENT_MARK, "target": "memory", "metadata": {"kind": "builtin"}},
        "delete": None,
    }


def _dropped_lines(cm):
    return [m for m in _messages(cm) if m.startswith("oracle background insert dropped:")]


def _memory_id(line):
    return line.split("memory_id=", 1)[1].split()[0]


def _stored(home):
    """_rows() guarded: [] while the profile has no store file (nothing kept),
    so a not-kept scenario asserts cleanly instead of crashing on a missing
    database."""
    path = oracle_plugin._backlog_file(Path(home))
    if path is None or not path.is_file():
        return []
    return _rows(home)


class TestLeftoverRowsAreKeptAndReplayed(_Home):
    """A leftover background row of each kind is kept at shutdown and written
    again by the next start."""

    def test_each_kind_is_kept_at_shutdown_and_replayed_on_the_next_start(self):
        kinds = ("turn", "session_end", "skill_usage")
        p = self.provider()
        for i, kind in enumerate(kinds):
            _queue(p, f"{kind}_{i}", kind)
        self.assertEqual(p._write_queue.qsize(), len(kinds))
        self.assertIsNone(p._write_worker)
        with patch.object(p, "_ensure_write_worker"), \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.shutdown()
        dropped = _dropped_lines(cm)
        self.assertEqual(len(dropped), len(kinds), _messages(cm))
        for kind in kinds:
            self.assertTrue(
                any(f"kind={kind}" in m and m.endswith(" kept=yes") for m in dropped),
                f"no kept=yes line for kind={kind}: {dropped}",
            )
        for m in dropped:
            self.assertNotIn(CONTENT_MARK, m)
        # All three are in the store, each under its own kind.
        rows = _stored(self.home)
        self.assertEqual(len(rows), len(kinds))
        self.assertEqual({r["kind"] for r in rows}, set(kinds))
        # Kept through the path a dropped row uses, with the shutdown reason.
        for r in rows:
            self.assertEqual(r["reason"], "dropped")
            self.assertEqual(r["error_line"], "writer never started")
        h = p.health()
        self.assertEqual(h["write_drops"]["background"], len(kinds))
        self.assertEqual(h["write_failures"], 0)  # no insert was ever attempted
        self.assertEqual(h["write_backlog"]["kept"], len(kinds))
        self.assertEqual(h["write_backlog"]["not_kept"], 0)
        # The next start replays them: a fresh provider writes them again.
        q = self.db_provider()
        q._backlog_pending = True
        q._replay_backlog()
        self.assertEqual(sorted(q._pool.inserts), sorted(f"{k}_{i}" for i, k in enumerate(kinds)))
        self.assertEqual(_stored(self.home), [])
        self.assertEqual(q.health()["write_backlog"]["written_again"], len(kinds))


class TestMirrorUnitsAreNotKept(_Home):
    """A built-in memory mirror unit is reported and lost, never kept (#63)."""

    def test_a_leftover_mirror_unit_is_reported_not_kept(self):
        p = self.provider()
        with patch.object(p, "_ensure_write_worker"):
            p._queue_memory_mirror(_mirror_unit())
        self.assertEqual(p._write_queue.qsize(), 1)
        with patch.object(p, "_ensure_write_worker"), \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.shutdown()
        mirror_lines = [m for m in _messages(cm) if m.startswith("oracle memory mirror dropped:")]
        self.assertEqual(len(mirror_lines), 1, _messages(cm))
        self.assertIn("kind=builtin", mirror_lines[0])
        self.assertIn("action=add", mirror_lines[0])
        self.assertNotIn(CONTENT_MARK, mirror_lines[0])
        # Not kept: nothing reached the store, and no backlog count moved.
        self.assertFalse(self.store_file().exists())
        self.assertEqual(_stored(self.home), [])
        h = p.health()
        self.assertEqual(h["write_drops"]["background"], 1)
        self.assertEqual(h["write_failures"], 0)
        self.assertEqual((h["write_backlog"]["kept"], h["write_backlog"]["not_kept"]), (0, 0))


class TestStoreUnavailableOrBusyFallsBack(_Home):
    """The store cannot take the row at shutdown: the current report (kept=no,
    counted) stands, within the budget."""

    def test_backlog_unavailable_falls_back_to_kept_no(self):
        p = self.provider()
        p._scope_bound = False  # no memory scope: the store cannot take the row
        _queue(p, "turn_x", "turn")
        started = time.monotonic()
        with patch.object(p, "_ensure_write_worker"), \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.shutdown()
        elapsed = time.monotonic() - started
        dropped = _dropped_lines(cm)
        self.assertEqual(len(dropped), 1, _messages(cm))
        self.assertTrue(dropped[0].endswith(" kept=no (no memory scope)"), dropped[0])
        self.assertLess(elapsed, 5.0)  # fell back within the budget, did not hang
        self.assertFalse(self.store_file().exists())  # nothing was kept
        h = p.health()
        self.assertEqual(h["write_drops"]["background"], 1)
        self.assertEqual((h["write_backlog"]["kept"], h["write_backlog"]["not_kept"]), (0, 1))

    @unittest.skipUnless(os.name == "posix", "needs a file lock SQLite honours")
    def test_backlog_busy_falls_back_to_kept_no(self):
        # Seed the store file through the normal drop path of another provider.
        creator = self.provider(pool=False)
        with patch.object(creator, "_ensure_write_worker"), \
                self.assertLogs(oracle_plugin.logger, level="WARNING"):
            creator._queue_background_insert(
                memory_id="turn_seed", session_id="sess-1", role="turn", content=CONTENT_MARK,
                target="memory", metadata={"kind": "turn"}, embed=False,
            )
        p = self.provider()
        _queue(p, "turn_busy", "turn")
        # Another process holds the store's write lock: a keep waits the busy
        # timeout (shortened here) and is refused as locked.
        holder = sqlite3.connect(str(self.store_file()), isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        try:
            with patch.object(oracle_plugin, "_BACKLOG_BUSY_TIMEOUT_SECS", 0.05):
                started = time.monotonic()
                with patch.object(p, "_ensure_write_worker"), \
                        self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
                    p.shutdown()
                elapsed = time.monotonic() - started
        finally:
            holder.execute("ROLLBACK")
        dropped = _dropped_lines(cm)
        self.assertEqual(len(dropped), 1, _messages(cm))
        self.assertTrue(dropped[0].endswith(" kept=no (store locked)"), dropped[0])
        self.assertLess(elapsed, 5.0)  # within the budget, did not hang
        h = p.health()
        self.assertEqual(h["write_drops"]["background"], 1)
        self.assertEqual((h["write_backlog"]["kept"], h["write_backlog"]["not_kept"]), (0, 1))
        # Only the seed row is in the store; the busy row was not added.
        self.assertEqual([r["memory_id"] for r in _stored(self.home)], ["turn_seed"])


class TestBudgetRunningOutPartWay(_Home):
    """The keep budget expires mid-loop: the rows it reached are kept, the rest
    fall back to the report. A fake clock advances once per stored row, so the
    split is deterministic and not timing-fragile."""

    def test_budget_running_out_part_way_keeps_the_rows_reached_and_reports_the_rest(self):
        p = self.provider()
        n = 4
        for i in range(n):
            _queue(p, f"turn_{i}", "turn")
        clock = {"t": 0.0}
        step, budget = 1.0, 2.0  # rows reached while clock < budget are kept: 2 of 4
        real_keep = oracle_plugin._WriteBacklog.keep

        def advancing_keep(self, row):
            kept = real_keep(self, row)
            clock["t"] += step
            return kept

        with patch.object(oracle_plugin.time, "monotonic", lambda: clock["t"]), \
                patch.object(oracle_plugin._WriteBacklog, "keep", advancing_keep), \
                patch.object(oracle_plugin, "_SHUTDOWN_KEEP_BUDGET_SECS", budget), \
                patch.object(p, "_ensure_write_worker"), \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.shutdown()
        dropped = _dropped_lines(cm)
        self.assertEqual(len(dropped), n, _messages(cm))
        kept_ids = {_memory_id(m) for m in dropped if m.endswith(" kept=yes")}
        skipped_ids = {_memory_id(m) for m in dropped if m.endswith(" kept=no")}
        self.assertEqual(len(kept_ids), 2, dropped)   # the rows the budget reached
        self.assertEqual(len(skipped_ids), 2, dropped)  # the rows it did not reach
        self.assertEqual(kept_ids | skipped_ids, {f"turn_{i}" for i in range(n)})
        # Only the reached rows are in the store; the rest were not kept.
        self.assertEqual({r["memory_id"] for r in _stored(self.home)}, kept_ids)
        h = p.health()
        self.assertEqual(h["write_drops"]["background"], n)  # all counted, as today
        self.assertEqual((h["write_backlog"]["kept"], h["write_backlog"]["not_kept"]), (2, 0))


class TestKeptLiteralAndKindFallback(_Home):
    """The literal kept= value is pinned for both outcomes, and the kind named
    in the WARNING falls back to the row's role when its metadata has none."""

    def test_the_kept_literal_is_pinned_for_both_outcomes(self):
        # kept=yes: a leftover row the store took.
        p = self.provider()
        _queue(p, "turn_yes", "turn")
        with patch.object(p, "_ensure_write_worker"), \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.shutdown()
        yes = _dropped_lines(cm)[0]
        self.assertTrue(yes.endswith(" kept=yes"), yes)
        # kept=no: a leftover row the budget did not reach (no keep attempted).
        q = self.provider()
        _queue(q, "turn_no", "turn")
        with patch.object(q, "_ensure_write_worker"), \
                patch.object(oracle_plugin, "_SHUTDOWN_KEEP_BUDGET_SECS", 0.0), \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm2:
            q.shutdown()
        no = _dropped_lines(cm2)[0]
        self.assertTrue(no.endswith(" kept=no"), no)

    def test_the_kind_in_the_warning_falls_back_to_the_role(self):
        p = self.provider()
        # A row whose metadata carries no "kind": the line names its role.
        _queue(p, "turn_nokind", "turn", role="session_note", metadata={})
        with patch.object(p, "_ensure_write_worker"), \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.shutdown()
        line = _dropped_lines(cm)[0]
        self.assertIn("kind=session_note", line)
        self.assertNotIn("kind=?", line)
        # The kept row is filed under the same fallback kind.
        rows = _stored(self.home)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "session_note")


class TestCountersAndLossSummary(_Home):
    """A kept leftover row reads in health() and in the shutdown loss summary
    the way a kept failed row does: write_backlog["kept"] and kept_for_retry,
    with write_failures untouched."""

    def test_counters_and_loss_summary_state_kept_rows(self):
        p = self.provider()
        for i in range(2):
            _queue(p, f"turn_{i}", "turn")
        with patch.object(p, "_ensure_write_worker"), \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.shutdown()
        h = p.health()
        self.assertEqual(h["write_drops"]["background"], 2)
        self.assertEqual(h["write_failures"], 0)
        self.assertEqual(h["write_backlog"]["kept"], 2)
        summary = [m for m in _messages(cm) if m.startswith("oracle write loss at shutdown:")]
        self.assertEqual(len(summary), 1, _messages(cm))
        self.assertIn("kept_for_retry=2", summary[0])
        self.assertIn("write_failures=0", summary[0])
        self.assertIn("background=2", summary[0])
        for secret in SECRETS:
            self.assertNotIn(secret, summary[0])


if __name__ == "__main__":
    unittest.main()
