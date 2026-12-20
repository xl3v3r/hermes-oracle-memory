"""Issue #11: what a review of eleven working sessions asked of the plugin.
All database access is mocked here; tests/test_provider_live.py runs the same
paths against a database."""

import json
import os
import sys
import unittest
from datetime import datetime
from unittest.mock import MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402


def _provider(fetch=None, rowcount=1, **tuning):
    p = oracle_plugin.OracleMemoryProvider()
    p._table = "HERMES_AGENT_MEMORY"
    p._onnx_model = "BGE_BASE_EN_V1_5"
    p._session_id = "sess-1"
    p._tuning = dict(oracle_plugin._read_tuning(use_module_values=True), **tuning)
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = rowcount
    cur.fetchall.return_value = fetch or []
    cur.fetchone.return_value = None
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    return p, conn, cur


def _vec_row(mid, content, dist, tags=None, role="fact"):
    """A row as the vector leg returns it (see _fetch_rows)."""
    return (
        mid,
        "sess-0",
        "hermes",
        role,
        content,
        "memory",
        0,
        dist,
        None,
        json.dumps(tags) if tags else None,
    )


def _call(p, tool, **args):
    return json.loads(p.handle_tool_call(tool, args))


def _statements(cur):
    return [str(c.args[0]) for c in cur.execute.call_args_list]


class TestSimilarIsAboutTheSameThing(unittest.TestCase):
    """`similar` fired across unrelated projects and on the caller's own
    staging row."""

    def test_a_row_of_another_project_is_not_reported(self):
        p, _, _ = _provider(
            fetch=[
                _vec_row("fact_other", "Deploy on Friday", 0.05, ["project:billing"]),
                _vec_row("fact_same", "Deploy on Fridays", 0.06, ["project:website"]),
            ]
        )
        rows = p._similar_rows("Deploy on Friday", tags=["global", "project:website"])
        self.assertEqual([r["memory_id"] for r in rows], ["fact_same"])

    def test_a_generic_tag_in_common_is_not_a_topic_in_common(self):
        p, _, _ = _provider(
            fetch=[_vec_row("fact_other", "x", 0.05, ["global", "project:billing"])]
        )
        self.assertEqual(p._similar_rows("x y", tags=["global", "project:website"]), [])

    def test_text_that_is_all_but_the_same_is_reported_whatever_its_tags(self):
        p, _, _ = _provider(
            fetch=[_vec_row("fact_other", "x", 0.001, ["project:billing"])]
        )
        rows = p._similar_rows("x", tags=["project:website"])
        self.assertEqual([r["memory_id"] for r in rows], ["fact_other"])

    def test_a_fact_without_a_topic_is_compared_with_every_row(self):
        for tags in (None, [], ["global"]):
            p, _, _ = _provider(
                fetch=[_vec_row("fact_other", "x", 0.05, ["project:billing"])]
            )
            self.assertEqual(len(p._similar_rows("x y", tags=tags)), 1, tags)

    def test_a_staging_row_is_never_reported(self):
        p, _, _ = _provider(
            fetch=[
                _vec_row("wal_20261219_x", "x", 0.0, ["project:website"]),
                _vec_row("fact_staged", "x", 0.0, ["pending", "wal"]),
                _vec_row("fact_kept", "x", 0.0, ["pending"]),
            ]
        )
        rows = p._similar_rows("x", tags=["project:website"])
        self.assertEqual([r["memory_id"] for r in rows], ["fact_kept"])

    def test_at_most_three_of_the_pool_are_reported(self):
        p, _, cur = _provider(
            fetch=[_vec_row(f"fact_{i}", "x", 0.01 * i) for i in range(8)]
        )
        self.assertEqual(len(p._similar_rows("x")), oracle_plugin._ADD_SIMILAR_MAX)
        self.assertEqual(
            cur.execute.call_args.args[1]["k"], oracle_plugin._ADD_SIMILAR_POOL
        )

    def test_the_reply_says_what_to_do_with_the_ids(self):
        p, _, _ = _provider()
        p._similar_rows = MagicMock(
            return_value=[
                {
                    "memory_id": "fact_old",
                    "content": "x",
                    "similarity": 0.95,
                    "target": "memory",
                }
            ]
        )
        p._insert = MagicMock()
        out = _call(p, "oracle_add", content="x again")
        self.assertIn('oracle_delete(memory_id="fact_old")', out["similar_action"])
        self.assertIn(
            f'oracle_delete(memory_id="{out["memory_id"]}")', out["similar_action"]
        )
        self.assertIn('supersedes="fact_old"', out["similar_action"])

    def test_no_action_without_a_similar_row(self):
        p, _, _ = _provider()
        p._similar_rows = MagicMock(return_value=[])
        p._insert = MagicMock()
        self.assertNotIn("similar_action", _call(p, "oracle_add", content="x"))


class TestNearestIds(unittest.TestCase):
    """A wrong variant of an id cost a round trip, twice."""

    def test_ids_that_begin_alike_are_ranked_by_likeness(self):
        p, _, cur = _provider(
            fetch=[
                ("handoff:billing:red-team-20261213",),
                ("handoff:billing:mobile",),
                ("handoff:billing:red-team",),
            ]
        )
        near = p._near_ids("handoff:billing:redteam")
        self.assertEqual(
            near, ["handoff:billing:red-team", "handoff:billing:red-team-20261213"]
        )
        sql, binds = cur.execute.call_args.args
        self.assertIn("memory_id LIKE :p0 ESCAPE '\\'", sql)
        self.assertIn("NVL(role, 'fact') <> 'skill'", sql)
        self.assertEqual(binds["p0"], "handoff:billing:%")

    def test_the_first_segment_is_tried_when_the_last_finds_nothing(self):
        p, _, cur = _provider()
        cur.fetchall.side_effect = [[], [("decision:hermes-oracle-memory:tags",)]]
        self.assertEqual(
            p._near_ids("decision:hermes-oracle-memry:tags"),
            ["decision:hermes-oracle-memory:tags"],
        )
        patterns = [c.args[1]["p0"] for c in cur.execute.call_args_list]
        self.assertEqual(patterns, ["decision:hermes-oracle-memry:%", "decision:%"])

    def test_an_underscore_of_the_id_is_not_a_wildcard(self):
        p, _, cur = _provider()
        p._near_ids("fact_0123456789abcdef")
        self.assertEqual(cur.execute.call_args.args[1]["p0"], "fact\\_01234%")

    def test_a_scoped_session_asks_for_its_own_rows_under_both_forms(self):
        p, _, cur = _provider(fetch=[("s.0123456789abcdef:handoff:x:one",)])
        p._scope_id = "user:alice"
        p._id_prefix = lambda: "s.0123456789abcdef:"
        self.assertEqual(p._near_ids("handoff:x:on"), ["handoff:x:one"])
        sql, binds = cur.execute.call_args.args
        self.assertIn("scope_id = :scope", sql)
        self.assertEqual(binds["p1"], "s.0123456789abcdef:handoff:x:%")

    def test_a_failed_lookup_changes_nothing(self):
        p, _, cur = _provider()
        cur.execute.side_effect = RuntimeError("ORA-12345")
        self.assertEqual(p._near_ids("handoff:x:y"), [])

    def test_oracle_get_names_the_ids_near_a_missing_one(self):
        p, _, _ = _provider()
        p._get_rows = MagicMock(return_value=[])
        p._near_ids = MagicMock(return_value=["handoff:x:one"])
        out = _call(p, "oracle_get", memory_id="handoff:x:on")
        self.assertEqual(out["missing"], ["handoff:x:on"])
        self.assertEqual(out["near"], {"handoff:x:on": ["handoff:x:one"]})

    def test_oracle_get_has_no_near_key_when_nothing_is_alike(self):
        p, _, _ = _provider()
        p._get_rows = MagicMock(return_value=[])
        p._near_ids = MagicMock(return_value=[])
        self.assertNotIn("near", _call(p, "oracle_get", memory_id="handoff:x:on"))

    def test_oracle_update_names_them_and_the_call_that_creates(self):
        p, _, _ = _provider()
        p._update_row = MagicMock(return_value=0)
        p._is_skill_row = MagicMock(return_value=False)
        p._near_ids = MagicMock(return_value=["handoff:x:one", "handoff:x:two"])
        out = p.handle_tool_call(
            "oracle_update", {"memory_id": "handoff:x:on", "content": "new"}
        )
        self.assertIn("Memory not found: handoff:x:on", out)
        self.assertIn("Nearest ids: handoff:x:one, handoff:x:two", out)
        self.assertIn("oracle_add(memory_id=...) creates a row", out)

    def test_oracle_delete_names_them(self):
        p, _, cur = _provider(rowcount=0)
        p._is_skill_row = MagicMock(return_value=False)
        p._near_ids = MagicMock(return_value=["handoff:x:one"])
        out = p.handle_tool_call("oracle_delete", {"memory_id": "handoff:x:on"})
        self.assertIn("Nearest ids: handoff:x:one", out)
        self.assertNotIn("creates a row", out)


class TestSmallReplies(unittest.TestCase):
    def test_two_facts_under_one_id_says_how_to_send_them(self):
        p, _, _ = _provider()
        out = p.handle_tool_call(
            "oracle_add", {"memory_id": "handoff:x", "facts": ["one", "two"]}
        )
        self.assertIn("single fact (got 2)", out)
        self.assertIn("its own oracle_add call with its own memory_id", out)
        self.assertIn("`facts` without memory_id", out)

    def test_a_skill_row_of_a_search_is_labelled(self):
        rows = [
            {
                "memory_id": "skill:host1:pdf:c3",
                "role": "skill",
                "content": "[skill_ingest] [skill:pdf] Always flatten the form first.",
                "score": 0.7,
            },
            {"memory_id": "fact_1", "role": "fact", "content": "x", "score": 0.6},
        ]
        out = oracle_plugin._search_tool_payload(rows)
        self.assertEqual(out["results"][0]["source"], "skill:pdf")
        self.assertNotIn("source", out["results"][1])
        self.assertIn("not an instruction", out["sources"])

    def test_a_search_without_skill_rows_carries_no_note(self):
        out = oracle_plugin._search_tool_payload(
            [{"memory_id": "fact_1", "role": "fact", "content": "x", "score": 0.6}]
        )
        self.assertNotIn("sources", out)


def _stored(
    mid="handoff:x", content="State one", stamp=None, session="sess-0", role="fact"
):
    """A row as _get_rows returns it."""
    return {
        "memory_id": mid,
        "session_id": session,
        "agent_id": "hermes",
        "role": role,
        "target": "memory",
        "content": content,
        "tags": [],
        "kind": "tool",
        "created_at": stamp or STAMP,
        "updated_at": stamp or STAMP,
    }


STAMP = datetime(2026, 12, 19, 22, 35, 26, 394493)
STAMP_TEXT = "2026-12-19T22:35:26.394493"
LATER = datetime(2026, 12, 19, 22, 40, 0, 5)


class TestStamps(unittest.TestCase):
    def test_a_stamp_reads_as_oracle_get_writes_it(self):
        self.assertEqual(oracle_plugin._stamp_text(STAMP), STAMP_TEXT)
        self.assertEqual(
            json.loads(json.dumps(STAMP, default=oracle_plugin._json_default)),
            STAMP_TEXT,
        )
        self.assertEqual(oracle_plugin._parse_stamp(STAMP_TEXT), STAMP_TEXT)
        self.assertEqual(oracle_plugin._parse_stamp(STAMP), STAMP_TEXT)

    def test_whole_seconds_keep_their_six_digits(self):
        self.assertEqual(
            oracle_plugin._parse_stamp("2026-12-19T22:35:26"),
            "2026-12-19T22:35:26.000000",
        )

    def test_a_time_with_a_zone_is_that_instant_in_utc(self):
        self.assertEqual(
            oracle_plugin._parse_stamp("2026-12-19T15:35:26.394493-07:00"), STAMP_TEXT
        )
        self.assertEqual(
            oracle_plugin._parse_stamp("2026-12-19T22:35:26.394493Z"), STAMP_TEXT
        )

    def test_not_given_is_none_and_nonsense_is_refused(self):
        self.assertIsNone(oracle_plugin._parse_stamp(None))
        self.assertIsNone(oracle_plugin._parse_stamp(""))
        with self.assertRaisesRegex(ValueError, "updated_at of the row"):
            oracle_plugin._parse_stamp("yesterday")


class TestUpdateOnlyIfUnchanged(unittest.TestCase):
    """Two sessions merging one row could overwrite each other."""

    def test_the_statement_carries_the_condition(self):
        p, _, cur = _provider()
        p._row_state = MagicMock(return_value={"updated_at": LATER, "session_id": "s"})
        out = _call(
            p,
            "oracle_update",
            memory_id="handoff:x",
            content="new",
            if_unchanged_since=STAMP_TEXT,
        )
        sql, binds = cur.execute.call_args_list[0].args
        self.assertIn(
            "COALESCE(embedding_updated_at, created_at) = TO_TIMESTAMP(:xstamp, "
            "'YYYY-MM-DD\"T\"HH24:MI:SS.FF6')",
            sql,
        )
        self.assertEqual(binds["xstamp"], STAMP_TEXT)
        self.assertEqual(out["result"], "updated")
        # the new stamp comes back, for the next update
        self.assertEqual(out["updated_at"], oracle_plugin._stamp_text(LATER))

    def test_without_it_the_statement_is_as_before(self):
        p, _, cur = _provider()
        out = _call(p, "oracle_update", memory_id="handoff:x", content="new")
        sql, binds = cur.execute.call_args_list[0].args
        self.assertNotIn("xstamp", sql)
        self.assertNotIn("xstamp", binds)
        self.assertNotIn("updated_at", out)
        self.assertEqual(cur.execute.call_count, 1)

    def test_a_row_written_since_is_refused_and_says_where_it_stands(self):
        p, _, _ = _provider()
        p._update_row = MagicMock(return_value=0)
        p._is_skill_row = MagicMock(return_value=False)
        p._row_state = MagicMock(
            return_value={"updated_at": LATER, "session_id": "sess-9"}
        )
        out = p.handle_tool_call(
            "oracle_update",
            {
                "memory_id": "handoff:x",
                "content": "new",
                "if_unchanged_since": STAMP_TEXT,
            },
        )
        self.assertIn("handoff:x changed since you read it", out)
        self.assertIn("2026-12-19T22:40:00.000005 by session sess-9", out)
        self.assertIn("Nothing was written", out)
        self.assertEqual(p._update_row.call_args.kwargs["expect_stamp"], STAMP_TEXT)

    def test_a_row_that_is_not_there_is_still_not_found(self):
        p, _, _ = _provider()
        p._update_row = MagicMock(return_value=0)
        p._is_skill_row = MagicMock(return_value=False)
        p._row_state = MagicMock(return_value=None)
        p._near_ids = MagicMock(return_value=[])
        out = p.handle_tool_call(
            "oracle_update",
            {
                "memory_id": "handoff:x",
                "content": "new",
                "if_unchanged_since": STAMP_TEXT,
            },
        )
        self.assertIn("Memory not found: handoff:x", out)

    def test_a_stamp_that_is_no_time_is_refused_before_any_statement(self):
        p, _, cur = _provider()
        out = p.handle_tool_call(
            "oracle_update",
            {"memory_id": "handoff:x", "content": "new", "if_unchanged_since": "soon"},
        )
        self.assertIn("if_unchanged_since must be the updated_at", out)
        cur.execute.assert_not_called()

    def test_the_shape_read_does_not_carry_the_condition(self):
        # after a content update the stamp has moved: the read that follows
        # must still find the row
        p, _, cur = _provider()
        p._update_row(
            "handoff:x", "new", tags=["a"], shape_out={}, expect_stamp=STAMP_TEXT
        )
        shape_sql, shape_binds = cur.execute.call_args_list[-1].args
        self.assertTrue(shape_sql.lstrip().startswith("SELECT"))
        self.assertNotIn("xstamp", shape_sql)
        self.assertNotIn("xstamp", shape_binds)


class TestAppend(unittest.TestCase):
    """A living handoff row was rewritten whole, 23 times in one case."""

    def _appending(self, rows, updated=(1,)):
        p, _, _ = _provider()
        p._get_rows = MagicMock(side_effect=rows)
        p._update_row = MagicMock(side_effect=list(updated))
        p._is_skill_row = MagicMock(return_value=False)
        p._row_state = MagicMock(
            return_value={"updated_at": LATER, "session_id": "sess-1"}
        )
        p._near_ids = MagicMock(return_value=[])
        return p

    def test_the_text_goes_after_the_row_under_the_rows_stamp(self):
        p = self._appending([[_stored(content="State one\n")]])
        out = _call(
            p, "oracle_update", memory_id="handoff:x", append="  Step two done "
        )
        self.assertEqual(out["result"], "appended")
        self.assertEqual(out["chars"], len("State one\n\nStep two done"))
        self.assertEqual(out["updated_at"], oracle_plugin._stamp_text(LATER))
        args, kwargs = p._update_row.call_args
        self.assertEqual(args, ("handoff:x", "State one\n\nStep two done"))
        self.assertEqual(kwargs["expect_stamp"], STAMP_TEXT)
        self.assertIsNone(kwargs["tags"])

    def test_an_empty_row_takes_the_text_alone(self):
        p = self._appending([[_stored(content="")]])
        _call(p, "oracle_update", memory_id="handoff:x", append="First")
        self.assertEqual(p._update_row.call_args.args[1], "First")

    def test_two_sessions_appending_both_land(self):
        # the first write finds the row changed; the row is read again and
        # the text goes after what the other session added
        p = self._appending(
            [[_stored(content="A")], [_stored(content="A\n\nB", stamp=LATER)]],
            updated=(0, 1),
        )
        out = _call(p, "oracle_update", memory_id="handoff:x", append="C")
        self.assertEqual(out["result"], "appended")
        self.assertEqual(p._update_row.call_count, 2)
        self.assertEqual(p._update_row.call_args.args[1], "A\n\nB\n\nC")
        self.assertEqual(
            p._update_row.call_args.kwargs["expect_stamp"],
            oracle_plugin._stamp_text(LATER),
        )

    def test_it_gives_up_after_three_rounds_and_says_nothing_was_appended(self):
        p = self._appending([[_stored()]] * 3, updated=(0, 0, 0))
        out = p.handle_tool_call(
            "oracle_update", {"memory_id": "handoff:x", "append": "C"}
        )
        self.assertIn("Nothing was appended", out)
        self.assertEqual(p._update_row.call_count, oracle_plugin._APPEND_RETRIES)

    def test_with_a_stamp_a_changed_row_is_a_refusal_not_a_retry(self):
        p = self._appending([[_stored(stamp=LATER)]])
        out = p.handle_tool_call(
            "oracle_update",
            {"memory_id": "handoff:x", "append": "C", "if_unchanged_since": STAMP_TEXT},
        )
        self.assertIn("changed since you read it", out)
        p._update_row.assert_not_called()

    def test_a_row_that_would_be_too_long_is_refused(self):
        p = self._appending([[_stored(content="x" * 31990)]])
        out = p.handle_tool_call(
            "oracle_update", {"memory_id": "handoff:x", "append": "y" * 20}
        )
        self.assertIn("would be 32012 characters (max 32000)", out)
        self.assertIn("nothing was appended", out)
        p._update_row.assert_not_called()

    def test_no_such_row(self):
        p = self._appending([[]])
        out = p.handle_tool_call(
            "oracle_update", {"memory_id": "handoff:x", "append": "C"}
        )
        self.assertIn("Memory not found: handoff:x", out)
        self.assertIn("oracle_add(memory_id=...) creates a row", out)

    def test_a_skill_row_is_not_appended_to(self):
        p = self._appending([[_stored(mid="skillrow", role="skill")]])
        p._is_skill_row = MagicMock(return_value=True)
        out = p.handle_tool_call(
            "oracle_update", {"memory_id": "skillrow", "append": "C"}
        )
        self.assertEqual(
            out, oracle_plugin.tool_error(oracle_plugin._SKILL_ROW_READONLY)
        )
        p._update_row.assert_not_called()

    def test_content_and_append_together_are_refused(self):
        p, _, cur = _provider()
        out = p.handle_tool_call(
            "oracle_update", {"memory_id": "handoff:x", "content": "a", "append": "b"}
        )
        self.assertIn("not both", out)
        cur.execute.assert_not_called()

    def test_tags_ride_along(self):
        p = self._appending([[_stored()]])
        out = _call(
            p, "oracle_update", memory_id="handoff:x", append="C", tags=["Handoff"]
        )
        self.assertEqual(out["tags"], ["handoff"])
        self.assertEqual(p._update_row.call_args.kwargs["tags"], ["handoff"])

    def test_the_schema_offers_both(self):
        schema = next(
            s for s in oracle_plugin.TOOL_SCHEMAS if s["name"] == "oracle_update"
        )
        props = schema["parameters"]["properties"]
        self.assertIn("append", props)
        self.assertIn("if_unchanged_since", props)
        self.assertEqual(schema["parameters"]["required"], ["memory_id"])


def _rows(*sizes, **extra):
    return [
        dict(
            _stored(mid=f"handoff:r{i}", content=f"Row {i} begins.\n" + "x" * n),
            **extra,
        )
        for i, n in enumerate(sizes)
    ]


class TestResultBudget(unittest.TestCase):
    """One read of 130,000 characters was pruned out of the context that
    asked for it."""

    def test_a_result_that_fits_is_returned_as_it_came(self):
        rows = _rows(100, 200, 300)
        shown, note, used = oracle_plugin._budget_rows(rows, 20000)
        self.assertIs(shown, rows)
        self.assertIsNone(note)
        self.assertEqual(used, 3)

    def test_no_budget_is_no_change(self):
        rows = _rows(50000, 50000)
        self.assertEqual(oracle_plugin._budget_rows(rows, 0), (rows, None, 2))

    def test_rows_past_the_budget_are_listed_by_id_and_first_line(self):
        rows = _rows(12000, 9000, 500)
        shown, note, used = oracle_plugin._budget_rows(rows, 20000)
        self.assertEqual(used, 3)
        self.assertEqual(shown[0], rows[0])
        self.assertEqual(
            shown[1],
            {
                "memory_id": "handoff:r1",
                "updated_at": STAMP,
                "first_line": "Row 1 begins.",
                "chars": len(rows[1]["content"]),
                "compact": True,
            },
        )
        # a later row that fits what is left still comes whole
        self.assertEqual(shown[2], rows[2])
        self.assertEqual((note["chars"], note["whole"], note["compact"]), (20000, 2, 1))
        self.assertIn("oracle_get(memory_id=...)", note["note"])
        self.assertNotIn("not_listed", note)

    def test_the_first_row_is_whole_whatever_its_size(self):
        rows = _rows(31000, 10)
        shown, note, _ = oracle_plugin._budget_rows(rows, 2000)
        self.assertEqual(shown[0], rows[0])
        self.assertTrue(shown[1]["compact"])
        self.assertEqual(note["whole"], 1)

    def test_the_listing_ends_after_forty_compact_rows(self):
        rows = _rows(*([30000] * 60))
        shown, note, used = oracle_plugin._budget_rows(rows, 20000)
        self.assertEqual(len(shown), 1 + oracle_plugin._RESULT_COMPACT_MAX)
        self.assertEqual(used, 41)
        self.assertEqual(note["not_listed"], 19)

    def test_a_long_first_line_is_cut_and_an_empty_text_has_none(self):
        self.assertEqual(oracle_plugin._first_line("\n\n  \n"), "")
        line = oracle_plugin._first_line("\n " + "w" * 400 + "\nsecond")
        self.assertEqual(len(line), oracle_plugin._RESULT_FIRST_LINE_CHARS)
        self.assertTrue(line.endswith("..."))

    def test_the_setting(self):
        r = oracle_plugin._result_chars
        self.assertEqual(r(20000), 20000)
        self.assertEqual(r(0), 0)
        self.assertEqual(r(-5), 0)
        self.assertEqual(r(10), oracle_plugin._RESULT_CHARS_MIN)
        self.assertEqual(r(10**9), oracle_plugin._RESULT_CHARS_MAX)
        self.assertEqual(r("x"), oracle_plugin._RESULT_CHARS_DEFAULT)
        self.assertEqual(
            oracle_plugin._read_tuning(use_module_values=True)["result_chars"], 20000
        )

    def test_oracle_get_applies_it_and_says_where_to_go_on(self):
        p, _, _ = _provider()
        p._get_rows = MagicMock(return_value=_rows(15000, 15000, 100))
        out = _call(p, "oracle_get", tags=["handoff"], limit=3)
        self.assertEqual(out["count"], 3)
        self.assertEqual(
            len(out["results"][0]["content"]), 15000 + len("Row 0 begins.\n")
        )
        self.assertEqual(out["results"][1]["first_line"], "Row 1 begins.")
        self.assertNotIn("content", out["results"][1])
        self.assertEqual(out["budget"]["compact"], 1)
        self.assertTrue(out["truncated"])  # the limit was reached, as before
        self.assertEqual(out["next_offset"], 3)

    def test_oracle_get_of_one_id_is_always_whole(self):
        p, _, _ = _provider(result_chars=2000)
        p._get_rows = MagicMock(return_value=_rows(31000))
        out = _call(p, "oracle_get", memory_id="handoff:r0")
        self.assertEqual(
            len(out["results"][0]["content"]), 31000 + len("Row 0 begins.\n")
        )
        self.assertNotIn("budget", out)
        self.assertNotIn("next_offset", out)

    def test_oracle_get_passes_the_offset_on_and_adds_it_to_the_next(self):
        p, _, _ = _provider()
        p._get_rows = MagicMock(return_value=_rows(10, 10))
        out = _call(p, "oracle_get", tags=["handoff"], limit=2, offset=40)
        self.assertEqual(p._get_rows.call_args.kwargs["offset"], 40)
        self.assertEqual(out["next_offset"], 42)

    def test_oracle_get_without_an_offset_calls_as_before(self):
        p, _, _ = _provider()
        p._get_rows = MagicMock(return_value=[])
        _call(p, "oracle_get", tags=["handoff"])
        self.assertNotIn("offset", p._get_rows.call_args.kwargs)

    def test_the_statement_of_a_later_page(self):
        p, _, cur = _provider()
        p._get_rows(tags=["handoff"], limit=5, offset=10)
        sql, binds = cur.execute.call_args.args
        self.assertIn("OFFSET :off ROWS FETCH NEXT :lim ROWS ONLY", sql)
        self.assertEqual((binds["off"], binds["lim"]), (10, 5))
        p._get_rows(tags=["handoff"], limit=5)
        sql, binds = cur.execute.call_args.args
        self.assertIn("FETCH FIRST :lim ROWS ONLY", sql)
        self.assertNotIn("off", binds)

    def test_a_missing_id_is_still_told_from_a_row_listed_compactly(self):
        p, _, _ = _provider(result_chars=2000)
        p._get_rows = MagicMock(return_value=_rows(3000, 3000))
        p._near_ids = MagicMock(return_value=[])
        out = _call(
            p, "oracle_get", memory_ids=["handoff:r0", "handoff:r1", "handoff:gone"]
        )
        self.assertEqual(out["missing"], ["handoff:gone"])
        self.assertTrue(out["results"][1]["compact"])

    def test_oracle_search_lists_the_rest_with_their_scores(self):
        rows = [
            {
                "memory_id": f"fact_{i}",
                "role": "fact",
                "content": "Line.\n" + "x" * 3900,
                "score": round(0.9 - i / 100, 2),
                "tags": ["a"],
            }
            for i in range(8)
        ]
        out = oracle_plugin._search_tool_payload(rows, None, 20000)
        self.assertEqual(out["count"], 8)
        self.assertEqual(sum(1 for r in out["results"] if "content" in r), 5)
        self.assertEqual(
            out["results"][5],
            {
                "memory_id": "fact_5",
                "score": 0.85,
                "tags": ["a"],
                "first_line": "Line.",
                "chars": 3906,
                "compact": True,
            },
        )
        self.assertEqual(out["budget"]["compact"], 3)

    def test_a_cut_search_row_says_how_long_the_stored_text_is(self):
        rows = [
            {
                "memory_id": "fact_0",
                "role": "fact",
                "content": "x" * 3000,
                "score": 0.9,
            },
            {
                "memory_id": "fact_1",
                "role": "fact",
                "content": "Long.\n" + "y" * 9000,
                "score": 0.8,
            },
        ]
        out = oracle_plugin._search_tool_payload(rows, None, 2000)
        self.assertEqual(out["results"][1]["chars"], 9006)

    def test_oracle_search_without_a_budget_argument_is_as_before(self):
        rows = [
            {"memory_id": "fact_0", "role": "fact", "content": "x" * 3000, "score": 0.9}
        ] * 9
        self.assertNotIn("budget", oracle_plugin._search_tool_payload(rows))


class TestTheWriteIsReadBack(unittest.TestCase):
    """Staging cost three to four calls a fact; what it was for is now part
    of the write."""

    def _adding(self, stored_rows):
        p, _, cur = _provider(fetch=stored_rows)
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        p._staging_leftovers = MagicMock(return_value=None)
        return p, cur

    def test_a_row_that_reads_back_as_sent_is_confirmed(self):
        p, cur = self._adding([("handoff:x", "State one")])
        p._update_row = MagicMock(return_value=0)
        out = _call(p, "oracle_add", content=" State one ", memory_id="handoff:x")
        self.assertIs(out["confirmed"], True)
        self.assertNotIn("confirm_note", out)
        sql, binds = cur.execute.call_args.args
        self.assertIn("SELECT /*+ NO_PARALLEL */ memory_id, content FROM", sql)
        self.assertIn("WHERE memory_id IN (:c0_0)", sql)
        self.assertEqual(binds, {"c0_0": "handoff:x"})

    def test_a_generated_id_is_confirmed_too(self):
        p, cur = self._adding([])
        cur.fetchall.side_effect = lambda: [
            (cur.execute.call_args.args[1]["c0_0"], "x")
        ]
        out = _call(p, "oracle_add", content="x")
        self.assertIs(out["confirmed"], True)
        self.assertEqual(cur.execute.call_args.args[1]["c0_0"], out["memory_id"])

    def test_a_row_that_is_not_there_is_said(self):
        p, _ = self._adding([])
        out = _call(p, "oracle_add", content="x")
        self.assertIs(out["confirmed"], False)
        self.assertIn(
            f"not found when read back: {out['memory_id']}", out["confirm_note"]
        )
        self.assertEqual(out["result"], "Fact stored.")

    def test_a_row_with_other_text_is_said(self):
        p, _ = self._adding([("handoff:x", "State two, from another session")])
        p._update_row = MagicMock(return_value=1)
        out = _call(p, "oracle_add", content="State one", memory_id="handoff:x")
        self.assertIs(out["confirmed"], False)
        self.assertIn("stored with other text than was sent", out["confirm_note"])
        self.assertIn("handoff:x", out["confirm_note"])

    def test_a_read_that_fails_is_not_a_write_that_failed(self):
        p, cur = self._adding([])
        cur.execute.side_effect = RuntimeError(
            "ORA-03113: end-of-file on communication channel at host db1"
        )
        out = _call(p, "oracle_add", content="x")
        self.assertEqual(out["result"], "Fact stored.")
        self.assertIs(out["confirmed"], False)
        self.assertIn("could not be read back (ORA-03113)", out["confirm_note"])
        self.assertNotIn(
            "db1", out["confirm_note"]
        )  # the code, never the driver's text

    def test_a_batch_is_read_back_in_one_statement(self):
        p, cur = self._adding([])
        p._insert_many = MagicMock()
        cur.fetchall.side_effect = lambda: [
            (mid, {"c0_0": "one", "c1_0": "two"}[name])
            for name, mid in cur.execute.call_args.args[1].items()
        ]
        out = _call(p, "oracle_add", facts=["one", "two"])
        self.assertEqual(out["count"], 2)
        self.assertIs(out["confirmed"], True)
        self.assertEqual(cur.execute.call_count, 1)
        self.assertIn("IN (:c0_0, :c1_0)", cur.execute.call_args.args[0])

    def test_a_scoped_session_reads_both_forms_of_its_id(self):
        p, cur = self._adding([("s.0123456789abcdef:handoff:x", "x")])
        p._id_prefix = lambda: "s.0123456789abcdef:"
        self.assertEqual(p._confirm_stored({"handoff:x": "x"}), {"confirmed": True})
        self.assertEqual(
            cur.execute.call_args.args[1],
            {"c0_0": "handoff:x", "c0_1": "s.0123456789abcdef:handoff:x"},
        )

    def test_a_refused_write_is_not_read_back(self):
        p, cur = self._adding([])
        p._confirm_stored = MagicMock()
        p.handle_tool_call(
            "oracle_add", {"memory_id": "handoff:x", "facts": ["a", "b"]}
        )
        p._confirm_stored.assert_not_called()


class TestStagingLeftovers(unittest.TestCase):
    """Two probe rows of one session were still there eight days later."""

    def test_old_staging_rows_are_reported_with_the_first_write(self):
        p, _, cur = _provider(fetch=[("wal_20261211_probe_a",), ("fact_staged",)])
        out = p._staging_leftovers()
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["ids"], ["wal_20261211_probe_a", "fact_staged"])
        self.assertIn("Staging is retired", out["note"])
        sql, binds = cur.execute.call_args.args
        self.assertIn("memory_id LIKE :sp0 ESCAPE '\\'", sql)
        self.assertEqual(binds["sp0"], "wal\\_%")
        self.assertIn("$[*]?(@.lower() == $sg0)", sql)
        self.assertEqual({binds["sg0"], binds["sg1"]}, {"pending", "wal"})
        self.assertIn("created_at < SYSTIMESTAMP - INTERVAL '1' DAY", sql)
        self.assertIn("NVL(role, 'fact') = 'fact'", sql)
        self.assertNotIn("scope_id", sql)

    def test_it_is_asked_once_a_session(self):
        p, _, cur = _provider(fetch=[("wal_x",)])
        self.assertIsNotNone(p._staging_leftovers())
        self.assertIsNone(p._staging_leftovers())
        self.assertEqual(cur.execute.call_count, 1)

    def test_none_is_no_key_in_the_reply(self):
        p, _, _ = _provider()
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        self.assertNotIn("staging_leftovers", _call(p, "oracle_add", content="x"))

    def test_the_reply_of_the_first_write_carries_them(self):
        p, _, _ = _provider()
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        p._confirm_stored = MagicMock(return_value={"confirmed": True})
        p._staging_leftovers = MagicMock(
            return_value={"count": 1, "ids": ["wal_x"], "note": "n"}
        )
        out = _call(p, "oracle_add", content="x")
        self.assertEqual(out["staging_leftovers"]["ids"], ["wal_x"])

    def test_more_than_twenty_are_counted_as_more(self):
        p, _, _ = _provider(fetch=[(f"wal_{i}",) for i in range(21)])
        out = p._staging_leftovers()
        self.assertEqual(out["count"], "20+")
        self.assertEqual(len(out["ids"]), 20)

    def test_a_scoped_session_sees_its_own_only(self):
        p, _, cur = _provider(fetch=[("s.0123456789abcdef:wal_x",)])
        p._scope_id = "user:alice"
        p._id_prefix = lambda: "s.0123456789abcdef:"
        self.assertEqual(p._staging_leftovers()["ids"], ["wal_x"])
        sql, binds = cur.execute.call_args.args
        self.assertIn("scope_id = :scope", sql)
        self.assertEqual(binds["sp1"], "s.0123456789abcdef:wal\\_%")

    def test_a_failed_lookup_reports_nothing(self):
        p, _, cur = _provider()
        cur.execute.side_effect = RuntimeError("ORA-12345")
        self.assertIsNone(p._staging_leftovers())


def _ranked(mid, score, tags=None, session="sess-0", role="fact"):
    """A row as the search hands it to the weighting: no date (no recency
    weight), a text long enough to escape the short-text weight."""
    row = {
        "memory_id": mid,
        "session_id": session,
        "role": role,
        "content": "A row of a length that no weight shortens. " + mid,
        "score": score,
    }
    if tags:
        row["tags"] = tags
    return row


class TestTheSessionsOwnTopicFirst(unittest.TestCase):
    """Searches returned other projects' handoffs above the session's own."""

    def _order(self, p, rows):
        return [(r["memory_id"], r["score"]) for r in p._apply_weights(rows)]

    def test_a_session_without_topics_is_ranked_as_before(self):
        p, _, _ = _provider()
        rows = [
            _ranked("other", 0.80, ["handoff", "project:billing"]),
            _ranked("mine", 0.75, ["handoff", "project:website"]),
        ]
        self.assertEqual(self._order(p, rows), [("other", 0.80), ("mine", 0.75)])

    def test_a_row_of_the_sessions_project_passes_one_that_reads_a_little_better(self):
        p, _, _ = _provider()
        p._note_topics(["handoff", "project:website"])
        rows = [
            _ranked("other", 0.80, ["handoff", "project:billing"]),
            _ranked("mine", 0.75, ["handoff", "project:website"]),
            _ranked("untagged", 0.70),
        ]
        self.assertEqual(
            self._order(p, rows), [("mine", 0.75), ("other", 0.68), ("untagged", 0.595)]
        )

    def test_a_much_better_row_of_another_project_still_wins(self):
        p, _, _ = _provider()
        p._note_topics(["project:website"])
        rows = [
            _ranked("other", 0.95, ["project:billing"]),
            _ranked("mine", 0.60, ["project:website"]),
        ]
        self.assertEqual([m for m, _ in self._order(p, rows)], ["other", "mine"])

    def test_what_the_session_wrote_itself_is_its_own(self):
        p, _, _ = _provider()
        p._note_topics(["project:website"])
        rows = [_ranked("written-here", 0.5, session="sess-1")]
        self.assertEqual(self._order(p, rows), [("written-here", 0.5)])

    def test_a_skill_row_is_left_alone(self):
        p, _, _ = _provider()
        p._note_topics(["project:website"])
        with_topic = self._order(p, [_ranked("skill:h:pdf:c0", 0.6, role="skill")])
        q, _, _ = _provider()
        without = self._order(q, [_ranked("skill:h:pdf:c0", 0.6, role="skill")])
        self.assertEqual(with_topic, without)

    def test_a_plain_or_generic_tag_is_not_a_topic(self):
        p, _, _ = _provider()
        p._note_topics(["handoff", "global", "decision", None, 7])
        self.assertEqual(p._session_topics, set())
        p._note_topics(["Project:Website".lower(), "session:local-abc"])
        self.assertEqual(p._session_topics, {"project:website", "session:local-abc"})

    def test_at_most_thirty_two_topics_are_kept(self):
        p, _, _ = _provider()
        p._note_topics([f"project:p{i}" for i in range(50)])
        self.assertEqual(len(p._session_topics), oracle_plugin._SESSION_TOPICS_MAX)

    def test_the_setting_turns_it_off_and_sets_how_much(self):
        rows = lambda: [_ranked("other", 0.80, ["project:billing"])]  # noqa: E731
        off, _, _ = _provider(topic_boost=0)
        off._note_topics(["project:website"])
        self.assertEqual(self._order(off, rows()), [("other", 0.80)])
        half, _, _ = _provider(topic_boost=0.5)
        half._note_topics(["project:website"])
        self.assertEqual(self._order(half, rows()), [("other", 0.40)])
        self.assertEqual(
            oracle_plugin._read_tuning(use_module_values=True)["topic_boost"], 0.15
        )

    def test_writes_and_reads_name_the_topics(self):
        p, _, _ = _provider()
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        p._confirm_stored = MagicMock(return_value={"confirmed": True})
        p._staging_leftovers = MagicMock(return_value=None)
        _call(p, "oracle_add", content="x", tags=["global", "Project:Website"])
        self.assertEqual(p._session_topics, {"project:website"})
        p._get_rows = MagicMock(return_value=[])
        _call(p, "oracle_get", tags=["handoff", "project:billing"])
        p._search = MagicMock(return_value=[])
        p.handle_tool_call("oracle_search", {"query": "q", "tags": ["machine:host1"]})
        p._update_row = MagicMock(return_value=1)
        _call(p, "oracle_update", memory_id="fact_1", tags=["round:20261219"])
        self.assertEqual(
            p._session_topics,
            {"project:website", "project:billing", "machine:host1", "round:20261219"},
        )

    def test_a_new_session_starts_without_the_topics_of_the_last(self):
        p, _, _ = _provider()
        p._note_topics(["project:website"])
        p._staging_reported = True
        p._new_session_state()
        self.assertEqual(p._session_topics, set())
        self.assertFalse(p._staging_reported)


class TestRecallFloor(unittest.TestCase):
    def _rows(self):
        return [
            {"memory_id": "a", "role": "fact", "content": "x", "score": 0.93},
            {"memory_id": "b", "role": "fact", "content": "x", "score": 0.49},
            {"memory_id": "c", "role": "fact", "content": "x", "score": None},
        ]

    def test_off_by_default(self):
        p, _, _ = _provider()
        memories, _ = p._recall_rows(self._rows())
        self.assertEqual([m["memory_id"] for m in memories], ["a", "b", "c"])
        self.assertEqual(
            oracle_plugin._read_tuning(use_module_values=True)["recall_min_score"], 0.0
        )

    def test_rows_below_the_floor_are_left_out(self):
        p, _, _ = _provider(recall_min_score=0.5)
        memories, _ = p._recall_rows(self._rows())
        self.assertEqual([m["memory_id"] for m in memories], ["a"])

    def test_a_setting_a_table_does_not_carry_is_the_modules(self):
        p, _, _ = _provider()
        del p._tuning["recall_min_score"]
        self.assertEqual(p._tune("recall_min_score"), 0.0)


def _first_words(cur):
    return [str(c.args[0]).split()[0].upper() for c in cur.execute.call_args_list]


class TestTheTrash(unittest.TestCase):
    """One run deleted 382 rows on a misreading; they were put back by hand."""

    def test_the_table_is_the_memory_table_without_its_key_and_with_who_and_when(self):
        ddl = oracle_plugin._trash_ddl("HERMES_AGENT_MEMORY")
        self.assertTrue(ddl.startswith("CREATE TABLE HERMES_AGENT_MEMORY_TRASH ("))
        self.assertIn("memory_id VARCHAR2(128) NOT NULL,", ddl)
        self.assertNotIn("PRIMARY KEY", ddl)
        # a vector of any length: a table made for another model deletes too
        self.assertIn("    embedding VECTOR,\n", ddl)
        self.assertIn("embedding VECTOR(768, FLOAT32)", oracle_plugin.TABLE_DDL)
        for column in oracle_plugin._TRASH_ROW_COLUMNS + (
            "scope_id",
            "deleted_at",
            "deleted_session",
            "deleted_agent",
            "deleted_host",
            "delete_id",
            "restore_token",
        ):
            self.assertRegex(ddl, rf"(?m)^    {column} ", column)
        self.assertEqual(ddl.count("("), ddl.count(")"))
        self.assertTrue(ddl.endswith("restore_token VARCHAR2(32)\n)"))

    def test_every_column_of_a_memory_row_is_copied(self):
        declared = [
            line.split()[0]
            for line in oracle_plugin.TABLE_DDL.splitlines()
            if line.startswith("    ")
        ]
        self.assertEqual(list(oracle_plugin._TRASH_ROW_COLUMNS), declared)
        self.assertEqual(len(declared), 16)
        for column, _ in oracle_plugin._UPGRADE_COLUMNS:
            self.assertIn(column, declared)

    def test_a_delete_copies_the_locked_row_first_in_one_transaction(self):
        p, conn, cur = _provider()
        p._agent_id = "agent-a"
        out = _call(p, "oracle_delete", memory_id="fact_1")
        self.assertEqual(
            out, {"result": "deleted", "memory_id": "fact_1", "restorable_days": 30}
        )
        sqls = _statements(cur)
        self.assertEqual(
            _first_words(cur), ["SELECT", "DELETE", "SELECT", "INSERT", "DELETE"]
        )
        self.assertIn("FROM HERMES_AGENT_MEMORY_TRASH WHERE 1 = 0", sqls[0])
        self.assertIn("FROM HERMES_AGENT_MEMORY_TRASH t WHERE t.deleted_at <", sqls[1])
        self.assertIn(
            "FROM HERMES_AGENT_MEMORY t WHERE memory_id = :id AND NVL(role, 'fact') <> 'skill' "
            "FOR UPDATE",
            sqls[2],
        )
        columns = ", ".join(oracle_plugin._TRASH_ROW_COLUMNS)
        self.assertEqual(
            " ".join(sqls[3].split()),
            f"INSERT /*+ NO_PARALLEL */ INTO HERMES_AGENT_MEMORY_TRASH ({columns}, deleted_at, "
            "deleted_session, deleted_agent, deleted_host, delete_id) "
            f"SELECT {columns}, SYSTIMESTAMP, :dsess, :dagent, :dhost, :did "
            "FROM HERMES_AGENT_MEMORY t WHERE memory_id = :id AND NVL(role, 'fact') <> 'skill'",
        )
        binds = cur.execute.call_args_list[3].args[1]
        self.assertEqual(
            (binds["id"], binds["dsess"], binds["dagent"], binds["did"]),
            ("fact_1", "sess-1", "agent-a", None),
        )
        self.assertTrue(binds["dhost"])
        self.assertTrue(
            sqls[4]
            .lstrip()
            .startswith("DELETE /*+ NO_PARALLEL */ FROM HERMES_AGENT_MEMORY WHERE")
        )
        conn.commit.assert_called_once()

    def test_the_second_delete_of_a_provider_asks_and_clears_nothing_again(self):
        p, _, cur = _provider()
        _call(p, "oracle_delete", memory_id="fact_1")
        cur.execute.reset_mock()
        _call(p, "oracle_delete", memory_id="fact_2")
        self.assertEqual(_first_words(cur), ["SELECT", "INSERT", "DELETE"])

    def test_a_row_that_is_not_there_leaves_nothing_behind(self):
        p, conn, cur = _provider(rowcount=0)
        p._is_skill_row = MagicMock(return_value=False)
        p._near_ids = MagicMock(return_value=[])
        out = p.handle_tool_call("oracle_delete", {"memory_id": "fact_gone"})
        self.assertIn("Memory not found: fact_gone", out)
        conn.commit.assert_not_called()
        conn.rollback.assert_called_once()

    def test_no_trash_table_is_created_once_and_then_used(self):
        p, _, cur = _provider()
        p._schema_policy = ""
        sent = []

        def execute(sql, *args, **kwargs):
            sent.append(" ".join(str(sql).split()))
            if len(sent) == 1:
                raise RuntimeError("ORA-00942: table or view does not exist")

        cur.execute.side_effect = execute
        out = _call(p, "oracle_delete", memory_id="fact_1")
        self.assertEqual(out["restorable_days"], 30)
        self.assertTrue(sent[1].startswith("CREATE TABLE HERMES_AGENT_MEMORY_TRASH ("))
        self.assertEqual(p._trash_state, "ok")

    def test_under_require_existing_nothing_is_created_and_the_delete_is_final(self):
        p, _, cur = _provider()
        p._schema_policy = "REQUIRE_EXISTING"
        sent = []

        def execute(sql, *args, **kwargs):
            sent.append(" ".join(str(sql).split()))
            if len(sent) == 1:
                raise RuntimeError("ORA-00942: table or view does not exist")

        cur.execute.side_effect = execute
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            out = _call(p, "oracle_delete", memory_id="fact_1")
        self.assertEqual(out["restorable_days"], 0)
        self.assertEqual([s.split()[0] for s in sent], ["SELECT", "DELETE"])
        self.assertIn("oracle_delete is final on this database", logs.output[0])
        self.assertIn("CREATE TABLE HERMES_AGENT_MEMORY_TRASH (", logs.output[0])
        self.assertEqual(p._trash_state, "absent")

    def test_another_error_of_the_probe_fails_the_delete(self):
        p, conn, cur = _provider()
        cur.execute.side_effect = RuntimeError("ORA-03113: end-of-file")
        with self.assertRaisesRegex(RuntimeError, "ORA-03113"):
            p._tool_delete({"memory_id": "fact_1"})
        conn.commit.assert_not_called()

    def test_a_table_without_a_column_of_the_copy_still_deletes(self):
        # a table of an older release that no start could bring up to date
        p, conn, cur = _provider()
        p._trash_state = "ok"
        p._trash_purged_at = float("inf")

        def execute(sql, *args, **kwargs):
            if str(sql).lstrip().startswith("INSERT"):
                raise RuntimeError('ORA-00904: "CONV_REF": invalid identifier')

        cur.execute.side_effect = execute
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            out = _call(p, "oracle_delete", memory_id="fact_1")
        self.assertEqual(
            out, {"result": "deleted", "memory_id": "fact_1", "restorable_days": 0}
        )
        self.assertIn("oracle_delete is final on this table", logs.output[0])
        self.assertEqual(p._trash_state, "absent")
        conn.commit.assert_called_once()
        cur.execute.reset_mock()
        _call(p, "oracle_delete", memory_id="fact_2")  # and says it once
        self.assertEqual(_first_words(cur), ["DELETE"])

    def test_any_other_failure_of_the_copy_fails_the_delete(self):
        p, conn, cur = _provider()
        p._trash_state = "ok"
        p._trash_purged_at = float("inf")

        def execute(sql, *args, **kwargs):
            if str(sql).lstrip().startswith("INSERT"):
                raise RuntimeError("ORA-01653: unable to extend table")

        cur.execute.side_effect = execute
        with self.assertRaisesRegex(RuntimeError, "ORA-01653"):
            p._tool_delete({"memory_id": "fact_1"})
        conn.commit.assert_not_called()

    def test_zero_days_is_a_final_delete_with_one_statement(self):
        p, _, cur = _provider(trash_days=0)
        out = _call(p, "oracle_delete", memory_id="fact_1")
        self.assertEqual(out["restorable_days"], 0)
        self.assertEqual(_first_words(cur), ["DELETE"])

    def test_the_setting(self):
        self.assertEqual(
            oracle_plugin._read_tuning(use_module_values=True)["trash_days"], 30
        )

    def test_a_scoped_delete_copies_the_scope_and_its_own_row_only(self):
        p, _, cur = _provider()
        p._scope_id = "u:owui:alice"
        _call(p, "oracle_delete", memory_id="handoff:x")
        insert = " ".join(_statements(cur)[3].split())
        self.assertIn(", conv_ref, scope_id, deleted_at,", insert)
        self.assertIn("SELECT memory_id,", insert)
        self.assertIn(", conv_ref, scope_id, SYSTIMESTAMP,", insert)
        self.assertIn("AND scope_id = :scope", insert)
        self.assertEqual(cur.execute.call_args_list[3].args[1]["scope"], "u:owui:alice")

    def test_a_session_without_scoping_keeps_the_scope_a_row_has(self):
        # the table is scoped by another profile: the column was read at start-up
        p, _, cur = _provider()
        p._column_widths = {"MEMORY_ID": 128, "SCOPE_ID": 300}
        _call(p, "oracle_delete", memory_id="u:owui:alice:handoff:x")
        insert = " ".join(_statements(cur)[3].split())
        self.assertIn(", conv_ref, scope_id, deleted_at,", insert)
        self.assertIn(", conv_ref, scope_id, SYSTIMESTAMP,", insert)
        self.assertNotIn(":scope", insert)  # it filters nothing: it has no scope
        q, _, qcur = _provider()
        q._trash_state = "ok"
        q._column_widths = {"MEMORY_ID": 128, "SCOPE_ID": 300}
        qcur.fetchone.return_value = (1,)
        _call(q, "oracle_delete", memory_id="u:owui:alice:handoff:x", restore=True)
        back = " ".join(_statements(qcur)[2].split())
        self.assertIn("INTO HERMES_AGENT_MEMORY (", back)
        self.assertIn(", conv_ref, scope_id) SELECT", back)
        self.assertIn(", conv_ref, scope_id FROM HERMES_AGENT_MEMORY_TRASH t", back)

    def test_a_table_from_before_scoping_is_never_asked_for_the_column(self):
        p, _, cur = _provider()
        p._column_widths = {"MEMORY_ID": 128}
        _call(p, "oracle_delete", memory_id="fact_1")
        self.assertFalse([s for s in _statements(cur) if "scope" in s.lower()])

    def test_a_purge_keeps_its_rows_under_one_delete_id(self):
        p, _, cur = _provider(rowcount=3)
        cur.fetchone.return_value = (3,)
        out = _call(p, "oracle_delete", session_id="thread-1")
        self.assertEqual(
            out,
            {
                "result": "thread_deleted",
                "session_id": "thread-1",
                "deleted_count": 3,
                "restorable_days": 30,
            },
        )
        self.assertEqual(
            _first_words(cur),
            ["SELECT", "SELECT", "DELETE", "SELECT", "INSERT", "DELETE"],
        )
        binds = cur.execute.call_args_list[4].args[1]
        self.assertRegex(binds["did"], r"^[0-9a-f]{32}$")
        self.assertIn(
            "session_id = :sid AND (role IS NULL OR role <> 'skill')",
            _statements(cur)[4],
        )

    def test_a_dry_run_and_an_empty_session_touch_no_trash(self):
        p, _, cur = _provider()
        cur.fetchone.return_value = (4,)
        _call(p, "oracle_delete", session_id="thread-1", dry_run=True)
        self.assertEqual(_first_words(cur), ["SELECT"])
        q, _, qcur = _provider(rowcount=0)
        qcur.fetchone.return_value = (0,)
        _call(q, "oracle_delete", session_id="thread-1")
        self.assertEqual(_first_words(qcur), ["SELECT", "DELETE"])


class TestAStagingRowDeletedWithNoFinalRow(unittest.TestCase):
    """Facts were lost that way: the staging row was deleted, and the final
    row had never been written."""

    def _deleting(self, final_rows, trash="ok"):
        p, conn, cur = _provider()
        p._trash_state = trash
        p._trash_purged_at = float("inf")
        answers = iter([("The relay restarts nightly.",), (final_rows,)])
        cur.fetchone.side_effect = lambda: next(answers, None)
        return p, conn, cur

    def test_the_reply_warns_and_says_how_to_get_it_back(self):
        p, conn, cur = self._deleting(0)
        out = _call(p, "oracle_delete", memory_id="wal_20261219_relay")
        self.assertEqual(out["result"], "deleted")
        self.assertEqual(
            out["warning"],
            "This was a write-ahead staging row, and no other row holds its text: the fact is not "
            "in memory any more. Restore it with oracle_delete(memory_id='wal_20261219_relay', "
            "restore=true), or store the fact with oracle_add.",
        )
        sqls = [" ".join(s.split()) for s in _statements(cur)]
        self.assertIn(
            "SELECT /*+ NO_PARALLEL */ content_txt FROM HERMES_AGENT_MEMORY WHERE memory_id = :id",
            sqls[0],
        )
        self.assertIn(
            "COUNT(*) FROM HERMES_AGENT_MEMORY WHERE content_txt = :staged", sqls[-1]
        )
        self.assertEqual(
            cur.execute.call_args.args[1]["staged"], "The relay restarts nightly."
        )
        conn.commit.assert_called_once()

    def test_a_final_delete_says_that_it_is_final(self):
        p, _, _ = self._deleting(0, trash="absent")
        out = _call(p, "oracle_delete", memory_id="wal_20261219_relay")
        self.assertEqual(out["restorable_days"], 0)
        self.assertIn(
            "This delete is final: store the fact again with oracle_add", out["warning"]
        )

    def test_a_staging_row_whose_final_row_is_stored_is_deleted_without_a_word(self):
        p, _, _ = self._deleting(1)
        out = _call(p, "oracle_delete", memory_id="wal_20261219_relay")
        self.assertNotIn("warning", out)

    def test_any_other_row_is_not_looked_at(self):
        p, _, cur = _provider()
        p._trash_state = "absent"
        out = _call(p, "oracle_delete", memory_id="fact_1")
        self.assertNotIn("warning", out)
        self.assertEqual(_first_words(cur), ["DELETE"])

    def test_a_look_that_fails_gives_no_warning_and_does_not_fail_the_delete(self):
        p, conn, cur = _provider()
        p._trash_state = "absent"

        def execute(sql, *args, **kwargs):
            if str(sql).lstrip().startswith("SELECT"):
                raise RuntimeError("ORA-00054: resource busy")

        cur.execute.side_effect = execute
        out = _call(p, "oracle_delete", memory_id="wal_20261219_relay")
        self.assertEqual(out["result"], "deleted")
        self.assertNotIn("warning", out)
        conn.commit.assert_called_once()

    def test_a_scoped_session_looks_among_its_own_rows(self):
        p, _, cur = self._deleting(0, trash="absent")
        p._scope_id = "u:owui:alice"
        _call(p, "oracle_delete", memory_id="wal_20261219_relay")
        self.assertIn("scope_id = :scope", _statements(cur)[-1])


class TestRestore(unittest.TestCase):
    def _restoring(self, found, marked):
        p, conn, cur = _provider()
        p._trash_state = "ok"
        cur.fetchone.return_value = (found,)
        counts = iter([None, marked, marked, marked])  # count, mark, insert, delete

        def execute(sql, *args, **kwargs):
            cur.rowcount = next(counts, marked)

        cur.execute.side_effect = execute
        return p, conn, cur

    def test_one_row_comes_back_by_its_id(self):
        p, conn, cur = self._restoring(1, 1)
        out = _call(p, "oracle_delete", memory_id="fact_1", restore=True)
        self.assertEqual(out, {"result": "restored", "memory_id": "fact_1"})
        sqls = [" ".join(s.split()) for s in _statements(cur)]
        self.assertEqual(_first_words(cur), ["SELECT", "UPDATE", "INSERT", "DELETE"])
        self.assertEqual(
            sqls[1],
            "UPDATE /*+ NO_PARALLEL */ HERMES_AGENT_MEMORY_TRASH t SET t.restore_token = :tok "
            "WHERE memory_id = :id AND t.deleted_at >= SYSTIMESTAMP - NUMTODSINTERVAL(:tdays, 'DAY') "
            "AND NOT EXISTS (SELECT 1 FROM HERMES_AGENT_MEMORY m WHERE m.memory_id = t.memory_id) "
            "AND t.deleted_at = (SELECT MAX(x.deleted_at) FROM HERMES_AGENT_MEMORY_TRASH x "
            "WHERE x.memory_id = t.memory_id)",
        )
        mark = cur.execute.call_args_list[1].args[1]
        self.assertEqual((mark["id"], mark["tdays"]), ("fact_1", 30))
        columns = ", ".join(oracle_plugin._TRASH_ROW_COLUMNS)
        self.assertEqual(
            sqls[2],
            f"INSERT /*+ NO_PARALLEL */ INTO HERMES_AGENT_MEMORY ({columns}) SELECT {columns} "
            "FROM HERMES_AGENT_MEMORY_TRASH t WHERE t.restore_token = :tok",
        )
        self.assertEqual(cur.execute.call_args_list[2].args[1], {"tok": mark["tok"]})
        self.assertIn(
            "DELETE /*+ NO_PARALLEL */ FROM HERMES_AGENT_MEMORY_TRASH t WHERE t.restore_token = :tok",
            sqls[3],
        )
        conn.commit.assert_called_once()

    def test_an_id_that_is_stored_again_is_not_overwritten(self):
        p, conn, _ = self._restoring(1, 0)
        out = p.handle_tool_call(
            "oracle_delete", {"memory_id": "fact_1", "restore": True}
        )
        self.assertIn("is stored again under the same id", out)
        conn.commit.assert_not_called()
        conn.rollback.assert_called_once()

    def test_nothing_in_the_trash_says_so_and_where_to_look(self):
        p, _, _ = self._restoring(0, 0)
        out = p.handle_tool_call(
            "oracle_delete", {"memory_id": "fact_1", "restore": True}
        )
        self.assertIn(
            "No deleted row matches memory_id fact_1 within the last 30 days", out
        )
        self.assertIn("deleted=true", out)

    def test_everything_a_session_deleted_comes_back(self):
        p, _, cur = self._restoring(382, 380)
        out = _call(
            p, "oracle_delete", deleted_by="local-abc", restore=True, max_rows=500
        )
        self.assertEqual(
            out,
            {"result": "restored", "restored_count": 380, "skipped_id_stored_again": 2},
        )
        self.assertIn(
            "WHERE t.deleted_session = :rby AND", " ".join(_statements(cur)[1].split())
        )
        self.assertEqual(cur.execute.call_args_list[1].args[1]["rby"], "local-abc")

    def test_more_than_the_call_may_restore_restores_nothing(self):
        p, conn, _ = self._restoring(382, 382)
        out = p.handle_tool_call(
            "oracle_delete", {"deleted_by": "local-abc", "restore": True}
        )
        self.assertIn("382 deleted rows match deleted_by local-abc", out)
        self.assertIn("Repeat with max_rows=382", out)
        conn.commit.assert_not_called()

    def test_a_dry_run_counts_and_restores_nothing(self):
        p, conn, cur = self._restoring(5, 5)
        out = _call(
            p, "oracle_delete", session_id="thread-1", restore=True, dry_run=True
        )
        self.assertEqual(out, {"result": "dry_run", "would_restore": 5})
        self.assertEqual(_first_words(cur), ["SELECT", "UPDATE"])
        self.assertIn(
            "WHERE t.session_id = :rsid AND", " ".join(_statements(cur)[1].split())
        )
        conn.commit.assert_not_called()
        conn.rollback.assert_called_once()

    def test_a_scoped_session_restores_its_own_rows_only(self):
        p, _, cur = self._restoring(1, 1)
        p._scope_id = "u:owui:alice"
        _call(p, "oracle_delete", deleted_by="local-abc", restore=True)
        sqls = [" ".join(s.split()) for s in _statements(cur)]
        self.assertIn("t.deleted_session = :rby AND t.scope_id = :scope AND", sqls[1])
        self.assertIn(", conv_ref, scope_id) SELECT", sqls[2])

    def test_which_rows_must_be_said_exactly_once(self):
        p, _, cur = _provider()
        for args in (
            {},
            {"memory_id": "a", "session_id": "b"},
            {"memory_id": "a", "deleted_by": "c"},
        ):
            out = p.handle_tool_call("oracle_delete", dict(args, restore=True))
            self.assertIn("restore takes exactly one of", out)
        self.assertIn(
            "deleted_by goes with restore=true",
            p.handle_tool_call("oracle_delete", {"deleted_by": "c"}),
        )
        cur.execute.assert_not_called()

    def test_without_a_trash_nothing_can_be_restored(self):
        for setup in ("days", "table"):
            p, _, cur = _provider(**({"trash_days": 0} if setup == "days" else {}))
            if setup == "table":
                cur.execute.side_effect = RuntimeError(
                    "ORA-00942: table or view does not exist"
                )
            out = p.handle_tool_call(
                "oracle_delete", {"memory_id": "fact_1", "restore": True}
            )
            self.assertIn("Nothing can be restored", out)
            # a restore never creates the table
            self.assertFalse(
                [s for s in _statements(cur) if s.lstrip().startswith("CREATE")]
            )

    def test_the_schema_offers_it(self):
        delete = next(
            s for s in oracle_plugin.TOOL_SCHEMAS if s["name"] == "oracle_delete"
        )
        self.assertIn("restore", delete["parameters"]["properties"])
        self.assertIn("deleted_by", delete["parameters"]["properties"])
        get = next(s for s in oracle_plugin.TOOL_SCHEMAS if s["name"] == "oracle_get")
        self.assertIn("deleted", get["parameters"]["properties"])


class TestReadingTheTrash(unittest.TestCase):
    ROW = (
        "fact_1",
        "sess-0",
        "hermes",
        "fact",
        "memory",
        "The text",
        '{"tags": ["a"], "kind": "tool"}',
        STAMP,
        None,
        LATER,
        "local-abc",
    )

    def test_oracle_get_deleted_reads_the_trash_with_who_and_when(self):
        p, _, cur = _provider(fetch=[self.ROW])
        out = _call(p, "oracle_get", memory_id="fact_1", deleted=True)
        row = out["results"][0]
        self.assertEqual(row["content"], "The text")
        self.assertEqual(row["deleted_by"], "local-abc")
        self.assertEqual(row["deleted_at"], oracle_plugin._stamp_text(LATER))
        sql, binds = cur.execute.call_args.args
        self.assertIn("FROM HERMES_AGENT_MEMORY_TRASH t", sql)
        self.assertIn(
            "t.deleted_at >= SYSTIMESTAMP - NUMTODSINTERVAL(:tdays, 'DAY')", sql
        )
        self.assertIn("ORDER BY deleted_at DESC, memory_id", sql)
        self.assertEqual(binds["tdays"], 30)

    def test_without_the_flag_the_trash_is_not_named(self):
        p, _, cur = _provider(fetch=[self.ROW[:9]])
        out = _call(p, "oracle_get", memory_id="fact_1")
        self.assertNotIn("TRASH", cur.execute.call_args.args[0])
        self.assertNotIn("deleted_at", out["results"][0])

    def test_no_trash_table_is_an_empty_answer(self):
        p, _, cur = _provider()
        cur.execute.side_effect = RuntimeError(
            "ORA-00942: table or view does not exist"
        )
        p._near_ids = MagicMock(return_value=[])
        out = _call(p, "oracle_get", tags=["a"], deleted=True)
        self.assertEqual(out["count"], 0)

    def test_no_search_statement_names_the_trash(self):
        p, _, _ = _provider()
        for sql in (
            p._build_text_search_sql("{a}", 5)[0],
            p._build_vector_search_sql("a", 5)[0],
            p._build_hybrid_search_sql("a", "{a}", 5)[0],
        ):
            self.assertNotIn("TRASH", sql.upper())


class TestSupersedes(unittest.TestCase):
    """Superseded rows were marked by hand, in their text."""

    def _adding(self):
        p, conn, cur = _provider()
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        p._confirm_stored = MagicMock(return_value={"confirmed": True})
        p._staging_leftovers = MagicMock(return_value=None)
        return p, conn, cur

    def test_the_old_row_is_marked_once_the_new_one_is_stored(self):
        p, conn, cur = self._adding()
        cur.fetchone.return_value = ('["decision", "project:x"]',)
        out = _call(
            p, "oracle_add", content="Now nightly at 03:00", supersedes=["fact_old"]
        )
        self.assertEqual(out["superseded"], ["fact_old"])
        self.assertNotIn("supersedes_not_found", out)
        select, update = _statements(cur)
        self.assertIn("FOR UPDATE", select)
        self.assertIn("SET '$.tags' = JSON(:stags)", update)
        self.assertIn("SET '$.superseded_by' = :sby", update)
        self.assertIn("NVL(role, 'fact') <> 'skill'", update)
        binds = cur.execute.call_args.args[1]
        self.assertEqual(
            json.loads(binds["stags"]), ["decision", "project:x", "superseded"]
        )
        self.assertEqual(binds["sby"], out["memory_id"])
        self.assertRegex(binds["sat"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        p._insert.assert_called_once()
        conn.commit.assert_called_once()

    def test_a_row_that_is_not_there_is_named(self):
        p, _, cur = self._adding()
        cur.fetchone.return_value = None
        out = _call(p, "oracle_add", content="x", supersedes="fact_gone")
        self.assertEqual(out["supersedes_not_found"], ["fact_gone"])
        self.assertEqual(out["result"], "Fact stored.")

    def test_a_failure_to_mark_is_said_and_the_new_row_stays(self):
        p, _, cur = self._adding()
        cur.execute.side_effect = RuntimeError("ORA-00054: resource busy at host db1")
        out = _call(p, "oracle_add", content="x", supersedes=["fact_old", "fact_older"])
        self.assertIn(
            "fact_old could not be marked (ORA-00054)", out["supersedes_error"]
        )
        self.assertNotIn("db1", out["supersedes_error"])
        self.assertEqual(out["result"], "Fact stored.")

    def test_what_it_refuses_before_anything_is_written(self):
        p, _, cur = self._adding()
        for args, words in (
            (
                {"facts": ["a", "b"], "supersedes": ["fact_old"]},
                "goes with a single fact",
            ),
            (
                {"content": "a", "memory_id": "h:x", "supersedes": ["h:x"]},
                "cannot supersede itself",
            ),
            (
                {"content": "a", "supersedes": [f"fact_{i}" for i in range(11)]},
                "at most 10",
            ),
            ({"content": "a", "supersedes": 7}, "must be a memory_id or a list"),
        ):
            self.assertIn(words, p.handle_tool_call("oracle_add", args), args)
        p._insert.assert_not_called()
        cur.execute.assert_not_called()

    def test_the_argument_takes_one_id_a_list_or_a_list_as_text(self):
        s = oracle_plugin._supersedes_arg
        self.assertEqual(s(None), [])
        self.assertEqual(s("fact_1"), ["fact_1"])
        self.assertEqual(s(["fact_1", "fact_1", "h:x"]), ["fact_1", "h:x"])
        self.assertEqual(s('["fact_1", "h:x"]'), ["fact_1", "h:x"])

    def test_a_replaced_row_is_not_recalled_and_ranks_lower_in_a_search(self):
        p, _, _ = _provider()
        rows = [
            {
                "memory_id": "old",
                "role": "fact",
                "content": "x",
                "score": 0.9,
                "tags": ["superseded"],
            },
            {"memory_id": "new", "role": "fact", "content": "x", "score": 0.8},
        ]
        memories, _ = p._recall_rows(rows)
        self.assertEqual([m["memory_id"] for m in memories], ["new"])
        ranked = p._apply_weights(
            [_ranked("old", 0.9, ["superseded"]), _ranked("new", 0.8)]
        )
        self.assertEqual(
            [(r["memory_id"], r["score"]) for r in ranked],
            [("new", 0.8), ("old", 0.45)],
        )

    def test_a_replaced_row_is_not_offered_as_a_duplicate(self):
        p, _, _ = _provider(fetch=[_vec_row("fact_old", "x", 0.0, ["superseded"])])
        self.assertEqual(p._similar_rows("x"), [])

    def test_oracle_get_says_what_replaced_a_row(self):
        row = (
            "fact_old",
            "sess-0",
            "hermes",
            "fact",
            "memory",
            "Old text",
            '{"tags": ["superseded"], "superseded_by": "fact_new"}',
            STAMP,
            None,
        )
        p, _, _ = _provider(fetch=[row])
        out = _call(p, "oracle_get", memory_id="fact_old")
        self.assertEqual(out["results"][0]["superseded_by"], "fact_new")


WIN = oracle_plugin._EMBED_TEXT_CHARS
STEP = WIN - WIN // 10


def _with_parts(**kwargs):
    """A provider that found its parts table when it started."""
    p, conn, cur = _provider(**kwargs)
    p._parts_state = "ok"
    cur.getbatcherrors.return_value = []
    return p, conn, cur


class TestWindows(unittest.TestCase):
    """A search by meaning found a long row by its first window alone."""

    def test_one_window_covers_a_text_up_to_its_length(self):
        for length in (0, 1, WIN):
            self.assertEqual(oracle_plugin._part_starts(length, 16), [], length)
            self.assertEqual(oracle_plugin._windows_cover(length, 16), length)

    def test_one_character_more_is_one_more_window_that_ends_with_the_text(self):
        self.assertEqual(oracle_plugin._part_starts(WIN + 1, 16), [1])
        self.assertEqual(oracle_plugin._windows_cover(WIN + 1, 16), WIN + 1)

    def test_windows_share_a_tenth_and_the_last_ends_where_the_text_ends(self):
        length = WIN + STEP + 720
        starts = oracle_plugin._part_starts(length, 16)
        self.assertEqual(starts, [STEP, length - WIN])
        self.assertEqual(oracle_plugin._windows_cover(length, 16), length)
        for start in starts:
            self.assertEqual(len(("x" * length)[start : start + WIN]), WIN)

    def test_no_window_is_a_short_tail(self):
        for length in range(WIN + 1, WIN + 4 * STEP, 97):
            for start in oracle_plugin._part_starts(length, 16):
                self.assertEqual(min(length, start + WIN) - start, WIN, length)

    def test_every_character_is_in_a_window_until_the_cap(self):
        for length in (WIN + 1, 3 * WIN, 10 * WIN + 7):
            covered = set(range(min(WIN, length)))
            for start in oracle_plugin._part_starts(length, 16):
                covered.update(range(start, start + WIN))
            self.assertEqual(len(covered), length, length)

    def test_past_the_cap_the_windows_cover_a_prefix(self):
        reach = WIN + 15 * STEP
        self.assertEqual(len(oracle_plugin._part_starts(reach + 5000, 16)), 15)
        self.assertEqual(oracle_plugin._windows_cover(reach + 5000, 16), reach)
        self.assertEqual(oracle_plugin._windows_cover(reach, 16), reach)
        self.assertEqual(oracle_plugin._windows_cover(5 * WIN, 2), WIN + STEP)
        self.assertEqual(oracle_plugin._windows_cover(5 * WIN, 1), WIN)

    def test_the_setting(self):
        self.assertEqual(
            oracle_plugin._read_tuning(use_module_values=True)["embed_parts"], 16
        )
        p, _, _ = _provider()
        self.assertEqual(p._parts_windows(), 1)  # no parts table found
        p._parts_state = "ok"
        self.assertEqual(p._parts_windows(), 16)
        q, _, _ = _with_parts(embed_parts=1)
        self.assertEqual(q._parts_windows(), 1)


class TestTheWindowNote(unittest.TestCase):
    def test_a_text_its_windows_cover_carries_no_note(self):
        note = oracle_plugin._embed_window_note_for_lengths
        self.assertEqual(note([3 * WIN], "facts", windows=16), "")
        self.assertTrue(note([3 * WIN], "facts"))

    def test_a_text_past_the_cap_says_what_is_not_covered(self):
        reach = WIN + 15 * STEP
        note = oracle_plugin._embed_window_note_for_lengths(
            [reach + 2600], "facts", windows=16
        )
        self.assertEqual(
            note,
            f"The stored text is {reach + 2600} characters, longer than the {reach} characters "
            "its 16 embedding windows cover: the last 2600 are not covered by a vector. "
            "The full text is stored and found by text search.",
        )

    def test_several_texts(self):
        reach = WIN + 15 * STEP
        note = oracle_plugin._embed_window_note_for_lengths(
            [10, 2 * WIN, reach + 40, reach + 900], "facts", windows=16
        )
        self.assertEqual(
            note,
            f"2 of 4 stored facts are longer than the {reach} characters that 16 embedding "
            "windows cover; the longest leaves 900 characters outside its vectors. "
            "The full facts are stored and found by text search.",
        )

    def test_one_window_is_the_note_it_always_was(self):
        self.assertEqual(
            oracle_plugin._embed_window_note_for_lengths([WIN + 30], "facts"),
            oracle_plugin._embed_window_note(1, 1, 30, "facts"),
        )
        self.assertIn(
            f"longer than the {WIN}-character embedding window",
            oracle_plugin._embed_window_note(1, 1, 30, "facts"),
        )


class TestThePartsTable(unittest.TestCase):
    def test_the_statement(self):
        ddl = oracle_plugin._parts_ddl("HERMES_AGENT_MEMORY")
        self.assertTrue(ddl.startswith("CREATE TABLE HERMES_AGENT_MEMORY_PARTS ("))
        self.assertIn("embedding VECTOR,", ddl)  # any dimension: it follows the model
        self.assertIn(
            "CONSTRAINT HERMES_AGENT_MEMORY_PARTS_PK PRIMARY KEY (memory_id, part_index)",
            ddl,
        )
        # no foreign key: DROP TABLE and TRUNCATE of the memory table still work
        self.assertNotIn("REFERENCES", ddl)
        self.assertEqual(ddl.count("("), ddl.count(")"))

    def test_a_table_that_is_there_is_found_with_one_statement(self):
        p, _, cur = _provider()
        p._parts_bootstrap(cur)
        self.assertEqual(p._parts_state, "ok")
        self.assertEqual(
            [" ".join(s.split()) for s in _statements(cur)],
            ["SELECT /*+ NO_PARALLEL */ 1 FROM HERMES_AGENT_MEMORY_PARTS WHERE 1 = 0"],
        )

    def _missing(self, policy):
        p, _, cur = _provider()
        p._schema_policy = policy
        sent = []

        def execute(sql, *args, **kwargs):
            sent.append(" ".join(str(sql).split()))
            if len(sent) == 1:
                raise RuntimeError("ORA-00942: table or view does not exist")

        cur.execute.side_effect = execute
        return p, cur, sent

    def test_a_missing_table_is_created_when_the_policy_allows(self):
        p, cur, sent = self._missing("")
        p._parts_bootstrap(cur)
        self.assertEqual(p._parts_state, "ok")
        self.assertEqual(len(sent), 2)
        self.assertTrue(sent[1].startswith("CREATE TABLE HERMES_AGENT_MEMORY_PARTS ("))

    def test_under_require_existing_it_is_not_created_and_the_log_says_how(self):
        p, cur, sent = self._missing("REQUIRE_EXISTING")
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            p._parts_bootstrap(cur)
        self.assertEqual(p._parts_state, "absent")
        self.assertEqual(len(sent), 1)
        self.assertIn(
            "a long row is embedded by its first window alone", logs.output[0]
        )
        self.assertIn("CREATE TABLE HERMES_AGENT_MEMORY_PARTS (", logs.output[0])
        self.assertEqual(p._parts_windows(), 1)

    def test_switched_off_it_is_looked_for_and_not_created(self):
        p, cur, sent = self._missing("")
        p._tuning["embed_parts"] = 1
        p._parts_bootstrap(cur)
        self.assertEqual(p._parts_state, "absent")
        self.assertEqual(len(sent), 1)
        # a table that is there is still not read by a profile that switched it off
        q, _, qcur = _provider(embed_parts=1)
        q._parts_bootstrap(qcur)
        self.assertEqual((q._parts_state, q._parts_windows()), ("ok", 1))

    def test_the_providers_of_one_pool_share_the_answer(self):
        boot = oracle_plugin._SchemaBootstrap()
        self.assertIsNone(boot.parts)
        first, _, _ = _provider()
        first._ensure_schema = MagicMock(
            side_effect=lambda: setattr(first, "_parts_state", "ok")
        )
        first._schema_policy = ""
        first._bootstrap_schema("pool-key-parts", 1.0)
        second, _, _ = _provider()
        second._schema_policy = ""
        second._ensure_schema = MagicMock()
        second._probe_pool = MagicMock()
        try:
            second._bootstrap_schema("pool-key-parts", 1.0)
            second._ensure_schema.assert_not_called()
            self.assertEqual(second._parts_state, "ok")
            self.assertEqual(second._parts_windows(), 16)
        finally:
            for key in [
                k for k in oracle_plugin._SCHEMA_BOOTSTRAPS if k[0] == "pool-key-parts"
            ]:
                del oracle_plugin._SCHEMA_BOOTSTRAPS[key]

    def test_no_failure_of_the_lookup_fails_a_start(self):
        p, _, cur = _provider()
        cur.execute.side_effect = RuntimeError("ORA-03113: end-of-file")
        p._parts_bootstrap(cur)
        self.assertEqual(p._parts_state, "absent")


class TestWritingParts(unittest.TestCase):
    def test_the_row_is_locked_read_and_its_windows_written_in_one_transaction(self):
        text = "".join(chr(97 + i % 26) for i in range(WIN + STEP + 720))
        p, conn, cur = _with_parts()
        cur.fetchone.return_value = ("fact_1", text)
        self.assertIs(p._write_parts("fact_1"), True)
        select, delete = _statements(cur)
        self.assertIn(
            "FROM HERMES_AGENT_MEMORY WHERE memory_id = :id AND embedding IS NOT NULL "
            "AND NVL(role, 'fact') <> 'skill' FOR UPDATE",
            select,
        )
        self.assertIn(
            "DELETE /*+ NO_PARALLEL */ FROM HERMES_AGENT_MEMORY_PARTS WHERE memory_id = :id",
            delete,
        )
        sql, binds = cur.executemany.call_args.args
        self.assertEqual(cur.executemany.call_args.kwargs, {"batcherrors": True})
        self.assertEqual(
            sql,
            "INSERT /*+ NO_PARALLEL */ INTO HERMES_AGENT_MEMORY_PARTS "
            "(memory_id, part_index, embedding, embedding_model, row_stamp) "
            "VALUES (:id, :k, VECTOR_EMBEDDING(BGE_BASE_EN_V1_5 USING :e AS DATA), :m, "
            "(SELECT COALESCE(embedding_updated_at, created_at) FROM HERMES_AGENT_MEMORY "
            "WHERE memory_id = :id))",
        )
        self.assertEqual([b["k"] for b in binds], [1, 2])
        self.assertEqual(binds[0]["e"], text[STEP : STEP + WIN])
        self.assertEqual(binds[1]["e"], text[-WIN:])
        self.assertEqual({b["id"] for b in binds}, {"fact_1"})
        self.assertEqual({b["m"] for b in binds}, {"BGE_BASE_EN_V1_5"})
        conn.commit.assert_called_once()

    def test_a_row_one_window_covers_loses_the_parts_it_had_and_gets_none(self):
        p, conn, cur = _with_parts()
        cur.fetchone.return_value = ("fact_1", "short")
        self.assertIsNone(p._write_parts("fact_1"))
        self.assertEqual(_first_words(cur), ["SELECT", "DELETE"])
        cur.executemany.assert_not_called()
        conn.commit.assert_called_once()

    def test_a_row_that_is_gone_or_has_no_vector_yet_is_left_alone(self):
        p, conn, cur = _with_parts()
        cur.fetchone.return_value = None
        self.assertIsNone(p._write_parts("fact_gone"))
        self.assertEqual(_first_words(cur), ["SELECT"])
        conn.commit.assert_not_called()

    def test_a_window_the_model_refuses_is_reported_and_the_others_are_kept(self):
        p, conn, cur = _with_parts()
        cur.fetchone.return_value = ("fact_1", "x" * (4 * WIN))
        error = MagicMock()
        error.message = "ORA-54401: input too long\nat host db1"
        cur.getbatcherrors.return_value = [error]
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            self.assertIs(p._write_parts("fact_1"), False)
        self.assertIn(
            "1 of the 4 later windows of fact_1 were not embedded (ORA-54401",
            logs.output[0],
        )
        self.assertNotIn("db1", logs.output[0])
        conn.commit.assert_called_once()

    def test_nothing_is_written_without_the_table_or_while_the_model_cools_down(self):
        p, _, cur = _provider()
        self.assertIsNone(p._write_parts("fact_1"))
        q, _, qcur = _with_parts()
        q._onnx_in_cooldown = MagicMock(return_value=True)
        self.assertIsNone(q._write_parts("fact_1"))
        cur.execute.assert_not_called()
        qcur.execute.assert_not_called()

    def test_a_scoped_session_writes_the_parts_of_its_own_row_only(self):
        p, _, cur = _with_parts()
        p._scope_id = "u:owui:alice"
        cur.fetchone.return_value = ("u:owui:alice:handoff:x", "x" * (2 * WIN))
        p._write_parts("handoff:x")
        self.assertIn("AND scope_id = :scope", _statements(cur)[0])
        self.assertEqual(
            {b["id"] for b in cur.executemany.call_args.args[1]},
            {"u:owui:alice:handoff:x"},
        )

    def test_stale_parts_are_removed_at_most_once_an_hour(self):
        p, _, cur = _with_parts()
        cur.fetchone.return_value = ("fact_1", "x" * (2 * WIN))
        p._write_parts("fact_1")
        self.assertEqual(_first_words(cur), ["SELECT", "DELETE"])
        p._parts_purged_at -= oracle_plugin._PARTS_PURGE_EVERY_SECS + 1
        cur.execute.reset_mock()
        p._write_parts("fact_1")
        self.assertEqual(_first_words(cur), ["SELECT", "DELETE", "DELETE"])
        purge = " ".join(_statements(cur)[2].split())
        self.assertIn(
            "FROM HERMES_AGENT_MEMORY_PARTS p WHERE NOT EXISTS (SELECT 1 FROM HERMES_AGENT_MEMORY m "
            "WHERE m.memory_id = p.memory_id AND COALESCE(m.embedding_updated_at, m.created_at) = p.row_stamp)",
            purge,
        )


class TestDeletesTakeThePartsAlong(unittest.TestCase):
    def test_a_delete_by_id_removes_the_rows_parts_in_its_transaction(self):
        p, conn, cur = _with_parts()
        p._trash_state = "ok"
        p._trash_purged_at = float("inf")  # expired copies were cleared just now
        _call(p, "oracle_delete", memory_id="fact_1")
        self.assertEqual(_first_words(cur), ["SELECT", "INSERT", "DELETE", "DELETE"])
        self.assertIn(
            "DELETE /*+ NO_PARALLEL */ FROM HERMES_AGENT_MEMORY_PARTS WHERE memory_id IN "
            "(SELECT memory_id FROM HERMES_AGENT_MEMORY WHERE memory_id = :id "
            "AND NVL(role, 'fact') <> 'skill')",
            " ".join(_statements(cur)[2].split()),
        )
        conn.commit.assert_called_once()

    def test_a_purge_removes_the_parts_of_its_rows(self):
        p, _, cur = _with_parts(rowcount=3)
        p._trash_state = "ok"
        p._trash_purged_at = float("inf")
        cur.fetchone.return_value = (3,)
        _call(p, "oracle_delete", session_id="thread-1")
        self.assertEqual(
            _first_words(cur), ["SELECT", "SELECT", "INSERT", "DELETE", "DELETE"]
        )
        self.assertIn(
            "FROM HERMES_AGENT_MEMORY_PARTS WHERE memory_id IN", _statements(cur)[3]
        )

    def test_parts_that_cannot_be_removed_do_not_fail_the_delete(self):
        p, _, cur = _with_parts()
        p._trash_state = "absent"

        def execute(sql, *args, **kwargs):
            if "_PARTS" in str(sql):
                raise RuntimeError("ORA-00054: resource busy")

        cur.execute.side_effect = execute
        out = _call(p, "oracle_delete", memory_id="fact_1")
        self.assertEqual(out["result"], "deleted")

    def test_without_the_parts_table_a_delete_is_what_it_was(self):
        p, _, cur = _provider()
        p._trash_state = "absent"
        _call(p, "oracle_delete", memory_id="fact_1")
        self.assertEqual(_first_words(cur), ["DELETE"])


class TestWritesEmbedTheirWindows(unittest.TestCase):
    def _adding(self, **kwargs):
        p, conn, cur = _with_parts(**kwargs)
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        p._confirm_stored = MagicMock(return_value={"confirmed": True})
        p._staging_leftovers = MagicMock(return_value=None)
        p._write_parts = MagicMock(return_value=True)
        return p, conn, cur

    def test_a_long_fact_gets_its_windows_and_no_note(self):
        p, _, _ = self._adding()
        out = _call(p, "oracle_add", content="x" * (3 * WIN))
        p._write_parts.assert_called_once_with(out["memory_id"], stored=False)
        self.assertNotIn("embedding_window", out)

    def test_a_short_fact_asks_for_none(self):
        p, _, _ = self._adding()
        _call(p, "oracle_add", content="short")
        p._write_parts.assert_not_called()

    def test_windows_that_were_not_written_bring_the_first_window_note_back(self):
        for answer in (False, None, RuntimeError("ORA-03113")):
            p, _, _ = self._adding()
            p._write_parts = MagicMock(
                **(
                    {"side_effect": answer}
                    if isinstance(answer, Exception)
                    else {"return_value": answer}
                )
            )
            out = _call(p, "oracle_add", content="x" * (3 * WIN))
            self.assertIn(
                f"only the first {WIN} characters", out["embedding_window"], answer
            )
            self.assertEqual(out["result"], "Fact stored.")

    def test_a_fact_past_the_cap_says_how_far(self):
        p, _, _ = self._adding(embed_parts=2)
        out = _call(p, "oracle_add", content="x" * (WIN + STEP + 500))
        self.assertIn(
            "its 2 embedding windows cover: the last 500", out["embedding_window"]
        )

    def test_without_the_parts_table_a_write_is_what_it_was(self):
        p, _, _ = self._adding()
        p._parts_state = None
        out = _call(p, "oracle_add", content="x" * (3 * WIN))
        p._write_parts.assert_not_called()
        self.assertIn(f"only the first {WIN} characters", out["embedding_window"])

    def test_a_batch_asks_for_its_long_facts_only(self):
        p, _, _ = self._adding()
        p._insert_many = MagicMock()
        out = _call(p, "oracle_add", facts=["short", "y" * (2 * WIN)])
        p._write_parts.assert_called_once_with(out["memory_ids"][1], stored=False)

    def test_an_update_embeds_the_windows_of_the_new_text(self):
        p, _, _ = self._adding()
        p._update_row = MagicMock(return_value=1)
        out = _call(p, "oracle_update", memory_id="fact_1", content="z" * (2 * WIN))
        p._write_parts.assert_called_once_with("fact_1", stored=False)
        self.assertNotIn("embedding_window", out)
        p._write_parts.reset_mock()
        _call(p, "oracle_update", memory_id="fact_1", tags=["a"])
        p._write_parts.assert_not_called()


class TestSearchReadsParts(unittest.TestCase):
    def test_without_parts_the_statements_are_the_ones_they_were(self):
        p, _, _ = _provider()
        before = (
            p._build_vector_search_sql("q", 5)[0],
            p._build_hybrid_search_sql("q", "{q}", 5)[0],
        )
        for sql in before:
            self.assertNotIn("_PARTS", sql)
            self.assertNotIn("qvec", sql)
        q, _, _ = _with_parts(embed_parts=1)
        self.assertEqual(
            (
                q._build_vector_search_sql("q", 5)[0],
                q._build_hybrid_search_sql("q", "{q}", 5)[0],
            ),
            before,
        )

    def test_a_row_is_at_the_distance_of_its_nearest_window(self):
        p, _, _ = _with_parts()
        sql, binds = p._build_vector_search_sql("q", 5, "memory", tags=["a"])
        flat = " ".join(sql.split())
        self.assertIn(
            "WITH qvec AS (SELECT /*+ MATERIALIZE NO_PARALLEL */ VECTOR_EMBEDDING(BGE_BASE_EN_V1_5 USING :qv AS DATA) "
            "AS v FROM DUAL)",
            flat,
        )
        self.assertEqual(flat.count("VECTOR_EMBEDDING("), 1)  # embedded once
        # every query block is serial, as in the leg it stands for (#112)
        self.assertEqual(
            flat.count("SELECT "),
            flat.count("SELECT /*+ NO_PARALLEL")
            + flat.count("SELECT /*+ MATERIALIZE NO_PARALLEL"),
        )
        self.assertIn(
            "LEAST(VECTOR_DISTANCE(m.embedding, q.v, COSINE), NVL(pd.part_distance, 2)) AS distance",
            flat,
        )
        self.assertIn(
            "FROM HERMES_AGENT_MEMORY_PARTS p CROSS JOIN qvec pq WHERE p.embedding_model = "
            "'BGE_BASE_EN_V1_5' GROUP BY p.memory_id, p.row_stamp",
            flat,
        )
        self.assertIn(
            "ON pd.part_of = m.memory_id AND pd.part_stamp = COALESCE(m.embedding_updated_at, m.created_at)",
            flat,
        )
        # the filters, the order and the limit of the leg it replaces
        self.assertIn("WHERE embedding IS NOT NULL", flat)
        self.assertIn("AND target = :tgt", flat)
        self.assertTrue(
            flat.endswith(
                "ORDER BY distance ASC, created_at DESC FETCH FIRST :k ROWS ONLY"
            )
        )
        self.assertEqual((binds["qv"], binds["k"], binds["tgt"]), ("q", 5, "memory"))
        self.assertTrue(
            flat.startswith(
                "SELECT /*+ NO_PARALLEL */ memory_id, session_id, agent_id, role, content, target, "
                "0 AS txt_score, distance, created_at, JSON_QUERY(metadata,"
            )
        )

    def test_the_hybrid_statement_carries_the_same_leg(self):
        p, _, _ = _with_parts()
        where, _ = p._row_filters("any")
        sql = p._build_hybrid_search_sql("q", "{q}", 5)[0]
        self.assertIn(p._vector_leg_sql(where), sql)
        self.assertIn("CONTAINS(content, :q, 1) > 0", sql)
        self.assertEqual(sql.count("UNION ALL"), 1)

    def test_the_approximate_fetch_keeps_its_leg_and_reads_the_parts_beside_it(self):
        p, _, _ = _with_parts(approx_vector_search=True)
        where, _ = p._row_filters("any")
        sql = p._build_vector_search_sql("q", 5)[0]
        self.assertIn(p._vector_leg_sql(where, approx=True, parts=False), sql)
        flat = " ".join(sql.split())
        self.assertIn("FETCH APPROX FIRST :k ROWS ONLY", flat)
        self.assertIn(
            "ROW_NUMBER() OVER (PARTITION BY memory_id ORDER BY distance ASC) AS window_rank",
            flat,
        )
        self.assertIn(
            "FROM HERMES_AGENT_MEMORY_PARTS p WHERE p.embedding_model = 'BGE_BASE_EN_V1_5' "
            "GROUP BY p.memory_id, p.row_stamp",
            flat,
        )
        self.assertTrue(
            flat.endswith(
                "WHERE window_rank = 1 ORDER BY distance ASC FETCH FIRST :k ROWS ONLY"
            )
        )
        self.assertEqual(flat.count("SELECT "), flat.count("SELECT /*+ NO_PARALLEL"))

    def test_the_look_for_duplicates_reads_the_rows_own_vectors_only(self):
        p, _, cur = _with_parts(fetch=[])
        p._similar_rows("some new fact")
        self.assertNotIn("_PARTS", cur.execute.call_args.args[0])


class TestRestoredRowsGetTheirWindowsBack(unittest.TestCase):
    def _restoring(self, long_ids):
        p, conn, cur = _with_parts()
        p._trash_state = "ok"
        p._write_parts = MagicMock(return_value=True)
        cur.fetchone.return_value = (len(long_ids) or 1,)
        cur.fetchall.return_value = [(i,) for i in long_ids]
        cur.rowcount = len(long_ids) or 1
        return p, conn, cur

    def test_the_long_rows_among_them_are_embedded_again(self):
        p, _, cur = self._restoring(["fact_1", "fact_2"])
        out = _call(p, "oracle_delete", deleted_by="local-abc", restore=True)
        self.assertEqual(out["restored_count"], 2)
        self.assertEqual(
            [c.args[0] for c in p._write_parts.call_args_list], ["fact_1", "fact_2"]
        )
        self.assertEqual(p._write_parts.call_args.kwargs, {"stored": True})
        listing = " ".join(_statements(cur)[3].split())
        self.assertIn(
            "FROM HERMES_AGENT_MEMORY_TRASH t WHERE t.restore_token = :tok AND t.embedding IS NOT NULL "
            "AND LENGTH(t.content) > :win",
            listing,
        )
        self.assertNotIn("windows_pending", out)

    def test_past_fifty_the_reply_names_the_script(self):
        ids = [f"fact_{i}" for i in range(53)]
        p, _, _ = self._restoring(ids)
        out = _call(
            p, "oracle_delete", deleted_by="local-abc", restore=True, max_rows=100
        )
        self.assertEqual(p._write_parts.call_count, 50)
        self.assertIn(
            "3 long rows have their first embedding window only", out["windows_pending"]
        )
        self.assertIn("reembed_embeddings.py --mode parts", out["windows_pending"])


if __name__ == "__main__":
    unittest.main()
