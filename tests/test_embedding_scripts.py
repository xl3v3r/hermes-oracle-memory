"""#28 item 1, the maintenance side: the turn, session and skill-use rows the
provider stores without an embedding are not a defect. The embedding audit
does not report them and the re-embed script does not fill them.
Fully mocked; no database."""

import argparse
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

scripts_dir = os.path.join(root_dir, "scripts")
if scripts_dir not in sys.path:
    sys.path.insert(0, scripts_dir)

import tests.conftest  # noqa: E402,F401
from tests.conftest import assert_no_secrets  # noqa: E402
import __init__ as oracle_plugin  # noqa: E402
import audit_embeddings  # noqa: E402
import reembed_embeddings  # noqa: E402

common = reembed_embeddings.common
MODEL = "BGE_BASE_EN_V1_5"
TABLE = "HERMES_AGENT_MEMORY"
SKIP = common.unembedded_by_design_sql()
SKIP_M = common.unembedded_by_design_sql("m")


class TestTheCondition(unittest.TestCase):
    def test_text(self):
        self.assertEqual(
            SKIP,
            "(embedding IS NULL AND (NVL(role, 'fact') IN ('turn', 'session') "
            "OR NVL(DBMS_LOB.SUBSTR(content, 13, 1), 'x') = '[skill_usage]'))",
        )
        self.assertEqual(
            SKIP_M,
            SKIP.replace("embedding IS", "m.embedding IS")
            .replace("(role", "(m.role")
            .replace("(content", "(m.content"),
        )

    def test_only_a_row_without_an_embedding_matches(self):
        # A turn row written before this change has an embedding and is
        # audited and re-embedded like any other row.
        self.assertTrue(SKIP.startswith("(embedding IS NULL AND "))

    def test_it_is_never_unknown(self):
        # NOT (...) must keep every other row: no operand may be NULL for a
        # row whose role or content is NULL.
        self.assertIn("NVL(role, 'fact')", SKIP)
        self.assertIn("NVL(DBMS_LOB.SUBSTR(content, 13, 1), 'x')", SKIP)

    def test_it_names_the_rows_the_provider_writes_unembedded(self):
        p = oracle_plugin.OracleMemoryProvider()
        p._pool = MagicMock()
        p._session_id = "sess-1"
        p._agent_context = "primary"
        p._tuning = dict(
            oracle_plugin._read_tuning(use_module_values=True),
            capture=frozenset(oracle_plugin._CAPTURE_ROW_KINDS),
        )
        p._queue_background_insert = MagicMock()
        p.sync_turn("what is the schedule of the billing export", "it runs nightly")
        p.on_session_end(
            [
                {
                    "role": "user",
                    "content": "a message long enough to be kept as session notes",
                }
            ]
        )
        p._on_skill_lifecycle_impl(action="used", skill_name="pdf", session_id="sess-1")
        calls = p._queue_background_insert.call_args_list
        # host_report, the fourth kind, is no row of the memory table (#19).
        self.assertEqual(len(calls), len(oracle_plugin._CAPTURE_ROW_KINDS))
        prefix = "[skill_usage]"
        self.assertEqual(len(prefix), 13)
        self.assertIn(prefix, oracle_plugin._TELEMETRY_PREFIXES)
        for c in calls:
            self.assertIs(c.kwargs["embed"], False)
            by_role = f"'{c.kwargs['role']}'" in "('turn', 'session')"
            by_prefix = c.kwargs["content"][:13] == prefix and f"= '{prefix}'" in SKIP
            self.assertTrue(by_role or by_prefix, c.kwargs)


def _worker(mode, batches):
    conn, cur = MagicMock(), MagicMock()
    conn.cursor.return_value = cur
    cur.fetchall.side_effect = list(batches) + [[]]
    cur.fetchone.return_value = (0,)
    cur.rowcount = 0
    args = argparse.Namespace(
        mode=mode, batch_size=25, tolerance=0.01, resume=False, pga_max_retries=1
    )
    counters = reembed_embeddings.Counters()
    with patch("reembed_embeddings.connect", return_value=conn):
        reembed_embeddings.run_worker(
            idx=0,
            lo=None,
            hi="zzzzzz",
            args=args,
            model=MODEL,
            table=TABLE,
            counters=counters,
            state={},
            stop=reembed_embeddings.threading.Event(),
        )
    return [c[0][0] for c in cur.execute.call_args_list], counters.snapshot()


class TestReembedLeavesThemAlone(unittest.TestCase):
    def test_nulls_mode_does_not_page_over_them(self):
        stmts, _ = _worker("nulls", [[("row1", "content 1")]])
        selects = [
            s
            for s in stmts
            if s.startswith("SELECT /*+ NO_PARALLEL */ memory_id, content FROM (")
        ]
        self.assertEqual(len(selects), 2)
        for sql in selects:
            self.assertIn("(m.embedding IS NULL OR m.embedding_model IS NULL)", sql)
            self.assertIn(f"AND NOT {SKIP_M}", sql)

    def test_nulls_mode_does_not_fill_them(self):
        stmts, _ = _worker("nulls", [[("row1", "content 1"), ("row2", "content 2")]])
        updates = [s for s in stmts if "UPDATE /*+ NO_PARALLEL(m) */" in s]
        self.assertEqual(len(updates), 1)
        self.assertIn("(m.embedding IS NULL OR m.embedding_model IS NULL)", updates[0])
        self.assertIn(f"AND NOT {SKIP_M}", updates[0])

    def test_nulls_mode_partitions_without_them(self):
        conn, cur = MagicMock(), MagicMock()
        conn.cursor.return_value = cur
        cur.fetchall.return_value = [("mid1",), ("mid2",)]
        with patch("reembed_embeddings.connect", return_value=conn):
            reembed_embeddings.partition_bounds("TEST_TABLE", 2, nulls_only=True)
        sql = next(c[0][0] for c in cur.execute.call_args_list if "NTILE" in c[0][0])
        self.assertIn(
            f"WHERE (embedding IS NULL OR embedding_model IS NULL) AND NOT {SKIP}", sql
        )

    def test_a_blind_rewrite_does_not_fill_them_either(self):
        # --mode reembed rewrites every row of each id range (a model
        # migration); a row unembedded on purpose inside the range stays so.
        stmts, _ = _worker("reembed", [[("row1", "content 1"), ("row2", "content 2")]])
        updates = [s for s in stmts if "UPDATE /*+ NO_PARALLEL(m) */" in s]
        self.assertEqual(len(updates), 1)
        self.assertIn(f"AND NOT {SKIP_M}", updates[0])

    def test_modes_that_read_stored_vectors_are_unchanged(self):
        # verify and stale only touch rows that have an embedding.
        for mode in ("verify", "stale"):
            stmts, _ = _worker(mode, [[("row1", "content 1")]])
            self.assertFalse([s for s in stmts if "skill_usage" in s], mode)
            self.assertTrue([s for s in stmts if "m.embedding IS NOT NULL" in s], mode)


class _AuditCursor:
    """Answers the audit's statements from a described table."""

    def __init__(
        self,
        models,
        recent_unstamped=0,
        sample=(),
        distance=0.0,
        long_rows=(0, 0),
        stale_parts=0,
        parts_table=True,
    ):
        self.models = models
        self.recent_unstamped = recent_unstamped
        self.sample = list(sample)
        self.distance = distance
        self.long_rows = (
            long_rows  # (longer than one window, of those in several windows)
        )
        self.stale_parts = stale_parts
        self.parts_table = parts_table
        self.statements: list[str] = []
        self._last = ""

    def execute(self, sql, binds=None):
        self.statements.append(sql)
        self._last = sql
        if "_PARTS" in sql and not self.parts_table:
            raise RuntimeError("ORA-00942: table or view does not exist")

    def fetchall(self):
        if "GROUP BY" in self._last:
            return list(self.models)
        if "DBMS_RANDOM" in self._last:
            return [(mid,) for mid in self.sample]
        return []

    def fetchone(self):
        if "VECTOR_DISTANCE" in self._last:
            return (self.distance,)
        if "_PARTS" in self._last:
            if "LENGTH(m.content)" in self._last:
                return self.long_rows
            return (self.stale_parts,)
        return (self.recent_unstamped,)


def _audit(cur):
    conn = MagicMock()
    conn.cursor.return_value = cur
    args = argparse.Namespace(
        table=TABLE, expected_model=MODEL, sample=50, tolerance=0.01, env_file=None
    )
    with patch("audit_embeddings.connect", return_value=conn):
        return audit_embeddings.run(args)


class TestAuditDoesNotReportThem(unittest.TestCase):
    BY_DESIGN = audit_embeddings._BY_DESIGN

    def test_a_table_with_such_rows_is_clean(self):
        cur = _AuditCursor([(MODEL, 1200), (self.BY_DESIGN, 340)], sample=["a", "b"])
        with self.assertLogs(audit_embeddings.logger, level="INFO") as logs:
            self.assertEqual(_audit(cur), 0)
        out = "\n".join(logs.output)
        self.assertIn("AUDIT OK: all 1,200 rows consistent", out)
        self.assertIn("340 rows without an embedding by design", out)

    def test_the_counts_leave_them_out(self):
        cur = _AuditCursor([(MODEL, 5)])
        _audit(cur)
        grouped = [s for s in cur.statements if "GROUP BY" in s]
        self.assertEqual(len(grouped), 1)
        self.assertIn(
            f"CASE WHEN {SKIP} THEN '{self.BY_DESIGN}' ELSE NVL(embedding_model, '(NULL)') END",
            grouped[0],
        )
        recent = [
            s
            for s in cur.statements
            if "embedding_model IS NULL" in s
            and "COUNT(*)" in s
            and "GROUP BY" not in s
        ]
        self.assertEqual(len(recent), 1)
        self.assertIn(f"AND NOT {SKIP}", recent[0])

    def test_any_other_row_without_a_model_stamp_is_still_a_problem(self):
        cur = _AuditCursor(
            [(MODEL, 1200), ("(NULL)", 7), (self.BY_DESIGN, 340)], recent_unstamped=3
        )
        with self.assertLogs(audit_embeddings.logger, level="ERROR") as logs:
            self.assertEqual(_audit(cur), 1)
        out = "\n".join(logs.output)
        self.assertIn("7 rows carry embedding_model='(NULL)'", out)
        self.assertIn("3 rows written after provenance began", out)
        assert_no_secrets(self, out, ("340",))

    def test_another_model_is_still_a_problem(self):
        cur = _AuditCursor([(MODEL, 10), ("OTHER_MODEL", 2), (self.BY_DESIGN, 4)])
        with self.assertLogs(audit_embeddings.logger, level="ERROR") as logs:
            self.assertEqual(_audit(cur), 1)
        self.assertIn(
            "2 rows carry embedding_model='OTHER_MODEL'", "\n".join(logs.output)
        )

    def test_a_stale_vector_is_still_a_problem(self):
        cur = _AuditCursor(
            [(MODEL, 10), (self.BY_DESIGN, 4)], sample=["a"], distance=0.4
        )
        with self.assertLogs(audit_embeddings.logger, level="ERROR") as logs:
            self.assertEqual(_audit(cur), 1)
        self.assertIn("row a: stored vector does not match", "\n".join(logs.output))

    def test_an_empty_table_is_still_reported(self):
        with self.assertLogs(audit_embeddings.logger, level="WARNING") as logs:
            self.assertEqual(_audit(_AuditCursor([])), 2)
        self.assertIn("table is empty", "\n".join(logs.output))

    def test_a_table_of_only_such_rows_is_not_called_empty(self):
        with self.assertLogs(audit_embeddings.logger, level="INFO") as logs:
            self.assertEqual(_audit(_AuditCursor([(self.BY_DESIGN, 12)])), 0)
        self.assertNotIn("table is empty", "\n".join(logs.output))


class TestAuditCountsLongRows(unittest.TestCase):
    """#11: the audit says how many long rows are embedded in several
    windows. It is information: it is never a problem and never an exit code."""

    def _run(self, **table):
        cur = _AuditCursor([(MODEL, 1200)], sample=["a"], **table)
        with self.assertLogs(audit_embeddings.logger, level="INFO") as logs:
            code = _audit(cur)
        return code, "\n".join(logs.output), cur

    def test_rows_by_their_first_window_alone_name_the_script(self):
        code, text, cur = self._run(long_rows=(40, 31), stale_parts=6)
        self.assertEqual(code, 0)
        self.assertIn(
            "40 rows longer than one embedding window (1200 characters): 31 embedded in several "
            "windows, 9 by the first alone (scripts/reembed_embeddings.py --mode parts embeds the rest)",
            text,
        )
        self.assertIn("6 parts of a text their row no longer holds", text)
        counted = next(s for s in cur.statements if "LENGTH(m.content) > :win" in s)
        self.assertIn("NVL(m.role, 'fact') <> 'skill'", counted)
        self.assertIn(
            "p.row_stamp = COALESCE(m.embedding_updated_at, m.created_at)", counted
        )

    def test_every_long_row_in_windows_says_no_more(self):
        code, text, _ = self._run(long_rows=(40, 40))
        self.assertEqual(code, 0)
        self.assertIn("40 embedded in several windows, 0 by the first alone", text)
        self.assertNotIn("--mode parts", text)
        self.assertNotIn("no longer holds", text)

    def test_no_parts_table_is_said_and_is_not_a_problem(self):
        code, text, _ = self._run(parts_table=False)
        self.assertEqual(code, 0)
        self.assertIn("no table HERMES_AGENT_MEMORY_PARTS", text)
        self.assertIn("AUDIT OK", text)

    def test_switched_off_nothing_is_asked(self):
        with patch.dict(os.environ, {"HERMES_ORACLE_EMBED_PARTS": "1"}):
            code, text, cur = self._run(long_rows=(40, 0))
        self.assertEqual(code, 0)
        self.assertFalse([s for s in cur.statements if "_PARTS" in s])


class _PartsCursor:
    """Answers --mode parts from a described table: {memory_id: text}."""

    def __init__(self, rows, parts_table=True, refuse=()):
        self.rows = dict(rows)
        self.parts_table = parts_table
        self.refuse = set(refuse)  # (memory_id, part_index) the model refuses
        self.statements: list[str] = []
        self.inserted: list[dict] = []
        self.rowcount = 0
        self._last, self._binds, self._errors = "", {}, []

    def execute(self, sql, binds=None):
        flat = " ".join(sql.split())
        self.statements.append(flat)
        self._last, self._binds = flat, binds or {}
        if flat.startswith("CREATE TABLE"):
            self.parts_table = True
        elif "_PARTS" in flat and not self.parts_table:
            raise RuntimeError("ORA-00942: table or view does not exist")
        self.rowcount = 3 if flat.startswith("DELETE") and "NOT EXISTS" in flat else 0

    def executemany(self, sql, binds, batcherrors=False):
        self.statements.append(" ".join(sql.split()))
        self._errors = []
        for b in binds:
            if (b["id"], b["k"]) in self.refuse:
                err = MagicMock()
                err.message = "ORA-54401: input too long"
                self._errors.append(err)
            else:
                self.inserted.append(b)

    def getbatcherrors(self):
        return self._errors

    def fetchall(self):
        if "LENGTH(m.content)" in self._last:
            return [(m, len(t)) for m, t in sorted(self.rows.items())]
        return []

    def fetchone(self):
        if "FOR UPDATE" in self._last:
            text = self.rows.get(self._binds["id"])
            return None if text is None else (text,)
        return (0,)


def _parts(cur, **flags):
    conn = MagicMock()
    conn.cursor.return_value = cur
    args = argparse.Namespace(
        table=TABLE,
        onnx_model=MODEL,
        mode="parts",
        env_file=None,
        embed_chars=None,
        limit=None,
        dry_run=False,
        rewrite=False,
    )
    for key, value in flags.items():
        setattr(args, key, value)
    with (
        patch("reembed_embeddings.connect", return_value=conn),
        patch("reembed_embeddings.guard_serial"),
    ):
        return reembed_embeddings.run(args), conn


class TestReembedParts(unittest.TestCase):
    """#11: the rows stored before 1.1.501 get their later windows."""

    WIN = 1200
    STEP = 1080

    def test_the_script_cuts_the_windows_the_provider_cuts(self):
        for length in (0, 1, 1200, 1201, 2279, 2280, 2281, 5000, 17400, 17401, 90000):
            for windows in (1, 2, 16, 64):
                self.assertEqual(
                    common.part_starts(
                        length, windows, oracle_plugin._EMBED_TEXT_CHARS
                    ),
                    oracle_plugin._part_starts(length, windows),
                    (length, windows),
                )
        self.assertEqual(common.parts_ddl(TABLE), oracle_plugin._parts_ddl(TABLE))
        self.assertEqual(common.embed_parts(), oracle_plugin._EMBED_PARTS_DEFAULT)

    def test_the_setting_is_read_as_the_provider_reads_it(self):
        for raw, want in (
            ("", 16),
            ("1", 1),
            ("8", 8),
            ("200", 64),
            ("0", 16),
            ("x", 16),
            ("-3", 16),
        ):
            with patch.dict(os.environ, {"HERMES_ORACLE_EMBED_PARTS": raw}):
                self.assertEqual(common.embed_parts(), want, raw)

    def test_a_long_row_gets_its_windows_with_the_rows_stamp(self):
        text = "".join(chr(97 + i % 26) for i in range(self.WIN + self.STEP + 720))
        cur = _PartsCursor({"fact_long": text})
        with self.assertLogs(reembed_embeddings.logger, level="INFO") as logs:
            code, conn = _parts(cur)
        self.assertEqual(code, 0)
        self.assertEqual([b["k"] for b in cur.inserted], [1, 2])
        self.assertEqual(cur.inserted[0]["e"], text[self.STEP : self.STEP + self.WIN])
        self.assertEqual(cur.inserted[1]["e"], text[-self.WIN :])
        self.assertEqual({b["m"] for b in cur.inserted}, {MODEL})
        listing = next(s for s in cur.statements if "LENGTH(m.content) > :win" in s)
        self.assertIn(
            "m.embedding IS NOT NULL AND NVL(m.role, 'fact') <> 'skill'", listing
        )
        self.assertIn(
            "AND NOT EXISTS (SELECT 1 FROM HERMES_AGENT_MEMORY_PARTS p WHERE p.memory_id = m.memory_id "
            "AND p.row_stamp = COALESCE(m.embedding_updated_at, m.created_at) "
            "AND p.embedding_model = 'BGE_BASE_EN_V1_5')",
            listing,
        )
        insert = next(s for s in cur.statements if s.startswith("INSERT"))
        self.assertIn(
            "(SELECT COALESCE(embedding_updated_at, created_at) FROM HERMES_AGENT_MEMORY "
            "WHERE memory_id = :id))",
            insert,
        )
        order = [
            s.split()[0]
            for s in cur.statements
            if not s.startswith("SELECT /*+ NO_PARALLEL */ 1")
        ]
        self.assertEqual(order, ["SELECT", "SELECT", "DELETE", "INSERT", "DELETE"])
        self.assertIn("FOR UPDATE", cur.statements[2])
        self.assertEqual(conn.commit.call_count, 2)  # the row, then the stale parts
        self.assertIn(
            "1 row(s), 2 window(s) embedded, 0 not embedded, 3 stale part(s) removed",
            logs.output[-1],
        )

    def test_a_dry_run_counts_and_writes_nothing(self):
        cur = _PartsCursor({"a": "x" * 3000, "b": "y" * 20000})
        with self.assertLogs(reembed_embeddings.logger, level="INFO") as logs:
            code, conn = _parts(cur, dry_run=True)
        self.assertEqual(code, 0)
        self.assertIn("2 long row(s) to embed in 17 more window(s)", logs.output[0])
        self.assertIn("dry run, nothing written", logs.output[1])
        self.assertFalse(
            [
                s
                for s in cur.statements
                if s.split()[0] in ("INSERT", "DELETE", "CREATE")
            ]
        )
        conn.commit.assert_not_called()

    def test_rewrite_takes_the_rows_whose_windows_are_current_too(self):
        cur = _PartsCursor({"a": "x" * 3000})
        with self.assertLogs(reembed_embeddings.logger, level="INFO"):
            _parts(cur, rewrite=True)
        listing = next(s for s in cur.statements if "LENGTH(m.content) > :win" in s)
        self.assertNotIn("NOT EXISTS", listing)

    def test_a_missing_table_is_created_unless_the_policy_forbids_it(self):
        cur = _PartsCursor({"a": "x" * 3000}, parts_table=False)
        with self.assertLogs(reembed_embeddings.logger, level="INFO"):
            code, _ = _parts(cur)
        self.assertEqual(code, 0)
        self.assertTrue(
            [
                s
                for s in cur.statements
                if s.startswith("CREATE TABLE HERMES_AGENT_MEMORY_PARTS (")
            ]
        )
        self.assertEqual(len(cur.inserted), 2)
        kept = _PartsCursor({"a": "x" * 3000}, parts_table=False)
        with (
            patch.dict(os.environ, {"HERMES_ORACLE_SCHEMA_POLICY": "require_existing"}),
            self.assertLogs(reembed_embeddings.logger, level="INFO") as logs,
        ):
            code, _ = _parts(kept)
        self.assertEqual(code, 2)
        self.assertFalse([s for s in kept.statements if s.startswith("CREATE")])
        self.assertIn(
            "Create it: CREATE TABLE HERMES_AGENT_MEMORY_PARTS (", logs.output[-1]
        )
        self.assertEqual(kept.inserted, [])

    def test_a_dry_run_creates_no_table(self):
        cur = _PartsCursor({"a": "x" * 3000}, parts_table=False)
        with self.assertLogs(reembed_embeddings.logger, level="INFO"):
            code, _ = _parts(cur, dry_run=True)
        self.assertEqual(code, 0)
        self.assertFalse([s for s in cur.statements if s.startswith("CREATE")])

    def test_a_window_the_model_refuses_is_counted_and_the_rest_is_kept(self):
        cur = _PartsCursor({"a": "x" * 5000}, refuse={("a", 2)})
        with self.assertLogs(reembed_embeddings.logger, level="INFO") as logs:
            code, _ = _parts(cur)
        self.assertEqual(code, 1)
        self.assertEqual([b["k"] for b in cur.inserted], [1, 3, 4])
        self.assertTrue(
            [
                m
                for m in logs.output
                if "1 of the 4 later windows of a were not embedded (ORA-54401" in m
            ]
        )

    def test_a_row_that_went_since_the_list_was_read_is_passed_over(self):
        cur = _PartsCursor({"a": "x" * 3000})
        original = cur.fetchone

        def fetchone():
            if "FOR UPDATE" in cur._last:
                return None
            return original()

        cur.fetchone = fetchone
        with self.assertLogs(reembed_embeddings.logger, level="INFO") as logs:
            code, conn = _parts(cur)
        self.assertEqual(code, 0)
        self.assertEqual(cur.inserted, [])
        conn.rollback.assert_called_once()
        self.assertIn("0 row(s), 0 window(s) embedded", logs.output[-1])

    def test_switched_off_it_does_not_start(self):
        cur = _PartsCursor({"a": "x" * 3000})
        with (
            patch.dict(os.environ, {"HERMES_ORACLE_EMBED_PARTS": "1"}),
            self.assertLogs(reembed_embeddings.logger, level="ERROR") as logs,
        ):
            code, _ = _parts(cur)
        self.assertEqual(code, 2)
        self.assertEqual(cur.statements, [])
        self.assertIn("HERMES_ORACLE_EMBED_PARTS is 1", logs.output[0])


if __name__ == "__main__":
    unittest.main()
