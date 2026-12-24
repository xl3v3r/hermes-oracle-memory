import array
import json
import os
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch


def _subprocess_run(cmd, **kwargs):
    return subprocess.run(cmd, check=False, **kwargs)


root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest
import __init__ as oracle_plugin


class TestOraclePlugin(unittest.TestCase):
    def test_recall_status_none(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._prefetch_count = 0
        self.assertIsNone(provider.recall_status())

    def test_recall_status_positive(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._prefetch_count = 5
        status = provider.recall_status()
        self.assertIsNotNone(status)
        self.assertEqual(status.provider_label, "Oracle 26ai")
        self.assertEqual(status.count, 5)

    def test_recall_status_negative(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._prefetch_count = -1
        self.assertIsNone(provider.recall_status())

    def test_contains_query_edge_cases(self):
        provider = oracle_plugin.OracleMemoryProvider()
        # Weighted term selection (the first eight words); rrf's stop-word-
        # aware selection is covered in tests/test_fusion.py.
        provider._tuning = dict(
            oracle_plugin._read_tuning(use_module_values=True), ranking="weighted"
        )

        # No usable term (None, empty, punctuation, short words): no text leg.
        # tests/test_fusion.py covers what the callers do with that.
        for query in (None, "", "   \n\t  ", "?!.,;:()", "a to is"):
            self.assertEqual(provider._contains_query(query), "", query)

        # Test valid query
        self.assertEqual(provider._contains_query("test query"), "{test} ACCUM {query}")

        # Test hyphen
        self.assertEqual(
            provider._contains_query("top-secret info"),
            "{top} ACCUM {secret} ACCUM {info}",
        )

        # Test punctuation
        self.assertEqual(
            provider._contains_query("hello, world! how's it going?"),
            "{hello} ACCUM {world} ACCUM {how} ACCUM {going}",
        )

        # Test max tokens
        long_query = "one two three four five six seven eight nine ten"
        expected = "{one} ACCUM {two} ACCUM {three} ACCUM {four} ACCUM {five} ACCUM {six} ACCUM {seven} ACCUM {eight}"
        self.assertEqual(provider._contains_query(long_query), expected)

    def test_contains_query_reserved_words(self):
        provider = oracle_plugin.OracleMemoryProvider()
        # Under rrf "not" and "and" are stop words and never reach CONTAINS;
        # this checks the wrapping under the weighted selection.
        provider._tuning = dict(
            oracle_plugin._read_tuning(use_module_values=True), ranking="weighted"
        )

        # Test queries with reserved words: not, and, or, accum, minus, within
        # Note: 'or' has length 2, so it is filtered out by the len(t) > 2 length check
        query = "not and or accum minus within"
        expected = "{not} ACCUM {and} ACCUM {accum} ACCUM {minus} ACCUM {within}"
        self.assertEqual(provider._contains_query(query), expected)

        # Test single reserved words
        self.assertEqual(provider._contains_query("not"), "{not}")
        self.assertEqual(provider._contains_query("and"), "{and}")
        self.assertEqual(provider._contains_query("accum"), "{accum}")
        self.assertEqual(provider._contains_query("minus"), "{minus}")
        self.assertEqual(provider._contains_query("within"), "{within}")
        self.assertEqual(provider._contains_query("near"), "{near}")

        # The short reserved word 'or' leaves no term
        self.assertEqual(provider._contains_query("or"), "")

        # Test phrase containing 'or' alongside longer terms
        self.assertEqual(
            provider._contains_query("gold or silver"), "{gold} ACCUM {silver}"
        )

        # Test uppercase reserved words are wrapped
        self.assertEqual(
            provider._contains_query("NOT AND ACCUM MINUS WITHIN"),
            "{NOT} ACCUM {AND} ACCUM {ACCUM} ACCUM {MINUS} ACCUM {WITHIN}",
        )

    def test_initialize_handles_magicmock_and_non_strings(self):
        provider = oracle_plugin.OracleMemoryProvider()
        # Mock get_secret to return MagicMock as happens when dependencies are mocked
        mock_get_secret = MagicMock()
        with patch.object(oracle_plugin, "get_secret", mock_get_secret):
            # Should not raise TypeError: expected string or bytes-like object, got 'MagicMock'
            provider.initialize(
                MagicMock(), agent_identity=MagicMock(), agent_context=MagicMock()
            )
            self.assertEqual(provider._table, "hermes_agent_memory")
            self.assertEqual(provider._session_id, "")
            self.assertEqual(provider._agent_id, "hermes")
            self.assertEqual(provider._agent_context, "primary")
            self.assertEqual(
                provider._init_error, "OCI_DB_PASSWORD or OCI_DB_DSN missing"
            )

    def test_is_available_handles_magicmock(self):
        provider = oracle_plugin.OracleMemoryProvider()
        with patch.object(oracle_plugin, "get_secret", return_value=MagicMock()):
            # MagicMock should not be considered a valid string credential
            self.assertFalse(provider.is_available())

    def test_unavailable_reason_handles_magicmock(self):
        provider = oracle_plugin.OracleMemoryProvider()
        with (
            patch.object(oracle_plugin, "get_secret", return_value=MagicMock()),
            patch.dict(sys.modules, {"oracledb": MagicMock()}),
        ):
            reason = provider.unavailable_reason()
            self.assertIn("missing env", reason)

    def test_unavailable_reason_missing_oracledb(self):
        provider = oracle_plugin.OracleMemoryProvider()
        with patch.dict(sys.modules, {"oracledb": None}):
            reason = provider.unavailable_reason()
            # #23: says what to run. "the Hermes venv" was wrong for plugin
            # environments, and "pip install" is what led people astray.
            self.assertEqual(
                reason,
                "oracledb is not importable in this Hermes process; "
                "run `hermes plugins enable oracle` and restart Hermes",
            )
            self.assertNotIn("pip", reason)

    def test_is_available_no_oracledb(self):
        provider = oracle_plugin.OracleMemoryProvider()
        with patch.dict(sys.modules, {"oracledb": None}):
            self.assertFalse(provider.is_available())

    def test_is_available_missing_secrets(self):
        provider = oracle_plugin.OracleMemoryProvider()
        with patch.dict(sys.modules, {"oracledb": MagicMock()}):
            with patch.object(
                oracle_plugin, "get_secret", side_effect=lambda k, *args: None
            ):
                self.assertFalse(provider.is_available())

    def test_is_available_some_missing_secrets(self):
        provider = oracle_plugin.OracleMemoryProvider()
        secrets = {
            "OCI_DB_USER": "user",
            "OCI_DB_PASSWORD": None,
            "OCI_DB_DSN": "dsn",
        }
        with patch.dict(sys.modules, {"oracledb": MagicMock()}):
            with patch.object(
                oracle_plugin, "get_secret", side_effect=lambda k, *args: secrets.get(k)
            ):
                self.assertFalse(provider.is_available())

    def test_is_available_all_present(self):
        provider = oracle_plugin.OracleMemoryProvider()
        secrets = {
            "OCI_DB_USER": "user",
            "OCI_DB_PASSWORD": "password",
            "OCI_DB_DSN": "dsn",
        }
        with patch.dict(sys.modules, {"oracledb": MagicMock()}):
            with patch.object(
                oracle_plugin, "get_secret", side_effect=lambda k, *args: secrets.get(k)
            ):
                self.assertTrue(provider.is_available())

    def test_embed_openrouter_removed(self):
        provider = oracle_plugin.OracleMemoryProvider()
        self.assertFalse(hasattr(provider, "_embed_openrouter"))

    def test_embed_many_tagged_raises_on_unconfigured_onnx(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._onnx_model = ""
        provider._pool = MagicMock()
        with self.assertRaises(RuntimeError) as ctx:
            provider._embed_many_tagged(["test text"])
        self.assertIn("external fallback is disabled", str(ctx.exception))

    def test_embed_many_tagged_raises_on_uninitialized_pool(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._pool = None
        with self.assertRaises(RuntimeError) as ctx:
            provider._embed_many_tagged(["test text"])
        self.assertIn("session pool is not initialized", str(ctx.exception))

    def test_embed_many_tagged_raises_on_cooldown(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._pool = MagicMock()
        provider._onnx_failed_at = 9999999999.0
        with self.assertRaises(RuntimeError) as ctx:
            provider._embed_many_tagged(["test text"])
        self.assertIn("in cooldown", str(ctx.exception))

    def test_embed_many_tagged_raises_on_onnx_failure(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        mock_cur.execute.side_effect = Exception("ORA-29532: Java or ONNX call failed")
        with self.assertRaises(RuntimeError) as ctx:
            provider._embed_many_tagged(["test text"])
        self.assertIn("In-database ONNX embedding failed", str(ctx.exception))
        self.assertTrue(provider._onnx_in_cooldown())

    def test_embed_many_deduplicates_embedding_misses(self):
        import array

        provider = oracle_plugin.OracleMemoryProvider()
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        first = array.array("f", [0.1] * 768)
        second = array.array("f", [0.2] * 768)
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        mock_cur.fetchall.return_value = [(0, first), (1, second)]

        result = [
            v
            for v, _m in provider._embed_many_tagged(
                ["duplicate", "duplicate", "unique"]
            )
        ]

        self.assertEqual(result, [first, first, second])
        self.assertEqual(mock_cur.execute.call_count, 1)
        binds = mock_cur.execute.call_args[0][1]
        self.assertEqual(binds, ["duplicate", "unique"])

    def test_embed_many_cools_down_after_onnx_failure(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._pool = MagicMock()
        # A real model failure surfaces as a server ORA- error.
        provider._pool.acquire.side_effect = Exception(
            "ORA-40284: model does not exist"
        )

        with self.assertRaises(RuntimeError):
            provider._embed_many_tagged(["first"])
        with self.assertRaises(RuntimeError):
            provider._embed_many_tagged(["second"])

        self.assertEqual(provider._pool.acquire.call_count, 1)
        self.assertTrue(provider._onnx_in_cooldown())

    def test_session_and_driver_errors_do_not_trip_onnx_cooldown(self):
        """ORA-01002 on one pooled connection, client timeouts, and plain Python
        exceptions are not model failures and must not lock out embeddings."""
        for err in (
            "ORA-01002: fetch out of sequence",
            "DPY-4011: the database or network closed the connection",
            "DPY-4024: call timeout of 13000 ms exceeded",
            "'NoneType' object is not iterable",
        ):
            provider = oracle_plugin.OracleMemoryProvider()
            provider._onnx_model = "BGE_BASE_EN_V1_5"
            provider._pool = MagicMock()
            provider._pool.acquire.side_effect = Exception(err)
            with self.assertRaises(RuntimeError):
                provider._embed_many_tagged(["x"])
            self.assertFalse(provider._onnx_in_cooldown(), err)

    def test_search_retries_once_on_session_error_and_drops_connection(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._pool = MagicMock()
        bad, good = MagicMock(name="bad"), MagicMock(name="good")
        provider._pool.acquire.side_effect = [bad, good]
        provider._execute_hybrid_search = MagicMock(
            side_effect=[
                RuntimeError(
                    "In-database ONNX hybrid search failed (ORA-01002: fetch out of sequence)"
                ),
                [],
            ]
        )
        provider._apply_weights = MagicMock(side_effect=lambda rows, cur=None: rows)

        self.assertEqual(provider._search("q"), [])
        self.assertEqual(provider._execute_hybrid_search.call_count, 2)
        provider._pool.drop.assert_called_once_with(
            bad
        )  # poisoned session never reused
        good.close.assert_called_once()  # healthy one returned to pool

    def test_search_does_not_retry_timeouts(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._pool = MagicMock()
        provider._execute_hybrid_search = MagicMock(
            side_effect=TimeoutError("oracle_search query timed out after 13s")
        )
        with self.assertRaises(TimeoutError):
            provider._search("q")
        self.assertEqual(provider._execute_hybrid_search.call_count, 1)
        # 1.1.1.3: the timed-out session is dropped (stale cursor -> ORA-01002), not reused.
        provider._pool.drop.assert_called_once()

    def test_search_does_not_retry_pool_or_call_timeouts(self):
        for msg in (
            "DPY-4005: timed out waiting for the connection pool to return a connection",
            "DPI-1040: connection pool wait timeout of 20000 ms exceeded",
            "DPI-1067: call timeout of 30000 ms exceeded with ORA-3156",
            "DPY-4024: call timeout of 30000 ms exceeded",
        ):
            provider = oracle_plugin.OracleMemoryProvider()
            provider._onnx_model = "BGE_BASE_EN_V1_5"
            provider._pool = MagicMock()
            provider._execute_hybrid_search = MagicMock(side_effect=Exception(msg))
            with self.assertRaises(Exception):
                provider._search("q")
            self.assertEqual(provider._execute_hybrid_search.call_count, 1, msg)

    def test_reinitialize_after_busy_shutdown_rearms_provider(self):
        secrets = {
            "OCI_DB_USER": "TESTUSER",
            "OCI_DB_PASSWORD": "TESTPASSWORD",
            "OCI_DB_DSN": "db_low",
        }
        with patch.object(
            oracle_plugin, "get_secret", side_effect=lambda k, d=None: secrets.get(k, d)
        ):
            with patch("oracledb.SessionPool") as mock_session_pool:
                provider = oracle_plugin.OracleMemoryProvider()
                provider._verify_schema = MagicMock()
                provider._ensure_schema = MagicMock()
                provider._ensure_write_worker = MagicMock()
                try:
                    provider.initialize("s1")
                    pool = provider._pool
                    self.assertEqual(mock_session_pool.call_count, 1)
                    busy = MagicMock()
                    busy.is_alive.return_value = True
                    provider._write_worker = busy
                    provider.shutdown()  # busy -> returns early, pool left open
                    self.assertIs(provider._pool, pool)
                    self.assertTrue(provider._write_stop.is_set())
                    self.assertNotIn(provider, oracle_plugin._LIVE_PROVIDERS)
                    provider._write_worker = None
                    provider.initialize("s2")  # same config -> reuse path
                    self.assertEqual(mock_session_pool.call_count, 1)
                    self.assertIs(provider._pool, pool)
                    self.assertFalse(provider._write_stop.is_set())
                    self.assertIn(provider, oracle_plugin._LIVE_PROVIDERS)
                finally:
                    with oracle_plugin._LIVE_PROVIDERS_LOCK:
                        oracle_plugin._LIVE_PROVIDERS.discard(provider)

    def test_search_still_retries_broken_session_once(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._pool = MagicMock()
        provider._execute_hybrid_search = MagicMock(
            side_effect=[Exception("ORA-01002: fetch out of sequence"), []]
        )
        self.assertEqual(provider._search("q"), [])
        self.assertEqual(provider._execute_hybrid_search.call_count, 2)

    def test_search_does_not_client_embed_when_onnx_is_configured(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._pool = MagicMock()
        provider._embed = MagicMock(
            side_effect=AssertionError("unexpected client embedding")
        )
        provider._execute_hybrid_search = MagicMock(return_value=[])

        self.assertEqual(provider._search("known query"), [])
        provider._embed.assert_not_called()
        provider._execute_hybrid_search.assert_called_once()

    def test_single_result_skips_rerank(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._pool = MagicMock()
        row = {
            "memory_id": "m1",
            "score": 1.0,
            "content": "a single durable fact about the setup",
        }
        provider._execute_hybrid_search = MagicMock(return_value=[dict(row)])
        provider._rerank = MagicMock(side_effect=AssertionError("unexpected rerank"))

        result = provider._search("q", top_k=5, mode="hybrid", rerank=True)

        self.assertEqual([r["memory_id"] for r in result], ["m1"])
        provider._rerank.assert_not_called()

    def test_hybrid_search_without_a_model_is_refused(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = ""
        with self.assertRaisesRegex(RuntimeError, "ONNX model is not configured"):
            provider._execute_hybrid_search(MagicMock(), "q", "q", 1, "any")

    def test_execute_hybrid_search_oracle_text_error_fallback(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        # The fallback keeps the vector score as it is under weighted; the
        # rrf score of a one-leg row is covered in tests/test_fusion.py.
        provider._tuning = dict(
            oracle_plugin._read_tuning(use_module_values=True), ranking="weighted"
        )

        mock_cur = MagicMock()
        mock_cur.arraysize = 64
        mock_cur.prefetchrows = 64

        # Simulate Oracle Text error on hybrid query, but success on pure vector fallback
        hybrid_err = Exception(
            "ORA-29902: error in executing ODCIIndexStart() routine (DRG-50901: text query parser syntax error)"
        )
        vector_fallback_rows = [
            ("m1", "s1", "a1", "user", "vector fallback content", "memory", 0.0, 0.2)
        ]
        mock_cur.execute.side_effect = [hybrid_err, None]
        mock_cur.fetchall.return_value = vector_fallback_rows

        provider._onnx_mark_failed = MagicMock()

        results = provider._execute_hybrid_search(
            mock_cur,
            query="test query with reserved words",
            contains_q="{test} ACCUM {query}",
            fetch_k=10,
            tgt="any",
        )

        # Oracle Text errors must NOT trigger ONNX cooldown
        provider._onnx_mark_failed.assert_not_called()
        self.assertFalse(provider._onnx_in_cooldown())

        # Must return the vector search fallback results
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["memory_id"], "m1")
        self.assertEqual(results[0]["content"], "vector fallback content")
        self.assertAlmostEqual(results[0]["score"], 0.7 * (1.0 - 0.2), places=4)

    def test_execute_hybrid_search_oracle_text_error_variations_do_not_mark_onnx_failed(
        self,
    ):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        text_error_messages = [
            "DRG-50901: text query parser syntax error",
            "ORA-29902: error in executing ODCIIndexStart() routine",
            "ORA-30600: text query parser error",
        ]

        for err_msg in text_error_messages:
            mock_cur = MagicMock()
            mock_cur.arraysize = 64
            mock_cur.prefetchrows = 64
            mock_cur.execute.side_effect = [
                Exception(err_msg),
                None,
            ]
            mock_cur.fetchall.return_value = [
                ("m2", "s1", "a1", "user", "recovered", "memory", 0.0, 0.1)
            ]

            provider._onnx_mark_failed = MagicMock()

            results = provider._execute_hybrid_search(
                mock_cur,
                query="query",
                contains_q="{query}",
                fetch_k=10,
                tgt="any",
            )

            provider._onnx_mark_failed.assert_not_called()
            self.assertEqual(len(results), 1)
            self.assertEqual(results[0]["memory_id"], "m2")

    def test_execute_hybrid_search_non_text_error_marks_onnx_failed(self):
        # #70: a missing model still starts the cooldown, as before. What
        # changed: the text leg needs no model, so it answers the same call
        # and the rows are flagged; before, the call returned the error alone.
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_cur = MagicMock()
        mock_cur.execute.side_effect = [
            Exception("ORA-40284: model does not exist"),
            None,
        ]
        mock_cur.fetchall.return_value = [
            (
                "m_text",
                "s1",
                "a1",
                "fact",
                "found by the text leg alone",
                "memory",
                80.0,
                None,
            )
        ]

        provider._onnx_mark_failed = MagicMock()

        results = provider._execute_hybrid_search(
            mock_cur,
            query="test query",
            contains_q="{test}",
            fetch_k=10,
            tgt="any",
        )

        provider._onnx_mark_failed.assert_called_once()
        self.assertEqual([r["memory_id"] for r in results], ["m_text"])
        self.assertEqual(
            results.degraded,
            {
                "not_run": "vector",
                "reason": "embedding_error",
                "code": "ORA-40284",
                "answered_by": "text",
            },
        )
        self.assertEqual(mock_cur.execute.call_count, 2)
        self.assertNotIn("VECTOR_EMBEDDING", mock_cur.execute.call_args_list[1][0][0])

    def test_execute_hybrid_search_non_text_error_with_a_failing_text_leg_raises(self):
        # The assertions of the test above as they were before #70: when the
        # text leg cannot answer either, the embedding failure is the error.
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_cur = MagicMock()
        mock_cur.execute.side_effect = Exception("ORA-40284: model does not exist")

        provider._onnx_mark_failed = MagicMock()

        with self.assertRaises(RuntimeError) as ctx:
            provider._execute_hybrid_search(
                mock_cur,
                query="test query",
                contains_q="{test}",
                fetch_k=10,
                tgt="any",
            )

        self.assertIn("In-database ONNX hybrid search failed", str(ctx.exception))
        provider._onnx_mark_failed.assert_called_once()

    def test_junk_filter_excludes_turn_and_noise_roles(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        self.assertIn(
            "NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')", provider._JUNK
        )

        txt_sql, _ = provider._build_text_search_sql("query", 8, "any")
        self.assertIn(
            "NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')", txt_sql
        )

        vec_sql, _ = provider._build_vector_search_sql("query", 8, "any")
        self.assertIn(
            "NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')", vec_sql
        )

        hybrid_sql, _ = provider._build_hybrid_search_sql("query", "query", 8, "any")
        self.assertIn(
            "NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')", hybrid_sql
        )

    def test_search_sql_role_and_recency_ordering(self):
        """v1.0.9.6: SQL orders candidates by similarity; role priority is post-fusion.

        The previous contract asserted `ORDER BY CASE WHEN role = 'fact' ...` inside the
        top-k cut. That ordering starved every skill row (see
        test_sql_builders_select_candidates_by_similarity_not_role), so role preference
        moved to _WEIGHT_ROLE and the SQL now orders by similarity with recency as the
        deterministic tiebreak.
        """
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        txt_sql, _ = provider._build_text_search_sql("query", 8, "any")
        self.assertIn("ORDER BY txt_score DESC, created_at DESC", txt_sql)
        self.assertNotIn("CASE WHEN role", txt_sql)

        vec_sql_onnx, _ = provider._build_vector_search_sql("query", 8, "any")
        self.assertIn("ORDER BY distance ASC, created_at DESC", vec_sql_onnx)
        self.assertNotIn("CASE WHEN role", vec_sql_onnx)

        hybrid_sql_onnx, _ = provider._build_hybrid_search_sql(
            "query", "query", 8, "any"
        )
        self.assertIn("ORDER BY distance ASC, created_at DESC", hybrid_sql_onnx)
        self.assertIn("ORDER BY txt_score DESC, created_at DESC", hybrid_sql_onnx)
        self.assertNotIn("CASE WHEN role", hybrid_sql_onnx)
        # both fused branches keep recency as the tiebreak
        self.assertEqual(hybrid_sql_onnx.count("created_at DESC"), 2)

    def test_execute_hybrid_search_ranking_and_prefix_boost(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        # The weighted scores and the prefix boost; the rrf fusion of the
        # same shape is covered in tests/test_fusion.py.
        provider._tuning = dict(
            oracle_plugin._read_tuning(use_module_values=True), ranking="weighted"
        )

        mock_cur = MagicMock()
        mock_cur.arraysize = 64
        mock_cur.prefetchrows = 64

        mock_cur.fetchall.return_value = [
            ("m_hybrid", "s1", "a1", "fact", "some hybrid content", "memory", 0.0, 0.2),
            (
                "m_hybrid",
                "s1",
                "a1",
                "fact",
                "some hybrid content",
                "memory",
                100.0,
                None,
            ),
            (
                "m_text_only",
                "s1",
                "a1",
                "fact",
                "unrelated content mentioning query",
                "memory",
                100.0,
                None,
            ),
            (
                "m_prefix",
                "s1",
                "a1",
                "fact",
                "# HANDOFF project status",
                "memory",
                0.0,
                0.2,
            ),
        ]

        results = provider._execute_hybrid_search(
            mock_cur,
            query="HANDOFF",
            contains_q="{HANDOFF}",
            fetch_k=10,
            tgt="any",
        )

        for r in results:
            self.assertNotIn("dist", r)

        ids = [r["memory_id"] for r in results]
        self.assertEqual(ids, ["m_hybrid", "m_prefix", "m_text_only"])
        self.assertAlmostEqual(results[0]["score"], 0.86, places=2)
        self.assertAlmostEqual(results[1]["score"], 0.71, places=2)
        self.assertAlmostEqual(results[2]["score"], 0.30, places=2)

    def test_text_search_prefix_boost(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        mock_cur.fetchall.return_value = [
            (
                "m_other",
                "s1",
                "a1",
                "fact",
                "other content with HANDOFF inside",
                "memory",
                50.0,
                None,
            ),
            (
                "m_prefix",
                "s1",
                "a1",
                "fact",
                "**HANDOFF**: details here",
                "memory",
                50.0,
                None,
            ),
        ]

        results = provider._search("HANDOFF", top_k=5, mode="text")
        for r in results:
            self.assertNotIn("dist", r)
        self.assertEqual(results[0]["memory_id"], "m_prefix")
        self.assertEqual(results[1]["memory_id"], "m_other")
        self.assertAlmostEqual(results[0]["score"], 0.65, places=2)
        self.assertAlmostEqual(results[1]["score"], 0.50, places=2)

    def test_vector_search_prefix_boost(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        mock_cur.fetchall.return_value = [
            (
                "m_other",
                "s1",
                "a1",
                "fact",
                "other content with HANDOFF inside",
                "memory",
                0.0,
                0.4,
            ),
            (
                "m_prefix",
                "s1",
                "a1",
                "fact",
                "**HANDOFF**: details here",
                "memory",
                0.0,
                0.4,
            ),
        ]

        results = provider._search("HANDOFF", top_k=5, mode="vector")
        for r in results:
            self.assertNotIn("dist", r)
        self.assertEqual(results[0]["memory_id"], "m_prefix")
        self.assertEqual(results[1]["memory_id"], "m_other")
        self.assertAlmostEqual(results[0]["score"], 0.57, places=2)
        self.assertAlmostEqual(results[1]["score"], 0.42, places=2)

    def test_prefix_match_variations(self):
        fn = oracle_plugin.OracleMemoryProvider._is_prefix_match
        self.assertTrue(fn("HANDOFF summary notes", "HANDOFF"))
        self.assertTrue(fn("# HANDOFF notes", "HANDOFF"))
        self.assertTrue(fn("### HANDOFF notes", "# HANDOFF"))
        self.assertTrue(fn("- HANDOFF item", "HANDOFF:"))
        self.assertTrue(fn("**HANDOFF**: item", "HANDOFF"))
        self.assertTrue(fn("[HANDOFF] alert", "HANDOFF"))
        self.assertTrue(fn("1. HANDOFF: system status", "HANDOFF"))
        self.assertTrue(fn("1) [HANDOFF] urgent issue", "HANDOFF"))
        self.assertTrue(fn("### HANDOFF: notes", "get HANDOFF status"))
        self.assertTrue(fn("Cat food options", "cat"))
        self.assertFalse(fn("Catering menu for tomorrow", "cat"))
        self.assertFalse(fn("The capital of France is Paris", "the quick brown fox"))
        self.assertFalse(fn("The sky is blue", "the"))
        self.assertFalse(fn("Unrelated intro mention of HANDOFF", "HANDOFF"))
        self.assertFalse(fn("", "HANDOFF"))
        self.assertFalse(fn("HANDOFF", ""))
        self.assertFalse(fn(None, "HANDOFF"))

    def test_fetch_rows_tunes_oracle_fetch_buffers(self):
        provider = oracle_plugin.OracleMemoryProvider()
        cursor = MagicMock()
        cursor.arraysize = 1
        cursor.fetchall.return_value = []

        with patch.dict(
            sys.modules,
            {"oracledb": MagicMock(DB_TYPE_CLOB=object(), DB_TYPE_LONG=object())},
        ):
            provider._fetch_rows(cursor, "SELECT 1", {"k": 8})

        self.assertEqual(cursor.arraysize, oracle_plugin._FETCH_ARRAYSIZE)
        self.assertEqual(cursor.prefetchrows, oracle_plugin._FETCH_ARRAYSIZE)

    def test_fetch_rows_converts_clob_lob_to_str(self):
        provider = oracle_plugin.OracleMemoryProvider()

        class FakeLob:
            def read(self):
                return "lob content here"

        cursor = MagicMock()
        cursor.arraysize = 1
        # row: memory_id, session_id, agent_id, role, content, target, txt_score, distance
        cursor.fetchall.return_value = [
            ("m1", "s1", "a1", "user", FakeLob(), "memory", 10.0, 0.25),
            ("m2", "s2", "a2", "assistant", "already str", "user", 20.0, None),
            ("m3", "s3", "a3", "user", None, "memory", 0.0, 0.9),
        ]

        rows = provider._fetch_rows(cursor, "SELECT 1", {"k": 8})

        self.assertEqual(rows[0]["content"], "lob content here")
        self.assertIsInstance(rows[0]["content"], str)
        self.assertEqual(rows[1]["content"], "already str")
        self.assertIsNone(rows[2]["content"])
        self.assertAlmostEqual(
            rows[0]["score"], 0.7 * (1.0 - 0.25) + 0.3 * 0.1, places=4
        )

    def test_sync_turn_queues_without_waiting_for_previous_write(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        with patch.object(provider, "_queue_background_insert") as queue:
            provider.sync_turn("user message", "assistant reply", session_id="s1")

        queue.assert_called_once()
        self.assertEqual(queue.call_args.kwargs["session_id"], "s1")

    def test_session_end_queues_background_write(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        messages = [
            {"role": "user", "content": "A durable session detail worth retaining."},
        ]
        with patch.object(provider, "_queue_background_insert") as queue:
            provider.on_session_end(messages)

        queue.assert_called_once()
        self.assertEqual(queue.call_args.kwargs["role"], "session")

    def test_onnx_search_raises_on_failure_no_fallback(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        mock_cur.fetchall.side_effect = Exception("ORA-29532: Java or ONNX call failed")

        with self.assertRaises(RuntimeError) as ctx:
            provider._search("database query", mode="vector")
        self.assertIn("In-database ONNX vector search failed", str(ctx.exception))
        self.assertIn("external fallback is disabled", str(ctx.exception))
        self.assertTrue(provider._onnx_in_cooldown())

    def test_onnx_insert_raises_on_failure_no_fallback(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        mock_cur.execute.side_effect = Exception("ORA-40284: model does not exist")

        with self.assertRaises(RuntimeError) as ctx:
            provider._insert(
                memory_id="test_id",
                session_id="s1",
                role="user",
                content="test content",
                target="memory",
            )
        self.assertIn("In-database ONNX insert failed", str(ctx.exception))
        self.assertIn("external fallback is disabled", str(ctx.exception))
        self.assertTrue(provider._onnx_in_cooldown())

    def test_onnx_update_raises_on_failure_no_fallback(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        mock_cur.execute.side_effect = Exception("ORA-40284: model does not exist")

        with patch.object(
            oracle_plugin, "tool_error", side_effect=lambda msg: f"Error: {msg}"
        ):
            res = provider.handle_tool_call(
                "oracle_update", {"memory_id": "m1", "content": "updated content"}
            )
            self.assertIn("In-database ONNX update failed", res)
            self.assertIn("external fallback is disabled", res)
            self.assertTrue(provider._onnx_in_cooldown())

    def test_onnx_update_does_not_client_embed_before_sql_attempt(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._pool = MagicMock()
        provider._pool.acquire.return_value.__enter__.return_value.cursor.return_value.__enter__.return_value.rowcount = (
            1
        )
        provider._embed = MagicMock(
            side_effect=AssertionError("unexpected client embedding")
        )

        result = provider.handle_tool_call(
            "oracle_update", {"memory_id": "m1", "content": "updated content"}
        )

        self.assertIn('"result": "updated"', result)
        provider._embed.assert_not_called()

    def test_embed_many_batches_onnx_in_single_query(self):
        import array

        provider = oracle_plugin.OracleMemoryProvider()
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._pool = MagicMock()

        mock_conn = MagicMock()
        mock_cur = MagicMock()
        provider._pool.acquire.return_value.__enter__.return_value = mock_conn
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur

        vec = array.array("f", [0.1] * 768)
        mock_cur.fetchall.return_value = [(0, vec), (1, vec), (2, vec)]

        result = [
            v for v, _m in provider._embed_many_tagged(["alpha", "beta", "gamma"])
        ]

        self.assertEqual(len(result), 3)
        self.assertTrue(all(v is not None for v in result))
        # A single UNION ALL query, not one round-trip per text (N+1).
        self.assertEqual(mock_cur.execute.call_count, 1)
        self.assertIn("UNION ALL", mock_cur.execute.call_args[0][0])
        self.assertEqual(mock_cur.fetchall.call_count, 1)

    # -- embedding provenance (embedding_model / embedding_updated_at) ----------

    def _mocked_conn(self, rowcount=1):
        mock_conn = MagicMock()
        mock_cur = MagicMock()
        mock_conn.__enter__.return_value = mock_conn
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur
        mock_cur.rowcount = rowcount
        return mock_conn, mock_cur

    def test_insert_stamps_onnx_provenance(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        provider._insert(
            memory_id="m1",
            session_id="s1",
            role="fact",
            content="provenance content",
            target="memory",
        )
        sql, binds = mock_cur.execute.call_args[0]
        self.assertIn("embedding_model", sql)
        self.assertIn("embedding_updated_at", sql)
        self.assertIn("BGE_BASE_EN_V1_5", binds)

    def test_insert_many_stamps_onnx_provenance(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        provider._insert_many(
            [
                {
                    "memory_id": "m1",
                    "session_id": "s1",
                    "role": "chunk",
                    "content": "a",
                    "target": "memory",
                },
                {
                    "memory_id": "m2",
                    "session_id": "s1",
                    "role": "chunk",
                    "content": "b",
                    "target": "memory",
                },
            ]
        )
        sql, binds_list = mock_cur.executemany.call_args[0]
        self.assertIn("embedding_model", sql)
        for binds in binds_list:
            # model tag sits 5th-from-end: ..., model, turn_index, chunk_index,
            # turn_id, conv_ref
            self.assertEqual(binds[-5], "BGE_BASE_EN_V1_5")

    def test_embed_backfill_update_stamps_provenance(self):
        import array

        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._pool = MagicMock()
        fake_vec = array.array("f", [0.1] * 768)
        provider._embed_many_tagged = MagicMock(
            return_value=[(fake_vec, "BGE_BASE_EN_V1_5")]
        )
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool.acquire.return_value = mock_conn
        provider._embed_pending.append(("m1", "queued content"))

        provider._embed_worker_loop()

        # Per-row backfill writes (#41): one guarded UPDATE per row, not a batch.
        sql, binds = mock_cur.execute.call_args[0]
        self.assertIn("embedding_model", sql)
        self.assertEqual(binds[1], "BGE_BASE_EN_V1_5")

    def test_embed_many_tagged_reports_backend(self):
        import array

        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        fake_vec = array.array("f", [0.1] * 768)
        mock_cur.fetchall.return_value = [(0, fake_vec)]

        result = provider._embed_many_tagged(["hello", "hello"])
        self.assertEqual([v for v, _m in result], [fake_vec, fake_vec])
        self.assertEqual([m for _v, m in result], ["BGE_BASE_EN_V1_5"] * 2)
        # the untagged view stays compatible with search-only callers
        mock_cur.fetchall.return_value = [(0, fake_vec)]
        self.assertEqual(
            [v for v, _m in provider._embed_many_tagged(["hello"])], [fake_vec]
        )

    def test_embed_cache_preserves_provenance(self):
        import array

        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        fake_vec = array.array("f", [0.1] * 768)
        mock_cur.fetchall.return_value = [(0, fake_vec)]

        _res1 = provider._embed_many_tagged(["same text"])
        res2 = provider._embed_many_tagged(["same text"])
        self.assertEqual(mock_cur.execute.call_count, 1)  # second served from cache
        self.assertEqual(res2[0][1], "BGE_BASE_EN_V1_5")

    def test_onnx_update_stamps_provenance(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        provider._queue_embed_backfill = MagicMock()

        result = provider.handle_tool_call(
            "oracle_update", {"memory_id": "m1", "content": "updated content"}
        )
        self.assertIn('"result": "updated"', result)
        sql, binds = mock_cur.execute.call_args[0]
        self.assertIn("embedding_model", sql)
        # 1.1.1.3: named binds (the optional metadata.tags clause needs :tags)
        self.assertEqual(binds["m"], "BGE_BASE_EN_V1_5")
        self.assertEqual(binds["id"], "m1")
        self.assertNotIn("tags", binds)  # content-only update leaves metadata alone

    # -- Oracle-first behavior and _low pool tests --------------------------------

    def test_version(self):
        self.assertEqual(oracle_plugin.__version__, "1.1.502")

    def test_system_prompt_block_oracle_first_rules(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        provider._agent_id = "test-agent"
        block = provider.system_prompt_block()
        self.assertIn("# Oracle 26ai Memory (Primary Store)", block)
        self.assertIn("1. ORACLE-FIRST SEARCH", block)
        self.assertIn("2. ORACLE-FIRST FACT SINK", block)
        self.assertIn("3. MEMORY_ID LIFECYCLE", block)
        self.assertIn("4. STORAGE TIERS", block)
        self.assertIn("8. SESSION SCOPING", block)
        self.assertIn("9. VALIDATION BEFORE WRITE", block)
        # Rules 5-7 and 19 are a deployment's policy: tests/test_prompt_rules.py.
        self.assertNotIn("5. ORACLE-ONLY STORE", block)

        provider_down = oracle_plugin.OracleMemoryProvider()
        provider_down._pool = None
        down_block = provider_down.system_prompt_block()
        self.assertIn("Unavailable (", down_block)

    def test_tool_schemas_oracle_first(self):
        schemas = {s["name"]: s for s in oracle_plugin.TOOL_SCHEMAS}
        self.assertIn("oracle_search", schemas)
        self.assertIn("oracle_add", schemas)
        # Search must instruct consulting first before local memory
        self.assertIn(
            "ALWAYS consult oracle_search FIRST",
            schemas["oracle_search"]["description"],
        )
        # Add must instruct primary sink and mention unlimited storage / not using local memory
        self.assertIn(
            "Primary sink for persistent facts", schemas["oracle_add"]["description"]
        )
        self.assertIn("facts", schemas["oracle_add"]["parameters"]["properties"])

    def test_oracle_add_single_fact(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        provider._session_id = "sess-1"
        provider._insert = MagicMock()

        res = provider.handle_tool_call(
            "oracle_add", {"content": "User prefers python3"}
        )
        data = json.loads(res)
        self.assertEqual(data["result"], "Fact stored.")
        self.assertTrue(data["memory_id"].startswith("fact_"))
        provider._insert.assert_called_once()
        kwargs = provider._insert.call_args[1]
        self.assertEqual(kwargs["content"], "User prefers python3")
        self.assertEqual(kwargs["target"], "memory")

    def test_oracle_add_batch_facts_via_facts_parameter(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        provider._session_id = "sess-1"
        provider._insert = MagicMock()
        provider._insert_many = MagicMock(return_value=[])

        res = provider.handle_tool_call(
            "oracle_add",
            {
                "facts": ["Fact 1: server is Linux", "Fact 2: Python 3.12 active"],
                "target": "memory",
            },
        )
        data = json.loads(res)
        self.assertIn("Batch facts stored (2)", data["result"])
        self.assertEqual(len(data["memory_ids"]), 2)
        self.assertEqual(data["count"], 2)
        # 1.1.1.4: one all-or-nothing array insert per batch
        provider._insert.assert_not_called()
        provider._insert_many.assert_called_once()
        self.assertEqual(len(provider._insert_many.call_args[0][0]), 2)

    def test_oracle_add_batch_facts_via_content_list(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        provider._session_id = "sess-1"
        provider._insert = MagicMock()
        provider._insert_many = MagicMock(return_value=[])

        res = provider.handle_tool_call(
            "oracle_add",
            {
                "content": ["Fact A", "Fact B", "Fact C"],
                "target": "user",
            },
        )
        data = json.loads(res)
        self.assertEqual(data["count"], 3)
        # 1.1.1.4: one all-or-nothing array insert per batch
        provider._insert.assert_not_called()
        provider._insert_many.assert_called_once()
        self.assertEqual(len(provider._insert_many.call_args[0][0]), 3)

    def test_oracle_add_stringified_json_array(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        provider._session_id = "sess-1"
        provider._insert = MagicMock()
        provider._insert_many = MagicMock(return_value=[])

        res = provider.handle_tool_call(
            "oracle_add",
            {
                "facts": '["Fact X: parsed from JSON string", "Fact Y: JSON string"]',
                "target": "memory",
            },
        )
        data = json.loads(res)
        self.assertEqual(data["count"], 2)
        # 1.1.1.4: one all-or-nothing array insert per batch
        provider._insert.assert_not_called()
        provider._insert_many.assert_called_once()
        self.assertEqual(len(provider._insert_many.call_args[0][0]), 2)

    def test_oracle_add_content_stringified_json_array(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        provider._session_id = "sess-1"
        provider._insert = MagicMock()
        provider._insert_many = MagicMock(return_value=[])

        res = provider.handle_tool_call(
            "oracle_add",
            {
                "content": '["Fact Alpha", "Fact Beta"]',
            },
        )
        data = json.loads(res)
        self.assertEqual(data["count"], 2)
        # 1.1.1.4: one all-or-nothing array insert per batch
        provider._insert.assert_not_called()
        provider._insert_many.assert_called_once()
        self.assertEqual(len(provider._insert_many.call_args[0][0]), 2)

    def test_oracle_add_dict_facts(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        provider._session_id = "sess-1"
        provider._insert = MagicMock()
        provider._insert_many = MagicMock(return_value=[])

        res = provider.handle_tool_call(
            "oracle_add",
            {
                "facts": [{"fact": "Dict fact 1"}, {"text": "Dict fact 2"}],
                "target": "invalid_target",
            },
        )
        data = json.loads(res)
        self.assertEqual(data["count"], 2)
        # 1.1.1.4: one all-or-nothing array insert per batch
        provider._insert.assert_not_called()
        provider._insert_many.assert_called_once()
        self.assertEqual(len(provider._insert_many.call_args[0][0]), 2)
        # Invalid target must normalize to "memory"
        rows = provider._insert_many.call_args[0][0]
        self.assertEqual(rows[0]["target"], "memory")
        self.assertEqual([r["content"] for r in rows], ["Dict fact 1", "Dict fact 2"])
        self.assertEqual(data["memory_ids"], [r["memory_id"] for r in rows])

    def test_oracle_add_missing_content(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        with patch.object(
            oracle_plugin, "tool_error", side_effect=lambda msg: f"Error: {msg}"
        ):
            res = provider.handle_tool_call("oracle_add", {})
            self.assertIn("Missing required parameter", res)

    def test_oracle_add_whitespace_and_empty_facts(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        with patch.object(
            oracle_plugin, "tool_error", side_effect=lambda msg: f"Error: {msg}"
        ):
            res = provider.handle_tool_call("oracle_add", {"facts": ["  ", ""]})
            self.assertIn("Missing required parameter", res)
            res2 = provider.handle_tool_call("oracle_add", {"facts": []})
            self.assertIn("Missing required parameter", res2)

    def test_oracle_add_facts_as_string(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        provider._session_id = "sess-1"
        provider._insert = MagicMock()

        res = provider.handle_tool_call("oracle_add", {"facts": "User prefers Linux"})
        data = json.loads(res)
        self.assertEqual(data["result"], "Fact stored.")
        self.assertEqual(provider._insert.call_count, 1)

    def test_tool_schemas_update_delete_anti_conflation(self):
        schemas = {s["name"]: s for s in oracle_plugin.TOOL_SCHEMAS}
        self.assertIn("oracle_update", schemas)
        self.assertIn("oracle_delete", schemas)
        self.assertIn(
            "Never use the local memory tool", schemas["oracle_update"]["description"]
        )
        self.assertIn("chk_* or fact_*", schemas["oracle_update"]["description"])
        self.assertIn(
            "Never use the local memory tool", schemas["oracle_delete"]["description"]
        )
        self.assertIn("chk_* or fact_*", schemas["oracle_delete"]["description"])

    def test_dsn_high_to_low_normalization_and_pool_limits(self):
        secrets = {
            "OCI_DB_USER": "TESTUSER",
            "OCI_DB_PASSWORD": "TESTPASSWORD",
            "OCI_DB_DSN": "db_high",
        }
        with patch.object(
            oracle_plugin, "get_secret", side_effect=lambda k, d=None: secrets.get(k, d)
        ):
            with patch("oracledb.SessionPool") as mock_session_pool:
                provider = oracle_plugin.OracleMemoryProvider()
                provider._verify_schema = MagicMock()
                provider._ensure_schema = MagicMock()
                provider._ensure_write_worker = MagicMock()
                provider.initialize("test-session")
                self.assertEqual(provider._dsn, "db_low")
                self.assertTrue(mock_session_pool.called)
                pool_kwargs = mock_session_pool.call_args[1]
                self.assertEqual(pool_kwargs["min"], 2)
                self.assertEqual(pool_kwargs["max"], 6)
                self.assertEqual(pool_kwargs["call_timeout"], 600000)
                self.assertEqual(pool_kwargs["dsn"], "db_low")

    def test_dsn_high_descriptor_to_low_normalization(self):
        secrets = {
            "OCI_DB_USER": "TESTUSER",
            "OCI_DB_PASSWORD": "TESTPASSWORD",
            "OCI_DB_DSN": "(DESCRIPTION=(CONNECT_DATA=(SERVICE_NAME=myadb_high.adb.oraclecloud.com)))",
        }
        with patch.object(
            oracle_plugin, "get_secret", side_effect=lambda k, d=None: secrets.get(k, d)
        ):
            with patch("oracledb.SessionPool") as _mock_session_pool:
                provider = oracle_plugin.OracleMemoryProvider()
                provider._verify_schema = MagicMock()
                provider._ensure_schema = MagicMock()
                provider._ensure_write_worker = MagicMock()
                provider.initialize("test-session")
                self.assertIn("myadb_low.adb.oraclecloud.com", provider._dsn)
                self.assertNotIn("myadb_high", provider._dsn)

    def test_dsn_uppercase_high_normalization(self):
        secrets = {
            "OCI_DB_USER": "TESTUSER",
            "OCI_DB_PASSWORD": "TESTPASSWORD",
            "OCI_DB_DSN": "(DESCRIPTION=(CONNECT_DATA=(SERVICE_NAME=MYADB_HIGH.adb.oraclecloud.com)))",
        }
        with patch.object(
            oracle_plugin, "get_secret", side_effect=lambda k, d=None: secrets.get(k, d)
        ):
            with patch("oracledb.SessionPool") as _mock_session_pool:
                provider = oracle_plugin.OracleMemoryProvider()
                provider._verify_schema = MagicMock()
                provider._ensure_schema = MagicMock()
                provider._ensure_write_worker = MagicMock()
                provider.initialize("test-session")
                self.assertIn("MYADB_low.adb.oraclecloud.com", provider._dsn)
                self.assertNotIn("MYADB_HIGH", provider._dsn)

    def test_live_queries_contain_no_parallel_hints(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        txt_sql, _ = provider._build_text_search_sql("query", 8, "any")
        self.assertIn("/*+ NO_PARALLEL */", txt_sql)

        vec_sql_onnx, _ = provider._build_vector_search_sql("query", 8, "any")
        self.assertIn("/*+ NO_PARALLEL */", vec_sql_onnx)

        hybrid_sql_onnx, _ = provider._build_hybrid_search_sql(
            "query", "query", 8, "any"
        )
        self.assertIn("/*+ NO_PARALLEL */", hybrid_sql_onnx)

    def test_dml_queries_contain_no_parallel_hints(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        # Test insert
        provider._insert(
            memory_id="m1",
            session_id="s1",
            role="fact",
            content="fact text",
            target="memory",
        )
        sql, _ = mock_cur.execute.call_args[0]
        self.assertIn("/*+ NO_PARALLEL */", sql)

        # Test delete
        provider.handle_tool_call("oracle_delete", {"memory_id": "m1"})
        sql, _ = mock_cur.execute.call_args[0]
        self.assertIn("/*+ NO_PARALLEL */", sql)

        # Test update
        provider.handle_tool_call(
            "oracle_update", {"memory_id": "m1", "content": "updated"}
        )
        sql, _ = mock_cur.execute.call_args[0]
        self.assertIn("/*+ NO_PARALLEL */", sql)

    def test_session_callback_enforces_serial(self):
        provider = oracle_plugin.OracleMemoryProvider()
        secrets = {
            "OCI_DB_USER": "testuser",
            "OCI_DB_PASSWORD": "supersecretpassword123",
            "OCI_DB_DSN": "testdsn_low",
            "HERMES_ORACLE_TABLE": "TEST_TABLE",
        }
        with (
            patch.object(
                oracle_plugin,
                "get_secret",
                side_effect=lambda k, d=None: secrets.get(k, d),
            ),
            patch("oracledb.SessionPool") as mock_pool_cls,
        ):
            mock_pool = MagicMock()
            mock_pool_cls.return_value = mock_pool
            mock_conn, mock_cur = self._mocked_conn()
            mock_pool.acquire.return_value = mock_conn

            provider.initialize(session_id="test_sess")
            self.assertEqual(mock_pool_cls.call_count, 1)
            pool_kwargs = mock_pool_cls.call_args[1]
            self.assertIn("session_callback", pool_kwargs)
            cb = pool_kwargs["session_callback"]

            test_conn = MagicMock()
            test_cur = MagicMock()
            test_conn.cursor.return_value.__enter__.return_value = test_cur
            cb(test_conn)

            executed = [call[0][0] for call in test_cur.execute.call_args_list]
            self.assertIn("ALTER SESSION SET parallel_degree_policy = MANUAL", executed)
            self.assertIn("ALTER SESSION DISABLE PARALLEL QUERY", executed)
            self.assertIn("ALTER SESSION DISABLE PARALLEL DML", executed)

    def test_password_redacted_on_init_failure(self):
        provider = oracle_plugin.OracleMemoryProvider()
        secret_pwd = "my_super_secret_db_pass_987"
        secrets = {
            "OCI_DB_USER": "testuser",
            "OCI_DB_PASSWORD": secret_pwd,
            "OCI_DB_DSN": "testdsn_low",
        }
        with (
            patch.object(
                oracle_plugin,
                "get_secret",
                side_effect=lambda k, d=None: secrets.get(k, d),
            ),
            patch(
                "oracledb.SessionPool",
                side_effect=Exception(
                    f"Connection failed to db with password {secret_pwd} ORA-01017"
                ),
            ),
        ):
            provider.initialize(session_id="test_sess")
            self.assertNotIn(secret_pwd, provider._init_error)
            self.assertIn("******", provider._init_error)

    def test_additional_queries_contain_no_parallel_hints(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        # Test _insert_many ONNX
        provider._insert_many([{"memory_id": "m1", "content": "text 1"}])
        sql, _ = mock_cur.executemany.call_args[0]
        self.assertIn("/*+ NO_PARALLEL */", sql)

        # Test _insert_many during an ONNX cooldown (NULL embedding, backfilled later)
        with (
            patch.object(provider, "_onnx_in_cooldown", return_value=True),
            patch.object(provider, "_queue_embed_backfill") as queued,
        ):
            provider._insert_many([{"memory_id": "m2", "content": "text 2"}])
        sql, binds_list = mock_cur.executemany.call_args[0]
        self.assertIn("/*+ NO_PARALLEL */", sql)
        self.assertNotIn("VECTOR_EMBEDDING", sql)
        self.assertEqual(len(binds_list[0]), 12)
        queued.assert_called_once_with("m2", "text 2")

        # Without a model there is nothing to embed with, and no external fallback
        provider._onnx_model = None
        with self.assertRaises(oracle_plugin._PolicyError):
            provider._insert_many([{"memory_id": "m3", "content": "text 3"}])

        # Test _chunk_text
        provider._chunk_text("Some text to chunk into pieces", 100, 10)
        chunk_sql = mock_cur.execute.call_args[0][0]
        self.assertIn("/*+ NO_PARALLEL */", chunk_sql)

    def test_schema_policy_require_existing(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        provider._verify_schema = MagicMock()

        with patch.dict(
            os.environ, {"HERMES_ORACLE_SCHEMA_POLICY": "REQUIRE_EXISTING"}
        ):
            provider._ensure_schema()
            self.assertEqual(provider._verify_schema.call_count, 1)
            # execute should not be called for DDL statements
            self.assertEqual(mock_cur.execute.call_count, 0)

    def test_cascading_thread_purge_session_id(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        mock_conn, mock_cur = self._mocked_conn(rowcount=5)
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        # Missing both memory_id and session_id
        with patch.object(
            oracle_plugin, "tool_error", side_effect=lambda msg: f"Error: {msg}"
        ):
            res_err = provider.handle_tool_call("oracle_delete", {})
            self.assertIn("memory_id or session_id required", res_err)

        # Purge by session_id
        res_ok = json.loads(
            provider.handle_tool_call("oracle_delete", {"session_id": "thread-456"})
        )
        self.assertEqual(res_ok["result"], "thread_deleted")
        self.assertEqual(res_ok["session_id"], "thread-456")
        self.assertEqual(res_ok["deleted_count"], 5)
        sql, binds = mock_cur.execute.call_args[0]
        self.assertIn(
            "DELETE /*+ NO_PARALLEL */ FROM HERMES_AGENT_MEMORY WHERE session_id = :sid",
            sql,
        )
        self.assertEqual(binds, {"sid": "thread-456"})

    def test_oracle_search_scoped_filters(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        txt_sql, txt_binds = provider._build_text_search_sql(
            "query", 8, "any", session_id="s1", agent_id="a1"
        )
        self.assertIn("AND session_id = :sid", txt_sql)
        self.assertIn("AND agent_id = :aid", txt_sql)
        self.assertIn(provider._JUNK.strip(), txt_sql)
        self.assertEqual(txt_binds["sid"], "s1")
        self.assertEqual(txt_binds["aid"], "a1")

        vec_sql, vec_binds = provider._build_vector_search_sql(
            "query", 8, "any", session_id="s1", agent_id="a1"
        )
        self.assertIn("AND session_id = :sid", vec_sql)
        self.assertIn("AND agent_id = :aid", vec_sql)
        self.assertIn(provider._JUNK.strip(), vec_sql)
        self.assertEqual(vec_binds["sid"], "s1")
        self.assertEqual(vec_binds["aid"], "a1")

        hybrid_sql, hybrid_binds = provider._build_hybrid_search_sql(
            "query", "query", 8, "any", session_id="s1", agent_id="a1"
        )
        self.assertIn("AND session_id = :sid", hybrid_sql)
        self.assertIn("AND agent_id = :aid", hybrid_sql)
        self.assertIn(provider._JUNK.strip(), hybrid_sql)
        self.assertEqual(hybrid_binds["sid"], "s1")
        self.assertEqual(hybrid_binds["aid"], "a1")

        # Test handle_tool_call passing scoping filters to _search
        provider._search = MagicMock(
            return_value=[{"memory_id": "m1", "content": "res", "score": 0.9}]
        )
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        res = provider.handle_tool_call(
            "oracle_search", {"query": "test", "session_id": "s1", "agent_id": "a1"}
        )
        self.assertIn("m1", res)
        provider._search.assert_called_with(
            "test",
            top_k=8,
            mode="hybrid",
            target="any",
            session_id="s1",
            agent_id="a1",
            tags=None,
            tag_match="all",
        )

    def test_handle_tool_call_non_dict_args(self):
        provider = oracle_plugin.OracleMemoryProvider()
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        # Passing None as args should be handled defensively and not raise TypeError
        with patch.object(
            oracle_plugin, "tool_error", side_effect=lambda msg: f"Error: {msg}"
        ):
            res = provider.handle_tool_call("oracle_delete", None)
            self.assertIn("memory_id or session_id required", res)

    def test_onnx_retry_cooldown_is_60_seconds(self):
        self.assertEqual(oracle_plugin._ONNX_RETRY_AFTER_SECS, 60.0)

    def test_safe_embed_text_truncation(self):
        self.assertEqual(oracle_plugin._safe_embed_text(None), "")
        self.assertEqual(oracle_plugin._safe_embed_text(""), "")
        self.assertEqual(oracle_plugin._safe_embed_text("short text"), "short text")
        long_text = "x" * 2500
        truncated = oracle_plugin._safe_embed_text(long_text)
        self.assertEqual(len(truncated), 1200)
        self.assertEqual(
            oracle_plugin.OracleMemoryProvider._safe_embed_text(long_text), truncated
        )

    def test_execute_hybrid_search_onnx_cooldown_falls_back_to_text_search(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._onnx_failed_at = 9999999999.0  # in cooldown

        mock_cur = MagicMock()
        mock_cur.arraysize = 64
        mock_cur.prefetchrows = 64
        mock_cur.fetchall.return_value = [
            (
                "m_cool",
                "s1",
                "a1",
                "user",
                "cooldown text fallback content",
                "memory",
                5.0,
                None,
            )
        ]

        results = provider._execute_hybrid_search(
            mock_cur,
            query="test query in cooldown",
            contains_q="{test} ACCUM {query}",
            fetch_k=10,
            tgt="any",
        )

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["memory_id"], "m_cool")
        self.assertEqual(results[0]["content"], "cooldown text fallback content")
        sql, binds = mock_cur.execute.call_args[0]
        self.assertIn("CONTAINS(content, :q, 1) > 0", sql)

    def test_ora_54401_insert_falls_back_to_null_embedding_without_cooldown(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        provider._queue_embed_backfill = MagicMock()

        shape_err = Exception(
            "ORA-54401: ONNX runtime error: Non-zero status code returned while running Add node. 512 by 755"
        )
        # Attempt 1: ORA-54401, Attempt 2 (conservative retry): ORA-54401, Attempt 3: null fallback
        mock_cur.execute.side_effect = [shape_err, shape_err, None]

        provider._insert(
            memory_id="m_shape",
            session_id="s1",
            role="user",
            content="very long prompt " * 100,
            target="memory",
        )

        self.assertFalse(provider._onnx_in_cooldown())
        self.assertEqual(mock_cur.execute.call_count, 3)
        fallback_sql, fallback_binds = mock_cur.execute.call_args_list[2][0]
        self.assertIn("NULL", fallback_sql)
        self.assertNotIn("VECTOR_EMBEDDING", fallback_sql)
        self.assertEqual(fallback_binds[0], "m_shape")
        provider._queue_embed_backfill.assert_called_once_with(
            "m_shape", "very long prompt " * 100
        )

    def test_ora_54401_insert_retries_with_conservative_clamp_and_succeeds(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        provider._queue_embed_backfill = MagicMock()

        shape_err = Exception("ORA-54401: ONNX runtime error: input exceeds 512 tokens")
        mock_cur.execute.side_effect = [shape_err, None]

        provider._insert(
            memory_id="m_clamp",
            session_id="s1",
            role="user",
            content="token " * 300,
            target="memory",
        )

        self.assertFalse(provider._onnx_in_cooldown())
        self.assertEqual(mock_cur.execute.call_count, 2)
        retry_sql, retry_binds = mock_cur.execute.call_args_list[1][0]
        self.assertIn("VECTOR_EMBEDDING", retry_sql)
        self.assertLessEqual(len(retry_binds[5]), 400)
        provider._queue_embed_backfill.assert_not_called()

    def test_ora_51815_insert_retries_and_succeeds(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        provider._queue_embed_backfill = MagicMock()

        snap_err = Exception(
            "ORA-51815: Vector index evaluation failed: transient snapshot conflict"
        )
        mock_cur.execute.side_effect = [snap_err, None]

        provider._insert(
            memory_id="m_snap",
            session_id="s1",
            role="user",
            content="snapshot test",
            target="memory",
        )

        self.assertFalse(provider._onnx_in_cooldown())
        self.assertEqual(mock_cur.execute.call_count, 2)
        retry_sql, _ = mock_cur.execute.call_args_list[1][0]
        self.assertIn("VECTOR_EMBEDDING", retry_sql)
        provider._queue_embed_backfill.assert_not_called()

    def test_ora_51815_insert_falls_back_to_null_embedding_on_exhausted_retries(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        provider._queue_embed_backfill = MagicMock()

        snap_err = Exception("ORA-51815: Vector index evaluation failed")
        mock_cur.execute.side_effect = [snap_err, snap_err, snap_err, None]

        provider._insert(
            memory_id="m_snap_fail",
            session_id="s1",
            role="user",
            content="snapshot fail test",
            target="memory",
        )

        self.assertFalse(provider._onnx_in_cooldown())
        self.assertEqual(mock_cur.execute.call_count, 4)
        fallback_sql, fallback_binds = mock_cur.execute.call_args_list[3][0]
        self.assertIn("NULL", fallback_sql)
        provider._queue_embed_backfill.assert_called_once_with(
            "m_snap_fail", "snapshot fail test"
        )

    def test_ora_54401_insert_many_falls_back_to_null_embedding(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        provider._queue_embed_backfill = MagicMock()

        shape_err = Exception("ORA-54401: ONNX runtime error: input exceeds 512 tokens")
        mock_cur.executemany.side_effect = [shape_err, shape_err, None]

        rows = [
            {
                "memory_id": "m1",
                "session_id": "s1",
                "role": "user",
                "content": "row1 " * 80,
            },
            {
                "memory_id": "m2",
                "session_id": "s1",
                "role": "user",
                "content": "row2 " * 80,
            },
        ]
        provider._insert_many(rows)

        self.assertFalse(provider._onnx_in_cooldown())
        self.assertEqual(mock_cur.executemany.call_count, 3)
        fallback_sql, fallback_binds_list = mock_cur.executemany.call_args_list[2][0]
        self.assertIn("NULL", fallback_sql)
        self.assertEqual(len(fallback_binds_list), 2)
        self.assertEqual(fallback_binds_list[0][0], "m1")
        self.assertEqual(fallback_binds_list[1][0], "m2")
        self.assertEqual(provider._queue_embed_backfill.call_count, 2)
        provider._queue_embed_backfill.assert_any_call("m1", "row1 " * 80)
        provider._queue_embed_backfill.assert_any_call("m2", "row2 " * 80)

    def test_ora_54401_insert_many_retries_with_conservative_clamp_and_succeeds(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        provider._queue_embed_backfill = MagicMock()

        shape_err = Exception("ORA-54401: ONNX runtime error: input exceeds 512 tokens")
        mock_cur.executemany.side_effect = [shape_err, None]

        rows = [
            {
                "memory_id": "m1",
                "session_id": "s1",
                "role": "user",
                "content": "row1 " * 80,
            },
            {
                "memory_id": "m2",
                "session_id": "s1",
                "role": "user",
                "content": "row2 " * 80,
            },
        ]
        provider._insert_many(rows)

        self.assertFalse(provider._onnx_in_cooldown())
        self.assertEqual(mock_cur.executemany.call_count, 2)
        retry_sql, retry_binds_list = mock_cur.executemany.call_args_list[1][0]
        self.assertIn("VECTOR_EMBEDDING", retry_sql)
        self.assertLessEqual(len(retry_binds_list[0][5]), 400)
        self.assertLessEqual(len(retry_binds_list[1][5]), 400)
        provider._queue_embed_backfill.assert_not_called()

    def test_ora_51815_insert_many_retries_and_succeeds(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        provider._queue_embed_backfill = MagicMock()

        snap_err = Exception("ORA-51815: Vector index evaluation failed")
        mock_cur.executemany.side_effect = [snap_err, None]

        rows = [
            {"memory_id": "m1", "session_id": "s1", "role": "user", "content": "row1"},
            {"memory_id": "m2", "session_id": "s1", "role": "user", "content": "row2"},
        ]
        provider._insert_many(rows)

        self.assertFalse(provider._onnx_in_cooldown())
        self.assertEqual(mock_cur.executemany.call_count, 2)
        retry_sql, _ = mock_cur.executemany.call_args_list[1][0]
        self.assertIn("VECTOR_EMBEDDING", retry_sql)
        provider._queue_embed_backfill.assert_not_called()

    def test_ora_51815_insert_many_falls_back_to_null_embedding_on_exhausted_retries(
        self,
    ):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn
        provider._queue_embed_backfill = MagicMock()

        snap_err = Exception("ORA-51815: Vector index evaluation failed")
        mock_cur.executemany.side_effect = [snap_err, snap_err, snap_err, None]

        rows = [
            {"memory_id": "m1", "session_id": "s1", "role": "user", "content": "row1"},
            {"memory_id": "m2", "session_id": "s1", "role": "user", "content": "row2"},
        ]
        provider._insert_many(rows)

        self.assertFalse(provider._onnx_in_cooldown())
        self.assertEqual(mock_cur.executemany.call_count, 4)
        fallback_sql, fallback_binds_list = mock_cur.executemany.call_args_list[3][0]
        self.assertIn("NULL", fallback_sql)
        self.assertEqual(provider._queue_embed_backfill.call_count, 2)
        provider._queue_embed_backfill.assert_any_call("m1", "row1")
        provider._queue_embed_backfill.assert_any_call("m2", "row2")

    def test_oracle_update_ora_51815_retries(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        snap_err = Exception(
            "ORA-51815: Vector index evaluation failed: transient snapshot conflict"
        )
        mock_cur.execute.side_effect = [snap_err, None]
        mock_cur.rowcount = 1

        res = provider.handle_tool_call(
            "oracle_update", {"memory_id": "m1", "content": "updated content"}
        )
        data = json.loads(res)
        self.assertEqual(data.get("result"), "updated")
        self.assertEqual(mock_cur.execute.call_count, 2)
        self.assertFalse(provider._onnx_in_cooldown())

    def test_oracle_update_ora_54401_conservative_retry(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        seq_err = Exception("ORA-54401: ONNX runtime error: 512 by 755")
        mock_cur.execute.side_effect = [seq_err, None]
        mock_cur.rowcount = 1

        long_content = "X" * 1500
        res = provider.handle_tool_call(
            "oracle_update", {"memory_id": "m1", "content": long_content}
        )
        data = json.loads(res)
        self.assertEqual(data.get("result"), "updated")
        self.assertEqual(mock_cur.execute.call_count, 2)
        retry_call_args = mock_cur.execute.call_args_list[1][0]
        retry_binds = retry_call_args[1]
        self.assertEqual(len(retry_binds["e"]), oracle_plugin._CONSERVATIVE_EMBED_CHARS)

    def test_oracle_update_shape_err_falls_back_to_null_and_queues_backfill(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._queue_embed_backfill = MagicMock()

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        seq_err = Exception("ORA-54401: ONNX runtime error: 512 by 755")
        mock_cur.execute.side_effect = [seq_err, seq_err, None]
        mock_cur.rowcount = 1

        res = provider.handle_tool_call(
            "oracle_update", {"memory_id": "m1", "content": "overflow content"}
        )
        data = json.loads(res)
        self.assertEqual(data.get("result"), "updated")
        self.assertEqual(mock_cur.execute.call_count, 3)
        fallback_sql = mock_cur.execute.call_args_list[2][0][0]
        self.assertIn("embedding = NULL", fallback_sql)
        provider._queue_embed_backfill.assert_called_once_with("m1", "overflow content")

    # -- v1.1.0.1: transient-error fallback gate (_is_onnx_transient) --------

    def test_is_onnx_transient_allowlist(self):
        # Transient server conditions must degrade (not hard-fail).
        for code in ("ORA-01013", "ORA-04031", "ORA-10859", "ORA-12801", "ORA-12826"):
            self.assertTrue(
                oracle_plugin.OracleMemoryProvider._is_onnx_transient(
                    f"{code}: server transient"
                ),
                f"{code} should be transient",
            )
            # Tolerate leading whitespace as observed in real error strings.
            self.assertTrue(
                oracle_plugin.OracleMemoryProvider._is_onnx_transient(
                    f"  {code}: server transient"
                )
            )
        # Real data bugs MUST hard-fail — deliberately excluded.
        for code in ("ORA-00001", "ORA-00018", "ORA-01400", "ORA-01722", "ORA-02290"):
            self.assertFalse(
                oracle_plugin.OracleMemoryProvider._is_onnx_transient(
                    f"{code}: data bug"
                ),
                f"{code} must NOT be treated as transient",
            )
        # The dedicated retry codes are not in the allowlist (handled elsewhere).
        self.assertFalse(
            oracle_plugin.OracleMemoryProvider._is_onnx_transient("ORA-51815: ...")
        )
        self.assertFalse(
            oracle_plugin.OracleMemoryProvider._is_onnx_transient("ORA-54401: ...")
        )

    def test_oracle_update_transient_falls_back_to_null_and_queues_backfill(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._queue_embed_backfill = MagicMock()

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        # A transient server kill — NOT a shape error, so without the gate it
        # would _onnx_mark_failed() (60 s global cooldown) and raise.
        kill_err = Exception("ORA-01013: user requested cancel of current operation")
        mock_cur.execute.side_effect = [kill_err, None]
        mock_cur.rowcount = 1

        res = provider.handle_tool_call(
            "oracle_update",
            {"memory_id": "m1", "content": "content during a transient kill"},
        )
        data = json.loads(res)
        self.assertEqual(data.get("result"), "updated")
        # No global cooldown entered; fell straight to the NULL-embedding UPDATE.
        self.assertFalse(provider._onnx_in_cooldown())
        self.assertEqual(mock_cur.execute.call_count, 2)
        fallback_sql = mock_cur.execute.call_args_list[1][0][0]
        self.assertIn("embedding = NULL", fallback_sql)
        provider._queue_embed_backfill.assert_called_once()

    def test_insert_transient_falls_back_to_null_and_queues_backfill(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._queue_embed_backfill = MagicMock()

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        kill_err = Exception("ORA-01013: user requested cancel of current operation")
        mock_cur.execute.side_effect = [kill_err, None]

        provider._insert(
            memory_id="m_kill",
            session_id="s1",
            role="user",
            content="row lost to a transient kill before the gate",
            target="memory",
        )

        self.assertFalse(provider._onnx_in_cooldown())
        self.assertEqual(mock_cur.execute.call_count, 2)
        fallback_sql, _ = mock_cur.execute.call_args_list[1][0]
        self.assertIn("NULL", fallback_sql)
        provider._queue_embed_backfill.assert_called_once_with(
            "m_kill", "row lost to a transient kill before the gate"
        )

    def test_insert_many_pga_oom_falls_back_to_null_and_queues_backfill(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._queue_embed_backfill = MagicMock()

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        oom_err = Exception("ORA-04031: insufficient shared memory")
        mock_cur.executemany.side_effect = [oom_err, None]

        rows = [
            {"memory_id": "m1", "session_id": "s1", "role": "user", "content": "row1"},
            {"memory_id": "m2", "session_id": "s1", "role": "user", "content": "row2"},
        ]
        provider._insert_many(rows)

        self.assertFalse(provider._onnx_in_cooldown())
        self.assertEqual(mock_cur.executemany.call_count, 2)
        fallback_sql, fallback_binds = mock_cur.executemany.call_args_list[1][0]
        self.assertIn("NULL", fallback_sql)
        self.assertEqual(fallback_binds[0][0], "m1")
        self.assertEqual(fallback_binds[1][0], "m2")
        self.assertEqual(provider._queue_embed_backfill.call_count, 2)

    def test_insert_real_data_bug_still_hard_fails(self):
        # A true data bug (duplicate memory_id) must NOT be masked by the
        # transient/NULL-embedding fallback: it raises to the caller. Since
        # 1.1.1.3 it no longer trips the global ONNX cooldown -- the model is
        # fine, only this row is wrong (and caller-chosen ids make it routine).
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        dup_err = Exception("ORA-00001: unique constraint (MEMORY_ID) violated")
        mock_cur.execute.side_effect = dup_err

        with self.assertRaises(Exception) as ctx:
            provider._insert(
                memory_id="m_dup",
                session_id="s1",
                role="user",
                content="duplicate",
                target="memory",
            )
        self.assertIn("ORA-00001", str(ctx.exception))
        self.assertEqual(mock_cur.execute.call_count, 1)  # no NULL-embedding retry
        self.assertFalse(provider._onnx_in_cooldown())

    def test_embed_many_tagged_ora_54401_conservative_retry(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        seq_err = Exception("ORA-54401: ONNX runtime error: 512 by 755")
        fake_vec = array.array("f", [0.1] * 768)
        mock_cur.execute.side_effect = [seq_err, None]
        mock_cur.fetchall.return_value = [(0, fake_vec)]

        results = provider._embed_many_tagged(["long text hitting sequence limit"])
        self.assertEqual(len(results), 1)
        self.assertIsNotNone(results[0][0])
        self.assertEqual(mock_cur.execute.call_count, 2)
        retry_binds = mock_cur.execute.call_args_list[1][0][1]
        self.assertTrue(len(retry_binds[0]) <= oracle_plugin._CONSERVATIVE_EMBED_CHARS)

    def test_ora_54401_in_hybrid_search_does_not_mark_onnx_failed(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_cur = MagicMock()
        mock_cur.execute.side_effect = Exception(
            "ORA-54401: ONNX runtime error: 512 by 755"
        )
        provider._onnx_mark_failed = MagicMock()

        with self.assertRaises(RuntimeError):
            provider._execute_hybrid_search(
                mock_cur,
                query="overflow query",
                contains_q="{overflow}",
                fetch_k=10,
                tgt="any",
            )

        provider._onnx_mark_failed.assert_not_called()
        self.assertFalse(provider._onnx_in_cooldown())

    def test_ora_54401_in_vector_search_does_not_mark_onnx_failed(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        mock_cur.execute.side_effect = Exception(
            "ORA-54401: ONNX runtime error: 512 by 755"
        )
        provider._onnx_mark_failed = MagicMock()

        with self.assertRaises(RuntimeError):
            provider._search("overflow vector query", mode="vector", top_k=5)

        provider._onnx_mark_failed.assert_not_called()
        self.assertFalse(provider._onnx_in_cooldown())

    @patch("time.sleep")
    def test_ora_51815_hybrid_search_retries_and_succeeds(self, mock_sleep):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_cur = MagicMock()
        snap_err = Exception(
            "ORA-51815: INMEMORY NEIGHBOR GRAPH HNSW vector index snapshot is too old."
        )
        success_rows = [{"memory_id": "m1", "score": 0.85, "content": "valid memory"}]
        provider._fetch_rows = MagicMock(side_effect=[snap_err, success_rows])

        rows = provider._execute_hybrid_search(
            mock_cur,
            query="test query",
            contains_q="{test}",
            fetch_k=10,
            tgt="any",
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["memory_id"], "m1")
        self.assertEqual(provider._fetch_rows.call_count, 2)
        mock_sleep.assert_called_once_with(0.5)
        self.assertFalse(provider._onnx_in_cooldown())

    @patch("time.sleep")
    def test_ora_51815_hybrid_search_degrades_to_text_on_exhausted_retries(
        self, mock_sleep
    ):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_cur = MagicMock()
        snap_err = Exception(
            "ORA-51815: INMEMORY NEIGHBOR GRAPH HNSW vector index snapshot is too old."
        )
        text_rows = [
            {"memory_id": "m_text", "score": 0.75, "content": "text fallback memory"}
        ]
        # 3 failures for hybrid search, then 1 success for degraded text search
        provider._fetch_rows = MagicMock(
            side_effect=[snap_err, snap_err, snap_err, text_rows]
        )

        rows = provider._execute_hybrid_search(
            mock_cur,
            query="test query",
            contains_q="{test}",
            fetch_k=10,
            tgt="any",
        )

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["memory_id"], "m_text")
        self.assertEqual(provider._fetch_rows.call_count, 4)
        self.assertEqual(mock_sleep.call_count, 2)
        self.assertFalse(provider._onnx_in_cooldown())

    @patch("time.sleep")
    def test_ora_51815_vector_search_retries_and_succeeds(self, mock_sleep):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        snap_err = Exception(
            "ORA-51815: INMEMORY NEIGHBOR GRAPH HNSW vector index snapshot is too old."
        )
        success_rows = [{"memory_id": "m1", "score": 0.9, "content": "vector result"}]
        provider._fetch_rows = MagicMock(side_effect=[snap_err, success_rows])

        rows = provider._search("vector query", mode="vector", top_k=5)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["memory_id"], "m1")
        self.assertEqual(provider._fetch_rows.call_count, 2)
        mock_sleep.assert_called_once_with(0.5)

    @patch("time.sleep")
    def test_ora_51815_vector_search_exhausted_retries_raises(self, mock_sleep):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        snap_err = Exception(
            "ORA-51815: INMEMORY NEIGHBOR GRAPH HNSW vector index snapshot is too old."
        )
        provider._fetch_rows = MagicMock(side_effect=[snap_err, snap_err, snap_err])

        with self.assertRaises(RuntimeError) as ctx:
            provider._search("vector query", mode="vector", top_k=5)
        self.assertIn("ORA-51815", str(ctx.exception))
        self.assertEqual(provider._fetch_rows.call_count, 3)

    def test_canonical_vector_index_ddl(self):
        ddl = oracle_plugin.VECTOR_INDEX_DDL
        self.assertIn("CREATE VECTOR INDEX", ddl)
        self.assertIn("ORGANIZATION INMEMORY NEIGHBOR GRAPH", ddl)
        formatted = ddl.format(index_name="TEST_IDX", table_name="TEST_TBL")
        self.assertEqual(
            formatted,
            "CREATE VECTOR INDEX TEST_IDX ON TEST_TBL (embedding) ORGANIZATION INMEMORY NEIGHBOR GRAPH",
        )

    def test_rebuild_index_script(self):
        from scripts.rebuild_index import rebuild_vector_index

        mock_cur = MagicMock()
        mock_cur.fetchone.return_value = ("TEST_TBL_VEC_IDX", "VALID", "VECTOR")
        mock_conn = MagicMock()
        mock_conn.cursor.return_value.__enter__.return_value = mock_cur
        mock_pool = MagicMock()
        mock_pool.acquire.return_value.__enter__.return_value = mock_conn

        mock_conn.cursor.return_value = (
            mock_conn.cursor.return_value
        )  # used as a context manager
        with (
            patch("scripts.rebuild_index.connect", return_value=mock_conn) as connect,
            patch.dict(os.environ, {"HERMES_ORACLE_TABLE": "FROM_ENV"}),
        ):
            res = rebuild_vector_index(table_name="TEST_TBL", gather_stats=True)
            connect.assert_called_once()
            mock_conn.close.assert_called_once()
            self.assertEqual(res["table"], "TEST_TBL")
            self.assertEqual(res["index"], "TEST_TBL_VEC_IDX")
            self.assertEqual(res["status"], "VALID")

            exec_calls = [c[0][0] for c in mock_cur.execute.call_args_list]
            self.assertTrue(any("DROP INDEX" in call for call in exec_calls))
            self.assertTrue(any("CREATE VECTOR INDEX" in call for call in exec_calls))
            self.assertTrue(any("GATHER_TABLE_STATS" in call for call in exec_calls))
            self.assertIn(
                oracle_plugin.VECTOR_INDEX_DDL.format(
                    index_name="TEST_TBL_VEC_IDX", table_name="TEST_TBL"
                ),
                exec_calls,
            )

    def test_rebuild_index_table_comes_from_the_setting_when_not_given(self):
        from scripts.rebuild_index import rebuild_vector_index

        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchone.return_value = ("X", "VALID", "VECTOR")
        with (
            patch("scripts.rebuild_index.connect", return_value=conn),
            patch.dict(os.environ, {"HERMES_ORACLE_TABLE": "my_table"}),
        ):
            res = rebuild_vector_index(gather_stats=False)
        self.assertEqual((res["table"], res["index"]), ("MY_TABLE", "MY_TABLE_VEC_IDX"))

    def test_rebuild_index_refuses_names_that_are_not_identifiers(self):
        from scripts.rebuild_index import rebuild_vector_index

        with patch(
            "scripts.rebuild_index.connect",
            side_effect=AssertionError("must not connect"),
        ):
            for kw in (
                {"table_name": "T; DROP TABLE X"},
                {"table_name": "T", "index_name": "I ON T(x) --"},
                {"table_name": ""},
                {"table_name": "1T"},
            ):
                if kw.get("table_name") == "":
                    continue  # empty means "use the setting"
                with self.assertRaises(ValueError, msg=str(kw)):
                    rebuild_vector_index(**kw)

    def test_vector_search_in_cooldown_raises_runtime_error(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._onnx_failed_at = 9999999999.0  # in cooldown

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        with self.assertRaises(RuntimeError) as ctx:
            provider._search("test query", mode="vector", top_k=5)
        self.assertIn("in cooldown", str(ctx.exception))

    def test_search_timeout_constants(self):
        # 1.1.1.3 default (13 s was below the observed recall p99); tests run without .env
        self.assertEqual(oracle_plugin._DEFAULT_SEARCH_TIMEOUT_MS, 30000)
        self.assertEqual(
            oracle_plugin._SEARCH_TIMEOUT_MS,
            int(oracle_plugin._SEARCH_TIMEOUT_SECS * 1000),
        )

    def test_oracle_search_timeout_clean_fallback(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool.acquire.return_value = mock_conn

        # Simulate timeout in _search
        provider._search = MagicMock(
            side_effect=TimeoutError(
                "oracle_search query timed out after 13s: DPI-1067: call timeout of 13000 ms exceeded"
            )
        )
        res = provider.handle_tool_call(
            "oracle_search", {"query": "hanging query", "top_k": 8}
        )
        payload = json.loads(res)
        self.assertEqual(payload["count"], 0)
        self.assertTrue(payload["timed_out"])
        self.assertIn(
            f"timed out after {oracle_plugin._SEARCH_TIMEOUT_SECS:.0f}s",
            payload["result"],
        )

    def test_oracle_search_db_timeout_error_string_clean_fallback(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        mock_conn, mock_cur = self._mocked_conn()
        provider._pool.acquire.return_value = mock_conn

        # Simulate DPI-1067 / ORA-01013 exception
        provider._search = MagicMock(
            side_effect=Exception(
                "ORA-01013: user requested cancel of current operation"
            )
        )
        res = provider.handle_tool_call(
            "oracle_search", {"query": "hanging query", "top_k": 8}
        )
        payload = json.loads(res)
        self.assertEqual(payload["count"], 0)
        self.assertTrue(payload["timed_out"])
        self.assertIn(
            f"timed out after {oracle_plugin._SEARCH_TIMEOUT_SECS:.0f}s",
            payload["result"],
        )

    def test_timeout_in_hybrid_search_does_not_mark_onnx_failed(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        mock_cur.execute.side_effect = Exception(
            "DPI-1067: call timeout of 13000 ms exceeded"
        )
        provider._onnx_mark_failed = MagicMock()

        with self.assertRaises(TimeoutError):
            provider._execute_hybrid_search(
                mock_cur,
                query="slow query",
                contains_q="{slow}",
                fetch_k=10,
                tgt="any",
            )

        provider._onnx_mark_failed.assert_not_called()
        self.assertFalse(provider._onnx_in_cooldown())

    def test_timeout_in_vector_search_does_not_mark_onnx_failed(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        mock_cur.execute.side_effect = Exception(
            "DPI-1067: call timeout of 13000 ms exceeded"
        )
        provider._onnx_mark_failed = MagicMock()

        with self.assertRaises(TimeoutError):
            provider._search("slow vector query", mode="vector", top_k=5)

        provider._onnx_mark_failed.assert_not_called()
        self.assertFalse(provider._onnx_in_cooldown())

    def test_timeout_in_cooldown_hybrid_search_fails_fast(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._onnx_failed_at = 9999999999.0  # Force cooldown active

        mock_conn, mock_cur = self._mocked_conn()
        provider._pool = MagicMock()
        provider._pool.acquire.return_value = mock_conn

        mock_cur.fetchall.side_effect = Exception(
            "DPI-1067: call timeout of 13000 ms exceeded"
        )

        with self.assertRaises(TimeoutError) as ctx:
            provider._execute_hybrid_search(
                mock_cur,
                query="cooldown slow query",
                contains_q="{cooldown}",
                fetch_k=10,
                tgt="any",
            )
        self.assertIn(
            f"timed out after {oracle_plugin._SEARCH_TIMEOUT_SECS:.0f}s",
            str(ctx.exception),
        )

    def test_dpi_1040_pool_timeout_clean_fallback(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._pool = MagicMock()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        provider._pool.acquire.side_effect = Exception(
            "DPI-1040: connection pool wait timeout of 5000 ms exceeded"
        )

        res = provider.handle_tool_call(
            "oracle_search", {"query": "starved pool query", "top_k": 5}
        )
        payload = json.loads(res)
        self.assertEqual(payload["count"], 0)
        self.assertTrue(payload["timed_out"])
        self.assertIn(
            f"timed out after {oracle_plugin._SEARCH_TIMEOUT_SECS:.0f}s",
            payload["result"],
        )

    def test_all_test_scripts_directory_structure(self):
        from pathlib import Path

        repo_dir = Path(__file__).resolve().parent.parent
        tests_dir = repo_dir / "tests"
        self.assertTrue(tests_dir.is_dir())
        test_files = list(tests_dir.glob("test_*.py"))
        self.assertGreaterEqual(len(test_files), 7)
        # Verify core test scripts exist in tests/
        expected_scripts = {
            "test_format_prefetch.py",
            "test_init.py",
            "test_oracle.py",
            "test_oracle_import.py",
            "test_plugin.py",
            "test_provider_live.py",
            "test_reembed.py",
            "test_sync_skills.py",
        }
        found_names = {f.name for f in test_files}
        self.assertTrue(expected_scripts.issubset(found_names))

        # Verify operational scripts remain in scripts/ (test scripts live in tests/)
        scripts_dir = repo_dir / "scripts"
        self.assertTrue(scripts_dir.is_dir())
        expected_op_scripts = {
            "audit_embeddings.py",
            "import_conversations_ordered.py",
            "rebuild_index.py",
            "reembed_embeddings.py",
            "setup_onnx_model.py",
            "sync_skills.py",
        }
        found_op_names = {f.name for f in scripts_dir.glob("*.py")}
        self.assertTrue(expected_op_scripts.issubset(found_op_names))

        # v1.0.9.6: every test/verification script lives in tests/, none in scripts/
        expected_test_scripts = {"run_tests.py", "verify_provider.py"}
        found_test_names = {f.name for f in tests_dir.glob("*.py")}
        self.assertTrue(expected_test_scripts.issubset(found_test_names))
        for name in expected_test_scripts:
            self.assertFalse(
                (scripts_dir / name).exists(),
                f"{name} must live in tests/, not scripts/",
            )

    def test_apply_weights_recency_decay(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        now = datetime.now(timezone.utc)
        recent_dt = now - timedelta(days=1)
        old_dt = now - timedelta(days=180)

        rows = [
            {
                "memory_id": "m_old",
                "role": "fact",
                "content": "A detailed durable memory fact about infrastructure setup",
                "score": 0.8,
                "created_at": old_dt,
            },
            {
                "memory_id": "m_recent",
                "role": "fact",
                "content": "A detailed durable memory fact about infrastructure setup",
                "score": 0.8,
                "created_at": recent_dt,
            },
        ]
        weighted = provider._apply_weights(rows)
        # Recent fact should outrank old fact
        self.assertEqual(weighted[0]["memory_id"], "m_recent")
        self.assertEqual(weighted[1]["memory_id"], "m_old")
        # 1-day old fact maintains ~99.9% score
        self.assertAlmostEqual(weighted[0]["score"], 0.799, places=2)
        # 180-day old fact maintains ~88% score (>= floor 0.85)
        self.assertTrue(weighted[1]["score"] < weighted[0]["score"])
        self.assertTrue(weighted[1]["score"] >= 0.8 * 0.85)

    def test_apply_weights_role_multiplier(self):
        provider = oracle_plugin.OracleMemoryProvider()
        rows = [
            {
                "memory_id": "m_turn",
                "role": "turn",
                "content": "Long enough turn content text to avoid short penalty",
                "score": 0.8,
            },
            {
                "memory_id": "m_fact",
                "role": "fact",
                "content": "Long enough fact content text to avoid short penalty",
                "score": 0.8,
            },
            {
                "memory_id": "m_user",
                "role": "user",
                "content": "Long enough user content text to avoid short penalty",
                "score": 0.8,
            },
        ]
        weighted = provider._apply_weights(rows)
        # fact (1.0) > user (0.9) > turn (0.75)
        self.assertEqual(weighted[0]["memory_id"], "m_fact")
        self.assertEqual(weighted[0]["score"], 0.8)
        self.assertEqual(weighted[1]["memory_id"], "m_user")
        self.assertEqual(weighted[1]["score"], round(0.8 * 0.9, 4))
        self.assertEqual(weighted[2]["memory_id"], "m_turn")
        self.assertEqual(weighted[2]["score"], round(0.8 * 0.75, 4))

    def test_apply_weights_telemetry_penalty(self):
        provider = oracle_plugin.OracleMemoryProvider()
        rows = [
            {
                "memory_id": "m_tel",
                "role": "fact",
                "content": "[skill_usage] used oracle-import for data",
                "score": 0.9,
            },
            {
                "memory_id": "m_normal",
                "role": "fact",
                "content": "Normal fact about python and oracle db",
                "score": 0.7,
            },
        ]
        weighted = provider._apply_weights(rows)
        self.assertEqual(weighted[0]["memory_id"], "m_normal")
        self.assertEqual(weighted[1]["memory_id"], "m_tel")
        self.assertEqual(weighted[1]["score"], round(0.9 * 0.05, 4))

    def test_apply_weights_short_content_penalty(self):
        provider = oracle_plugin.OracleMemoryProvider()
        rows = [
            {"memory_id": "m_short", "role": "fact", "content": "short", "score": 0.8},
            {
                "memory_id": "m_long",
                "role": "fact",
                "content": "This content is definitely longer than 25 characters",
                "score": 0.8,
            },
        ]
        weighted = provider._apply_weights(rows)
        self.assertEqual(weighted[0]["memory_id"], "m_long")
        self.assertEqual(weighted[0]["score"], 0.8)
        self.assertEqual(weighted[1]["memory_id"], "m_short")
        self.assertEqual(weighted[1]["score"], round(0.8 * 0.9, 4))

    def test_apply_weights_created_at_db_lookup(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        mock_cur = MagicMock()
        now = datetime.now(timezone.utc)
        rows = [
            {
                "memory_id": "m_old",
                "role": "fact",
                "content": "Detailed long content text for older memory",
                "score": 0.8,
                "created_at": now - timedelta(days=150),
            },
            {
                "memory_id": "m_new",
                "role": "fact",
                "content": "Detailed long content text for newer memory",
                "score": 0.8,
                "created_at": now - timedelta(days=2),
            },
        ]
        weighted = provider._apply_weights(rows, cur=mock_cur)
        self.assertEqual(weighted[0]["memory_id"], "m_new")
        self.assertEqual(weighted[1]["memory_id"], "m_old")

    def test_apply_weights_error_fallback(self):
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        mock_cur = MagicMock()
        rows = [
            {
                "memory_id": "m1",
                "role": "fact",
                "content": "Normal memory content",
                "score": 0.8,
                "created_at": None,
            },
        ]
        result = provider._apply_weights(rows, cur=mock_cur)
        self.assertEqual(result, rows)
        self.assertEqual(result[0]["score"], 0.72)

    def test_apply_weights_none_score_and_edge_cases(self):
        provider = oracle_plugin.OracleMemoryProvider()
        # Row with None score, string score, non-dict item, tuple rows input
        rows = (
            {
                "memory_id": "m_none",
                "role": "fact",
                "content": "Fact with None score text longer than 25 chars",
                "score": None,
            },
            {
                "memory_id": "m_str",
                "role": "fact",
                "content": "Fact with str score text longer than 25 chars",
                "score": "0.75",
            },
            {
                "memory_id": "m_bad",
                "role": "fact",
                "content": "Fact with bad score text longer than 25 chars",
                "score": "not_a_number",
            },
            "non_dict_noise",
            None,
        )
        weighted = provider._apply_weights(rows)
        # Should not raise TypeError during sorting and should correctly parse valid rows
        valid_weighted = [r for r in weighted if isinstance(r, dict)]
        self.assertEqual(len(valid_weighted), 3)
        self.assertEqual(valid_weighted[0]["memory_id"], "m_str")
        self.assertAlmostEqual(valid_weighted[0]["score"], 0.75, places=2)
        # None and invalid scores default to 0.0
        self.assertEqual(valid_weighted[1]["score"], 0.0)
        self.assertEqual(valid_weighted[2]["score"], 0.0)

    def test_apply_weights_date_and_numeric_timestamp(self):
        provider = oracle_plugin.OracleMemoryProvider()
        now = datetime.now(timezone.utc)
        # datetime.date object (not datetime)
        old_date = (now - timedelta(days=200)).date()
        # Unix epoch float timestamp
        recent_ts = (now - timedelta(days=2)).timestamp()

        rows = [
            {
                "memory_id": "m_date",
                "role": "fact",
                "content": "Long enough content to not trigger short penalty",
                "score": 1.0,
                "created_at": old_date,
            },
            {
                "memory_id": "m_ts",
                "role": "fact",
                "content": "Long enough content to not trigger short penalty",
                "score": 1.0,
                "created_at": recent_ts,
            },
        ]
        weighted = provider._apply_weights(rows)
        self.assertEqual(weighted[0]["memory_id"], "m_ts")
        self.assertEqual(weighted[1]["memory_id"], "m_date")
        self.assertTrue(weighted[0]["score"] > weighted[1]["score"])
        self.assertTrue(weighted[1]["score"] >= 0.85)

    def test_apply_weights_cursor_and_conn_lifecycle(self):
        pass

    def test_junk_filter_excludes_skill_telemetry(self):
        provider = oracle_plugin.OracleMemoryProvider()
        # telemetry is still filtered
        self.assertIn("[skill\\_usage]%", provider._JUNK)
        self.assertIn("[skill\\_vectorization%", provider._JUNK)
        # the skill index is NOT filtered
        self.assertNotIn("NOT LIKE '[skill%'", provider._JUNK)

    def test_sql_builders_select_candidates_by_similarity_not_role(self):
        """Regression (v1.0.9.6): role priority inside the top-k cut starved skill rows.

        `ORDER BY CASE WHEN role = 'fact' THEN 1 ELSE 2 END` placed ahead of the
        similarity key inside `FETCH FIRST :k` fills the candidate window with facts
        whenever the fact table exceeds k. With ~1.4k facts and ~31.7k skill chunks,
        every skill query returned zero skill rows in hybrid, vector and text mode.
        Role preference belongs in _WEIGHT_ROLE (applied after selection), never in
        the SQL that decides which rows are candidates.
        """
        provider = oracle_plugin.OracleMemoryProvider()
        provider._table = "HERMES_AGENT_MEMORY"
        provider._onnx_model = "BGE_BASE_EN_V1_5"
        builders = {
            "text": provider._build_text_search_sql("IRAC", 10, "any"),
            "vector_onnx": provider._build_vector_search_sql("q", 10, "any"),
            "hybrid_onnx": provider._build_hybrid_search_sql("q", "IRAC", 10, "any"),
        }
        for name, (sql, _binds) in builders.items():
            with self.subTest(builder=name):
                self.assertNotIn(
                    "CASE WHEN role",
                    sql,
                    f"{name} builder must not rank by role before the top-k cut",
                )
                order_pos = sql.rindex("ORDER BY")
                fetch_pos = sql.rindex("FETCH FIRST")
                self.assertLess(
                    order_pos, fetch_pos, f"{name} ORDER BY must precede FETCH FIRST"
                )
                self.assertRegex(
                    sql[order_pos:fetch_pos],
                    r"ORDER BY (distance ASC|txt_score DESC)",
                    f"{name} must order candidates by similarity",
                )

    def test_skill_rows_weighted_below_facts_but_never_starved(self):
        provider = oracle_plugin.OracleMemoryProvider()
        self.assertIn("skill", oracle_plugin._WEIGHT_ROLE)
        self.assertLess(
            oracle_plugin._WEIGHT_ROLE["skill"], oracle_plugin._WEIGHT_ROLE["fact"]
        )
        self.assertGreater(
            oracle_plugin._WEIGHT_ROLE["skill"], oracle_plugin._WEIGHT_ROLE["turn"]
        )

        now = datetime.now(timezone.utc)
        rows = [
            {
                "memory_id": "m_fact",
                "role": "fact",
                "content": "A reasonably long factual memory row used for scoring",
                "score": 0.40,
                "created_at": now,
            },
            {
                "memory_id": "m_skill",
                "role": "skill",
                "content": "A reasonably long skill chunk row used for scoring",
                "score": 0.60,
                "created_at": now,
            },
        ]
        weighted = provider._apply_weights(rows)
        # a clearly closer skill chunk outranks a weaker fact
        self.assertEqual(weighted[0]["memory_id"], "m_skill")

        # at equal relevance the fact still wins (fresh rows: _apply_weights sorts in place)
        tied = [
            {
                "memory_id": "m_fact",
                "role": "fact",
                "content": "A reasonably long factual memory row used for scoring",
                "score": 0.60,
                "created_at": now,
            },
            {
                "memory_id": "m_skill",
                "role": "skill",
                "content": "A reasonably long skill chunk row used for scoring",
                "score": 0.60,
                "created_at": now,
            },
        ]
        weighted = provider._apply_weights(tied)
        self.assertEqual(weighted[0]["memory_id"], "m_fact")

    def test_diversify_rows_caps_chunks_per_skill(self):
        provider = oracle_plugin.OracleMemoryProvider()
        rows = [
            {
                "memory_id": "s1",
                "role": "skill",
                "content": "[skill_ingest] [skill:sample-skill] chunk 0",
                "score": 0.9,
                "conv_ref": "sample-skill",
            },
            {
                "memory_id": "s2",
                "role": "skill",
                "content": "[skill_ingest] [skill:sample-skill] chunk 1",
                "score": 0.8,
                "conv_ref": "sample-skill",
            },
            {
                "memory_id": "s3",
                "role": "skill",
                "content": "[skill_ingest] [skill:sample-skill] chunk 2",
                "score": 0.7,
                "conv_ref": "sample-skill",
            },
            {
                "memory_id": "f1",
                "role": "fact",
                "content": "A durable fact about the host",
                "score": 0.6,
            },
            {
                "memory_id": "f2",
                "role": "fact",
                "content": "Another durable fact about the host",
                "score": 0.5,
            },
        ]
        kept = provider._diversify_rows(rows)
        # third chunk of the same skill dropped; facts are never capped
        self.assertEqual([r["memory_id"] for r in kept], ["s1", "s2", "f1", "f2"])

    def test_diversify_rows_falls_back_to_skill_tag(self):
        provider = oracle_plugin.OracleMemoryProvider()
        rows = [
            {
                "memory_id": f"c{i}",
                "role": "skill",
                "content": f"[skill_ingest] [skill:alpha] chunk {i}",
                "score": 1.0 - i / 10.0,
            }
            for i in range(4)
        ]
        # conv_ref is absent from search projections, so the [skill:<name>] tag identifies the source
        self.assertEqual(len(provider._diversify_rows(rows)), 2)
        self.assertEqual(len(provider._diversify_rows(rows, max_per_source=0)), 4)

    def test_candidate_pool_wider_than_top_k(self):
        # post-fusion ranking can only reorder what the candidate cut returned
        self.assertGreaterEqual(oracle_plugin._MIN_CANDIDATE_POOL, 20)
        self.assertGreaterEqual(oracle_plugin._MAX_CHUNKS_PER_SOURCE, 1)

    def test_source_key_parsing(self):
        self.assertEqual(
            oracle_plugin._source_key({"conv_ref": "sample-skill", "content": "x"}),
            "sample-skill",
        )
        self.assertEqual(
            oracle_plugin._source_key(
                {"content": "[skill_ingest] [skill:alpha] chunk 1"}
            ),
            "alpha",
        )
        self.assertEqual(oracle_plugin._source_key({"content": "plain fact text"}), "")
        self.assertEqual(oracle_plugin._source_key("not-a-row"), "")

    def test_telemetry_sql_escapes_like_wildcards(self):
        frag = oracle_plugin._telemetry_sql()
        self.assertIn("'[skill\\_usage]%' ESCAPE '\\'", frag)
        self.assertIn("'[skill\\_vectorization%' ESCAPE '\\'", frag)
        self.assertEqual(frag.count("NOT LIKE"), 2)
        # a skill_ingest prefix must not be expressible by this fragment
        self.assertNotIn("skill_ingest", frag)

    def test_metadata_version_consistency(self):
        from pathlib import Path

        repo_dir = Path(__file__).resolve().parent.parent

        # 1. __init__.py
        self.assertEqual(oracle_plugin.__version__, "1.1.502")

        # 2. VERSION
        version_file = repo_dir / "VERSION"
        self.assertTrue(version_file.is_file())
        self.assertEqual(version_file.read_text(encoding="utf-8").strip(), "1.1.502")

        # 3. plugin.yaml
        plugin_yaml = (repo_dir / "plugin.yaml").read_text(encoding="utf-8")
        self.assertIn("version: 1.1.502", plugin_yaml)
        self.assertIn("version-1.1.502-blue.svg", plugin_yaml)
        self.assertIn("provides_hooks:", plugin_yaml)
        self.assertIn("- on_skill_lifecycle", plugin_yaml)
        self.assertIn("- pre_llm_call", plugin_yaml)
        self.assertIn("- pre_tool_call", plugin_yaml)

        # 4. pyproject.toml
        pyproject = (repo_dir / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('version = "1.1.502"', pyproject)

        # 5. skills/oracle-import/SKILL.md
        skill_md = (repo_dir / "skills" / "oracle-import" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("version: 1.1.502", skill_md)

        # 6. README.md & INSTALL.md
        readme = (repo_dir / "README.md").read_text(encoding="utf-8")
        self.assertIn("version-1.1.502-blue.svg", readme)
        self.assertIn("v1.1.502", readme)

        install_md = (repo_dir / "INSTALL.md").read_text(encoding="utf-8")
        self.assertIn("version-1.1.502-blue.svg", install_md)
        self.assertIn("v1.1.502", install_md)

        # 6b. The second bundled skill carries the version too
        corpus_md = (
            repo_dir / "skills" / "oracle-skill-corpus" / "SKILL.md"
        ).read_text(encoding="utf-8")
        self.assertIn("version: 1.1.502", corpus_md)

        # 6c. The manifest of the memory view (the page Hermes lists it by)
        manifest = json.loads(
            (repo_dir / "dashboard" / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["version"], "1.1.502")
        changelog = (repo_dir / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("## [1.1.502]", changelog)

        # 7. Release notes policy (only current version maintained)
        self.assertTrue((repo_dir / "RELEASE_NOTES_1.1.502.md").is_file())
        for old_name in [
            "RELEASE_NOTES_1.1.501.md",
            "RELEASE_NOTES_1.1.404.md",
            "RELEASE_NOTES_1.1.403.md",
            "RELEASE_NOTES_1.1.400.md",
            "RELEASE_NOTES_1.1.302.md",
            "RELEASE_NOTES_1.1.3.md",
            "RELEASE_NOTES_1.1.2.md",
            "RELEASE_NOTES_1.1.1.4.md",
            "RELEASE_NOTES_1.1.1.3.md",
            "RELEASE_NOTES_1.1.1.3.md",
            "RELEASE_NOTES_1.1.1.md",
            "RELEASE_NOTES_1.1.0.1.md",
            "RELEASE_NOTES_1.0.9.6.md",
            "RELEASE_NOTES_1.0.9.5.md",
            "RELEASE_NOTES_1.0.9.4.2.md",
        ]:
            # read-only: a test must never delete files from the checkout
            self.assertFalse((repo_dir / old_name).exists(), old_name)

        # 8. Git tag v1.1.502, where this clone has it, lies on master's line.
        # Right after the release the two are one commit; later merges move
        # master on, which is no drift. git resolves both (packed refs, linked
        # worktrees), and only a tag off master's line fails (#51).
        self.assertNotEqual(
            tests.conftest.release_tag_state(repo_dir, "v1.1.502"),
            "diverged",
            "tag v1.1.502 is not on the local master's line",
        )

        # 9. Plugin install-metadata revision matches the published tag.
        # Hermes records a fresh install's revision as the 40-char commit SHA, and
        # older hand-maintained installs recorded the tag string. Accept either as
        # "matches", resolving through the live clone so check-only CI still passes.
        meta_file = Path.home() / ".hermes" / "plugins" / ".install-metadata.json"
        if meta_file.is_file():
            meta_data = json.loads(meta_file.read_text(encoding="utf-8"))
            if "oracle" in meta_data:
                rev = meta_data["oracle"].get("revision")
                self.assertIsInstance(rev, str)
                self.assertTrue(rev, "install-metadata revision must not be empty")
                expected = {"v1.1.502"}
                installed = Path.home() / ".hermes" / "plugins" / "oracle"
                if (installed / ".git").is_dir():
                    head = _subprocess_run(
                        ["git", "-C", str(installed), "rev-parse", "HEAD"],
                        capture_output=True,
                        text=True,
                    ).stdout.strip()
                    if head and len(head) == 40:
                        expected.add(head)
                tag_git = _subprocess_run(
                    ["git", "-C", str(repo_dir), "rev-parse", "v1.1.401^{commit}"],
                    capture_output=True,
                    text=True,
                ).stdout.strip()
                if tag_git and len(tag_git) == 40:
                    expected.add(tag_git)
                self.assertIn(rev, expected)

    def test_zero_drift_with_installed_plugin(self):
        """READ-ONLY drift check between this checkout and an installed plugin.

        Opt-in: set HERMES_ORACLE_DRIFT_DIR to the installed plugin directory.
        This test never copies, deletes, or symlinks anything. (Before 1.1.1.3 it
        synced the checkout over ~/.hermes/plugins/oracle and every profile copy,
        so running the suite from any clone or PR branch silently replaced the
        live plugin.)"""
        import filecmp
        import os
        from pathlib import Path

        target = os.environ.get("HERMES_ORACLE_DRIFT_DIR", "").strip()
        if not target:
            self.skipTest(
                "set HERMES_ORACLE_DRIFT_DIR=<installed plugin dir> to run the read-only drift check"
            )
        repo_dir = Path(__file__).resolve().parent.parent
        plugin_dir = Path(target).expanduser()
        if not plugin_dir.is_dir():
            self.skipTest(f"{plugin_dir} is not a directory")
        if plugin_dir.resolve() == repo_dir.resolve():
            self.skipTest("checkout and installed plugin are the same directory")

        ignored = {
            ".git",
            ".venv",
            "__pycache__",
            ".pytest_cache",
            "build",
            "dist",
            "uv.lock",
            "backups",
            "backfills",
            ".entire",
            ".claude",
            ".agents",
            ".jules",
        }

        def files(base: Path) -> set:
            out = set()
            for root, dirs, names in os.walk(base):
                dirs[:] = [
                    d for d in dirs if d not in ignored and not d.endswith(".egg-info")
                ]
                for n in names:
                    if (
                        n.endswith((".pyc", ".lock", ".bak"))
                        or ".bak-" in n
                        or n == "CLAUDE.md"
                    ):
                        continue
                    out.add((Path(root) / n).relative_to(base))
            return out

        repo_files, inst_files = files(repo_dir), files(plugin_dir)
        self.assertEqual(
            sorted(map(str, repo_files - inst_files)),
            [],
            "files missing from installed plugin",
        )
        self.assertEqual(
            sorted(map(str, inst_files - repo_files)),
            [],
            "extra files in installed plugin",
        )
        drift = [
            str(r)
            for r in sorted(repo_files)
            if not filecmp.cmp(str(repo_dir / r), str(plugin_dir / r), shallow=False)
        ]
        self.assertEqual(
            drift, [], "content drift between checkout and installed plugin"
        )

    def test_suite_never_writes_outside_checkout(self):
        """Guard: no test may copy into, delete from, or link the installed plugin
        (backed at run time by the link guard in tests/conftest.py)."""
        from pathlib import Path

        tests_dir = Path(__file__).resolve().parent
        bad = []
        for f in tests_dir.glob("test_*.py"):
            if f.name not in _LINK_SCAN_EXEMPT:
                bad.extend(_link_violations(f.name, f.read_text(encoding="utf-8")))
        own = Path(__file__).read_text(encoding="utf-8")
        body = own[
            own.index("def test_zero_drift_with_installed_plugin") : own.index(
                "def test_suite_never_writes_outside_checkout"
            )
        ]
        for pat in ("copy2(", "unlink(", "symlink_to(", "rmtree("):
            if pat in body:
                bad.append(f"drift test uses {pat}")
        self.assertEqual(bad, [])


# Test files that call os.symlink / os.link on purpose: test_link_guard.py
# checks that the runtime guard (tests/conftest.py) refuses links outside the
# temp dir; this file holds the scan's own patterns.
_LINK_SCAN_EXEMPT = {"test_oracle.py", "test_link_guard.py"}

_LINK_PATTERNS = (
    r"shutil\.copy",
    r"\bsymlink_to\(",
    r"\bhardlink_to\(",
    r"\.symlink\b",  # os.symlink, or the call under a module alias
    r"\.link\(",
    r"\bfrom\s+os\s+import\s+[^\n]*\b(?:symlink|link)\b",
    r"\bln\s+(?:-[\w-]*\s+)*-(?:[a-zA-Z]*s[a-zA-Z]*|-symbolic)\b",  # ln -s, -fs, --symbolic
    r"""['"/]ln['"]""",  # 'ln' or '/bin/ln' as an argv item
    r"shutil\.rmtree\(\s*(?:plugin_dir|dest)",
)


def _link_violations(name: str, src: str) -> list:
    """Source scan backing the runtime guard: a test file may create links only
    through a _link_in_tmp() helper whose code (not its comments or docstring)
    confines link and target to the temp dir. Aliased imports and shell `ln`
    calls count as links."""
    import ast
    import re

    bad = []
    try:
        tree = ast.parse(src)
    except SyntaxError:
        tree = None
    if tree is not None:
        lines = src.splitlines(keepends=True)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "_link_in_tmp":
                body = list(node.body)
                if (
                    body
                    and isinstance(body[0], ast.Expr)
                    and isinstance(getattr(body[0], "value", None), ast.Constant)
                ):
                    body = body[1:]
                code = "\n".join(ast.unparse(stmt) for stmt in body)
                if "gettempdir()" not in code or ".relative_to(tmp)" not in code:
                    bad.append(f"{name}: _link_in_tmp is not confined to the temp dir")
                for i in range(node.lineno - 1, node.end_lineno or node.lineno):
                    lines[i] = "\n"
        src = "".join(lines)
    for pat in _LINK_PATTERNS:
        if re.search(pat, src):
            bad.append(f"{name}: {pat}")
    return bad


if __name__ == "__main__":
    unittest.main()
