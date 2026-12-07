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

    def _session_rows(self, provider, session_id, delete=False):
        with provider._pool.acquire() as conn, conn.cursor() as cur:
            if delete:
                cur.execute(f"DELETE FROM {provider._table} WHERE session_id = :sid", {"sid": session_id})  # nosec B608
                conn.commit()
            cur.execute(f"SELECT memory_id FROM {provider._table} WHERE session_id = :sid", {"sid": session_id})  # nosec B608
            return sorted(str(r[0]) for r in cur.fetchall())

    def test_column_widths_are_read_from_the_table(self):
        """#77: the bootstrap reads the widths the table has, the dictionary
        and the table's own description agree on them, a column narrower than
        the DDL is in health(), and an id past the MEMORY_ID width is refused
        before the INSERT. Holds on a table of any width; nothing is changed."""
        from scripts import _common as common

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-widths-{marker}"
        plugin = common.load_plugin()
        with patch.object(plugin, "get_secret", _env_secret):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                widths, declared = dict(provider._column_widths), provider._ddl_widths()
                self.assertEqual(sorted(set(declared) - set(widths)), [], widths)

                with provider._pool.acquire() as conn, conn.cursor() as cur:
                    cur.execute(plugin._COLUMN_WIDTH_SQL, [provider._table])
                    listed = {str(name): int(width) for name, width in cur.fetchall()}
                    with patch.object(plugin, "_COLUMN_WIDTH_SQL", plugin._COLUMN_WIDTH_SQL + " AND 1 = 0"):
                        described = provider._read_column_widths(cur)
                if listed:  # the table is this user's own: the dictionary was the source
                    self.assertEqual(widths, listed)
                self.assertEqual({c: described.get(c) for c in declared}, {c: widths[c] for c in declared})

                narrow = sorted(c for c, want in declared.items() if widths[c] < want)
                reported = provider.health()["schema_warnings"]
                self.assertEqual(sorted(c for c in declared if any(f".{c} holds " in w for w in reported)), narrow)

                width = provider._id_width()
                self.assertEqual(width, widths["MEMORY_ID"])
                with self.assertRaises(plugin._IdTooLong) as refused:
                    provider._insert(memory_id="w" * (width + 1), session_id=session_id, role="fact",
                                     content=f"width probe {marker}", target="memory")
                self.assertIn(f"holds {width}", str(refused.exception))
                self.assertEqual(self._session_rows(provider, session_id), [])

                if width >= 68:  # the id of #77 is stored where the column has room for it
                    mid = f"verify-widths-{marker}-".ljust(68, "x")
                    added = json.loads(provider.handle_tool_call(
                        "oracle_add", {"content": f"The harbor relay {marker} keeps a long id.", "memory_id": mid}))
                    self.assertEqual(added.get("memory_id"), mid, added)
                    self.assertEqual(self._session_rows(provider, session_id), [mid])
            finally:
                if provider._pool is not None:
                    left = self._session_rows(provider, session_id, delete=True)
                    provider.shutdown()
                    self.assertEqual(left, [])

    def test_table_created_narrower_than_the_ddl(self):
        """#77 on the table of the report: MEMORY_ID 64 and ROLE 32 where the
        DDL declares 128 and 64. Both columns are reported at start-up, a
        68-character id is refused before the INSERT with the limit in the
        error, and an id of 64 is stored. The table is a scratch table this
        test creates and drops, so it runs on a database of this machine only."""
        import oracledb

        sys.path.insert(0, str(Path(__file__).resolve().parent / "smoke_db"))
        import prepare_database

        from scripts import _common as common

        dsn = os.environ.get("OCI_DB_DSN", "")
        if not prepare_database.is_local_dsn(dsn):
            self.skipTest("creates and drops a scratch table: runs on a database of this machine only")
        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-narrow-{marker}"
        table = f"HERMES_W77_{marker}".upper()
        plugin = common.load_plugin()
        ddl = plugin.TABLE_DDL.format(table_name=table)
        narrow_ddl = ddl.replace("memory_id VARCHAR2(128)", "memory_id VARCHAR2(64)").replace(
            "role VARCHAR2(64)", "role VARCHAR2(32)")
        self.assertIn("memory_id VARCHAR2(64) ", narrow_ddl)
        self.assertIn("role VARCHAR2(32),", narrow_ddl)
        settings = dict(os.environ, HERMES_ORACLE_TABLE=table)
        admin = oracledb.connect(user=os.environ["OCI_DB_USER"], password=os.environ["OCI_DB_PASSWORD"], dsn=dsn)
        provider, created = None, False
        try:
            with admin.cursor() as cur:
                cur.execute(narrow_ddl)
            created = True
            with patch.object(plugin, "get_secret", lambda key, default=None: settings.get(key, default)):
                provider = plugin.OracleMemoryProvider()
                with self.assertLogs(plugin.logger, level="WARNING") as logs:
                    provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                self.assertEqual(provider._table.upper(), table)
                self.assertEqual((provider._column_widths["MEMORY_ID"], provider._column_widths["ROLE"]), (64, 32))
                self.assertEqual(provider._id_width(), 64)
                for column, have, want in (("MEMORY_ID", 64, 128), ("ROLE", 32, 64)):
                    expected = f"column {table}.{column} holds {have} characters, narrower than the {want} "
                    self.assertTrue(any(expected in line for line in logs.output), (column, logs.output))
                    self.assertTrue(any(expected in w for w in provider.health()["schema_warnings"]), column)

                long_id = f"verify-narrow-{marker}-".ljust(68, "x")
                refused = provider.handle_tool_call("oracle_add", {"content": f"Relay {marker}.", "memory_id": long_id})
                self.assertIn("memory_id must be at most 64 characters", refused)
                self.assertIn(f"{table}.MEMORY_ID", refused)
                self.assertNotIn("ORA-12899", refused)
                self.assertEqual(self._session_rows(provider, session_id), [])

                fits = long_id[:64]
                added = json.loads(provider.handle_tool_call(
                    "oracle_add", {"content": f"The harbor relay {marker} keeps a short id.", "memory_id": fits}))
                self.assertEqual(added.get("memory_id"), fits, added)
                self.assertEqual(self._session_rows(provider, session_id), [fits])
                with admin.cursor() as cur:  # the column is as narrow as it was created
                    cur.execute(plugin._COLUMN_WIDTH_SQL, [table])
                    self.assertEqual(dict(cur.fetchall())["MEMORY_ID"], 64)
        finally:
            if provider is not None and provider._pool is not None:
                provider.shutdown()
            if created:
                with admin.cursor() as cur:
                    cur.execute(f"DROP TABLE {table} PURGE")
            admin.close()


if __name__ == "__main__":
    unittest.main()
