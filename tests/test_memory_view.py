"""The memory view's backend (dashboard/memory_view.py, dashboard/plugin_api.py):
read-only, bounded, shared memory only, and no driver text on the page.
Fully mocked; no database, no Hermes, no web framework."""

import json
import os
import re
import sys
import types
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)
dashboard_dir = os.path.join(root_dir, "dashboard")
if dashboard_dir not in sys.path:
    sys.path.insert(0, dashboard_dir)

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402
import memory_view as mv  # noqa: E402

REPO = Path(root_dir)
T0 = datetime(2026, 12, 1, 12, 0, 0)
T1 = datetime(2026, 12, 2, 12, 0, 0)


def _fact(mid, tags=(), snippet="text", created=T0, embedded=True, chars=4):
    return {
        "memory_id": mid,
        "target": "memory",
        "created": created,
        "updated": created,
        "tags": list(tags),
        "kind": "",
        "snippet": snippet,
        "chars": chars,
        "embedded": embedded,
    }


def _provider(rows=(), scope=None):
    """A provider whose pooled connection answers every statement with
    *rows*; returns (provider, cursor)."""
    provider = MagicMock()
    provider._table = "HERMES_AGENT_MEMORY"
    provider._scope_id = scope
    provider._search_ms = 30000
    provider._show_id.side_effect = lambda stored: stored
    conn, cur = MagicMock(), MagicMock()
    cur.fetchall.return_value = list(rows)
    conn.cursor.return_value.__enter__.return_value = cur
    provider._acquire_checked.return_value.__enter__.return_value = conn
    provider._conn = conn
    return provider, cur


def _sql(cur):
    return [call.args[0] for call in cur.execute.call_args_list]


class TestItOnlyReads(unittest.TestCase):
    def test_no_statement_of_the_module_writes(self):
        for name in ("memory_view.py", "plugin_api.py"):
            source = (REPO / "dashboard" / name).read_text(encoding="utf-8")
            for word in (
                "INSERT",
                "UPDATE ",
                "DELETE",
                "MERGE",
                "DROP",
                "ALTER",
                "TRUNCATE",
            ):
                with self.subTest(file=name, word=word):
                    self.assertNotRegex(source, rf"(?m)^\s+{word}\b")
                    self.assertNotIn(f'"{word}', source)
            self.assertNotIn(".commit(", source)

    def test_every_statement_is_serial_bounded_and_under_the_search_timeout(self):
        provider, cur = _provider()
        mv.fact_rows(oracle_plugin, provider, limit=10)
        mv.skill_rows(oracle_plugin, provider)
        mv.skill_use_counts(oracle_plugin, provider)
        mv.similar_pairs(oracle_plugin, provider, limit=10)
        statements = _sql(cur)
        self.assertEqual(len(statements), 4)
        for sql in statements:
            self.assertIn("NO_PARALLEL", sql)
            self.assertIn("FETCH FIRST", sql)
            self.assertTrue(sql.lstrip().upper().startswith(("SELECT", "WITH")))
        self.assertEqual(provider._conn.call_timeout, 30000)

    def test_the_limit_and_the_window_are_clamped(self):
        self.assertEqual(mv.clamp_limit(10**9), mv.MAX_LIMIT)
        self.assertEqual(mv.clamp_limit(0), 1)
        self.assertEqual(mv.clamp_limit("x"), mv.DEFAULT_LIMIT)
        self.assertEqual(mv.clamp_limit(None), mv.DEFAULT_LIMIT)
        self.assertEqual(mv.clamp_days(-5), 0)
        self.assertEqual(mv.clamp_days("x"), 0)
        self.assertEqual(mv.clamp_days(10**9), 3650)


class TestSharedMemoryOnly(unittest.TestCase):
    def setUp(self):
        mv.forget_providers()

    def tearDown(self):
        mv.forget_providers()

    def _plugin(self, mode, pool=True, reason=""):
        plugin = MagicMock()
        plugin._setting.side_effect = lambda name, default="": (
            mode if name == "HERMES_ORACLE_SCOPE_MODE" else default
        )
        built = plugin.OracleMemoryProvider.return_value
        built._pool = object() if pool else None
        built._init_error = reason
        return plugin

    def test_a_host_with_a_memory_per_user_is_refused_before_a_provider_exists(self):
        for mode in ("auto", "required", "AUTO", " required ", "anything-else"):
            with self.subTest(mode=mode):
                plugin = self._plugin(mode)
                with self.assertRaises(mv.Unavailable) as refused:
                    mv.provider_for(plugin, "/home/x/.hermes")
                self.assertIn("per user", str(refused.exception))
                plugin.OracleMemoryProvider.assert_not_called()

    def test_scoping_off_builds_one_provider_a_home(self):
        for mode in ("", "off", "OFF"):
            mv.forget_providers()
            plugin = self._plugin(mode)
            first = mv.provider_for(plugin, "/a")
            self.assertIs(mv.provider_for(plugin, "/a"), first)
            self.assertEqual(plugin.OracleMemoryProvider.call_count, 1)
            first.initialize.assert_called_once_with(
                "memory-view", hermes_home="/a", platform="local"
            )
            mv.provider_for(plugin, "/b")
            self.assertEqual(plugin.OracleMemoryProvider.call_count, 2)

    def test_the_refusal_is_checked_again_on_a_held_provider(self):
        plugin = self._plugin("off")
        mv.provider_for(plugin, "/a")
        plugin._setting.side_effect = lambda name, default="": "required"
        with self.assertRaises(mv.Unavailable):
            mv.provider_for(plugin, "/a")

    def test_no_pool_is_the_providers_own_reason(self):
        plugin = self._plugin("off", pool=False, reason="Oracle memory is off here.")
        with self.assertRaises(mv.Unavailable) as refused:
            mv.provider_for(plugin, "/a")
        self.assertEqual(str(refused.exception), "Oracle memory is off here.")
        with self.assertRaises(mv.Unavailable):  # and it is not held
            mv.provider_for(plugin, "/a")
        self.assertEqual(plugin.OracleMemoryProvider.call_count, 2)

    def test_a_provider_bound_to_a_scope_reads_that_scope_alone(self):
        provider, cur = _provider(scope="u:someone")
        mv.fact_rows(oracle_plugin, provider, limit=5)
        mv.skill_use_counts(oracle_plugin, provider)
        mv.similar_pairs(oracle_plugin, provider, limit=5)
        for call in cur.execute.call_args_list:
            self.assertIn("scope_id = :scope", call.args[0])
            self.assertEqual(call.args[1]["scope"], "u:someone")

    def test_without_a_scope_there_is_no_scope_condition(self):
        provider, cur = _provider()
        mv.fact_rows(oracle_plugin, provider, limit=5)
        self.assertNotIn(":scope", _sql(cur)[0])


class TestFactRows(unittest.TestCase):
    def test_the_usage_log_is_not_a_memory_and_the_window_is_bound(self):
        provider, cur = _provider()
        mv.fact_rows(oracle_plugin, provider, limit=7, days=30)
        sql, binds = cur.execute.call_args.args[:2]
        self.assertIn("role = 'fact'", sql)
        self.assertIn("<> 'skill_usage'", sql)
        self.assertIn("NUMTODSINTERVAL(:days, 'DAY')", sql)
        self.assertEqual(
            (binds["lim"], binds["days"], binds["snip"]), (7, 30, mv.SNIPPET_CHARS)
        )

    def test_rows_are_shaped_and_counted(self):
        meta = json.dumps({"tags": ["global", "project:x", 5], "kind": "handoff"})
        provider, _ = _provider(
            [
                ("fact:a", "user", T0, T1, meta, "first line\nsecond", 900, 1, 42),
                ("fact:b", None, T0, None, None, None, None, 0, 42),
            ]
        )
        rows, matching = mv.fact_rows(oracle_plugin, provider, limit=2)
        self.assertEqual(matching, 42)
        self.assertEqual(
            rows[0],
            {
                "memory_id": "fact:a",
                "target": "user",
                "created": T0,
                "updated": T1,
                "tags": ["global", "project:x"],
                "kind": "handoff",
                "snippet": "first line\nsecond",
                "chars": 900,
                "embedded": True,
            },
        )
        self.assertEqual(
            (
                rows[1]["target"],
                rows[1]["updated"],
                rows[1]["tags"],
                rows[1]["snippet"],
            ),
            ("memory", T0, [], ""),
        )
        self.assertFalse(rows[1]["embedded"])


class TestBuildGraph(unittest.TestCase):
    def _graph(self, facts, skills=(), uses=None, pairs=(), matching=None):
        return mv.build_graph(
            list(facts),
            len(facts) if matching is None else matching,
            list(skills),
            dict(uses or {}),
            list(pairs),
        )

    def _node(self, graph, node_id):
        return next(n for n in graph["nodes"] if n["id"] == node_id)

    def test_a_tag_two_rows_share_is_a_node_and_a_handling_tag_is_not(self):
        graph = self._graph(
            [
                _fact("a", ["global", "project:x", "session:s1", "pending", "wal"]),
                _fact("b", ["global", "project:x", "user:u1", "lonely"]),
            ]
        )
        tags = [n["id"] for n in graph["nodes"] if n["kind"] == "tag"]
        self.assertEqual(tags, ["tag:project:x"])
        self.assertEqual(self._node(graph, "tag:project:x")["count"], 2)
        self.assertEqual(
            sorted(
                (e["source"], e["target"]) for e in graph["edges"] if e["kind"] == "tag"
            ),
            [("a", "tag:project:x"), ("b", "tag:project:x")],
        )

    def test_at_most_the_stated_number_of_tag_nodes(self):
        facts = [
            _fact(f"m{i}-{j}", [f"t{i:03d}"])
            for i in range(mv.TAG_NODES_MAX + 5)
            for j in range(2)
        ]
        graph = self._graph(facts)
        self.assertEqual(graph["stats"]["tags"], mv.TAG_NODES_MAX)

    def test_what_a_row_is_shows(self):
        graph = self._graph(
            [
                _fact("wal_1_x", ["pending", "wal"]),
                _fact("instruction:x", ["global", "instruction"]),
                _fact("handoff:p:t", ["handoff"]),
                _fact("fact_0123456789abcdef", [], snippet="  The first line.\nMore."),
                _fact("fact_fedcba9876543210", [], snippet="x" * 200, embedded=False),
            ]
        )
        self.assertTrue(self._node(graph, "wal_1_x")["staging"])
        self.assertTrue(self._node(graph, "instruction:x")["instruction"])
        self.assertTrue(self._node(graph, "handoff:p:t")["handoff"])
        self.assertEqual(self._node(graph, "handoff:p:t")["label"], "handoff:p:t")
        self.assertEqual(
            self._node(graph, "fact_0123456789abcdef")["label"], "The first line."
        )
        self.assertEqual(len(self._node(graph, "fact_fedcba9876543210")["label"]), 81)
        self.assertEqual(
            self._node(graph, "wal_1_x")["created_at"], "2026-12-01T12:00:00Z"
        )
        self.assertEqual(graph["stats"]["staging"], 1)
        self.assertEqual(graph["stats"]["not_embedded"], 1)

    def test_related_lines_are_capped_a_node_and_stay_inside_the_picked_rows(self):
        facts = [_fact(name) for name in "abcde"]
        pairs = [
            ("a", "b", 0.01),
            ("a", "c", 0.02),
            ("a", "d", 0.03),
            ("a", "e", 0.04),  # a's fourth
            ("b", "zz", 0.05),  # zz is not a picked row
            ("d", "e", 0.2),
        ]
        graph = self._graph(facts, pairs=pairs)
        similar = [
            (e["source"], e["target"]) for e in graph["edges"] if e["kind"] == "similar"
        ]
        self.assertEqual(similar, [("a", "b"), ("a", "c"), ("a", "d"), ("d", "e")])
        self.assertEqual(graph["stats"]["similar_edges"], 4)
        self.assertEqual(mv.SIMILAR_PER_NODE, 3)

    def test_a_skill_is_one_node_whatever_the_number_of_hosts(self):
        skills = [
            {"name": "deploy-site", "host": "h2", "chunks": 3, "first": T1, "last": T1},
            {"name": "deploy-site", "host": "h1", "chunks": 4, "first": T0, "last": T0},
            {"name": "audit", "host": "h1", "chunks": 1, "first": T0, "last": T0},
        ]
        graph = self._graph([], skills=skills, uses={"deploy-site": 9})
        node = self._node(graph, "skill:deploy-site")
        self.assertEqual(
            (node["hosts"], node["chunks"], node["uses"]), (["h1", "h2"], 7, 9)
        )
        self.assertEqual(node["created_at"], "2026-12-01T12:00:00Z")
        self.assertEqual(node["updated_at"], "2026-12-02T12:00:00Z")
        self.assertEqual(self._node(graph, "skill:audit")["uses"], 0)
        self.assertEqual(
            (graph["stats"]["skills"], graph["stats"]["skills_used"]), (2, 1)
        )

    def test_a_fact_that_names_a_skill_is_tied_to_it_as_a_whole_word_only(self):
        skills = [
            {"name": name, "host": "h", "chunks": 1, "first": T0, "last": T0}
            for name in ("deploy-site", "audit")
        ]
        graph = self._graph(
            [
                _fact("a", snippet="Ran deploy-site, then checked."),
                _fact("b", snippet="The deploy-site-v2 notes; the audit passed."),
                _fact("handoff:deploy-site", snippet="nothing"),
            ],
            skills=skills,
        )
        tied = sorted(
            (e["source"], e["target"]) for e in graph["edges"] if e["kind"] == "skill"
        )
        # "audit" is too short a name to be looked for; "deploy-site-v2" is another word
        self.assertEqual(
            tied,
            [("a", "skill:deploy-site"), ("handoff:deploy-site", "skill:deploy-site")],
        )

    def test_more_rows_than_shown_is_said(self):
        graph = self._graph([_fact("a")], matching=900)
        self.assertTrue(graph["stats"]["truncated"])
        self.assertEqual(graph["stats"]["memories_matching"], 900)
        self.assertFalse(self._graph([_fact("a")])["stats"]["truncated"])

    def test_the_payload_is_json(self):
        graph = self._graph(
            [_fact("a", ["project:x"]), _fact("b", ["project:x"])],
            skills=[
                {
                    "name": "deploy-site",
                    "host": "h",
                    "chunks": 1,
                    "first": T0,
                    "last": T1,
                }
            ],
            pairs=[("a", "b", 0.123456)],
        )
        again = json.loads(json.dumps(graph))
        self.assertEqual(again["edges"][-1]["distance"], 0.1235)
        self.assertRegex(again["generated_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


class TestGraphDegradesInParts(unittest.TestCase):
    DSN = "(DESCRIPTION=(ADDRESS=(HOST=db.internal.example)(PORT=1522)))"

    def test_the_additions_fail_alone_and_say_so_without_the_drivers_text(self):
        boom = RuntimeError(f"ORA-51962: out of space; DPY-4011 at {self.DSN}")
        with (
            patch.object(mv, "fact_rows", return_value=([_fact("a")], 1)),
            patch.object(mv, "skill_rows", side_effect=boom),
            patch.object(mv, "similar_pairs", side_effect=boom),
        ):
            graph = mv.graph(oracle_plugin, MagicMock(), limit=5)
        self.assertEqual(graph["stats"]["memories"], 1)
        self.assertEqual(len(graph["notes"]), 2)
        for note in graph["notes"]:
            self.assertIn("RuntimeError ORA-51962, DPY-4011", note)
            self.assertNotIn("db.internal.example", note)
            self.assertNotIn("out of space", note)
        self.assertEqual((graph["limit"], graph["days"]), (5, 0))

    def test_the_facts_failing_is_the_callers_to_report(self):
        with patch.object(mv, "fact_rows", side_effect=RuntimeError("no")):
            with self.assertRaises(RuntimeError):
                mv.graph(oracle_plugin, MagicMock())

    def test_an_error_is_named_by_class_and_code_only(self):
        self.assertEqual(mv.error_name(ValueError("plain words")), "ValueError")
        self.assertEqual(
            mv.error_name(
                RuntimeError(f"DPY-6005: cannot connect to {self.DSN} ORA-12541")
            ),
            "RuntimeError DPY-6005, ORA-12541",
        )


class TestRow(unittest.TestCase):
    def _provider(self, found):
        provider = MagicMock()
        provider._get_rows.return_value = found
        return provider

    def test_a_fact_row_with_its_text(self):
        hit = {
            "memory_id": "fact:a",
            "role": "fact",
            "target": "memory",
            "content": "x" * (mv.ROW_MAX_CHARS + 10),
            "tags": ["global"],
            "created_at": T0,
            "updated_at": T1,
            "session_id": "s",
        }
        provider = self._provider([hit])
        out = mv.row(oracle_plugin, provider, "  fact:a ")
        provider._get_rows.assert_called_once_with(memory_ids=["fact:a"], limit=1)
        self.assertEqual(len(out["content"]), mv.ROW_MAX_CHARS)
        self.assertTrue(out["cut"])
        self.assertEqual(out["chars"], mv.ROW_MAX_CHARS + 10)
        self.assertEqual(out["updated_at"], "2026-12-02T12:00:00Z")

    def test_nothing_else_is_served(self):
        for found in ([], [{"memory_id": "t", "role": "turn", "content": "said"}]):
            self.assertIsNone(mv.row(oracle_plugin, self._provider(found), "t"))
        provider = self._provider([])
        for bad in ("", "   ", None, 5, ["a"]):
            self.assertIsNone(mv.row(oracle_plugin, provider, bad))
        provider._get_rows.assert_not_called()


class _Router:
    """What plugin_api.py needs of fastapi.APIRouter: the routes it names."""

    def __init__(self):
        self.routes = {}

    def get(self, path):
        def register(handler):
            self.routes[path] = handler
            return handler

        return register


def _load_api():
    fastapi = types.ModuleType("fastapi")
    fastapi.APIRouter = _Router
    import importlib.util

    with patch.dict(sys.modules, {"fastapi": fastapi}):
        spec = importlib.util.spec_from_file_location(
            "plugin_api_under_test", REPO / "dashboard" / "plugin_api.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


class TestRoutes(unittest.TestCase):
    def setUp(self):
        self.api = _load_api()
        mv.forget_providers()
        self._held = sys.modules.get(self.api._VIEW_MODULE)
        sys.modules[self.api._VIEW_MODULE] = mv

    def tearDown(self):
        mv.forget_providers()
        if self._held is None:
            sys.modules.pop(self.api._VIEW_MODULE, None)
        else:
            sys.modules[self.api._VIEW_MODULE] = self._held

    def test_three_routes_and_all_of_them_read(self):
        # and /diag beside them, which serves the diagnostic report (#19)
        self.assertEqual(
            sorted(self.api.router.routes), ["/diag", "/graph", "/row", "/status"]
        )

    def test_the_report_is_made_on_the_providers_pool(self):
        provider = MagicMock()
        module = MagicMock()
        module.build_report.return_value = {"format": 1}
        with (
            patch.object(self.api, "_plugin", return_value=oracle_plugin),
            patch.object(self.api, "_home", return_value="/h"),
            patch.object(mv, "provider_for", return_value=provider),
            patch.object(oracle_plugin, "_diag_module", return_value=module),
        ):
            out = self.api.router.routes["/diag"]()
            self.assertEqual(out, {"available": True, "report": {"format": 1}})
            module.build_report.assert_called_once_with(
                oracle_plugin, home="/h", provider=provider, database=True
            )
            self.api.router.routes["/diag"](database=False)
            self.assertFalse(module.build_report.call_args.kwargs["database"])

    def test_the_report_is_made_when_no_provider_can_be_had(self):
        """A database that cannot be reached is what the report is asked for."""
        module = MagicMock()
        module.build_report.return_value = {"format": 1}
        with (
            patch.object(self.api, "_plugin", return_value=oracle_plugin),
            patch.object(self.api, "_home", return_value="/h"),
            patch.object(mv, "provider_for", side_effect=mv.Unavailable("no pool")),
            patch.object(oracle_plugin, "_diag_module", return_value=module),
        ):
            out = self.api.router.routes["/diag"]()
        self.assertTrue(out["available"])
        self.assertIsNone(module.build_report.call_args.kwargs["provider"])

    def test_the_report_is_refused_where_memory_is_kept_per_user(self):
        module = MagicMock()
        with (
            patch.object(self.api, "_plugin", return_value=oracle_plugin),
            patch.object(mv, "scope_refusal", return_value="per user"),
            patch.object(oracle_plugin, "_diag_module", return_value=module),
        ):
            out = self.api.router.routes["/diag"]()
        self.assertEqual(out, {"available": False, "reason": "per user"})
        module.build_report.assert_not_called()

    def test_a_report_that_fails_is_named_and_its_text_is_not_passed_on(self):
        module = MagicMock()
        module.build_report.side_effect = RuntimeError(
            "ORA-12154: cannot resolve db.internal.example"
        )
        with (
            patch.object(self.api, "_plugin", return_value=oracle_plugin),
            patch.object(self.api, "_home", return_value="/h"),
            patch.object(mv, "provider_for", return_value=MagicMock()),
            patch.object(oracle_plugin, "_diag_module", return_value=module),
            self.assertLogs(self.api.logger, level="WARNING") as logs,
        ):
            out = self.api.router.routes["/diag"]()
        self.assertFalse(out["available"])
        self.assertIn("RuntimeError ORA-12154", out["reason"])
        self.assertNotIn("db.internal.example", out["reason"] + "\n".join(logs.output))

    def test_the_provider_module_hermes_loaded_is_the_one_used(self):
        self.assertIs(self.api._plugin(), oracle_plugin)

    def test_a_refusal_is_data_for_the_page(self):
        with (
            patch.object(self.api, "_plugin", return_value=oracle_plugin),
            patch.object(mv, "provider_for", side_effect=mv.Unavailable("not here")),
        ):
            for path in ("/status", "/graph", "/row"):
                self.assertEqual(
                    self.api.router.routes[path](),
                    {"available": False, "reason": "not here"},
                )

    def test_an_error_is_named_and_its_text_is_not_passed_on(self):
        boom = RuntimeError("DPY-6005: cannot connect to host db.internal.example")
        with (
            patch.object(self.api, "_plugin", return_value=oracle_plugin),
            patch.object(mv, "provider_for", side_effect=boom),
            self.assertLogs(self.api.logger, level="WARNING") as logs,
        ):
            out = self.api.router.routes["/graph"]()
        self.assertFalse(out["available"])
        self.assertIn("RuntimeError DPY-6005", out["reason"])
        self.assertNotIn("db.internal.example", out["reason"] + "\n".join(logs.output))

    def test_a_served_page(self):
        provider = MagicMock()
        payload = {"nodes": [], "edges": [], "stats": {}, "notes": []}
        with (
            patch.object(self.api, "_plugin", return_value=oracle_plugin),
            patch.object(mv, "provider_for", return_value=provider),
            patch.object(mv, "graph", return_value=payload) as graph,
            patch.object(mv, "row", return_value=None),
        ):
            out = self.api.router.routes["/graph"](limit=20, days=7)
            self.assertEqual(out, {"available": True, **payload})
            graph.assert_called_once_with(oracle_plugin, provider, limit=20, days=7)
            self.assertEqual(
                self.api.router.routes["/row"](id="x"),
                {"available": True, "found": False, "row": None},
            )
            status = self.api.router.routes["/status"]()
            self.assertEqual(status["version"], oracle_plugin.__version__)
            self.assertEqual(status["default_limit"], mv.DEFAULT_LIMIT)


class TestThePackageCarriesThePage(unittest.TestCase):
    def test_the_backend_manifest_names_this_plugin_and_its_version(self):
        manifest = json.loads(
            (REPO / "dashboard" / "manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["name"], "oracle")  # the plugin's id in Hermes
        self.assertEqual(manifest["api"], "plugin_api.py")
        self.assertEqual(
            manifest["version"], (REPO / "VERSION").read_text(encoding="utf-8").strip()
        )
        # No tab in the web dashboard of Hermes and no bundle for it: that
        # dashboard is deprecated, and the page is the desktop half. The
        # manifest is here for the backend routes alone.
        self.assertEqual(manifest["tab"], {"path": "/oracle-memory", "hidden": True})
        self.assertNotIn("entry", manifest)

    def test_the_desktop_half_is_where_the_app_looks_for_it(self):
        source = (REPO / "desktop" / "plugin.js").read_text(encoding="utf-8")

        # The failure names the pattern, never the file's text.
        def has(pattern, wanted=True):
            found = re.search(pattern, source) is not None
            self.assertEqual(found, wanted, f"desktop/plugin.js: {pattern!r}")

        has(r"(?m)^const ID = 'oracle'$")  # the plugin's id in Hermes
        has(r"(?m)^  id: ID,")
        # the two routes the page calls, through the plugin's own namespace
        has(r"rest\(`/graph\?limit=")
        has(r"rest\(`/row\?id=")
        # only the three specifiers the app resolves for a disk plugin
        self.assertEqual(
            sorted(set(re.findall(r"(?m)^import .* from '([^']+)'$", source))),
            ["@hermes/plugin-sdk", "react", "react/jsx-runtime"],
        )
        # loaded uncompiled: no JSX
        has(r"return\s*\(?\s*<[A-Za-z]", wanted=False)
        # theme variables only: no colour of its own
        has(r"#[0-9a-fA-F]{3,8}\b", wanted=False)
        has(r"\brgba?\(", wanted=False)
        has(r"\b(?:hsla?|oklch|oklab|color-mix)\(", wanted=False)
        # the cluster colours are the theme's own, and a theme without them
        # falls back to its accent
        has(r"(?m)^const CLUSTER_VARS = \['--ui-[a-z]+'(?:, '--ui-[a-z]+')*\]$")
        has(r"var\(\$\{variable\}, var\(--ui-accent\)\)")
        # the picture turns by itself: not where the system asks for less
        # motion, and no frame is left running when the page goes
        has(r"prefers-reduced-motion: reduce")
        has(r"cancelAnimationFrame\(")
        # the page reads: its one call into the backend names no method and
        # carries no body
        has(r"ctx\.rest\(path, \{ timeoutMs: \d+ \}\)")
        self.assertEqual(source.count("ctx.rest("), 1)

    def test_the_wheel_is_told_to_carry_both_halves(self):
        pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
        for pattern in (
            "dashboard/*.py",
            "dashboard/manifest.json",
            "desktop/plugin.js",
        ):
            self.assertIn(pattern, pyproject)
        check = (REPO / "tests" / "check_wheel.py").read_text(encoding="utf-8")
        for name in (
            "dashboard/plugin_api.py",
            "dashboard/memory_view.py",
            "desktop/plugin.js",
        ):
            self.assertIn(name, check)


if __name__ == "__main__":
    unittest.main()
