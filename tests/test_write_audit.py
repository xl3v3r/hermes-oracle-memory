"""#42, #65: the oracle-write-audit skill script detects write gaps in a
synthetic state.db and reads the plugin's loss WARNINGs from log lines built
here. No database: everything runs against temp SQLite fixtures and temp
files, and the live check is a function of this file."""

import ast
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "skills" / "oracle-write-audit" / "scripts" / "audit_write_gaps.py"
PLUGIN_SOURCE = REPO / "__init__.py"

if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tests.conftest import assert_no_secrets  # noqa: E402


def _load_module():
    spec = importlib.util.spec_from_file_location("audit_write_gaps", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _make_state_db(path, *, with_ids=False, sessions=None, archive=False):
    """with_ids adds messages.tool_call_id, as the Hermes schema has it; the
    table without it stands for session data that carries no tool call id.
    archive adds the columns of a current Hermes store: the archive flag
    (compacted), the tool call id and the identity columns (message_uid,
    tool_call_uids, tool_call_uid); the table without them stands for the
    store of an older Hermes.
    sessions: rows of (id, source, profile_name, session_key, user_id,
    parent_session_id) that replace the default 'sess-1'."""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, model TEXT, source TEXT, transport_profile TEXT,
            started_at REAL, last_activity_at REAL, message_count INTEGER,
            profile_name TEXT, end_reason TEXT, title TEXT, archived INTEGER,
            pinned INTEGER, ended_at REAL, user_id TEXT, session_key TEXT,
            parent_session_id TEXT
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, tool_name TEXT,
            tool_calls TEXT, content TEXT, timestamp REAL, display_order INTEGER,
            active INTEGER
        );
    """)
    if with_ids or archive:
        conn.execute("ALTER TABLE messages ADD COLUMN tool_call_id TEXT")
    if archive:
        conn.executescript("""
            ALTER TABLE messages ADD COLUMN compacted INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE messages ADD COLUMN message_uid TEXT;
            ALTER TABLE messages ADD COLUMN tool_call_uids TEXT;
            ALTER TABLE messages ADD COLUMN tool_call_uid TEXT;
        """)
    if sessions is None:
        conn.execute(
            "INSERT INTO sessions (id, source, started_at, message_count)"
            " VALUES ('sess-1', 'tui', 1795000000, 4)"
        )
    else:
        for row in sessions:
            sid, source, profile, session_key, user_id, parent = (
                tuple(row) + (None,) * 6
            )[:6]
            conn.execute(
                "INSERT INTO sessions (id, source, profile_name, session_key, user_id,"
                " parent_session_id, started_at) VALUES (?,?,?,?,?,?,1795000000)",
                (sid, source, profile, session_key, user_id, parent),
            )
    conn.commit()
    return conn


def _add_message(
    conn,
    *,
    mid,
    session="sess-1",
    role="assistant",
    tool_name=None,
    tool_calls=None,
    content="",
    ts=1795000000.0,
    active=1,
    tool_call_id=None,
    compacted=None,
    message_uid=None,
    tool_call_uids=None,
    tool_call_uid=None,
):
    """compacted, message_uid, tool_call_uids (a dict) and tool_call_uid need
    a fixture made with archive=True."""
    conn.execute(
        "INSERT INTO messages (id, session_id, role, tool_name, tool_calls,"
        " content, timestamp, display_order, active) VALUES (?,?,?,?,?,?,?,?,?)",
        (mid, session, role, tool_name, tool_calls, content, ts, mid, active),
    )
    if isinstance(tool_call_uids, dict):
        tool_call_uids = json.dumps(tool_call_uids, sort_keys=True)
    for column, value in (
        ("tool_call_id", tool_call_id),
        ("compacted", compacted),
        ("message_uid", message_uid),
        ("tool_call_uids", tool_call_uids),
        ("tool_call_uid", tool_call_uid),
    ):
        if value is not None:
            conn.execute(f"UPDATE messages SET {column} = ? WHERE id = ?", (value, mid))
    conn.commit()


def _tool_call(name, call_id, **args):
    return {"id": call_id, "function": {"name": name, "arguments": json.dumps(args)}}


def _oracle_add_call(call_id, **args):
    return json.dumps([_tool_call("oracle_add", call_id, **args)])


def _call(name, call_id, **args):
    return json.dumps([_tool_call(name, call_id, **args)])


def _stored(memory_id):
    """The plugin's reply to an oracle_add that stored a row."""
    return json.dumps(
        {"result": "Fact stored.", "memory_id": memory_id, "upserted": False}
    )


def _error(text):
    """The shape of every tool error of the plugin (tools.registry.tool_error)."""
    return json.dumps({"error": text})


DPY_4005 = "DPY-4005: timed out waiting for the connection pool to return a connection"


class _AuditCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = _load_module()

    def _run_raw(
        self,
        build,
        *extra_args,
        fmt="json",
        with_ids=False,
        sessions=None,
        live=None,
        archive=False,
    ):
        """build(conn, tmp_dir) populates the fixture. Returns (report text,
        stderr text, ids the live check was asked for). live: the set of ids
        the database holds; None leaves the live check out."""
        asked = []
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "state.db"
            conn = _make_state_db(
                str(db), with_ids=with_ids, sessions=sessions, archive=archive
            )
            try:
                build(conn, Path(td))
            finally:
                conn.close()
            out = Path(td) / "report.out"
            argv = [
                "--db",
                str(db),
                "--format",
                fmt,
                "--output",
                str(out),
                *[a.replace("@TD@", td) for a in extra_args],
            ]
            err = io.StringIO()
            with contextlib.ExitStack() as stack:
                stack.enter_context(contextlib.redirect_stderr(err))
                if live is not None:

                    def fake_live_check(ids, args):
                        asked.extend(ids)
                        return {i: (i in live) for i in ids}, None

                    stack.enter_context(
                        patch.object(self.mod, "live_check", fake_live_check)
                    )
                    argv.append("--check-live")
                rc = self.mod.main(argv)
            self.assertEqual(rc, 0)
            return out.read_text(encoding="utf-8"), err.getvalue(), asked

    def _run(self, build, *extra_args, **kw):
        """build(conn) populates the fixture; returns the parsed JSON report."""
        text, _, _ = self._run_raw(lambda conn, td: build(conn), *extra_args, **kw)
        return json.loads(text)

    def _text(self, build, *extra_args, **kw):
        text, _, _ = self._run_raw(
            lambda conn, td: build(conn), *extra_args, fmt="text", **kw
        )
        return text


class TestWriteAudit(_AuditCase):
    def test_failed_add_with_dpy_error_is_a_critical_gap(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1",
                    memory_id="fact_alpha",
                    content="the fact body",
                    tags=["global"],
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content="Error: DPY-4005: pool timeout while acquiring a connection",
                ts=101.0,
            )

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
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_ok", content="stored fine"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content="stored: fact_ok",
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual(report["gaps"], [])
        # Offline: presence unconfirmed, so the id goes to the verify list.
        self.assertEqual(report["verify_memory_ids"], ["fact_ok"])

    def test_prose_mention_without_tool_call_is_reported(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                content='I will run oracle_add(memory_id="fact_beta",'
                ' tags=["global"], content="x") now.',
                ts=100.0,
            )

        report = self._run(build)
        mentions = [g for g in report["gaps"] if g["source"] == "prose_mention"]
        self.assertEqual(len(mentions), 1)
        self.assertEqual(mentions[0]["memory_id"], "fact_beta")
        self.assertEqual(mentions[0]["level"], "MEDIUM")

    def test_orphan_error_mention_is_low(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                role="user",
                content="last night we hit ORA-04036 during a big sort",
                ts=100.0,
            )

        report = self._run(build)
        lows = [g for g in report["gaps"] if g["level"] == "LOW"]
        self.assertEqual(len(lows), 1)
        self.assertIsNone(lows[0]["memory_id"])
        self.assertIn("ora-error", lows[0]["failure_evidence"])

    def test_plugin_drop_warning_is_detected(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                content="operator note: oracle background insert dropped:"
                " provider not initialized; kind=turn memory_id=m-9",
                ts=100.0,
            )

        report = self._run(build)
        labels = {lbl for g in report["gaps"] for lbl in g["failure_evidence"]}
        self.assertIn("background-insert-dropped", labels)
        self.assertIn("provider-state-error", labels)

    def test_live_check_degrades_to_offline_without_credentials(self):
        # The test environment carries no Oracle credentials: --check-live
        # must warn and still produce a full offline report, never crash.
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call("tc1", memory_id="fact_gamma", content="c"),
                ts=100.0,
            )

        report = self._run(build, "--check-live")
        self.assertTrue(report["offline_mode"])
        self.assertIsNotNone(report["live_check_error"])
        self.assertEqual(report["verify_memory_ids"], ["fact_gamma"])


class TestOwnToolResult(_AuditCase):
    """#65 points 3 and 5: a call is judged by its own tool result."""

    def test_stored_row_is_not_a_gap_when_a_later_message_names_an_error_code(self):
        # The issue's example: stored at t=100/101, an unrelated question at t=7300.
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_ok_1", content="the fact"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content='{"status": "stored"}',
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                role="user",
                content="what does ORA-04036 mean in general?",
                ts=7300.0,
            )

        report = self._run(build)
        self.assertEqual(
            [g for g in report["gaps"] if g["memory_id"] == "fact_ok_1"], []
        )
        self.assertEqual(report["recovery_plan"], [])
        self.assertEqual(report["verify_memory_ids"], ["fact_ok_1"])
        self.assertNotIn("CRITICAL", report["summary"])

    def test_error_next_to_a_stored_row_in_the_same_minute_is_not_its_evidence(self):
        # No time window makes a neighbour's error this call's: only its own result counts.
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=json.dumps(
                    [
                        _tool_call(
                            "oracle_add", "tc1", memory_id="fact_kept_1", content="kept"
                        ),
                        _tool_call("terminal", "tc2", command="tail the log"),
                    ]
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_kept_1"),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                role="tool",
                tool_name="terminal",
                content="ORA-04036: PGA memory used by the instance exceeds the limit",
                ts=102.0,
            )

        report = self._run(build)
        self.assertEqual(
            [g for g in report["gaps"] if g["memory_id"] == "fact_kept_1"], []
        )
        self.assertEqual(report["recovery_plan"], [])

    def test_result_is_matched_by_tool_call_id_whatever_the_order(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=json.dumps(
                    [
                        _tool_call(
                            "oracle_add",
                            "call_a",
                            memory_id="fact_first_1",
                            content="one",
                        ),
                        _tool_call(
                            "oracle_add",
                            "call_b",
                            memory_id="fact_second_2",
                            content="two",
                        ),
                    ]
                ),
                ts=100.0,
            )
            # The results arrive in the other order; the ids say whose they are.
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                tool_call_id="call_b",
                content=_error(DPY_4005),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                role="tool",
                tool_name="oracle_add",
                tool_call_id="call_a",
                content=_stored("fact_first_1"),
                ts=102.0,
            )

        report = self._run(build, with_ids=True)
        self.assertEqual([g["memory_id"] for g in report["gaps"]], ["fact_second_2"])
        self.assertEqual(report["gaps"][0]["level"], "CRITICAL")
        self.assertEqual(report["verify_memory_ids"], ["fact_first_1"])

    def test_result_is_matched_by_order_when_the_session_data_has_no_call_id(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=json.dumps(
                    [
                        _tool_call(
                            "oracle_add",
                            "call_a",
                            memory_id="fact_first_1",
                            content="one",
                        ),
                        _tool_call(
                            "oracle_add",
                            "call_b",
                            memory_id="fact_second_2",
                            content="two",
                        ),
                    ]
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_first_1"),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=102.0,
            )

        report = self._run(build)
        self.assertEqual([g["memory_id"] for g in report["gaps"]], ["fact_second_2"])
        self.assertIn("dpy-driver-error", report["gaps"][0]["failure_evidence"])
        self.assertEqual(report["verify_memory_ids"], ["fact_first_1"])

    def test_result_without_a_call_id_goes_to_the_call_of_its_tool(self):
        # Two tools in one message, and the memory tool answered first.
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=json.dumps(
                    [
                        _tool_call("terminal", "call_a", command="ls"),
                        _tool_call(
                            "oracle_add",
                            "call_b",
                            memory_id="fact_second_2",
                            content="two",
                        ),
                    ]
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                role="tool",
                tool_name="terminal",
                content="file-a file-b",
                ts=102.0,
            )

        report = self._run(build)
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "fact_second_2")],
        )

    def test_error_reply_in_plain_text_without_a_code_is_a_gap(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_lost_1", content="body"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content="Error executing tool 'oracle_add': connection reset by peer",
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "fact_lost_1")],
        )
        self.assertEqual(report["gaps"][0]["failure_evidence"], ["tool-error"])

    def test_result_of_another_session_is_never_matched(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                session="sess-a",
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_in_a_1", content="a"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                session="sess-b",
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
            )

        report = self._run(build, sessions=[("sess-a", "tui"), ("sess-b", "tui")])
        self.assertEqual(
            [g for g in report["gaps"] if g["memory_id"] == "fact_in_a_1"], []
        )
        self.assertEqual(report["verify_memory_ids"], ["fact_in_a_1"])

    def test_plugin_error_reply_is_a_gap(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_lost_1", content="body"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error("Oracle memory not initialized: pool not initialized"),
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "fact_lost_1")],
        )
        self.assertIn("provider-state-error", report["gaps"][0]["failure_evidence"])
        self.assertEqual(
            report["write_calls"],
            {"total": 1, "stored": 0, "failed": 1, "refused": 0, "no_result": 0},
        )

    def test_retry_that_was_stored_is_not_a_gap(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_retry_1", content="body"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                tool_calls=_oracle_add_call(
                    "tc2", memory_id="fact_retry_1", content="body"
                ),
                ts=110.0,
            )
            _add_message(
                conn,
                mid=4,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_retry_1"),
                ts=111.0,
            )

        report = self._run(build)
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["verify_memory_ids"], ["fact_retry_1"])

    def test_failed_add_without_memory_id_is_reported(self):
        # The issue's example for point 5.
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", content="a fact with no id", tags=["global"]
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content="Error: DPY-4005: timed out waiting for the connection pool",
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual(len(report["gaps"]), 1)
        gap = report["gaps"][0]
        self.assertEqual(
            (gap["level"], gap["memory_id"], gap["op_type"]),
            ("CRITICAL", None, "oracle_add"),
        )
        self.assertIn("dpy-driver-error", gap["failure_evidence"])
        self.assertEqual(len(report["recovery_plan"]), 1)
        plan = report["recovery_plan"][0]
        self.assertEqual(plan["action"], "oracle_add")
        self.assertIsNone(plan["memory_id"])
        self.assertEqual(plan["content"], "a fact with no id")
        self.assertEqual(plan["tags"], ["global"])

    def test_stored_add_without_memory_id_stays_out_of_the_report(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call("tc1", content="a fact with no id"),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_0123456789abcdef"),
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["recovery_plan"], [])
        self.assertEqual(report["write_calls"]["stored"], 1)

    def test_failed_add_without_memory_id_that_was_retried_and_stored_is_not_a_gap(
        self,
    ):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call("tc1", content="same  fact"),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                tool_calls=_oracle_add_call("tc2", content="same fact"),
                ts=110.0,
            )
            _add_message(
                conn,
                mid=4,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_0123456789abcdef"),
                ts=111.0,
            )

        report = self._run(build)
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["recovery_plan"], [])

    def test_failed_batch_of_facts_is_planned_with_its_facts(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", facts=["fact one", "fact two"], tags=["global"]
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual(len(report["gaps"]), 1)
        self.assertEqual(report["recovery_plan"][0]["facts"], ["fact one", "fact two"])

    def test_write_loss_note_on_a_reply_is_reported_and_is_not_a_gap(self):
        # The provider's own note (#64) says background rows were lost; the
        # call that carries it was stored.
        import tests.conftest  # noqa: F401  (stubs agent.* / tools.*)
        import __init__ as oracle_plugin

        p = oracle_plugin.OracleMemoryProvider()
        p._drop_counts["background"] = 2
        p._write_failures = 1
        reply = p._with_write_loss(_stored("fact_noted_1"))
        self.assertIn("write_loss", json.loads(reply))

        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_noted_1", content="c"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=reply,
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual(report["gaps"], [])
        self.assertEqual(len(report["write_loss_notes"]), 1)
        note = report["write_loss_notes"][0]
        self.assertEqual(note["session_id"], "sess-1")
        self.assertEqual(note["write_drops"], {"background": 2, "lifecycle": 0})
        self.assertEqual(note["write_failures"], 1)


class TestIdLifecycle(_AuditCase):
    """#65 points 1 and 2: ids are classified before a gap is declared, and a
    delete is judged the right way round."""

    def _staging_then_final(self, conn, *, delete=True, final_result=None):
        _add_message(
            conn,
            mid=1,
            tool_calls=_oracle_add_call(
                "tc1",
                memory_id="wal_20261017_x",
                content="the  fact",
                tags=["pending", "wal"],
            ),
            ts=100.0,
        )
        _add_message(
            conn,
            mid=2,
            role="tool",
            tool_name="oracle_add",
            content=_stored("wal_20261017_x"),
            ts=101.0,
        )
        _add_message(
            conn,
            mid=3,
            tool_calls=_oracle_add_call(
                "tc2", memory_id="fact_final_x", content="the fact", tags=["global"]
            ),
            ts=110.0,
        )
        _add_message(
            conn,
            mid=4,
            role="tool",
            tool_name="oracle_add",
            content=final_result or _stored("fact_final_x"),
            ts=111.0,
        )
        if delete:
            _add_message(
                conn,
                mid=5,
                tool_calls=_call("oracle_delete", "tc3", memory_id="wal_20261017_x"),
                ts=120.0,
            )
            _add_message(
                conn,
                mid=6,
                role="tool",
                tool_name="oracle_delete",
                content=json.dumps(
                    {"result": "deleted", "memory_id": "wal_20261017_x"}
                ),
                ts=121.0,
            )

    def test_staging_row_promoted_and_deleted_is_not_a_gap(self):
        report = self._run(self._staging_then_final, live={"fact_final_x"})
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["recovery_plan"], [])
        self.assertIn("wal_20261017_x", report["accounted_for"]["deleted"])

    def test_staging_row_whose_final_exists_is_not_a_gap_without_a_recorded_delete(
        self,
    ):
        report = self._run(
            lambda conn: self._staging_then_final(conn, delete=False),
            live={"fact_final_x"},
        )
        self.assertEqual(report["gaps"], [])
        self.assertEqual(
            report["accounted_for"]["staging_promoted"],
            [{"memory_id": "wal_20261017_x", "final_memory_id": "fact_final_x"}],
        )

    def test_final_row_is_checked_instead_of_its_staging_row(self):
        # Promoted and deleted, but the final row is not in the database: that is the gap.
        report = self._run(self._staging_then_final, live=set())
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "fact_final_x")],
        )
        self.assertIn("MISSING", report["gaps"][0]["status"])
        self.assertEqual(
            [p["memory_id"] for p in report["recovery_plan"]], ["fact_final_x"]
        )

    def test_staging_row_without_final_or_delete_that_is_absent_is_reported_as_staging(
        self,
    ):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1",
                    memory_id="wal_20261017_y",
                    content="c",
                    tags=["pending", "wal"],
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_stored("wal_20261017_y"),
                ts=101.0,
            )

        report = self._run(build, live=set())
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("MEDIUM", "wal_20261017_y")],
        )
        self.assertIn("staging", report["gaps"][0]["status"].lower())

    def test_later_row_with_other_content_is_not_the_final_row_of_a_staging_row(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1",
                    memory_id="wal_20261017_y",
                    content="staged text",
                    tags=["pending", "wal"],
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_stored("wal_20261017_y"),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                tool_calls=_oracle_add_call(
                    "tc2", memory_id="fact_other_1", content="another fact"
                ),
                ts=110.0,
            )
            _add_message(
                conn,
                mid=4,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_other_1"),
                ts=111.0,
            )

        report = self._run(build, live={"fact_other_1"})
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("MEDIUM", "wal_20261017_y")],
        )
        self.assertEqual(report["accounted_for"]["staging_promoted"], [])

    def test_row_deleted_later_in_the_history_is_expected_absent(self):
        # The issue's example, through analyze(): add, later delete, absent.
        calls = [
            {
                "message_id": 1,
                "session_id": "s",
                "function_name": "oracle_add",
                "tool_call_id": "a",
                "memory_id": "wal_20261017_x",
                "tags": [],
                "content": "c",
                "timestamp": 100.0,
                "source": "tool_call",
            },
            {
                "message_id": 2,
                "session_id": "s",
                "function_name": "oracle_delete",
                "tool_call_id": "b",
                "memory_id": "wal_20261017_x",
                "tags": [],
                "content": "",
                "timestamp": 200.0,
                "source": "tool_call",
            },
        ]
        gaps, verify = self.mod.analyze(calls, [], [], {"wal_20261017_x": False}, False)
        self.assertEqual(gaps, [])
        self.assertEqual(verify, [])

    def test_row_added_again_after_its_delete_is_expected_present(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_again_1", content="v1"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_again_1"),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                tool_calls=_call("oracle_delete", "tc2", memory_id="fact_again_1"),
                ts=110.0,
            )
            _add_message(
                conn,
                mid=4,
                role="tool",
                tool_name="oracle_delete",
                content=json.dumps({"result": "deleted", "memory_id": "fact_again_1"}),
                ts=111.0,
            )
            _add_message(
                conn,
                mid=5,
                tool_calls=_oracle_add_call(
                    "tc3", memory_id="fact_again_1", content="v2"
                ),
                ts=120.0,
            )
            _add_message(
                conn,
                mid=6,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_again_1"),
                ts=121.0,
            )

        report = self._run(build, live=set())
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "fact_again_1")],
        )
        self.assertEqual(report["recovery_plan"][0]["content"], "v2")

    def test_rows_of_a_purged_session_are_expected_absent(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call("tc1", memory_id="test/row_1", content="c"),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_stored("test/row_1"),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                tool_calls=_call("oracle_delete", "tc2", session_id="sess-1"),
                ts=110.0,
            )
            _add_message(
                conn,
                mid=4,
                role="tool",
                tool_name="oracle_delete",
                content=json.dumps(
                    {
                        "result": "thread_deleted",
                        "session_id": "sess-1",
                        "deleted_count": 1,
                    }
                ),
                ts=111.0,
            )

        report = self._run(build, live=set())
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["accounted_for"]["purged_with_session"], ["test/row_1"])

    def test_write_refused_for_a_reserved_prefix_is_refused_not_lost(self):
        import tests.conftest  # noqa: F401
        import __init__ as oracle_plugin

        refusal = (
            f"memory_id prefix '{oracle_plugin._SKILL_ID_PREFIX}' is reserved for the skill corpus "
            "(written by oracle_sync_skills)"
        )
        self.assertIn(
            "is reserved for the skill corpus",
            PLUGIN_SOURCE.read_text(encoding="utf-8"),
        )

        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="skill:my-notes", content="c"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error(refusal),
                ts=101.0,
            )

        report = self._run(build, live=set())
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["recovery_plan"], [])
        self.assertEqual(len(report["refused_writes"]), 1)
        refused = report["refused_writes"][0]
        self.assertEqual(
            (refused["memory_id"], refused["op_type"], refused["refusal"]),
            ("skill:my-notes", "oracle_add", "reserved-id-prefix"),
        )
        self.assertEqual(report["write_calls"]["refused"], 1)

    def test_write_under_the_reserved_prefix_is_refused_whatever_was_recorded(self):
        # No result in the session data: the plugin refuses this prefix for every row.
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="skill:my-notes", content="c"
                ),
                ts=100.0,
            )

        report = self._run(build)
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["verify_memory_ids"], [])
        self.assertEqual(
            [(r["memory_id"], r["refusal"]) for r in report["refused_writes"]],
            [("skill:my-notes", "reserved-id-prefix")],
        )

    def test_refusals_of_the_plugin_are_refused_not_lost(self):
        import tests.conftest  # noqa: F401
        import __init__ as oracle_plugin

        p = oracle_plugin.OracleMemoryProvider()
        p._scope_id, p._scope_key = "u:owui:alice", "owui:alice"
        cases = [
            ("oracle_update", oracle_plugin._SKILL_ROW_READONLY, "skill-row-read-only"),
            (
                "oracle_add",
                p._caller_refusal({"caller_gsk": "owui:bob"}),
                "scope-caller-mismatch",
            ),
            ("oracle_add", p._id_refusal("x" * 200), "id-too-long"),
        ]
        for n, (fn, text, label) in enumerate(cases):
            with self.subTest(label=label):
                self.assertTrue(text)

                def build(conn, fn=fn, text=text, n=n):
                    _add_message(
                        conn,
                        mid=1,
                        tool_calls=_call(
                            fn, "tc1", memory_id=f"fact_refused_{n}", content="c"
                        ),
                        ts=100.0,
                    )
                    _add_message(
                        conn,
                        mid=2,
                        role="tool",
                        tool_name=fn,
                        content=_error(text),
                        ts=101.0,
                    )

                report = self._run(build)
                self.assertEqual(report["gaps"], [])
                self.assertEqual(report["recovery_plan"], [])
                self.assertEqual(
                    [r["refusal"] for r in report["refused_writes"]], [label]
                )

    def test_every_refusal_text_is_the_plugins_own(self):
        # A reworded refusal must fail here, not turn into a reported loss.
        source = PLUGIN_SOURCE.read_text(encoding="utf-8")
        self.assertGreaterEqual(len(self.mod.REFUSAL_SIGNATURES), 5)
        for label, fragment in self.mod.REFUSAL_SIGNATURES:
            with self.subTest(label=label, fragment=fragment):
                self.assertIn(fragment, source)
        self.assertIn(f'_SKILL_ID_PREFIX = "{self.mod.RESERVED_ID_PREFIX}"', source)
        # The plugin no longer tells a model to stage a write; it still knows
        # a staging row by this prefix, and so does the audit.
        self.assertIn(f'_STAGING_ID_PREFIX = "{self.mod.STAGING_ID_PREFIX}"', source)

    def test_an_error_that_is_not_a_refusal_stays_a_gap(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call("tc1", memory_id="fact_err_1", content="c"),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error(
                    "ORA-04036: PGA memory used by the instance exceeds the limit"
                ),
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "fact_err_1")],
        )
        self.assertEqual(report["refused_writes"], [])

    def test_stored_row_that_is_absent_and_was_never_deleted_is_missing(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_gone_1", content="body"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_gone_1"),
                ts=101.0,
            )

        report = self._run(build, live=set())
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "fact_gone_1")],
        )
        self.assertIn("MISSING from Oracle (verified)", report["gaps"][0]["status"])

    def _single_delete(self, conn, result=None):
        _add_message(
            conn,
            mid=1,
            tool_calls=_call("oracle_delete", "tc1", memory_id="fact_old_1"),
            ts=100.0,
        )
        if result is not None:
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_delete",
                content=result,
                ts=101.0,
            )

    def test_row_present_after_a_delete_is_the_gap(self):
        report = self._run(self._single_delete, live={"fact_old_1"})
        self.assertEqual(
            [(g["level"], g["memory_id"], g["op_type"]) for g in report["gaps"]],
            [("LOW", "fact_old_1", "oracle_delete")],
        )
        self.assertIn("PRESENT", report["gaps"][0]["status"])
        self.assertEqual(report["recovery_plan"], [])

    def test_row_absent_after_a_delete_is_not_a_gap(self):
        report = self._run(self._single_delete, live=set())
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["verify_memory_ids"], [])
        self.assertIn("fact_old_1", report["accounted_for"]["deleted"])

    def test_delete_through_analyze_is_the_right_way_round(self):
        # The issue's example: analyze() with a single oracle_delete.
        call = {
            "message_id": 1,
            "session_id": "s",
            "function_name": "oracle_delete",
            "tool_call_id": "a",
            "memory_id": "fact_old_1",
            "tags": [],
            "content": "",
            "timestamp": 100.0,
            "source": "tool_call",
        }
        gaps, _ = self.mod.analyze([dict(call)], [], [], {"fact_old_1": True}, False)
        self.assertEqual([g["memory_id"] for g in gaps], ["fact_old_1"])
        gaps, _ = self.mod.analyze([dict(call)], [], [], {"fact_old_1": False}, False)
        self.assertEqual(gaps, [])

    def test_delete_that_reported_an_error_is_low_offline(self):
        report = self._run(lambda conn: self._single_delete(conn, _error(DPY_4005)))
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("LOW", "fact_old_1")],
        )
        self.assertEqual(report["recovery_plan"], [])

    def test_delete_of_a_row_that_was_not_there_is_not_a_gap(self):
        report = self._run(
            lambda conn: self._single_delete(
                conn, _error("Memory not found: fact_old_1")
            )
        )
        self.assertEqual(report["gaps"], [])

    def test_delete_without_a_recorded_result_is_listed_for_verification_offline(self):
        report = self._run(self._single_delete)
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["verify_memory_ids"], [])
        self.assertEqual(report["verify_absent_ids"], ["fact_old_1"])


def _scoped_form(scope_id, memory_id):
    return (
        "s."
        + hashlib.sha256(scope_id.encode("utf-8")).hexdigest()[:16]
        + ":"
        + memory_id
    )


class TestScopedIds(_AuditCase):
    """#65 point 4: a user-scoped session stores a caller-chosen id under a
    scope prefix."""

    KEY = "agent:main:telegram:dm:1001"

    def _one_stored_row(self, conn, session="sess-u"):
        _add_message(
            conn,
            mid=1,
            session=session,
            tool_calls=_oracle_add_call(
                "tc1", memory_id="handoff:proj:topic", content="state"
            ),
            ts=100.0,
        )
        _add_message(
            conn,
            mid=2,
            session=session,
            role="tool",
            tool_name="oracle_add",
            content=_stored("handoff:proj:topic"),
            ts=101.0,
        )

    def test_scoped_form_is_the_plugins(self):
        import tests.conftest  # noqa: F401
        import __init__ as oracle_plugin

        for kwargs in (
            {"gateway_session_key": self.KEY, "platform": "telegram"},
            {"platform": "telegram", "user_id": 1001},
            {"gateway_session_key": "k" * 400, "platform": "discord"},
        ):
            scope = oracle_plugin._derive_scope("auto", dict(kwargs)).scope
            p = oracle_plugin.OracleMemoryProvider()
            p._scope_id = scope
            raw = (
                kwargs.get("gateway_session_key")
                or f"{kwargs['platform']}:{kwargs['user_id']}"
            )
            with self.subTest(raw=raw[:30]):
                self.assertEqual(self.mod.scope_name(raw), scope)
                self.assertEqual(
                    self.mod.scope_id_prefix(scope) + "handoff:x",
                    p._store_id("handoff:x"),
                )

    def test_row_stored_under_the_session_keys_scope_is_found(self):
        scoped = _scoped_form("u:" + self.KEY, "handoff:proj:topic")
        text, _, asked = self._run_raw(
            lambda conn, td: self._one_stored_row(conn),
            sessions=[("sess-u", "telegram", None, self.KEY, "1001")],
            live={scoped},
        )
        report = json.loads(text)
        self.assertEqual(report["gaps"], [])
        self.assertIn("handoff:proj:topic", asked)
        self.assertIn(scoped, asked)

    def test_row_stored_under_the_platform_and_user_scope_is_found(self):
        scoped = _scoped_form("u:discord:77", "handoff:proj:topic")
        report = self._run(
            self._one_stored_row,
            sessions=[("sess-u", "discord", None, None, "77")],
            live={scoped},
        )
        self.assertEqual(report["gaps"], [])

    def test_row_of_a_forked_session_is_found_under_its_parents_scope(self):
        scoped = _scoped_form("u:" + self.KEY, "handoff:proj:topic")
        sessions = [
            ("sess-parent", "telegram", None, self.KEY, "1001"),
            ("sess-u", "subagent", None, None, None, "sess-parent"),
        ]
        report = self._run(self._one_stored_row, sessions=sessions, live={scoped})
        self.assertEqual(report["gaps"], [])

    def test_row_stored_under_a_scope_named_on_the_command_line_is_found(self):
        scoped = _scoped_form("u:owui:0b7e", "handoff:proj:topic")
        report = self._run(
            self._one_stored_row,
            "--scope-id",
            "u:owui:0b7e",
            sessions=[("sess-u", "api_server")],
            live={scoped},
        )
        self.assertEqual(report["gaps"], [])

    def test_scope_named_on_the_command_line_is_not_looked_under_for_an_operator_session(
        self,
    ):
        _, _, asked = self._run_raw(
            lambda conn, td: self._one_stored_row(conn, session="sess-1"),
            "--scope-id",
            "u:owui:0b7e",
            live={"handoff:proj:topic"},
        )
        self.assertEqual(asked, ["handoff:proj:topic"])

    def test_missing_row_of_a_keyed_session_is_missing_under_every_form(self):
        report = self._run(
            self._one_stored_row,
            sessions=[("sess-u", "telegram", None, self.KEY, "1001")],
            live=set(),
        )
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "handoff:proj:topic")],
        )
        self.assertIn("MISSING from Oracle (verified)", report["gaps"][0]["status"])
        # A row of a session that may be user-scoped is re-issued in that user's session.
        self.assertIn("scope_note", report["recovery_plan"][0])

    def test_row_is_missing_only_when_every_form_was_checked(self):
        # The cap cut the scoped form: the id as given is absent, the other form was never asked.
        def fake_live_check(ids, args):
            return {ids[0]: False}, None

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "state.db"
            conn = _make_state_db(
                str(db), sessions=[("sess-u", "telegram", None, self.KEY, "1001")]
            )
            self._one_stored_row(conn)
            conn.close()
            out = Path(td) / "report.json"
            with (
                patch.object(self.mod, "live_check", fake_live_check),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.mod.main(
                    [
                        "--db",
                        str(db),
                        "--format",
                        "json",
                        "--output",
                        str(out),
                        "--check-live",
                    ]
                )
            report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(
            [(g["level"], g["status"]) for g in report["gaps"]],
            [("MEDIUM", "Oracle check unavailable for this id")],
        )

    def test_session_whose_scope_cannot_be_derived_is_not_reported_missing(self):
        # An API-server session: a deployment setting can take the user from
        # the session id, and the session data does not record it.
        report = self._run(
            self._one_stored_row, sessions=[("sess-u", "api_server")], live=set()
        )
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("MEDIUM", "handoff:proj:topic")],
        )
        self.assertNotIn("MISSING", report["gaps"][0]["status"])
        self.assertIn("cannot be verified", report["gaps"][0]["status"])
        self.assertEqual(report["scope_check"]["sessions_scope_unknown"], ["sess-u"])
        self.assertEqual(report["recovery_plan"], [])
        text = self._text(
            self._one_stored_row, sessions=[("sess-u", "api_server")], live=set()
        )
        self.assertIn("cannot be verified", text)

    def test_session_without_a_session_row_is_not_reported_missing(self):
        report = self._run(
            lambda conn: self._one_stored_row(conn, session="sess-unknown"), live=set()
        )
        self.assertEqual([g["level"] for g in report["gaps"]], ["MEDIUM"])
        self.assertEqual(
            report["scope_check"]["sessions_scope_unknown"], ["sess-unknown"]
        )

    def test_local_session_checks_the_id_as_given_only(self):
        text, _, asked = self._run_raw(
            lambda conn, td: self._one_stored_row(conn, session="sess-1"), live=set()
        )
        self.assertEqual(asked, ["handoff:proj:topic"])
        report = json.loads(text)
        self.assertEqual([g["level"] for g in report["gaps"]], ["CRITICAL"])
        self.assertEqual(report["scope_check"]["sessions_scope_unknown"], [])


def _plugin_warning_formats():
    """(line number, format string) of every logger.warning(...) call of the
    plugin whose message is a string constant."""
    tree = ast.parse(PLUGIN_SOURCE.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "warning"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            found.append((node.lineno, node.args[0].value))
    return sorted(found)


# The message families the plugin reports a lost row or event with.
_LOSS_FAMILIES = (
    "oracle background insert",
    "oracle memory mirror",
    "on_skill_lifecycle:",
    "oracle write loss",
    "oracle write backlog",
)
# Start of the format string -> the kind the scan reports it as.
_KIND_OF_FORMAT = (
    ("oracle background insert dropped:", "background-insert-dropped"),
    ("oracle background insert failed:", "background-insert-failed"),
    ("oracle memory mirror dropped:", "memory-mirror-dropped"),
    ("oracle memory mirror failed:", "memory-mirror-failed"),
    ("on_skill_lifecycle: dropping ", "lifecycle-event-dropped"),
    ("on_skill_lifecycle: provider closed; dropping ", "lifecycle-event-dropped"),
    (
        "on_skill_lifecycle: provider shutting down; dropping ",
        "lifecycle-event-dropped",
    ),
    ("on_skill_lifecycle: %s of '%s' failed:", "lifecycle-write-failed"),
    ("oracle write loss at ", "loss-summary"),
    (
        "oracle write backlog: evicted the oldest waiting row to make room",
        "backlog-row-evicted",
    ),
)
# WARNINGs of the same families that report no lost row: nothing was dropped
# (the write waits in the queue) or the skill text itself is at fault.
_NOT_A_LOSS = (
    "oracle background insert: writer not started",  # #85: the row waits in the queue too
    "oracle memory mirror: writer not started",
    # #72: the write was mirrored; the line reports that it happened under oracle_only
    "oracle memory mirror: a built-in memory write happened although oracle_only is on",
    "on_skill_lifecycle: skill '%s' has an invalid name",
    "on_skill_lifecycle: skill '%s' of host '%s' is stored from",
    # #63: a parked row stays in the local store, and a store that cannot be
    # used is named on the line of every row it could not keep.
    "oracle write backlog: row parked after",
    "oracle write backlog: the local store cannot be used",
)
_SAMPLES = {
    "kind": "turn",
    "memory_id": "turn_ab12cd34",
    "session": "sess-42",
    "action": "add",
    "step": "insert",
    "target": "memory",
    "host": "host-a",
    "kept": "yes",
}


def _fill(fmt):
    """The format string with a sample for every argument: the named ones
    (kind=%s ...) from _SAMPLES, the others x0, x1 ..., every %d as 3."""
    args = []
    for m in re.finditer(r"(?:(\w+)=)?%([sdr])", fmt):
        key, conv = m.group(1), m.group(2)
        args.append(3 if conv == "d" else _SAMPLES.get(key, f"x{len(args)}"))
    return fmt % tuple(args)


def _log_line(message, *, stamp="2026-12-02 10:00:00,001", tag=""):
    """One line of agent.log: '%(asctime)s %(levelname)s%(session_tag)s %(name)s: %(message)s'."""
    return f"{stamp} WARNING{tag} plugins.memory.oracle: {message}\n"


class TestLogScan(_AuditCase):
    """#65 point 6: the background and lifecycle losses are in the log."""

    def _scan_raw(self, files, fmt):
        """files: {name: text} written to a log directory; returns the report text."""

        def build(conn, td):
            logs = td / "logs"
            logs.mkdir()
            for name, text in files.items():
                (logs / name).write_text(text, encoding="utf-8")

        return self._run_raw(build, "--logs", "@TD@/logs", fmt=fmt)[0]

    def _scan(self, files):
        return json.loads(self._scan_raw(files, "json"))

    def _scan_text(self, files):
        return self._scan_raw(files, "text")

    def _events(self, files):
        return self._scan(files)["background_losses"]["events"]

    def test_every_loss_warning_of_the_plugin_is_recognised(self):
        # Built from the plugin's own format strings: a reworded WARNING, or a
        # new one in these families, fails here instead of going unseen.
        formats = [
            (n, f) for n, f in _plugin_warning_formats() if f.startswith(_LOSS_FAMILIES)
        ]
        self.assertGreaterEqual(len(formats), 18)
        seen_kinds = set()
        for lineno, fmt in formats:
            with self.subTest(line=lineno, fmt=fmt[:60]):
                report = self._scan({"agent.log": _log_line(_fill(fmt))})[
                    "background_losses"
                ]
                if fmt.startswith(_NOT_A_LOSS):
                    self.assertEqual(report["events"], [])
                    self.assertEqual(report["summaries"], [])
                    continue
                kinds = [k for prefix, k in _KIND_OF_FORMAT if fmt.startswith(prefix)]
                self.assertEqual(
                    len(kinds), 1, "a WARNING the log scan has no kind for: classify it"
                )
                seen_kinds.add(kinds[0])
                if kinds[0] == "loss-summary":
                    self.assertEqual(report["events"], [])
                    self.assertEqual(len(report["summaries"]), 1)
                    self.assertEqual(report["summaries"][0]["session"], "sess-42")
                    self.assertEqual(report["summaries"][0]["write_failures"], 3)
                    continue
                self.assertEqual([e["kind"] for e in report["events"]], kinds)
                event = report["events"][0]
                if "memory_id=%s" in fmt:
                    self.assertEqual(event["memory_id"], "turn_ab12cd34")
                if "memory_id=-" in fmt:
                    self.assertIsNone(event["memory_id"])
                if "session=%s" in fmt:
                    self.assertEqual(event["session"], "sess-42")
                if "kind=%s" in fmt:
                    self.assertEqual(event["row_kind"], "turn")
                for fixed in ("builtin", "session_end"):
                    if f"kind={fixed}" in fmt:
                        self.assertEqual(event["row_kind"], fixed)
                if "action=%s" in fmt:
                    self.assertEqual(event["action"], "add")
                # #63: a background row's line says whether the row was kept.
                if "kept=%s" in fmt:
                    self.assertIs(event["kept"], True)
                elif "kept=no (not built)" in fmt:
                    self.assertEqual(
                        (event["kept"], event["not_kept_reason"]), (False, "not built")
                    )
                else:
                    self.assertIsNone(event["kept"])
                if fmt.startswith("oracle background insert"):
                    self.assertIsNotNone(
                        event["kept"], "a background row's line must say kept="
                    )
                if "for skill '%s'" in fmt or "of '%s'" in fmt:
                    self.assertRegex(event["skill"], r"^x\d$")
                self.assertEqual(report["by_kind"], {kinds[0]: 1})
        self.assertEqual(seen_kinds, {k for _, k in _KIND_OF_FORMAT})

    def test_loss_summary_lines_as_the_provider_logs_them(self):
        import tests.conftest  # noqa: F401
        import __init__ as oracle_plugin

        p = oracle_plugin.OracleMemoryProvider()
        p._session_id = "sess-7"
        p._drop_counts["background"] = 2
        p._write_failures = 1
        lines = []
        for when in ("session end", "shutdown"):
            p._loss_reported = None
            with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
                p._log_loss_summary(when)
            lines.append(
                _log_line(
                    logs.records[0].getMessage(),
                    stamp=f"2026-12-02 10:00:0{len(lines)},000",
                )
            )
        report = self._scan({"agent.log": "".join(lines)})["background_losses"]
        self.assertEqual(report["events"], [])
        self.assertEqual(
            [s["when"] for s in report["summaries"]], ["session end", "shutdown"]
        )
        first = report["summaries"][0]
        self.assertEqual(first["total"], 3)
        self.assertEqual(first["write_drops"], {"background": 2, "lifecycle": 0})
        self.assertEqual(first["write_failures"], 1)
        self.assertEqual(first["session"], "sess-7")

    def test_dropped_row_line_as_the_provider_logs_it(self):
        import tests.conftest  # noqa: F401
        import __init__ as oracle_plugin

        p = oracle_plugin.OracleMemoryProvider()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            p._queue_background_insert(
                memory_id="turn_0011223344556677",
                session_id="sess-7",
                role="user",
                content="never in the log",
                target="memory",
                metadata={"kind": "turn"},
            )
        message = logs.records[0].getMessage()
        self.assertNotIn("never in the log", message)
        events = self._events({"agent.log": _log_line(message)})
        self.assertEqual(len(events), 1)
        event = events[0]
        self.assertEqual(
            (event["kind"], event["row_kind"], event["memory_id"], event["session"]),
            ("background-insert-dropped", "turn", "turn_0011223344556677", "sess-7"),
        )
        self.assertEqual(event["reason"], "provider not initialized")
        self.assertFalse(event["recoverable"])

    def test_failed_row_with_a_real_error_text(self):
        line = _log_line(
            "oracle background insert failed: DPY-4005: timed out waiting for the connection pool to return "
            "a connection; kind=turn memory_id=turn_ab12 session=sess-1 attempt=3/3"
        )
        event = self._events({"agent.log": line})[0]
        self.assertEqual(event["kind"], "background-insert-failed")
        self.assertEqual(event["error_codes"], ["DPY-4005"])
        self.assertEqual(
            (event["memory_id"], event["session"], event["attempt"]),
            ("turn_ab12", "sess-1", "3/3"),
        )
        self.assertEqual(event["timestamp"], "2026-12-02 10:00:00,001")

    def test_error_text_over_several_lines_keeps_its_identifiers(self):
        # An ORA error carries a second line; the identifiers follow it.
        text = _log_line(
            "oracle background insert failed: ORA-04036: PGA memory used by the instance or PDB exceeds "
            "PGA_AGGREGATE_LIMIT."
        ).rstrip("\n") + (
            "\nHelp: https://docs.oracle.com/error-help/db/ora-04036/; kind=session_end "
            "memory_id=sess_end_9 session=sess-9 attempt=3/3\n"
        )
        events = self._events({"agent.log": text})
        self.assertEqual(len(events), 1)
        self.assertEqual(
            (events[0]["row_kind"], events[0]["memory_id"], events[0]["session"]),
            ("session_end", "sess_end_9", "sess-9"),
        )
        self.assertEqual(events[0]["error_codes"], ["ORA-04036"])

    def test_line_of_an_older_version_without_identifiers_is_still_counted(self):
        events = self._events(
            {
                "agent.log": _log_line(
                    "oracle background insert failed: pool not initialized"
                )
            }
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(
            (
                events[0]["kind"],
                events[0]["memory_id"],
                events[0]["session"],
                events[0]["row_kind"],
            ),
            ("background-insert-failed", None, None, None),
        )

    def test_session_of_the_log_line_is_used_when_the_message_names_none(self):
        line = _log_line(
            "on_skill_lifecycle: dropping edited event for skill 'my-skill': "
            "no usable Oracle provider in this process",
            tag=" [sess-tagged]",
        )
        event = self._events({"agent.log": line})[0]
        self.assertEqual(
            (event["kind"], event["action"], event["skill"]),
            ("lifecycle-event-dropped", "edited", "my-skill"),
        )
        self.assertEqual(
            (event["session"], event["session_from"]), ("sess-tagged", "log tag")
        )

    def test_skill_event_drop_lines_as_the_provider_logs_them(self):
        # The reason of this line is an argument of its format string: the scan names
        # both reasons the provider gives, each taken from the provider itself.
        import tests.conftest  # noqa: F401
        import __init__ as oracle_plugin

        cases = {
            "u:owui:alice": "this provider is user-scoped and no provider that writes skill events is live "
            "in this process",
            None: "no usable Oracle provider in this process",
        }
        for scope, reason in cases.items():
            with self.subTest(scope=scope):
                p = oracle_plugin.OracleMemoryProvider()
                p._scope_id = scope
                with (
                    patch.object(p, "_revive_with_last_config", return_value=False),
                    self.assertLogs(oracle_plugin.logger, level="WARNING") as logs,
                ):
                    p.on_skill_lifecycle(action="edited", skill_name="my-skill")
                message = logs.records[0].getMessage()
                self.assertTrue(
                    message.startswith(
                        "on_skill_lifecycle: dropping edited event for skill 'my-skill': "
                    ),
                    message,
                )
                files = {"agent.log": _log_line(message, tag=" [sess-tagged]")}
                events = self._events(files)
                self.assertEqual(len(events), 1)
                event = events[0]
                self.assertEqual(
                    (event["kind"], event["action"], event["skill"], event["reason"]),
                    ("lifecycle-event-dropped", "edited", "my-skill", reason),
                )
                self.assertEqual(
                    (event["memory_id"], event["row_kind"], event["session"]),
                    (None, None, "sess-tagged"),
                )
                self.assertFalse(event["recoverable"])
                self.assertIn(f"reason={reason!r}", self._scan_text(files))

    def test_lines_of_a_writer_that_was_not_started_as_the_provider_logs_them(self):
        # #91: the line says why the writer was not started. The scan names
        # each of the two reasons, taken from the provider itself, and does
        # not copy the error of a start that raised.
        import threading

        import tests.conftest  # noqa: F401
        import __init__ as oracle_plugin

        def refused(p):  # shutdown has begun
            return patch.object(p, "_start_sync_thread", return_value=False)

        def no_thread(p):
            return patch.object(
                threading.Thread,
                "start",
                side_effect=RuntimeError("can't start new thread"),
            )

        cases = (
            (refused, "provider shutting down and no live peer to route to"),
            (no_thread, "the writer thread could not be started"),
        )
        for cannot_start, reason in cases:
            with self.subTest(reason=reason):
                p = oracle_plugin.OracleMemoryProvider()
                with (
                    cannot_start(p),
                    self.assertLogs(oracle_plugin.logger, level="WARNING") as logs,
                ):
                    p._schedule_skill_lifecycle("my-skill", "archive", [], "host-a")
                self.assertEqual(len(logs.records), 1)
                message = logs.records[0].getMessage()
                self.assertTrue(
                    message.startswith(
                        "on_skill_lifecycle: dropping archive of 'my-skill': "
                    ),
                    message,
                )
                files = {"agent.log": _log_line(message)}
                events = self._events(files)
                self.assertEqual(len(events), 1)
                event = events[0]
                self.assertEqual(
                    (event["kind"], event["action"], event["skill"], event["reason"]),
                    ("lifecycle-event-dropped", "archive", "my-skill", reason),
                )
                self.assertFalse(event["recoverable"])
                text = self._scan_text(files)
                self.assertIn(f"reason={reason!r}", text)
                for report in (text, self._scan_raw(files, "json")):
                    self.assertNotIn("can't start new thread", report)

    def test_rotated_logs_are_read(self):
        report = self._scan(
            {
                "agent.log": _log_line(
                    "oracle background insert dropped: provider shut down; kind=turn "
                    "memory_id=turn_new1 session=sess-2",
                    stamp="2026-12-02 10:00:00,000",
                ),
                "agent.log.1": _log_line(
                    "oracle background insert dropped: provider not initialized; kind=turn "
                    "memory_id=turn_old1 session=sess-1",
                    stamp="2026-12-01 09:00:00,000",
                ),
                "agent.log.2": _log_line(
                    "oracle memory mirror dropped: provider shut down; kind=builtin action=add "
                    "target=user session=sess-0",
                    stamp="2026-11-30 09:00:00,000",
                ),
            }
        )["background_losses"]
        self.assertEqual(
            [e["memory_id"] for e in report["events"]], [None, "turn_old1", "turn_new1"]
        )
        self.assertEqual(report["logs"]["files_read"], 3)
        self.assertEqual(
            report["by_kind"],
            {"background-insert-dropped": 2, "memory-mirror-dropped": 1},
        )
        self.assertEqual(report["by_session"], {"sess-0": 1, "sess-1": 1, "sess-2": 1})

    def test_log_and_its_rotation_are_one_stream(self):
        # The same undated line in a log and in its rotation: two events, not one seen twice.
        line = "oracle background insert failed: pool not initialized\n"
        report = self._scan({"agent.log": line, "agent.log.1": line})[
            "background_losses"
        ]
        self.assertEqual(report["events_total"], 2)

    def test_identifiers_are_the_ones_the_plugin_put_after_the_error_text(self):
        line = _log_line(
            "oracle background insert failed: ORA-00001: unique constraint violated for "
            "session=other-sess kind=other memory_id=other_id; kind=turn memory_id=turn_real1 "
            "session=sess-real attempt=3/3"
        )
        event = self._events({"agent.log": line})[0]
        self.assertEqual(
            (event["row_kind"], event["memory_id"], event["session"]),
            ("turn", "turn_real1", "sess-real"),
        )

    def test_line_written_to_two_log_files_is_one_event(self):
        # agent.log and errors.log both receive every WARNING.
        line = _log_line(
            "oracle background insert dropped: provider shut down; kind=turn "
            "memory_id=turn_dup1 session=sess-2"
        )
        other = _log_line(
            "oracle background insert dropped: provider shut down; kind=turn "
            "memory_id=turn_dup2 session=sess-2",
            stamp="2026-12-02 10:00:01,000",
        )
        report = self._scan({"agent.log": line + other, "errors.log": line + other})[
            "background_losses"
        ]
        self.assertEqual(
            [e["memory_id"] for e in report["events"]], ["turn_dup1", "turn_dup2"]
        )
        self.assertEqual(report["events_total"], 2)

    def test_line_found_in_the_logs_of_two_directories_is_one_event(self):
        line = _log_line(
            "oracle background insert dropped: provider shut down; kind=turn "
            "memory_id=turn_dup1 session=sess-2"
        )

        def build(conn, td):
            for name in ("logs-a", "logs-b"):
                (td / name).mkdir()
                (td / name / "agent.log").write_text(line, encoding="utf-8")

        text, _, _ = self._run_raw(
            build, "--logs", "@TD@/logs-a", "--logs", "@TD@/logs-b"
        )
        losses = json.loads(text)["background_losses"]
        self.assertEqual((losses["events_total"], losses["logs"]["files_read"]), (1, 2))

    def test_single_log_file_can_be_named(self):
        line = _log_line(
            "oracle background insert dropped: provider shut down; kind=turn "
            "memory_id=turn_one1 session=sess-2"
        )

        def build(conn, td):
            (td / "exported.txt").write_text(line, encoding="utf-8")

        text, _, _ = self._run_raw(build, "--logs", "@TD@/exported.txt")
        self.assertEqual(
            [e["memory_id"] for e in json.loads(text)["background_losses"]["events"]],
            ["turn_one1"],
        )

    def test_logged_loss_is_counted_under_the_profile_of_its_session(self):
        line = _log_line(
            "oracle background insert dropped: provider shut down; kind=turn "
            "memory_id=turn_p1 session=sess-b"
        )

        def build(conn, td):
            (td / "logs").mkdir()
            (td / "logs" / "agent.log").write_text(line, encoding="utf-8")

        text, _, _ = self._run_raw(
            build,
            "--logs",
            "@TD@/logs",
            sessions=[("sess-a", "tui", "default"), ("sess-b", "desktop", "work")],
        )
        report = json.loads(text)
        self.assertEqual(report["background_losses"]["events"][0]["profile"], "work")
        self.assertEqual(
            (
                report["by_profile"]["work"]["background_losses"],
                report["by_profile"]["default"]["background_losses"],
            ),
            (1, 0),
        )

    def test_same_line_twice_in_one_log_is_two_events(self):
        line = _log_line("oracle background insert failed: pool not initialized")
        report = self._scan({"agent.log": line + line})["background_losses"]
        self.assertEqual(report["events_total"], 2)
        self.assertEqual(report["by_kind"], {"background-insert-failed": 2})

    def test_unrecognised_lines_are_ignored(self):
        text = (
            # not a WARNING of the plugin: other level, other words, a quotation inside another message
            "2026-12-02 10:00:00,000 INFO plugins.memory.oracle: oracle background insert failed: not at WARNING\n"
            + _log_line("oracle background insert was slow: 4 s")
            + _log_line(
                "user said: oracle background insert failed: DPY-4005; kind=turn memory_id=m session=s"
            )
            + _log_line("on_skill_lifecycle: ingested skill 'x' (3 chunks)")
            + _log_line(
                "oracle memory mirror: writer not started (boom); the write stays queued; kind=builtin "
                "action=add target=memory session=sess-1"
            )
            + "a line with no date and no loss in it\n"
        )
        report = self._scan({"agent.log": text})["background_losses"]
        self.assertEqual(report["events"], [])
        self.assertEqual(report["summaries"], [])
        self.assertEqual(report["by_kind"], {})

    def test_log_without_a_loss_line_reports_none(self):
        report = self._scan(
            {"agent.log": "2026-12-02 10:00:00,000 INFO plugins.memory.oracle: ready\n"}
        )
        losses = report["background_losses"]
        self.assertEqual(
            (losses["events"], losses["events_total"], losses["summaries"]), ([], 0, [])
        )
        self.assertEqual(losses["logs"]["files_read"], 1)
        self.assertEqual(report["gaps"], [])
        text = self._scan_text(
            {"agent.log": "2026-12-02 10:00:00,000 INFO plugins.memory.oracle: ready\n"}
        )
        self.assertIn("No loss WARNING of the plugin", text)

    def test_logged_losses_have_no_content_to_recover_and_the_report_says_so(self):
        files = {
            "agent.log": _log_line(
                "oracle background insert failed: pool not initialized; kind=turn "
                "memory_id=turn_ab12 session=sess-1 attempt=3/3"
            )
        }
        report = self._scan(files)
        losses = report["background_losses"]
        self.assertFalse(losses["recoverable"])
        self.assertIn("no content", losses["note"])
        self.assertEqual(report["recovery_plan"], [])
        self.assertEqual(report["gaps"], [])
        text = self._scan_text(files)
        self.assertIn("background-insert-failed", text)
        self.assertIn("turn_ab12", text)
        self.assertIn("no content", text)

    def test_error_text_of_a_log_line_is_not_copied_into_the_report(self):
        # Driver errors can name the DSN or the wallet: only the codes are reported.
        line = _log_line(
            "oracle background insert failed: DPY-6005: cannot connect to database "
            "(CONNECTION_ID=abc). db-host.example.invalid:1522/svc_high wallet /opt/wallet-dir; "
            "kind=turn memory_id=turn_ab12 session=sess-1 attempt=3/3"
        )
        for fmt in ("json", "text"):
            with self.subTest(fmt=fmt):
                text = self._scan_raw({"agent.log": line}, fmt)
                self.assertIn("DPY-6005", text)
                for secret in (
                    "db-host.example.invalid",
                    "svc_high",
                    "/opt/wallet-dir",
                    "CONNECTION_ID",
                ):
                    self.assertNotIn(secret, text)

    def test_every_reason_the_scan_names_is_the_plugins_own(self):
        source = PLUGIN_SOURCE.read_text(encoding="utf-8")
        self.assertGreaterEqual(len(self.mod.LOG_REASONS), 5)
        for reason in self.mod.LOG_REASONS:
            with self.subTest(reason=reason):
                self.assertIn(reason, source)

    def test_without_logs_option_the_report_says_the_logs_were_not_read(self):
        def build(conn):
            _add_message(conn, mid=1, role="user", content="hello", ts=100.0)

        report = self._run(build)
        self.assertIsNone(report["background_losses"])
        self.assertIn("--logs", self._text(build))

    def test_missing_log_directory_is_reported_not_fatal(self):
        def build(conn):
            _add_message(conn, mid=1, role="user", content="hello", ts=100.0)

        report = self._run(build, "--logs", "@TD@/no-such-dir")
        self.assertEqual(report["background_losses"]["events"], [])
        self.assertEqual(len(report["background_losses"]["logs"]["problems"]), 1)


class TestBacklogStore(_AuditCase):
    """#63: the plugin keeps a row it could not write in a local store; the
    audit lists what waits there. Built with the plugin's own store class,
    so a change of its schema fails here."""

    SECRET = "the vault code is 4471 and the courier is Marlow"
    SECRETS = (SECRET, "vault", "Marlow", "4471", "u:telegram", "4242", "dbhost")

    @staticmethod
    def _plugin():
        import tests.conftest  # noqa: F401
        import __init__ as oracle_plugin

        return oracle_plugin

    def _keep(
        self,
        home,
        memory_id,
        *,
        scope=None,
        kind="turn",
        code="DPY-4005",
        session="sess-7",
    ):
        plugin = self._plugin()
        plugin._WriteBacklog(plugin._backlog_file(home)).keep(
            {
                "memory_id": memory_id,
                "kind": kind,
                "session_id": session,
                "agent_id": "agent-a",
                "role": "turn",
                "target": "memory",
                "metadata": json.dumps({"kind": kind, "note": "Marlow"}),
                "content": self.SECRET,
                "scope_id": scope,
                "embed": False,
                "captured_at": 1796724000.0,
                "kept_at": 1796724000.0,
                "reason": "failed",
                "error_code": code,
                "error_line": f"{code}: dbhost.example.invalid timed out",
            }
        )

    def _store_file(self, td):
        return td / "oracle_backlog" / "backlog.db"

    def _scan(self, files):
        """files: {name: text} of a log directory; returns the JSON report."""

        def build(conn, td):
            (td / "logs").mkdir()
            for name, text in files.items():
                (td / "logs" / name).write_text(text, encoding="utf-8")

        return json.loads(self._run_raw(build, "--logs", "@TD@/logs")[0])

    def test_the_script_reads_the_schema_version_the_plugin_writes(self):
        self.assertEqual(
            self.mod.BACKLOG_SCHEMA_VERSION, self._plugin()._BACKLOG_SCHEMA_VERSION
        )
        self.assertEqual(
            self.mod.BACKLOG_RELATIVE_PATH,
            os.path.join(self._plugin()._BACKLOG_DIR, self._plugin()._BACKLOG_FILE),
        )

    def test_no_store_and_no_logs_reads_nothing(self):
        report = json.loads(self._run_raw(lambda conn, td: None)[0])
        self.assertIsNone(report["background_losses"])

    def test_the_store_next_to_state_db_is_listed_without_content(self):
        def build(conn, td):
            self._keep(td, "turn_0011", code="DPY-4005")
            self._keep(
                td,
                "sess_0022",
                kind="session_end",
                code="ORA-12899",
                scope="u:telegram:4242",
            )
            raw = sqlite3.connect(str(self._store_file(td)))
            raw.execute(
                "UPDATE backlog SET parked = 1, replay_error = 'ORA-01400' WHERE memory_id = 'sess_0022'"
            )
            raw.commit()
            raw.close()

        for fmt in ("json", "text"):
            with self.subTest(fmt=fmt):
                text, err, _ = self._run_raw(build, fmt=fmt)
                assert_no_secrets(self, text, self.SECRETS)
                assert_no_secrets(self, err, self.SECRETS)
                self.assertIn("local store of kept rows: 2 rows", err)
                if fmt == "text":
                    self.assertIn("Local store of kept rows: ", text)
                    self.assertIn(
                        "rows waiting to be written again: 1, parked: 1, with a memory scope: 1, bytes: ",
                        text,
                    )
                    self.assertIn("by kind: session_end=1, turn=1", text)
                    self.assertIn("by error: DPY-4005=1, ORA-01400=1", text)
                    self.assertIn(
                        "2026-12-08T10:00:00Z kind=turn memory_id=turn_0011 session=sess-7 scope=no "
                        "error=DPY-4005 attempts=0\n",
                        text,
                    )
                    self.assertIn(
                        "kind=session_end memory_id=sess_0022 session=sess-7 scope=yes "
                        "error=ORA-01400 attempts=0 parked\n",
                        text,
                    )
                    self.assertIn("The logs were not read.", text)
                    self.assertIn(
                        "the plugin writes the waiting ones again on its own", text
                    )
                    continue
                losses = json.loads(text)["background_losses"]
                self.assertEqual(losses["sources"], ["store"])
                self.assertEqual(losses["events"], [])
                backlog = losses["backlog"]
                self.assertIsNone(backlog["problem"])
                self.assertEqual(
                    (
                        backlog["rows"],
                        backlog["waiting"],
                        backlog["parked"],
                        backlog["with_scope"],
                    ),
                    (2, 1, 1, 1),
                )
                self.assertEqual(backlog["by_kind"], {"session_end": 1, "turn": 1})
                self.assertEqual(
                    backlog["entries"][0],
                    {
                        "memory_id": "turn_0011",
                        "row_kind": "turn",
                        "session": "sess-7",
                        "scoped": False,
                        "kept_at": "2026-12-08T10:00:00Z",
                        "error": "DPY-4005",
                        "attempts": 0,
                        "parked": False,
                        "source": "store",
                    },
                )

    def test_reading_leaves_the_store_as_it_is(self):
        before = {}

        def build(conn, td):
            self._keep(td, "turn_0011")
            before["bytes"] = self._store_file(td).read_bytes()
            before["path"] = self._store_file(td)

        real = self.mod.read_backlog_store

        def read_and_compare(path):
            result = real(path)
            before["after"] = before["path"].read_bytes()
            before["files"] = sorted(f.name for f in before["path"].parent.iterdir())
            return result

        with patch.object(self.mod, "read_backlog_store", read_and_compare):
            self._run_raw(build)
        self.assertEqual(before["after"], before["bytes"])
        self.assertEqual(before["files"], ["backlog.db"])

    def test_a_store_given_by_path_and_the_logs_are_two_sources(self):
        def build(conn, td):
            (td / "elsewhere").mkdir()
            self._keep(td / "elsewhere", "turn_0011")
            (td / "logs").mkdir()
            (td / "logs" / "agent.log").write_text(
                _log_line(
                    "oracle background insert failed: DPY-4005: timed out; kind=turn memory_id=turn_0011 "
                    "session=sess-7 attempt=3/3 kept=yes"
                )
                + _log_line(
                    "oracle background insert dropped: provider not initialized; kind=turn memory_id=turn_0099 "
                    "session=sess-7 kept=no (store locked)"
                ),
                encoding="utf-8",
            )

        text, _, _ = self._run_raw(
            build,
            "--logs",
            "@TD@/logs",
            "--backlog",
            "@TD@/elsewhere/oracle_backlog/backlog.db",
        )
        losses = json.loads(text)["background_losses"]
        self.assertEqual(losses["sources"], ["logs", "store"])
        self.assertEqual(
            [
                (e["memory_id"], e["kept"], e["not_kept_reason"])
                for e in losses["events"]
            ],
            [("turn_0011", True, None), ("turn_0099", False, "store locked")],
        )
        self.assertEqual((losses["events_total"], losses["events_kept"]), (2, 1))
        self.assertEqual(
            [e["memory_id"] for e in losses["backlog"]["entries"]], ["turn_0011"]
        )
        text, _, _ = self._run_raw(
            build,
            "--logs",
            "@TD@/logs",
            "--backlog",
            "@TD@/elsewhere/oracle_backlog/backlog.db",
            fmt="text",
        )
        self.assertIn(
            "Rows and events reported lost: 2\n  of these kept in the plugin's local store, "
            "to be written again: 1\n",
            text,
        )
        self.assertIn(
            "memory_id=turn_0011 session=sess-7 attempt=3/3 codes=DPY-4005 kept=yes",
            text,
        )
        self.assertIn("kept=no (store locked)", text)

    def test_a_store_path_that_does_not_exist_is_said(self):
        text, err, _ = self._run_raw(
            lambda conn, td: None, "--backlog", "@TD@/nowhere/backlog.db"
        )
        self.assertIn("WARN: no file at --backlog", err)
        self.assertIsNone(json.loads(text)["background_losses"])

    def test_a_store_that_cannot_be_read_is_a_problem_and_is_left(self):
        def not_a_database(conn, td):
            self._store_file(td).parent.mkdir()
            self._store_file(td).write_bytes(b"not a database " * 60)

        def newer_schema(conn, td):
            self._keep(td, "turn_0011")
            raw = sqlite3.connect(str(self._store_file(td)))
            raw.execute("PRAGMA user_version = 7")
            raw.commit()
            raw.close()

        for build, problem in (
            (not_a_database, "cannot read the store: DatabaseError"),
            (newer_schema, "schema version 7; this script reads version 1"),
        ):
            with self.subTest(problem=problem):
                backlog = json.loads(self._run_raw(build)[0])["background_losses"][
                    "backlog"
                ]
                self.assertEqual(backlog["problem"], problem)
                self.assertEqual((backlog["rows"], backlog["entries"]), (0, []))
                text = self._run_raw(build, fmt="text")[0]
                self.assertIn(f"problem: {problem} (the file was not changed)", text)

    def test_the_lines_the_provider_logs_say_whether_the_row_was_kept(self):
        plugin = self._plugin()
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            lines = []
            for mid, folder in (("turn_00aa", home), ("turn_00bb", home / "gone")):
                p = plugin.OracleMemoryProvider()
                p._hermes_home, p._scope_bound = folder, True
                with self.assertLogs(plugin.logger, level="WARNING") as logs:
                    p._queue_background_insert(
                        memory_id=mid,
                        session_id="sess-7",
                        role="turn",
                        content=self.SECRET,
                        target="memory",
                        metadata={"kind": "turn"},
                    )
                lines.append(
                    _log_line(
                        logs.records[0].getMessage(),
                        stamp=f"2026-12-02 10:00:0{len(lines)},000",
                    )
                )
            p._drop_counts["background"] = 1
            with self.assertLogs(plugin.logger, level="WARNING") as logs:
                p._log_loss_summary("session end")
            lines.append(
                _log_line(logs.records[0].getMessage(), stamp="2026-12-02 10:00:09,000")
            )
        report = self._scan({"agent.log": "".join(lines)})["background_losses"]
        self.assertEqual(
            [
                (e["memory_id"], e["kept"], e["not_kept_reason"])
                for e in report["events"]
            ],
            [("turn_00aa", True, None), ("turn_00bb", False, "no profile folder")],
        )
        self.assertEqual(report["summaries"][0]["kept_for_retry"], 0)
        self.assertEqual(report["summaries"][0]["session"], None)

    def test_a_summary_line_of_an_older_plugin_is_still_read(self):
        line = _log_line(
            "oracle write loss at shutdown: 2 write(s) dropped or failed since this provider started "
            "(write_drops: background=1 lifecycle=0; write_failures=1); session=sess-7"
        )
        summary = self._scan({"agent.log": line})["background_losses"]["summaries"][0]
        self.assertEqual(
            (summary["total"], summary["session"], summary["kept_for_retry"]),
            (2, "sess-7", None),
        )


class TestGrouping(_AuditCase):
    """#65 point 7: by source and by profile, in both formats."""

    SESSIONS = [
        ("sess-a", "tui", "default"),
        ("sess-b", "desktop", "work"),
        ("sess-c", "desktop", "work"),
    ]

    def _build(self, conn):
        for n, sess in enumerate(("sess-a", "sess-b", "sess-c"), 1):
            _add_message(
                conn,
                mid=n * 10,
                session=sess,
                tool_calls=_oracle_add_call(
                    f"tc{n}", memory_id=f"fact_lost_{n}", content="c"
                ),
                ts=100.0 + n,
            )
            _add_message(
                conn,
                mid=n * 10 + 1,
                session=sess,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005) if n != 3 else _stored("fact_lost_3"),
                ts=101.0 + n,
            )

    def test_json_report_groups_by_profile_and_source(self):
        report = self._run(self._build, sessions=self.SESSIONS)
        self.assertEqual(report["sessions_by_source"], {"desktop": 2, "tui": 1})
        self.assertEqual(sorted(report["by_profile"]), ["default", "work"])
        self.assertEqual(report["by_profile"]["default"]["sessions"], 1)
        self.assertEqual(report["by_profile"]["default"]["gaps"], {"CRITICAL": 1})
        self.assertEqual(report["by_profile"]["work"]["sessions"], 2)
        self.assertEqual(report["by_profile"]["work"]["write_calls"], 2)
        self.assertEqual(report["by_profile"]["work"]["gaps"], {"CRITICAL": 1})
        self.assertEqual(
            {
                g["memory_id"]: (g["profile"], g["session_source"])
                for g in report["gaps"]
            },
            {"fact_lost_1": ("default", "tui"), "fact_lost_2": ("work", "desktop")},
        )

    def test_text_report_groups_by_profile_and_source(self):
        text = self._text(self._build, sessions=self.SESSIONS)
        self.assertIn("Session sources: desktop:2, tui:1", text)
        self.assertIn("Profiles: work:2, default:1", text)
        self.assertLess(text.index("Profile: default"), text.index("fact_lost_1"))
        self.assertLess(text.index("Profile: work"), text.index("fact_lost_2"))
        self.assertIn("BY PROFILE", text)

    def test_session_without_a_profile_has_its_own_group(self):
        report = self._run(
            self._build,
            sessions=[
                ("sess-a", "tui", "default"),
                ("sess-b", "desktop", None),
                ("sess-c", "desktop", None),
            ],
        )
        self.assertEqual(sorted(report["by_profile"]), ["(none recorded)", "default"])

    def test_no_grouping_when_the_session_data_has_no_profile(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_lost_1", content="c"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual(report["by_profile"], {})
        self.assertIsNone(report["gaps"][0]["profile"])
        text = self._text(build)
        self.assertNotIn("Profile", text)


class TestRecoveryPlan(_AuditCase):
    """#65 points 8 and 9: where the content is, and a lost document."""

    SECRET = "PRIVATE-FACT-TEXT of the lost row"

    def _lost_row(self, conn):
        _add_message(
            conn,
            mid=1,
            tool_calls=_oracle_add_call(
                "tc1", memory_id="fact_lost_9", content=self.SECRET, tags=["global"]
            ),
            ts=100.0,
        )
        _add_message(
            conn,
            mid=2,
            role="tool",
            tool_name="oracle_add",
            content=_error(DPY_4005),
            ts=101.0,
        )
        _add_message(
            conn,
            mid=3,
            role="user",
            content="we hit ORA-04036 once, " + self.SECRET,
            ts=9000.0,
        )
        _add_message(
            conn,
            mid=4,
            content='then oracle_add(memory_id="fact_prose_1", content="'
            + self.SECRET
            + '") was planned',
            ts=9100.0,
        )

    def test_text_report_prints_no_memory_content_and_points_to_the_json_report(self):
        text, err, _ = self._run_raw(lambda conn, td: self._lost_row(conn), fmt="text")
        self.assertIn("fact_lost_9", text)
        self.assertNotIn("PRIVATE-FACT-TEXT", text)
        self.assertNotIn("PRIVATE-FACT-TEXT", err)
        self.assertIn("--format json", text)
        self.assertIn(f"{len(self.SECRET)} chars", text)

    def test_json_report_carries_the_content(self):
        report = self._run(self._lost_row)
        plan = [p for p in report["recovery_plan"] if p["memory_id"] == "fact_lost_9"][
            0
        ]
        self.assertEqual(plan["content"], self.SECRET)
        self.assertEqual(plan["content_chars"], len(self.SECRET))
        self.assertFalse(plan["truncated"])
        self.assertEqual(plan["content_source"], "tool_call_arguments")
        prose = [
            p for p in report["recovery_plan"] if p["memory_id"] == "fact_prose_1"
        ][0]
        self.assertEqual(prose["content_source"], "conversation_text")

    def test_skill_doc_does_not_promise_content_in_the_text_report(self):
        doc = (SCRIPT.parent.parent / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn(
            "the exact `oracle_add(memory_id=..., tags=[...], content=...)` calls", doc
        )
        self.assertIn("--format json", doc)
        self.assertIn("--logs", doc)

    def test_lost_chunk_is_planned_as_oracle_chunk_with_the_whole_document(self):
        doc = "word " * 2000  # 10,000 characters

        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_call(
                    "oracle_chunk", "tc1", content=doc, max_words=120, overlap=10
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_chunk",
                content=_error(
                    "ORA-04036: PGA memory used by the instance exceeds the limit"
                ),
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual(
            [(g["level"], g["op_type"], g["memory_id"]) for g in report["gaps"]],
            [("HIGH", "oracle_chunk", None)],
        )
        self.assertEqual(len(report["recovery_plan"]), 1)
        plan = report["recovery_plan"][0]
        self.assertEqual(plan["action"], "oracle_chunk")
        self.assertEqual(plan["content"], doc.strip())
        self.assertEqual(plan["content_chars"], len(doc.strip()))
        self.assertFalse(plan["truncated"])
        self.assertEqual((plan["max_words"], plan["overlap"]), (120, 10))
        text = self._text(build)
        self.assertIn("oracle_chunk(", text)
        self.assertNotIn("word word", text)

    def test_long_fact_is_not_cut_in_the_plan(self):
        body = "x" * 9000

        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_long_1", content=body
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
            )

        plan = self._run(build)["recovery_plan"][0]
        self.assertEqual(len(plan["content"]), 9000)
        self.assertFalse(plan["truncated"])

    def test_document_that_is_not_whole_in_the_session_state_is_flagged_with_what_was_recovered(
        self,
    ):
        # The recorded arguments end before the document does.
        cut = '{"content": "' + "word " * 300
        calls = json.dumps(
            [{"id": "tc1", "function": {"name": "oracle_chunk", "arguments": cut}}]
        )

        def build(conn):
            _add_message(conn, mid=1, tool_calls=calls, ts=100.0)
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_chunk",
                content=_error(DPY_4005),
                ts=101.0,
            )

        report = self._run(build)
        plan = report["recovery_plan"][0]
        self.assertEqual(plan["action"], "oracle_chunk")
        self.assertTrue(plan["truncated"])
        self.assertEqual(plan["recovered_chars"], len(plan["content"]))
        self.assertGreater(plan["recovered_chars"], 1400)
        self.assertIsNone(plan["missing_chars"])
        self.assertIn("truncat", plan["truncation"])
        text = self._text(build)
        self.assertIn("TRUNCATED", text)
        self.assertIn(str(plan["recovered_chars"]), text)

    def test_lost_chunk_of_a_file_names_the_file_and_has_no_text_to_recover(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_call("oracle_chunk", "tc1", file_path="notes/export.json"),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_chunk",
                content=_error(DPY_4005),
                ts=101.0,
            )

        plan = self._run(build)["recovery_plan"][0]
        self.assertEqual(
            (plan["action"], plan["file_path"], plan["content"]),
            ("oracle_chunk", "notes/export.json", ""),
        )
        self.assertIn("not in the session state", plan["note"])

    def test_stored_chunk_stays_out_of_the_report(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_call("oracle_chunk", "tc1", content="word " * 50),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_chunk",
                content=json.dumps(
                    {"result": "chunked", "count": 1, "memory_ids": ["chk_1"]}
                ),
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual((report["gaps"], report["recovery_plan"]), ([], []))


class TestMentionsAndPresence(_AuditCase):
    """What is left of a failure signature that is no call's own result, and
    what the live check adds to a failed write."""

    def test_mentions_of_a_session_are_one_low_entry(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_kept_1", content="c"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_kept_1"),
                ts=101.0,
            )
            for n in range(3):
                _add_message(
                    conn,
                    mid=10 + n,
                    role="user",
                    content=f"about DPY-4005 again ({n})",
                    ts=200.0 + n,
                )

        report = self._run(build)
        self.assertEqual(len(report["gaps"]), 1)
        gap = report["gaps"][0]
        self.assertEqual(
            (gap["level"], gap["source"], gap["memory_id"], gap["call_count"]),
            ("LOW", "failure_mention", None, 3),
        )
        self.assertIn("3 messages", gap["status"])
        self.assertEqual(report["recovery_plan"], [])
        self.assertIn("Messages: 3", self._text(build))

    def test_call_quoted_in_another_session_is_not_a_gap_when_the_id_has_real_calls(
        self,
    ):
        # Re-issuing a quoted call would write the surrounding text over the stored row.
        def build(conn):
            _add_message(
                conn,
                mid=1,
                session="sess-a",
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_real_1", content="the fact"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                session="sess-a",
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_real_1"),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                session="sess-b",
                content='Earlier I ran oracle_add(memory_id="fact_real_1", content="the fact").',
                ts=500.0,
            )

        report = self._run(build, sessions=[("sess-a", "tui"), ("sess-b", "tui")])
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["recovery_plan"], [])
        self.assertEqual(report["verify_memory_ids"], ["fact_real_1"])

    def test_talk_about_a_failed_call_is_part_of_its_gap(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_lost_1", content="c"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                content="The write failed with DPY-4005; I will retry later.",
                ts=102.0,
            )

        report = self._run(build)
        self.assertEqual(
            [(g["level"], g["source"]) for g in report["gaps"]],
            [("CRITICAL", "tool_call")],
        )

    def test_recalled_memory_that_quotes_an_error_code_is_not_a_mention(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_call("oracle_search", "tc1", query="pool errors"),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_search",
                content=json.dumps(
                    {"results": [{"content": "we saw ORA-04036 and DPY-4005 in May"}]}
                ),
                ts=101.0,
            )

        self.assertEqual(self._run(build)["gaps"], [])

    def test_failed_read_is_a_mention_not_a_lost_write(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_call("oracle_search", "tc1", query="pool errors"),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_search",
                content=_error(DPY_4005),
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual(
            [(g["level"], g["source"]) for g in report["gaps"]],
            [("LOW", "failure_mention")],
        )
        self.assertEqual(report["write_calls"]["total"], 0)

    def test_write_loss_note_on_a_read_reply_is_reported(self):
        note = (
            "Rows this session's memory provider writes in the background could not be stored. "
            "Counters since it started (not this call): write_drops background=4 lifecycle=1; "
            "write_failures=0."
        )
        self.assertIn(
            "Counters since it started (not this call): write_drops ",
            PLUGIN_SOURCE.read_text(encoding="utf-8"),
        )

        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_call("oracle_search", "tc1", query="q"),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_search",
                content=json.dumps({"results": [], "write_loss": note}),
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual(report["gaps"], [])
        self.assertEqual(
            [
                (n["session_id"], n["replies"], n["write_drops"], n["write_failures"])
                for n in report["write_loss_notes"]
            ],
            [("sess-1", 1, {"background": 4, "lifecycle": 1}, 0)],
        )
        text = self._text(build)
        self.assertIn("write-loss note was on 1 tool reply", text)
        self.assertIn("background=4", text)

    def test_calls_of_a_superseded_message_are_not_judged(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_hidden_1", content="c"
                ),
                ts=100.0,
                active=0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
                active=0,
            )

        report = self._run(build)
        self.assertEqual(report["write_calls"]["total"], 0)
        self.assertEqual([g for g in report["gaps"] if g["source"] == "tool_call"], [])

    def test_timeout_of_the_tool_call_is_a_failed_write(self):
        # The first text is the agent's own for a tool that ran out of time.
        for reply in (
            "Error executing tool 'oracle_add': timed out after 420.0s",
            "oracle_add timed out after 420.0s",
        ):
            with self.subTest(reply=reply):

                def build(conn, reply=reply):
                    _add_message(
                        conn,
                        mid=1,
                        tool_calls=_oracle_add_call(
                            "tc1", memory_id="fact_slow_1", content="c"
                        ),
                        ts=100.0,
                    )
                    _add_message(
                        conn,
                        mid=2,
                        role="tool",
                        tool_name="oracle_add",
                        content=reply,
                        ts=520.0,
                    )

                offline = self._run(build)
                self.assertEqual(
                    [(g["level"], g["memory_id"]) for g in offline["gaps"]],
                    [("CRITICAL", "fact_slow_1")],
                )
                self.assertIn("timeout", offline["gaps"][0]["failure_evidence"])
                # Whether the row landed is unknown until the database is asked.
                self.assertEqual(self._run(build, live={"fact_slow_1"})["gaps"], [])
                missing = self._run(build, live=set())
                self.assertIn(
                    "MISSING from Oracle (verified)", missing["gaps"][0]["status"]
                )

    def _good_then_failed(self, conn, fn="oracle_add"):
        _add_message(
            conn,
            mid=1,
            tool_calls=_oracle_add_call("tc1", memory_id="fact_twice_1", content="v1"),
            ts=100.0,
        )
        _add_message(
            conn,
            mid=2,
            role="tool",
            tool_name="oracle_add",
            content=_stored("fact_twice_1"),
            ts=101.0,
        )
        _add_message(
            conn,
            mid=3,
            tool_calls=_call(fn, "tc2", memory_id="fact_twice_1", content="v2"),
            ts=110.0,
        )
        _add_message(
            conn, mid=4, role="tool", tool_name=fn, content=_error(DPY_4005), ts=111.0
        )

    def test_row_present_with_a_failed_latest_write_may_hold_the_older_content(self):
        for fn in ("oracle_add", "oracle_update"):
            with self.subTest(fn=fn):
                report = self._run(
                    lambda conn, fn=fn: self._good_then_failed(conn, fn),
                    live={"fact_twice_1"},
                )
                self.assertEqual(
                    [(g["level"], g["memory_id"]) for g in report["gaps"]],
                    [("MEDIUM", "fact_twice_1")],
                )
                self.assertIn("older content", report["gaps"][0]["status"])
                self.assertEqual(report["recovery_plan"][0]["content"], "v2")

    def test_failed_update_of_a_present_row_is_a_gap_without_an_earlier_write(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_call(
                    "oracle_update", "tc1", memory_id="fact_upd_1", content="new text"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_update",
                content=_error(DPY_4005),
                ts=101.0,
            )

        report = self._run(build, live={"fact_upd_1"})
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("MEDIUM", "fact_upd_1")],
        )
        offline = self._run(build)
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in offline["gaps"]],
            [("HIGH", "fact_upd_1")],
        )

    def test_delete_that_reported_an_error_and_left_the_row_is_low(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_call("oracle_delete", "tc1", memory_id="fact_old_1"),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_delete",
                content=_error(DPY_4005),
                ts=101.0,
            )

        present = self._run(build, live={"fact_old_1"})
        self.assertEqual(
            [(g["level"], g["op_type"]) for g in present["gaps"]],
            [("LOW", "oracle_delete")],
        )
        self.assertIn("PRESENT", present["gaps"][0]["status"])
        self.assertEqual(self._run(build, live=set())["gaps"], [])

    def test_purge_that_reported_an_error_is_low(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call("tc1", memory_id="test/row_1", content="c"),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_stored("test/row_1"),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                tool_calls=_call("oracle_delete", "tc2", session_id="sess-1"),
                ts=110.0,
            )
            _add_message(
                conn,
                mid=4,
                role="tool",
                tool_name="oracle_delete",
                content=_error(DPY_4005),
                ts=111.0,
            )

        report = self._run(build, live={"test/row_1"})
        self.assertEqual(
            [(g["level"], g["op_type"], g["memory_id"]) for g in report["gaps"]],
            [("LOW", "oracle_delete", None)],
        )
        self.assertEqual(report["accounted_for"]["purged_with_session"], [])

    def test_dry_run_of_a_purge_removes_nothing(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call("tc1", memory_id="test/row_1", content="c"),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_stored("test/row_1"),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                tool_calls=_call(
                    "oracle_delete", "tc2", session_id="sess-1", dry_run=True
                ),
                ts=110.0,
            )
            _add_message(
                conn,
                mid=4,
                role="tool",
                tool_name="oracle_delete",
                content=json.dumps(
                    {"result": "dry_run", "session_id": "sess-1", "would_delete": 1}
                ),
                ts=111.0,
            )

        report = self._run(build, live=set())
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "test/row_1")],
        )

    def test_ids_beyond_the_cap_are_not_reported_missing(self):
        def build(conn):
            for n in range(3):
                _add_message(
                    conn,
                    mid=n * 2 + 1,
                    tool_calls=_oracle_add_call(
                        f"tc{n}", memory_id=f"fact_capped_{n}", content="c"
                    ),
                    ts=100.0 + n,
                )
                _add_message(
                    conn,
                    mid=n * 2 + 2,
                    role="tool",
                    tool_name="oracle_add",
                    content=_stored(f"fact_capped_{n}"),
                    ts=100.5 + n,
                )

        asked = []

        def fake_live_check(ids, args):
            asked.extend(ids[: args.max_live_checks])
            return {i: True for i in ids[: args.max_live_checks]}, None

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "state.db"
            conn = _make_state_db(str(db))
            build(conn)
            conn.close()
            out = Path(td) / "report.json"
            err = io.StringIO()
            with (
                patch.object(self.mod, "live_check", fake_live_check),
                contextlib.redirect_stderr(err),
            ):
                self.mod.main(
                    [
                        "--db",
                        str(db),
                        "--format",
                        "json",
                        "--output",
                        str(out),
                        "--check-live",
                        "--max-live-checks",
                        "2",
                    ]
                )
            report = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(asked, ["fact_capped_0", "fact_capped_1"])
        self.assertEqual(
            [(g["level"], g["memory_id"], g["status"]) for g in report["gaps"]],
            [("MEDIUM", "fact_capped_2", "Oracle check unavailable for this id")],
        )
        self.assertIn("--max-live-checks is 2", err.getvalue())


# The states of a messages row in a current Hermes store (its transcript is
# "active = 1 OR compacted = 1"): live; archived by a compaction or a prune,
# whose calls ran; removed by rewind, undo or replace.
LIVE = {"active": 1, "compacted": 0}
ARCHIVED = {"active": 0, "compacted": 1}
REMOVED = {"active": 0, "compacted": 0}

# What Hermes leaves in place of a tool result it shortened. The shapes are
# those of its context compressor; they are data here, not imported.
STUB_SIZE_ONLY = (
    "[oracle_add] memory_id=fact_long_1 content=the text of the fact (312 chars result)"
)
STUB_SHAPES = {
    "placeholder": "[Old tool output cleared to save context space]",
    "summary": STUB_SIZE_ONLY,
    "summary that quotes an error code": "[oracle_add] content=we saw ORA-04036 and DPY-4005 once (312 chars result)",
    "summary with a pointer to the saved original": STUB_SIZE_ONLY
    + " — full result: /srv/app/cache/pruned/local-0a1b_20261201T000000Z_oracle_add_1f.json",
    "long summary with a pointer": "[oracle_add] memory_id=fact_long_1 content="
    + "the text of the fact, " * 14
    + "(1,312 chars result) — full result: /srv/app/cache/pruned/local-"
    + "0a1b" * 12
    + "_20261201T000000Z_oracle_add_1f.json",
    "demoted at compaction": "[oracle_add output demoted at compaction — 1,812 chars preserved in session history. "
    "Recover with session_search(query=..., session_id='sess-1', role_filter='tool', "
    "detail='full')]",
    "duplicate": "[Duplicate tool output — same content as a more recent call]",
}
STUB_FAILED = (
    "[oracle_add] memory_id=fact_long_1 content=the text of the fact (298 chars result) "
    "FAILED: DPY-4005: timed out waiting for the connection pool to return a connect"
)
LONG_STORED = json.dumps(
    {
        "result": "Fact stored.",
        "memory_id": "fact_long_1",
        "upserted": False,
        "similar": [{"memory_id": f"fact_near_{n}", "score": 0.9} for n in range(8)],
    }
)


class TestArchivedRows(_AuditCase):
    """A compaction or a prune archives a row (active=0, compacted=1): its
    calls ran and its results are the real ones, so it is read. One call is
    judged once however many copies of its rows the store holds."""

    def _archived(self, build, *extra, **kw):
        return self._run(build, *extra, archive=True, **kw)

    def _one_write(
        self,
        conn,
        *,
        state,
        result,
        mid=1,
        ts=100.0,
        memory_id="fact_arch_1",
        uid=None,
        **more,
    ):
        """An oracle_add and its result, both in *state*."""
        uids = (
            {"message_uid": f"m-{uid}", "tool_call_uids": {f"tc-{mid}": f"u-{uid}"}}
            if uid
            else {}
        )
        _add_message(
            conn,
            mid=mid,
            tool_calls=_oracle_add_call(
                f"tc-{mid}", memory_id=memory_id, content="body"
            ),
            ts=ts,
            tool_call_id=None,
            **state,
            **uids,
            **more,
        )
        uids = {"message_uid": f"r-{uid}", "tool_call_uid": f"u-{uid}"} if uid else {}
        _add_message(
            conn,
            mid=mid + 1,
            role="tool",
            tool_name="oracle_add",
            tool_call_id=f"tc-{mid}",
            content=result,
            ts=ts + 1,
            **state,
            **uids,
        )

    def test_write_whose_call_and_error_result_are_archived_is_a_gap(self):
        report = self._archived(
            lambda conn: self._one_write(conn, state=ARCHIVED, result=_error(DPY_4005))
        )
        self.assertEqual(
            [(g["level"], g["memory_id"], g["call_count"]) for g in report["gaps"]],
            [("CRITICAL", "fact_arch_1", 1)],
        )
        self.assertIn("dpy-driver-error", report["gaps"][0]["failure_evidence"])
        self.assertEqual(report["recovery_plan"][0]["content"], "body")
        self.assertEqual(
            report["write_calls"],
            {"total": 1, "stored": 0, "failed": 1, "refused": 0, "no_result": 0},
        )
        rows = report["rows_read"]
        self.assertEqual(
            (rows["archive_flag"], rows["live"], rows["archived"], rows["removed"]),
            (True, 0, 2, 0),
        )
        self.assertEqual(rows["write_calls_archived_only"], 1)

    def test_archived_write_whose_result_is_success_is_not_a_gap(self):
        report = self._archived(
            lambda conn: self._one_write(
                conn, state=ARCHIVED, result=_stored("fact_arch_1")
            )
        )
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["verify_memory_ids"], ["fact_arch_1"])
        self.assertEqual(report["write_calls"]["stored"], 1)

    def test_archived_failed_write_without_memory_id_is_a_gap(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call("tc1", content="a fact with no id"),
                ts=100.0,
                **ARCHIVED,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                tool_call_id="tc1",
                content=_error(DPY_4005),
                ts=101.0,
                **ARCHIVED,
            )
            _add_message(
                conn,
                mid=3,
                role="user",
                content="[summary of the earlier conversation]",
                ts=500.0,
            )

        report = self._archived(build)
        self.assertEqual(
            [(g["level"], g["memory_id"], g["op_type"]) for g in report["gaps"]],
            [("CRITICAL", None, "oracle_add")],
        )

    def test_archived_failed_write_that_was_retried_live_is_not_a_gap(self):
        def build(conn):
            self._one_write(conn, state=ARCHIVED, result=_error(DPY_4005))
            self._one_write(
                conn, state=LIVE, result=_stored("fact_arch_1"), mid=10, ts=900.0
            )

        report = self._archived(build)
        self.assertEqual(report["gaps"], [])
        self.assertEqual(
            (report["write_calls"]["total"], report["write_calls"]["failed"]), (2, 1)
        )

    def test_call_present_live_and_archived_is_one_call_with_one_result(self):
        # The copy is recognised by the message uid, by the per-call uid, or by the
        # timestamp and tool call id the copy keeps.
        cases = {
            "message uid, per-call uid, timestamp": ({"uid": "a"}, 0.0),
            "uids only: the copy has a new timestamp": ({"uid": "a"}, 400.0),
            "timestamp and tool call id only": ({}, 0.0),
        }
        for name, (ids, shift) in cases.items():
            with self.subTest(identity=name):

                def build(conn, ids=ids, shift=shift):
                    self._one_write(
                        conn, state=ARCHIVED, result=_error(DPY_4005), **ids
                    )
                    _add_message(
                        conn, mid=5, role="user", content="[summary]", ts=300.0
                    )
                    conn.execute(
                        "INSERT INTO messages (id, session_id, role, tool_name, tool_calls, content,"
                        " timestamp, display_order, active, tool_call_id, compacted, message_uid,"
                        " tool_call_uids, tool_call_uid) SELECT id + 10, session_id, role, tool_name,"
                        " tool_calls, content, timestamp + ?, id + 10, 1, tool_call_id, 0, message_uid,"
                        " tool_call_uids, tool_call_uid FROM messages WHERE id IN (1, 2)",
                        (shift,),
                    )
                    conn.commit()

                report = self._archived(build)
                self.assertEqual(
                    [
                        (g["level"], g["memory_id"], g["call_count"])
                        for g in report["gaps"]
                    ],
                    [("CRITICAL", "fact_arch_1", 1)],
                )
                self.assertEqual(
                    report["write_calls"],
                    {
                        "total": 1,
                        "stored": 0,
                        "failed": 1,
                        "refused": 0,
                        "no_result": 0,
                    },
                )
                self.assertEqual(len(report["recovery_plan"]), 1)
                rows = report["rows_read"]
                self.assertEqual(
                    (rows["live"], rows["archived"], rows["copies_counted_once"]),
                    (3, 2, 2),
                )
                self.assertEqual(rows["write_calls_archived_only"], 0)

    def test_same_provider_call_id_in_two_messages_is_two_calls(self):
        # Hermes mints the same call id for an identical call: a retry is not a copy.
        for with_uids in (True, False):
            with self.subTest(with_uids=with_uids):

                def build(conn, with_uids=with_uids):
                    for n, (mid, ts, result) in enumerate(
                        (
                            (1, 100.0, _error(DPY_4005)),
                            (3, 200.0, _stored("fact_twice_9")),
                        )
                    ):
                        uids = (
                            {
                                "message_uid": f"m{n}",
                                "tool_call_uids": {"call_same": f"u{n}"},
                            }
                            if with_uids
                            else {}
                        )
                        _add_message(
                            conn,
                            mid=mid,
                            tool_calls=_oracle_add_call(
                                "call_same", memory_id="fact_twice_9", content="body"
                            ),
                            ts=ts,
                            **ARCHIVED,
                            **uids,
                        )
                        uids = (
                            {"message_uid": f"r{n}", "tool_call_uid": f"u{n}"}
                            if with_uids
                            else {}
                        )
                        _add_message(
                            conn,
                            mid=mid + 1,
                            role="tool",
                            tool_name="oracle_add",
                            tool_call_id="call_same",
                            content=result,
                            ts=ts + 1,
                            **ARCHIVED,
                            **uids,
                        )

                report = self._archived(build)
                self.assertEqual(
                    report["write_calls"],
                    {
                        "total": 2,
                        "stored": 1,
                        "failed": 1,
                        "refused": 0,
                        "no_result": 0,
                    },
                )
                self.assertEqual(report["gaps"], [])  # the retry was stored

    def test_rows_with_one_timestamp_and_other_call_ids_are_two_rows(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=json.dumps(
                    [
                        _tool_call(
                            "oracle_add", "tc1", memory_id="fact_first_1", content="one"
                        ),
                        _tool_call(
                            "oracle_add",
                            "tc2",
                            memory_id="fact_second_2",
                            content="two",
                        ),
                    ]
                ),
                ts=100.0,
                **ARCHIVED,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                tool_call_id="tc1",
                content=_stored("fact_first_1"),
                ts=101.0,
                **ARCHIVED,
            )
            _add_message(
                conn,
                mid=3,
                role="tool",
                tool_name="oracle_add",
                tool_call_id="tc2",
                content=_error(DPY_4005),
                ts=101.0,
                **ARCHIVED,
            )

        report = self._archived(build)
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "fact_second_2")],
        )
        self.assertEqual(report["rows_read"]["copies_counted_once"], 0)

    def test_result_is_matched_by_the_uid_of_its_call(self):
        # The results carry the uid of their call and no tool call id, and arrive in the other order.
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=json.dumps(
                    [
                        _tool_call(
                            "oracle_add", "tc1", memory_id="fact_first_1", content="one"
                        ),
                        _tool_call(
                            "oracle_add",
                            "tc2",
                            memory_id="fact_second_2",
                            content="two",
                        ),
                    ]
                ),
                ts=100.0,
                tool_call_uids={"tc1": "u1", "tc2": "u2"},
                **ARCHIVED,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
                tool_call_uid="u2",
                **ARCHIVED,
            )
            _add_message(
                conn,
                mid=3,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_first_1"),
                ts=102.0,
                tool_call_uid="u1",
                **ARCHIVED,
            )

        report = self._archived(build)
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "fact_second_2")],
        )
        self.assertEqual(report["verify_memory_ids"], ["fact_first_1"])

    def test_copy_under_a_bridge_call_id_is_known_by_its_uid(self):
        # A "call id|item id" pair: Hermes keys the uid by the part before the bar.
        def build(conn):
            for mid, ts, state, message_uid in (
                (1, 100.0, ARCHIVED, "m1"),
                (11, 700.0, LIVE, "m2"),
            ):
                _add_message(
                    conn,
                    mid=mid,
                    tool_calls=_oracle_add_call(
                        "call_9|item_4", memory_id="fact_bridge_1", content="c"
                    ),
                    ts=ts,
                    message_uid=message_uid,
                    tool_call_uids={"call_9": "u9"},
                    **state,
                )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                tool_call_id="call_9",
                content=_error(DPY_4005),
                ts=101.0,
                tool_call_uid="u9",
                **ARCHIVED,
            )

        report = self._archived(build)
        self.assertEqual(
            report["write_calls"],
            {"total": 1, "stored": 0, "failed": 1, "refused": 0, "no_result": 0},
        )
        self.assertEqual(
            [(g["memory_id"], g["call_count"]) for g in report["gaps"]],
            [("fact_bridge_1", 1)],
        )

    def test_one_call_id_named_twice_in_a_message_is_two_calls_with_their_own_uids(
        self,
    ):
        def build(conn):
            for n, (mid, ts, result) in enumerate(
                ((1, 100.0, _error(DPY_4005)), (3, 200.0, _stored("fact_same_1")))
            ):
                _add_message(
                    conn,
                    mid=mid,
                    tool_calls=_oracle_add_call(
                        "call_same", memory_id=f"fact_same_{n}", content="body"
                    ),
                    ts=ts,
                    message_uid=f"m{n}",
                    tool_call_uids={"call_same": f"u{n}"},
                    **ARCHIVED,
                )
                _add_message(
                    conn,
                    mid=mid + 1,
                    role="tool",
                    tool_name="oracle_add",
                    tool_call_id="call_same",
                    content=result,
                    ts=ts + 1,
                    message_uid=f"r{n}",
                    tool_call_uid=f"u{n}",
                    **ARCHIVED,
                )
            # the two messages folded into one live message: the id maps to one uid per occurrence
            _add_message(
                conn,
                mid=20,
                tool_calls=json.dumps(
                    [
                        _tool_call(
                            "oracle_add",
                            "call_same",
                            memory_id="fact_same_0",
                            content="body",
                        ),
                        _tool_call(
                            "oracle_add",
                            "call_same",
                            memory_id="fact_same_1",
                            content="body",
                        ),
                    ]
                ),
                ts=100.0,
                message_uid="m0",
                tool_call_uids={"call_same": ["u0", "u1"]},
            )

        report = self._archived(build)
        self.assertEqual(
            report["write_calls"],
            {"total": 2, "stored": 1, "failed": 1, "refused": 0, "no_result": 0},
        )
        self.assertEqual(
            [(g["memory_id"], g["call_count"]) for g in report["gaps"]],
            [("fact_same_0", 1)],
        )

    def test_removed_call_that_another_message_holds_is_not_counted_as_unjudged(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_moved_1", content="c"
                ),
                ts=100.0,
                message_uid="m1",
                tool_call_uids={"tc1": "u1"},
                **REMOVED,
            )
            _add_message(
                conn,
                mid=5,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_moved_1", content="c"
                ),
                ts=400.0,
                message_uid="m5",
                tool_call_uids={"tc1": "u1"},
            )
            _add_message(
                conn,
                mid=6,
                role="tool",
                tool_name="oracle_add",
                tool_call_id="tc1",
                content=_stored("fact_moved_1"),
                ts=401.0,
                tool_call_uid="u1",
            )

        report = self._archived(build)
        self.assertEqual(report["write_calls"]["total"], 1)
        self.assertEqual(
            report["rows_read"]["removed_write_calls"],
            {"not_judged": 0, "copies_of_judged_calls": 1},
        )

    def test_calls_of_two_archived_messages_folded_into_one_live_message_are_two_calls(
        self,
    ):
        def build(conn):
            for n, (mid, ts) in enumerate(((1, 100.0), (3, 200.0))):
                _add_message(
                    conn,
                    mid=mid,
                    tool_calls=_oracle_add_call(
                        f"tc{n}", memory_id=f"fact_fold_{n}", content="body"
                    ),
                    ts=ts,
                    message_uid=f"m{n}",
                    tool_call_uids={f"tc{n}": f"u{n}"},
                    **ARCHIVED,
                )
                _add_message(
                    conn,
                    mid=mid + 1,
                    role="tool",
                    tool_name="oracle_add",
                    tool_call_id=f"tc{n}",
                    content=_error(DPY_4005),
                    ts=ts + 1,
                    message_uid=f"r{n}",
                    tool_call_uid=f"u{n}",
                    **ARCHIVED,
                )
            # one live message that holds both calls and keeps the first message's uid
            _add_message(
                conn,
                mid=20,
                tool_calls=json.dumps(
                    [
                        _tool_call(
                            "oracle_add", "tc0", memory_id="fact_fold_0", content="body"
                        ),
                        _tool_call(
                            "oracle_add", "tc1", memory_id="fact_fold_1", content="body"
                        ),
                    ]
                ),
                ts=100.0,
                message_uid="m0",
                tool_call_uids={"tc0": "u0", "tc1": "u1"},
            )

        report = self._archived(build)
        self.assertEqual(report["write_calls"]["total"], 2)
        self.assertEqual(
            sorted((g["memory_id"], g["call_count"]) for g in report["gaps"]),
            [("fact_fold_0", 1), ("fact_fold_1", 1)],
        )

    def _stub_and_original(
        self, conn, *, stub, original, with_uids=True, call_ids=True
    ):
        """An in-place prune: the live result row holds the stub, and a newer
        archived row with the same timestamp holds what the tool returned."""
        call_id = "tc1" if call_ids else None
        uid = {"message_uid": "r1", "tool_call_uid": "u1"} if with_uids else {}
        _add_message(
            conn,
            mid=1,
            tool_calls=json.dumps(
                [
                    {
                        "id": call_id,
                        "function": {
                            "name": "oracle_add",
                            "arguments": json.dumps(
                                {
                                    "memory_id": "fact_long_1",
                                    "content": "the text of the fact",
                                }
                            ),
                        },
                    }
                ]
            ),
            ts=100.0,
            **(
                {"message_uid": "m1", "tool_call_uids": {"tc1": "u1"}}
                if with_uids and call_ids
                else {}
            ),
        )
        _add_message(
            conn,
            mid=2,
            role="tool",
            tool_name="oracle_add",
            tool_call_id=call_id,
            content=stub,
            ts=101.0,
            **LIVE,
            **uid,
        )
        if original is not None:
            _add_message(
                conn,
                mid=9,
                role="tool",
                tool_name="oracle_add",
                tool_call_id=call_id,
                content=original,
                ts=101.0,
                **ARCHIVED,
                **uid,
            )

    def test_live_stub_with_archived_original_error_is_a_gap(self):
        for name, kw in (
            ("uids", {}),
            ("no uids: timestamp and tool call id", {"with_uids": False}),
            ("no tool call id: message uid", {"call_ids": False}),
        ):
            with self.subTest(identity=name):
                report = self._archived(
                    lambda conn, kw=kw: self._stub_and_original(
                        conn, stub=STUB_SIZE_ONLY, original=_error(DPY_4005), **kw
                    )
                )
                self.assertEqual(
                    [(g["level"], g["memory_id"], g["source"]) for g in report["gaps"]],
                    [("CRITICAL", "fact_long_1", "tool_call")],
                )
                self.assertIn("dpy-driver-error", report["gaps"][0]["failure_evidence"])
                self.assertEqual(
                    report["rows_read"]["pruned_results"],
                    {"judged_by_original": 1, "stub_only": 0},
                )

    def test_original_that_names_a_size_is_not_taken_for_a_stub(self):
        # Only text in Hermes' bracket form is a stub: the tool's own JSON reply never is.
        original = _error(
            "ORA-12899: value too large for column CONTENT (actual: 4,200 chars)"
        )
        report = self._archived(
            lambda conn: self._stub_and_original(
                conn, stub=STUB_SIZE_ONLY, original=original
            )
        )
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "fact_long_1")],
        )
        self.assertIn("ora-error", report["gaps"][0]["failure_evidence"])

    def test_live_stub_with_archived_original_success_is_stored(self):
        report = self._archived(
            lambda conn: self._stub_and_original(
                conn, stub=STUB_FAILED.replace("FAILED", "was"), original=LONG_STORED
            )
        )
        self.assertEqual(report["gaps"], [])
        self.assertEqual(
            report["write_calls"],
            {"total": 1, "stored": 1, "failed": 0, "refused": 0, "no_result": 0},
        )

    def test_original_wins_whichever_row_comes_first(self):
        # A compaction's copy: the archived original has the lower row id. The two rows are
        # tied by their message uid, or only by the tool call id they answer.
        for name, uid, order in (
            ("one message, original first", {"message_uid": "r1"}, (2, 8)),
            ("two rows, original first", {}, (2, 8)),
            ("two rows, stub first", {}, (8, 2)),
        ):
            with self.subTest(case=name):

                def build(conn, uid=uid, order=order):
                    _add_message(
                        conn,
                        mid=1,
                        tool_calls=_oracle_add_call(
                            "tc1", memory_id="fact_long_1", content="c"
                        ),
                        ts=100.0,
                        **ARCHIVED,
                    )
                    _add_message(
                        conn,
                        mid=order[0],
                        role="tool",
                        tool_name="oracle_add",
                        tool_call_id="tc1",
                        content=_error(DPY_4005),
                        ts=101.0 + order[0],
                        **ARCHIVED,
                        **uid,
                    )
                    _add_message(
                        conn,
                        mid=order[1],
                        role="tool",
                        tool_name="oracle_add",
                        tool_call_id="tc1",
                        content=STUB_SIZE_ONLY,
                        ts=101.0 + order[1],
                        **LIVE,
                        **uid,
                    )

                report = self._archived(build)
                self.assertEqual(
                    [(g["level"], g["memory_id"], g["source"]) for g in report["gaps"]],
                    [("CRITICAL", "fact_long_1", "tool_call")],
                )
                self.assertEqual(report["write_calls"]["failed"], 1)

    def test_second_answer_to_an_answered_call_is_left_alone(self):
        # Not a copy and not a stub: the first answer stands, and the other row is a mention.
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_kept_1", content="c"
                ),
                ts=100.0,
                **ARCHIVED,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                tool_call_id="tc1",
                content=_stored("fact_kept_1"),
                ts=101.0,
                **ARCHIVED,
            )
            _add_message(
                conn,
                mid=3,
                role="tool",
                tool_name="oracle_add",
                tool_call_id="tc1",
                content=_error(DPY_4005),
                ts=9000.0,
            )

        report = self._archived(build)
        self.assertEqual(
            report["write_calls"],
            {"total": 1, "stored": 1, "failed": 0, "refused": 0, "no_result": 0},
        )
        self.assertEqual(
            [(g["level"], g["source"]) for g in report["gaps"]],
            [("LOW", "failure_mention")],
        )

    def test_live_stub_alone_is_unknown(self):
        for name, stub in STUB_SHAPES.items():
            with self.subTest(stub=name):
                report = self._archived(
                    lambda conn, stub=stub: self._stub_and_original(
                        conn, stub=stub, original=None
                    )
                )
                self.assertEqual(report["gaps"], [])
                self.assertEqual(report["recovery_plan"], [])
                self.assertEqual(
                    report["write_calls"],
                    {
                        "total": 1,
                        "stored": 0,
                        "failed": 0,
                        "refused": 0,
                        "no_result": 1,
                    },
                )
                self.assertEqual(report["verify_memory_ids"], ["fact_long_1"])
                self.assertEqual(
                    report["rows_read"]["pruned_results"],
                    {"judged_by_original": 0, "stub_only": 1},
                )

    def test_stub_is_unknown_in_a_store_without_the_archive_flag_too(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_long_1", content="c"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=STUB_SIZE_ONLY,
                ts=101.0,
            )

        report = self._run(build)
        self.assertEqual(report["write_calls"]["no_result"], 1)
        self.assertEqual(report["gaps"], [])

    def test_stub_that_states_the_failure_is_an_error(self):
        # The stub itself carries the outcome of a failed call.
        cases = {
            "FAILED with the error": (STUB_FAILED, "dpy-driver-error"),
            "FAILED and a pointer": (
                STUB_FAILED
                + " — full result: /srv/app/cache/pruned/local-0a_oracle_add_1.json",
                "dpy-driver-error",
            ),
            "FAILED without a message": (
                "[oracle_add] memory_id=fact_long_1 (212 chars result) FAILED",
                "tool-error",
            ),
            "blocked, not run": ("[oracle_add] BLOCKED, not run", "tool-error"),
        }
        for name, (stub, label) in cases.items():
            with self.subTest(stub=name):
                report = self._archived(
                    lambda conn, stub=stub: self._stub_and_original(
                        conn, stub=stub, original=None
                    )
                )
                self.assertEqual(
                    [(g["level"], g["memory_id"]) for g in report["gaps"]],
                    [("CRITICAL", "fact_long_1")],
                )
                self.assertIn(label, report["gaps"][0]["failure_evidence"])
                self.assertIn("result-pruned", report["gaps"][0]["failure_evidence"])
                self.assertEqual(report["write_calls"]["failed"], 1)

    def test_text_in_brackets_that_is_no_stub_is_judged_as_before(self):
        for text, outcome in (
            ("[note] stored without trouble", "stored"),
            ("[oracle_add] took 4 chars) of padding " + "x" * 500, "stored"),
        ):
            with self.subTest(text=text[:30]):
                report = self._archived(
                    lambda conn, text=text: self._stub_and_original(
                        conn, stub=text, original=None
                    )
                )
                self.assertEqual(report["write_calls"][outcome], 1)

    def test_rewound_write_is_not_judged_and_is_counted(self):
        for archive in (True, False):
            with self.subTest(archive_flag=archive):

                def build(conn, archive=archive):
                    state = REMOVED if archive else {"active": 0}
                    _add_message(
                        conn,
                        mid=1,
                        tool_calls=_oracle_add_call(
                            "tc1", memory_id="fact_undone_1", content="body"
                        ),
                        ts=100.0,
                        **state,
                    )
                    _add_message(
                        conn,
                        mid=2,
                        role="tool",
                        tool_name="oracle_add",
                        content=_stored("fact_undone_1"),
                        ts=101.0,
                        **state,
                    )
                    _add_message(
                        conn, mid=3, role="user", content="hello again", ts=200.0
                    )

                report = self._run(build, archive=archive)
                self.assertEqual(report["gaps"], [])
                self.assertEqual(report["verify_memory_ids"], [])
                self.assertEqual(report["write_calls"]["total"], 0)
                rows = report["rows_read"]
                self.assertEqual(
                    (rows["archive_flag"], rows["live"], rows["removed"]),
                    (archive, 1, 2),
                )
                self.assertEqual(
                    rows["removed_write_calls"],
                    {"not_judged": 1, "copies_of_judged_calls": 0},
                )
                text = self._text(build, archive=archive)
                self.assertIn("Not judged: 1 oracle write call", text)
                self.assertIn("may have run", text)

    def test_removed_original_of_a_carried_copy_is_judged_through_its_copy(self):
        # A compaction carries the newest rows forward: the copy is live and
        # the original takes the flags of a removed row.
        for with_uids in (True, False):
            with self.subTest(with_uids=with_uids):

                def build(conn, with_uids=with_uids):
                    ids = {"uid": "a"} if with_uids else {}
                    self._one_write(conn, state=REMOVED, result=_error(DPY_4005), **ids)
                    self._one_write(
                        conn, state=LIVE, result=_error(DPY_4005), mid=11, **ids
                    )
                    conn.execute(
                        "UPDATE messages SET tool_call_id = 'tc-1' WHERE id = 12"
                    )
                    conn.execute(
                        "UPDATE messages SET tool_calls = (SELECT tool_calls FROM messages WHERE id = 1),"
                        " tool_call_uids = (SELECT tool_call_uids FROM messages WHERE id = 1)"
                        " WHERE id = 11"
                    )
                    conn.commit()

                report = self._archived(build)
                self.assertEqual(
                    [(g["memory_id"], g["call_count"]) for g in report["gaps"]],
                    [("fact_arch_1", 1)],
                )
                self.assertEqual(report["write_calls"]["total"], 1)
                self.assertEqual(
                    report["rows_read"]["removed_write_calls"],
                    {"not_judged": 0, "copies_of_judged_calls": 1},
                )
                self.assertNotIn("Not judged: 1", self._text(build, archive=True))

    def test_order_rule_holds_when_an_archived_original_sits_between_live_results(self):
        # No tool call ids: the second of two results must still go to the second call.
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=json.dumps(
                    [
                        {
                            "function": {
                                "name": "oracle_add",
                                "arguments": json.dumps(
                                    {"memory_id": "fact_first_1", "content": "one"}
                                ),
                            }
                        },
                        {
                            "function": {
                                "name": "oracle_add",
                                "arguments": json.dumps(
                                    {"memory_id": "fact_second_2", "content": "two"}
                                ),
                            }
                        },
                    ]
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=STUB_SIZE_ONLY,
                ts=101.0,
                message_uid="r1",
                **LIVE,
            )
            _add_message(
                conn,
                mid=3,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_second_2"),
                ts=102.0,
                **LIVE,
            )
            # the archived original of the first result: written last, same timestamp as its stub
            _add_message(
                conn,
                mid=9,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
                message_uid="r1",
                **ARCHIVED,
            )

        report = self._archived(build)
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "fact_first_1")],
        )
        self.assertEqual(report["verify_memory_ids"], ["fact_second_2"])

    def test_archived_and_live_rows_are_judged_in_the_order_of_the_conversation(self):
        def build(conn):
            # summarized away, then the summary, then a carried copy that keeps its older timestamp
            _add_message(
                conn,
                mid=1,
                tool_calls=json.dumps(
                    [
                        {
                            "function": {
                                "name": "oracle_add",
                                "arguments": json.dumps(
                                    {"memory_id": "fact_old_1", "content": "one"}
                                ),
                            }
                        }
                    ]
                ),
                ts=100.0,
                **ARCHIVED,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
                **ARCHIVED,
            )
            _add_message(
                conn,
                mid=3,
                tool_calls=json.dumps(
                    [
                        {
                            "function": {
                                "name": "oracle_add",
                                "arguments": json.dumps(
                                    {"memory_id": "fact_tail_2", "content": "two"}
                                ),
                            }
                        }
                    ]
                ),
                ts=110.0,
                **REMOVED,
            )
            _add_message(
                conn,
                mid=4,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_tail_2"),
                ts=111.0,
                **REMOVED,
            )
            _add_message(conn, mid=50, role="user", content="[summary]", ts=900.0)
            _add_message(
                conn,
                mid=51,
                tool_calls=json.dumps(
                    [
                        {
                            "function": {
                                "name": "oracle_add",
                                "arguments": json.dumps(
                                    {"memory_id": "fact_tail_2", "content": "two"}
                                ),
                            }
                        }
                    ]
                ),
                ts=110.0,
            )
            _add_message(
                conn,
                mid=52,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_tail_2"),
                ts=111.0,
            )

        report = self._archived(build)
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "fact_old_1")],
        )
        self.assertEqual(report["verify_memory_ids"], ["fact_tail_2"])
        self.assertEqual(report["write_calls"]["total"], 2)

    def test_archived_result_is_never_matched_across_sessions(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                session="sess-a",
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_in_a_1", content="a"
                ),
                ts=100.0,
                **ARCHIVED,
            )
            _add_message(
                conn,
                mid=2,
                session="sess-b",
                role="tool",
                tool_name="oracle_add",
                tool_call_id="tc1",
                content=_error(DPY_4005),
                ts=101.0,
                tool_call_uid="u1",
                **ARCHIVED,
            )
            conn.execute(
                "UPDATE messages SET tool_call_uids = ? WHERE id = 1",
                (json.dumps({"tc1": "u1"}),),
            )
            conn.commit()

        report = self._archived(build, sessions=[("sess-a", "tui"), ("sess-b", "tui")])
        self.assertEqual([g for g in report["gaps"] if g["source"] == "tool_call"], [])
        self.assertEqual(report["verify_memory_ids"], ["fact_in_a_1"])

    def test_copy_of_a_message_is_one_mention(self):
        def build(conn):
            for mid, state in ((1, ARCHIVED), (7, LIVE)):
                _add_message(
                    conn,
                    mid=mid,
                    role="user",
                    content="we hit ORA-04036 during a big sort",
                    ts=100.0,
                    message_uid="q1",
                    **state,
                )
                _add_message(
                    conn,
                    mid=mid + 1,
                    content='I meant to run oracle_add(memory_id="fact_quoted_1",'
                    ' content="x") then.',
                    ts=101.0,
                    message_uid="q2",
                    **state,
                )

        report = self._archived(build)
        self.assertEqual(
            sorted((g["level"], g["source"], g["call_count"]) for g in report["gaps"]),
            [("LOW", "failure_mention", 1), ("MEDIUM", "prose_mention", 1)],
        )

    def test_no_row_of_a_judged_result_is_a_loose_mention(self):
        # Neither the stub, which quotes the arguments, nor the original that decided.
        report = self._archived(
            lambda conn: self._stub_and_original(
                conn,
                stub=STUB_SHAPES["summary that quotes an error code"],
                original=json.dumps(
                    {
                        "result": "Fact stored.",
                        "memory_id": "fact_long_1",
                        "note": "an earlier ORA-04036 is in the similar row",
                    }
                ),
            )
        )
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["write_calls"]["stored"], 1)

    def test_pruned_result_of_a_read_is_not_a_mention(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_call("oracle_search", "tc1", query="ORA-04036 in May"),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_search",
                tool_call_id="tc1",
                content="[oracle_search] query=ORA-04036 in May (5,120 chars result)",
                ts=101.0,
            )

        self.assertEqual(self._archived(build)["gaps"], [])

    def test_text_report_says_which_rows_were_read(self):
        def build(conn):
            self._one_write(conn, state=ARCHIVED, result=_error(DPY_4005))
            _add_message(conn, mid=5, role="user", content="[summary]", ts=300.0)

        text = self._text(build, archive=True)
        self.assertIn("Rows read: 1 live, 2 archived by a compaction or a prune", text)
        self.assertIn("Not judged: 0 oracle write call", text)
        older = self._text(
            lambda conn: _add_message(
                conn, mid=1, role="user", content="hello", ts=100.0
            )
        )
        self.assertIn("no archive flag", older)

    def _mixed_history(self, conn):
        """One case of each kind the earlier tests judge, all rows live."""
        _add_message(
            conn,
            mid=1,
            tool_calls=_oracle_add_call("a1", memory_id="fact_lost_1", content="one"),
            ts=100.0,
        )
        _add_message(
            conn,
            mid=2,
            role="tool",
            tool_name="oracle_add",
            content=_error(DPY_4005),
            ts=101.0,
        )
        _add_message(
            conn,
            mid=3,
            tool_calls=_oracle_add_call("a2", memory_id="fact_kept_2", content="two"),
            ts=110.0,
        )
        _add_message(
            conn,
            mid=4,
            role="tool",
            tool_name="oracle_add",
            content=_stored("fact_kept_2"),
            ts=111.0,
        )
        _add_message(
            conn,
            mid=5,
            tool_calls=_oracle_add_call("a3", content="a fact with no id"),
            ts=120.0,
        )
        _add_message(
            conn,
            mid=6,
            role="tool",
            tool_name="oracle_add",
            content=_error(DPY_4005),
            ts=121.0,
        )
        _add_message(
            conn,
            mid=7,
            tool_calls=_call("oracle_delete", "a4", memory_id="fact_old_4"),
            ts=130.0,
        )
        _add_message(
            conn,
            mid=8,
            role="tool",
            tool_name="oracle_delete",
            content=json.dumps({"result": "deleted", "memory_id": "fact_old_4"}),
            ts=131.0,
        )
        _add_message(
            conn,
            mid=9,
            tool_calls=_oracle_add_call("a5", memory_id="skill:my-notes", content="c"),
            ts=140.0,
        )
        _add_message(
            conn,
            mid=10,
            role="tool",
            tool_name="oracle_add",
            content=_error(
                "memory_id prefix 'skill:' is reserved for the skill corpus (written by oracle_sync_skills)"
            ),
            ts=141.0,
        )
        _add_message(
            conn,
            mid=11,
            tool_calls=json.dumps(
                [
                    _tool_call(
                        "oracle_add", "a6", memory_id="fact_pair_6", content="six"
                    ),
                    _tool_call("oracle_chunk", "a7", content="word " * 40),
                ]
            ),
            ts=150.0,
        )
        _add_message(
            conn,
            mid=12,
            role="tool",
            tool_name="oracle_add",
            content=_stored("fact_pair_6"),
            ts=151.0,
        )
        _add_message(
            conn,
            mid=13,
            role="tool",
            tool_name="oracle_chunk",
            content=_error(DPY_4005),
            ts=152.0,
        )
        _add_message(
            conn,
            mid=14,
            role="user",
            content="what does ORA-04036 mean in general?",
            ts=9000.0,
        )
        _add_message(
            conn,
            mid=15,
            content='oracle_add(memory_id="fact_prose_9", content="x") was planned',
            ts=9100.0,
        )
        _add_message(
            conn,
            mid=16,
            tool_calls=_oracle_add_call("a8", memory_id="fact_hidden_8", content="h"),
            ts=9200.0,
            active=0,
        )

    def test_store_without_the_archive_flag_gives_the_same_judgement(self):
        old = self._run(self._mixed_history)
        new = self._run(self._mixed_history, archive=True)
        self.assertGreaterEqual(len(old["gaps"]), 5)
        for key in (
            "gaps",
            "recovery_plan",
            "verify_memory_ids",
            "verify_absent_ids",
            "write_calls",
            "refused_writes",
            "accounted_for",
            "summary",
        ):
            self.assertEqual(old[key], new[key], key)
        self.assertEqual(
            (old["rows_read"]["archive_flag"], new["rows_read"]["archive_flag"]),
            (False, True),
        )
        for rows in (old["rows_read"], new["rows_read"]):
            self.assertEqual(
                (rows["live"], rows["archived"], rows["removed"]), (15, 0, 1)
            )
            self.assertEqual(
                rows["removed_write_calls"],
                {"not_judged": 1, "copies_of_judged_calls": 0},
            )

    def test_rows_without_a_tool_call_id_are_not_tied_by_their_timestamp(self):
        # A timestamp alone is no identity: two results that share one are two results.
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=json.dumps(
                    [
                        {
                            "function": {
                                "name": "oracle_add",
                                "arguments": json.dumps(
                                    {"memory_id": "fact_first_1", "content": "one"}
                                ),
                            }
                        },
                        {
                            "function": {
                                "name": "oracle_add",
                                "arguments": json.dumps(
                                    {"memory_id": "fact_second_2", "content": "two"}
                                ),
                            }
                        },
                    ]
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_stored("fact_first_1"),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
            )

        for archive in (True, False):
            with self.subTest(archive_flag=archive):
                report = self._run(build, archive=archive)
                self.assertEqual(
                    [(g["level"], g["memory_id"]) for g in report["gaps"]],
                    [("CRITICAL", "fact_second_2")],
                )

    def test_rows_are_not_folded_in_a_store_without_the_archive_flag(self):
        # An older store holds no copies: two rows with one timestamp and one tool call id
        # are read as before, the first as the answer and the second as a mention.
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_kept_1", content="c"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                tool_call_id="tc1",
                content=_stored("fact_kept_1"),
                ts=9000.0,
            )
            _add_message(
                conn,
                mid=3,
                role="tool",
                tool_name="oracle_add",
                tool_call_id="tc1",
                content=_error(DPY_4005),
                ts=9000.0,
            )

        report = self._run(build, with_ids=True)
        self.assertEqual(
            [(g["level"], g["source"]) for g in report["gaps"]],
            [("LOW", "failure_mention")],
        )
        self.assertEqual(report["rows_read"]["copies_counted_once"], 0)
        folded = self._run(build, archive=True)
        self.assertEqual(folded["gaps"], [])
        self.assertEqual(folded["rows_read"]["copies_counted_once"], 1)


class TestOutcomeNotShown(_AuditCase):
    """Only a write whose own result is success clears a failure before it.
    A retry whose outcome the store does not show (no result recorded, an
    empty one, a stub with no original) clears nothing, and a write without a
    memory_id that has no shown outcome is reported: there is no id to verify."""

    BODY = "a fact with no id"
    STUB = "[oracle_add] content=a fact with no id (312 chars result)"
    REFUSED = "Oracle memory refused this call: the session's memory scope was bound for a different caller"

    def _history(self, conn, *steps, memory_id=None, fn="oracle_add"):
        """steps: (content, result) per call, oldest first; result None = no
        result recorded. With memory_id every call names that id."""
        self.assertIn(
            "Oracle memory refused this call", PLUGIN_SOURCE.read_text(encoding="utf-8")
        )
        for n, (content, result) in enumerate(steps):
            args = {
                "content": content,
                **({"memory_id": memory_id} if memory_id else {}),
            }
            _add_message(
                conn,
                mid=n * 2 + 1,
                tool_calls=_call(fn, f"tc{n}", **args),
                ts=100.0 + n * 10,
            )
            if result is not None:
                _add_message(
                    conn,
                    mid=n * 2 + 2,
                    role="tool",
                    tool_name=fn,
                    content=result,
                    ts=101.0 + n * 10,
                )

    def _report(self, *steps, **kw):
        live = kw.pop("live", None)
        return self._run(lambda conn: self._history(conn, *steps, **kw), live=live)

    def _unavailable(self, *steps, **kw):
        """The live check ran and decided no id."""
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "state.db"
            conn = _make_state_db(str(db))
            self._history(conn, *steps, **kw)
            conn.close()
            out = Path(td) / "report.json"
            with (
                patch.object(self.mod, "live_check", lambda ids, args: ({}, None)),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                self.mod.main(
                    [
                        "--db",
                        str(db),
                        "--format",
                        "json",
                        "--output",
                        str(out),
                        "--check-live",
                    ]
                )
            return json.loads(out.read_text(encoding="utf-8"))

    # -- writes without a memory_id ------------------------------------------------

    def test_failed_write_then_retry_with_a_stub_only_result_is_a_gap_and_an_unknown(
        self,
    ):
        report = self._report((self.BODY, _error(DPY_4005)), (self.BODY, self.STUB))
        self.assertEqual(
            [
                (g["level"], g["memory_id"], g["op_type"], g["call_count"])
                for g in report["gaps"]
            ],
            [("CRITICAL", None, "oracle_add", 1), ("MEDIUM", None, "oracle_add", 1)],
        )
        failed, unknown = report["gaps"]
        self.assertIn("dpy-driver-error", failed["failure_evidence"])
        self.assertIn("reports an error", failed["status"])
        self.assertEqual(unknown["failure_evidence"], [])
        self.assertIn("Outcome not shown", unknown["status"])
        self.assertIn("pruned to a stub", unknown["status"])
        self.assertIn("no memory_id, so presence cannot be checked", unknown["status"])
        self.assertEqual(
            report["write_calls"],
            {"total": 2, "stored": 0, "failed": 1, "refused": 0, "no_result": 1},
        )
        # the content is planned once: the failed call's entry carries it
        self.assertEqual(
            [(p["gap_level"], p["content"]) for p in report["recovery_plan"]],
            [("CRITICAL", self.BODY)],
        )

    def test_retry_without_a_recorded_result_does_not_clear_the_failure(self):
        for name, steps in (
            ("failure first", ((self.BODY, _error(DPY_4005)), (self.BODY, None))),
            ("failure last", ((self.BODY, None), (self.BODY, _error(DPY_4005)))),
        ):
            with self.subTest(order=name):
                report = self._report(*steps)
                self.assertEqual(
                    [g["level"] for g in report["gaps"]], ["CRITICAL", "MEDIUM"]
                )
                self.assertEqual(len(report["recovery_plan"]), 1)

    def test_failed_write_then_refused_retry_is_a_gap_and_a_refusal(self):
        report = self._report(
            (self.BODY, _error(DPY_4005)), (self.BODY, _error(self.REFUSED))
        )
        self.assertEqual(
            [(g["level"], g["memory_id"], g["call_count"]) for g in report["gaps"]],
            [("CRITICAL", None, 1)],
        )
        self.assertEqual(
            [
                (r["op_type"], r["refusal"], r["call_count"])
                for r in report["refused_writes"]
            ],
            [("oracle_add", "scope-caller-mismatch", 1)],
        )
        self.assertEqual(
            report["write_calls"],
            {"total": 2, "stored": 0, "failed": 1, "refused": 1, "no_result": 0},
        )

    def test_only_a_later_success_clears_what_came_before_it(self):
        for name, steps in (
            (
                "error, success",
                (
                    (self.BODY, _error(DPY_4005)),
                    (self.BODY, _stored("fact_0011223344556677")),
                ),
            ),
            (
                "error, no result, success",
                (
                    (self.BODY, _error(DPY_4005)),
                    (self.BODY, None),
                    (self.BODY, _stored("fact_0011223344556677")),
                ),
            ),
            (
                "no result, success",
                ((self.BODY, None), (self.BODY, _stored("fact_0011223344556677"))),
            ),
        ):
            with self.subTest(history=name):
                report = self._report(*steps)
                self.assertEqual(report["gaps"], [])
                self.assertEqual(report["recovery_plan"], [])

    def test_single_write_without_a_shown_outcome_is_surfaced_as_unknown(self):
        cases = {
            "no result recorded": (None, "no tool result is recorded"),
            "an empty result": ("  ", "no tool result is recorded"),
            "a stub-only result": (self.STUB, "pruned to a stub"),
        }
        for name, (result, wording) in cases.items():
            with self.subTest(result=name):
                report = self._report((self.BODY, result))
                self.assertEqual(
                    [
                        (g["level"], g["memory_id"], g["op_type"], g["source"])
                        for g in report["gaps"]
                    ],
                    [("MEDIUM", None, "oracle_add", "tool_call")],
                )
                gap = report["gaps"][0]
                self.assertIn("Outcome not shown", gap["status"])
                self.assertIn(wording, gap["status"])
                self.assertIn(
                    "no memory_id, so presence cannot be checked", gap["status"]
                )
                self.assertNotIn("error", gap["status"])
                self.assertEqual(gap["failure_evidence"], [])
                self.assertNotIn("outcome_unknown", gap)
                # not failed and not stored
                self.assertEqual(
                    report["write_calls"],
                    {
                        "total": 1,
                        "stored": 0,
                        "failed": 0,
                        "refused": 0,
                        "no_result": 1,
                    },
                )
                self.assertNotIn("CRITICAL", report["summary"])
                self.assertEqual(report["verify_memory_ids"], [])
                # planned like an id-keyed write that could not be checked, with a word on the risk
                self.assertEqual(
                    [
                        (p["action"], p["memory_id"], p["content"])
                        for p in report["recovery_plan"]
                    ],
                    [("oracle_add", None, self.BODY)],
                )
                self.assertIn(
                    "may have been stored", report["recovery_plan"][0]["note"]
                )

    def test_text_report_names_the_write_without_a_shown_outcome(self):
        text = self._text(lambda conn: self._history(conn, (self.BODY, None)))
        self.assertIn("[MEDIUM] Gap #1", text)
        self.assertIn("Outcome not shown", text)
        self.assertIn("may have been stored", text)
        self.assertNotIn(self.BODY, text)

    def test_unknown_write_of_content_that_is_shown_stored_is_not_reported(self):
        for name, steps in (
            (
                "stored first",
                ((self.BODY, _stored("fact_0011223344556677")), (self.BODY, None)),
            ),
            (
                "stored first, stub later",
                ((self.BODY, _stored("fact_0011223344556677")), (self.BODY, self.STUB)),
            ),
        ):
            with self.subTest(history=name):
                report = self._report(*steps)
                self.assertEqual(report["gaps"], [])
                self.assertEqual(report["recovery_plan"], [])

    def test_stored_write_of_other_content_does_not_cover_an_unknown_one(self):
        report = self._report(
            ("another fact", _stored("fact_0011223344556677")), (self.BODY, None)
        )
        self.assertEqual(
            [(g["level"], g["content_chars"]) for g in report["gaps"]],
            [("MEDIUM", len(self.BODY))],
        )

    def test_unknown_writes_of_one_content_are_one_entry(self):
        report = self._report((self.BODY, None), (self.BODY, self.STUB))
        self.assertEqual(
            [(g["level"], g["call_count"]) for g in report["gaps"]], [("MEDIUM", 2)]
        )
        self.assertIn(
            "pruned to a stub", report["gaps"][0]["status"]
        )  # the latest call's reason
        self.assertEqual(len(report["recovery_plan"]), 1)

    def test_document_without_a_shown_outcome_is_planned_as_oracle_chunk(self):
        doc = "word " * 300
        report = self._report((doc, None), fn="oracle_chunk")
        self.assertEqual(
            [(g["level"], g["op_type"]) for g in report["gaps"]],
            [("MEDIUM", "oracle_chunk")],
        )
        plan = report["recovery_plan"][0]
        self.assertEqual(
            (plan["action"], plan["content"]), ("oracle_chunk", doc.strip())
        )
        self.assertIn("may have been stored", plan["note"])

    def test_document_from_a_file_without_a_shown_outcome_keeps_both_notes(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_call("oracle_chunk", "tc1", file_path="notes/export.json"),
                ts=100.0,
            )

        plan = self._run(build)["recovery_plan"][0]
        self.assertEqual(
            (plan["action"], plan["file_path"]), ("oracle_chunk", "notes/export.json")
        )
        self.assertIn("not in the session state", plan["note"])
        self.assertIn("may have been stored", plan["note"])

    # -- writes with a memory_id: the same rule --------------------------------------

    def test_failed_write_of_an_id_with_no_later_write_reads_as_before(self):
        report = self._report(("v1", _error(DPY_4005)), memory_id="fact_twice_1")
        self.assertEqual(
            [(g["level"], g["status"]) for g in report["gaps"]],
            [("CRITICAL", "Tool result reports an error; presence unverified")],
        )
        missing = self._report(
            ("v1", _error(DPY_4005)), memory_id="fact_twice_1", live=set()
        )
        self.assertEqual(
            missing["gaps"][0]["status"],
            "MISSING from Oracle (verified); the tool result reported an error",
        )

    def test_retry_of_an_id_without_a_shown_outcome_does_not_clear_its_failure(self):
        for name, retry in (
            ("no result recorded", None),
            ("a stub-only result", STUB_SIZE_ONLY),
        ):
            with self.subTest(retry=name):
                report = self._report(
                    ("v1", _error(DPY_4005)), ("v2", retry), memory_id="fact_twice_1"
                )
                self.assertEqual(
                    [
                        (g["level"], g["memory_id"], g["call_count"])
                        for g in report["gaps"]
                    ],
                    [("CRITICAL", "fact_twice_1", 2)],
                )
                gap = report["gaps"][0]
                self.assertIn("dpy-driver-error", gap["failure_evidence"])
                self.assertIn("reports an error", gap["status"])
                self.assertIn("no shown outcome", gap["status"])
                self.assertEqual(report["verify_memory_ids"], [])
                # the latest attempt wins for the content
                self.assertEqual(
                    [(p["memory_id"], p["content"]) for p in report["recovery_plan"]],
                    [("fact_twice_1", "v2")],
                )

    def test_retry_of_an_id_that_was_stored_clears_its_failure(self):
        report = self._report(
            ("v1", _error(DPY_4005)),
            ("v1", None),
            ("v1", _stored("fact_twice_1")),
            memory_id="fact_twice_1",
        )
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["verify_memory_ids"], ["fact_twice_1"])

    def test_refused_retry_of_an_id_does_not_clear_its_failure(self):
        report = self._report(
            ("v1", _error(DPY_4005)),
            ("v1", _error(self.REFUSED)),
            memory_id="fact_twice_1",
        )
        self.assertEqual(
            [(g["level"], g["memory_id"], g["call_count"]) for g in report["gaps"]],
            [("CRITICAL", "fact_twice_1", 1)],
        )
        self.assertEqual(
            [(r["memory_id"], r["refusal"]) for r in report["refused_writes"]],
            [("fact_twice_1", "scope-caller-mismatch")],
        )
        self.assertEqual(report["verify_memory_ids"], [])

    def test_failure_before_an_unknown_retry_is_reported_when_the_live_check_decides_nothing(
        self,
    ):
        steps = (("v1", _error(DPY_4005)), ("v2", None))
        report = self._unavailable(*steps, memory_id="fact_twice_1")
        self.assertFalse(report["offline_mode"])
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in report["gaps"]],
            [("CRITICAL", "fact_twice_1")],
        )
        self.assertIn("reports an error", report["gaps"][0]["status"])
        # without a failure before it, the same write is the undecided case
        alone = self._unavailable(("v2", None), memory_id="fact_twice_1")
        self.assertEqual(
            [(g["level"], g["status"]) for g in alone["gaps"]],
            [("MEDIUM", "Oracle check unavailable for this id")],
        )
        self.assertEqual(len(alone["recovery_plan"]), 1)

    def test_failure_before_an_unknown_retry_and_what_the_live_check_finds(self):
        steps = (("v1", _error(DPY_4005)), ("v2", None))
        present = self._report(*steps, memory_id="fact_twice_1", live={"fact_twice_1"})
        self.assertEqual(
            present["gaps"], []
        )  # the row is there and no older version of it is known
        missing = self._report(*steps, memory_id="fact_twice_1", live=set())
        self.assertEqual(
            [(g["level"], g["memory_id"]) for g in missing["gaps"]],
            [("CRITICAL", "fact_twice_1")],
        )
        self.assertIn("MISSING from Oracle (verified)", missing["gaps"][0]["status"])
        self.assertIn("reported an error", missing["gaps"][0]["status"])
        self.assertEqual(missing["recovery_plan"][0]["content"], "v2")

    def test_present_row_after_a_failed_and_an_unknown_write_may_hold_older_content(
        self,
    ):
        cases = {
            "update, update": (
                (("v1", _error(DPY_4005)), ("v2", None)),
                "oracle_update",
            ),
            "stored, failed, unknown": (
                (
                    ("v0", _stored("fact_twice_1")),
                    ("v1", _error(DPY_4005)),
                    ("v2", None),
                ),
                "oracle_add",
            ),
        }
        for name, (steps, fn) in cases.items():
            with self.subTest(history=name):
                report = self._report(
                    *steps, memory_id="fact_twice_1", fn=fn, live={"fact_twice_1"}
                )
                self.assertEqual(
                    [(g["level"], g["memory_id"]) for g in report["gaps"]],
                    [("MEDIUM", "fact_twice_1")],
                )
                status = report["gaps"][0]["status"]
                self.assertIn("older content", status)
                self.assertIn("no shown outcome", status)
                self.assertNotIn("the latest write reported an error", status)
                self.assertEqual(report["recovery_plan"][0]["content"], "v2")

    def test_delete_after_a_failed_write_still_expects_the_row_absent(self):
        def build(conn):
            _add_message(
                conn,
                mid=1,
                tool_calls=_oracle_add_call(
                    "tc1", memory_id="fact_gone_2", content="c"
                ),
                ts=100.0,
            )
            _add_message(
                conn,
                mid=2,
                role="tool",
                tool_name="oracle_add",
                content=_error(DPY_4005),
                ts=101.0,
            )
            _add_message(
                conn,
                mid=3,
                tool_calls=_call("oracle_delete", "tc2", memory_id="fact_gone_2"),
                ts=110.0,
            )

        report = self._run(build)
        self.assertEqual(report["gaps"], [])
        self.assertEqual(report["verify_absent_ids"], ["fact_gone_2"])


class TestReportFile(_AuditCase):
    """The JSON report holds memory content: the file is the owner's only."""

    @unittest.skipIf(os.name == "nt", "POSIX file modes")
    def test_output_file_is_readable_by_its_owner_only(self):
        for fmt in ("json", "text"):
            for existing in (False, True):
                with (
                    self.subTest(fmt=fmt, existing=existing),
                    tempfile.TemporaryDirectory() as td,
                ):
                    db = Path(td) / "state.db"
                    conn = _make_state_db(str(db))
                    _add_message(conn, mid=1, role="user", content="hello", ts=100.0)
                    conn.close()
                    out = Path(td) / "report.out"
                    if existing:
                        out.write_text("an older report", encoding="utf-8")
                        os.chmod(out, 0o644)
                    old_umask = os.umask(0o022)
                    try:
                        with contextlib.redirect_stderr(io.StringIO()):
                            self.assertEqual(
                                self.mod.main(
                                    [
                                        "--db",
                                        str(db),
                                        "--format",
                                        fmt,
                                        "--output",
                                        str(out),
                                    ]
                                ),
                                0,
                            )
                    finally:
                        os.umask(old_umask)
                    self.assertEqual(out.stat().st_mode & 0o777, 0o600)
                    self.assertNotIn("an older report", out.read_text(encoding="utf-8"))

    def test_skill_doc_says_which_rows_are_read_and_how_the_report_file_is_made(self):
        doc = (SCRIPT.parent.parent / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("compacted", doc)
        self.assertIn("0600", doc)


class _Boom(Exception):
    pass


class TestLiveCheckOutput(_AuditCase):
    """The live check never prints what a driver error can carry."""

    DSN = "tcps://db-host.example.invalid:1522/svc_high"
    WALLET = "/opt/app/wallet-dir"

    def _args(self):
        return types.SimpleNamespace(
            table=None,
            user="audit_user",
            dsn=self.DSN,
            password_env="HOM_T_PW",
            wallet_location=self.WALLET,
            wallet_password_env=None,
            max_live_checks=200,
        )

    def test_connection_error_names_no_dsn_wallet_or_password(self):
        fake = types.ModuleType("oracledb")

        def connect(**kwargs):
            raise _Boom(
                f'DPY-4000: cannot connect to database. Unable to find "svc_high" in '
                f"{self.WALLET}/tnsnames.ora for {self.DSN} as audit_user/s3cr3t-pw"
            )

        fake.connect = connect
        err = io.StringIO()
        with (
            patch.dict(sys.modules, {"oracledb": fake}),
            patch.dict("os.environ", {"HOM_T_PW": "s3cr3t-pw"}),
            contextlib.redirect_stderr(err),
        ):
            status, error = self.mod.live_check(["fact_a_1"], self._args())
        self.assertEqual(status, {})
        self.assertIn("DPY-4000", error)
        for secret in (
            "svc_high",
            "db-host",
            self.WALLET,
            "s3cr3t-pw",
            "tnsnames",
            "audit_user",
        ):
            self.assertNotIn(secret, error)
            self.assertNotIn(secret, err.getvalue())

    def test_failed_statement_names_the_code_only(self):
        class _Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, binds):
                raise _Boom(
                    f"ORA-00942: table or view does not exist at {TestLiveCheckOutput.DSN}"
                )

        class _Conn:
            def cursor(self):
                return _Cursor()

            def close(self):
                pass

        fake = types.ModuleType("oracledb")
        fake.connect = lambda **kwargs: _Conn()
        err = io.StringIO()
        with (
            patch.dict(sys.modules, {"oracledb": fake}),
            patch.dict("os.environ", {"HOM_T_PW": "s3cr3t-pw"}),
            contextlib.redirect_stderr(err),
        ):
            status, error = self.mod.live_check(["fact_a_1"], self._args())
        self.assertEqual(status, {"fact_a_1": None})
        self.assertIsNone(error)
        self.assertIn("ORA-00942", err.getvalue())
        self.assertNotIn("db-host", err.getvalue())

    def test_live_check_issues_only_the_documented_select(self):
        seen = []

        class _Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, binds):
                seen.append((sql, list(binds)))

            def fetchone(self):
                return (1,)

        class _Conn:
            def cursor(self):
                return _Cursor()

            def close(self):
                pass

        fake = types.ModuleType("oracledb")
        fake.connect = lambda **kwargs: _Conn()
        with (
            patch.dict(sys.modules, {"oracledb": fake}),
            patch.dict("os.environ", {"HOM_T_PW": "pw"}),
        ):
            status, error = self.mod.live_check(
                ["fact_a_1", "s.0123456789abcdef:fact_a_1"], self._args()
            )
        self.assertIsNone(error)
        self.assertEqual(
            status, {"fact_a_1": True, "s.0123456789abcdef:fact_a_1": True}
        )
        self.assertEqual(
            {sql for sql, _ in seen},
            {"SELECT COUNT(*) FROM hermes_agent_memory WHERE memory_id = :1"},
        )


if __name__ == "__main__":
    unittest.main()
