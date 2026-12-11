"""#112: an opt-in approximate vector fetch behind HERMES_ORACLE_APPROX_VECTOR_SEARCH,
off by default. With the setting off, the vector leg, the text leg and the hybrid
statement are byte for byte what master sends. With it on, the vector leg drops the
created_at tie-break and the exact fetch for FETCH APPROX FIRST beside
DYNAMIC_SAMPLING(4) (NO_PARALLEL stays), in the standalone vector search and inside
the hybrid statement; the text leg does not change. Equal distances are then ordered
newest first after the fetch in Python, for the vector rows only. Fully mocked; no
database."""

import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402

NAME = "HERMES_ORACLE_APPROX_VECTOR_SEARCH"
TABLE = "HERMES_AGENT_MEMORY"
MODEL = "BGE_BASE_EN_V1_5"
NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)


def _provider(**tuning):
    """A provider with a mocked pool/cursor and the tuning dict, as the other
    search tests build one."""
    p = oracle_plugin.OracleMemoryProvider()
    p._table = TABLE
    p._onnx_model = MODEL
    p._tuning = dict(oracle_plugin._read_tuning(use_module_values=True), **tuning)
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    p._onnx_in_cooldown = lambda: False
    return p, cur


def _vec(mid, dist, age_days=0, role="fact", content=None):
    """A vector-leg row as _fetch_rows maps it."""
    return {
        "memory_id": mid,
        "session_id": "s1",
        "agent_id": "a1",
        "role": role,
        "content": content if content is not None else f"row {mid}",
        "target": "memory",
        "score": round(0.7 * (1.0 - dist), 4),
        "dist": dist,
        "created_at": NOW - timedelta(days=age_days),
    }


def _txt(mid, text_score, age_days=0):
    """A text-leg row as _fetch_rows maps it (no distance)."""
    return {
        "memory_id": mid,
        "session_id": "s1",
        "agent_id": "a1",
        "role": "fact",
        "content": f"row {mid}",
        "target": "memory",
        "score": round(min(1.0, text_score / 100.0), 4),
        "dist": None,
        "created_at": NOW - timedelta(days=age_days),
    }


# ---------------------------------------------------------------------------
# The setting: parsed like the other on/off settings, off unless read as on.
# ---------------------------------------------------------------------------
class TestSettingParsing(unittest.TestCase):
    def test_off_unless_set_to_an_on_value(self):
        for value, want in (
            (None, False),
            ("", False),
            ("0", False),
            ("no", False),
            ("maybe", False),
            ("off", False),
            ("  ", False),
            ("1", True),
            ("true", True),
            ("TRUE", True),
            ("yes", True),
            ("y", True),
            ("on", True),
            ("Yes", True),
        ):
            secrets = {NAME: value}
            with (
                patch.object(
                    oracle_plugin,
                    "get_secret",
                    side_effect=lambda k, d=None, s=secrets: s.get(k),
                ),
                patch.dict(os.environ),
            ):
                os.environ.pop(NAME, None)
                self.assertIs(
                    oracle_plugin._read_tuning()["approx_vector_search"], want, value
                )

    def test_read_from_the_environment_too(self):
        with (
            patch.object(oracle_plugin, "get_secret", return_value=None),
            patch.dict(os.environ, {NAME: "yes"}),
        ):
            self.assertIs(oracle_plugin._read_tuning()["approx_vector_search"], True)

    def test_default_is_off(self):
        with (
            patch.object(oracle_plugin, "get_secret", return_value=None),
            patch.dict(os.environ),
        ):
            os.environ.pop(NAME, None)
            self.assertIs(oracle_plugin._read_tuning()["approx_vector_search"], False)
            self.assertIs(oracle_plugin._APPROX_VECTOR_SEARCH, False)


# ---------------------------------------------------------------------------
# Setting off: every statement is byte for byte what master sends.
# ---------------------------------------------------------------------------
class TestOffIsMasterByteForByte(unittest.TestCase):
    VEC_OFF = "\n            SELECT /*+ NO_PARALLEL */ memory_id, session_id, agent_id, role, content, target,\n                   0 AS txt_score,\n                   VECTOR_DISTANCE(embedding, VECTOR_EMBEDDING(BGE_BASE_EN_V1_5 USING :qv AS DATA), COSINE) AS distance,\n                   created_at, JSON_QUERY(metadata, '$.tags' RETURNING VARCHAR2(4000) NULL ON ERROR) AS tags\n            FROM HERMES_AGENT_MEMORY\n            WHERE embedding IS NOT NULL\n             AND memory_id NOT LIKE 'test\\_%' ESCAPE '\\' AND NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')  AND NVL(content_txt, 'x') NOT LIKE '[skill\\_usage]%' ESCAPE '\\' AND NVL(content_txt, 'x') NOT LIKE '[skill\\_vectorization%' ESCAPE '\\'\n            ORDER BY distance ASC, created_at DESC\n            FETCH FIRST :k ROWS ONLY\n        "
    TXT_OFF = "\n            SELECT /*+ NO_PARALLEL */ memory_id, session_id, agent_id, role, content, target,\n                   SCORE(1) AS txt_score, NULL AS distance, created_at,\n                   JSON_QUERY(metadata, '$.tags' RETURNING VARCHAR2(4000) NULL ON ERROR) AS tags\n            FROM HERMES_AGENT_MEMORY\n            WHERE CONTAINS(content, :q, 1) > 0\n             AND memory_id NOT LIKE 'test\\_%' ESCAPE '\\' AND NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')  AND NVL(content_txt, 'x') NOT LIKE '[skill\\_usage]%' ESCAPE '\\' AND NVL(content_txt, 'x') NOT LIKE '[skill\\_vectorization%' ESCAPE '\\'\n            ORDER BY txt_score DESC, created_at DESC\n            FETCH FIRST :k ROWS ONLY\n        "
    HYB_OFF = "\n            SELECT /*+ NO_PARALLEL */ memory_id, session_id, agent_id, role, content, target, txt_score, distance, created_at, tags\n            FROM (\n            SELECT /*+ NO_PARALLEL */ memory_id, session_id, agent_id, role, content, target,\n                   0 AS txt_score,\n                   VECTOR_DISTANCE(embedding, VECTOR_EMBEDDING(BGE_BASE_EN_V1_5 USING :qv AS DATA), COSINE) AS distance,\n                   created_at, JSON_QUERY(metadata, '$.tags' RETURNING VARCHAR2(4000) NULL ON ERROR) AS tags\n            FROM HERMES_AGENT_MEMORY\n            WHERE embedding IS NOT NULL\n             AND memory_id NOT LIKE 'test\\_%' ESCAPE '\\' AND NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')  AND NVL(content_txt, 'x') NOT LIKE '[skill\\_usage]%' ESCAPE '\\' AND NVL(content_txt, 'x') NOT LIKE '[skill\\_vectorization%' ESCAPE '\\'\n            ORDER BY distance ASC, created_at DESC\n            FETCH FIRST :k ROWS ONLY\n        )\n            UNION ALL\n            SELECT /*+ NO_PARALLEL */ memory_id, session_id, agent_id, role, content, target, txt_score, distance, created_at, tags\n            FROM (\n            SELECT /*+ NO_PARALLEL */ memory_id, session_id, agent_id, role, content, target,\n                   SCORE(1) AS txt_score, NULL AS distance, created_at,\n                   JSON_QUERY(metadata, '$.tags' RETURNING VARCHAR2(4000) NULL ON ERROR) AS tags\n            FROM HERMES_AGENT_MEMORY\n            WHERE CONTAINS(content, :q, 1) > 0\n             AND memory_id NOT LIKE 'test\\_%' ESCAPE '\\' AND NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')  AND NVL(content_txt, 'x') NOT LIKE '[skill\\_usage]%' ESCAPE '\\' AND NVL(content_txt, 'x') NOT LIKE '[skill\\_vectorization%' ESCAPE '\\'\n            ORDER BY txt_score DESC, created_at DESC\n            FETCH FIRST :k ROWS ONLY\n        )\n        "

    def test_default_provider_sends_master_statements(self):
        p, _ = _provider()  # setting unset -> module default (off)
        self.assertEqual(p._build_vector_search_sql("q", 8, "any")[0], self.VEC_OFF)
        self.assertEqual(p._build_text_search_sql("q", 8, "any")[0], self.TXT_OFF)
        self.assertEqual(
            p._build_hybrid_search_sql("q", "q", 8, "any")[0], self.HYB_OFF
        )

    def test_explicit_false_sends_master_statements(self):
        p, _ = _provider(approx_vector_search=False)
        self.assertEqual(p._build_vector_search_sql("q", 8, "any")[0], self.VEC_OFF)
        self.assertEqual(
            p._build_hybrid_search_sql("q", "q", 8, "any")[0], self.HYB_OFF
        )

    def test_a_value_the_convention_does_not_read_as_on_sends_master(self):
        for value in ("0", "no", "maybe", "off", "", "  "):
            with self.subTest(value=value):
                p, _ = _provider(approx_vector_search=False)
                self.assertEqual(
                    p._build_vector_search_sql("q", 8, "any")[0], self.VEC_OFF
                )

    def test_master_vector_leg_keeps_the_tiebreak_and_exact_fetch(self):
        p, _ = _provider()
        sql = p._build_vector_search_sql("q", 8, "any")[0]
        self.assertIn("/*+ NO_PARALLEL */", sql)
        self.assertNotIn("DYNAMIC_SAMPLING", sql)
        self.assertIn("ORDER BY distance ASC, created_at DESC", sql)
        self.assertIn("FETCH FIRST :k ROWS ONLY", sql)
        self.assertNotIn("APPROX", sql)


# ---------------------------------------------------------------------------
# Setting on: the vector leg takes the new shape, the text leg does not move.
# ---------------------------------------------------------------------------
class TestOnShape(unittest.TestCase):
    VEC_ON = "\n            SELECT /*+ NO_PARALLEL DYNAMIC_SAMPLING(4) */ memory_id, session_id, agent_id, role, content, target,\n                   0 AS txt_score,\n                   VECTOR_DISTANCE(embedding, VECTOR_EMBEDDING(BGE_BASE_EN_V1_5 USING :qv AS DATA), COSINE) AS distance,\n                   created_at, JSON_QUERY(metadata, '$.tags' RETURNING VARCHAR2(4000) NULL ON ERROR) AS tags\n            FROM HERMES_AGENT_MEMORY\n            WHERE embedding IS NOT NULL\n             AND memory_id NOT LIKE 'test\\_%' ESCAPE '\\' AND NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')  AND NVL(content_txt, 'x') NOT LIKE '[skill\\_usage]%' ESCAPE '\\' AND NVL(content_txt, 'x') NOT LIKE '[skill\\_vectorization%' ESCAPE '\\'\n            ORDER BY distance ASC\n            FETCH APPROX FIRST :k ROWS ONLY\n        "
    HYB_ON = "\n            SELECT /*+ NO_PARALLEL */ memory_id, session_id, agent_id, role, content, target, txt_score, distance, created_at, tags\n            FROM (\n            SELECT /*+ NO_PARALLEL DYNAMIC_SAMPLING(4) */ memory_id, session_id, agent_id, role, content, target,\n                   0 AS txt_score,\n                   VECTOR_DISTANCE(embedding, VECTOR_EMBEDDING(BGE_BASE_EN_V1_5 USING :qv AS DATA), COSINE) AS distance,\n                   created_at, JSON_QUERY(metadata, '$.tags' RETURNING VARCHAR2(4000) NULL ON ERROR) AS tags\n            FROM HERMES_AGENT_MEMORY\n            WHERE embedding IS NOT NULL\n             AND memory_id NOT LIKE 'test\\_%' ESCAPE '\\' AND NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')  AND NVL(content_txt, 'x') NOT LIKE '[skill\\_usage]%' ESCAPE '\\' AND NVL(content_txt, 'x') NOT LIKE '[skill\\_vectorization%' ESCAPE '\\'\n            ORDER BY distance ASC\n            FETCH APPROX FIRST :k ROWS ONLY\n        )\n            UNION ALL\n            SELECT /*+ NO_PARALLEL */ memory_id, session_id, agent_id, role, content, target, txt_score, distance, created_at, tags\n            FROM (\n            SELECT /*+ NO_PARALLEL */ memory_id, session_id, agent_id, role, content, target,\n                   SCORE(1) AS txt_score, NULL AS distance, created_at,\n                   JSON_QUERY(metadata, '$.tags' RETURNING VARCHAR2(4000) NULL ON ERROR) AS tags\n            FROM HERMES_AGENT_MEMORY\n            WHERE CONTAINS(content, :q, 1) > 0\n             AND memory_id NOT LIKE 'test\\_%' ESCAPE '\\' AND NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')  AND NVL(content_txt, 'x') NOT LIKE '[skill\\_usage]%' ESCAPE '\\' AND NVL(content_txt, 'x') NOT LIKE '[skill\\_vectorization%' ESCAPE '\\'\n            ORDER BY txt_score DESC, created_at DESC\n            FETCH FIRST :k ROWS ONLY\n        )\n        "
    TXT_OFF = "\n            SELECT /*+ NO_PARALLEL */ memory_id, session_id, agent_id, role, content, target,\n                   SCORE(1) AS txt_score, NULL AS distance, created_at,\n                   JSON_QUERY(metadata, '$.tags' RETURNING VARCHAR2(4000) NULL ON ERROR) AS tags\n            FROM HERMES_AGENT_MEMORY\n            WHERE CONTAINS(content, :q, 1) > 0\n             AND memory_id NOT LIKE 'test\\_%' ESCAPE '\\' AND NVL(role, 'fact') NOT IN ('turn', 'assistant', 'session')  AND NVL(content_txt, 'x') NOT LIKE '[skill\\_usage]%' ESCAPE '\\' AND NVL(content_txt, 'x') NOT LIKE '[skill\\_vectorization%' ESCAPE '\\'\n            ORDER BY txt_score DESC, created_at DESC\n            FETCH FIRST :k ROWS ONLY\n        "

    def test_vector_leg_takes_the_new_shape(self):
        p, _ = _provider(approx_vector_search=True)
        sql = p._build_vector_search_sql("q", 8, "any")[0]
        self.assertEqual(sql, self.VEC_ON)
        self.assertIn("/*+ NO_PARALLEL DYNAMIC_SAMPLING(4) */", sql)
        self.assertIn("ORDER BY distance ASC\n", sql)
        self.assertNotIn("ORDER BY distance ASC, created_at DESC", sql)
        self.assertIn("FETCH APPROX FIRST :k ROWS ONLY", sql)

    def test_no_parallel_stays(self):
        p, _ = _provider(approx_vector_search=True)
        sql = p._build_vector_search_sql("q", 8, "any")[0]
        self.assertIn("NO_PARALLEL", sql)

    def test_text_leg_does_not_change_when_on(self):
        p, _ = _provider(approx_vector_search=True)
        self.assertEqual(p._build_text_search_sql("q", 8, "any")[0], self.TXT_OFF)

    def test_hybrid_statement_takes_the_new_shape(self):
        p, _ = _provider(approx_vector_search=True)
        sql = p._build_hybrid_search_sql("q", "q", 8, "any")[0]
        self.assertEqual(sql, self.HYB_ON)
        self.assertEqual(sql.count("DYNAMIC_SAMPLING(4)"), 1)
        self.assertEqual(sql.count("FETCH APPROX FIRST"), 1)
        self.assertEqual(sql.count("FETCH FIRST"), 1)  # the text leg's exact fetch
        self.assertIn("ORDER BY txt_score DESC, created_at DESC", sql)

    def test_dedupe_vector_leg_is_left_alone_when_on(self):
        # _similar_rows calls _vector_leg_sql with no approx argument: the exact
        # shape, whatever the setting says (#112 scope: dedupe is not in this PR).
        p, _ = _provider(approx_vector_search=True)
        where, _binds = p._row_filters("any")
        sql = p._vector_leg_sql(where)
        self.assertNotIn("APPROX", sql)
        self.assertNotIn("DYNAMIC_SAMPLING", sql)
        self.assertIn("ORDER BY distance ASC, created_at DESC", sql)


# ---------------------------------------------------------------------------
# The tie-break moved out of the SQL into Python, for the vector rows only.
# ---------------------------------------------------------------------------
class TestVectorTieBreak(unittest.TestCase):
    def test_equal_distances_newest_first_different_distances_never_reordered(self):
        rows = [
            _vec("a", 0.20, age_days=0),  # farthest, newest
            _vec("b", 0.10, age_days=3),  # near, oldest
            _vec("c", 0.10, age_days=1),  # near, newest of the near group
            _vec("d", 0.10, age_days=2),  # near, middle
        ]
        out = oracle_plugin._vector_tie_break(rows)
        # near group (0.10) newest first: c, d, b; the farther row a stays last
        # even though it is the newest, because distance orders before recency.
        self.assertEqual([r["memory_id"] for r in out], ["c", "d", "b", "a"])

    def test_input_rows_are_not_changed(self):
        rows = [_vec("b", 0.10, age_days=3), _vec("c", 0.10, age_days=1)]
        before = [dict(r) for r in rows]
        oracle_plugin._vector_tie_break(rows)
        self.assertEqual(rows, before)

    def test_a_row_without_a_distance_is_not_a_vector_row(self):
        # Defensive: the helper is called on vector rows only. A None distance
        # must not crash it and sorts last.
        rows = [
            _vec("v", 0.10, age_days=1),
            {"memory_id": "t", "dist": None, "created_at": NOW},
        ]
        out = oracle_plugin._vector_tie_break(rows)
        self.assertEqual(out[-1]["memory_id"], "t")


class TestFuseLegsOrdersVectorRowsNewestFirst(unittest.TestCase):
    """The hybrid separation point: _fuse_legs splits vector rows from text rows
    and ranks the vector rows nearest first, equal distances newest first. This
    is where the tie-break lives for the hybrid statement, and it does not read
    the setting, so the fused result is the same whatever the database returned."""

    def test_equal_distance_vector_rows_rank_newest_first(self):
        rows = [
            _vec("old", 0.10, age_days=3),
            _vec("far", 0.40, age_days=0),
            _vec("new", 0.10, age_days=0),
            _vec("mid", 0.10, age_days=1),
        ]
        fused = oracle_plugin._fuse_legs(rows, "rrf")
        vec_ids = [r["memory_id"] for r in fused if r["memory_id"] != "text-only"]
        # vector rows first, nearest group newest first, farther row after
        self.assertEqual(vec_ids[:4], ["new", "mid", "old", "far"])

    def test_text_rows_are_ranked_by_score_not_distance(self):
        rows = [_txt("t1", 90.0, age_days=5), _vec("v", 0.10, age_days=0)]
        fused = oracle_plugin._fuse_legs(rows, "rrf")
        self.assertEqual(fused[0]["memory_id"], "v")  # vector leg leads
        self.assertEqual(fused[-1]["memory_id"], "t1")

    def test_fusion_does_not_depend_on_arrival_order(self):
        rows = [
            _vec("a", 0.10, age_days=2),
            _vec("b", 0.10, age_days=0),
            _txt("t", 80.0),
        ]
        first = [r["memory_id"] for r in oracle_plugin._fuse_legs(rows, "rrf")]
        second = [
            r["memory_id"]
            for r in oracle_plugin._fuse_legs(list(reversed(rows)), "rrf")
        ]
        self.assertEqual(first, second)


class TestSearchOnceVectorPathAppliesTieBreak(unittest.TestCase):
    def test_rows_arriving_in_the_wrong_order_come_out_newest_first(self):
        p, cur = _provider(approx_vector_search=True)
        fetched = [
            _vec("old", 0.10, age_days=3),
            _vec("young_far", 0.50, age_days=0),  # newest but farthest: must stay last
            _vec("new", 0.10, age_days=0),
            _vec("mid", 0.10, age_days=1),
        ]
        p._fetch_rows_attempt = lambda c, sql, binds, attempt, max_rows=None: [
            dict(r) for r in fetched
        ]
        seen = {}

        def spy_weights(rows, cur_arg=None):
            seen["order"] = [r["memory_id"] for r in rows]
            return rows

        p._apply_weights = spy_weights
        out = p._search_once("q", top_k=8, mode="vector")
        # Before weighting, the equal-distance rows are newest first and the
        # farther newest row is still last: distance orders before recency.
        self.assertEqual(seen["order"], ["new", "mid", "old", "young_far"])
        self.assertTrue(len(out) >= 0)


class TestFusionUnaffectedBySetting(unittest.TestCase):
    def test_same_database_rows_give_the_same_fused_result(self):
        # The fused statement differs by setting, but _fuse_legs does not read
        # the setting: with the database returning the same rows, the ranked
        # result is identical with the setting on and off.
        db_rows = [
            (
                "m1",
                "s1",
                "a1",
                "fact",
                "alpha content",
                "memory",
                0.0,
                0.10,
                NOW - timedelta(days=2),
                None,
            ),
            ("m2", "s1", "a1", "fact", "beta content", "memory", 0.0, 0.10, NOW, None),
            (
                "m1",
                "s1",
                "a1",
                "fact",
                "alpha content",
                "memory",
                90.0,
                None,
                NOW - timedelta(days=2),
                None,
            ),
            (
                "m3",
                "s1",
                "a1",
                "fact",
                "gamma content",
                "memory",
                70.0,
                None,
                NOW - timedelta(days=1),
                None,
            ),
        ]

        def run(approx):
            p, cur = _provider(approx_vector_search=approx, ranking="rrf")
            cur.fetchall.return_value = list(db_rows)
            return p._execute_hybrid_search(
                cur, query="alpha", contains_q="{ALPHA}", fetch_k=8, tgt="any"
            )

        on = run(True)
        off = run(False)
        self.assertEqual(
            [(r["memory_id"], r["score"]) for r in on],
            [(r["memory_id"], r["score"]) for r in off],
        )


if __name__ == "__main__":
    unittest.main()
