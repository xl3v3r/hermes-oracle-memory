"""#28 item 1: the rows the provider writes without a tool call (a turn, an
ended session, a skill use) are stored without an embedding.

No search reads these rows (_JUNK), so an embedding would cost one in-database
inference and one vector-index entry per row for nothing. They are still
written, and oracle_get still reads them. Every other write embeds as before.
Fully mocked; no database."""

import os
import sys
import time
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402

USER = "what is the schedule of the billing export"
MESSAGES = [
    {"role": "user", "content": "a message long enough to be kept as session notes"}
]
ALL_KINDS = frozenset({"turn", "session", "skill_usage"})


def _provider():
    p = oracle_plugin.OracleMemoryProvider()
    p._table = "HERMES_AGENT_MEMORY"
    p._onnx_model = "BGE_BASE_EN_V1_5"
    p._session_id = "sess-1"
    p._agent_context = "primary"
    p._tuning = dict(
        oracle_plugin._read_tuning(use_module_values=True), capture=ALL_KINDS
    )
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = 1
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    return p, conn, cur


def _capture_all(p):
    """The three writes the provider makes on its own, in order."""
    p.sync_turn(USER, "it runs nightly")
    p.on_session_end(MESSAGES)
    p._on_skill_lifecycle_impl(action="used", skill_name="pdf", session_id="sess-1")


def _queued(p):
    """The rows waiting for the background writer, without starting it."""
    items = []
    while not p._write_queue.empty():
        items.append(p._write_queue.get_nowait())
    return items


class TestCaptureRowsAskForNoEmbedding(unittest.TestCase):
    def test_turn_session_and_skill_use_rows_are_queued_unembedded(self):
        p, _, _ = _provider()
        p._queue_background_insert = MagicMock()
        _capture_all(p)
        calls = p._queue_background_insert.call_args_list
        self.assertEqual(
            [(c.kwargs["role"], c.kwargs["metadata"]["kind"]) for c in calls],
            [("turn", "turn"), ("session", "session_end"), ("fact", "skill_usage")],
        )
        for c in calls:
            self.assertIs(c.kwargs["embed"], False, c.kwargs["metadata"])

    def test_the_flag_reaches_the_writer_queue(self):
        p, _, _ = _provider()
        with patch.object(p, "_ensure_write_worker"):
            _capture_all(p)
        items = _queued(p)
        self.assertEqual([i["role"] for i in items], ["turn", "session", "fact"])
        self.assertEqual([i["embed"] for i in items], [False, False, False])

    def test_a_queued_row_embeds_unless_told_otherwise(self):
        p, _, _ = _provider()
        with patch.object(p, "_ensure_write_worker"):
            p._queue_background_insert(
                memory_id="m1",
                session_id="s",
                role="fact",
                content="c",
                target="memory",
                metadata={},
            )
        self.assertEqual([i["embed"] for i in _queued(p)], [True])

    def test_a_row_handed_to_a_live_peer_keeps_the_flag(self):
        # #40: a provider that was shut down hands its queued row to a live
        # provider of the process. The row must not gain an embedding there.
        live, _, _ = _provider()
        dead, _, _ = _provider()
        dead._initialized = True
        dead._pool = None
        dead._write_stop.set()
        with (
            patch.object(dead, "_live_provider_for", return_value=live),
            patch.object(live, "_ensure_write_worker"),
        ):
            dead._queue_background_insert(
                memory_id="turn_1",
                session_id="sess-1",
                role="turn",
                content="c",
                target="memory",
                metadata={"kind": "turn"},
                embed=False,
            )
        self.assertEqual(
            [(i["memory_id"], i["embed"]) for i in _queued(live)], [("turn_1", False)]
        )

    def test_explicit_writes_still_embed(self):
        p, _, _ = _provider()
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        p.on_memory_write("add", "memory", "The export runs nightly")
        p._write_queue.join()  # the mirror is written by the background writer (#64)
        p._write_stop.set()
        p.handle_tool_call(
            "oracle_add", {"content": "The invoice backfill job is owned by billing"}
        )
        self.assertEqual(p._insert.call_count, 2)
        for c in p._insert.call_args_list:
            self.assertTrue(c.kwargs.get("embed", True), c.kwargs)


class TestInsertWithoutEmbedding(unittest.TestCase):
    ROW = dict(
        memory_id="turn_1",
        session_id="s",
        role="turn",
        content="USER: hi\nASSISTANT: hello",
        target="memory",
        metadata={"kind": "turn"},
    )

    def _spies(self, p):
        """Everything that computes or schedules an embedding."""
        return (
            patch.object(p, "_queue_embed_backfill"),
            patch.object(p, "_embed_many_tagged"),
            patch.object(p, "_embed"),
            patch.object(p, "_safe_embed_text"),
        )

    def test_one_statement_with_a_null_embedding_and_no_inference(self):
        p, conn, cur = _provider()
        backfill, embed_many, embed, embed_text = self._spies(p)
        with backfill as q, embed_many as em, embed as e, embed_text as et:
            p._insert(**self.ROW, embed=False)
        self.assertEqual(cur.execute.call_count, 1)
        sql, binds = cur.execute.call_args[0]
        # The statement the provider already uses for a row it must store
        # without an embedding: NULL embedding, NULL model stamp.
        self.assertEqual(sql, p._insert_sql(embed=False, row_columns=False))
        self.assertNotIn("VECTOR_EMBEDDING", sql)
        self.assertIn(":5, NULL, SYSTIMESTAMP", sql)
        self.assertEqual(
            binds,
            (
                "turn_1",
                "s",
                p._agent_id,
                "turn",
                self.ROW["content"],
                "memory",
                '{"kind": "turn"}',
                self.ROW["content"],
            ),
        )
        self.assertNotIn(p._onnx_model, binds)
        conn.commit.assert_called_once()
        for spy in (q, em, e, et):
            spy.assert_not_called()

    def test_the_same_row_embeds_by_default(self):
        p, _, cur = _provider()
        with patch.object(p, "_queue_embed_backfill") as q:
            p._insert(**self.ROW)
        sql, binds = cur.execute.call_args[0]
        self.assertIn(f"VECTOR_EMBEDDING({p._onnx_model} USING", sql)
        self.assertIn(p._onnx_model, binds)
        q.assert_not_called()

    def test_no_backfill_is_queued_so_the_row_stays_unembedded(self):
        p, _, _ = _provider()
        with patch.object(p, "_ensure_embed_worker") as worker:
            p._insert(**self.ROW, embed=False)
        self.assertFalse(p._embed_pending)
        worker.assert_not_called()

    def test_the_model_is_not_consulted(self):
        # During an ONNX cooldown an embedded write is stored without an
        # embedding and queued for the backfill; without a model it is
        # refused. A row that never gets an embedding needs neither.
        for state in ("cooldown", "no model"):
            p, conn, cur = _provider()
            if state == "cooldown":
                p._onnx_failed_at = time.monotonic()
            else:
                p._onnx_model = None
            with patch.object(p, "_queue_embed_backfill") as q:
                p._insert(**self.ROW, embed=False)
            self.assertEqual(cur.execute.call_count, 1, state)
            self.assertNotIn("VECTOR_EMBEDDING", cur.execute.call_args[0][0], state)
            conn.commit.assert_called_once()
            q.assert_not_called()

    def test_a_failed_write_is_raised_once_and_never_blamed_on_the_model(self):
        # The background writer's retry ladder owns the retries (#42). There
        # is no embedding to fall back from, so no second statement here, and
        # an error of this write says nothing about the ONNX model.
        p, conn, cur = _provider()
        cur.execute.side_effect = RuntimeError(
            "ORA-04036: PGA memory used by the instance exceeds PGA_AGGREGATE_LIMIT"
        )
        with self.assertRaises(RuntimeError) as cm:
            p._insert(**self.ROW, embed=False)
        self.assertIn("ORA-04036", str(cm.exception))
        self.assertEqual(cur.execute.call_count, 1)
        conn.commit.assert_not_called()
        self.assertIsNone(p._onnx_failed_at)

    def test_a_duplicate_id_raises_the_database_error_unchanged(self):
        p, _, cur = _provider()
        cur.execute.side_effect = RuntimeError("ORA-00001: unique constraint violated")
        with self.assertRaises(RuntimeError) as cm:
            p._insert(**self.ROW, embed=False)
        self.assertIn("ORA-00001", str(cm.exception))

    def test_without_a_pool_it_fails_like_any_insert(self):
        p, _, _ = _provider()
        p._pool = None
        with self.assertRaises(RuntimeError):
            p._insert(**self.ROW, embed=False)


class TestEndToEndThroughTheWriter(unittest.TestCase):
    def test_each_capture_row_is_written_with_a_null_embedding(self):
        p, conn, cur = _provider()
        with patch.object(p, "_ensure_write_worker"):
            _capture_all(p)
        items = _queued(p)
        self.assertEqual(len(items), 3)
        with (
            patch.object(p, "_queue_embed_backfill") as q,
            patch.object(p, "_embed_many_tagged") as em,
            patch.object(p, "_safe_embed_text") as et,
        ):
            for item in items:
                p._write_item_with_retry(item)
        self.assertEqual(cur.execute.call_count, 3)
        null_sql = p._insert_sql(embed=False, row_columns=False)
        for call in cur.execute.call_args_list:
            sql, binds = call[0]
            self.assertEqual(sql, null_sql)
            self.assertNotIn("VECTOR_EMBEDDING", sql)
            self.assertNotIn(p._onnx_model, binds)
        self.assertEqual(
            [c[0][1][3] for c in cur.execute.call_args_list],
            ["turn", "session", "fact"],
        )
        self.assertTrue(
            cur.execute.call_args_list[2][0][1][4].startswith(
                "[skill_usage] [skill:pdf]"
            )
        )
        self.assertEqual(conn.commit.call_count, 3)
        for spy in (q, em, et):
            spy.assert_not_called()
        self.assertEqual(p.health()["write_failures"], 0)

    def test_a_transient_failure_is_retried_with_the_flag_kept(self):
        p, _, cur = _provider()
        cur.execute.side_effect = [
            RuntimeError("DPY-4005: timed out waiting for the connection pool"),
            None,
        ]
        item = dict(TestInsertWithoutEmbedding.ROW, embed=False)
        with (
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.0),
            patch.object(p, "_queue_embed_backfill") as q,
        ):
            p._write_item_with_retry(item)
        self.assertEqual(cur.execute.call_count, 2)
        for call in cur.execute.call_args_list:
            self.assertNotIn("VECTOR_EMBEDDING", call[0][0])
        q.assert_not_called()
        self.assertEqual(p.health()["write_failures"], 0)


class TestNothingEmbedsThemLater(unittest.TestCase):
    def test_the_startup_scan_cannot_claim_a_capture_row(self):
        # _requeue_null_embeddings re-queues NULL-embedding rows for the
        # backfill, but only rows attributed to this host: skill-corpus ids
        # (skill:<host>:...) and rows tagged metadata.host (#41). A capture
        # row is neither, so the scan leaves it without an embedding.
        p, _, cur = _provider()
        cur.fetchall.return_value = []
        p._requeue_null_embeddings(host_id="testhost")
        scan_sql = cur.execute.call_args[0][0]
        self.assertIn("embedding IS NULL", scan_sql)
        self.assertIn("memory_id LIKE :skill_pfx", scan_sql)
        self.assertIn("'$.host') = :host", scan_sql)

        p._queue_background_insert = MagicMock()
        _capture_all(p)
        for c in p._queue_background_insert.call_args_list:
            self.assertNotIn("host", c.kwargs["metadata"])
            self.assertFalse(
                c.kwargs["memory_id"].startswith("skill:"), c.kwargs["memory_id"]
            )


class TestStillReadAndStillNotSearched(unittest.TestCase):
    def test_oracle_get_reads_a_row_that_has_no_embedding(self):
        p, _, cur = _provider()
        when = datetime(2026, 1, 2, tzinfo=timezone.utc)
        # memory_id, session_id, agent_id, role, target, content, metadata,
        # created_at, embedding_updated_at
        cur.fetchall.return_value = [
            (
                "turn_1",
                "sess-1",
                "default",
                "turn",
                "memory",
                "USER: hi\nASSISTANT: hello",
                '{"kind": "turn"}',
                when,
                when,
            ),
        ]
        rows = p._get_rows(memory_ids=["turn_1"])
        self.assertEqual(
            [(r["memory_id"], r["role"], r["kind"], r["content"]) for r in rows],
            [("turn_1", "turn", "turn", "USER: hi\nASSISTANT: hello")],
        )
        sql = cur.execute.call_args[0][0]
        # An exact read: no vector function, and no condition on the embedding.
        self.assertNotIn("VECTOR_", sql)
        self.assertNotIn("embedding IS", sql)

        rows = p._get_rows(session_id="sess-1")
        self.assertEqual(len(rows), 1)
        self.assertNotIn("embedding IS", cur.execute.call_args[0][0])

    def test_no_search_returns_them(self):
        junk = oracle_plugin.OracleMemoryProvider._JUNK
        self.assertIn("NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')", junk)
        self.assertIn("NOT LIKE '[skill\\_usage]%'", junk)
        p, _, _ = _provider()
        for skill_rows in ("all", "meta", "meta_only"):
            filters, _ = p._row_filters(skill_rows=skill_rows)
            self.assertTrue(filters.startswith(junk), skill_rows)
        # The vector leg also reads only rows that have an embedding.
        self.assertIn("WHERE embedding IS NOT NULL", p._vector_leg_sql(""))


if __name__ == "__main__":
    unittest.main()
