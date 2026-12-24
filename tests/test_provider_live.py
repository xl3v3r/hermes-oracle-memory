"""Live database checks, opt-in.

They run against the database named by OCI_DB_USER, OCI_DB_PASSWORD and
OCI_DB_DSN, and only when HERMES_ORACLE_LIVE_TESTS=1 is set. Credentials in the
environment, or an env file on disk, are not enough: a plain `pytest` run never
connects to a database. Every test deletes the rows it writes.

    HERMES_ORACLE_LIVE_TESTS=1 python -m pytest -q tests/test_provider_live.py
"""

import contextlib
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import types
import unittest
import uuid
import warnings
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import tests.verify_provider as verify_provider  # noqa: E402

_SKIP = (
    "set HERMES_ORACLE_LIVE_TESTS=1 (with OCI_DB_USER, OCI_DB_PASSWORD and OCI_DB_DSN) "
    "to run against a database"
)
# How long a new row may take to appear in the text index (it syncs in the background).
_TEXT_INDEX_WAIT = 60.0


def _env_secret(key, default=None):
    return os.environ.get(key, default)


class TestProviderLive(unittest.TestCase):
    def setUp(self):
        if os.environ.get("HERMES_ORACLE_LIVE_TESTS") != "1":
            self.skipTest(_SKIP)

    def test_verify_provider_live(self):
        self.assertEqual(
            verify_provider.main([]), 0, "tests/verify_provider.py reported a failure"
        )

    def test_imported_assistant_message_is_found_by_search(self):
        """#20: an imported archive is stored under a role that search returns."""
        from scripts import import_conversations_ordered as importer

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-import-{marker}"
        answer = f"The harbor relay certificate {marker} expired on the first of March."
        archive = [
            {
                "name": f"Relay outage {marker}",
                "summary": "Why the relay dropped connections",
                "chat_messages": [
                    {
                        "sender": "human",
                        "text": "Why did the relay drop?",
                        "created_at": "2026-01-02T10:00:00Z",
                    },
                    {
                        "sender": "assistant",
                        "text": answer,
                        "created_at": "2026-01-02T10:00:05Z",
                    },
                ],
            }
        ]
        plugin = importer.common.load_plugin()
        with (
            patch.object(plugin, "get_secret", _env_secret),
            tempfile.TemporaryDirectory() as td,
        ):
            path = Path(td) / "conversations.json"
            path.write_text(json.dumps(archive), encoding="utf-8")
            provider = plugin.OracleMemoryProvider()
            try:
                self.assertEqual(
                    importer.main([str(path), "--session-id", session_id]), 0
                )
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                found = json.loads(
                    provider.handle_tool_call(
                        "oracle_search",
                        {
                            "query": answer,
                            "mode": "vector",
                            "top_k": 8,
                            "session_id": session_id,
                        },
                    )
                )
                rows = found.get("results") or []
                hit = [
                    r
                    for r in rows
                    if marker in (r.get("content") or "")
                    and "expired" in (r.get("content") or "")
                ]
                self.assertTrue(hit, found)
                self.assertEqual(hit[0]["role"], "chunk")
                self.assertEqual(hit[0]["target"], "memory")
                self.assertEqual(len(rows), 3, found)  # summary, question, answer
            finally:
                if provider._pool is None:
                    provider.initialize(session_id)
                if provider._pool is not None:
                    with provider._pool.acquire() as conn, conn.cursor() as cur:
                        cur.execute(
                            f"DELETE FROM {provider._table} WHERE session_id = :sid",
                            {"sid": session_id},
                        )  # nosec B608
                        conn.commit()
                        cur.execute(
                            f"SELECT COUNT(*) FROM {provider._table} WHERE session_id = :sid",
                            {"sid": session_id},
                        )  # nosec B608
                        left = cur.fetchone()[0]
                    provider.shutdown()
                    self.assertEqual(left, 0)

    def test_a_fact_longer_than_the_window_is_stored_whole_and_flagged(self):
        """#113: a fact longer than the embedding window is stored in full --
        the text leg finds a word placed past the cut -- and its reply carries
        the embedding_window note naming how many characters the vector does
        not cover. Only the CI database job runs this."""
        from scripts import _common as common

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-window-{marker}"
        plugin = common.load_plugin()
        window = plugin._EMBED_TEXT_CHARS
        # A unique term placed well past the cut, after enough filler to push
        # it there. The note must name the uncovered count exactly.
        filler = "the quick brown fox jumps over the lazy dog. "
        text = (
            filler * (window // len(filler) + 3)
        ) + f" The term longfact{marker} sits past the cut."
        text = text.strip()
        tail = f"longfact{marker}"
        self.assertGreater(len(text), window)
        self.assertGreater(text.index(tail), window)
        with patch.object(plugin, "get_secret", _env_secret):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                added = json.loads(
                    provider.handle_tool_call("oracle_add", {"content": text})
                )
                mid = added.get("memory_id")
                self.assertTrue(mid, added)
                note = added.get(plugin._EMBED_WINDOW_FIELD)
                windows = provider._parts_windows()
                if windows > 1:
                    # #11: the windows after the first are embedded too, so
                    # this fact has nothing a vector does not cover.
                    self.assertIsNone(note, added)
                    with provider._pool.acquire() as conn, conn.cursor() as cur:
                        cur.execute(
                            f"SELECT COUNT(*) FROM {provider._parts_table()} WHERE memory_id = :mid",  # nosec B608
                            {"mid": mid},
                        )
                        self.assertEqual(
                            cur.fetchone()[0],
                            len(plugin._part_starts(len(text), windows)),
                        )
                else:
                    self.assertTrue(note, added)
                    self.assertIn(str(len(text)), note)
                    self.assertIn(str(len(text) - window), note)
                    self.assertIn("found by text search", note)
                table = provider._table
                with provider._pool.acquire() as conn, conn.cursor() as cur:
                    # Stored whole: the full length is there and the term past
                    # the cut is in the stored text, not only in the request.
                    cur.execute(
                        f"SELECT LENGTH(content), INSTR(content, :tail) FROM {table} WHERE memory_id = :mid",  # nosec B608
                        {"tail": tail, "mid": mid},
                    )
                    stored_len, tail_at = cur.fetchone()
                self.assertEqual(stored_len, len(text))
                self.assertGreater(tail_at, window)
                # The text leg finds the term past the cut (the index syncs in
                # the background, so poll within the wait every test allows).
                deadline = time.monotonic() + _TEXT_INDEX_WAIT
                hit = False
                while time.monotonic() < deadline:
                    sr = json.loads(
                        provider.handle_tool_call(
                            "oracle_search",
                            {"query": tail, "mode": "text", "session_id": session_id},
                        )
                    )
                    if any(
                        str(r.get("memory_id")) == str(mid)
                        for r in sr.get("results") or []
                    ):
                        hit = True
                        break
                    time.sleep(0.5)
                self.assertTrue(hit, "text search did not find the term past the cut")
            finally:
                if provider._pool is None:
                    provider.initialize(session_id)
                if provider._pool is not None:
                    with provider._pool.acquire() as conn, conn.cursor() as cur:
                        cur.execute(
                            f"DELETE FROM {provider._table} WHERE session_id = :sid",
                            {"sid": session_id},
                        )  # nosec B608
                        conn.commit()
                        cur.execute(
                            f"SELECT COUNT(*) FROM {provider._table} WHERE session_id = :sid",
                            {"sid": session_id},
                        )  # nosec B608
                        left = cur.fetchone()[0]
                    provider.shutdown()
                    self.assertEqual(left, 0)

    def test_approximate_vector_fetch_matches_the_exact_fetch(self):
        """#112 on a real database: with HERMES_ORACLE_APPROX_VECTOR_SEARCH on,
        the vector leg fetches approximately (FETCH APPROX FIRST beside
        DYNAMIC_SAMPLING(4), NO_PARALLEL kept) and the search still returns the
        rows the exact fetch returned, on a small seeded set, with no filter,
        with a session filter and with a tag filter. No plan is asserted: on a
        tiny table the optimizer may scan. The vector index this runs against is
        the one the plugin's own start-up bootstrap creates."""
        from scripts import _common as common

        plugin = common.load_plugin()
        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-approx-{marker}"
        tag = f"approx-{marker}"
        query = f"harbor relay certificate {marker}"
        contents = [
            f"The harbor relay certificate {marker} expired on the first of March.",
            f"The harbor relay certificate {marker} was renewed on the second of April.",
            f"The harbor relay certificate {marker} lists three ports.",
            f"A cargo ship docked at the harbor near relay {marker}.",
            f"The relay {marker} answers on port 8443 with TLS.",
            f"Inspection of the harbor relay {marker} found no fault.",
        ]
        provider = plugin.OracleMemoryProvider()
        seeded: list[str] = []
        try:
            with patch.object(plugin, "get_secret", _env_secret):
                provider.initialize(session_id)
            self.assertIsNotNone(provider._pool, provider._init_error)
            for i, content in enumerate(contents):
                args = {"content": content}
                if i < 3:  # the first three carry the tag the tag filter asks for
                    args["tags"] = [tag]
                added = json.loads(provider.handle_tool_call("oracle_add", args))
                mid = added.get("memory_id")
                self.assertTrue(mid, added)
                seeded.append(str(mid))
            seeded_set = set(seeded)

            def run(approx, **filters):
                """One vector-mode search with the approximate-fetch setting
                flipped for this call only; the setting is read per statement."""
                provider._tuning["approx_vector_search"] = approx
                try:
                    raw = provider.handle_tool_call(
                        "oracle_search",
                        {"query": query, "mode": "vector", "top_k": 8, **filters},
                    )
                finally:
                    provider._tuning["approx_vector_search"] = False
                reply = json.loads(raw)
                self.assertNotIn("timed_out", reply, raw)
                return [str(r.get("memory_id")) for r in reply.get("results") or []]

            # A session filter returns every seeded row; a tag filter returns
            # only the tagged ones. In each case the result must be identical
            # with the setting on and off, and must still contain the rows the
            # filter selects.
            tagged_ids = seeded[:3]  # the first three seeded rows carry the tag
            for filters, expected in (
                ({"session_id": session_id}, set(seeded)),
                ({"tags": [tag], "tag_match": "any"}, set(tagged_ids)),
            ):
                off = run(False, **filters)
                on = run(True, **filters)
                self.assertEqual(sorted(on), sorted(off), f"filters={filters}")
                self.assertTrue(
                    expected <= set(on), f"a selected row is missing: {filters}"
                )

            # With no filter the table may also hold rows of other sessions, so
            # compare the seeded rows both runs returned and the row count.
            off = run(False)
            on = run(True)
            self.assertEqual(
                len(on), len(off), "the approximate fetch changed the row count"
            )
            self.assertEqual(
                sorted(set(on) & seeded_set),
                sorted(set(off) & seeded_set),
                "the approximate fetch returned different seeded rows",
            )

            # The hybrid statement carries the same approximate vector leg inside
            # its UNION ALL: it runs and is not refused by the database.
            provider._tuning["approx_vector_search"] = True
            try:
                hybrid = provider.handle_tool_call(
                    "oracle_search",
                    {
                        "query": query,
                        "mode": "hybrid",
                        "top_k": 8,
                        "session_id": session_id,
                    },
                )
            finally:
                provider._tuning["approx_vector_search"] = False
            self.assertTrue(hybrid.startswith("{"), hybrid)
            json.loads(hybrid)
        finally:
            if provider._pool is None:
                with patch.object(plugin, "get_secret", _env_secret):
                    provider.initialize(session_id)
            if provider._pool is not None:
                with provider._pool.acquire() as conn, conn.cursor() as cur:
                    cur.execute(
                        f"DELETE FROM {provider._table} WHERE session_id = :sid",
                        {"sid": session_id},
                    )  # nosec B608
                    conn.commit()
            provider.shutdown()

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
        with patch.object(
            plugin, "get_secret", lambda key, default=None: settings.get(key, default)
        ):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                table = provider._table

                provider.sync_turn(turn, f"The relay {marker} answers on both ports.")
                provider.on_session_end(
                    [
                        {
                            "role": "user",
                            "content": f"Notes about the harbor relay {marker} and its ports.",
                        }
                    ]
                )
                provider.on_skill_lifecycle(
                    action="used", skill_name=f"relay-{marker}", session_id=session_id
                )

                def tool(name, **args):
                    raw = provider.handle_tool_call(name, args)
                    try:
                        return json.loads(raw)
                    except ValueError:
                        self.fail(f"{name}: {raw}")

                added = tool("oracle_add", content=fact)
                self.assertTrue(added.get("memory_id"), added)

                deadline = time.monotonic() + 60
                while (
                    provider._write_queue.unfinished_tasks
                    and time.monotonic() < deadline
                ):
                    time.sleep(0.2)
                self.assertEqual(
                    provider._write_queue.unfinished_tasks,
                    0,
                    "background writes did not finish",
                )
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
                    stored = {
                        str(mid).split("_")[0]: (has_vec, model)
                        for mid, has_vec, model in cur.fetchall()
                    }
                    counts = {}
                    for name, cond in (
                        ("by design", by_design),
                        ("the rest", f"NOT {by_design}"),
                        ("for --mode nulls", left_for_nulls_mode),
                    ):
                        cur.execute(
                            f"SELECT COUNT(*) FROM {table} m WHERE m.session_id = :sid AND {cond}",
                            {"sid": session_id},
                        )  # nosec B608
                        counts[name] = cur.fetchone()[0]
                    models, unembedded = audit_embeddings.model_distribution(cur, table)
                    unstamped = audit_embeddings.recent_unstamped(cur, table)
                # One row per kind; only the fact stored with a tool call is embedded.
                self.assertEqual(
                    stored,
                    {
                        "turn": (0, None),
                        "sess": (0, None),
                        "skill": (0, None),
                        "fact": (1, provider._onnx_model),
                    },
                )
                self.assertEqual(
                    counts, {"by design": 3, "the rest": 1, "for --mode nulls": 0}
                )
                # The audit's two statements run, and count these rows apart.
                self.assertGreaterEqual(unembedded, 3)
                self.assertGreaterEqual(dict(models).get(provider._onnx_model, 0), 1)
                self.assertNotIn(audit_embeddings._BY_DESIGN, dict(models))
                self.assertIsInstance(unstamped, int)

                got = tool("oracle_get", session_id=session_id)
                self.assertEqual(
                    sorted(
                        str(r.get("memory_id")).split("_")[0]
                        for r in got.get("results") or []
                    ),
                    ["fact", "sess", "skill", "turn"],
                    got,
                )
                for query in (turn, fact):
                    for mode in ("vector", "hybrid", "text"):
                        found = tool(
                            "oracle_search",
                            query=query,
                            mode=mode,
                            top_k=8,
                            session_id=session_id,
                        )
                        self.assertNotIn("error", found, mode)
                        ids = [
                            str(r.get("memory_id")) for r in found.get("results") or []
                        ]
                        self.assertFalse(
                            [i for i in ids if i != added["memory_id"]], (mode, found)
                        )
                        if (
                            query == fact and mode != "text"
                        ):  # the text index syncs in the background
                            self.assertIn(added["memory_id"], ids, (mode, found))
            finally:
                if provider._pool is not None:
                    with provider._pool.acquire() as conn, conn.cursor() as cur:
                        cur.execute(
                            f"DELETE FROM {provider._table} WHERE session_id = :sid",
                            {"sid": session_id},
                        )  # nosec B608
                        conn.commit()
                        cur.execute(
                            f"SELECT COUNT(*) FROM {provider._table} WHERE session_id = :sid",
                            {"sid": session_id},
                        )  # nosec B608
                        left = cur.fetchone()[0]
                    provider.shutdown()
                    self.assertEqual(left, 0)

    def test_startup_scan_claims_rows_by_the_host_id_they_carry(self):
        """#69 on a real database: the statement of the start-up scan runs,
        and a named profile gains its memory mirror rows and nothing else.
        Five rows are stored without an embedding under this test's own
        session id, for a host name no other row has: a memory mirror row
        tagged with the bare host id, a skill row of a named profile, a row
        outside the skill corpus tagged with that profile's id, a skill row
        of the default profile (its id and its tag are the bare id), and a
        turn row, which carries no tag and has no embedding by design (#28).

        A scan with the named profile's two ids claims the first three. It
        leaves the default profile's skill row and the turn row alone, and
        the backfill embeds exactly the three. A scan with the default
        profile's ids claims the mirror row and its own skill row."""
        from scripts import _common as common

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-scan-{marker}"
        bare = f"relay{marker}"
        profile_id = f"{bare}-work"
        rows = {
            "mirror": (
                f"md_{uuid.uuid4().hex[:16]}",
                "fact",
                {"kind": "builtin", "host": bare},
            ),
            "skill of the profile": (
                f"skill:{profile_id}:relay-{marker}:c0",
                "skill",
                {
                    "kind": "skill_ingest",
                    "skill_name": f"relay-{marker}",
                    "host": profile_id,
                },
            ),
            "tagged with the profile's id": (
                f"fact_{uuid.uuid4().hex[:16]}",
                "fact",
                {"kind": "tool", "host": profile_id},
            ),
            "skill of the default profile": (
                f"skill:{bare}:relay-{marker}:c0",
                "skill",
                {"kind": "skill_ingest", "skill_name": f"relay-{marker}", "host": bare},
            ),
            "turn": (f"turn_{marker}", "turn", {"kind": "turn"}),
        }
        text = {name: f"The harbor relay {marker} keeps a {name} row." for name in rows}
        ids = {name: row[0] for name, row in rows.items()}
        named = ("mirror", "skill of the profile", "tagged with the profile's id")
        plugin = common.load_plugin()
        with patch.object(plugin, "get_secret", _env_secret):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                # The provider's own start-up scan, if this start ran one, is
                # over before the scans below are observed.
                own_scan = provider._backfill_scan_thread
                if own_scan is not None:
                    own_scan.join(60)
                    self.assertFalse(
                        own_scan.is_alive(),
                        "the provider's start-up scan did not finish",
                    )
                for name, (memory_id, role, metadata) in rows.items():
                    provider._insert(
                        memory_id=memory_id,
                        session_id=session_id,
                        role=role,
                        content=text[name],
                        target="memory",
                        metadata=metadata,
                        embed=False,
                    )

                def embedded():
                    with provider._pool.acquire() as conn, conn.cursor() as cur:
                        cur.execute(
                            f"SELECT memory_id, CASE WHEN embedding IS NULL THEN 0 ELSE 1 END "  # nosec B608
                            f"FROM {provider._table} WHERE session_id = :sid",
                            {"sid": session_id},
                        )
                        return {str(mid): has_vec for mid, has_vec in cur.fetchall()}

                def claimed_by(host_id, bare_host_id):
                    """The rows a scan with these ids claims; nothing is embedded."""
                    claimed = []
                    with patch.object(
                        provider,
                        "_queue_embed_backfill",
                        lambda mid, content: claimed.append((mid, content)),
                    ):
                        count = provider._requeue_null_embeddings(
                            host_id=host_id, bare_host_id=bare_host_id
                        )
                    self.assertEqual(count, len(claimed))
                    return sorted(claimed)

                def expected(*names):
                    return sorted((ids[name], text[name]) for name in names)

                self.assertEqual(embedded(), dict.fromkeys(ids.values(), 0))
                self.assertEqual(claimed_by(profile_id, bare), expected(*named))
                self.assertEqual(
                    claimed_by(bare, bare),
                    expected("mirror", "skill of the default profile"),
                )

                # The named profile's scan with the backfill behind it.
                self.assertEqual(
                    provider._requeue_null_embeddings(
                        host_id=profile_id, bare_host_id=bare
                    ),
                    3,
                )
                worker = provider._embed_worker
                if worker is not None:
                    worker.join(120)
                self.assertFalse(provider._embed_pending, "the backfill did not finish")
                self.assertEqual(
                    embedded(), {ids[name]: int(name in named) for name in rows}
                )
                # Nothing is left for the named profile to claim; the default
                # profile's skill row still waits for its own profile.
                self.assertEqual(claimed_by(profile_id, bare), [])
                self.assertEqual(
                    claimed_by(bare, bare), expected("skill of the default profile")
                )
            finally:
                if provider._pool is not None:
                    left = self._session_rows(provider, session_id, delete=True)
                    provider.shutdown()
                    self.assertEqual(left, [])

    @staticmethod
    def _drop_side_tables(plugin, cur, table):
        """The parts and trash tables a provider created beside a table a
        test made for itself (#11). They hold no key into it, so the table
        itself drops as before."""
        for suffix in (plugin._PARTS_SUFFIX, plugin._TRASH_SUFFIX):
            try:
                cur.execute(f"DROP TABLE {table}{suffix} PURGE")
            except Exception as e:
                if "ORA-00942" not in str(e):
                    raise

    def _session_rows(self, provider, session_id, delete=False):
        with provider._pool.acquire() as conn, conn.cursor() as cur:
            if delete:
                cur.execute(
                    f"DELETE FROM {provider._table} WHERE session_id = :sid",
                    {"sid": session_id},
                )  # nosec B608
                conn.commit()
            cur.execute(
                f"SELECT memory_id FROM {provider._table} WHERE session_id = :sid",
                {"sid": session_id},
            )  # nosec B608
            return sorted(str(r[0]) for r in cur.fetchall())

    def _legacy_row(self, provider, memory_id, metadata):
        """Leave the row as something that is not this provider left it: the
        given metadata document (as text), and no embedding -- the shape the
        start-up scan looks at. The metadata bind is the one the provider's
        own INSERT uses for the column."""
        id_sql, binds = provider._id_match(memory_id)
        with provider._pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(
                f"UPDATE {provider._table} SET metadata = :meta, embedding = NULL, "  # nosec B608
                f"embedding_model = NULL WHERE {id_sql}",
                {"meta": metadata, **binds},
            )
            self.assertEqual(cur.rowcount, 1, memory_id)
            conn.commit()

    def _null_embedding_row(self, provider, memory_id):
        """The row behind a caller's memory_id, read with the provider's own
        id match: (stored id, content, metadata.host, metadata as text,
        whether it has an embedding, its model stamp). The host is read the
        way the start-up scan reads it, so metadata that is not a JSON object
        gives NULL instead of an error."""
        id_sql, binds = provider._id_match(memory_id)
        with provider._pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT memory_id, DBMS_LOB.SUBSTR(content, 4000, 1), "  # nosec B608
                f"JSON_VALUE(JSON_QUERY(metadata, '$' RETURNING JSON), '$.host'), JSON_SERIALIZE(metadata), "
                f"CASE WHEN embedding IS NULL THEN 0 ELSE 1 END, embedding_model "
                f"FROM {provider._table} WHERE {id_sql}",
                binds,
            )
            rows = cur.fetchall()
        self.assertEqual(len(rows), 1, (memory_id, rows))
        stored, content, host, metadata, has_vec, model = rows[0]
        return (
            str(stored),
            str(content),
            host,
            json.loads(str(metadata)),
            has_vec,
            model,
        )

    @contextlib.contextmanager
    def _cooldown_update(self, provider, plugin):
        """The route oracle_update takes when it cannot embed: the ONNX
        cooldown, set the way the unit tests of #133 set it. Nothing is
        handed to the backfill worker while the block runs, so the row the
        statement stored is read as that statement left it.

        Yields (queued, said): the (memory_id, content) pairs the update
        asked the backfill for, and the text of every warning it logged.
        """
        queued, said = [], []
        warn = plugin.logger.warning

        def record(msg, *args, **kwargs):
            said.append(str(msg) % args if args else str(msg))
            return warn(msg, *args, **kwargs)

        scan = provider._backfill_scan_thread
        if scan is not None:  # a start-up scan of this provider is over first
            scan.join(60)
            self.assertFalse(
                scan.is_alive(), "the provider's start-up scan did not finish"
            )
        provider._onnx_failed_at = time.monotonic()
        self.assertTrue(provider._onnx_in_cooldown())
        try:
            with (
                patch.object(
                    provider,
                    "_queue_embed_backfill",
                    lambda mid, text: queued.append((mid, text)),
                ),
                patch.object(plugin.logger, "warning", record),
            ):
                yield queued, said
        finally:
            provider._onnx_failed_at = None

    def _claims(self, provider, stored_id):
        """Whether the start-up scan of this host claims the row, run with the
        ids a start resolves for itself. Nothing is embedded."""
        claimed = []
        with patch.object(
            provider,
            "_queue_embed_backfill",
            lambda mid, text: claimed.append(str(mid)),
        ):
            provider._requeue_null_embeddings()
        return stored_id in claimed

    def test_an_update_that_stores_no_embedding_stamps_the_writing_host(self):
        """#133 on a real database: oracle_update with new content, on the
        route that stores a NULL embedding (the ONNX cooldown), leaves the row
        carrying get_host_id() under metadata.host and the caller's tags, and
        this host's next start then claims it.

        The row starts out as the rows of the report did: written by a tool,
        with its kind and its tags and no host, which no start claims. The
        unit tests pin the statement the provider sends; only this one sees
        what Oracle's JSON_TRANSFORM makes of it. The row is written under
        this test's own session id and deleted afterwards."""
        from scripts import _common as common

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-stamp-{marker}"
        first = f"The harbor relay {marker} keeps its log for thirty days."
        second = f"The harbor relay {marker} keeps its log for ninety days."
        plugin = common.load_plugin()
        with patch.object(plugin, "get_secret", _env_secret):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                added = json.loads(
                    provider.handle_tool_call(
                        "oracle_add", {"content": first, "tags": ["ops"]}
                    )
                )
                mid = added.get("memory_id")
                self.assertTrue(mid, added)

                # The row of the report: a tool's fact with no host and no
                # embedding, which no start claims.
                self._legacy_row(
                    provider, mid, json.dumps({"kind": "tool", "tags": ["ops"]})
                )
                stored, content, host, metadata, has_vec, model = (
                    self._null_embedding_row(provider, mid)
                )
                self.assertEqual(
                    (content, host, has_vec, model), (first, None, 0, None)
                )
                self.assertFalse(
                    self._claims(provider, stored), "a host-less row was claimed"
                )

                with self._cooldown_update(provider, plugin) as (queued, said):
                    reply = json.loads(
                        provider.handle_tool_call(
                            "oracle_update",
                            {
                                "memory_id": mid,
                                "content": second,
                                "tags": ["ops", "relay"],
                            },
                        )
                    )
                self.assertEqual(reply.get("result"), "updated", reply)
                self.assertEqual(
                    [line for line in said if line.startswith("oracle_update: ")],
                    [],
                    "the stamped statement did not go through",
                )

                stored, content, host, metadata, has_vec, model = (
                    self._null_embedding_row(provider, mid)
                )
                # The new text, no embedding, and the id the scan's host
                # condition reads -- beside the caller's tags and the kind the
                # row already carried, which the stamp did not displace.
                self.assertEqual(content, second)
                self.assertEqual((has_vec, model), (0, None))
                self.assertEqual(host, plugin.get_host_id())
                self.assertEqual(
                    metadata,
                    {
                        "kind": "tool",
                        "host": plugin.get_host_id(),
                        "tags": ["ops", "relay"],
                    },
                )
                self.assertEqual(
                    queued, [(i, second) for i in provider._lookup_ids(mid)]
                )
                # What the stamp is for: this host's next start claims it.
                self.assertTrue(
                    self._claims(provider, stored), "the stamped row was not claimed"
                )
            finally:
                if provider._pool is not None:
                    left = self._session_rows(provider, session_id, delete=True)
                    provider.shutdown()
                    self.assertEqual(left, [])

    def test_an_update_of_a_row_whose_metadata_is_not_an_object_leaves_it_host_less(
        self,
    ):
        """#133 on a real database: the case the retry in
        store_without_embedding was written for, measured instead of guessed.

        A metadata column holding an array or a scalar -- which nothing in
        this provider writes, but a script or an import that writes the table
        itself can -- is handed the same oracle_update on the same
        NULL-embedding route.

        Oracle does not refuse the statement. JSON_TRANSFORM's SET leaves a
        document that is not an object alone: the UPDATE goes through, the new
        content lands, the metadata comes back unchanged, and the row carries
        no host, so no start claims it -- the second half of
        _NULL_EMBEDDING_FATE. There is no ORA code to pin and the retry is
        never reached, so neither is the warning that would record a host-less
        row. What this run measured, and on which server version, is printed
        into the job's output as a warning, because the suite runs under
        `pytest -q`.

        The retry stays unconditional all the same: it answers any failure of
        the stamped statement, whatever a server does there. This test is what
        says which failures this database actually has -- none, for this shape
        of metadata, on the version the smoke job runs."""
        from scripts import _common as common

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-nonobject-{marker}"
        plugin = common.load_plugin()
        measured, version = {}, ""
        with patch.object(plugin, "get_secret", _env_secret):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                with provider._pool.acquire() as conn:
                    version = str(conn.version)
                for shape, written in (
                    ("an array", ["ops", marker]),
                    ("a scalar", f"relay-{marker}"),
                ):
                    with self.subTest(metadata=shape):
                        first = f"The harbor relay {marker} keeps {shape} where its metadata belongs."
                        second = f"The harbor relay {marker} was given new text with {shape} in its metadata."
                        added = json.loads(
                            provider.handle_tool_call("oracle_add", {"content": first})
                        )
                        mid = added.get("memory_id")
                        self.assertTrue(mid, added)
                        self._legacy_row(provider, mid, json.dumps(written))
                        self.assertEqual(
                            self._null_embedding_row(provider, mid)[3], written
                        )

                        # No tags: the only operation the statement carries is
                        # the stamp, so what it does to this row is all this
                        # test sees.
                        with self._cooldown_update(provider, plugin) as (queued, said):
                            reply = json.loads(
                                provider.handle_tool_call(
                                    "oracle_update",
                                    {"memory_id": mid, "content": second},
                                )
                            )

                        stored, content, host, metadata, has_vec, model = (
                            self._null_embedding_row(provider, mid)
                        )
                        # The content lands, and is handed to the backfill.
                        self.assertEqual(reply.get("result"), "updated", reply)
                        self.assertEqual(content, second)
                        self.assertEqual((has_vec, model), (0, None))
                        self.assertEqual(
                            queued, [(i, second) for i in provider._lookup_ids(mid)]
                        )
                        # The stamp is not applied and the document is not
                        # rewritten: the row is left exactly as host-less as
                        # it was, and no start of this host claims it.
                        self.assertIsNone(host)
                        self.assertEqual(metadata, written)
                        self.assertFalse(
                            self._claims(provider, stored),
                            "a host-less row was claimed",
                        )
                        # Not an error: no statement failed, so the retry did
                        # not run and nothing was logged. A server that does
                        # refuse the stamp has to be seen, so it fails here.
                        refusals = [
                            line for line in said if line.startswith("oracle_update: ")
                        ]
                        self.assertEqual(
                            refusals,
                            [],
                            "the stamped statement was refused on this server; the retry stored the content",
                        )
                        measured[shape] = (
                            "not refused (no ORA code), host not set, document unchanged"
                        )
            finally:
                if provider._pool is not None:
                    left = self._session_rows(provider, session_id, delete=True)
                    provider.shutdown()
                    self.assertEqual(left, [])
        # Into the job's output: -q prints no stdout of a passing test, and
        # what this server does with the stamp is the test's result, not only
        # its assertion.
        warnings.warn(
            f"#133 live (Oracle {version}): the statement that stamps metadata.host over "
            + "; ".join(
                f"{shape}: {found}" for shape, found in sorted(measured.items())
            ),
            stacklevel=1,
        )

    def _metadata_document(self, provider, memory_id):
        """What the row's metadata column holds: (whether the column is
        empty, the document). JSON_SERIALIZE and nothing else -- the live run
        of #138 measured that JSON_TYPE is not a SQL function on this
        database (ORA-00904), so what the document is is decided here, from
        the document."""
        id_sql, binds = provider._id_match(memory_id)
        with provider._pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT CASE WHEN metadata IS NULL THEN 1 ELSE 0 END, "  # nosec B608
                f"JSON_SERIALIZE(metadata) FROM {provider._table} WHERE {id_sql}",
                binds,
            )
            rows = cur.fetchall()
        self.assertEqual(len(rows), 1, (memory_id, rows))
        empty, document = rows[0]
        return bool(empty), (None if empty else json.loads(str(document)))

    def _row_content(self, provider, memory_id):
        id_sql, binds = provider._id_match(memory_id)
        with provider._pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT DBMS_LOB.SUBSTR(content, 4000, 1) FROM {provider._table} "  # nosec B608
                f"WHERE {id_sql}",
                binds,
            )
            rows = cur.fetchall()
        self.assertEqual(len(rows), 1, (memory_id, rows))
        return str(rows[0][0])

    def test_an_update_does_not_claim_tags_a_non_object_metadata_never_took(self):
        """#138 on a real database: the reply of oracle_update says what the
        row holds.

        An array, a scalar and a JSON null where the metadata belongs -- which
        this provider never writes, but a script, an import or a manual
        statement can leave -- take no key from JSON_TRANSFORM's SET. The
        server applies nothing, raises nothing and reports the row as changed
        all the same, so the rowcount alone cannot tell the caller the truth.

        Each shape is given a tags-only update and then one that also carries
        new content. Both are answered the same way: an error naming the shape
        instead of "updated", while the document stays exactly as it was and
        the new content of the second call stays stored. An object row runs
        the same two calls as the control, where the tags are applied and
        reported.

        The row is written under this test's own session id and deleted
        afterwards; what the server answered for each shape is printed into
        the job's output, because that is this test's measurement.
        """
        from scripts import _common as common

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-shape-{marker}"
        plugin = common.load_plugin()
        measured = {}
        shapes = (
            ("an array", ["ops", marker], "ARRAY"),
            ("a string scalar", f"relay-{marker}", "STRING"),
            ("a number scalar", 17, "NUMBER"),
            ("a JSON null", None, "NULL"),
            ("an object", {"kind": "tool", "tags": ["ops"]}, "OBJECT"),
        )
        with patch.object(plugin, "get_secret", _env_secret):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                for name, written, shape in shapes:
                    with self.subTest(metadata=name):
                        control = shape == "OBJECT"
                        first = f"The harbor relay {marker} keeps {name} where its metadata belongs."
                        second = f"The harbor relay {marker} was given new text with {name} in its metadata."
                        added = json.loads(
                            provider.handle_tool_call("oracle_add", {"content": first})
                        )
                        mid = added.get("memory_id")
                        self.assertTrue(mid, added)
                        self._legacy_row(provider, mid, json.dumps(written))
                        empty, document = self._metadata_document(provider, mid)
                        # The row really holds that document, and the column
                        # is not simply empty -- a JSON null is not SQL NULL.
                        self.assertFalse(empty)
                        self.assertEqual(document, written)

                        tags_only = provider.handle_tool_call(
                            "oracle_update",
                            {"memory_id": mid, "tags": ["ops", "relay"]},
                        )
                        with_content = provider.handle_tool_call(
                            "oracle_update",
                            {
                                "memory_id": mid,
                                "content": second,
                                "tags": ["ops", "relay"],
                            },
                        )
                        after_empty, after = self._metadata_document(provider, mid)

                        if control:
                            # The control: an object takes the tags, both
                            # calls say so, and the row carries them.
                            for reply in (tags_only, with_content):
                                self.assertEqual(
                                    json.loads(reply).get("result"), "updated", reply
                                )
                                self.assertEqual(
                                    json.loads(reply).get("tags"),
                                    ["ops", "relay"],
                                    reply,
                                )
                            self.assertEqual(after.get("tags"), ["ops", "relay"])
                            measured[name] = "tags applied and reported"
                        else:
                            # Neither call claims the tags, and both name the
                            # shape the row holds.
                            for reply in (tags_only, with_content):
                                self.assertNotIn('"result": "updated"', reply)
                                self.assertIn("tags not applied", reply)
                                self.assertIn(f"JSON {shape}", reply)
                            # The document is untouched: no tags, nothing
                            # replaced, the shape it had.
                            self.assertEqual(after, written)
                            measured[name] = (
                                f"{shape}: not applied, not claimed, document unchanged"
                            )
                        self.assertFalse(after_empty)
                        # Content that was stored stays stored, refused claim
                        # or not: that is the half of the call that worked.
                        self.assertEqual(self._row_content(provider, mid), second)
            finally:
                if provider._pool is not None:
                    left = self._session_rows(provider, session_id, delete=True)
                    provider.shutdown()
                    self.assertEqual(left, [])
        warnings.warn(
            "#138 live: oracle_update over a metadata column holding "
            + "; ".join(f"{name}: {found}" for name, found in sorted(measured.items())),
            stacklevel=1,
        )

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
                    # Every column is listed; one that is not VARCHAR2 has no width (0).
                    listed = {
                        str(name): int(width) for name, width in cur.fetchall() if width
                    }
                    with patch.object(
                        plugin,
                        "_COLUMN_WIDTH_SQL",
                        plugin._COLUMN_WIDTH_SQL + " AND 1 = 0",
                    ):
                        described = provider._read_column_widths(cur)
                if (
                    listed
                ):  # the table is this user's own: the dictionary was the source
                    self.assertEqual(widths, listed)
                self.assertEqual(
                    {c: described.get(c) for c in declared},
                    {c: widths[c] for c in declared},
                )

                narrow = sorted(c for c, want in declared.items() if widths[c] < want)
                reported = provider.health()["schema_warnings"]
                self.assertEqual(
                    sorted(
                        c
                        for c in declared
                        if any(f".{c} holds " in w for w in reported)
                    ),
                    narrow,
                )

                width = provider._id_width()
                self.assertEqual(width, widths["MEMORY_ID"])
                with self.assertRaises(plugin._IdTooLong) as refused:
                    provider._insert(
                        memory_id="w" * (width + 1),
                        session_id=session_id,
                        role="fact",
                        content=f"width probe {marker}",
                        target="memory",
                    )
                self.assertIn(f"holds {width}", str(refused.exception))
                self.assertEqual(self._session_rows(provider, session_id), [])

                if (
                    width >= 68
                ):  # the id of #77 is stored where the column has room for it
                    mid = f"verify-widths-{marker}-".ljust(68, "x")
                    added = json.loads(
                        provider.handle_tool_call(
                            "oracle_add",
                            {
                                "content": f"The harbor relay {marker} keeps a long id.",
                                "memory_id": mid,
                            },
                        )
                    )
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
            self.skipTest(
                "creates and drops a scratch table: runs on a database of this machine only"
            )
        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-narrow-{marker}"
        table = f"HERMES_W77_{marker}".upper()
        plugin = common.load_plugin()
        ddl = plugin.TABLE_DDL.format(table_name=table)
        narrow_ddl = ddl.replace(
            "memory_id VARCHAR2(128)", "memory_id VARCHAR2(64)"
        ).replace("role VARCHAR2(64)", "role VARCHAR2(32)")
        self.assertIn("memory_id VARCHAR2(64) ", narrow_ddl)
        self.assertIn("role VARCHAR2(32),", narrow_ddl)
        settings = dict(os.environ, HERMES_ORACLE_TABLE=table)
        admin = oracledb.connect(
            user=os.environ["OCI_DB_USER"],
            password=os.environ["OCI_DB_PASSWORD"],
            dsn=dsn,
        )
        provider, created = None, False
        try:
            with admin.cursor() as cur:
                cur.execute(narrow_ddl)
            created = True
            with patch.object(
                plugin,
                "get_secret",
                lambda key, default=None: settings.get(key, default),
            ):
                provider = plugin.OracleMemoryProvider()
                with self.assertLogs(plugin.logger, level="WARNING") as logs:
                    provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                self.assertEqual(provider._table.upper(), table)
                self.assertEqual(
                    (
                        provider._column_widths["MEMORY_ID"],
                        provider._column_widths["ROLE"],
                    ),
                    (64, 32),
                )
                self.assertEqual(provider._id_width(), 64)
                for column, have, want in (("MEMORY_ID", 64, 128), ("ROLE", 32, 64)):
                    expected = f"column {table}.{column} holds {have} characters, narrower than the {want} "
                    self.assertTrue(
                        any(expected in line for line in logs.output),
                        (column, logs.output),
                    )
                    self.assertTrue(
                        any(
                            expected in w for w in provider.health()["schema_warnings"]
                        ),
                        column,
                    )

                long_id = f"verify-narrow-{marker}-".ljust(68, "x")
                refused = provider.handle_tool_call(
                    "oracle_add", {"content": f"Relay {marker}.", "memory_id": long_id}
                )
                self.assertIn("memory_id must be at most 64 characters", refused)
                self.assertIn(f"{table}.MEMORY_ID", refused)
                self.assertNotIn("ORA-12899", refused)
                self.assertEqual(self._session_rows(provider, session_id), [])

                fits = long_id[:64]
                added = json.loads(
                    provider.handle_tool_call(
                        "oracle_add",
                        {
                            "content": f"The harbor relay {marker} keeps a short id.",
                            "memory_id": fits,
                        },
                    )
                )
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
                    self._drop_side_tables(plugin, cur, table)
            admin.close()

    def _search_reply(self, provider, query, mode, session_id):
        """One oracle_search call as its JSON object; a tool error fails the test."""
        raw = provider.handle_tool_call(
            "oracle_search",
            {"query": query, "mode": mode, "top_k": 8, "session_id": session_id},
        )
        try:
            return json.loads(raw)
        except ValueError:
            self.fail(f"oracle_search ({mode}): {raw}")

    @staticmethod
    def _reply_ids(reply):
        return [str(r.get("memory_id")) for r in reply.get("results") or []]

    @contextlib.contextmanager
    def _row_behind_a_missing_model(self):
        """The scene of #70 on a real database, with nothing in it changed.

        A first provider, configured as the run is, stores one row under a
        session id of its own, waits until the text index has it, and finds
        it with a hybrid search that carries no flag. The row is stored by
        this correctly configured provider because one with a wrong model
        name cannot store it: its INSERT embeds in the database and is
        refused. A second provider is then started on the same database with
        a model name that names no model, so the server refuses every
        statement of its that embeds.

        Yields reader (the second provider), session_id, memory_id, query,
        model (the missing name), sent (one entry per statement a search of
        the reader sends: its cursor, its SQL, whether it embeds, and the
        error or the row count it ended with) and drops (the connections
        taken out of the pool meanwhile). Deletes the row afterwards.
        """
        from scripts import _common as common

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-fallback-{marker}"
        model = f"HERMES_NO_MODEL_{marker}".upper()
        query = f"harbor relay {marker}"
        settings = dict(os.environ, HERMES_ORACLE_ONNX_MODEL=model)
        plugin = common.load_plugin()
        with patch.object(plugin, "get_secret", _env_secret):
            writer, reader = (
                plugin.OracleMemoryProvider(),
                plugin.OracleMemoryProvider(),
            )
            try:
                writer.initialize(session_id)
                self.assertIsNotNone(writer._pool, writer._init_error)
                added = json.loads(
                    writer.handle_tool_call(
                        "oracle_add",
                        {
                            "content": f"The harbor relay {marker} answers on both ports."
                        },
                    )
                )
                memory_id = added.get("memory_id")
                self.assertTrue(memory_id, added)

                deadline = time.monotonic() + _TEXT_INDEX_WAIT
                while True:  # the text index syncs in the background
                    indexed = memory_id in self._reply_ids(
                        self._search_reply(writer, marker, "text", session_id)
                    )
                    if indexed or time.monotonic() >= deadline:
                        break
                    time.sleep(0.5)
                self.assertTrue(
                    indexed,
                    f"the text index did not show the row within {_TEXT_INDEX_WAIT:.0f}s",
                )
                # The same request with the model in place: both legs run, no flag.
                healthy = self._search_reply(writer, query, "hybrid", session_id)
                self.assertEqual(self._reply_ids(healthy), [memory_id], healthy)
                self.assertNotIn("degraded", healthy)

                with patch.object(
                    plugin,
                    "get_secret",
                    lambda key, default=None: settings.get(key, default),
                ):
                    reader.initialize(session_id)
                self.assertIsNotNone(reader._pool, reader._init_error)
                self.assertEqual(reader._onnx_model, model)
                # The start-up scan for rows without an embedding ran once for this
                # pool, through the first provider: the reader's missing model is
                # never asked to embed a stored row.
                self.assertIsNone(reader._backfill_scan_thread)
                self.assertFalse(reader._onnx_in_cooldown())

                sent, drops = [], []
                fetch_rows, pool = reader._fetch_rows, reader._pool
                drop = pool.drop

                def recording_fetch(cur, sql, binds, max_rows=None):
                    entry = {
                        "cursor": cur,
                        "sql": sql,
                        "embeds": "VECTOR_EMBEDDING(" in sql,
                    }
                    sent.append(entry)
                    try:
                        rows = fetch_rows(cur, sql, binds, max_rows=max_rows)
                    except Exception as e:
                        entry["error"] = str(e)
                        raise
                    entry["rows"] = len(rows)
                    return rows

                def recording_drop(conn, *args, **kwargs):
                    drops.append(conn)
                    return drop(conn, *args, **kwargs)

                with (
                    patch.object(reader, "_fetch_rows", recording_fetch),
                    patch.object(pool, "drop", recording_drop),
                ):
                    yield types.SimpleNamespace(
                        reader=reader,
                        session_id=session_id,
                        memory_id=memory_id,
                        query=query,
                        model=model,
                        sent=sent,
                        drops=drops,
                    )
            finally:
                if reader._pool is not None:
                    reader.shutdown()
                if writer._pool is not None:
                    left = self._session_rows(writer, session_id, delete=True)
                    writer.shutdown()
                    self.assertEqual(left, [])

    def test_refused_embedding_is_answered_by_the_text_leg_in_the_same_call(self):
        """#70 against a real server: the fused statement of a hybrid search
        is refused (the model it names does not exist, ORA-40284), and the
        text-only statement then runs on the same cursor and returns the row,
        flagged. The fused statement is sent once, no pooled connection is
        dropped, and the cooldown starts. The row is stored by a second,
        correctly configured provider (see _row_behind_a_missing_model)."""
        with self._row_behind_a_missing_model() as scene:
            reply = self._search_reply(
                scene.reader, scene.query, "hybrid", scene.session_id
            )
            self.assertEqual(self._reply_ids(reply), [scene.memory_id], reply)
            self.assertEqual(reply.get("count"), 1, reply)
            self.assertEqual(
                reply.get("degraded"),
                {
                    "not_run": "vector",
                    "reason": "embedding_error",
                    "code": "ORA-40284",
                    "answered_by": "text",
                },
                reply,
            )
            outcomes = [
                (e["embeds"], e.get("error", e.get("rows"))) for e in scene.sent
            ]
            self.assertEqual(len(scene.sent), 2, outcomes)
            fused, text = scene.sent
            # The fused statement: both legs, refused by the server.
            self.assertIn(
                f"VECTOR_EMBEDDING({scene.model} USING :qv AS DATA)", fused["sql"]
            )
            self.assertIn("CONTAINS(content, :q, 1) > 0", fused["sql"])
            self.assertIn("ORA-40284", fused.get("error", ""), outcomes)
            # The text leg alone, on the cursor the refusal came back on.
            self.assertFalse(text["embeds"], outcomes)
            self.assertIn("CONTAINS(content, :q, 1) > 0", text["sql"])
            self.assertIs(text["cursor"], fused["cursor"])
            self.assertEqual(text.get("rows"), 1, outcomes)
            self.assertEqual(scene.drops, [])
            self.assertTrue(scene.reader._onnx_in_cooldown())

    def test_search_after_a_refused_embedding_is_flagged_as_cooldown(self):
        """#70, the call after the refusal: inside the cooldown a hybrid
        search on the same provider sends the text-only statement and nothing
        that embeds, and returns the row flagged with the reason "cooldown".
        The row is stored by a second, correctly configured provider (see
        _row_behind_a_missing_model)."""
        with self._row_behind_a_missing_model() as scene:
            refused = self._search_reply(
                scene.reader, scene.query, "hybrid", scene.session_id
            )
            self.assertEqual(
                (refused.get("degraded") or {}).get("reason"),
                "embedding_error",
                refused,
            )
            self.assertTrue(scene.reader._onnx_in_cooldown())
            del scene.sent[:]

            reply = self._search_reply(
                scene.reader, scene.query, "hybrid", scene.session_id
            )
            self.assertEqual(self._reply_ids(reply), [scene.memory_id], reply)
            self.assertEqual(reply.get("count"), 1, reply)
            self.assertEqual(
                reply.get("degraded"),
                {"not_run": "vector", "reason": "cooldown", "answered_by": "text"},
                reply,
            )
            outcomes = [
                (e["embeds"], e.get("error", e.get("rows"))) for e in scene.sent
            ]
            self.assertEqual(outcomes, [(False, 1)])
            self.assertIn("CONTAINS(content, :q, 1) > 0", scene.sent[0]["sql"])
            self.assertEqual(scene.drops, [])
            self.assertTrue(scene.reader._onnx_in_cooldown())

    def test_memory_mirror_is_written_by_the_background_writer_in_order(self):
        """#64 on a real database: a write of the built-in memory tool is
        mirrored by the background writer. An add stores one embedded md_ row
        under the session; an add followed at once by its remove ends with
        the row gone; a replace leaves the new entry and removes the previous
        one; a remove empties the mirror. Nothing is counted as lost, and a
        tool reply carries no write-loss note. Every row is written under
        this test's own session id and its own text."""
        from scripts import _common as common

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-mirror-{marker}"
        first = f"The harbor relay {marker} keeps its log for thirty days."
        second = f"The harbor relay {marker} keeps its log for ninety days."
        brief = f"The harbor relay {marker} is restarted on Mondays."
        plugin = common.load_plugin()
        with patch.object(plugin, "get_secret", _env_secret):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)

                def mirrored():
                    """The session's rows once the writer has finished its
                    queue: text -> (id prefix, role, target, has embedding)."""
                    deadline = time.monotonic() + 60
                    while (
                        provider._write_queue.unfinished_tasks
                        and time.monotonic() < deadline
                    ):
                        time.sleep(0.1)
                    self.assertEqual(
                        provider._write_queue.unfinished_tasks,
                        0,
                        "background writes did not finish",
                    )
                    with provider._pool.acquire() as conn, conn.cursor() as cur:
                        cur.execute(
                            f"SELECT content_txt, memory_id, role, target, CASE WHEN embedding IS NULL THEN 0 ELSE 1 END "  # nosec B608
                            f"FROM {provider._table} WHERE session_id = :sid",
                            {"sid": session_id},
                        )
                        return {
                            str(text): (str(mid)[:3], role, target, has_vec)
                            for text, mid, role, target, has_vec in cur.fetchall()
                        }

                row = ("md_", "fact", "memory", 1)
                provider.on_memory_write(
                    "add", "memory", first, {"tool_name": "memory"}
                )
                self.assertEqual(mirrored(), {first: row})

                # Queued one behind the other, with no wait in between.
                provider.on_memory_write("add", "memory", brief)
                provider.on_memory_write(
                    "remove", "memory", "", {"previous_content": brief}
                )
                self.assertEqual(mirrored(), {first: row})

                provider.on_memory_write(
                    "replace", "memory", second, {"previous_content": first}
                )
                self.assertEqual(mirrored(), {second: row})

                provider.on_memory_write(
                    "remove", "memory", "", {"previous_content": second}
                )
                self.assertEqual(mirrored(), {})

                health = provider.health()
                self.assertEqual(health.get("write_failures"), 0)
                self.assertEqual(
                    health.get("write_drops"), {"background": 0, "lifecycle": 0}
                )
                reply = json.loads(
                    provider.handle_tool_call("oracle_get", {"session_id": session_id})
                )
                self.assertNotIn("write_loss", reply)
            finally:
                if provider._pool is not None:
                    left = self._session_rows(provider, session_id, delete=True)
                    provider.shutdown()
                    self.assertEqual(left, [])

    def test_a_replace_whose_delete_fails_leaves_the_previous_mirror_as_the_only_row(
        self,
    ):
        """#87 on a real database: the INSERT and the DELETE of a replace are
        one transaction. A replace whose DELETE fails on every attempt of the
        retry ladder ends with exactly one mirror row for the entry, the
        previous one, and is one failed write in the counts. That holds when
        the DELETE never reaches the database, and when it runs there and
        its answer is lost: each attempt's DELETE then finds the previous
        mirror again, because the attempt before it was rolled back. The
        session of the failed attempts goes back to the pool with nothing
        pending, and a replace that works afterwards leaves the new entry as
        the only row. Every row is written under this test's own session id
        and its own text."""
        from scripts import _common as common

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-replace-{marker}"
        first = f"The harbor relay {marker} keeps its log for thirty days."
        second = f"The harbor relay {marker} keeps its log for ninety days."
        # An error with a database code that names no broken session: the
        # connection of a failed attempt is released to the pool, not dropped.
        refused = "ORA-00060: deadlock detected while waiting for resource (raised by this test)"
        plugin = common.load_plugin()
        with (
            patch.object(plugin, "get_secret", _env_secret),
            patch.object(plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.05),
        ):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                delete = provider._delete_memory_mirror
                deleted = []

                def mirrored():
                    """The text of the session's rows once the writer has
                    finished its queue."""
                    self._settle_writer(provider)
                    with provider._pool.acquire() as conn, conn.cursor() as cur:
                        cur.execute(
                            f"SELECT content_txt FROM {provider._table} WHERE session_id = :sid",  # nosec B608
                            {"sid": session_id},
                        )
                        return sorted(str(text) for (text,) in cur.fetchall())

                def never_sent(*args, **kwargs):
                    raise RuntimeError(refused)

                def answer_lost(*args, **kwargs):
                    deleted.append(delete(*args, **kwargs))
                    raise RuntimeError(refused)

                provider.on_memory_write("add", "memory", first)
                self.assertEqual(mirrored(), [first])

                for failing, failures in ((never_sent, 1), (answer_lost, 2)):
                    with (
                        patch.object(
                            provider, "_delete_memory_mirror", side_effect=failing
                        ) as attempts,
                        self.assertLogs(plugin.logger, level="WARNING") as cm,
                    ):
                        provider.on_memory_write(
                            "replace", "memory", second, {"previous_content": first}
                        )
                        rows = mirrored()
                    self.assertEqual(rows, [first], failing.__name__)
                    self.assertEqual(
                        attempts.call_count,
                        plugin._BG_INSERT_ATTEMPTS,
                        failing.__name__,
                    )
                    reports = [
                        r.getMessage()
                        for r in cm.records
                        if "oracle memory mirror failed" in r.getMessage()
                    ]
                    self.assertEqual(len(reports), 1, reports)
                    self.assertIn(
                        "action=replace step=delete target=memory", reports[0]
                    )
                    self.assertEqual(
                        provider.health().get("write_failures"),
                        failures,
                        failing.__name__,
                    )
                self.assertEqual(deleted, [1] * plugin._BG_INSERT_ATTEMPTS)

                provider.on_memory_write(
                    "replace", "memory", second, {"previous_content": first}
                )
                self.assertEqual(mirrored(), [second])
                health = provider.health()
                self.assertEqual(health.get("write_failures"), 2)
                self.assertEqual(
                    health.get("write_drops"), {"background": 0, "lifecycle": 0}
                )
            finally:
                if provider._pool is not None:
                    left = self._session_rows(provider, session_id, delete=True)
                    provider.shutdown()
                    self.assertEqual(left, [])

    def _settle_writer(self, provider):
        """Wait until the background writer finished its queue and no replay
        of kept rows is due or running."""
        deadline = time.monotonic() + 120
        while provider._write_queue.unfinished_tasks and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertEqual(
            provider._write_queue.unfinished_tasks,
            0,
            "background writes did not finish",
        )
        self.assertTrue(
            provider._backlog_idle.wait(120), "the replay of kept rows did not finish"
        )

    def _keeper(self, plugin, provider, home, agent):
        """A provider of the same profile and scope whose start-up found no
        database: what it is asked to write is dropped, and kept in the store."""
        keeper = plugin.OracleMemoryProvider()
        keeper._hermes_home = Path(home)
        keeper._session_id = "verify-backlog-keeper"
        keeper._agent_id = agent
        keeper._scope_id, keeper._scope_bound = provider._scope_id, True
        return keeper

    def _stored(self, provider, memory_id):
        with provider._pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT session_id, agent_id, role, target, DBMS_LOB.SUBSTR(content, 400, 1), "  # nosec B608
                f"JSON_VALUE(metadata, '$.marker'), CASE WHEN embedding IS NULL THEN 0 ELSE 1 END, "
                f"created_at, CAST(SYSTIMESTAMP AS TIMESTAMP) FROM {provider._table} WHERE memory_id = :id",
                {"id": memory_id},
            )
            return cur.fetchall()

    def test_a_kept_row_is_written_again_with_the_values_it_was_kept_with(self):
        """#63 on a real database: a row that was dropped and kept in the
        local store is written by the replay that follows initialize(), on
        the background writer, with the session, agent, role, target,
        metadata, text and embed flag it was kept with, and with the time it
        was captured as its created_at -- not the replaying session's values
        and not the time of the replay. It then leaves the store, and a
        second replay stores nothing. The store is a temporary directory;
        the row is written under this test's own session id."""
        from scripts import _common as common

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-backlog-{marker}"
        replay_session = f"verify-backlog-replay-{marker}"
        memory_id = f"turn_{marker}"
        text = f"USER: when is the harbor relay {marker} restarted?\nASSISTANT: On Mondays."
        age = 2 * 86400.0
        plugin = common.load_plugin()
        with (
            patch.object(plugin, "get_secret", _env_secret),
            tempfile.TemporaryDirectory() as home,
        ):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(
                    replay_session, hermes_home=home, agent_identity=f"now-{marker}"
                )
                self.assertIsNotNone(provider._pool, provider._init_error)
                store = plugin._WriteBacklog(plugin._backlog_file(Path(home)))
                self.assertFalse(store.exists())

                keeper = self._keeper(plugin, provider, home, f"then-{marker}")
                with self.assertLogs(plugin.logger, level="WARNING") as logs:
                    keeper._queue_background_insert(
                        memory_id=memory_id,
                        session_id=session_id,
                        role="turn",
                        content=text,
                        target="memory",
                        metadata={"kind": "turn", "marker": marker},
                        embed=False,
                    )
                self.assertTrue(
                    logs.records[0].getMessage().endswith(" kept=yes"),
                    logs.records[0].getMessage(),
                )
                raw = sqlite3.connect(str(store.path))
                raw.execute("UPDATE backlog SET captured_at = captured_at - ?", (age,))
                raw.commit()
                raw.close()
                self.assertEqual(self._stored(provider, memory_id), [])

                # A session of the profile starts: the writer finds the store.
                provider.initialize(
                    replay_session, hermes_home=home, agent_identity=f"now-{marker}"
                )
                self._settle_writer(provider)
                rows = self._stored(provider, memory_id)
                self.assertEqual(len(rows), 1)
                (
                    session,
                    agent,
                    role,
                    target,
                    content,
                    kept_marker,
                    has_vec,
                    created_at,
                    db_now,
                ) = rows[0]
                self.assertEqual(
                    (session, agent, role, target, str(content), kept_marker, has_vec),
                    (session_id, f"then-{marker}", "turn", "memory", text, marker, 0),
                )
                stored_age = (db_now - created_at).total_seconds()
                self.assertGreater(stored_age, age - 300)
                self.assertLess(stored_age, age + 900)
                self.assertEqual(store.listing(), [])
                backlog = provider.health()["write_backlog"]
                self.assertEqual(
                    (
                        backlog["written_again"],
                        backlog["already_stored"],
                        backlog["waiting"],
                    ),
                    (1, 0, 0),
                )

                # Nothing is left to replay: a second pass stores nothing.
                provider._wake_backlog_replay()
                self._settle_writer(provider)
                self.assertEqual(len(self._stored(provider, memory_id)), 1)
                self.assertEqual(self._session_rows(provider, replay_session), [])
            finally:
                if provider._pool is not None:
                    left = self._session_rows(provider, session_id, delete=True)
                    left += self._session_rows(provider, replay_session, delete=True)
                    provider.shutdown()
                    self.assertEqual(left, [])

    def test_a_replay_of_a_row_already_stored_counts_as_done_and_stores_nothing_twice(
        self,
    ):
        """#63 on a real database: a kept row whose memory_id the table holds
        already is recognised from the server's own answer to the insert (the
        unique-key error, then one look by id). It counts as done and leaves
        the store; the stored row keeps its text and the table holds one row
        of that id. The store is a temporary directory; both rows carry this
        test's own session id."""
        from scripts import _common as common

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-backlog-dup-{marker}"
        memory_id = f"turn_{marker}"
        stored_text = f"The harbor relay {marker} was stored before the crash."
        kept_text = f"The harbor relay {marker} is the copy kept in the store."
        plugin = common.load_plugin()
        with (
            patch.object(plugin, "get_secret", _env_secret),
            tempfile.TemporaryDirectory() as home,
        ):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(session_id, hermes_home=home)
                self.assertIsNotNone(provider._pool, provider._init_error)
                # The insert went in, and the row stayed in the store all the
                # same: a crash between the commit and the removal.
                provider._insert(
                    memory_id=memory_id,
                    session_id=session_id,
                    role="turn",
                    content=stored_text,
                    target="memory",
                    metadata={"kind": "turn", "marker": marker},
                    embed=False,
                )
                keeper = self._keeper(plugin, provider, home, "hermes")
                with self.assertLogs(plugin.logger, level="WARNING"):
                    keeper._queue_background_insert(
                        memory_id=memory_id,
                        session_id=session_id,
                        role="turn",
                        content=kept_text,
                        target="memory",
                        metadata={"kind": "turn", "marker": marker},
                        embed=False,
                    )
                store = plugin._WriteBacklog(plugin._backlog_file(Path(home)))
                self.assertEqual([r["memory_id"] for r in store.listing()], [memory_id])

                provider.initialize(session_id, hermes_home=home)
                self._settle_writer(provider)
                rows = self._stored(provider, memory_id)
                self.assertEqual([str(r[4]) for r in rows], [stored_text])
                self.assertEqual(self._session_rows(provider, session_id), [memory_id])
                self.assertEqual(store.listing(), [])
                backlog = provider.health()["write_backlog"]
                self.assertEqual(
                    (
                        backlog["written_again"],
                        backlog["already_stored"],
                        backlog["parked"],
                    ),
                    (0, 1, 0),
                )
            finally:
                if provider._pool is not None:
                    left = self._session_rows(provider, session_id, delete=True)
                    provider.shutdown()
                    self.assertEqual(left, [])

    def test_drop_superseded_deletes_only_the_superseded_bare_id_copy(self):
        """#68 on a real database: `--relabel-profile NAME --drop-superseded`
        deletes the bare-id copy of a skill the profile stores whole under its
        own id, and leaves the default profile's skill of the same name, a
        sibling profile whose name starts with this one's, and a skill whose
        copy under the profile's id is one meta row or lacks a chunk. The dry
        run changes nothing; a second run finds nothing left to do. Host id,
        profile names and skill names carry a marker of this run, so the
        statements can match no row but the ones written here."""
        from scripts import _common as common
        from scripts import sync_skills as ss

        self.maxDiff = None
        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-relabel-{marker}"
        host, profile = f"lv{marker}", f"p{marker}"
        own, sibling = f"{host}-{profile}", f"{host}-{profile}2"
        # Compared as text only: nothing is created on disk.
        root = Path(f"/relabel-{marker}")
        own_dir = root / "profiles" / profile / "skills"
        sibling_dir = root / "profiles" / f"{profile}2" / "skills"
        default_dir = root / "skills"
        plans = [
            {"profile": profile, "old_host": host, "new_host": own, "roots": [own_dir]}
        ]

        def name(what):
            return f"{what}{marker}"

        def copy(host_id, what, where, chunks, total):
            path = str(where / name(what) / "SKILL.md")
            return [
                (f"skill:{host_id}:{name(what)}:c{i}", host_id, name(what), path, total)
                for i in chunks
            ]

        def ids(host_id, what, chunks):
            return [f"skill:{host_id}:{name(what)}:c{i}" for i in chunks]

        written = (
            # whole: under both ids, the bare-id copy has one chunk more -> the bare-id copy goes
            copy(own, "whole", own_dir, [0, 1], 2)
            + copy(host, "whole", own_dir, [0, 1, 2], 3)
            # moved: only under the bare id -> moves
            + copy(host, "moved", own_dir, [0, 1], 2)
            # dflt: the default profile's own skill of a name the profile has too -> stays
            + copy(own, "dflt", own_dir, [0], 1)
            + copy(host, "dflt", default_dir, [0], 1)
            # meta: the profile's copy is one meta row, the bare-id copy a document -> stays
            + copy(own, "meta", own_dir, [0], None)
            + copy(host, "meta", own_dir, [0, 1], 2)
            # part: the profile's copy declares two chunks and holds one -> stays
            + copy(own, "part", own_dir, [0], 2)
            + copy(host, "part", own_dir, [0, 1], 2)
            # sib: a sibling profile whose name starts with this one's -> stays
            + copy(sibling, "sib", sibling_dir, [0], 1)
            + copy(host, "sib", sibling_dir, [0], 1)
        )
        all_ids = sorted(r[0] for r in written)
        dropped = ids(host, "whole", [0, 1, 2])
        after = sorted(
            (set(all_ids) - set(dropped) - set(ids(host, "moved", [0, 1])))
            | set(ids(own, "moved", [0, 1]))
        )
        not_dropped = [
            {
                "profile": profile,
                "skill": name("meta"),
                "reason": "target_meta_only",
                "rows": 2,
            },
            {
                "profile": profile,
                "skill": name("part"),
                "reason": "target_incomplete",
                "rows": 2,
            },
        ]

        plugin = common.load_plugin()
        with patch.object(plugin, "get_secret", _env_secret):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                table = provider._table

                def stored(conn):
                    """memory_id -> (conv_ref, metadata.host) of this test's rows."""
                    with conn.cursor() as cur:
                        cur.execute(
                            f"SELECT memory_id, conv_ref, json_value(metadata, '$.host') FROM {table} "  # nosec B608
                            "WHERE session_id = :sid",
                            {"sid": session_id},
                        )
                        return {
                            str(mid): (ref, tag) for mid, ref, tag in cur.fetchall()
                        }

                with provider._pool.acquire() as conn:
                    with conn.cursor() as cur:
                        cur.executemany(
                            f"INSERT INTO {table} (memory_id, session_id, agent_id, role, content, created_at, "  # nosec B608
                            "target, metadata, content_txt, conv_ref) "
                            "VALUES (:mid, :sid, :agent, 'skill', :text, SYSTIMESTAMP, 'memory', :meta, :txt, :ref)",
                            [
                                {
                                    "mid": mid,
                                    "sid": session_id,
                                    "agent": host_id,
                                    "text": f"[skill_ingest] [skill:{skill}] {skill} {marker}",
                                    "txt": f"[skill_ingest] [skill:{skill}] {skill} {marker}",
                                    "meta": json.dumps(
                                        {
                                            "kind": "skill_ingest",
                                            "skill_name": skill,
                                            "path": path,
                                            "host": host_id,
                                            **(
                                                {}
                                                if total is None
                                                else {"total_chunks": total}
                                            ),
                                        }
                                    ),
                                    "ref": f"skill:{host_id}:{skill}",
                                }
                                for mid, host_id, skill, path, total in written
                            ],
                        )
                    conn.commit()
                    self.assertEqual(sorted(stored(conn)), all_ids)

                    # Without the flag: the collisions are listed with a hint, nothing is written.
                    plain = ss.relabel_profile_rows(conn, table, plans, dry_run=True)
                    self.assertEqual(
                        sorted(c["memory_id"] for c in plain["collisions"]),
                        sorted(
                            ids(host, "whole", [0, 1])
                            + ids(host, "meta", [0])
                            + ids(host, "part", [0])
                        ),
                    )
                    self.assertIn("--drop-superseded", plain["hint"])

                    # Dry run with the flag: the plan, and still nothing written.
                    dry = ss.relabel_profile_rows(
                        conn, table, plans, dry_run=True, drop_superseded=True
                    )
                    self.assertEqual(sorted(dry["dropped"]), dropped)
                    self.assertEqual(dry["moved_rows"], 2)
                    self.assertEqual(dry["not_dropped"], not_dropped)
                    conn.rollback()
                    self.assertEqual(sorted(stored(conn)), all_ids)

                    done = ss.relabel_profile_rows(
                        conn, table, plans, dry_run=False, drop_superseded=True
                    )
                    self.assertEqual(sorted(done["dropped"]), dropped)
                    self.assertEqual(done["dropped_rows"], 3)
                    self.assertEqual(done["dropped_skills"], {profile: [name("whole")]})
                    self.assertEqual(done["moved_rows"], 2)
                    self.assertEqual(done["moved_skills"], {profile: [name("moved")]})
                    self.assertEqual(done["not_dropped"], not_dropped)
                    self.assertEqual(
                        sorted(c["memory_id"] for c in done["collisions"]),
                        sorted(ids(host, "meta", [0]) + ids(host, "part", [0])),
                    )
                    self.assertEqual(
                        done["left_by_reason"], {"outside_roots": 2}
                    )  # dflt and sib

                    rows = stored(conn)
                    self.assertEqual(sorted(rows), after)
                    for mid in ids(own, "moved", [0, 1]):
                        self.assertEqual(
                            rows[mid], (f"skill:{own}:{name('moved')}", own)
                        )
                    for mid in (
                        ids(host, "dflt", [0])
                        + ids(host, "sib", [0])
                        + ids(host, "meta", [0, 1])
                    ):
                        self.assertEqual(rows[mid][1], host)

                    # Nothing is left to do: a second run writes nothing.
                    again = ss.relabel_profile_rows(
                        conn, table, plans, dry_run=False, drop_superseded=True
                    )
                    self.assertEqual((again["dropped"], again["moved_rows"]), ([], 0))
                    self.assertEqual(again["not_dropped"], not_dropped)
                    self.assertEqual(sorted(stored(conn)), after)
            finally:
                if provider._pool is not None:
                    mine = {
                        "sid": session_id,
                        "pfx": f"skill:{host}%",
                    }  # the marker has no LIKE wildcard
                    with provider._pool.acquire() as conn, conn.cursor() as cur:
                        cur.execute(
                            f"DELETE FROM {provider._table} WHERE session_id = :sid OR memory_id LIKE :pfx",
                            mine,
                        )  # nosec B608
                        conn.commit()
                        cur.execute(
                            f"SELECT memory_id FROM {provider._table} WHERE session_id = :sid OR memory_id LIKE :pfx",  # nosec B608
                            mine,
                        )
                        left = [str(r[0]) for r in cur.fetchall()]
                    provider.shutdown()
                    self.assertEqual(left, [])

    def test_standing_instructions_are_read_by_tag_role_and_scope(self):
        """#72 on a real database: the statement that reads a session's
        standing instructions runs, and answers with the rows oracle_add
        stored under both tags in that session's own scope, last written
        first, and with the number of such rows.

        Three sessions write: the operator, a user and a second user. They
        store rows with the tags "global" and "instruction" through
        oracle_add; the operator also stores rows with one tag or none, and
        rows of every other kind that carry both tags (a skill row, a chunk,
        a turn row, a session row, a memory-mirror row, a skill-use row).
        The operator is answered with its own rows and none of the others,
        a user with its own rule and nothing of the operator's, and a
        session without scoping with the rows of all three.

        The order is by when a row was written: a rule whose text
        oracle_update changed afterwards, so that it was embedded later than
        the rows written after it, keeps its place, and so does a row that
        only gained its tags.

        A row is shown whole or not at all. The text of a row of 2,000
        characters is not fetched; a row of 500 characters is fetched and
        left out; a row of exactly 400 characters is shown, and so is one of
        400 characters that lie outside the Basic Multilingual Plane, which
        a database may count as two each. The section ends with the number
        of rows it does not show, and a scope whose only tagged row is too
        long gets the heading and that line. The section of the system
        prompt shows the rows in the same order, escaped, under the id the
        caller chose.

        A memory scope needs a column the configured table may not have, so
        the provider creates a scratch table of this test's own, which is
        dropped again: it runs on a database of this machine only. Every
        row carries a marker of this run in its text, and only rows with the
        marker are looked at."""
        import oracledb

        sys.path.insert(0, str(Path(__file__).resolve().parent / "smoke_db"))
        import prepare_database

        from scripts import _common as common

        dsn = os.environ.get("OCI_DB_DSN", "")
        if not prepare_database.is_local_dsn(dsn):
            self.skipTest(
                "creates and drops a scratch table: runs on a database of this machine only"
            )
        self.maxDiff = None
        marker = uuid.uuid4().hex[:12]
        table = f"HERMES_S72_{marker}".upper()
        names = ("operator", "user", "other", "unscoped")
        sessions = {name: f"verify-standing-{name}-{marker}" for name in names}
        both = ["global", "instruction"]
        settings = dict(
            os.environ,
            HERMES_ORACLE_TABLE=table,
            HERMES_ORACLE_OPTIONAL_RULES="oracle_only",
        )
        plugin = common.load_plugin()
        admin = oracledb.connect(
            user=os.environ["OCI_DB_USER"],
            password=os.environ["OCI_DB_PASSWORD"],
            dsn=dsn,
        )
        providers = {}

        def start(name, mode, **kwargs):
            settings["HERMES_ORACLE_SCOPE_MODE"] = mode
            provider = providers[name] = plugin.OracleMemoryProvider()
            provider.initialize(sessions[name], **kwargs)
            self.assertIsNotNone(provider._pool, provider._init_error)
            self.assertEqual(provider._table.upper(), table)
            return provider

        def tool(provider, tool_name, **args):
            raw = provider.handle_tool_call(tool_name, args)
            try:
                return json.loads(raw)
            except ValueError:
                self.fail(f"{tool_name}: {raw}")

        def add(provider, body, **args):
            reply = tool(provider, "oracle_add", content=body, **args)
            self.assertTrue(reply.get("memory_id"), reply)
            self.assertNotIn("duplicate", reply)
            return reply["memory_id"]

        def text(what):
            return f"The harbor relay {marker}: {what}."

        def record(what, length):
            """A text of *length* characters that carries the marker."""
            return (text(what) + " ").ljust(length, "r")

        def answer(provider):
            """What the statement answers: the rows as (id as the caller sees
            it, text) in its order, and the number of rows that match. The
            text of a row that is too long to be looked at is ""."""
            rows, tagged = provider._standing_rows()
            return [(provider._show_id(mid), body) for mid, body in rows], tagged

        def section(provider):
            return [
                line
                for line in provider.system_prompt_block().splitlines()
                if line.startswith("<instruction ") and marker in line
            ]

        def last_line(provider):
            return provider.system_prompt_block().splitlines()[-1]

        try:
            with patch.object(
                plugin,
                "get_secret",
                lambda key, default=None: settings.get(key, default),
            ):
                # Every provider is started before a row is written: a start
                # may scan the table for rows without an embedding.
                operator = start("operator", "auto", platform="cli")
                user = start(
                    "user",
                    "auto",
                    platform="telegram",
                    gateway_session_key=f"relay:{marker}-a",
                )
                other = start(
                    "other",
                    "auto",
                    platform="telegram",
                    gateway_session_key=f"relay:{marker}-b",
                )
                unscoped = start("unscoped", "off", platform="cli")
                self.assertEqual(
                    (
                        operator._scope_id,
                        user._scope_id,
                        other._scope_id,
                        unscoped._scope_id,
                    ),
                    ("global", f"u:relay:{marker}-a", f"u:relay:{marker}-b", None),
                )
                for provider in providers.values():
                    scan = provider._backfill_scan_thread
                    if scan is not None:
                        scan.join(60)
                        self.assertFalse(
                            scan.is_alive(), "a start-up scan did not finish"
                        )

                # In the order of writing. The operator's rows:
                late = add(operator, text("a note that gains its tags later"))
                units = add(operator, text("answer in furlongs"), tags=both)
                operator._insert(
                    memory_id=f"fact_{marker}_old",
                    session_id=sessions["operator"],
                    role="fact",
                    content=text("use <b>plain</b> words & short sentences"),
                    target="memory",
                    # no kind, and tags in the case another tool wrote them in
                    metadata={"tags": ["Global", "INSTRUCTION"]},
                    embed=False,
                )
                named = add(
                    operator,
                    text("the operator's rule under a chosen id"),
                    memory_id=f"rule:{marker}",
                    tags=both,
                )
                exact = add(
                    operator,
                    record("a rule of exactly four hundred characters", 400),
                    tags=both,
                )
                ships = f"{marker} " + "\U0001f6a2" * (400 - len(marker) - 1)
                self.assertEqual(
                    (len(ships), len(ships.encode("utf-16-le")) // 2), (400, 787)
                )
                operator._insert(
                    memory_id=f"fact_{marker}_ships",
                    session_id=sessions["operator"],
                    role="fact",
                    content=ships,
                    target="memory",
                    metadata={"kind": "tool", "tags": both},
                    embed=False,
                )
                medium = add(
                    operator,
                    record("the record of a decision, fetched and left out", 500),
                    tags=both,
                )
                long = add(
                    operator,
                    record("a long record, whose text stays in the database", 2000),
                    tags=both,
                )
                # The first user's rule, under the id the operator chose too; the second user has a record only.
                mine = add(
                    user,
                    text("the first user's rule"),
                    memory_id=f"rule:{marker}",
                    tags=both,
                )
                theirs = add(
                    other, record("the second user's long record", 900), tags=both
                )
                self.assertEqual((named, mine), (f"rule:{marker}", f"rule:{marker}"))
                # Rows that are not standing instructions.
                add(operator, text("a fact without a tag"))
                add(operator, text("a fact tagged global only"), tags=["global"])
                add(
                    operator,
                    text("a fact tagged instruction only"),
                    tags=["instruction"],
                )
                not_rules = {
                    "skill": (f"skill:relay{marker}:rules:c0", "skill", "skill_ingest"),
                    "chunk": (f"chk_{marker}", "chunk", "chunk"),
                    "turn": (f"turn_{marker}", "turn", "turn"),
                    "session": (f"sess_{marker}", "session", "session_end"),
                    "memory mirror": (f"md_{marker}", "fact", "builtin"),
                    "skill use": (f"skill_{marker}", "fact", "skill_usage"),
                }
                for what, (memory_id, role, kind) in not_rules.items():
                    operator._insert(
                        memory_id=memory_id,
                        session_id=sessions["operator"],
                        role=role,
                        content=text(f"a {what} row that carries both tags"),
                        target="memory",
                        metadata={"kind": kind, "tags": both},
                        embed=False,
                    )
                user._insert(
                    memory_id=f"chk_{marker}_user",
                    session_id=sessions["user"],
                    role="chunk",
                    content=text("a chunk of the first user that carries both tags"),
                    target="memory",
                    metadata={"kind": "chunk", "tags": both},
                    embed=False,
                )
                # Last of all: the second row written gets a new text, so it is the
                # row embedded last, and the first row written gets its tags.
                for change in (
                    {"memory_id": units, "content": text("answer in metric units")},
                    {"memory_id": late, "tags": both},
                ):
                    self.assertEqual(
                        tool(operator, "oracle_update", **change).get("result"),
                        "updated",
                        change,
                    )
                with admin.cursor() as cur:
                    cur.execute(
                        f"SELECT COUNT(*) FROM {table} o WHERE o.memory_id = :changed AND EXISTS ("  # nosec B608
                        f"SELECT 1 FROM {table} n WHERE n.created_at > o.created_at "
                        "AND n.embedding_updated_at < o.embedding_updated_at)",
                        {"changed": units},
                    )
                    self.assertEqual(
                        cur.fetchone()[0],
                        1,
                        "no row was written later and embedded earlier",
                    )

                changed = (units, text("answer in metric units"))
                chosen = (
                    f"rule:{marker}",
                    text("the operator's rule under a chosen id"),
                )
                old = (
                    f"fact_{marker}_old",
                    text("use <b>plain</b> words & short sentences"),
                )
                tagged_later = (late, text("a note that gains its tags later"))
                fits = (exact, record("a rule of exactly four hundred characters", 400))
                double = (f"fact_{marker}_ships", ships)
                fetched = (
                    medium,
                    record("the record of a decision, fetched and left out", 500),
                )
                first_user = (f"rule:{marker}", text("the first user's rule"))

                # Last written first; the changed rule is where it was written.
                # Then the row whose text is not fetched.
                written = [fetched, double, fits, chosen, old, changed, tagged_later]
                self.assertEqual(answer(operator), (written + [(long, "")], 8))
                self.assertEqual(answer(user), ([first_user], 1))
                self.assertEqual(answer(other), ([(theirs, "")], 1))
                # Without scoping there is one scope; the user's row shows the id it is stored under.
                stored = user._store_id(f"rule:{marker}")
                self.assertNotEqual(stored, f"rule:{marker}")
                self.assertEqual(
                    answer(unscoped),
                    (
                        [(stored, first_user[1])]
                        + written
                        + [(theirs, ""), (long, "")],
                        10,
                    ),
                )

                # The section a session receives: the rows that fit, escaped.
                escaped = text(
                    "use &lt;b&gt;plain&lt;/b&gt; words &amp; short sentences"
                )
                self.assertEqual(
                    section(operator),
                    [
                        f'<instruction id="fact_{marker}_ships">{ships}</instruction>',
                        f'<instruction id="{exact}">{fits[1]}</instruction>',
                        f'<instruction id="rule:{marker}">{chosen[1]}</instruction>',
                        f'<instruction id="fact_{marker}_old">{escaped}</instruction>',
                        f'<instruction id="{units}">{changed[1]}</instruction>',
                        f'<instruction id="{late}">{tagged_later[1]}</instruction>',
                    ],
                )
                # #11: two rows are left out, so the line points to the index
                # that follows it, and the index names them by id.
                lines = operator.system_prompt_block().splitlines()
                at = lines.index(plugin._standing_more(2, indexed=True))
                self.assertEqual(
                    (lines[at + 1], lines[at + 2], last_line(operator)),
                    (
                        plugin._STANDING_INDEX_INTRO,
                        plugin._STANDING_INDEX_OPEN,
                        plugin._STANDING_INDEX_CLOSE,
                    ),
                )
                index = "\n".join(lines[at + 3 : -1])
                for left_out in (medium, long):
                    self.assertIn(left_out, index)
                self.assertIn(f"rule: {marker}", index)
                # Every row of the user is shown: no line after it.
                self.assertEqual(
                    section(user),
                    [f'<instruction id="rule:{marker}">{first_user[1]}</instruction>'],
                )
                self.assertEqual(last_line(user), section(user)[0])
                for provider in (operator, user):
                    self.assertIn(
                        plugin._STANDING_HEADING, provider.system_prompt_block()
                    )
                # The second user's only tagged row is too long: the heading and the line.
                self.assertEqual(section(other), [])
                self.assertEqual(
                    other.system_prompt_block()
                    .split("\n\n" + plugin._STANDING_HEADING + "\n", 1)[1]
                    .splitlines(),
                    [
                        plugin._standing_more(1, indexed=True),
                        plugin._STANDING_INDEX_INTRO,
                        plugin._STANDING_INDEX_OPEN,
                        f"{plugin._STANDING_INDEX_NO_GROUP}: {theirs}",
                        plugin._STANDING_INDEX_CLOSE,
                    ],
                    other.system_prompt_block()[-600:],
                )

                # #11: a row keeps its scope through a delete and a restore,
                # whoever does them. The session without scoping deletes the
                # second user's row and restores it: it comes back as that
                # user's, and no other user reads it.
                held = theirs  # an id the provider made is held as it is
                scope_of = (
                    f"SELECT scope_id FROM {table} WHERE memory_id = :m"  # nosec B608
                )
                self.assertEqual(
                    tool(unscoped, "oracle_delete", memory_id=held)["restorable_days"],
                    30,
                )
                self.assertEqual(
                    tool(other, "oracle_get", memory_id=theirs)["count"], 0
                )
                self.assertEqual(
                    tool(unscoped, "oracle_delete", memory_id=held, restore=True)[
                        "result"
                    ],
                    "restored",
                )
                with admin.cursor() as cur:
                    cur.execute(scope_of, {"m": held})
                    self.assertEqual(cur.fetchone()[0], f"u:relay:{marker}-b")
                self.assertEqual(
                    tool(other, "oracle_get", memory_id=theirs)["count"], 1
                )
                self.assertEqual(tool(user, "oracle_get", memory_id=theirs)["count"], 0)
                # A user deletes and restores its own row; the operator's row
                # of the same name is not touched, and the user's trash is its own.
                tool(user, "oracle_delete", memory_id=f"rule:{marker}")
                self.assertEqual(
                    tool(operator, "oracle_get", memory_id=f"rule:{marker}")["count"], 1
                )
                self.assertEqual(
                    tool(other, "oracle_get", memory_id=f"rule:{marker}", deleted=True)[
                        "count"
                    ],
                    0,
                )
                self.assertEqual(
                    tool(user, "oracle_get", memory_id=f"rule:{marker}", deleted=True)[
                        "count"
                    ],
                    1,
                )
                self.assertEqual(
                    tool(
                        user, "oracle_delete", memory_id=f"rule:{marker}", restore=True
                    )["result"],
                    "restored",
                )
                with admin.cursor() as cur:
                    cur.execute(scope_of, {"m": user._store_id(f"rule:{marker}")})
                    self.assertEqual(cur.fetchone()[0], f"u:relay:{marker}-a")
        finally:
            for provider in providers.values():
                if provider._pool is not None:
                    provider.shutdown()
            left = 0  # nothing to leave behind when the table was never created
            with admin.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*) FROM user_tables WHERE table_name = :t",
                    {"t": table},
                )
                if cur.fetchone()[0]:
                    cur.execute(
                        f"DELETE FROM {table} WHERE session_id IN (:s0, :s1, :s2, :s3)",  # nosec B608
                        {f"s{i}": sessions[name] for i, name in enumerate(names)},
                    )
                    admin.commit()
                    cur.execute(f"SELECT COUNT(*) FROM {table}")  # nosec B608
                    left = cur.fetchone()[0]
                    cur.execute(f"DROP TABLE {table} PURGE")
                    self._drop_side_tables(plugin, cur, table)
                cur.execute(
                    "SELECT COUNT(*) FROM user_tables WHERE table_name = :t",
                    {"t": table},
                )
                still_there = cur.fetchone()[0]
            admin.close()
            self.assertEqual((left, still_there), (0, 0))

    @contextlib.contextmanager
    def _recorded_bootstrap(self, plugin):
        """Makes the next initialize() run the schema bootstrap itself and
        records it. A provider takes the result of the bootstrap an earlier
        provider of this process ran; those results are forgotten here (and
        again afterwards), so the start is that of the first provider of a
        new process.

        Yields sent (one (statement, answer) for every bootstrap statement
        handed to _run_ddl; the answer is "" when it ran or its object was
        already there, else the first line of the error), columns and indexes
        (what each read of the data dictionary listed, in order)."""
        provider_class = plugin.OracleMemoryProvider
        run_ddl, read_columns, index_rows = (
            provider_class._run_ddl,
            provider_class._read_columns,
            provider_class._index_rows,
        )
        seen = types.SimpleNamespace(sent=[], columns=[], indexes=[])

        def recording_run_ddl(cur, sql):
            answer = run_ddl(cur, sql)
            seen.sent.append((sql, answer))
            return answer

        def recording_read_columns(provider, cur):
            listed = read_columns(provider, cur)
            seen.columns.append(dict(listed))
            return listed

        def recording_index_rows(provider, cur):
            listed = index_rows(provider, cur)
            seen.indexes.append(list(listed))
            return listed

        def forget():
            with plugin._POOL_REGISTRY_LOCK:
                plugin._SCHEMA_BOOTSTRAPS.clear()

        forget()
        try:
            with (
                patch.object(
                    provider_class, "_run_ddl", staticmethod(recording_run_ddl)
                ),
                patch.object(provider_class, "_read_columns", recording_read_columns),
                patch.object(provider_class, "_index_rows", recording_index_rows),
            ):
                yield seen
        finally:
            forget()

    @staticmethod
    def _index_statements_for(plugin, table, rows):
        """The index statements of the bootstrap whose index is not in *rows*,
        the table's index rows as the data dictionary listed them."""
        missing = []
        if not any(r[1] == "DOMAIN" and str(r[5]).upper() == "CONTENT" for r in rows):
            missing.append(
                plugin.TEXT_INDEX_DDL.format(
                    index_name=f"{table}_TXT_IDX", table_name=table
                )
            )
        if not any(r[1] == "VECTOR" for r in rows):
            missing.append(
                plugin.VECTOR_INDEX_DDL.format(
                    index_name=f"{table}_VEC_IDX", table_name=table
                )
            )
        return missing

    def _assert_sent(self, plugin, sent, expected):
        """The bootstrap sent exactly the statements *expected*, in that
        order. One goes out a second time only after it lost a lock or DDL
        race (the one retry). Returns the answers that were such a race."""
        statements = [sql for sql, _ in sent]
        races = [
            answer
            for _, answer in sent
            if any(code in answer for code in plugin._DDL_RACE_CODES)
        ]
        self.assertEqual(list(dict.fromkeys(statements)), expected, sent)
        self.assertLessEqual(len(statements) - len(expected), len(races), sent)
        return races

    def _stores_and_finds(self, provider, session_id, fact):
        """The provider stores *fact* and reads it back by id and by a vector search."""
        added = json.loads(provider.handle_tool_call("oracle_add", {"content": fact}))
        memory_id = added.get("memory_id")
        self.assertTrue(memory_id, added)
        got = json.loads(
            provider.handle_tool_call("oracle_get", {"memory_id": memory_id})
        )
        self.assertEqual(
            [r.get("content") for r in got.get("results") or []], [fact], got
        )
        found = self._search_reply(provider, fact, "vector", session_id)
        self.assertEqual(self._reply_ids(found), [memory_id], found)
        self.assertEqual(self._session_rows(provider, session_id), [memory_id])

    def test_start_on_a_bootstrapped_schema_sends_only_what_is_missing(self):
        """#76 on a real database. The schema is bootstrapped already, so a
        start that runs the bootstrap itself finds every column of the DDL in
        the data dictionary and sends no CREATE TABLE and no ALTER TABLE:
        before, it sent the whole sequence of thirteen statements. The only
        statements left are those for an index the dictionary does not list.
        On a database without a vector pool that is the vector index, which
        is refused on every start, as before; with every index in place the
        start sends nothing. The provider stores and finds a row afterwards."""
        from scripts import _common as common

        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-noddl-{marker}"
        plugin = common.load_plugin()
        with (
            patch.object(plugin, "get_secret", _env_secret),
            self._recorded_bootstrap(plugin) as seen,
        ):
            provider = plugin.OracleMemoryProvider()
            try:
                provider.initialize(session_id)
                self.assertIsNotNone(provider._pool, provider._init_error)
                self.assertTrue(
                    seen.columns, "this initialize() did not run the schema bootstrap"
                )
                table = provider._table.upper()
                declared = {
                    name.upper()
                    for name in re.findall(r"(?m)^\s+(\w+)\s", plugin.TABLE_DDL)
                }
                self.assertEqual(len(declared), 16)
                self.assertEqual(
                    sorted(declared - set(seen.columns[0])),
                    [],
                    "the dictionary does not list the table",
                )

                expected = []
                if provider._schema_policy != "REQUIRE_EXISTING":
                    expected = self._index_statements_for(
                        plugin, table, seen.indexes[0]
                    )
                self._assert_sent(plugin, seen.sent, expected)
                self.assertEqual(
                    [
                        sql
                        for sql, _ in seen.sent
                        if re.match(r"\s*(CREATE\s+TABLE|ALTER|DROP)\b", sql, re.I)
                    ],
                    [],
                    seen.sent,
                )
                # A statement is sent for a missing index only, and health() names that index.
                reported = provider.health()["schema_warnings"]
                for statement in expected:
                    kind = (
                        "vector index"
                        if "VECTOR INDEX" in statement
                        else "Oracle Text index"
                    )
                    if not any(
                        sql == statement and not answer for sql, answer in seen.sent
                    ):  # not created now either
                        self.assertTrue(
                            any(f"no {kind} on {table}." in w for w in reported),
                            (statement, reported),
                        )
                self.assertFalse(
                    [w for w in reported if w.startswith("creating the ")], reported
                )

                self._stores_and_finds(
                    provider,
                    session_id,
                    f"The harbor relay {marker} needed no schema statement.",
                )
            finally:
                if provider._pool is not None:
                    left = self._session_rows(provider, session_id, delete=True)
                    provider.shutdown()
                    self.assertEqual(left, [])

    def test_table_the_dictionary_does_not_list_gets_the_whole_sequence(self):
        """#76, the other case, on a real database: when the data dictionary
        lists no column for the table, the start sends the whole bootstrap
        sequence, as every start did before, and the database answers
        "already there" for all that exists. The column query is made to
        return no row here, which is what a table of another schema behind a
        synonym gives. health() and the column widths come out as on a start
        that read the dictionary, and the provider stores and finds a row.
        The thirteen statements change nothing on a bootstrapped table; all
        the same this runs on a database of this machine only."""
        sys.path.insert(0, str(Path(__file__).resolve().parent / "smoke_db"))
        import prepare_database

        from scripts import _common as common

        if not prepare_database.is_local_dsn(os.environ.get("OCI_DB_DSN", "")):
            self.skipTest(
                "sends the whole bootstrap sequence at the table: runs on a database of this machine only"
            )
        marker = uuid.uuid4().hex[:12]
        session_id = f"verify-unlisted-{marker}"
        plugin = common.load_plugin()
        with patch.object(plugin, "get_secret", _env_secret):
            looked, unlisted = (
                plugin.OracleMemoryProvider(),
                plugin.OracleMemoryProvider(),
            )
            try:
                with self._recorded_bootstrap(plugin) as first:
                    looked.initialize(session_id)
                self.assertIsNotNone(looked._pool, looked._init_error)
                if (
                    looked._schema_policy == "REQUIRE_EXISTING"
                    or looked._scope_id is not None
                ):
                    self.skipTest(
                        "counts the statements of a start that may run DDL and binds no scope"
                    )
                table = looked._table.upper()
                missing = self._index_statements_for(plugin, table, first.indexes[0])
                races = self._assert_sent(plugin, first.sent, missing)

                with (
                    self._recorded_bootstrap(plugin) as second,
                    patch.object(
                        plugin,
                        "_COLUMN_WIDTH_SQL",
                        plugin._COLUMN_WIDTH_SQL + " AND 1 = 0",
                    ),
                ):
                    unlisted.initialize(session_id)
                self.assertIsNotNone(unlisted._pool, unlisted._init_error)
                self.assertEqual(second.columns[0], {})
                whole = [
                    plugin.TABLE_DDL.format(table_name=table),
                    plugin.TEXT_INDEX_DDL.format(
                        index_name=f"{table}_TXT_IDX", table_name=table
                    ),
                    plugin.VECTOR_INDEX_DDL.format(
                        index_name=f"{table}_VEC_IDX", table_name=table
                    ),
                ] + [
                    f"ALTER TABLE {table} ADD ({column} {definition})"
                    for column, definition in plugin._UPGRADE_COLUMNS
                ]
                self.assertEqual(len(whole), 13)
                races += self._assert_sent(plugin, second.sent, whole)
                # What exists is answered "already there"; only a missing index can be refused.
                refused = [
                    (sql, answer)
                    for sql, answer in second.sent
                    if answer and answer not in races
                ]
                self.assertEqual(
                    [sql for sql, _ in refused if sql not in missing], [], refused
                )

                if not races:  # a lost race is reported by the start it happened in
                    self.assertEqual(
                        unlisted.health()["schema_warnings"],
                        looked.health()["schema_warnings"],
                    )
                self.assertEqual(
                    unlisted.health()["vector_index"], looked.health()["vector_index"]
                )
                declared = looked._ddl_widths()
                self.assertEqual(
                    {c: unlisted._column_widths.get(c) for c in declared},
                    {c: looked._column_widths.get(c) for c in declared},
                )

                self._stores_and_finds(
                    unlisted,
                    session_id,
                    f"The harbor relay {marker} answered every statement.",
                )
            finally:
                left = None
                for provider in (unlisted, looked):
                    if provider._pool is not None:
                        if left is None:
                            left = self._session_rows(provider, session_id, delete=True)
                        provider.shutdown()
                if left is not None:
                    self.assertEqual(left, [])


class TestIssue11Live(unittest.TestCase):
    """#11 on a real database: the trash and restore, supersedes, the
    unchanged check and append, and a long row in several windows. Every
    test removes its rows, from the memory table and from the trash."""

    def setUp(self):
        if os.environ.get("HERMES_ORACLE_LIVE_TESTS") != "1":
            self.skipTest(_SKIP)
        from scripts import _common as common

        self.plugin = common.load_plugin()
        self.marker = uuid.uuid4().hex[:12]
        self.session_id = f"verify-11-{self.marker}"
        patcher = patch.object(self.plugin, "get_secret", _env_secret)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.provider = self.plugin.OracleMemoryProvider()
        self.provider.initialize(self.session_id)
        self.addCleanup(self._clean_up)
        self.assertIsNotNone(self.provider._pool, self.provider._init_error)

    def _clean_up(self):
        p = self.provider
        if p._pool is None:
            return
        with p._pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM {p._table} WHERE session_id = :sid",  # nosec B608
                {"sid": self.session_id},
            )
            if p._trash_state == "ok":
                cur.execute(
                    f"DELETE FROM {p._trash_table()} WHERE session_id = :sid "  # nosec B608
                    "OR deleted_session = :sid",
                    {"sid": self.session_id},
                )
            conn.commit()
        p.shutdown()

    def _call(self, tool, **args):
        return json.loads(self.provider.handle_tool_call(tool, args))

    def _sql(self, sql, binds=None, fetch=True):
        with self.provider._pool.acquire() as conn, conn.cursor() as cur:
            cur.execute(sql, binds or {})
            rows = cur.fetchall() if fetch else None
            conn.commit()
        return rows

    def _parts(self, mid):
        """(parts that count, parts of an older text) of row *mid*."""
        p = self.provider
        return self._sql(
            f"SELECT NVL(SUM(CASE WHEN m.memory_id IS NOT NULL THEN 1 ELSE 0 END), 0), "  # nosec B608
            f"NVL(SUM(CASE WHEN m.memory_id IS NULL THEN 1 ELSE 0 END), 0) FROM {p._parts_table()} x "
            f"LEFT JOIN {p._table} m ON m.memory_id = x.memory_id "
            "AND COALESCE(m.embedding_updated_at, m.created_at) = x.row_stamp "
            "WHERE x.memory_id = :mid",
            {"mid": mid},
        )[0]

    def test_a_deleted_row_is_kept_and_comes_back_as_it_was(self):
        mid = f"verify11:{self.marker}:kept"
        text = f"The harbor relay {self.marker} is restarted on Sundays."
        added = self._call(
            "oracle_add", content=text, memory_id=mid, tags=["verify", "project:harbor"]
        )
        self.assertTrue(added.get("confirmed"), added)
        before = self._call("oracle_get", memory_id=mid)["results"][0]

        deleted = self._call("oracle_delete", memory_id=mid)
        self.assertEqual(deleted["result"], "deleted")
        self.assertEqual(deleted["restorable_days"], 30)
        self.assertEqual(self.provider._trash_state, "ok")
        self.assertEqual(self._call("oracle_get", memory_id=mid)["count"], 0)
        found = self._call(
            "oracle_search", query=text, mode="vector", session_id=self.session_id
        )
        self.assertNotIn(mid, [r["memory_id"] for r in found.get("results") or []])

        in_trash = self._call("oracle_get", memory_id=mid, deleted=True)
        self.assertEqual(in_trash["count"], 1, in_trash)
        copy = in_trash["results"][0]
        self.assertEqual(copy["content"], text)
        self.assertEqual(copy["deleted_by"], self.session_id)
        self.assertTrue(copy["deleted_at"])

        restored = self._call("oracle_delete", memory_id=mid, restore=True)
        self.assertEqual(restored, {"result": "restored", "memory_id": mid})
        after = self._call("oracle_get", memory_id=mid)["results"][0]
        self.assertEqual(after, before)
        self.assertEqual(
            self._call("oracle_get", memory_id=mid, deleted=True)["count"], 0
        )
        # its vector came back with it
        self.assertEqual(
            self._sql(
                f"SELECT COUNT(*) FROM {self.provider._table} WHERE memory_id = :m "  # nosec B608
                "AND embedding IS NOT NULL",
                {"m": mid},
            )[0][0],
            1,
        )

        # an id that is stored again is not overwritten by a restore
        self._call("oracle_delete", memory_id=mid)
        self._call("oracle_add", content="Another fact under the id.", memory_id=mid)
        refused = self.provider.handle_tool_call(
            "oracle_delete", {"memory_id": mid, "restore": True}
        )
        self.assertIn("is stored again under the same id", refused)
        self.assertEqual(
            self._call("oracle_get", memory_id=mid)["results"][0]["content"],
            "Another fact under the id.",
        )

    def test_a_staging_row_deleted_with_no_final_row_is_warned_about(self):
        staged = f"wal_{self.marker}_relay"
        text = f"The relay {self.marker} is restarted at 03:00."
        self._call(
            "oracle_add", content=text, memory_id=staged, tags=["pending", "wal"]
        )
        lost = self._call("oracle_delete", memory_id=staged)
        self.assertIn("no other row holds its text", lost["warning"])
        self.assertIn(
            f"oracle_delete(memory_id='{staged}', restore=true)", lost["warning"]
        )
        self.assertEqual(
            self._call("oracle_delete", memory_id=staged, restore=True)["result"],
            "restored",
        )
        # with the final row stored, the staging row goes without a word
        self._call("oracle_add", content=text, tags=["verify"])
        done = self._call("oracle_delete", memory_id=staged)
        self.assertEqual(done["result"], "deleted")
        self.assertNotIn("warning", done)

    def test_a_purged_session_comes_back_by_session_and_by_who_deleted_it(self):
        ids = self._call(
            "oracle_add",
            facts=[f"Purge fact {self.marker} number {i}." for i in range(3)],
        )["memory_ids"]
        count = self._call("oracle_delete", session_id=self.session_id, dry_run=True)[
            "would_delete"
        ]
        self.assertGreaterEqual(count, 3)
        purged = self._call("oracle_delete", session_id=self.session_id)
        self.assertEqual(purged["deleted_count"], count)
        self.assertEqual(purged["restorable_days"], 30)
        self.assertEqual(self._call("oracle_get", memory_ids=ids)["count"], 0)

        dry = self._call(
            "oracle_delete", session_id=self.session_id, restore=True, dry_run=True
        )
        self.assertEqual(dry, {"result": "dry_run", "would_restore": count})
        self.assertEqual(self._call("oracle_get", memory_ids=ids)["count"], 0)
        back = self._call("oracle_delete", session_id=self.session_id, restore=True)
        self.assertEqual(back, {"result": "restored", "restored_count": count})
        self.assertEqual(self._call("oracle_get", memory_ids=ids)["count"], 3)

        self._call("oracle_delete", memory_id=ids[0])
        self._call("oracle_delete", memory_id=ids[1])
        by = self._call("oracle_delete", deleted_by=self.session_id, restore=True)
        self.assertEqual(by, {"result": "restored", "restored_count": 2})
        self.assertEqual(self._call("oracle_get", memory_ids=ids)["count"], 3)

    def test_supersedes_marks_the_older_row_and_recall_leaves_it_out(self):
        old = self._call(
            "oracle_add",
            content=f"The relay {self.marker} restarts on Sundays.",
            tags=["verify"],
        )
        new = self._call(
            "oracle_add",
            content=f"The relay {self.marker} restarts nightly at 03:00.",
            tags=["verify"],
            supersedes=[old["memory_id"], "fact_that_is_not_there"],
        )
        self.assertEqual(new["superseded"], [old["memory_id"]])
        self.assertEqual(new["supersedes_not_found"], ["fact_that_is_not_there"])
        row = self._call("oracle_get", memory_id=old["memory_id"])["results"][0]
        self.assertEqual(row["tags"], ["verify", "superseded"])
        self.assertEqual(row["superseded_by"], new["memory_id"])
        self.assertIn("Sundays", row["content"])

    def test_the_unchanged_check_and_append_compare_stamps_in_the_database(self):
        mid = f"verify11:{self.marker}:handoff"
        self._call("oracle_add", content="State one.", memory_id=mid)
        first = self._call("oracle_get", memory_id=mid)["results"][0]["updated_at"]
        time.sleep(0.05)
        second = self._call(
            "oracle_update",
            memory_id=mid,
            content="State two.",
            if_unchanged_since=first,
        )
        self.assertEqual(second["result"], "updated", second)
        self.assertNotEqual(second["updated_at"], first)
        self.assertEqual(
            second["updated_at"],
            self._call("oracle_get", memory_id=mid)["results"][0]["updated_at"],
        )
        # the stamp of the first read no longer matches: nothing is written
        stale = self.provider.handle_tool_call(
            "oracle_update",
            {"memory_id": mid, "content": "Lost update.", "if_unchanged_since": first},
        )
        self.assertIn("changed since you read it", stale)
        self.assertEqual(
            self._call("oracle_get", memory_id=mid)["results"][0]["content"],
            "State two.",
        )
        time.sleep(0.05)
        appended = self._call("oracle_update", memory_id=mid, append="Step three done.")
        self.assertEqual(appended["result"], "appended", appended)
        row = self._call("oracle_get", memory_id=mid)["results"][0]
        self.assertEqual(row["content"], "State two.\n\nStep three done.")
        self.assertEqual(appended["chars"], len(row["content"]))
        self.assertEqual(appended["updated_at"], row["updated_at"])
        # a tags-only update leaves the stamp, so the check still passes
        self._call("oracle_update", memory_id=mid, tags=["verify"])
        again = self._call(
            "oracle_update",
            memory_id=mid,
            append="Step four.",
            if_unchanged_since=appended["updated_at"],
        )
        self.assertEqual(again["result"], "appended", again)

    def test_a_long_row_is_found_by_a_later_window(self):
        p, plugin = self.provider, self.plugin
        windows = p._parts_windows()
        if windows <= 1:
            self.skipTest(
                "this database has no parts table (REQUIRE_EXISTING, or embed_parts=1)"
            )
        win = plugin._EMBED_TEXT_CHARS
        mid = f"verify11:{self.marker}:long"
        # surrogate pairs across a window boundary: the cut is made in Python
        text = (
            ("harbor relay notes. " * (win // 20))
            + ("\U0001f6a2" * 40)
            + (" tide table entry." * (win // 9))
        )
        expected = len(plugin._part_starts(len(text), windows))
        self.assertGreaterEqual(expected, 2)
        added = self._call("oracle_add", content=text, memory_id=mid, tags=["verify"])
        self.assertNotIn(plugin._EMBED_WINDOW_FIELD, added)
        self.assertEqual(self._parts(mid), (expected, 0))

        def score():
            found = self._call(
                "oracle_search",
                query="tide table entry",
                mode="vector",
                session_id=self.session_id,
                top_k=5,
            )
            hit = [r for r in found.get("results") or [] if r["memory_id"] == mid]
            self.assertEqual(len(hit), 1, found)  # one row, however many windows match
            return hit[0]["score"]

        # Move the row's own vector away from every query, leaving its stamp:
        # the row is then found by its later windows alone.
        vec = self._sql(
            f"SELECT embedding FROM {p._table} WHERE memory_id = :m",
            {"m": mid},  # nosec B608
        )[0][0]
        import array

        self._sql(
            f"UPDATE {p._table} SET embedding = :v WHERE memory_id = :m",  # nosec B608
            {"v": array.array("f", [-x for x in vec]), "m": mid},
            fetch=False,
        )
        with_parts = score()
        self.assertEqual(self._parts(mid), (expected, 0))
        self._sql(
            f"DELETE FROM {p._parts_table()} WHERE memory_id = :m",
            {"m": mid},
            fetch=False,  # nosec B608
        )
        without_parts = score()
        self.assertGreater(with_parts, without_parts)

        # A rewrite by a version that knows no parts moves the stamp: what
        # parts the row had are read by nobody. This provider writes new ones.
        self.assertIs(p._write_parts(mid), True)
        self._sql(
            f"UPDATE {p._table} SET content = :c, embedding_updated_at = SYSTIMESTAMP "  # nosec B608
            "WHERE memory_id = :m",
            {"c": text + " One more line.", "m": mid},
            fetch=False,
        )
        self.assertEqual(self._parts(mid), (0, expected))
        updated = self._call(
            "oracle_update", memory_id=mid, content=text + " Rewritten."
        )
        self.assertNotIn(plugin._EMBED_WINDOW_FIELD, updated)
        counted = len(plugin._part_starts(len(text + " Rewritten."), windows))
        self.assertEqual(self._parts(mid), (counted, 0))
        self._call("oracle_update", memory_id=mid, tags=["verify", "kept"])
        self.assertEqual(self._parts(mid), (counted, 0))  # tags do not move the stamp

        # past the cap the reply says how much no vector covers
        reach = plugin._windows_cover(10**9, windows)
        capped = self._call("oracle_update", memory_id=mid, content="z" * (reach + 300))
        self.assertIn(
            "the last 300 are not covered", capped[plugin._EMBED_WINDOW_FIELD]
        )
        self.assertEqual(self._parts(mid), (windows - 1, 0))

        # the parts go with the row, and come back with it
        self._call("oracle_delete", memory_id=mid)
        self.assertEqual(self._parts(mid), (0, 0))
        self._call("oracle_delete", memory_id=mid, restore=True)
        self.assertEqual(self._parts(mid), (windows - 1, 0))

        # an appended row gets the windows of its new text
        self._call("oracle_update", memory_id=mid, content=text)
        grown = self._call("oracle_update", memory_id=mid, append="x" * win)
        self.assertEqual(
            self._parts(mid), (len(plugin._part_starts(grown["chars"], windows)), 0)
        )


class TestOperatorScriptsLive(unittest.TestCase):
    """#73: the two scripts an operator runs from a shell, started as an
    operator starts them (a process of their own, the settings in the
    environment), against a real database."""

    REPO = Path(__file__).resolve().parent.parent

    def setUp(self):
        if os.environ.get("HERMES_ORACLE_LIVE_TESTS") != "1":
            self.skipTest(_SKIP)

    def _run(self, home, script, *args, extra=None):
        import subprocess

        env = dict(os.environ, HERMES_HOME=home, PYTHONDONTWRITEBYTECODE="1")
        env.update(extra or {})
        proc = subprocess.run(
            [sys.executable, str(self.REPO / "scripts" / script), *args],
            env=env,
            cwd=home,
            capture_output=True,
            text=True,
            timeout=300,
        )
        self.assertNotIn(
            os.environ["OCI_DB_PASSWORD"],
            proc.stdout + proc.stderr,
            f"{script} printed the password",
        )
        return proc

    def test_doctor_reaches_the_database(self):
        """The connection probe passes and no problem is found. This job runs
        the doctor with an interpreter that has no Hermes, so the toolset
        state is not looked at: the result asserted is the one of that case
        (INCOMPLETE, exit 3), on purpose, and never OK."""
        import importlib.util

        with tempfile.TemporaryDirectory() as home:
            proc = self._run(home, "doctor.py")
        out = proc.stdout
        self.assertNotIn(
            os.environ["OCI_DB_DSN"],
            out + proc.stderr,
            "the doctor printed the connect string",
        )
        self.assertIn("\nprobe: SELECT 1 ok\n", out, out + proc.stderr)
        self.assertNotIn("PROBLEM", proc.stderr)
        self.assertRegex(out, r"(?m)^optional rules in force: ")
        verdict = out.rstrip("\n").splitlines()[-1]
        if importlib.util.find_spec("hermes_cli") is None:
            self.assertRegex(out, r"(?m)^hermes configuration: NOT READ")
            self.assertTrue(
                verdict.startswith("doctor: INCOMPLETE: not checked: "), verdict
            )
            self.assertNotIn("doctor: OK", out)
            self.assertEqual(proc.returncode, 3, out + proc.stderr)
        else:  # an interpreter with Hermes reads the configuration of the scratch home
            self.assertNotEqual(proc.returncode, 3, out + proc.stderr)

    def test_memory_cli_adds_reads_and_deletes_one_row(self):
        memory_id = f"cli-live-{uuid.uuid4().hex[:16]}"
        text = f"The quay crane {memory_id} was inspected."
        with tempfile.TemporaryDirectory() as home:
            try:
                added = self._run(
                    home,
                    "memory_cli.py",
                    "add",
                    text,
                    "--memory-id",
                    memory_id,
                    "--tags",
                    "cli-live",
                )
                self.assertEqual(added.returncode, 0, added.stdout + added.stderr)
                self.assertNotIn("error", json.loads(added.stdout))

                read = self._run(home, "memory_cli.py", "get", "--memory-id", memory_id)
                self.assertEqual(read.returncode, 0, read.stdout + read.stderr)
                got = json.loads(read.stdout)
                self.assertEqual(got["count"], 1, got)
                self.assertEqual(got["results"][0]["memory_id"], memory_id)
                self.assertIn(text, json.dumps(got["results"][0]))

                by_tag = self._run(
                    home, "memory_cli.py", "get", "--tags", "cli-live", "--limit", "50"
                )
                self.assertEqual(by_tag.returncode, 0, by_tag.stdout + by_tag.stderr)
                self.assertIn(
                    memory_id,
                    [row["memory_id"] for row in json.loads(by_tag.stdout)["results"]],
                )

                deleted = self._run(
                    home, "memory_cli.py", "get", "--memory-id", memory_id, "--delete"
                )
                self.assertEqual(deleted.returncode, 0, deleted.stdout + deleted.stderr)

                gone = self._run(home, "memory_cli.py", "get", "--memory-id", memory_id)
                self.assertEqual(gone.returncode, 0, gone.stdout + gone.stderr)
                self.assertEqual(json.loads(gone.stdout)["count"], 0)

                again = self._run(
                    home, "memory_cli.py", "get", "--memory-id", memory_id, "--delete"
                )
                self.assertEqual(again.returncode, 1, again.stdout + again.stderr)
                self.assertIn("error", json.loads(again.stdout))
            finally:
                self._run(
                    home, "memory_cli.py", "get", "--memory-id", memory_id, "--delete"
                )

    def test_reembed_parts_embeds_the_windows_of_a_row_stored_before(self):
        """#11: a long row that has no parts -- a row stored before 1.1.501,
        or rewritten by an older plugin on another host -- gets them from
        `reembed_embeddings.py --mode parts`. A dry run counts and writes
        nothing, and a second run finds nothing left to do."""
        import oracledb

        from scripts import _common as common

        plugin = common.load_plugin()
        memory_id = f"cli-parts-{uuid.uuid4().hex[:16]}"
        text = (
            f"The quay crane {memory_id} log. "
            + "Bearing inspected and greased. " * 150
        )
        expected = len(plugin._part_starts(len(text), plugin._EMBED_PARTS_DEFAULT))
        self.assertGreaterEqual(expected, 2)
        table = os.environ.get("HERMES_ORACLE_TABLE") or "HERMES_AGENT_MEMORY"
        parts_table = f"{table}{plugin._PARTS_SUFFIX}"
        admin = oracledb.connect(
            user=os.environ["OCI_DB_USER"],
            password=os.environ["OCI_DB_PASSWORD"],
            dsn=os.environ["OCI_DB_DSN"],
        )

        def parts():
            with admin.cursor() as cur:
                cur.execute(
                    f"SELECT COUNT(*) FROM {parts_table} WHERE memory_id = :m",  # nosec B608
                    {"m": memory_id},
                )
                return cur.fetchone()[0]

        with tempfile.TemporaryDirectory() as home:
            try:
                added = self._run(
                    home, "memory_cli.py", "add", text, "--memory-id", memory_id
                )
                self.assertEqual(added.returncode, 0, added.stdout + added.stderr)
                self.assertEqual(parts(), expected)  # the provider wrote them
                with admin.cursor() as cur:  # as a row stored before would be
                    cur.execute(
                        f"DELETE FROM {parts_table} WHERE memory_id = :m",  # nosec B608
                        {"m": memory_id},
                    )
                admin.commit()

                dry = self._run(
                    home, "reembed_embeddings.py", "--mode", "parts", "--dry-run"
                )
                self.assertEqual(dry.returncode, 0, dry.stdout + dry.stderr)
                self.assertRegex(
                    dry.stderr, r"parts: [1-9]\d* long row\(s\) to embed in"
                )
                self.assertIn("dry run, nothing written", dry.stderr)
                self.assertEqual(parts(), 0)

                ran = self._run(home, "reembed_embeddings.py", "--mode", "parts")
                self.assertEqual(ran.returncode, 0, ran.stdout + ran.stderr)
                self.assertRegex(ran.stderr, r"parts: done\. [1-9]\d* row\(s\)")
                self.assertEqual(parts(), expected)

                again = self._run(home, "reembed_embeddings.py", "--mode", "parts")
                self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
                self.assertIn(
                    "parts: 0 long row(s) to embed in 0 more window(s)", again.stderr
                )

                audit = self._run(home, "audit_embeddings.py", "--sample", "5")
                self.assertRegex(
                    audit.stdout + audit.stderr,
                    r"rows longer than one embedding window \(\d+ characters\): "
                    r"[\d,]+ embedded in several windows, 0 by the first alone",
                )
            finally:
                self._run(
                    home, "memory_cli.py", "get", "--memory-id", memory_id, "--delete"
                )
                left = parts()
                admin.close()
        self.assertEqual(left, 0)  # the delete took the row's parts along

    def _names_nothing_of_the_database(self, proc):
        text = (proc.stdout + proc.stderr).lower()
        self.assertNotIn(os.environ["OCI_DB_DSN"].lower(), text)
        self.assertNotIn(os.environ["OCI_DB_USER"].lower(), text)

    def test_diag_reports_a_real_database_and_names_nothing_of_it(self):
        """#19: the report against a real database. It reaches it, finds the
        model, and holds neither the password, the connect string nor the
        name of the database user."""
        with tempfile.TemporaryDirectory() as home:
            proc = self._run(home, "diag.py", "--stdout")
            self.assertEqual(os.listdir(home), [], "--stdout wrote a file")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self._names_nothing_of_the_database(proc)
        report = json.loads(proc.stdout)
        database = report["database"]
        self.assertTrue(database["reached"], database)
        self.assertEqual(database["through"], "a connection of the report's own")
        self.assertIsInstance(database["model"]["dimensions"], int, database["model"])
        self.assertRegex(database["identity"]["database"], r"^[0-9a-f]{12}$")
        self.assertEqual(
            sorted(database["tables"]), ["hosts", "memory", "parts", "trash"]
        )
        self.assertEqual(
            report["settings"]["credentials"]["OCI_DB_PASSWORD"], "set", report
        )
        self.assertEqual(report["running"]["provider"], "none")

    def test_diag_keeps_one_row_a_host_and_compares_the_hosts(self):
        """#19: --store keeps the report as the host's row and replaces it;
        --fleet reads every host's and names the columns that differ."""
        from scripts import _common as common
        import oracledb

        plugin = common.load_plugin()
        diag = plugin._diag_module()
        marker = uuid.uuid4().hex[:10]
        host_a, host_b = f"diag-live-a-{marker}", f"diag-live-b-{marker}"
        hosts_table = f"{diag._table_name(plugin)}{diag.HOSTS_SUFFIX}"

        def mine():
            with (
                oracledb.connect(**common.connect_kwargs()) as conn,
                conn.cursor() as cur,
            ):
                cur.execute(
                    f"SELECT host_id FROM {hosts_table} WHERE host_id IN (:a, :b) "  # nosec B608
                    "ORDER BY host_id",
                    {"a": host_a, "b": host_b},
                )
                return [row[0] for row in cur.fetchall()]

        with tempfile.TemporaryDirectory() as home:
            try:
                for host, window in (
                    (host_a, "1200"),
                    (host_a, "3000"),
                    (host_b, "1200"),
                ):
                    stored = self._run(
                        home,
                        "diag.py",
                        "--store",
                        extra={
                            "HERMES_HOST_ID": host,
                            "HERMES_ORACLE_EMBED_TEXT_CHARS": window,
                        },
                    )
                    self.assertEqual(
                        stored.returncode, 0, stored.stdout + stored.stderr
                    )
                    self.assertIn(f"stored: row {host} of ", stored.stdout)
                    self._names_nothing_of_the_database(stored)
                self.assertEqual(mine(), [host_a, host_b])  # replaced, not added

                fleet = self._run(home, "diag.py", "--fleet", "--stdout")
                self.assertEqual(fleet.returncode, 0, fleet.stdout + fleet.stderr)
                by_host = {e["host_id"]: e for e in json.loads(fleet.stdout)}
                window = lambda h: by_host[h]["report"]["settings"][
                    "in_force"
                ][  # noqa: E731
                    "embed_window_chars"
                ]
                self.assertEqual((window(host_a), window(host_b)), (3000, 1200))
                self.assertTrue(by_host[host_a]["report"]["database"]["reached"])

                table = self._run(home, "diag.py", "--fleet")
                self.assertEqual(table.returncode, 0, table.stdout + table.stderr)
                self.assertRegex(table.stdout, rf"(?m)^{host_a}\s+\d{{4}}-\d\d-\d\dT")
                self.assertRegex(table.stdout, r"The hosts differ in: .*\bwindow\b")
            finally:
                with (
                    oracledb.connect(**common.connect_kwargs()) as conn,
                    conn.cursor() as cur,
                ):
                    try:
                        cur.execute(
                            f"DELETE FROM {hosts_table} WHERE host_id IN (:a, :b)",  # nosec B608
                            {"a": host_a, "b": host_b},
                        )
                        conn.commit()
                    except Exception as e:
                        if "ORA-00942" not in str(e):
                            raise
        self.assertEqual(mine(), [])


class TestHostReportLive(unittest.TestCase):
    """#19: a provider keeps its host's report current, through its own
    pool, on a real database."""

    def setUp(self):
        if os.environ.get("HERMES_ORACLE_LIVE_TESTS") != "1":
            self.skipTest(_SKIP)
        from scripts import _common as common

        self.plugin = common.load_plugin()
        self.diag = self.plugin._diag_module()
        self.host = f"diag-live-p-{uuid.uuid4().hex[:10]}"
        for patcher in (
            patch.object(self.plugin, "get_secret", _env_secret),
            patch.dict(os.environ, {"HERMES_HOST_ID": self.host}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.provider = self.plugin.OracleMemoryProvider()
        self.provider.initialize(f"verify-19-{self.host}")
        self.addCleanup(self._clean_up)
        self.assertIsNotNone(self.provider._pool, self.provider._init_error)

    def _clean_up(self):
        p = self.provider
        if p._pool is None:
            return
        with p._pool.acquire() as conn, conn.cursor() as cur:
            try:
                cur.execute(
                    f"DELETE FROM {p._table}{self.diag.HOSTS_SUFFIX} WHERE host_id = :h",  # nosec B608
                    {"h": self.host},
                )
                conn.commit()
            except Exception as e:
                if "ORA-00942" not in str(e):
                    raise
        p.shutdown()

    def _stored(self):
        with self.provider._pool.acquire() as conn:
            return [
                entry
                for entry in self.diag.fleet_reports(conn, self.provider._table)
                if entry["host_id"] == self.host
            ]

    def test_stored_through_the_providers_pool_then_not_due(self):
        with tempfile.TemporaryDirectory() as home:
            home = Path(home)
            self.assertEqual(
                self.diag.refresh(self.plugin, self.provider, home), "stored"
            )
            (entry,) = self._stored()
            report = entry["report"]
            self.assertEqual(entry["plugin_version"], self.plugin.__version__)
            self.assertEqual(report["install"]["host_id"], self.host)
            self.assertEqual(report["database"]["through"], "the provider's pool")
            self.assertTrue(report["database"]["reached"])
            self.assertTrue(report["database"]["tables"]["memory"]["exists"])
            self.assertEqual(report["running"]["provider"], "live")
            self.assertTrue(report["running"]["pool"])
            text = json.dumps(report).lower()
            for name in ("OCI_DB_PASSWORD", "OCI_DB_DSN", "OCI_DB_USER"):
                self.assertNotIn(os.environ[name].lower(), text, name)

            self.assertEqual(
                self.diag.refresh(self.plugin, self.provider, home), "not due"
            )
            self.assertEqual(len(self._stored()), 1)
            # The report is no row of the memory table: no tool reads it.
            got = json.loads(
                self.provider.handle_tool_call(
                    "oracle_search", {"query": self.host, "mode": "text"}
                )
            )
            self.assertNotIn(self.host, json.dumps(got.get("results", [])))


if __name__ == "__main__":
    unittest.main()
