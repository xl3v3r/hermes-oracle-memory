"""#41: bounded, jittered retry of skill-corpus write transactions.

A lifecycle ingest/archive, or one skill of a bulk sync, that loses a lock
conflict (ORA-00060 deadlock victim) or finds the pool busy (DPY-4005) is run
again as a whole transaction, a bounded number of times with a jittered wait.
A write that still fails -- or fails with any other error -- is reported at
WARNING with its identifiers and counted in health(); it is never dropped
silently. A retry replaces the same deterministic ids, so it cannot duplicate
rows. Fully mocked; no database."""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
import __init__ as oracle_plugin
import scripts.sync_skills as ss

DEADLOCK = "ORA-00060: deadlock detected while waiting for resource"
POOL_BUSY = "DPY-4005: timed out waiting for the connection pool to return a connection"


class _StopEvent:
    """Records wait() calls instead of sleeping; can begin shutdown mid-wait."""

    def __init__(self, stopping=False, stop_on_wait=False):
        self.stopping = stopping
        self.stop_on_wait = stop_on_wait
        self.waits: list[float | None] = []

    def is_set(self):
        return self.stopping

    def wait(self, t=None):
        self.waits.append(t)
        if self.stop_on_wait:
            self.stopping = True
        return self.stopping

    def set(self):
        self.stopping = True


def _provider(stop=None):
    """A provider with a mocked pool and a recording stop event."""
    p = oracle_plugin.OracleMemoryProvider()
    p._table = "HERMES_AGENT_MEMORY"
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = 1
    cur.fetchone.return_value = None
    cur.fetchall.return_value = []
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    p._initialized = True
    p._write_stop = stop or _StopEvent()
    return p, conn, cur


def _skill_dir(td: Path, name: str) -> Path:
    d = td / name
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: d\n---\n\nBody\n", encoding="utf-8"
    )
    return td


def _nominal_waits():
    base, cap = (
        oracle_plugin._SKILL_WRITE_RETRY_BASE_SECS,
        oracle_plugin._SKILL_WRITE_RETRY_MAX_SECS,
    )
    return [
        min(base * 2**n, cap) for n in range(oracle_plugin._SKILL_WRITE_ATTEMPTS - 1)
    ]


class TestTransientClassification(unittest.TestCase):
    def test_lock_and_pool_conflicts_are_transient(self):
        for msg in (
            DEADLOCK,
            POOL_BUSY,
            "DPI-1040: timeout waiting for a pooled connection",
        ):
            self.assertTrue(
                oracle_plugin._is_transient_write_error(RuntimeError(msg)), msg
            )

    def test_everything_else_is_reported_at_once(self):
        # Call timeouts spent their budget; data errors repeat; session loss
        # and plain Python errors keep their existing handling.
        for msg in (
            "DPY-4024: call timeout of 600000 ms exceeded",
            "DPI-1067: call timeout of 600000 ms exceeded",
            "ORA-01013: user requested cancel of current operation",
            "ORA-00001: unique constraint violated",
            "ORA-12899: value too large for column",
            "ORA-03113: end-of-file on communication channel",
            "pool not initialized",
            "boom",
        ):
            self.assertFalse(
                oracle_plugin._is_transient_write_error(RuntimeError(msg)), msg
            )


class TestLadderBounds(unittest.TestCase):
    def test_jitter_stays_between_half_and_the_nominal_delay(self):
        with patch.object(oracle_plugin.random, "random", return_value=0.0):
            self.assertEqual(oracle_plugin._jittered(4.0), 2.0)
        with patch.object(oracle_plugin.random, "random", return_value=1.0):
            self.assertEqual(oracle_plugin._jittered(4.0), 4.0)
        for _ in range(200):
            self.assertTrue(2.0 <= oracle_plugin._jittered(4.0) <= 4.0)

    def test_total_wait_is_bounded_as_documented(self):
        # 0.5 + 1 + 2 s nominal: at most 3.5 s of waiting per write.
        self.assertEqual(oracle_plugin._SKILL_WRITE_ATTEMPTS, 4)
        self.assertEqual(_nominal_waits(), [0.5, 1.0, 2.0])
        p, _, _ = _provider()
        with patch.object(oracle_plugin.random, "random", return_value=1.0):
            answers = [
                p._transient_write_retry(RuntimeError(DEADLOCK), n, "w")
                for n in range(1, oracle_plugin._SKILL_WRITE_ATTEMPTS + 3)
            ]
        # A retry after attempts 1..3 only: no rung past the last attempt.
        self.assertEqual(answers, [True, True, True, False, False, False])
        self.assertEqual(p._write_stop.waits, [0.5, 1.0, 2.0])
        self.assertLessEqual(sum(p._write_stop.waits), 3.5)

    def test_delay_is_capped(self):
        p, _, _ = _provider()
        with (
            patch.object(oracle_plugin, "_SKILL_WRITE_ATTEMPTS", 12),
            patch.object(oracle_plugin.random, "random", return_value=1.0),
        ):
            for n in range(1, 12):
                self.assertTrue(
                    p._transient_write_retry(RuntimeError(DEADLOCK), n, "w")
                )
        self.assertEqual(
            max(p._write_stop.waits), oracle_plugin._SKILL_WRITE_RETRY_MAX_SECS
        )

    def test_retry_notice_is_a_warning_with_identifiers_and_the_error(self):
        p, _, _ = _provider()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            self.assertTrue(
                p._transient_write_retry(
                    RuntimeError(DEADLOCK), 1, "lifecycle ingest of 'demo' (host hosta)"
                )
            )
        msg = cm.output[-1]
        self.assertIn("WARNING", msg)
        self.assertIn("'demo'", msg)
        self.assertIn("hosta", msg)
        self.assertIn("ORA-00060", msg)  # the real error is never masked
        self.assertIn(f"1/{oracle_plugin._SKILL_WRITE_ATTEMPTS}", msg)


class TestLifecycleWriteRetry(unittest.TestCase):
    def test_deadlock_victim_ingest_recovers_within_the_ladder(self):
        p, _, _ = _provider()
        calls = []

        def flaky(name, roots, host, sessions=()):
            calls.append((name, host))
            if len(calls) <= 2:
                raise RuntimeError(DEADLOCK)

        with (
            patch.object(p, "_skill_ingest_once", side_effect=flaky),
            self.assertLogs(oracle_plugin.logger, level="INFO") as cm,
        ):
            p._skill_lifecycle_write("demo", "ingest", [], "hosta")
        self.assertEqual(calls, [("demo", "hosta")] * 3)  # same event, same host id
        warnings = [r for r in cm.records if r.levelname == "WARNING"]
        self.assertEqual(len(warnings), 2)  # one notice per transient failure
        self.assertTrue(
            all(
                "ORA-00060" in r.getMessage() and "'demo'" in r.getMessage()
                for r in warnings
            )
        )
        self.assertTrue(
            any("succeeded on attempt 3/" in r.getMessage() for r in cm.records)
        )
        self.assertEqual(len(p._write_stop.waits), 2)
        for wait, top in zip(p._write_stop.waits, _nominal_waits()):
            self.assertTrue(top / 2 <= wait <= top)
        self.assertEqual(
            p.health()["write_drops"]["lifecycle"], 0
        )  # recovered: nothing lost

    def test_pool_timeout_burst_recovers(self):
        p, _, _ = _provider()
        ingest = MagicMock(side_effect=[RuntimeError(POOL_BUSY), None])
        with patch.object(p, "_skill_ingest_once", ingest):
            p._skill_lifecycle_write("demo", "ingest", [], "hosta")
        self.assertEqual(ingest.call_count, 2)
        self.assertEqual(p.health()["write_drops"]["lifecycle"], 0)

    def test_archive_is_retried_too(self):
        p, _, _ = _provider()
        archive = MagicMock(side_effect=[RuntimeError(DEADLOCK), None])
        with (
            patch.object(p, "_skill_archive_once", archive),
            patch.object(p, "_skill_ingest_once") as ingest,
        ):
            p._skill_lifecycle_write("demo", "archive", [], "hosta")
        self.assertEqual(archive.call_count, 2)
        ingest.assert_not_called()
        self.assertEqual(p.health()["write_drops"]["lifecycle"], 0)

    def test_exhausted_ladder_is_a_counted_warning(self):
        p, _, _ = _provider()
        ingest = MagicMock(side_effect=RuntimeError(DEADLOCK))
        with (
            patch.object(p, "_skill_ingest_once", ingest),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            for _ in range(2):  # every time, never once-then-quiet
                p._skill_lifecycle_write("demo", "ingest", [], "hosta")
        attempts = oracle_plugin._SKILL_WRITE_ATTEMPTS
        self.assertEqual(ingest.call_count, 2 * attempts)  # bounded: no retry storm
        self.assertEqual(len(p._write_stop.waits), 2 * (attempts - 1))
        final = [
            m for m in cm.output if "on_skill_lifecycle: ingest of 'demo' failed" in m
        ]
        self.assertEqual(len(final), 2)
        for msg in final:
            self.assertIn("WARNING", msg)
            self.assertIn("ORA-00060", msg)
            self.assertIn("host=hosta", msg)
            self.assertIn(f"attempt={attempts}/{attempts}", msg)
        self.assertEqual(p.health()["write_drops"]["lifecycle"], 2)

    def test_other_errors_are_not_retried_and_still_counted(self):
        p, _, _ = _provider()
        ingest = MagicMock(
            side_effect=RuntimeError("ORA-12899: value too large for column")
        )
        with (
            patch.object(p, "_skill_ingest_once", ingest),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p._skill_lifecycle_write("demo", "ingest", [], "hosta")
        self.assertEqual(ingest.call_count, 1)
        self.assertEqual(p._write_stop.waits, [])
        self.assertEqual(len(cm.output), 1)
        self.assertIn("ORA-12899", cm.output[0])
        self.assertIn("attempt=1/", cm.output[0])
        self.assertEqual(p.health()["write_drops"]["lifecycle"], 1)

    def test_call_timeout_is_not_retried(self):
        # The ingest budget is spent: a retry would multiply it.
        p, _, _ = _provider()
        ingest = MagicMock(
            side_effect=RuntimeError("DPY-4024: call timeout of 600000 ms exceeded")
        )
        with (
            patch.object(p, "_skill_ingest_once", ingest),
            self.assertLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p._skill_lifecycle_write("demo", "ingest", [], "hosta")
        self.assertEqual(ingest.call_count, 1)
        self.assertEqual(p.health()["write_drops"]["lifecycle"], 1)

    def test_shutdown_ends_the_ladder_at_once(self):
        # Shutdown already begun: one attempt, no wait, reported and counted.
        p, _, _ = _provider(_StopEvent(stopping=True))
        ingest = MagicMock(side_effect=RuntimeError(DEADLOCK))
        with (
            patch.object(p, "_skill_ingest_once", ingest),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p._skill_lifecycle_write("demo", "ingest", [], "hosta")
        self.assertEqual(ingest.call_count, 1)
        self.assertEqual(p._write_stop.waits, [])
        self.assertIn("on_skill_lifecycle: ingest of 'demo' failed", cm.output[-1])
        self.assertEqual(p.health()["write_drops"]["lifecycle"], 1)

    def test_shutdown_during_the_wait_stops_retrying(self):
        p, _, _ = _provider(_StopEvent(stop_on_wait=True))
        ingest = MagicMock(side_effect=RuntimeError(DEADLOCK))
        with (
            patch.object(p, "_skill_ingest_once", ingest),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p._skill_lifecycle_write("demo", "ingest", [], "hosta")
        self.assertEqual(ingest.call_count, 1)  # no attempt into the teardown budget
        self.assertEqual(len(p._write_stop.waits), 1)
        self.assertIn("on_skill_lifecycle: ingest of 'demo' failed", cm.output[-1])
        self.assertEqual(p.health()["write_drops"]["lifecycle"], 1)

    def test_writer_thread_retries_then_releases_the_skill(self):
        # Through the scheduler: the writer thread recovers the event and
        # leaves no in-flight or pending bookkeeping behind.
        p, _, _ = _provider()
        p._write_stop = oracle_plugin.threading.Event()
        calls = []

        def flaky(name, roots, host, sessions=()):
            calls.append(host)
            if len(calls) == 1:
                raise RuntimeError(DEADLOCK)

        with (
            patch.object(oracle_plugin, "_SKILL_WRITE_RETRY_BASE_SECS", 0.01),
            patch.object(p, "_skill_ingest_once", side_effect=flaky),
        ):
            p._schedule_skill_lifecycle("sk-retry", "ingest", [], "hosta")
            for t in list(p._sync_threads):
                t.join(10)
                self.assertFalse(t.is_alive())
        self.assertEqual(calls, ["hosta", "hosta"])
        self.assertNotIn(
            p._lifecycle_key("sk-retry"), oracle_plugin._LIFECYCLE_IN_FLIGHT
        )
        self.assertNotIn(p._lifecycle_key("sk-retry"), oracle_plugin._LIFECYCLE_PENDING)
        self.assertEqual(p.health()["write_drops"]["lifecycle"], 0)


class TestIngestRetryIsIdempotent(unittest.TestCase):
    """The real ingest transaction, deadlocked on its DELETE: the failed
    attempt is rolled back whole and the retry replaces the same ids once."""

    def test_deadlocked_delete_is_rolled_back_and_the_retry_writes_once(self):
        p, conn, cur = _provider()
        deletes = []

        def execute(sql, *a, **k):
            if "DELETE" in sql:
                deletes.append(sql)
                if len(deletes) == 1:
                    raise RuntimeError(DEADLOCK)

        cur.execute.side_effect = execute
        with tempfile.TemporaryDirectory() as td:
            roots = [_skill_dir(Path(td).resolve(), "demo")]
            with patch.object(p, "_insert_many", return_value=[]) as ins:
                p._skill_lifecycle_write("demo", "ingest", roots, "hosta")
        self.assertEqual(len(deletes), 2)  # the whole transaction ran again
        conn.rollback.assert_called_once()  # the victim attempt left nothing behind
        conn.commit.assert_called_once()  # exactly one copy committed
        ins.assert_called_once()
        ids = [r["memory_id"] for r in ins.call_args[0][0]]
        self.assertTrue(ids)
        self.assertTrue(all(i.startswith("skill:hosta:demo:c") for i in ids))
        self.assertEqual(
            len(ids), len(set(ids))
        )  # replaced under its own ids: no duplicates
        self.assertIs(ins.call_args.kwargs["tx_conn"], conn)
        self.assertEqual(p.health()["write_drops"]["lifecycle"], 0)

    def test_deadlocked_insert_retries_with_the_same_ids(self):
        p, conn, _cur = _provider()
        seen = []

        def insert(rows, tx_conn=None):
            seen.append([r["memory_id"] for r in rows])
            if len(seen) == 1:
                raise RuntimeError(DEADLOCK)
            return []

        with tempfile.TemporaryDirectory() as td:
            roots = [_skill_dir(Path(td).resolve(), "demo")]
            with patch.object(p, "_insert_many", side_effect=insert):
                p._skill_lifecycle_write("demo", "ingest", roots, "hosta")
        self.assertEqual(len(seen), 2)
        self.assertEqual(
            seen[0], seen[1]
        )  # the upsert keys do not change across attempts
        conn.rollback.assert_called_once()
        conn.commit.assert_called_once()


class TestBulkSyncSkillRetry(unittest.TestCase):
    """One skill of a bulk sync: a deadlock-victim transaction is retried
    through the provider's ladder instead of surfacing as a partial sync."""

    def _sync(self, p, td, names=("demo",)):
        for name in names:
            _skill_dir(Path(td), name)
        return ss.sync_skills_library(
            provider=p, mode="meta", dirs=[td], host_tag="hosta"
        )

    def test_deadlock_victim_skill_recovers(self):
        p, conn, cur = _provider()
        events = []
        cur.execute.side_effect = lambda sql, *a, **k: (
            events.append("delete") if "DELETE" in sql else None
        )
        conn.commit.side_effect = lambda: events.append("commit")
        conn.rollback.side_effect = lambda: events.append("rollback")
        attempts = []

        def insert(rows, tx_conn=None):
            attempts.append([r["memory_id"] for r in rows])
            events.append("insert")
            if len(attempts) == 1:
                raise RuntimeError(DEADLOCK)
            return []

        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(p, "_insert_many", side_effect=insert),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            res = self._sync(p, td)
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["errors"], [])
        self.assertEqual(res["upserted"], 1)
        self.assertEqual(
            events, ["delete", "insert", "rollback", "delete", "insert", "commit"]
        )
        self.assertEqual(attempts[0], attempts[1])  # same ids: nothing duplicated
        self.assertEqual(res["total_rows_inserted"], len(attempts[1]))
        self.assertEqual(len(p._write_stop.waits), 1)
        self.assertIn("sync of 'demo' (host hosta)", cm.output[0])
        self.assertIn("ORA-00060", cm.output[0])

    def test_exhausted_ladder_surfaces_as_a_partial_sync_and_a_warning(self):
        p, conn, _cur = _provider()

        def insert(rows, tx_conn=None):
            if rows[0]["metadata"]["skill_name"] == "bad":
                raise RuntimeError(DEADLOCK)
            return []

        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(p, "_insert_many", side_effect=insert) as ins,
            self.assertLogs(level="WARNING") as cm,
        ):
            res = self._sync(p, td, names=("bad", "good"))
        attempts = oracle_plugin._SKILL_WRITE_ATTEMPTS
        self.assertEqual(res["status"], "partial")  # surfaced to the caller
        self.assertEqual(len(res["errors"]), 1)
        self.assertIn("bad", res["errors"][0])
        self.assertIn("ORA-00060", res["errors"][0])
        self.assertEqual(res["upserted"], 1)  # the other skill still landed
        self.assertEqual(
            ins.call_count, attempts + 1
        )  # bounded: 4 for 'bad', 1 for 'good'
        self.assertEqual(conn.rollback.call_count, attempts)
        conn.commit.assert_called_once()
        final = [m for m in cm.output if "'bad'" in m and "not written" in m]
        self.assertEqual(len(final), 1)
        self.assertIn("WARNING", final[0])
        self.assertIn(f"after {attempts} attempt(s)", final[0])
        self.assertIn("ORA-00060", final[0])

    def test_other_errors_keep_their_single_attempt(self):
        p, conn, _cur = _provider()
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(
                p,
                "_insert_many",
                side_effect=RuntimeError("ORA-00001: unique constraint violated"),
            ) as ins,
        ):
            res = self._sync(p, td)
        self.assertEqual(res["status"], "partial")
        self.assertEqual(ins.call_count, 1)
        self.assertEqual(p._write_stop.waits, [])
        conn.rollback.assert_called_once()

    def test_a_target_without_a_real_ladder_is_never_retried(self):
        # A mocked provider answers every attribute with a truthy mock; only
        # an exact True from the hook buys another attempt.
        provider = MagicMock()
        provider._table = "HERMES_AGENT_MEMORY"
        cur = MagicMock()
        cur.fetchall.return_value = []
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        provider._pool.acquire.return_value.__enter__.return_value = conn
        provider._insert_many.side_effect = RuntimeError(DEADLOCK)
        with tempfile.TemporaryDirectory() as td:
            res = self._sync(provider, td)
        self.assertEqual(res["status"], "partial")
        self.assertEqual(provider._insert_many.call_count, 1)

    def test_a_direct_connection_keeps_its_single_attempt(self):
        cur = MagicMock()
        cur.fetchall.return_value = []
        cur.executemany.side_effect = RuntimeError(DEADLOCK)
        conn = MagicMock(
            spec=["cursor", "commit", "rollback"]
        )  # no provider attributes at all
        conn.cursor.return_value.__enter__.return_value = cur
        with tempfile.TemporaryDirectory() as td:
            _skill_dir(Path(td), "demo")
            res = ss.sync_skills_library(conn, "meta", dirs=[td], host_tag="hosta")
        self.assertEqual(res["status"], "partial")
        self.assertEqual(cur.executemany.call_count, 1)
        conn.rollback.assert_called_once()


if __name__ == "__main__":
    unittest.main()
