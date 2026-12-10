"""#133: a tool-written fact whose embedding failed keeps its NULL embedding for good.

oracle_add and oracle_update store a fact with an embedding. When the embedding
fails on a transient error, or the model is in its cooldown, the row is stored
with a NULL embedding and handed to the in-process backfill worker
(_queue_embed_backfill). The worker lets such a row go after
_BACKFILL_MAX_ATTEMPTS failed attempts, or when shutdown begins, and both
endings log that "the next startup re-queues them".

The startup scan (_requeue_null_embeddings) claims a row without an embedding
under one of three conditions, and all three are tied to a host id: the
skill-corpus prefix skill:<host>:, the metadata.host tag, or a mirror id (md_)
tagged with the bare host id (#41 and PR #54 scoped the scan to end a lock
cycle between hosts; #69 and PR #93 added the third condition). A fact written
by a tool carries {"kind": "tool"} and its tags, under an id of fact_<hex> or
the caller's own, and no host. None of the three conditions holds for it, so
once the process that wrote it has given up on it or ended, nothing embeds it
again: the promise in the log is not kept.

The red tests below state what the provider's own log lines promise and that
today's code does not deliver. The green ones pin the mechanics they promise
with, and the wording, so that a change to either is a deliberate act. The
three field rows behind #133 carried caller-chosen ids, so both id shapes are
covered. Fully mocked; no database, no real HOME, no network.
"""

import json
import os
import sys
import time
import unittest
from collections.abc import Mapping
from typing import Any
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402
# The readers of tests/test_backfill_scan.py: the statement the scan sends, and
# the question "does this statement select this row?". Reused rather than
# copied, so a change to the scan moves both tests together instead of letting
# one of them drift.
from tests.test_backfill_scan import SCAN_SQL, _claims  # noqa: E402

TABLE = "HERMES_AGENT_MEMORY"
TEXT = "The export runs nightly at 02:00 and owns the billing table"
# The error the README names for this path (ORA-04036 on the embedding of an
# oracle_add or oracle_update): transient, so the write ladder stores the row
# with a NULL embedding instead of failing the call.
TRANSIENT = "ORA-04036: PGA memory used by the instance exceeds PGA_AGGREGATE_LIMIT"
PROMISE = "the next startup re-queues them"


class _NoWait:
    """Stands in for _write_stop: records the waits the worker asks for and
    never sleeps, so a bounded ladder runs in microseconds."""

    def __init__(self, stopping=False):
        self.stopping = stopping
        self.waits: list[float | None] = []

    def is_set(self):
        return self.stopping

    def wait(self, t=None):
        self.waits.append(t)
        return self.stopping

    def set(self):
        self.stopping = True


class _Table:
    """One table holding rows without an embedding, and the answers its
    statements get. *rows* are dicts with memory_id, content and metadata.

    The scan's SELECT is answered from them through _claims, so a row comes
    back exactly when the statement the scan sent can select it: a test that
    runs the real scan over the real row shape learns what the next start
    finds, rather than asserting what someone expects it to find."""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.statements: list[tuple[str, Any]] = []

    def add(self, row):
        self.rows.append(row)

    def execute(self, sql, binds=None, **kwargs):
        # The scan sends a dict of named binds; an INSERT sends one positional
        # tuple. Both are recorded as they arrive; only the scan's is read back.
        self.statements.append((" ".join(str(sql).split()), binds))

    def fetchall(self):
        sql, binds = self.statements[-1]
        if not isinstance(binds, Mapping):
            return []
        return [(r["memory_id"], r["content"]) for r in self.rows if _claims(sql, dict(binds), r)]


def _provider(table=None, **attrs):
    """A provider on a mocked pool whose one table is *table*."""
    p = oracle_plugin.OracleMemoryProvider()
    p._table = TABLE
    p._onnx_model = "BGE_BASE_EN_V1_5"
    p._session_id = "sess-1"
    p._agent_context = "primary"
    p._tuning = dict(oracle_plugin._read_tuning(use_module_values=True))
    table = table if table is not None else _Table()
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = 1
    cur.fetchall.return_value = []
    cur.execute.side_effect = table.execute
    cur.fetchall.side_effect = table.fetchall
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    for name, value in attrs.items():
        setattr(p, name, value)
    return p, table, cur


def _stored_fact(cur):
    """The row the last INSERT wrote, read back out of its own binds: the id,
    the text and the metadata the writer chose for it."""
    for call in reversed(cur.execute.call_args_list):
        if not str(call[0][0]).upper().startswith("INSERT"):
            continue
        binds = call[0][1]
        metadata = json.loads(next(b for b in binds if isinstance(b, str) and b.startswith("{")))
        return {"memory_id": binds[0], "content": binds[4], "metadata": metadata, "embedding": None}
    raise AssertionError("the write made no INSERT")


def _add_fact(p, cur, args):
    """One oracle_add through the tool surface, with the worker not started:
    the row is queued, and the test runs the ladder itself."""
    with patch.object(p, "_ensure_embed_worker"):
        return json.loads(p.handle_tool_call("oracle_add", args))


def _refuse_every_embedding(cur):
    """The database refuses every in-database embedding, so each write ladder
    reaches its NULL-embedding fallback and each backfill attempt fails."""

    def execute(sql, *args, **kwargs):
        if "VECTOR_EMBEDDING" in str(sql):
            raise RuntimeError(TRANSIENT)
        return None

    cur.execute.side_effect = execute


class TestTheWriterLeavesTheRowWithoutAHost(unittest.TestCase):
    """The premise of #133, pinned: what the tools store when the embedding
    fails, and that no condition of the scan can reach the result."""

    def test_oracle_add_during_a_cooldown_stores_a_host_less_tool_fact(self):
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        reply = _add_fact(p, cur, {"content": TEXT, "tags": ["ops"]})
        mid = reply["memory_id"]
        self.assertRegex(mid, r"\Afact_[0-9a-f]{16}\Z")
        inserts = [c for c in cur.execute.call_args_list if str(c[0][0]).upper().startswith("INSERT")]
        self.assertEqual(len(inserts), 1)
        sql, binds = inserts[0][0]
        self.assertNotIn("VECTOR_EMBEDDING", sql)  # stored without an embedding
        self.assertEqual(binds[0], mid)
        self.assertEqual(binds[4], TEXT)
        self.assertEqual(json.loads(binds[6]), {"kind": "tool", "tags": ["ops"]})
        row = _stored_fact(cur)
        self.assertNotIn("host", row["metadata"])
        self.assertFalse(row["memory_id"].startswith(("skill:", "md_")))
        self.assertEqual(list(p._embed_pending), [(mid, TEXT)])  # queued, and only here

    def test_a_caller_chosen_id_is_stored_the_same_way(self):
        # All three field rows behind #133 carried an id the caller chose.
        p, _, cur = _provider()
        cur.rowcount = 0  # no row under that id yet: the upsert inserts it
        p._onnx_failed_at = time.monotonic()
        reply = _add_fact(p, cur, {"content": TEXT, "memory_id": "handoff:billing:state"})
        row = _stored_fact(cur)
        self.assertEqual(reply["memory_id"], "handoff:billing:state")
        self.assertEqual(row["memory_id"], "handoff:billing:state")
        self.assertEqual(row["metadata"], {"kind": "tool"})
        self.assertNotIn("host", row["metadata"])

    def test_a_transient_embedding_error_stores_the_row_with_a_null_embedding(self):
        p, _, cur = _provider()
        _refuse_every_embedding(cur)
        reply = _add_fact(p, cur, {"content": TEXT})
        row = _stored_fact(cur)
        self.assertEqual(row["metadata"], {"kind": "tool"})
        self.assertIsNone(row["embedding"])
        self.assertEqual(list(p._embed_pending), [(row["memory_id"], TEXT)])

    def test_oracle_update_during_a_cooldown_clears_the_embedding_and_touches_no_host(self):
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        with patch.object(p, "_ensure_embed_worker"):
            p.handle_tool_call("oracle_update", {"memory_id": "handoff:billing:state", "content": TEXT})
        updates = [c for c in cur.execute.call_args_list if "UPDATE" in str(c[0][0]).upper()]
        self.assertTrue(updates)
        self.assertIn("embedding = NULL", " ".join(updates[-1][0][0].split()))
        self.assertNotIn("$.host", " ".join(updates[-1][0][0].split()))
        self.assertEqual(list(p._embed_pending), [("handoff:billing:state", TEXT)])

    def test_the_scan_statement_is_the_three_host_tied_conditions(self):
        p, _, cur = _provider()
        p._requeue_null_embeddings(host_id="testbox", bare_host_id="testbox")
        sql = " ".join(cur.execute.call_args[0][0].split())
        self.assertEqual(sql, SCAN_SQL)
        # Read against the row the tools store, the statement selects nothing:
        # no skill-corpus prefix, no metadata.host, no mirror id.
        self.assertFalse(_claims(sql, dict(cur.execute.call_args[0][1]),
                                 {"memory_id": "fact_0123456789abcdef", "metadata": {"kind": "tool"}}))
        self.assertFalse(_claims(sql, dict(cur.execute.call_args[0][1]),
                                 {"memory_id": "handoff:billing:state", "metadata": {"kind": "tool"}}))


class TestTheWorkerLetsTheRowGoAndPromisesAReQueue(unittest.TestCase):
    """The two endings the issue names, and the wording each one logs."""

    def _run(self, *, stopping, attempts=3):
        p, _, _ = _provider()
        mid = "fact_0123456789abcdef"
        p._embed_pending.append((mid, TEXT))
        p._onnx_failed_at = None  # the cooldown has ended: it is trying for real
        p._write_stop = _NoWait(stopping)
        with patch.object(oracle_plugin, "_BACKFILL_MAX_ATTEMPTS", attempts), \
                patch.object(p, "_embed_many_tagged", side_effect=RuntimeError(TRANSIENT)), \
                self.assertLogs(oracle_plugin.logger, "INFO") as logs:
            p._embed_worker_loop()
        return p, mid, logs

    def test_the_row_is_dropped_after_the_last_attempt(self):
        p, mid, logs = self._run(stopping=False)
        self.assertEqual(list(p._embed_pending), [])
        self.assertNotIn(mid, p._embed_attempts)
        self.assertTrue(any("3 attempts" in m and PROMISE in m for m in logs.output), logs.output)

    def test_the_row_is_left_when_shutdown_begins(self):
        p, mid, logs = self._run(stopping=True)
        self.assertEqual(list(p._embed_pending), [])
        self.assertNotIn(mid, p._embed_attempts)
        self.assertTrue(any("after shutdown" in m and PROMISE in m for m in logs.output), logs.output)

    def test_the_two_endings_word_the_promise_the_same_way(self):
        _, _, gave_up = self._run(stopping=False)
        _, _, shut_down = self._run(stopping=True)
        promised = [r.getMessage() for r in gave_up.records if PROMISE in r.getMessage()]
        self.assertEqual(len(promised), 1)
        self.assertEqual(
            promised[0],
            "embed backfill: 1 row(s) left with NULL embeddings after 3 attempts; "
            + PROMISE,
        )
        self.assertTrue(
            any(PROMISE in r.getMessage() for r in shut_down.records), shut_down.output)

    def test_a_cooldown_at_shutdown_logs_the_same_promise(self):
        p, _, _ = _provider()
        p._onnx_failed_at = time.monotonic()
        p._embed_pending.append(("fact_0123456789abcdef", TEXT))
        p._write_stop = _NoWait(stopping=True)
        with patch.object(p, "_embed_many_tagged") as emb, \
                self.assertLogs(oracle_plugin.logger, "INFO") as logs:
            p._embed_worker_loop()
        emb.assert_not_called()
        self.assertEqual(list(p._embed_pending), [])
        self.assertTrue(
            any("ONNX cooldown at shutdown" in m and PROMISE in m for m in logs.output), logs.output)


class TestTheNextStartupLeavesItAlone(unittest.TestCase):
    """RED (#133). Each test writes a tool fact the way oracle_add does, lets
    the backfill end without an embedding, and then starts a new provider -- a
    new process, with an empty _BACKFILL_SCANNED -- and runs its startup scan
    over the row the table still holds. The scan is the real one and the table
    answers it through _claims, so what comes back is what a restart finds."""

    def _story(self, *, stopping):
        p, table, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        mid = _add_fact(p, cur, {"content": TEXT})["memory_id"]
        row = _stored_fact(cur)
        self.assertEqual(row["metadata"], {"kind": "tool"})
        table.add(row)  # committed, and still without an embedding
        p._onnx_failed_at = None
        p._write_stop = _NoWait(stopping)
        with patch.object(oracle_plugin, "_BACKFILL_MAX_ATTEMPTS", 3), \
                patch.object(p, "_embed_many_tagged", side_effect=RuntimeError(TRANSIENT)), \
                self.assertLogs(oracle_plugin.logger, "INFO") as logs:
            p._embed_worker_loop()
        promised = [m for m in logs.output if PROMISE in m]
        self.assertEqual(len(promised), 1, logs.output)  # it was told it would return
        self.assertEqual(list(p._embed_pending), [])  # and it let the row go
        nxt, _, _ = _provider(table)  # a new process: nothing scanned yet
        nxt._requeue_null_embeddings(host_id="testbox", bare_host_id="testbox")
        return mid, TEXT, promised[0], nxt

    def test_a_tool_fact_the_worker_gave_up_on_is_claimed_by_the_next_startup(self):
        mid, text, promised, nxt = self._story(stopping=False)
        self.assertIn("3 attempts", promised)
        self.assertEqual(
            list(nxt._embed_pending), [(mid, text)],
            "the worker logged that the next startup re-queues the row, and the "
            "startup scan of a new provider did not claim it (#133)",
        )

    def test_a_tool_fact_left_at_shutdown_is_claimed_by_the_next_startup(self):
        mid, text, promised, nxt = self._story(stopping=True)
        self.assertIn("after shutdown", promised)
        self.assertEqual(
            list(nxt._embed_pending), [(mid, text)],
            "the worker logged that the next startup re-queues the row, and the "
            "startup scan of a new provider did not claim it (#133)",
        )

    def test_the_provider_does_not_promise_a_re_queue_it_will_not_make(self):
        # Design-neutral: whatever the owner chooses, the log must not state a
        # recovery that does not happen. Either the next start really re-queues
        # the row, or the line stops promising it.
        for stopping in (False, True):
            with self.subTest(shutdown=stopping):
                mid, text, promised, nxt = self._story(stopping=stopping)
                reclaimed = (mid, text) in list(nxt._embed_pending)
                self.assertTrue(
                    reclaimed or PROMISE not in promised,
                    "the log promises a re-queue the next startup does not make: %r" % (promised,),
                )


if __name__ == "__main__":
    unittest.main()