"""#70: what search and recall do when the database refuses an embedding.

A hybrid search whose vector leg fails on the embedding side (the live case
is ORA-04036, the PGA limit) is answered by the text leg in the same call;
every text-only answer to a hybrid request carries a `degraded` field
(embedding failure, ONNX cooldown, ORA-51815 exhaustion); recall uses the
same fallback and logs one WARNING per turn; a vector-mode search during the
cooldown is a policy refusal that costs no pooled connection; a write that
hits ORA-04036 is stored with a NULL embedding and backfilled, like its
sibling ORA-04031. Fully mocked; no database."""

import json
import os
import sys
import time
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
from tests.conftest import assert_no_secrets  # noqa: E402
import __init__ as oracle_plugin  # noqa: E402

PGA = "ORA-04036: PGA memory used by the instance exceeds PGA_AGGREGATE_LIMIT"
QUERY = "printer ticket 90417"
NO_TERM = "?! .."
EMBEDDING_ERROR = {
    "not_run": "vector",
    "reason": "embedding_error",
    "code": "ORA-04036",
    "answered_by": "text",
}
COOLDOWN = {"not_run": "vector", "reason": "cooldown", "answered_by": "text"}
PLAIN_EMPTY = {"result": "No relevant memories found.", "count": 0}


def _provider(**tuning):
    p = oracle_plugin.OracleMemoryProvider()
    p._table = "HERMES_AGENT_MEMORY"
    p._onnx_model = "BGE_BASE_EN_V1_5"
    p._session_id = "sess-1"
    p._tuning = dict(oracle_plugin._read_tuning(use_module_values=True), **tuning)
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    # An ORA-51815 retry asks the connection for a fresh cursor: the same mock.
    cur.connection.cursor.return_value.__enter__.return_value = cur
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    # oracle_add reads back what it wrote and, once a session, looks for
    # staging rows that were left behind (tests/test_issue11.py covers both).
    # The tests here count and read the write's own statements.
    p._confirm_stored = MagicMock(return_value={"confirmed": True})
    p._staging_leftovers = MagicMock(return_value=None)
    return p, conn, cur


def _text_row(
    mid="m1",
    content="printer ticket 90417 was closed after the firmware rollback",
    score=80.0,
):
    """A row as the text leg returns it: a text score, no distance."""
    return (mid, "s1", "a1", "fact", content, "memory", score, None, None, None)


def _vector_row(
    mid="v1",
    content="the print queue stalled until the spooler was restarted",
    dist=0.2,
):
    return (mid, "s1", "a1", "fact", content, "memory", 0, dist, None, None)


def _refuse_embedding(cur, error=PGA, rows=None):
    """Every statement that embeds in the database fails with *error*; any
    other statement returns *rows*. Returns the list of statements sent."""
    sent = []

    def execute(sql, binds=None, **kw):
        sent.append(sql)
        if "VECTOR_EMBEDDING" in sql:
            raise RuntimeError(error)

    cur.execute.side_effect = execute
    cur.fetchall.return_value = [_text_row()] if rows is None else rows
    return sent


def _search(p, query=QUERY, **args):
    return p.handle_tool_call("oracle_search", {"query": query, **args})


class TestEmbeddingFailure(unittest.TestCase):
    def test_ora_04036_returns_the_text_rows_flagged_in_the_same_call(self):
        p, _, cur = _provider()
        sent = _refuse_embedding(cur)
        reply = json.loads(_search(p))
        self.assertEqual([r["memory_id"] for r in reply["results"]], ["m1"])
        self.assertEqual(reply["count"], 1)
        self.assertEqual(reply["degraded"], EMBEDDING_ERROR)
        # The fused statement once (no second attempt), then the text leg.
        self.assertEqual(len(sent), 2)
        self.assertIn("VECTOR_EMBEDDING", sent[0])
        self.assertNotIn("VECTOR_EMBEDDING", sent[1])
        self.assertIn("CONTAINS(content, :q, 1) > 0", sent[1])
        # The session is healthy: it goes back to the pool.
        p._pool.drop.assert_not_called()
        self.assertEqual(p._pool.acquire.call_count, 1)

    def test_the_read_path_starts_the_cooldown_for_ora_04036_as_for_ora_04031(self):
        # Decision: ORA-04036 is treated like its sibling ORA-04031. On the
        # read path that class starts the 60 s cooldown; both do.
        for error in (PGA, "ORA-04031: unable to allocate 4096 bytes of shared memory"):
            p, _, cur = _provider()
            sent = _refuse_embedding(cur, error)
            reply = json.loads(_search(p))
            self.assertEqual(reply["count"], 1, error)
            self.assertEqual(reply["degraded"]["reason"], "embedding_error", error)
            self.assertEqual(reply["degraded"]["code"], error[:9], error)
            self.assertEqual(len(sent), 2, error)
            self.assertTrue(p._onnx_in_cooldown(), error)

    def test_the_flag_carries_the_code_and_never_the_error_text(self):
        p, _, cur = _provider()
        _refuse_embedding(
            cur,
            PGA
            + " (session of APP_USER on db-host.example, dsn tcps://db-host.example:1522/svc)",
        )
        raw = _search(p)
        self.assertEqual(json.loads(raw)["degraded"], EMBEDDING_ERROR)
        # Through the helper, so the port 1522 is asserted absent as a whole
        # token, the way every other digit-only secret in this suite is.
        assert_no_secrets(self, raw, ("PGA", "APP_USER", "db-host", "tcps", "1522"))

    def test_a_text_leg_that_finds_nothing_says_the_vector_leg_did_not_run(self):
        p, _, cur = _provider()
        sent = _refuse_embedding(cur, rows=[])
        reply = json.loads(_search(p))
        self.assertEqual(reply["count"], 0)
        self.assertEqual(reply["degraded"], EMBEDDING_ERROR)
        self.assertIn("No relevant memories found", reply["result"])
        self.assertIn("the vector leg did not run", reply["result"])
        self.assertEqual(len(sent), 2)

    def test_no_usable_text_term_keeps_the_error(self):
        # Nothing can answer: no vector leg, and no term for a text leg. The
        # caller gets the error, as before, and no second statement runs.
        p, _, cur = _provider()
        sent = _refuse_embedding(cur)
        out = _search(p, NO_TERM)
        self.assertTrue(out.startswith("error:"), out)
        self.assertIn("In-database ONNX hybrid search failed", out)
        self.assertEqual(len(sent), 1)
        self.assertNotIn("CONTAINS", sent[0])
        self.assertTrue(p._onnx_in_cooldown())

    def test_a_text_leg_that_fails_too_reports_the_embedding_failure(self):
        p, _, cur = _provider()
        cur.execute.side_effect = RuntimeError(PGA)
        out = _search(p)
        self.assertTrue(out.startswith("error:"), out)
        self.assertIn("In-database ONNX hybrid search failed (ORA-04036", out)
        self.assertEqual(cur.execute.call_count, 2)
        p._pool.drop.assert_not_called()

    def test_a_broken_session_on_the_text_leg_keeps_the_session_handling(self):
        # The embedding fails, then the session dies under the text leg: the
        # connection is dropped and the search runs once more on a fresh one,
        # where the cooldown that the first failure started answers by text.
        p, _, _ = _provider()
        bad, good = MagicMock(name="bad"), MagicMock(name="good")
        for conn in (bad, good):
            conn.__enter__.return_value = conn
        bad_cur = bad.cursor.return_value.__enter__.return_value
        good_cur = good.cursor.return_value.__enter__.return_value
        bad_cur.execute.side_effect = [
            RuntimeError(PGA),
            RuntimeError("ORA-03113: end-of-file on communication channel"),
        ]
        good_cur.fetchall.return_value = [_text_row()]
        p._pool.acquire.side_effect = [bad, good]
        reply = json.loads(_search(p))
        self.assertEqual([r["memory_id"] for r in reply["results"]], ["m1"])
        self.assertEqual(reply["degraded"], COOLDOWN)
        p._pool.drop.assert_called_once_with(bad)
        self.assertEqual(good_cur.execute.call_count, 1)
        self.assertNotIn("VECTOR_EMBEDDING", good_cur.execute.call_args[0][0])

    def test_a_timeout_of_the_text_leg_is_a_timeout(self):
        p, _, cur = _provider()
        cur.execute.side_effect = [
            RuntimeError(PGA),
            RuntimeError("DPY-4024: call timeout of 30000 ms exceeded"),
        ]
        reply = json.loads(_search(p))
        self.assertTrue(reply["timed_out"])
        self.assertEqual(reply["count"], 0)

    def test_input_too_long_falls_back_without_a_cooldown(self):
        # ORA-54401 is an embedding-side error that never started the
        # cooldown; it still does not, and the text leg answers.
        p, _, cur = _provider()
        sent = _refuse_embedding(
            cur, "ORA-54401: ONNX runtime error: input exceeds 512 tokens"
        )
        reply = json.loads(_search(p))
        self.assertEqual(reply["count"], 1)
        self.assertEqual(reply["degraded"], dict(EMBEDDING_ERROR, code="ORA-54401"))
        self.assertEqual(len(sent), 2)
        self.assertFalse(p._onnx_in_cooldown())

    def test_the_fallback_scores_as_the_cooldown_path_does(self):
        # One statement and one scoring for every text-only answer.
        for ranking, want in (("weighted", 0.24), ("rrf", 0.5)):
            failing, _, cur = _provider(ranking=ranking)
            _refuse_embedding(
                cur,
                rows=[_text_row(content="unrelated words for the text leg to return")],
            )
            got = failing._execute_hybrid_search(cur, QUERY, "{printer}", 50)
            cooling, _, cur2 = _provider(ranking=ranking)
            cooling._onnx_failed_at = time.monotonic()
            cur2.fetchall.return_value = [
                _text_row(content="unrelated words for the text leg to return")
            ]
            ref = cooling._execute_hybrid_search(cur2, QUERY, "{printer}", 50)
            self.assertEqual(
                [(r["memory_id"], r["score"]) for r in got], [("m1", want)], ranking
            )
            self.assertEqual(list(got), list(ref), ranking)
            self.assertEqual(
                cur.execute.call_args[0][0], cur2.execute.call_args[0][0], ranking
            )


class TestOtherErrorsBehaveAsBefore(unittest.TestCase):
    def test_a_session_error_is_raised_and_retried_on_a_fresh_connection(self):
        p, _, _ = _provider()
        bad, good = MagicMock(name="bad"), MagicMock(name="good")
        for conn in (bad, good):
            conn.__enter__.return_value = conn
        bad_cur = bad.cursor.return_value.__enter__.return_value
        good_cur = good.cursor.return_value.__enter__.return_value
        bad_cur.execute.side_effect = RuntimeError(
            "ORA-03113: end-of-file on communication channel"
        )
        good_cur.fetchall.return_value = [_vector_row()]
        p._pool.acquire.side_effect = [bad, good]
        reply = json.loads(_search(p))
        self.assertEqual([r["memory_id"] for r in reply["results"]], ["v1"])
        self.assertNotIn("degraded", reply)
        self.assertEqual(
            bad_cur.execute.call_count, 1
        )  # no text leg on the broken session
        p._pool.drop.assert_called_once_with(bad)
        self.assertFalse(p._onnx_in_cooldown())

    def test_a_timeout_is_a_timeout_and_runs_no_text_leg(self):
        p, _, cur = _provider()
        cur.execute.side_effect = RuntimeError(
            "DPY-4024: call timeout of 30000 ms exceeded"
        )
        with self.assertRaises(TimeoutError):
            p._execute_hybrid_search(cur, QUERY, "{printer}", 10)
        self.assertEqual(cur.execute.call_count, 1)
        self.assertFalse(p._onnx_in_cooldown())

    def test_a_text_index_error_falls_back_to_the_vector_leg_unflagged(self):
        p, _, cur = _provider()
        cur.execute.side_effect = [
            RuntimeError("DRG-50901: text query parser syntax error"),
            None,
        ]
        cur.fetchall.return_value = [_vector_row()]
        reply = json.loads(_search(p))
        self.assertEqual([r["memory_id"] for r in reply["results"]], ["v1"])
        self.assertNotIn("degraded", reply)
        second = cur.execute.call_args_list[1][0][0]
        self.assertIn("VECTOR_EMBEDDING", second)
        self.assertNotIn("CONTAINS", second)
        self.assertFalse(p._onnx_in_cooldown())

    def test_errors_that_are_not_about_the_embedding_run_no_text_leg(self):
        for error in (
            "ORA-00942: table or view does not exist",  # the statement, not the model
            "'NoneType' object is not iterable",  # driver-level: handled as a broken session
        ):
            p, _, cur = _provider()
            cur.execute.side_effect = RuntimeError(error)
            with self.assertRaises(RuntimeError) as cm:
                p._execute_hybrid_search(cur, QUERY, "{printer}", 10)
            self.assertIn(
                "In-database ONNX hybrid search failed", str(cm.exception), error
            )
            self.assertEqual(cur.execute.call_count, 1, error)
            self.assertFalse(p._onnx_in_cooldown(), error)


class TestDegradedFlag(unittest.TestCase):
    def test_a_normal_hybrid_answer_has_no_flag(self):
        p, _, cur = _provider()
        cur.fetchall.return_value = [_vector_row(), _text_row()]
        reply = json.loads(_search(p))
        self.assertEqual(sorted(reply), ["count", "results"])
        self.assertEqual(reply["count"], 2)

    def test_a_normal_empty_answer_is_unchanged(self):
        p, _, cur = _provider()
        cur.fetchall.return_value = []
        self.assertEqual(json.loads(_search(p)), PLAIN_EMPTY)

    def test_the_cooldown_reply_is_flagged(self):
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        cur.fetchall.return_value = [_text_row()]
        reply = json.loads(_search(p))
        self.assertEqual([r["memory_id"] for r in reply["results"]], ["m1"])
        self.assertEqual(reply["degraded"], COOLDOWN)
        self.assertEqual(cur.execute.call_count, 1)
        self.assertNotIn("VECTOR_EMBEDDING", cur.execute.call_args[0][0])

    def test_a_cooldown_reply_with_no_rows_says_the_vector_leg_did_not_run(self):
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        cur.fetchall.return_value = []
        reply = json.loads(_search(p))
        self.assertEqual(reply["count"], 0)
        self.assertEqual(reply["degraded"], COOLDOWN)
        self.assertIn("the vector leg did not run", reply["result"])

    def test_a_cooldown_query_without_a_term_says_that_no_leg_ran(self):
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        reply = json.loads(_search(p, NO_TERM))
        self.assertEqual(reply["count"], 0)
        self.assertEqual(reply["degraded"], dict(COOLDOWN, answered_by="none"))
        self.assertIn("neither search leg ran", reply["result"])
        cur.execute.assert_not_called()

    def test_the_ora_51815_degradation_is_flagged(self):
        p, _, cur = _provider()
        sent = _refuse_embedding(
            cur,
            "ORA-51815: INMEMORY NEIGHBOR GRAPH HNSW vector index snapshot is too old.",
        )
        with patch.object(oracle_plugin.time, "sleep"):
            reply = json.loads(_search(p))
        self.assertEqual([r["memory_id"] for r in reply["results"]], ["m1"])
        self.assertEqual(
            reply["degraded"],
            {
                "not_run": "vector",
                "reason": "index_snapshot",
                "code": "ORA-51815",
                "answered_by": "text",
            },
        )
        self.assertEqual(len(sent), oracle_plugin._51815_RETRIES + 1)
        self.assertFalse(p._onnx_in_cooldown())

    def test_text_and_vector_modes_are_never_flagged(self):
        p, _, cur = _provider()
        cur.fetchall.return_value = [_text_row()]
        self.assertNotIn("degraded", json.loads(_search(p, mode="text")))
        cur.fetchall.return_value = [_vector_row()]
        self.assertNotIn("degraded", json.loads(_search(p, mode="vector")))
        # A text search during the cooldown is what was asked for, not a degraded hybrid.
        p._onnx_failed_at = time.monotonic()
        cur.fetchall.return_value = []
        self.assertEqual(json.loads(_search(p, mode="text")), PLAIN_EMPTY)

    def test_the_flag_survives_weighting_and_the_top_k_cut(self):
        p, _, cur = _provider()
        _refuse_embedding(
            cur, rows=[_text_row(f"m{i}", score=90.0 - i) for i in range(6)]
        )
        rows = p._search(QUERY, top_k=3, rerank=True)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows.degraded, EMBEDDING_ERROR)
        for row in rows:
            self.assertNotIn("degraded", row)

    def test_a_skill_search_answered_by_the_text_leg_is_flagged_too(self):
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        cur.fetchall.return_value = []
        reply = json.loads(
            p.handle_tool_call(
                "oracle_load_skill", {"action": "search", "query": QUERY}
            )
        )
        self.assertEqual(reply["count"], 0)
        self.assertEqual(reply["degraded"], COOLDOWN)
        healthy, _, cur2 = _provider()
        cur2.fetchall.return_value = []
        reply = json.loads(
            healthy.handle_tool_call(
                "oracle_load_skill", {"action": "search", "query": QUERY}
            )
        )
        self.assertEqual(sorted(reply), ["count", "skills"])


class TestRecall(unittest.TestCase):
    @staticmethod
    def _recall_warnings(logs):
        return [
            r
            for r in logs.records
            if r.levelname == "WARNING" and "recall" in r.getMessage()
        ]

    def test_recall_falls_back_to_the_text_leg_and_logs_one_warning(self):
        p, _, cur = _provider()
        sent = _refuse_embedding(cur)
        with self.assertLogs(oracle_plugin.logger, level="DEBUG") as logs:
            p.on_turn_start(1, QUERY)
            body = p.prefetch(QUERY)
        self.assertIn("printer ticket 90417 was closed", body)
        self.assertEqual(p.recall_status().count, 1)
        self.assertEqual(
            len(sent), 2
        )  # one search for the turn: fused, then the text leg
        warnings = self._recall_warnings(logs)
        self.assertEqual(len(warnings), 1, [r.getMessage() for r in logs.records])
        self.assertIn("ORA-04036", warnings[0].getMessage())

    def test_recall_during_the_cooldown_logs_one_warning(self):
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        cur.fetchall.return_value = [_text_row()]
        with self.assertLogs(oracle_plugin.logger, level="DEBUG") as logs:
            body = p.prefetch(QUERY)
        self.assertIn("printer ticket 90417 was closed", body)
        warnings = self._recall_warnings(logs)
        self.assertEqual(len(warnings), 1, [r.getMessage() for r in logs.records])
        self.assertIn("cooldown", warnings[0].getMessage())

    def test_a_failed_recall_logs_one_warning_and_recalls_nothing(self):
        p, _, cur = _provider()
        cur.execute.side_effect = RuntimeError(PGA)
        with self.assertLogs(oracle_plugin.logger, level="DEBUG") as logs:
            p.on_turn_start(1, QUERY)
            self.assertEqual(p.prefetch(QUERY), "")
        self.assertIsNone(p.recall_status())
        warnings = self._recall_warnings(logs)
        self.assertEqual(len(warnings), 1, [r.getMessage() for r in logs.records])
        self.assertIn("ORA-04036", warnings[0].getMessage())

    def test_a_healthy_recall_logs_no_warning(self):
        p, _, cur = _provider()
        cur.fetchall.return_value = [_vector_row(), _text_row()]
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            body = p.prefetch(QUERY)
        self.assertIn("printer ticket 90417 was closed", body)


class TestVectorModeDuringTheCooldown(unittest.TestCase):
    def test_refused_as_a_policy_error_without_dropping_or_retrying(self):
        p, conn, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        with self.assertRaises(oracle_plugin._PolicyError) as cm:
            p._search(QUERY, mode="vector", top_k=5)
        self.assertIn("in cooldown", str(cm.exception))
        self.assertEqual(
            p._pool.acquire.call_count, 1
        )  # not retried as a session error
        p._pool.drop.assert_not_called()
        conn.close.assert_called_once()  # the healthy session returns to the pool
        cur.execute.assert_not_called()

    def test_the_tool_reports_the_refusal(self):
        p, _, _ = _provider()
        p._onnx_failed_at = time.monotonic()
        out = _search(p, mode="vector")
        self.assertTrue(out.startswith("error:"), out)
        self.assertIn("in cooldown", out)
        p._pool.drop.assert_not_called()


class TestWritePath(unittest.TestCase):
    """ORA-04036 on a write: the row is stored with a NULL embedding and
    queued for the backfill, and the statement does not start the cooldown,
    exactly as for ORA-04031."""

    ERRORS = (PGA, "ORA-04031: unable to allocate 4096 bytes of shared memory")

    def test_ora_04036_is_in_the_transient_class(self):
        self.assertTrue(oracle_plugin.OracleMemoryProvider._is_onnx_transient(PGA))
        self.assertTrue(
            oracle_plugin.OracleMemoryProvider._is_onnx_transient("  " + PGA)
        )

    def test_oracle_add_stores_the_row_with_a_null_embedding_and_queues_the_backfill(
        self,
    ):
        for error in self.ERRORS:
            p, conn, cur = _provider(add_similar_min=0)
            p._queue_embed_backfill = MagicMock()
            sent = _refuse_embedding(cur, error)
            reply = json.loads(
                p.handle_tool_call(
                    "oracle_add", {"content": "The export runs nightly at 02:00"}
                )
            )
            self.assertEqual(reply["result"], "Fact stored.", error)
            self.assertEqual(len(sent), 2, error)
            self.assertIn("VECTOR_EMBEDDING", sent[0], error)
            self.assertIn("INSERT", sent[1], error)
            self.assertNotIn("VECTOR_EMBEDDING", sent[1], error)
            conn.commit.assert_called_once()
            p._queue_embed_backfill.assert_called_once_with(
                reply["memory_id"], "The export runs nightly at 02:00"
            )
            self.assertFalse(p._onnx_in_cooldown(), error)

    def test_oracle_update_stores_the_text_with_a_null_embedding_and_queues_the_backfill(
        self,
    ):
        for error in self.ERRORS:
            p, conn, cur = _provider()
            p._queue_embed_backfill = MagicMock()
            cur.rowcount = 1
            sent = _refuse_embedding(cur, error)
            reply = json.loads(
                p.handle_tool_call(
                    "oracle_update",
                    {"memory_id": "fact_1", "content": "The export now runs at 03:00"},
                )
            )
            self.assertEqual(reply, {"result": "updated", "memory_id": "fact_1"}, error)
            self.assertEqual(len(sent), 2, error)
            self.assertIn("VECTOR_EMBEDDING", sent[0], error)
            self.assertIn("embedding = NULL", sent[1], error)
            conn.commit.assert_called_once()
            p._queue_embed_backfill.assert_called_once_with(
                "fact_1", "The export now runs at 03:00"
            )
            self.assertFalse(p._onnx_in_cooldown(), error)


if __name__ == "__main__":
    unittest.main()
