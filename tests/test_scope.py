"""Per-user memory scope (#17, #16): HERMES_ORACLE_SCOPE_MODE=off|auto|required.

off: no statement names scope_id. auto/required: the scope is derived once in
initialize() from what Hermes passes (never from tool arguments), every read
is limited to the caller's rows plus the shared skill corpus, every write,
update and delete to the caller's rows. No database: cursors are mocks.
"""

import json
import os
import re
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402

ALICE = "u:owui:alice"
BOB = "u:owui:bob"
READ = "(scope_id = :scope OR role = 'skill')"
WRITE = "scope_id = :scope"


def _provider(scope=None, key="", rowcount=1):
    p = oracle_plugin.OracleMemoryProvider()
    p._table = "HERMES_AGENT_MEMORY"
    p._onnx_model = "BGE_BASE_EN_V1_5"
    p._session_id = "sess-1"
    p._scope_id = scope
    p._scope_key = key
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = rowcount
    cur.fetchall.return_value = []
    cur.fetchone.return_value = (0,)
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    if scope is not None:
        # These tests read the statements of a delete on the memory table: the
        # provider is one whose database keeps no deleted rows, so a delete is the
        # one statement it always was (tests/test_issue11.py covers the trash).
        p._trash_state = "absent"
    return p, conn, cur


def _statements(cur):
    return [
        (c[0][0], c[0][1] if len(c[0]) > 1 else None)
        for c in cur.execute.call_args_list
    ]


def _derive(mode, **kwargs):
    return oracle_plugin._derive_scope(mode, kwargs)


class TestDerivation(unittest.TestCase):
    def test_off_has_no_scope(self):
        d = _derive("off", gateway_session_key="owui:alice", platform="api_server")
        self.assertIsNone(d.scope)
        self.assertEqual(d.error, "")

    def test_session_key_wins(self):
        d = _derive(
            "auto", gateway_session_key="owui:alice", platform="api_server", user_id="7"
        )
        self.assertEqual((d.scope, d.key, d.error), (ALICE, "owui:alice", ""))

    def test_platform_and_user_id(self):
        self.assertEqual(
            _derive("auto", platform="telegram", user_id="42").scope, "u:telegram:42"
        )
        self.assertEqual(
            _derive("auto", platform="telegram", user_id=42).scope, "u:telegram:42"
        )

    def test_nothing_is_global_in_auto(self):
        self.assertEqual(_derive("auto", platform="cli").scope, "global")
        self.assertEqual(_derive("auto").scope, "global")

    def test_empty_user_part_is_missing(self):
        for key in ("owui:", "  ", "", "owui: ", ":", None, 7):
            d = _derive("auto", gateway_session_key=key, platform="webui")
            self.assertEqual(d.scope, "global", key)
            self.assertEqual(d.key, "", key)
            # #74: on api_server such a key is no key either, and a session
            # without one gets no memory instead of the operator's rows
            d = _derive("auto", gateway_session_key=key, platform="api_server")
            self.assertEqual((d.scope, d.key), (None, ""), key)
            self.assertIn("HERMES_ORACLE_SCOPE_MODE=auto", d.error)

    def test_client_key_cannot_claim_global(self):
        for key in ("global", "GLOBAL", "u:global", "shared"):
            scope = _derive("auto", gateway_session_key=key).scope
            self.assertNotEqual(scope, "global")
            self.assertTrue(scope.startswith("u:"), scope)
        self.assertNotEqual(
            _derive("auto", platform="glo", user_id="bal").scope, "global"
        )

    def test_long_key_is_hashed(self):
        a = _derive("auto", gateway_session_key="k" * 400).scope
        b = _derive("auto", gateway_session_key="k" * 399 + "j").scope
        self.assertTrue(a.startswith("u:sha256:"))
        self.assertLessEqual(len(a), 300)
        self.assertNotEqual(a, b)
        self.assertEqual(a, _derive("auto", gateway_session_key="k" * 400).scope)
        # exactly at the limit is kept verbatim
        self.assertEqual(
            _derive("auto", gateway_session_key="k" * 298).scope, "u:" + "k" * 298
        )

    def test_required_fails_closed_without_identity(self):
        for platform in ("api_server", "telegram", "webui", "", None):
            d = _derive("required", platform=platform)
            self.assertIsNone(d.scope, platform)
            self.assertIn("HERMES_ORACLE_SCOPE_MODE=required", d.error)

    def test_required_local_platforms_are_the_operator(self):
        for platform in ("cli", "tui", "cron"):
            d = _derive("required", platform=platform)
            self.assertEqual((d.scope, d.error), ("global", ""), platform)

    def test_required_with_key(self):
        self.assertEqual(
            _derive(
                "required", gateway_session_key="owui:bob", platform="api_server"
            ).scope,
            BOB,
        )

    def test_unknown_mode_fails_closed(self):
        d = _derive("on", gateway_session_key="owui:alice")
        self.assertIsNone(d.scope)
        self.assertIn("HERMES_ORACLE_SCOPE_MODE", d.error)

    def test_mode_is_case_insensitive_and_defaults_to_off(self):
        self.assertEqual(
            _derive(" AUTO ", gateway_session_key="owui:alice").scope, ALICE
        )
        self.assertIsNone(_derive("", gateway_session_key="owui:alice").scope)
        self.assertEqual(_derive("", gateway_session_key="owui:alice").error, "")

    def test_fork_inherits_live_parent(self):
        parent, _, _ = _provider(ALICE, "owui:alice")
        d = oracle_plugin._derive_scope(
            "auto",
            {
                "platform": "subagent",
                "agent_context": "subagent",
                "parent_session_id": "p1",
            },
            parent=parent,
        )
        self.assertEqual((d.scope, d.key, d.inherited), (ALICE, "owui:alice", True))

    def test_fork_without_live_parent_fails_closed(self):
        for mode in ("auto", "required"):
            d = oracle_plugin._derive_scope(
                mode,
                {
                    "platform": "subagent",
                    "parent_session_id": "p1",
                    "gateway_session_key": "owui:alice",
                },
            )
            self.assertIsNone(d.scope)
            self.assertIn("parent", d.error)

    def test_fork_in_off_mode_is_unscoped(self):
        d = oracle_plugin._derive_scope(
            "off", {"platform": "subagent", "parent_session_id": "p1"}
        )
        self.assertEqual((d.scope, d.error), (None, ""))


class TestInitialize(unittest.TestCase):
    def _init(self, mode, **kwargs):
        secrets = {
            "OCI_DB_PASSWORD": "pw",
            "OCI_DB_DSN": "db_low",
            "OCI_DB_USER": "MEM",
        }
        if mode is not None:
            secrets["HERMES_ORACLE_SCOPE_MODE"] = mode
        p = oracle_plugin.OracleMemoryProvider()
        with (
            patch.object(
                oracle_plugin,
                "get_secret",
                side_effect=lambda n, d=None: secrets.get(n, d),
            ),
            patch.object(p, "_initialize_pool_locked") as pool,
        ):
            p.initialize("sess-9", **kwargs)
        return p, pool

    def test_default_is_off(self):
        p, pool = self._init(
            None, gateway_session_key="owui:alice", platform="api_server"
        )
        self.assertIsNone(p._scope_id)
        pool.assert_called_once()

    def test_auto_binds_scope(self):
        p, pool = self._init(
            "auto", gateway_session_key="owui:alice", platform="api_server"
        )
        self.assertEqual(p._scope_id, ALICE)
        pool.assert_called_once()

    def test_scope_is_not_the_database_user(self):
        # not api_server: a session of that platform without a key has no memory (#74)
        p, _ = self._init("auto", platform="webui")
        self.assertEqual(p._scope_id, "global")
        self.assertNotIn("MEM", str(p._scope_id))

    def test_required_without_key_never_opens_a_pool(self):
        p, pool = self._init("required", platform="api_server")
        pool.assert_not_called()
        self.assertIsNone(p._pool)
        self.assertIn("HERMES_ORACLE_SCOPE_MODE=required", p._init_error)
        out = p.handle_tool_call("oracle_search", {"query": "x"})
        self.assertIn("not initialized", out)
        self.assertEqual(p.prefetch("anything"), "")

    def test_failed_scope_drops_an_earlier_pool(self):
        p = oracle_plugin.OracleMemoryProvider()
        old = MagicMock()
        p._pool, p._initialized = old, True
        secrets = {
            "OCI_DB_PASSWORD": "pw",
            "OCI_DB_DSN": "db_low",
            "HERMES_ORACLE_SCOPE_MODE": "required",
        }
        with (
            patch.object(
                oracle_plugin,
                "get_secret",
                side_effect=lambda n, d=None: secrets.get(n, d),
            ),
            patch.object(p, "_initialize_pool_locked") as pool,
        ):
            p.initialize("sess-9", platform="api_server")
        pool.assert_not_called()
        self.assertIsNone(p._pool)
        self.assertFalse(p._initialized)

    def test_reinitialize_rebinds_scope(self):
        p, _ = self._init("auto", gateway_session_key="owui:alice")
        secrets = {"OCI_DB_PASSWORD": "pw", "OCI_DB_DSN": "db_low"}
        with (
            patch.object(
                oracle_plugin,
                "get_secret",
                side_effect=lambda n, d=None: secrets.get(n, d),
            ),
            patch.object(p, "_initialize_pool_locked"),
        ):
            p.initialize("sess-9", gateway_session_key="owui:alice")
        self.assertIsNone(p._scope_id)


class TestOffModeSql(unittest.TestCase):
    """off (the default): no statement names the column, so a table without
    it (REQUIRE_EXISTING installs) keeps working."""

    def test_no_statement_names_scope_id(self):
        p, _, cur = _provider(None)
        p._onnx_in_cooldown = MagicMock(return_value=False)
        sqls = [
            p._insert_sql(embed=True, row_columns=True),
            p._insert_sql(embed=False, row_columns=False),
            p._row_filters("any")[0],
            p._build_text_search_sql("{a}", 5)[0],
            p._build_vector_search_sql("a", 5)[0],
            p._build_hybrid_search_sql("a", "{a}", 5)[0],
        ]
        p._update_row("m1", "text")
        p._update_row("m1", None, tags=["a"])
        p._get_rows(memory_ids=["m1"])
        p._delete_memory_mirror("memory", "x")
        p.handle_tool_call("oracle_delete", {"memory_id": "m1"})
        p.handle_tool_call("oracle_delete", {"session_id": "s1"})
        sqls += [s for s, _ in _statements(cur)]
        self.assertGreater(len(sqls), 10)
        for s in sqls:
            self.assertNotIn("scope", s.lower(), s)

    def test_binds_have_no_scope(self):
        p, _, _ = _provider(None)
        row = {"memory_id": "m", "role": "fact", "content": "c", "target": "memory"}
        self.assertEqual(
            len(p._insert_binds(row, embed_chars=100, row_columns=False)), 10
        )
        self.assertNotIn("scope", p._row_filters("any")[1])

    def test_ids_are_not_namespaced(self):
        p, _, _ = _provider(None)
        self.assertEqual(p._store_id("handoff:x"), "handoff:x")
        self.assertEqual(p._lookup_ids("handoff:x"), ["handoff:x"])

    def test_bootstrap_adds_no_column(self):
        p, _, cur = _provider(None)
        p._schema_policy = ""
        p._verify_schema = MagicMock()
        p._ensure_schema()
        self.assertFalse([s for s, _ in _statements(cur) if "scope" in s.lower()])


def _insert_map(p, row, *, embed, row_columns):
    """column name -> bound value, following the placeholders of the INSERT."""
    sql = p._insert_sql(embed=embed, row_columns=row_columns)
    binds = p._insert_binds(
        row, embed_chars=100 if embed else None, row_columns=row_columns
    )
    cols = [
        c.strip() for c in re.search(r"\((.*?)\) VALUES", sql, re.S).group(1).split(",")
    ]
    values = re.search(r"VALUES \((.*)\)$", sql, re.S).group(1)
    exprs = re.split(r",\s*(?![^()]*\))", values)
    assert len(cols) == len(exprs), (cols, exprs)
    numbers = sorted(int(n) for n in re.findall(r":(\d+)", sql))
    assert numbers == list(range(1, len(binds) + 1)), (numbers, len(binds))
    out = {}
    for col, expr in zip(cols, exprs):
        m = re.search(r":(\d+)", expr)
        out[col] = binds[int(m.group(1)) - 1] if m else expr.strip()
    return out


class TestScopedInsert(unittest.TestCase):
    ROW = {
        "memory_id": "m1",
        "session_id": "s1",
        "role": "fact",
        "content": "body",
        "target": "user",
        "metadata": {"kind": "tool"},
        "turn_index": 3,
        "chunk_index": 4,
        "turn_id": "t",
        "conv_ref": "r",
    }

    def test_every_shape_binds_scope_and_role_to_their_own_columns(self):
        for scope in (ALICE, "global"):
            p, _, _ = _provider(scope)
            p._agent_id = "agent-x"
            for embed in (True, False):
                for row_columns in (True, False):
                    got = _insert_map(p, self.ROW, embed=embed, row_columns=row_columns)
                    self.assertEqual(got["scope_id"], scope)
                    self.assertEqual(got["role"], "fact")
                    self.assertEqual(got["memory_id"], "m1")
                    self.assertEqual(got["session_id"], "s1")
                    self.assertEqual(got["agent_id"], "agent-x")
                    self.assertEqual(got["content"], "body")
                    self.assertEqual(got["target"], "user")
                    if row_columns:
                        self.assertEqual((got["turn_index"], got["conv_ref"]), (3, "r"))

    def test_off_shape_is_unchanged(self):
        p, _, _ = _provider(None)
        got = _insert_map(p, self.ROW, embed=True, row_columns=True)
        self.assertNotIn("scope_id", got)
        self.assertEqual(
            (got["role"], got["content"], got["conv_ref"]), ("fact", "body", "r")
        )


class TestScopedReads(unittest.TestCase):
    def test_row_filters(self):
        p, _, _ = _provider(ALICE)
        sql, binds = p._row_filters("any")
        self.assertIn(READ, sql)
        self.assertEqual(binds["scope"], ALICE)

    def test_the_three_search_builders(self):
        p, _, _ = _provider(ALICE)
        built = [
            p._build_text_search_sql("{a}", 5),
            p._build_vector_search_sql("a", 5),
            p._build_hybrid_search_sql("a", "{a}", 5),
        ]
        for sql, binds in built:
            self.assertIn(READ, sql)
            self.assertEqual(binds["scope"], ALICE)
        self.assertEqual(built[2][0].count(READ), 2)  # both legs

    def test_global_session_does_not_read_user_rows(self):
        p, _, _ = _provider("global")
        sql, binds = p._row_filters("any")
        self.assertIn(READ, sql)
        self.assertEqual(binds["scope"], "global")

    def test_get_rows(self):
        p, _, cur = _provider(ALICE)
        p._get_rows(tags=["handoff"])
        sql, binds = _statements(cur)[-1]
        self.assertIn(READ, sql)
        self.assertEqual(binds["scope"], ALICE)

    def test_scope_never_comes_from_tool_arguments(self):
        p, _, cur = _provider(ALICE)
        p.handle_tool_call(
            "oracle_get", {"memory_id": "m1", "scope_id": BOB, "scope": BOB}
        )
        p.handle_tool_call("oracle_delete", {"memory_id": "m1", "scope_id": BOB})
        p.handle_tool_call(
            "oracle_update", {"memory_id": "m1", "tags": ["a"], "scope_id": BOB}
        )
        scopes = [
            b["scope"]
            for _, b in _statements(cur)
            if isinstance(b, dict) and "scope" in b
        ]
        self.assertGreaterEqual(len(scopes), 3)
        self.assertEqual(set(scopes), {ALICE})
        self.assertNotIn(BOB, json.dumps([b for _, b in _statements(cur)], default=str))


class TestScopedWrites(unittest.TestCase):
    def _assert_all_scoped(self, cur, verb, n):
        hits = [
            (s, b) for s, b in _statements(cur) if re.match(rf"\s*{verb}\b", s, re.I)
        ]
        self.assertEqual(len(hits), n, [s for s, _ in _statements(cur)])
        for sql, binds in hits:
            self.assertIn(WRITE, sql)
            self.assertNotIn(READ, sql)
            self.assertEqual(binds["scope"], ALICE)

    def test_update_tags_only(self):
        p, _, cur = _provider(ALICE)
        p._update_row("m1", None, tags=["a"])
        self._assert_all_scoped(cur, "UPDATE", 1)

    def test_update_content(self):
        p, _, cur = _provider(ALICE)
        p._onnx_in_cooldown = MagicMock(return_value=False)
        p._update_row("m1", "text")
        self._assert_all_scoped(cur, "UPDATE", 1)

    def test_update_in_cooldown(self):
        p, _, cur = _provider(ALICE)
        p._onnx_in_cooldown = MagicMock(return_value=True)
        p._queue_embed_backfill = MagicMock()
        p._update_row("m1", "text")
        self._assert_all_scoped(cur, "UPDATE", 1)

    def test_update_null_embedding_fallback(self):
        p, _, cur = _provider(ALICE)
        p._onnx_in_cooldown = MagicMock(return_value=False)
        p._queue_embed_backfill = MagicMock()
        cur.execute.side_effect = [
            Exception("ORA-54401: too long"),
            Exception("ORA-54401: too long"),
            None,
        ]
        p._update_row("m1", "text")
        self._assert_all_scoped(cur, "UPDATE", 3)

    def test_delete_by_id(self):
        p, _, cur = _provider(ALICE)
        out = p.handle_tool_call("oracle_delete", {"memory_id": "m1"})
        self.assertIn("deleted", out)
        self._assert_all_scoped(cur, "DELETE", 1)

    def test_delete_of_another_scopes_row_reports_not_found(self):
        p, _, cur = _provider(ALICE, rowcount=0)
        out = p.handle_tool_call("oracle_delete", {"memory_id": "m1"})
        self.assertIn("Memory not found", out)

    def test_purge_session(self):
        p, _, cur = _provider(ALICE)
        cur.fetchone.return_value = (1,)
        p.handle_tool_call("oracle_delete", {"session_id": "s1"})
        stmts = _statements(cur)
        self.assertEqual(len(stmts), 2)
        for sql, binds in stmts:
            self.assertIn(WRITE, sql)
            self.assertEqual(binds["scope"], ALICE)

    def test_memory_mirror_delete(self):
        p, _, cur = _provider(ALICE)
        p._delete_memory_mirror("memory", "old")
        self._assert_all_scoped(cur, "DELETE", 1)


class TestMemoryIdNamespace(unittest.TestCase):
    def test_scoped_ids_differ_per_scope_and_fit_the_column(self):
        a, _, _ = _provider(ALICE)
        b, _, _ = _provider(BOB)
        ia, ib = a._store_id("handoff:x"), b._store_id("handoff:x")
        self.assertNotEqual(ia, ib)
        self.assertTrue(ia.endswith(":handoff:x"))
        self.assertNotEqual(ia, "handoff:x")
        self.assertLessEqual(
            len(a._store_id("x" * oracle_plugin._scoped_id_max())), 128
        )
        self.assertEqual(a._show_id(ia), "handoff:x")
        self.assertEqual(a._show_id(ib), ib)  # never strips someone else's prefix

    def test_global_scope_ids_are_plain(self):
        p, _, _ = _provider("global")
        self.assertEqual(p._store_id("handoff:x"), "handoff:x")

    def test_add_with_memory_id_stores_namespaced_and_answers_plain(self):
        p, _, cur = _provider(ALICE, rowcount=0)
        p._queue_embed_backfill = MagicMock()
        p._onnx_in_cooldown = MagicMock(return_value=False)
        out = json.loads(
            p.handle_tool_call(
                "oracle_add", {"content": "state", "memory_id": "handoff:x"}
            )
        )
        self.assertEqual(out["memory_id"], "handoff:x")
        inserts = [
            (s, b)
            for s, b in _statements(cur)
            if s.lstrip().upper().startswith("INSERT")
        ]
        self.assertEqual(len(inserts), 1)
        self.assertEqual(inserts[0][1][0], p._store_id("handoff:x"))

    def test_too_long_id_is_refused_in_a_scoped_session(self):
        p, _, cur = _provider(ALICE)
        out = p.handle_tool_call("oracle_add", {"content": "s", "memory_id": "x" * 128})
        self.assertIn("memory_id", out)
        self.assertIn(str(oracle_plugin._scoped_id_max()), out)
        cur.execute.assert_not_called()

    def test_lookups_match_plain_and_namespaced_ids(self):
        p, _, cur = _provider(ALICE)
        p._get_rows(memory_ids=["handoff:x"])
        _, binds = _statements(cur)[-1]
        self.assertEqual(
            {v for k, v in binds.items() if k.startswith("m")},
            {"handoff:x", p._store_id("handoff:x")},
        )
        p._update_row("handoff:x", None, tags=["a"])
        sql, binds = _statements(cur)[-1]
        self.assertIn("memory_id IN (:id, :nsid)", sql)
        self.assertEqual(
            (binds["id"], binds["nsid"]), ("handoff:x", p._store_id("handoff:x"))
        )

    def test_results_show_plain_ids(self):
        p, _, cur = _provider(ALICE)
        stored = p._store_id("handoff:x")
        cur.fetchall.return_value = [
            (stored, "s", "a", "fact", "memory", "body", "{}", None, None)
        ]
        with patch.object(
            oracle_plugin, "_execute_lobs_as_str", lambda c, s, b: c.execute(s, b)
        ):
            out = json.loads(
                p.handle_tool_call("oracle_get", {"memory_id": "handoff:x"})
            )
        self.assertEqual(out["results"][0]["memory_id"], "handoff:x")
        self.assertNotIn("missing", out)

    def test_search_payload_shows_plain_ids(self):
        p, _, _ = _provider(ALICE)
        p._search = MagicMock(
            return_value=[{"memory_id": p._store_id("n1"), "content": "c"}]
        )
        out = json.loads(p.handle_tool_call("oracle_search", {"query": "c"}))
        self.assertEqual(out["results"][0]["memory_id"], "n1")


class TestCallerKey(unittest.TestCase):
    def test_matching_caller_passes(self):
        p, _, _ = _provider(ALICE, "owui:alice")
        p._search = MagicMock(return_value=[])
        out = p.handle_tool_call(
            "oracle_search", {"query": "x"}, caller_gsk="owui:alice"
        )
        self.assertIn("No relevant", out)

    def test_other_caller_is_refused(self):
        p, _, cur = _provider(ALICE, "owui:alice")
        p._search = MagicMock(return_value=[])
        for caller in ("owui:bob", "", "owui:"):
            out = p.handle_tool_call("oracle_search", {"query": "x"}, caller_gsk=caller)
            self.assertIn("error", out)
            self.assertIn("scope", out)
        p._search.assert_not_called()
        cur.execute.assert_not_called()

    def test_keyed_caller_on_a_global_provider_is_refused(self):
        p, _, _ = _provider("global", "")
        p._search = MagicMock(return_value=[])
        self.assertIn(
            "scope",
            p.handle_tool_call("oracle_search", {"query": "x"}, caller_gsk="owui:bob"),
        )
        p._search.assert_not_called()

    def test_inherited_scope_accepts_a_keyless_fork(self):
        p, _, _ = _provider(ALICE, "owui:alice")
        p._scope_inherited = True
        p._search = MagicMock(return_value=[])
        self.assertIn(
            "No relevant",
            p.handle_tool_call("oracle_search", {"query": "x"}, caller_gsk=""),
        )
        self.assertIn(
            "scope",
            p.handle_tool_call("oracle_search", {"query": "x"}, caller_gsk="owui:bob"),
        )

    def test_off_mode_ignores_the_caller_key(self):
        p, _, _ = _provider(None)
        p._search = MagicMock(return_value=[])
        self.assertIn(
            "No relevant",
            p.handle_tool_call("oracle_search", {"query": "x"}, caller_gsk="owui:bob"),
        )

    def test_without_the_keyword_the_call_proceeds(self):
        p, _, _ = _provider(ALICE, "owui:alice")
        p._search = MagicMock(return_value=[])
        self.assertIn(
            "No relevant", p.handle_tool_call("oracle_search", {"query": "x"})
        )


class TestScopedSessionSurface(unittest.TestCase):
    def test_schemas_hide_server_side_tools(self):
        p, _, _ = _provider(ALICE)
        schemas = {s["name"]: s for s in p.get_tool_schemas()}
        self.assertNotIn("oracle_sync_skills", schemas)
        self.assertNotIn(
            "file_path", schemas["oracle_chunk"]["parameters"]["properties"]
        )
        self.assertNotIn("file_path", json.dumps(schemas["oracle_chunk"]))
        # the shared list is not edited in place
        full = {s["name"]: s for s in oracle_plugin.TOOL_SCHEMAS}
        self.assertIn("file_path", full["oracle_chunk"]["parameters"]["properties"])

    def test_operator_and_off_keep_every_tool(self):
        for scope in (None, "global"):
            p, _, _ = _provider(scope)
            schemas = {s["name"]: s for s in p.get_tool_schemas()}
            self.assertIn("oracle_sync_skills", schemas)
            self.assertIn(
                "file_path", schemas["oracle_chunk"]["parameters"]["properties"]
            )

    def test_sync_skills_refused(self):
        p, _, _ = _provider(ALICE)
        p.sync_skills = MagicMock()
        self.assertIn("error", p.handle_tool_call("oracle_sync_skills", {}))
        p.sync_skills.assert_not_called()

    def test_chunk_file_path_refused(self):
        p, _, _ = _provider(ALICE)
        p._chunk_and_store = MagicMock(return_value=[])
        for arg in ("file_path", "path"):
            out = p.handle_tool_call("oracle_chunk", {arg: "/etc/passwd"})
            self.assertIn("error", out)
            self.assertIn("file", out)
        p._chunk_and_store.assert_not_called()

    def test_chunk_content_still_works(self):
        p, _, _ = _provider(ALICE)
        p._chunk_and_store = MagicMock(return_value=["a"])
        self.assertIn(
            "chunked", p.handle_tool_call("oracle_chunk", {"content": "some text"})
        )

    def test_turn_capture_is_skipped(self):
        p, _, _ = _provider(ALICE)
        p._queue_background_insert = MagicMock()
        p.sync_turn("what is the plan for tomorrow morning", "the plan is ...")
        p.on_session_end(
            [{"role": "user", "content": "a long enough message to be kept as notes"}]
        )
        p._queue_background_insert.assert_not_called()

    def test_operator_turn_capture_is_kept(self):
        for scope in (None, "global"):
            p, _, _ = _provider(scope)
            p._queue_background_insert = MagicMock()
            p.sync_turn("what is the plan for tomorrow morning", "the plan is ...")
            self.assertEqual(p._queue_background_insert.call_count, 1, scope)

    def test_skill_lifecycle_is_skipped(self):
        p, _, _ = _provider(ALICE)
        p._queue_background_insert = MagicMock()
        p._on_skill_lifecycle_impl({"action": "used", "skill_name": "x"})
        p._queue_background_insert.assert_not_called()

    def test_background_rows_never_move_to_another_scope(self):
        a, _, _ = _provider(ALICE)
        b, _, _ = _provider(BOB)
        g, _, _ = _provider(None)
        for q in (a, b, g):
            q._write_stop = MagicMock()
            q._write_stop.is_set.return_value = False
        a._pool = None
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            for q in (b, g):
                oracle_plugin._LIVE_PROVIDERS.add(q)
        try:
            self.assertIsNone(a._live_provider_for("sess-1"))
            a2, _, _ = _provider(ALICE)
            a2._write_stop = b._write_stop
            with oracle_plugin._LIVE_PROVIDERS_LOCK:
                oracle_plugin._LIVE_PROVIDERS.add(a2)
            self.assertIs(a._live_provider_for("sess-1"), a2)
        finally:
            with oracle_plugin._LIVE_PROVIDERS_LOCK:
                for q in (b, g):
                    oracle_plugin._LIVE_PROVIDERS.discard(q)


class TestScopedSchema(unittest.TestCase):
    def test_bootstrap_adds_column_and_index(self):
        p, _, cur = _provider(ALICE)
        p._schema_policy = ""
        p._verify_schema = MagicMock()
        p._ensure_schema()
        ddl = [s for s, _ in _statements(cur)]
        column = [s for s in ddl if "ADD (scope_id" in s]
        self.assertEqual(
            column,
            [
                "ALTER TABLE HERMES_AGENT_MEMORY ADD (scope_id VARCHAR2(300) DEFAULT 'global' NOT NULL)"
            ],
        )
        index = [s for s in ddl if s.startswith("CREATE INDEX")]
        self.assertEqual(
            index,
            [
                "CREATE INDEX HERMES_AGENT_MEMORY_SCOPE_IDX ON HERMES_AGENT_MEMORY (scope_id)"
            ],
        )
        self.assertLess(ddl.index(column[0]), ddl.index(index[0]))
        # every statement is executable SQL, never a bare column definition
        for s in ddl:
            self.assertRegex(s.strip(), r"^(CREATE|ALTER|DROP|SELECT|BEGIN)\b")

    def test_missing_column_is_an_init_error_naming_the_ddl(self):
        p, _, cur = _provider(ALICE)
        p._index_rows = MagicMock(return_value=[])

        def execute(sql, *a, **k):
            if "scope_id" in sql:
                raise Exception('ORA-00904: "SCOPE_ID": invalid identifier')

        cur.execute.side_effect = execute
        with self.assertRaises(RuntimeError) as ctx:
            p._verify_schema()
        msg = str(ctx.exception)
        self.assertIn(
            "ALTER TABLE HERMES_AGENT_MEMORY ADD (scope_id VARCHAR2(300) DEFAULT 'global' NOT NULL)",
            msg,
        )
        self.assertIn("HERMES_ORACLE_SCOPE_MODE", msg)

    def test_off_mode_does_not_probe_the_column(self):
        p, _, cur = _provider(None)
        p._index_rows = MagicMock(return_value=[])
        p._verify_schema()
        self.assertFalse([s for s, _ in _statements(cur) if "scope" in s.lower()])


class TestHealth(unittest.TestCase):
    def test_health_reports_mode_not_the_key(self):
        p, _, _ = _provider(ALICE, "owui:alice")
        h = p.health()
        self.assertEqual(h.get("scope"), "user")
        self.assertNotIn("alice", json.dumps(h, default=str))
        self.assertEqual(_provider("global")[0].health().get("scope"), "global")
        self.assertEqual(_provider(None)[0].health().get("scope"), "off")


class TestApiServerPerUserScope(unittest.TestCase):
    """#43: HERMES_ORACLE_SCOPE_API_SESSION maps an API-server session id to the
    end user. The scope KEY stays the full route, so a tool call whose caller
    key is the route keeps matching (_caller_refusal)."""

    UUID_A = "11111111-1111-4111-8111-111111111111"
    UUID_B = "22222222-2222-4222-8222-222222222222"

    @staticmethod
    def route(session_id, agent="main"):
        return f"agent:{agent}:api_server:dm:{session_id}"

    def derive(
        self, mode, session_id, api_session, platform="api_server", gsk=None, **extra
    ):
        kwargs = {
            "platform": platform,
            "gateway_session_key": self.route(session_id) if gsk is None else gsk,
            "user_id": "api",
            "chat_id": session_id,
            "chat_type": "dm",
        }
        kwargs.update(extra)
        return oracle_plugin._derive_scope(mode, kwargs, api_session=api_session)

    # -- the owui preset -----------------------------------------------------
    def test_owui_one_scope_for_two_chats_of_one_user(self):
        a1 = self.derive("required", f"owui-{self.UUID_A}-chat1-chat", "owui")
        a2 = self.derive("required", f"owui-{self.UUID_A}-chat2-chat", "owui")
        self.assertEqual(a1.scope, f"u:owui:{self.UUID_A}")
        self.assertEqual(a1.scope, a2.scope)
        self.assertEqual(a1.error, "")

    def test_owui_users_are_apart(self):
        a = self.derive("required", f"owui-{self.UUID_A}-c-chat", "owui")
        b = self.derive("required", f"owui-{self.UUID_B}-c-chat", "owui")
        self.assertNotEqual(a.scope, b.scope)

    def test_owui_key_stays_the_full_route(self):
        sid = f"owui-{self.UUID_A}-chat1-chat"
        d = self.derive("required", sid, "owui")
        self.assertEqual(d.key, self.route(sid))

    def test_owui_upper_case_uuid_is_lowered(self):
        d = self.derive("required", f"owui-{self.UUID_A.upper()}-chat-chat", "owui")
        self.assertEqual(d.scope, f"u:owui:{self.UUID_A}")

    def test_owui_uuid_at_the_end_matches(self):
        d = self.derive("required", f"owui-{self.UUID_A}", "owui")
        self.assertEqual(d.scope, f"u:owui:{self.UUID_A}")

    def test_owui_no_match_is_refused_in_required(self):
        for sid in (
            f"owui-{self.UUID_A}x",
            "owui-",
            "api-0123456789abcdef",
            "owui-not-a-uuid-x",
            f"owui-{self.UUID_A[:-2]}-chat",
        ):
            d = self.derive("required", sid, "owui")
            self.assertIsNone(d.scope, sid)
            self.assertIn("HERMES_ORACLE_SCOPE_MODE=required", d.error)
            self.assertNotIn(sid, d.error)  # the session id is never echoed

    def test_owui_no_match_falls_through_in_auto(self):
        sid = "api-0123456789abcdef"
        d = self.derive("auto", sid, "owui")
        self.assertEqual(
            (d.scope, d.key, d.error), (f"u:{self.route(sid)}", self.route(sid), "")
        )

    # -- a custom pattern ----------------------------------------------------
    def test_custom_pattern_named_group(self):
        d = self.derive(
            "required", "portal-alice-771", "re:^portal-(?P<user>[a-z0-9]+)-"
        )
        self.assertEqual(
            (d.scope, d.key), ("u:api:alice", self.route("portal-alice-771"))
        )

    def test_custom_pattern_first_group_when_unnamed(self):
        d = self.derive("required", "portal-alice-771", "re:^portal-([a-z0-9]+)-")
        self.assertEqual(d.scope, "u:api:alice")

    def test_custom_pattern_empty_capture_is_no_user(self):
        d = self.derive("required", "portal--771", "re:^portal-([a-z0-9]*)-")
        self.assertIsNone(d.scope)
        self.assertIn("HERMES_ORACLE_SCOPE_MODE=required", d.error)

    def test_custom_pattern_no_match_falls_through_in_auto(self):
        d = self.derive("auto", "other-thing", "re:^portal-([a-z0-9]+)-")
        self.assertEqual(d.scope, f"u:{self.route('other-thing')}")

    def test_session_id_with_colons_is_captured_whole(self):
        sid = "app-alice:x:y"
        d = self.derive("required", sid, "re:^app-(?P<user>[a-z0-9]+):")
        self.assertEqual((d.scope, d.key), ("u:api:alice", self.route(sid)))

    def test_route_shapes(self):
        # a named profile / agent segment with a tilde still parses
        d = oracle_plugin._derive_scope(
            "required",
            {
                "platform": "api_server",
                "user_id": "api",
                "gateway_session_key": f"agent:asst~1:api_server:dm:owui-{self.UUID_A}-c-chat",
            },
            api_session="owui",
        )
        self.assertEqual(d.scope, f"u:owui:{self.UUID_A}")

    # -- an invalid setting fails closed ------------------------------------
    def test_invalid_setting_fails_closed(self):
        cases = {
            "re:": "'re:' needs",
            "re:(": "not a valid regular expression",
            "re:^nomatch": "capture group",  # compiles, but has no group
            "nosuchpreset": "neither a known preset",
            "re:" + "a" * 300: "longer than",
        }
        for value, needle in cases.items():
            for mode in ("auto", "required"):
                d = self.derive(mode, f"owui-{self.UUID_A}-c-chat", value)
                self.assertIsNone(d.scope, (mode, value))
                self.assertIn(needle, d.error, (mode, value))

    def test_off_mode_ignores_the_setting(self):
        d = self.derive("off", f"owui-{self.UUID_A}-c-chat", "owui")
        self.assertEqual((d.scope, d.error), (None, ""))

    # -- fall-through: nothing else changes ---------------------------------
    def test_setting_unset_keeps_per_chat_in_auto_and_is_refused_in_required(self):
        sid = f"owui-{self.UUID_A}-chat1-chat"
        d = self.derive("auto", sid, "")  # the setting is unset
        self.assertEqual(
            (d.scope, d.key, d.error), (f"u:{self.route(sid)}", self.route(sid), "")
        )
        # #74: required mode no longer hands out a scope per chat
        d = self.derive("required", sid, "")
        self.assertEqual((d.scope, d.key), (None, ""))
        self.assertIn("HERMES_ORACLE_SCOPE_MODE=required", d.error)
        self.assertIn("HERMES_ORACLE_SCOPE_API_SESSION", d.error)

    def test_api_server_non_route_key_is_the_scope_of_its_caller(self):
        # A key that is not a route (e.g. a Hermes version passing the header
        # value) is the caller's own key: _api_server_scope binds its scope,
        # even with the setting set.
        non_route = ":".join(("owui", "alice"))
        d = self.derive("required", "ignored", "owui", gsk=non_route)
        self.assertEqual(d.scope, "u:" + non_route)
        self.assertEqual(d.key, non_route)

    def test_setting_ignored_on_other_platforms(self):
        d = oracle_plugin._derive_scope(
            "required", {"platform": "telegram", "user_id": "42"}, api_session="owui"
        )
        self.assertEqual(d.scope, "u:telegram:42")

    # -- the parser itself ---------------------------------------------------
    def test_parse_setting_forms(self):
        matcher, err = oracle_plugin._parse_api_session_setting("")
        self.assertIsNone(matcher)
        self.assertEqual(err, "")
        matcher, err = oracle_plugin._parse_api_session_setting("owui")
        self.assertEqual(err, "")
        self.assertEqual(matcher(f"owui-{self.UUID_A}-c-chat"), f"owui:{self.UUID_A}")
        self.assertIsNone(matcher("api-deadbeef"))
        matcher, err = oracle_plugin._parse_api_session_setting("re:^x-([a-z]+)-")
        self.assertEqual(err, "")
        self.assertEqual(matcher("x-alice-1"), "api:alice")
        for bad in ("bogus", "re:(", "re:^nogroup", "re:" + "a" * 300):
            self.assertIsNotNone(oracle_plugin._parse_api_session_setting(bad)[1], bad)


class TestApiServerInitialize(unittest.TestCase):
    """initialize() binds the per-user scope and keeps the route as the key."""

    UUID_A = "11111111-1111-4111-8111-111111111111"
    UUID_B = "22222222-2222-4222-8222-222222222222"

    @staticmethod
    def route(session_id):
        return f"agent:main:api_server:dm:{session_id}"

    def _init(self, mode, api_session, session_id):
        secrets = {
            "OCI_DB_PASSWORD": "pw",
            "OCI_DB_DSN": "db_low",
            "OCI_DB_USER": "MEM",
        }
        if mode is not None:
            secrets["HERMES_ORACLE_SCOPE_MODE"] = mode
        if api_session is not None:
            secrets["HERMES_ORACLE_SCOPE_API_SESSION"] = api_session
        p = oracle_plugin.OracleMemoryProvider()
        with (
            patch.object(
                oracle_plugin,
                "get_secret",
                side_effect=lambda n, d=None: secrets.get(n, d),
            ),
            patch.object(p, "_initialize_pool_locked") as pool,
        ):
            p.initialize(
                "sess-9",
                platform="api_server",
                user_id="api",
                gateway_session_key=self.route(session_id),
                chat_id=session_id,
            )
        return p, pool

    def test_binds_per_user_scope_and_route_key(self):
        sid = f"owui-{self.UUID_A}-chat1-chat"
        p, pool = self._init("required", "owui", sid)
        self.assertEqual(p._scope_id, f"u:owui:{self.UUID_A}")
        self.assertEqual(p._scope_key, self.route(sid))  # the key is the route
        pool.assert_called_once()

    def test_two_chats_of_one_user_share_scope_and_id_prefix(self):
        p1, _ = self._init("required", "owui", f"owui-{self.UUID_A}-chat1-chat")
        p2, _ = self._init("required", "owui", f"owui-{self.UUID_A}-chat2-chat")
        self.assertEqual(p1._scope_id, p2._scope_id)
        self.assertEqual(p1._id_prefix(), p2._id_prefix())
        self.assertNotEqual(
            p1._scope_key, p2._scope_key
        )  # different chats, different keys

    def test_required_no_user_never_opens_a_pool(self):
        p, pool = self._init("required", "owui", "api-0123456789abcdef")
        pool.assert_not_called()
        self.assertIsNone(p._pool)
        self.assertIn("HERMES_ORACLE_SCOPE_MODE=required", p._init_error)
        self.assertIn(
            "not initialized", p.handle_tool_call("oracle_search", {"query": "x"})
        )
        self.assertEqual(p.prefetch("anything"), "")

    def test_auto_no_user_keeps_per_chat_scope(self):
        sid = "api-0123456789abcdef"
        p, pool = self._init("auto", "owui", sid)
        self.assertEqual(p._scope_id, f"u:{self.route(sid)}")
        self.assertEqual(p._scope_key, self.route(sid))
        pool.assert_called_once()

    def test_profile_value_wins_over_environment(self):
        secrets = {
            "OCI_DB_PASSWORD": "pw",
            "OCI_DB_DSN": "db_low",
            "HERMES_ORACLE_SCOPE_MODE": "required",
            "HERMES_ORACLE_SCOPE_API_SESSION": "owui",
        }
        p = oracle_plugin.OracleMemoryProvider()
        with (
            patch.object(
                oracle_plugin,
                "get_secret",
                side_effect=lambda n, d=None: secrets.get(n, d),
            ),
            patch.object(p, "_initialize_pool_locked"),
            patch.dict(os.environ, {"HERMES_ORACLE_SCOPE_API_SESSION": "nosuchpreset"}),
        ):
            p.initialize(
                "sess-9",
                platform="api_server",
                user_id="api",
                gateway_session_key=self.route(f"owui-{self.UUID_A}-c-chat"),
            )
        self.assertEqual(p._scope_id, f"u:owui:{self.UUID_A}")


class TestApiServerCallerKey(unittest.TestCase):
    """The stored key is the route, so the caller's route matches and neither
    another user's route nor the bare user value does."""

    UUID_A = "11111111-1111-4111-8111-111111111111"
    UUID_B = "22222222-2222-4222-8222-222222222222"

    @staticmethod
    def route(session_id):
        return f"agent:main:api_server:dm:{session_id}"

    def test_route_caller_allowed_user_value_refused(self):
        sid = f"owui-{self.UUID_A}-chat1-chat"
        p, _, _ = _provider(f"u:owui:{self.UUID_A}", self.route(sid))
        p._search = MagicMock(return_value=[])
        self.assertIn(
            "No relevant",
            p.handle_tool_call(
                "oracle_search", {"query": "x"}, caller_gsk=self.route(sid)
            ),
        )
        self.assertIn(
            "error",
            p.handle_tool_call(
                "oracle_search",
                {"query": "x"},
                caller_gsk=self.route(f"owui-{self.UUID_B}-c-chat"),
            ),
        )
        # the user value instead of the route is the trap from the issue
        self.assertIn(
            "error",
            p.handle_tool_call(
                "oracle_search", {"query": "x"}, caller_gsk=f"owui:{self.UUID_A}"
            ),
        )


# -- #74: an API-server session without a key, and required mode without the setting --

UUID_A = "11111111-1111-4111-8111-111111111111"
SID_USER = f"owui-{UUID_A}-chat1-chat"  # names a user for both settings below
SID_NOBODY = "api-0123abcd"  # names none
HEADER_KEY = "owui:alice"  # an X-Hermes-Session-Key value, not a route
CUSTOM = "re:^owui-(?P<user>[0-9a-f-]{36})(?:-|$)"
INVALID = "nosuchpreset"
SETTINGS = {"unset": "", "owui": "owui", "custom": CUSTOM, "invalid": INVALID}
USER_IDS = ("api", "u-7731-zed", None)  # the constant Hermes sends, another value, none


def _route(session_id, agent="main"):
    return f"agent:{agent}:api_server:dm:{session_id}"


KEYS = {
    "none": None,
    "empty": "",
    "empty user part": "owui:",
    "not a route": HEADER_KEY,
    "route, user": _route(SID_USER),
    "route, no user": _route(SID_NOBODY),
}
# Outcomes. A scope is spelled out; a refusal is named by the words its
# message must carry (REFUSALS below).
PER_CHAT_USER, PER_CHAT_NOBODY = "u:" + _route(SID_USER), "u:" + _route(SID_NOBODY)
BY_KEY = "u:" + HEADER_KEY
NO_KEY, NO_SETTING, NO_USER, BAD_SETTING = (
    "no key",
    "no setting",
    "no user",
    "bad setting",
)
REFUSALS = {
    # (outcome, mode) -> words of the message
    (NO_KEY, "auto"): (
        "HERMES_ORACLE_SCOPE_MODE=auto",
        "without a session route or key",
        "no memory",
    ),
    (NO_KEY, "required"): (
        "HERMES_ORACLE_SCOPE_MODE=required",
        "without a session route or key",
    ),
    (NO_SETTING, "required"): (
        "HERMES_ORACLE_SCOPE_MODE=required",
        "HERMES_ORACLE_SCOPE_API_SESSION is not set",
        "HERMES_ORACLE_SCOPE_API_SESSION=owui",
        "Open WebUI",
        "re:<pattern>",
    ),
    (NO_USER, "required"): ("HERMES_ORACLE_SCOPE_MODE=required", "names no user"),
    (BAD_SETTING, "auto"): (
        "HERMES_ORACLE_SCOPE_API_SESSION",
        "neither a known preset",
    ),
    (BAD_SETTING, "required"): (
        "HERMES_ORACLE_SCOPE_API_SESSION",
        "neither a known preset",
    ),
}
# (mode, setting) -> the outcome for each key of KEYS, in its order:
#   none, empty, empty user part, not a route, route + user, route + no user
CASES = {
    ("auto", "unset"): (NO_KEY, NO_KEY, NO_KEY, BY_KEY, PER_CHAT_USER, PER_CHAT_NOBODY),
    ("auto", "owui"): (
        NO_KEY,
        NO_KEY,
        NO_KEY,
        BY_KEY,
        f"u:owui:{UUID_A}",
        PER_CHAT_NOBODY,
    ),
    ("auto", "custom"): (
        NO_KEY,
        NO_KEY,
        NO_KEY,
        BY_KEY,
        f"u:api:{UUID_A}",
        PER_CHAT_NOBODY,
    ),
    ("auto", "invalid"): (BAD_SETTING,) * 6,
    ("required", "unset"): (NO_KEY, NO_KEY, NO_KEY, BY_KEY, NO_SETTING, NO_SETTING),
    ("required", "owui"): (NO_KEY, NO_KEY, NO_KEY, BY_KEY, f"u:owui:{UUID_A}", NO_USER),
    ("required", "custom"): (
        NO_KEY,
        NO_KEY,
        NO_KEY,
        BY_KEY,
        f"u:api:{UUID_A}",
        NO_USER,
    ),
    ("required", "invalid"): (BAD_SETTING,) * 6,
}
# What a refusal must never carry: the session ids, the routes, the keys and
# the user ids of this table ("api" is checked as written: the messages say
# "API-server").
PRIVATE = (
    SID_USER,
    SID_NOBODY,
    UUID_A,
    _route(SID_USER),
    _route(SID_NOBODY),
    "agent:main",
    ":dm:",
    HEADER_KEY,
    "alice",
    "owui:",
    "api",
    "u-7731-zed",
    "sess-9",
)


def _api_kwargs(key, user_id, platform="api_server"):
    kwargs = {"platform": platform, "chat_type": "dm"}
    if key is not None:
        kwargs["gateway_session_key"] = key
    if user_id is not None:
        kwargs["user_id"] = user_id
    return kwargs


def _all_cases():
    for (mode, setting), outcomes in CASES.items():
        for (key_name, key), outcome in zip(KEYS.items(), outcomes, strict=True):
            for user_id in USER_IDS:
                yield mode, setting, key_name, key, user_id, outcome


class TestApiServerCaseTable(unittest.TestCase):
    """#74: mode x setting x key x user id on platform api_server. The user
    id never changes an outcome: it is the same constant for every API caller."""

    def test_every_case(self):
        seen = 0
        for mode, setting, key_name, key, user_id, outcome in _all_cases():
            with self.subTest(
                mode=mode, setting=setting, key=key_name, user_id=user_id
            ):
                d = oracle_plugin._derive_scope(
                    mode, _api_kwargs(key, user_id), api_session=SETTINGS[setting]
                )
                seen += 1
                if (outcome, mode) in REFUSALS:
                    self.assertEqual((d.scope, d.key, d.inherited), (None, "", False))
                    for words in REFUSALS[(outcome, mode)]:
                        self.assertIn(words, d.error)
                else:
                    self.assertEqual(
                        (d.scope, d.key, d.error, d.inherited),
                        (outcome, key, "", False),
                    )
        self.assertEqual(seen, 2 * 4 * 6 * 3)

    def test_the_table_names_a_refusal_only_where_one_is_defined(self):
        for (mode, _setting), outcomes in CASES.items():
            for outcome in outcomes:
                if not outcome.startswith("u:"):
                    self.assertIn((outcome, mode), REFUSALS)

    def test_off_is_unchanged_for_every_case(self):
        for _mode, setting, key_name, key, user_id, _outcome in _all_cases():
            for mode in ("off", "", " OFF "):
                with self.subTest(
                    mode=mode, setting=setting, key=key_name, user_id=user_id
                ):
                    d = oracle_plugin._derive_scope(
                        mode, _api_kwargs(key, user_id), api_session=SETTINGS[setting]
                    )
                    self.assertEqual(tuple(d[:4]), (None, "", "", False))
                    self.assertEqual(d.warning, "")

    def test_no_refusal_carries_a_session_id_a_route_a_key_or_a_user_id(self):
        refused = 0
        for mode, setting, key_name, key, user_id, outcome in _all_cases():
            if (outcome, mode) not in REFUSALS or outcome == BAD_SETTING:
                continue
            d = oracle_plugin._derive_scope(
                mode, _api_kwargs(key, user_id), api_session=SETTINGS[setting]
            )
            refused += 1
            for private in PRIVATE:
                self.assertNotIn(private, d.error, (mode, setting, key_name, user_id))
        self.assertEqual(refused, (9 + 13) * 3)  # auto, required
        # an invalid setting is echoed (it is the operator's own value), nothing of the session is
        for mode, setting, key_name, key, user_id, outcome in _all_cases():
            if outcome == BAD_SETTING:
                d = oracle_plugin._derive_scope(
                    mode, _api_kwargs(key, user_id), api_session=INVALID
                )
                for private in PRIVATE:
                    self.assertNotIn(private, d.error, (mode, key_name, user_id))

    def test_the_two_snippets_of_the_issue(self):
        # 1. no route, the setting set, required: was u:api_server:api
        d = oracle_plugin._derive_scope(
            "required", {"platform": "api_server", "user_id": "api"}, api_session="owui"
        )
        self.assertIsNone(d.scope)
        self.assertIn("HERMES_ORACLE_SCOPE_MODE=required", d.error)
        self.assertIn("without a session route or key", d.error)
        # 2. the setting unset, required: was a scope per chat
        d = oracle_plugin._derive_scope(
            "required",
            {
                "platform": "api_server",
                "user_id": "api",
                "gateway_session_key": "agent:main:api_server:dm:api-0123abcd",
            },
            api_session="",
        )
        self.assertIsNone(d.scope)
        self.assertIn("HERMES_ORACLE_SCOPE_API_SESSION is not set", d.error)

    def test_the_user_id_is_never_the_identity(self):
        # whatever Hermes passes there, no scope is built from platform + user id
        for mode in ("auto", "required"):
            for user_id in ("api", "7", 7, "alice", "api_server"):
                for setting in ("", "owui"):
                    d = oracle_plugin._derive_scope(
                        mode,
                        {"platform": "api_server", "user_id": user_id},
                        api_session=setting,
                    )
                    self.assertIsNone(d.scope, (mode, user_id, setting))
                    self.assertNotEqual(d.error, "")
            # no session gets the operator's rows either
            d = oracle_plugin._derive_scope(mode, {"platform": "api_server"})
            self.assertIsNone(d.scope)

    def test_platform_is_matched_as_hermes_sends_it(self):
        d = oracle_plugin._derive_scope(
            "auto", {"platform": " api_server ", "user_id": "api"}
        )
        self.assertIsNone(d.scope)

    def test_fork_is_decided_before_the_api_server_rules(self):
        parent, _, _ = _provider(ALICE, _route(SID_USER))
        fork = {
            "platform": "api_server",
            "agent_context": "subagent",
            "parent_session_id": "p1",
            "user_id": "api",
        }
        for mode in ("auto", "required"):
            d = oracle_plugin._derive_scope(
                mode, fork, parent=parent
            )  # no key, the setting unset
            self.assertEqual(
                (d.scope, d.key, d.error, d.inherited),
                (ALICE, _route(SID_USER), "", True),
            )
            d = oracle_plugin._derive_scope(mode, fork)
            self.assertIsNone(d.scope)
            self.assertIn("parent", d.error)


class TestOtherPlatformsUnchanged(unittest.TestCase):
    """#74 changes api_server only. The outcomes of every other platform,
    with and without HERMES_ORACLE_SCOPE_API_SESSION. The class reads the
    warning with getattr so that it runs as it is on the commit before #74,
    where it passes too."""

    TELEGRAM_KEY = "agent:main:telegram:dm:42"
    # (mode, kwargs) -> scope, or the words of the refusal
    TABLE = (
        # a gateway platform with a session key
        (
            "auto",
            {
                "platform": "telegram",
                "gateway_session_key": TELEGRAM_KEY,
                "user_id": "42",
            },
            "u:" + TELEGRAM_KEY,
        ),
        (
            "required",
            {
                "platform": "telegram",
                "gateway_session_key": TELEGRAM_KEY,
                "user_id": "42",
            },
            "u:" + TELEGRAM_KEY,
        ),
        (
            "required",
            {
                "platform": "discord",
                "gateway_session_key": "agent:main:discord:group:9",
            },
            "u:agent:main:discord:group:9",
        ),
        # a key shaped like an API-server route on another platform is a key like any other
        (
            "required",
            {"platform": "telegram", "gateway_session_key": _route(SID_USER)},
            "u:" + _route(SID_USER),
        ),
        ("auto", {"gateway_session_key": HEADER_KEY}, BY_KEY),
        # platform + user id
        ("auto", {"platform": "telegram", "user_id": "42"}, "u:telegram:42"),
        ("required", {"platform": "telegram", "user_id": 42}, "u:telegram:42"),
        ("required", {"platform": "webui", "user_id": "api"}, "u:webui:api"),
        ("auto", {"platform": "api", "user_id": "api"}, "u:api:api"),
        # local platforms: the operator
        ("auto", {"platform": "cli"}, "global"),
        ("required", {"platform": "cli"}, "global"),
        ("required", {"platform": "tui"}, "global"),
        ("required", {"platform": "cron"}, "global"),
        ("required", {"platform": "local"}, "global"),
        ("required", {"platform": "curator"}, "global"),
        ("required", {"platform": "cli", "user_id": "7"}, "u:cli:7"),
        # no identity
        ("auto", {"platform": "telegram"}, "global"),
        ("auto", {"platform": "webui", "gateway_session_key": "owui:"}, "global"),
        ("auto", {}, "global"),
        (
            "required",
            {"platform": "telegram"},
            "no session key or user id on platform 'telegram'",
        ),
        (
            "required",
            {"platform": "webui", "gateway_session_key": ""},
            "no session key or user id on platform 'webui'",
        ),
        ("required", {}, "no session key or user id on platform 'unknown'"),
        (
            "required",
            {"platform": "telegram", "user_id": True},
            "no session key or user id on platform 'telegram'",
        ),
    )

    def test_outcomes(self):
        for mode, kwargs, expected in self.TABLE:
            for setting in SETTINGS.values():
                with self.subTest(mode=mode, kwargs=kwargs, setting=setting):
                    d = oracle_plugin._derive_scope(
                        mode, dict(kwargs), api_session=setting
                    )
                    self.assertEqual(getattr(d, "warning", ""), "")
                    if expected == "global" or expected.startswith("u:"):
                        key = oracle_plugin._scope_key(
                            kwargs.get("gateway_session_key")
                        )
                        self.assertEqual(
                            (d.scope, d.key, d.error, d.inherited),
                            (expected, key, "", False),
                        )
                    else:
                        self.assertEqual((d.scope, d.key), (None, ""))
                        self.assertEqual(
                            d.error,
                            f"HERMES_ORACLE_SCOPE_MODE=required: {expected}, so no memory scope can be bound",
                        )

    def test_fork_on_another_platform(self):
        parent, _, _ = _provider(ALICE, "owui:alice")
        fork = {
            "platform": "subagent",
            "agent_context": "subagent",
            "parent_session_id": "p1",
        }
        for setting in SETTINGS.values():
            d = oracle_plugin._derive_scope(
                "required", fork, parent=parent, api_session=setting
            )
            self.assertEqual(
                (d.scope, d.key, d.error, d.inherited), (ALICE, "owui:alice", "", True)
            )


def _initialize(mode, api_session, session_id="sess-9", provider=None, **kwargs):
    """initialize() with a mocked pool; returns (provider, the pool mock)."""
    secrets = {
        "OCI_DB_PASSWORD": "pw",
        "OCI_DB_DSN": "db_low",
        "OCI_DB_USER": "MEM",
        "HERMES_ORACLE_SCOPE_MODE": mode,
    }
    if api_session:
        secrets["HERMES_ORACLE_SCOPE_API_SESSION"] = api_session
    p = provider or oracle_plugin.OracleMemoryProvider()
    with (
        patch.object(
            oracle_plugin, "get_secret", side_effect=lambda n, d=None: secrets.get(n, d)
        ),
        patch.dict(os.environ, {}, clear=False),
        patch.object(p, "_initialize_pool_locked") as pool,
    ):
        os.environ.pop("HERMES_ORACLE_SCOPE_API_SESSION", None)
        os.environ.pop("HERMES_ORACLE_SCOPE_MODE", None)
        p.initialize(session_id, **kwargs)
    return p, pool


class TestApiServerRefusedSession(unittest.TestCase):
    """#74 through initialize(): a refused API-server session has no pool, is
    not in the live registry, says why in its prompt line and answers every
    tool call with the error. The chat itself is not stopped: initialize()
    returns, and every hook returns."""

    REFUSED = (
        # mode, setting, kwargs, words of the reason
        (
            "auto",
            "",
            {"platform": "api_server", "user_id": "api"},
            (
                "HERMES_ORACLE_SCOPE_MODE=auto",
                "without a session route or key",
                "no memory",
            ),
        ),
        (
            "auto",
            "owui",
            {"platform": "api_server", "user_id": "api", "gateway_session_key": ""},
            (
                "HERMES_ORACLE_SCOPE_MODE=auto",
                "without a session route or key",
                "no memory",
            ),
        ),
        (
            "required",
            "",
            {"platform": "api_server", "user_id": "api"},
            ("HERMES_ORACLE_SCOPE_MODE=required", "without a session route or key"),
        ),
        (
            "required",
            "owui",
            {"platform": "api_server", "user_id": "api"},
            ("HERMES_ORACLE_SCOPE_MODE=required", "without a session route or key"),
        ),
        (
            "required",
            "",
            {
                "platform": "api_server",
                "user_id": "api",
                "gateway_session_key": _route(SID_USER),
            },
            (
                "HERMES_ORACLE_SCOPE_MODE=required",
                "HERMES_ORACLE_SCOPE_API_SESSION=owui",
                "re:<pattern>",
            ),
        ),
    )

    def test_no_pool_no_registry_entry_and_the_reason_everywhere(self):
        for mode, setting, kwargs, words in self.REFUSED:
            with self.subTest(mode=mode, setting=setting, kwargs=kwargs):
                with self.assertLogs(oracle_plugin.logger, level="ERROR") as logs:
                    p, pool = _initialize(mode, setting, **kwargs)
                pool.assert_not_called()
                self.assertIsNone(p._pool)
                self.assertFalse(p._initialized)
                self.assertIsNone(p._scope_id)
                with oracle_plugin._LIVE_PROVIDERS_LOCK:
                    self.assertNotIn(p, oracle_plugin._LIVE_PROVIDERS)
                self.assertIsNone(oracle_plugin._live_provider_of_session("sess-9"))
                errors = [
                    r.getMessage() for r in logs.records if r.levelname == "ERROR"
                ]
                self.assertEqual(len(errors), 1)
                block = p.system_prompt_block()
                self.assertTrue(
                    block.startswith("# Oracle 26ai Memory\nUnavailable ("), block
                )
                replies = [
                    p.handle_tool_call(
                        tool, {"query": "x", "content": "x", "memory_id": "m"}
                    )
                    for tool in sorted(
                        oracle_plugin.OracleMemoryProvider._TOOL_HANDLERS
                    )
                ]
                self.assertEqual(len(replies), 8)
                for text in [errors[0], block, p.health()["init_error"]] + replies:
                    for part in words:
                        self.assertIn(part, text)
                    for private in PRIVATE:
                        self.assertNotIn(private, text)
                for reply in replies:
                    self.assertEqual(list(json.loads(reply)), ["error"])
                    self.assertTrue(
                        json.loads(reply)["error"].startswith(
                            "Oracle memory not initialized: "
                        )
                    )

    def test_nothing_is_read_or_written_and_the_hooks_return(self):
        for mode, setting, kwargs, _words in self.REFUSED:
            with self.subTest(mode=mode, setting=setting, kwargs=kwargs):
                with self.assertLogs(oracle_plugin.logger, level="ERROR"):
                    p, pool = _initialize(mode, setting, **kwargs)
                # Nothing is reported either: the refusal was the report (#103).
                with (
                    patch.object(oracle_plugin, "_acquire_shared_pool") as create_pool,
                    patch.object(p, "_search") as search,
                    patch.object(p, "_insert") as insert,
                    self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
                ):
                    p.on_turn_start(1, "what did we decide about the launch date")
                    p.queue_prefetch("what did we decide about the launch date")
                    self.assertEqual(
                        p.prefetch("what did we decide about the launch date"), ""
                    )
                    p.sync_turn(
                        "what did we decide about the launch date",
                        "the tenth",
                        session_id="sess-9",
                    )
                    p.on_memory_write("add", "memory", "the launch date is the tenth")
                    p.on_session_end(
                        [
                            {
                                "role": "user",
                                "content": "what did we decide about the launch date",
                            }
                        ]
                    )
                create_pool.assert_not_called()
                search.assert_not_called()
                insert.assert_not_called()
                pool.assert_not_called()
                self.assertIsNone(p._pool)
                self.assertTrue(p._write_queue.empty())
                self.assertIsNone(p._write_worker)

    def test_a_refusal_retires_an_earlier_pool_in_auto_as_in_required(self):
        for mode in ("auto", "required"):
            p = oracle_plugin.OracleMemoryProvider()
            p._pool, p._initialized = MagicMock(), True
            oracle_plugin._register_live_provider(p)
            with self.assertLogs(oracle_plugin.logger, level="ERROR"):
                _, pool = _initialize(
                    mode, "", provider=p, platform="api_server", user_id="api"
                )
            pool.assert_not_called()
            self.assertIsNone(p._pool, mode)
            self.assertFalse(p._initialized, mode)
            with oracle_plugin._LIVE_PROVIDERS_LOCK:
                self.assertNotIn(p, oracle_plugin._LIVE_PROVIDERS)

    def test_a_fork_of_a_refused_session_is_refused_too(self):
        for mode, setting, kwargs, _words in self.REFUSED:
            with self.subTest(mode=mode, setting=setting, kwargs=kwargs):
                with self.assertLogs(oracle_plugin.logger, level="ERROR"):
                    parent, _ = _initialize(
                        mode, setting, session_id="parent-1", **kwargs
                    )
                    fork, pool = _initialize(
                        mode,
                        setting,
                        session_id="fork-1",
                        platform="subagent",
                        agent_context="subagent",
                        parent_session_id="parent-1",
                        gateway_session_key=kwargs.get("gateway_session_key"),
                    )
                pool.assert_not_called()
                self.assertIsNone(fork._pool)
                self.assertIsNone(fork._scope_id)
                self.assertIn(f"HERMES_ORACLE_SCOPE_MODE={mode}", fork._init_error)
                self.assertIn(
                    "parent session has no live memory provider", fork._init_error
                )
                self.assertIs(parent._pool, None)

    def test_header_keyed_session_still_starts(self):
        # Hermes versions that pass the X-Hermes-Session-Key value as the key
        for mode in ("auto", "required"):
            for setting in ("", "owui"):
                p, pool = _initialize(
                    mode, setting, platform="api_server", gateway_session_key=HEADER_KEY
                )
                self.assertEqual(
                    (p._scope_id, p._scope_key, p._init_error), (BY_KEY, HEADER_KEY, "")
                )
                pool.assert_called_once()


class TestApiServerPerChatWarning(unittest.TestCase):
    """#74: auto mode without the setting keeps the scope per chat and says so
    once per process."""

    def setUp(self):
        oracle_plugin._reset_api_per_chat_warning()
        self.addCleanup(oracle_plugin._reset_api_per_chat_warning)

    def _warnings(self, mode, setting, refused=False, **kwargs):
        """The WARNING records of one initialize(). *refused*: it ends in a
        refusal, which is one ERROR record."""
        with self.assertLogs(oracle_plugin.logger, level="DEBUG") as logs:
            oracle_plugin.logger.debug("so that assertLogs has a record")
            p, _ = _initialize(mode, setting, **kwargs)
        self.assertEqual(
            [r.levelname for r in logs.records].count("ERROR"), 1 if refused else 0
        )
        self.assertEqual(bool(p._init_error), refused)
        return [r.getMessage() for r in logs.records if r.levelname == "WARNING"]

    def _chat(self, n, platform="api_server"):
        return {
            "platform": platform,
            "user_id": "api",
            "gateway_session_key": _route(f"chat-{n}"),
        }

    def test_once_for_many_sessions_and_again_after_a_reset(self):
        first = self._warnings("auto", "", **self._chat(1))
        self.assertEqual(len(first), 1)
        for words in (
            "HERMES_ORACLE_SCOPE_MODE=auto",
            "HERMES_ORACLE_SCOPE_API_SESSION",
            "a memory scope of its own",
            "owui",
            "re:<pattern>",
            "once per process",
        ):
            self.assertIn(words, first[0])
        for private in PRIVATE + ("chat-1",):
            self.assertNotIn(private, first[0])
        for n in range(2, 12):
            self.assertEqual(self._warnings("auto", "", **self._chat(n)), [])
        oracle_plugin._reset_api_per_chat_warning()
        self.assertEqual(self._warnings("auto", "", **self._chat(12)), first)
        self.assertEqual(self._warnings("auto", "", **self._chat(13)), [])

    def test_the_session_still_gets_its_per_chat_scope(self):
        p, pool = _initialize("auto", "", **self._chat(1))
        self.assertEqual(
            (p._scope_id, p._scope_key, p._init_error),
            ("u:" + _route("chat-1"), _route("chat-1"), ""),
        )
        pool.assert_called_once()

    def test_not_in_required(self):
        self.assertEqual(
            self._warnings("required", "", refused=True, **self._chat(1)), []
        )
        self.assertEqual(
            len(self._warnings("auto", "", **self._chat(2))), 1
        )  # it was not used up

    def test_not_with_the_setting_set(self):
        self.assertEqual(
            self._warnings("auto", "owui", **self._chat(1)), []
        )  # names no user: per chat, by choice
        self.assertEqual(
            self._warnings(
                "auto",
                "owui",
                platform="api_server",
                user_id="api",
                gateway_session_key=_route(SID_USER),
            ),
            [],
        )
        self.assertEqual(self._warnings("auto", CUSTOM, **self._chat(2)), [])
        self.assertEqual(
            self._warnings("auto", INVALID, refused=True, **self._chat(3)), []
        )
        self.assertEqual(len(self._warnings("auto", "", **self._chat(4))), 1)

    def test_not_without_a_route_and_not_in_off(self):
        self.assertEqual(
            self._warnings(
                "auto", "", platform="api_server", gateway_session_key=HEADER_KEY
            ),
            [],
        )
        self.assertEqual(
            self._warnings(
                "auto", "", refused=True, platform="api_server", user_id="api"
            ),
            [],
        )
        self.assertEqual(self._warnings("off", "", **self._chat(1)), [])
        self.assertEqual(len(self._warnings("auto", "", **self._chat(2))), 1)

    def test_not_on_other_platforms(self):
        for platform in ("telegram", "webui", "cli", "discord"):
            self.assertEqual(
                self._warnings("auto", "", **self._chat(1, platform=platform)), []
            )
            self.assertEqual(
                self._warnings("auto", "", platform=platform, user_id="42"), []
            )
        self.assertEqual(len(self._warnings("auto", "", **self._chat(2))), 1)

    def test_not_for_a_fork(self):
        self.assertEqual(
            self._warnings(
                "auto",
                "",
                refused=True,
                platform="api_server",
                agent_context="subagent",
                parent_session_id="nobody",
                user_id="api",
                gateway_session_key=_route("chat-1"),
            ),
            [],
        )
        self.assertEqual(len(self._warnings("auto", "", **self._chat(2))), 1)

    def test_one_warning_when_many_threads_start_at_once(self):
        import threading

        workers, start = 16, threading.Barrier(16)
        seen, failures = [], []

        def run():
            try:
                start.wait(timeout=30)
                seen.append(oracle_plugin._api_per_chat_warning_due())
            except Exception as exc:  # pragma: no cover - reported below
                failures.append(exc)

        threads = [threading.Thread(target=run) for _ in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(failures, [])
        self.assertEqual(sorted(seen), [False] * (workers - 1) + [True])

    def test_derivation_itself_logs_nothing_and_keeps_no_state(self):
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            for _ in range(3):
                d = oracle_plugin._derive_scope("auto", self._chat(1))
                self.assertEqual(d.scope, "u:" + _route("chat-1"))
                self.assertIn("a memory scope of its own", d.warning)


if __name__ == "__main__":
    unittest.main()
