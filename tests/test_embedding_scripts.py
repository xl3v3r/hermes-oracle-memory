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
            capture=frozenset(oracle_plugin._CAPTURE_KINDS),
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
        self.assertEqual(len(calls), len(oracle_plugin._CAPTURE_KINDS))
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

    def __init__(self, models, recent_unstamped=0, sample=(), distance=0.0):
        self.models = models
        self.recent_unstamped = recent_unstamped
        self.sample = list(sample)
        self.distance = distance
        self.statements: list[str] = []
        self._last = ""

    def execute(self, sql, binds=None):
        self.statements.append(sql)
        self._last = sql

    def fetchall(self):
        if "GROUP BY" in self._last:
            return list(self.models)
        if "DBMS_RANDOM" in self._last:
            return [(mid,) for mid in self.sample]
        return []

    def fetchone(self):
        if "VECTOR_DISTANCE" in self._last:
            return (self.distance,)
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


if __name__ == "__main__":
    unittest.main()
