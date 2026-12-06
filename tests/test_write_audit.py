"""#42: the oracle-write-audit skill script detects write gaps in a synthetic
state.db. No database: everything runs against temp SQLite fixtures."""
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "skills" / "oracle-write-audit" / "scripts" / "audit_write_gaps.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("audit_write_gaps", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_state_db(path):
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, model TEXT, source TEXT, transport_profile TEXT,
            started_at REAL, last_activity_at REAL, message_count INTEGER,
            profile_name TEXT, end_reason TEXT, title TEXT, archived INTEGER,
            pinned INTEGER, ended_at REAL
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, tool_name TEXT,
            tool_calls TEXT, content TEXT, timestamp REAL, display_order INTEGER,
            active INTEGER
        );
    """)
    conn.execute(
        "INSERT INTO sessions (id, source, started_at, message_count)"
        " VALUES ('sess-1', 'tui', 1795000000, 4)"
    )
    conn.commit()
    return conn


def _add_message(conn, *, mid, session="sess-1", role="assistant", tool_name=None,
                 tool_calls=None, content="", ts=1795000000.0, active=1):
    conn.execute(
        "INSERT INTO messages (id, session_id, role, tool_name, tool_calls,"
        " content, timestamp, display_order, active) VALUES (?,?,?,?,?,?,?,?,?)",
        (mid, session, role, tool_name, tool_calls, content, ts, mid, active),
    )
    conn.commit()


def _oracle_add_call(call_id, **args):
    return json.dumps([{
        "id": call_id,
        "function": {"name": "oracle_add", "arguments": json.dumps(args)},
    }])


class TestWriteAudit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_module()

    def _run(self, build, *extra_args):
        """build(conn) populates the fixture; returns the parsed JSON report."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "state.db"
            conn = _make_state_db(str(db))
            try:
                build(conn)
            finally:
                conn.close()
            out = Path(td) / "report.json"
            rc = self.mod.main(
                ["--db", str(db), "--format", "json", "--output", str(out), *extra_args]
            )
            self.assertEqual(rc, 0)
            return json.loads(out.read_text(encoding="utf-8"))

    def test_failed_add_with_dpy_error_is_a_critical_gap(self):
        def build(conn):
            _add_message(conn, mid=1,
                         tool_calls=_oracle_add_call(
                             "tc1", memory_id="fact_alpha", content="the fact body",
                             tags=["global"]),
                         ts=100.0)
            _add_message(conn, mid=2, role="tool", tool_name="oracle_add",
                         content="Error: DPY-4005: pool timeout while acquiring a connection",
                         ts=101.0)

        report = self._run(build)
        critical = [g for g in report["gaps"] if g["level"] == "CRITICAL"]
        self.assertEqual(len(critical), 1)
        self.assertEqual(critical[0]["memory_id"], "fact_alpha")
        self.assertIn("dpy-driver-error", critical[0]["failure_evidence"])
        self.assertEqual(len(report["recovery_plan"]), 1)
        plan = report["recovery_plan"][0]
        self.assertEqual(plan["action"], "oracle_add")
        self.assertEqual(plan["memory_id"], "fact_alpha")
        self.assertEqual(plan["content"], "the fact body")
        self.assertEqual(plan["tags"], ["global"])

    def test_clean_session_reports_no_gaps(self):
        def build(conn):
            _add_message(conn, mid=1,
                         tool_calls=_oracle_add_call("tc1", memory_id="fact_ok",
                                                     content="stored fine"),
                         ts=100.0)
            _add_message(conn, mid=2, role="tool", tool_name="oracle_add",
                         content="stored: fact_ok", ts=101.0)

        report = self._run(build)
        self.assertEqual(report["gaps"], [])
        # Offline: presence unconfirmed, so the id goes to the verify list.
        self.assertEqual(report["verify_memory_ids"], ["fact_ok"])

    def test_prose_mention_without_tool_call_is_reported(self):
        def build(conn):
            _add_message(conn, mid=1,
                         content='I will run oracle_add(memory_id="fact_beta",'
                                 ' tags=["global"], content="x") now.',
                         ts=100.0)

        report = self._run(build)
        mentions = [g for g in report["gaps"] if g["source"] == "prose_mention"]
        self.assertEqual(len(mentions), 1)
        self.assertEqual(mentions[0]["memory_id"], "fact_beta")
        self.assertEqual(mentions[0]["level"], "MEDIUM")

    def test_orphan_error_mention_is_low(self):
        def build(conn):
            _add_message(conn, mid=1, role="user",
                         content="last night we hit ORA-04036 during a big sort",
                         ts=100.0)

        report = self._run(build)
        lows = [g for g in report["gaps"] if g["level"] == "LOW"]
        self.assertEqual(len(lows), 1)
        self.assertIsNone(lows[0]["memory_id"])
        self.assertIn("ora-error", lows[0]["failure_evidence"])

    def test_plugin_drop_warning_is_detected(self):
        def build(conn):
            _add_message(conn, mid=1,
                         content="operator note: oracle background insert dropped:"
                                 " provider not initialized; kind=turn memory_id=m-9",
                         ts=100.0)

        report = self._run(build)
        labels = {lbl for g in report["gaps"] for lbl in g["failure_evidence"]}
        self.assertIn("background-insert-dropped", labels)
        self.assertIn("provider-state-error", labels)

    def test_live_check_degrades_to_offline_without_credentials(self):
        # The test environment carries no Oracle credentials: --check-live
        # must warn and still produce a full offline report, never crash.
        def build(conn):
            _add_message(conn, mid=1,
                         tool_calls=_oracle_add_call("tc1", memory_id="fact_gamma",
                                                     content="c"),
                         ts=100.0)

        report = self._run(build, "--check-live")
        self.assertTrue(report["offline_mode"])
        self.assertIsNotNone(report["live_check_error"])
        self.assertEqual(report["verify_memory_ids"], ["fact_gamma"])


if __name__ == "__main__":
    unittest.main()