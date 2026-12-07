"""Live database checks, opt-in.

They run against the database named by OCI_DB_USER, OCI_DB_PASSWORD and
OCI_DB_DSN, and only when HERMES_ORACLE_LIVE_TESTS=1 is set. Credentials in the
environment, or an env file on disk, are not enough: a plain `pytest` run never
connects to a database. Every test deletes the rows it writes.

    HERMES_ORACLE_LIVE_TESTS=1 python -m pytest -q tests/test_provider_live.py
"""

import json
import os
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import tests.verify_provider as verify_provider  # noqa: E402

_SKIP = (
    "set HERMES_ORACLE_LIVE_TESTS=1 (with OCI_DB_USER, OCI_DB_PASSWORD and OCI_DB_DSN) "
    "to run against a database"
)


def _env_secret(key, default=None):
    return os.environ.get(key, default)


class TestProviderLive(unittest.TestCase):
    def setUp(self):
        if os.environ.get("HERMES_ORACLE_LIVE_TESTS") != "1":
            self.skipTest(_SKIP)

    def test_verify_provider_live(self):
        self.assertEqual(verify_provider.main([]), 0, "tests/verify_provider.py reported a failure")

    def test_imported_assistant_message_is_found_by_search(self):
        """#20: an imported archive is stored under a role that search returns."""
        from scripts import import_conversations_ordered as importer

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-import-{marker}"
        answer = f"The harbor relay certificate {marker} expired on the first of March."
        archive = [{
            "name": f"Relay outage {marker}",
            "summary": "Why the relay dropped connections",
            "chat_messages": [
                {"sender": "human", "text": "Why did the relay drop?", "created_at": "2026-01-02T10:00:00Z"},
                {"sender": "assistant", "text": answer, "created_at": "2026-01-02T10:00:05Z"},
            ],
        }]
        plugin = importer.common.load_plugin()
        with patch.object(plugin, "get_secret", _env_secret), tempfile.TemporaryDirectory() as td:
            path = Path(td) / "conversations.json"
            path.write_text(json.dumps(archive), encoding="utf-8")
            provider = plugin.OracleMemoryProvider()
            try:
                self.assertEqual(importer.main([str(path), "--session-id", session_id]), 0)
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                found = json.loads(provider.handle_tool_call(
                    "oracle_search", {"query": answer, "mode": "vector", "top_k": 8, "session_id": session_id}))
                rows = found.get("results") or []
                hit = [r for r in rows if marker in (r.get("content") or "") and "expired" in (r.get("content") or "")]
                self.assertTrue(hit, found)
                self.assertEqual(hit[0]["role"], "chunk")
                self.assertEqual(hit[0]["target"], "memory")
                self.assertEqual(len(rows), 3, found)  # summary, question, answer
            finally:
                if provider._pool is None:
                    provider.initialize(session_id)
                if provider._pool is not None:
                    with provider._pool.acquire() as conn, conn.cursor() as cur:
                        cur.execute(f"DELETE FROM {provider._table} WHERE session_id = :sid", {"sid": session_id})  # nosec B608
                        conn.commit()
                        cur.execute(f"SELECT COUNT(*) FROM {provider._table} WHERE session_id = :sid", {"sid": session_id})  # nosec B608
                        left = cur.fetchone()[0]
                    provider.shutdown()
                    self.assertEqual(left, 0)

    def test_capture_rows_are_stored_without_an_embedding(self):
        """#28: the turn, session and skill-use rows are written with a NULL
        embedding; oracle_get reads them, no search returns them, and the
        embedding scripts tell them from a row that lost its embedding."""
        from scripts import _common as common
        from scripts import audit_embeddings

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-capture-{marker}"
        turn = f"What is the state of the harbor relay {marker}?"
        fact = f"The harbor relay {marker} was restarted on the first of March."
        settings = dict(os.environ, HERMES_ORACLE_CAPTURE="all")
        plugin = common.load_plugin()
        with patch.object(plugin, "get_secret", lambda key, default=None: settings.get(key, default)):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                table = provider._table

                provider.sync_turn(turn, f"The relay {marker} answers on both ports.")
                provider.on_session_end([{"role": "user", "content": f"Notes about the harbor relay {marker} and its ports."}])
                provider.on_skill_lifecycle(action="used", skill_name=f"relay-{marker}", session_id=session_id)

                def tool(name, **args):
                    raw = provider.handle_tool_call(name, args)
                    try:
                        return json.loads(raw)
                    except ValueError:
                        self.fail(f"{name}: {raw}")

                added = tool("oracle_add", content=fact)
                self.assertTrue(added.get("memory_id"), added)

                deadline = time.monotonic() + 60
                while provider._write_queue.unfinished_tasks and time.monotonic() < deadline:
                    time.sleep(0.2)
                self.assertEqual(provider._write_queue.unfinished_tasks, 0, "background writes did not finish")
                self.assertEqual(provider.health().get("write_failures"), 0)

                by_design = common.unembedded_by_design_sql()
                left_for_nulls_mode = (
                    "(m.embedding IS NULL OR m.embedding_model IS NULL) AND m.content IS NOT NULL "
                    f"AND NOT {common.unembedded_by_design_sql('m')}"
                )
                with provider._pool.acquire() as conn, conn.cursor() as cur:
                    cur.execute(
                        f"SELECT memory_id, CASE WHEN embedding IS NULL THEN 0 ELSE 1 END, embedding_model "  # nosec B608
                        f"FROM {table} WHERE session_id = :sid",
                        {"sid": session_id},
                    )
                    stored = {str(mid).split("_")[0]: (has_vec, model) for mid, has_vec, model in cur.fetchall()}
                    counts = {}
                    for name, cond in (
                        ("by design", by_design),
                        ("the rest", f"NOT {by_design}"),
                        ("for --mode nulls", left_for_nulls_mode),
                    ):
                        cur.execute(f"SELECT COUNT(*) FROM {table} m WHERE m.session_id = :sid AND {cond}", {"sid": session_id})  # nosec B608
                        counts[name] = cur.fetchone()[0]
                    models, unembedded = audit_embeddings.model_distribution(cur, table)
                    unstamped = audit_embeddings.recent_unstamped(cur, table)
                # One row per kind; only the fact stored with a tool call is embedded.
                self.assertEqual(stored, {
                    "turn": (0, None), "sess": (0, None), "skill": (0, None), "fact": (1, provider._onnx_model),
                })
                self.assertEqual(counts, {"by design": 3, "the rest": 1, "for --mode nulls": 0})
                # The audit's two statements run, and count these rows apart.
                self.assertGreaterEqual(unembedded, 3)
                self.assertGreaterEqual(dict(models).get(provider._onnx_model, 0), 1)
                self.assertNotIn(audit_embeddings._BY_DESIGN, dict(models))
                self.assertIsInstance(unstamped, int)

                got = tool("oracle_get", session_id=session_id)
                self.assertEqual(sorted(str(r.get("memory_id")).split("_")[0] for r in got.get("results") or []),
                                 ["fact", "sess", "skill", "turn"], got)
                for query in (turn, fact):
                    for mode in ("vector", "hybrid", "text"):
                        found = tool("oracle_search", query=query, mode=mode, top_k=8, session_id=session_id)
                        self.assertNotIn("error", found, mode)
                        ids = [str(r.get("memory_id")) for r in found.get("results") or []]
                        self.assertFalse([i for i in ids if i != added["memory_id"]], (mode, found))
                        if query == fact and mode != "text":  # the text index syncs in the background
                            self.assertIn(added["memory_id"], ids, (mode, found))
            finally:
                if provider._pool is not None:
                    with provider._pool.acquire() as conn, conn.cursor() as cur:
                        cur.execute(f"DELETE FROM {provider._table} WHERE session_id = :sid", {"sid": session_id})  # nosec B608
                        conn.commit()
                        cur.execute(f"SELECT COUNT(*) FROM {provider._table} WHERE session_id = :sid", {"sid": session_id})  # nosec B608
                        left = cur.fetchone()[0]
                    provider.shutdown()
                    self.assertEqual(left, 0)


if __name__ == "__main__":
    unittest.main()
