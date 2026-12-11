"""#77: a memory table can hold narrower columns than the plugin's DDL declares
(the bootstrap adds missing columns and never widens one). The bootstrap reads
the widths the table really has, warns about every column narrower than the
DDL, and a memory_id that does not fit the MEMORY_ID column is refused before
the INSERT, with an error that names the limit. The limit is the width read
from the table, never a constant. No database: cursors are fakes."""

import json
import os
import re
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402

T = "HERMES_AGENT_MEMORY"
DDL = oracle_plugin._DDL_COLUMN_WIDTHS
PREFIX = oracle_plugin._SCOPE_ID_PREFIX_LEN
ALICE = "u:owui:alice"

# (index_name, index_type, index_subtype, ityp_name, domidx_opstatus, column_name)
INDEXES = [
    ("SYS_C001", "NORMAL", None, None, None, "MEMORY_ID"),
    (f"{T}_TXT_IDX", "DOMAIN", None, "CONTEXT_V2", "VALID", "CONTENT"),
    (f"{T}_VEC_IDX", "VECTOR", "INMEMORY_NEIGHBOR_GRAPH_HNSW", None, None, "EMBEDDING"),
]


def _widths(**changed):
    """The DDL's widths, with *changed* columns at another width."""
    return {**DDL, **{name.upper(): width for name, width in changed.items()}}


# The columns of the DDL that are not VARCHAR2: the dictionary lists them with
# the others (#76), at width 0.
OTHER_COLUMNS = {
    name.upper(): 0
    for name in re.findall(r"(?m)^\s+(\w+)\s", oracle_plugin.TABLE_DDL)
    if name.upper() not in DDL
}


class FakeCursor:
    """Records statements. *widths* answers the column query of the data
    dictionary (None: no row for the table); *description* is what an empty
    query on the table describes; *errors* maps a pattern to the error the
    first matching statement raises."""

    def __init__(self, widths=None, description=None, errors=None):
        self.widths = widths
        self.table_description = description
        self.errors = dict(errors or {})
        self.statements: list[str] = []
        self.binds: list = []
        self.description = None
        self.rowcount = 0
        self._last = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def _run(self, sql, binds):
        self._last = sql
        self.statements.append(sql)
        self.binds.append(binds)
        self.description = None
        for pattern, err in self.errors.items():
            if re.search(pattern, sql, re.I | re.S):
                raise Exception(err)
        if re.match(r"\s*SELECT\s+\*", sql, re.I):
            self.description = self.table_description

    def execute(self, sql, binds=None, **kw):
        self._run(sql, binds)

    def executemany(self, sql, binds=None, **kw):
        self._run(sql, binds)

    def fetchone(self):
        return (0,)

    def fetchall(self):
        last = self._last.upper()
        if "USER_INDEXES" in last:
            return list(INDEXES)
        if "USER_TAB_COLUMNS" in last:
            return (
                sorted({**OTHER_COLUMNS, **self.widths}.items()) if self.widths else []
            )
        return []

    def matching(self, pattern):
        return [s for s in self.statements if re.match(pattern, s, re.I)]

    def inserts(self):
        return [
            (s, b)
            for s, b in zip(self.statements, self.binds)
            if re.match(r"\s*INSERT\b", s, re.I)
        ]

    def width_reads(self):
        return [s for s in self.statements if "USER_TAB_COLUMNS" in s.upper()]


def _provider(cur, scope=None):
    p = oracle_plugin.OracleMemoryProvider()
    p._table = T
    p._onnx_model = "BGE_BASE_EN_V1_5"
    p._session_id = "sess-1"
    p._scope_id = scope
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value = cur
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    p._similar_rows = MagicMock(return_value=[])
    p._queue_embed_backfill = MagicMock()
    p._onnx_in_cooldown = MagicMock(return_value=False)
    return p


def _bootstrap(cur, scope=None, policy=None):
    p = _provider(cur, scope)
    with patch.dict(os.environ):
        os.environ.pop("HERMES_ORACLE_SCHEMA_POLICY", None)
        if policy:
            os.environ["HERMES_ORACLE_SCHEMA_POLICY"] = policy
        p._ensure_schema()
    return p


def _started(width, scope=None, live=None):
    """A provider whose bootstrap read MEMORY_ID at *width* (None: the widths
    could not be read). *live* is what the table answers from then on."""
    cur = FakeCursor(
        widths=_widths(memory_id=live or width) if (live or width) else None
    )
    p = _provider(cur, scope)
    if width:
        p._column_widths = _widths(memory_id=width)
        p._schema_warnings = oracle_plugin._width_drift_warnings(
            T, p._column_widths, p._ddl_widths()
        )
    return p, cur


def _add(p, mid, content="state"):
    return p.handle_tool_call("oracle_add", {"content": content, "memory_id": mid})


class _Case(unittest.TestCase):
    def setUp(self):
        oracle_plugin._SCHEMA_WARNINGS_LOGGED.clear()
        self.addCleanup(oracle_plugin._SCHEMA_WARNINGS_LOGGED.clear)


class TestDdlWidths(unittest.TestCase):
    def test_every_varchar2_column_of_the_ddl_is_known(self):
        declared = re.findall(
            r"(?im)^\s*(\w+)\s+VARCHAR2\((\d+)\)", oracle_plugin.TABLE_DDL
        )
        self.assertEqual(DDL, {name.upper(): int(width) for name, width in declared})
        self.assertEqual(len(declared), 9)
        self.assertEqual(
            (DDL["MEMORY_ID"], DDL["ROLE"], DDL["SESSION_ID"]), (128, 64, 128)
        )


class TestDriftDetection(_Case):
    def test_narrower_columns_are_reported_at_warning_level(self):
        """The table of #77: MEMORY_ID 64 (DDL 128), ROLE 32 (DDL 64), and
        SESSION_ID 256 (DDL 128, the harmless direction)."""
        cur = FakeCursor(widths=_widths(memory_id=64, role=32, session_id=256))
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            p = _bootstrap(cur)
        lines = [r.getMessage() for r in logs.records if r.levelname == "WARNING"]
        self.assertEqual(len(lines), 2, lines)
        by_column = {
            name: next(line for line in lines if f"{T}.{name} " in line)
            for name in ("MEMORY_ID", "ROLE")
        }
        self.assertRegex(by_column["MEMORY_ID"], r"holds 64 characters.*\b128\b")
        self.assertRegex(by_column["ROLE"], r"holds 32 characters.*\b64\b")
        self.assertNotIn("SESSION_ID", "\n".join(lines))
        self.assertEqual(len(p.health()["schema_warnings"]), 2)
        self.assertEqual(p._column_widths["MEMORY_ID"], 64)

    def test_matching_widths_stay_quiet(self):
        cur = FakeCursor(widths=_widths())
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p = _bootstrap(cur)
        self.assertEqual(p.health()["schema_warnings"], [])
        self.assertEqual(p._column_widths, DDL)

    def test_wider_columns_stay_quiet(self):
        cur = FakeCursor(widths=_widths(memory_id=256, session_id=256, role=128))
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p = _bootstrap(cur)
        self.assertEqual(p.health()["schema_warnings"], [])

    def test_a_schema_the_plugin_only_verifies_is_checked_too(self):
        cur = FakeCursor(widths=_widths(memory_id=64))
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            p = _bootstrap(cur, policy="REQUIRE_EXISTING")
        self.assertIn(f"{T}.MEMORY_ID holds 64 characters", "\n".join(logs.output))
        self.assertEqual(p._column_widths["MEMORY_ID"], 64)
        self.assertEqual(cur.matching(r"\s*(CREATE|ALTER|DROP)\b"), [])

    def test_no_statement_changes_a_column_width(self):
        cur = FakeCursor(widths=_widths(memory_id=64, role=32))
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p = _bootstrap(cur)
        _add(p, "x" * 68)
        for s in cur.statements:
            self.assertNotRegex(s, r"(?i)\bMODIFY\b", s)
        for s in cur.matching(r"\s*ALTER\b"):
            self.assertRegex(s, r"(?i)^ALTER TABLE \w+ ADD \(", s)

    def test_the_scope_column_is_checked_when_a_scope_is_bound(self):
        narrow = dict(_widths(), SCOPE_ID=100)
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            _bootstrap(FakeCursor(widths=narrow), scope=ALICE)
        self.assertRegex(
            "\n".join(logs.output), rf"{T}\.SCOPE_ID holds 100 characters.*\b300\b"
        )
        # Without a scope no statement names that column, so its width is no concern.
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            _bootstrap(FakeCursor(widths=narrow))

    def test_said_once_per_process_and_kept_in_health(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            _bootstrap(FakeCursor(widths=_widths(memory_id=64)))
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            again = _bootstrap(FakeCursor(widths=_widths(memory_id=64)))
        self.assertEqual(len(again.health()["schema_warnings"]), 1)


class TestWidthSources(_Case):
    """The data dictionary first; for a table it does not list (a synonym for
    another schema's table), what an empty query on the table describes."""

    # (name, type, display_size, internal_size, precision, scale, null_ok)
    DESCRIPTION = [
        ("MEMORY_ID", "DB_TYPE_VARCHAR", 64, 64, None, None, False),
        ("SESSION_ID", "DB_TYPE_VARCHAR", 128, 128, None, None, True),
        ("ROLE", "DB_TYPE_VARCHAR", 32, 32, None, None, True),
        ("CONTENT", "DB_TYPE_CLOB", None, None, None, None, True),
        ("TURN_INDEX", "DB_TYPE_NUMBER", 127, None, 0, -127, True),
    ]

    def test_dictionary_widths_are_used_without_a_second_query(self):
        cur = FakeCursor(widths=_widths(memory_id=64), description=self.DESCRIPTION)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            _bootstrap(cur)
        self.assertEqual(len(cur.width_reads()), 1)
        self.assertEqual(cur.matching(r"\s*SELECT\s+\*"), [])

    def test_table_the_dictionary_does_not_list_is_described_instead(self):
        cur = FakeCursor(widths=None, description=self.DESCRIPTION)
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            p = _bootstrap(cur)
        joined = "\n".join(logs.output)
        self.assertIn(f"{T}.MEMORY_ID holds 64 characters", joined)
        self.assertIn(f"{T}.ROLE holds 32 characters", joined)
        self.assertEqual(
            p._column_widths, {"MEMORY_ID": 64, "SESSION_ID": 128, "ROLE": 32}
        )
        self.assertEqual(p._id_width(), 64)

    def test_unreadable_dictionary_falls_back_too(self):
        cur = FakeCursor(
            description=self.DESCRIPTION,
            errors={"USER_TAB_COLUMNS": "ORA-00942: table or view does not exist"},
        )
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p = _bootstrap(cur)
        self.assertEqual(p._column_widths["MEMORY_ID"], 64)

    def test_unknown_widths_change_nothing(self):
        """Neither source answers: no warning, and the DDL's width applies as before."""
        cur = FakeCursor(widths=None, description=None)
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p = _bootstrap(cur)
        self.assertEqual(p._column_widths, {})
        self.assertEqual(p._id_width(), DDL["MEMORY_ID"])
        self.assertEqual(p.health()["schema_warnings"], [])

    def test_rows_of_another_shape_are_ignored(self):
        cur = FakeCursor(
            widths={
                "MEMORY_ID": None,
                "ROLE": "wide",
                "TARGET": True,
                "TURN_ID": 0,
                "AGENT_ID": 64.0,
            }
        )
        p = _provider(cur)
        self.assertEqual(p._read_column_widths(cur), {"AGENT_ID": 64})

    def test_every_provider_of_a_shared_bootstrap_gets_the_widths(self):
        oracle_plugin._reset_pool_registry()
        self.addCleanup(oracle_plugin._reset_pool_registry)
        first = _provider(FakeCursor(widths=_widths(memory_id=64)))
        second = _provider(FakeCursor(widths=_widths()))
        first._schema_policy = second._schema_policy = ""
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            first._bootstrap_schema("key", 1.0)
        second._bootstrap_schema("key", 1.0)
        self.assertEqual(second._column_widths, first._column_widths)
        self.assertEqual(second._id_width(), 64)
        self.assertEqual(
            second.health()["schema_warnings"], first.health()["schema_warnings"]
        )
        second._column_widths["MEMORY_ID"] = 128
        self.assertEqual(first._id_width(), 64)  # copies, not one shared dict


class TestCallerIdsFailEarly(_Case):
    def test_the_observed_68_character_id_is_refused_before_the_insert(self):
        p, cur = _started(64)
        with self.assertNoLogs(oracle_plugin.logger, level="ERROR"):
            out = _add(p, "x" * 68)
        self.assertEqual(out, "error")
        self.assertIn("memory_id must be at most 64 characters", out)
        self.assertIn("this one has 68", out)
        self.assertIn(f"{T}.MEMORY_ID", out)
        self.assertIn("Nothing was written", out)
        self.assertNotIn("ORA-12899", out)
        self.assertEqual(cur.inserts(), [])
        self.assertEqual(cur.matching(r"\s*UPDATE\b"), [])

    def test_ids_up_to_the_width_are_stored_unchanged(self):
        for width in (64, 128):
            for length in (1, 21, width - 1, width):
                with self.subTest(width=width, length=length):
                    p, cur = _started(width)
                    mid = "h" * length
                    out = json.loads(_add(p, mid))
                    self.assertEqual(out["memory_id"], mid)
                    inserts = cur.inserts()
                    self.assertEqual(len(inserts), 1)
                    self.assertEqual(inserts[0][1][0], mid)
                    self.assertEqual(
                        cur.width_reads(), []
                    )  # nothing re-read for an id that fits

    def test_the_limit_follows_the_width_of_the_table(self):
        """Not a constant: the same id is refused at 64 and stored at 128, and
        any other width the table reports is the limit as well."""
        mid = "x" * 68
        p64, cur64 = _started(64)
        self.assertEqual(_add(p64, mid), "error")
        self.assertEqual(cur64.inserts(), [])
        p128, cur128 = _started(128)
        self.assertEqual(json.loads(_add(p128, mid))["memory_id"], mid)
        self.assertEqual(len(cur128.inserts()), 1)
        for width in (40, 64, 100, 128):
            with self.subTest(width=width):
                p, cur = _started(width)
                self.assertEqual(p._id_width(), width)
                self.assertEqual(
                    json.loads(_add(p, "y" * width))["memory_id"], "y" * width
                )
                if width < DDL["MEMORY_ID"]:
                    out = _add(p, "y" * (width + 1))
                    self.assertIn(f"at most {width} characters", out)
                    self.assertEqual(len(cur.inserts()), 1)

    def test_unread_widths_keep_the_ddl_limit(self):
        p, cur = _started(None)
        self.assertEqual(p._id_width(), 128)
        self.assertEqual(json.loads(_add(p, "x" * 128))["memory_id"], "x" * 128)
        self.assertEqual(len(cur.inserts()), 1)
        self.assertEqual(
            _add(p, "x" * 129), "error"
        )  # the documented 1-128 rule, as before

    def test_a_wider_table_does_not_raise_the_documented_limit(self):
        p, cur = _started(256)
        self.assertIn("1-128", _add(p, "x" * 129))
        self.assertEqual(cur.inserts(), [])


class TestScopedIds(_Case):
    def test_scoped_id_max_follows_the_width(self):
        self.assertEqual(oracle_plugin._scoped_id_max(), 128 - PREFIX)
        self.assertEqual(oracle_plugin._scoped_id_max(128), 128 - PREFIX)
        self.assertEqual(oracle_plugin._scoped_id_max(64), 64 - PREFIX)
        self.assertEqual(oracle_plugin._scoped_id_max(PREFIX - 1), 0)

    def test_prefixed_ids_fit_the_column_at_either_width(self):
        for width in (64, 128):
            with self.subTest(width=width):
                p, cur = _started(width, scope=ALICE)
                limit = oracle_plugin._scoped_id_max(p._id_width())
                self.assertEqual(limit, width - PREFIX)
                mid = "h" * limit
                self.assertEqual(len(p._store_id(mid)), width)
                self.assertEqual(json.loads(_add(p, mid))["memory_id"], mid)
                stored = cur.inserts()[0][1][0]
                self.assertEqual(stored, p._store_id(mid))
                self.assertLessEqual(len(stored), width)

    def test_one_character_more_is_refused_before_the_insert(self):
        for width in (64, 128):
            with self.subTest(width=width):
                p, cur = _started(width, scope=ALICE)
                out = _add(p, "h" * (width - PREFIX + 1))
                self.assertEqual(out, "error")
                self.assertIn(
                    f"at most {width - PREFIX} characters in this session", out
                )
                self.assertEqual(cur.inserts(), [])

    def test_narrow_table_error_names_the_column_and_the_prefix(self):
        p, _ = _started(64, scope=ALICE)
        out = _add(p, "h" * 50)
        self.assertIn(f"at most {64 - PREFIX} characters in this session", out)
        self.assertIn(f"{T}.MEMORY_ID", out)
        self.assertIn(f"{PREFIX}-character scope prefix", out)


class TestWidenedSinceTheBootstrap(_Case):
    """Before an id is refused for the width read at the bootstrap, that width
    is read again: a column widened meanwhile must not keep refusing."""

    def test_refusal_is_rechecked_and_the_new_width_applies(self):
        p, cur = _started(64, live=128)
        self.assertEqual(len(p.health()["schema_warnings"]), 1)
        mid = "x" * 68
        self.assertEqual(json.loads(_add(p, mid))["memory_id"], mid)
        self.assertEqual(len(cur.width_reads()), 1)
        self.assertEqual(len(cur.inserts()), 1)
        self.assertEqual(p._id_width(), 128)
        self.assertEqual(p.health()["schema_warnings"], [])
        _add(p, "y" * 100)
        self.assertEqual(len(cur.width_reads()), 1)  # the new width is kept

    def test_still_narrow_is_still_refused(self):
        p, cur = _started(64, live=64)
        self.assertEqual(_add(p, "x" * 68), "error")
        self.assertEqual(len(cur.width_reads()), 1)
        self.assertEqual(cur.inserts(), [])
        self.assertEqual(len(p.health()["schema_warnings"]), 1)

    def test_failed_recheck_keeps_the_known_width(self):
        p, cur = _started(64, live=128)
        cur.errors["USER_TAB_COLUMNS"] = (
            "ORA-03113: end-of-file on communication channel"
        )
        cur.table_description = None
        out = _add(p, "x" * 68)
        self.assertIn("at most 64 characters", out)
        self.assertEqual(cur.inserts(), [])
        self.assertEqual(p._id_width(), 64)

    def test_recheck_without_a_pool_keeps_the_known_width(self):
        p, _ = _started(64, live=128)
        p._pool.acquire.side_effect = RuntimeError(
            "DPY-4005: timed out waiting for the connection pool"
        )
        self.assertEqual(p._id_width(68), 64)


class TestEveryInsertIsChecked(_Case):
    """_insert and _insert_many are the only writers of new rows: an id the
    table cannot hold stops there, whoever built it."""

    ROW = {"session_id": "s", "role": "fact", "content": "c", "target": "memory"}

    def test_insert_refuses_before_any_statement(self):
        p, cur = _started(64)
        with self.assertRaises(oracle_plugin._IdTooLong) as raised:
            p._insert(memory_id="skill:host:" + "n" * 60, **self.ROW)
        text = str(raised.exception)
        self.assertRegex(text, r"has 71 characters.*MEMORY_ID.*holds 64")
        self.assertIn("nothing was written", text)
        self.assertEqual(cur.inserts(), [])
        with self.assertRaises(oracle_plugin._IdTooLong):
            p._insert(memory_id="t" * 65, embed=False, **self.ROW)
        self.assertEqual(cur.inserts(), [])

    def test_insert_many_refuses_the_whole_batch(self):
        p, cur = _started(64)
        rows = [dict(self.ROW, memory_id="ok_1"), dict(self.ROW, memory_id="k" * 65)]
        with self.assertRaises(oracle_plugin._IdTooLong):
            p._insert_many(rows)
        tx_conn = MagicMock()
        with self.assertRaises(oracle_plugin._IdTooLong):
            p._insert_many(rows, tx_conn=tx_conn)
        self.assertEqual(cur.inserts(), [])
        tx_conn.cursor.assert_not_called()

    def test_ids_that_fit_are_written(self):
        p, cur = _started(64)
        p._insert(memory_id="f" * 64, **self.ROW)
        p._insert_many(
            [
                dict(self.ROW, memory_id="g" * 64),
                dict(self.ROW, memory_id="chk_0123456789abcdef"),
            ]
        )
        self.assertEqual(len(cur.inserts()), 2)
        self.assertEqual(cur.width_reads(), [])

    def test_unread_width_is_left_to_the_database(self):
        """No width was read, so nothing is refused on an assumption."""
        p, cur = _started(None)
        p._insert(memory_id="w" * 200, **self.ROW)
        self.assertEqual(len(cur.inserts()), 1)

    def test_error_does_not_cost_a_healthy_pooled_session(self):
        self.assertTrue(
            issubclass(oracle_plugin._IdTooLong, oracle_plugin._PolicyError)
        )
        p, _ = _started(64)
        with self.assertRaises(oracle_plugin._IdTooLong):
            with p._acquire_checked() as conn:
                p._insert_many([dict(self.ROW, memory_id="k" * 65)], tx_conn=conn)
        p._pool.drop.assert_not_called()

    def test_background_row_is_reported_and_counted(self):
        p, cur = _started(64)
        item = dict(self.ROW, memory_id="b" * 70, metadata={"kind": "turn"})
        with (
            patch.object(oracle_plugin.time, "sleep"),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as logs,
        ):
            p._write_item_with_retry(item)
        joined = "\n".join(logs.output)
        self.assertIn("holds 64", joined)
        self.assertIn("b" * 70, joined)
        self.assertEqual(p.health()["write_failures"], 1)
        self.assertEqual(cur.inserts(), [])


if __name__ == "__main__":
    unittest.main()
