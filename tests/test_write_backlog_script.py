"""#63: scripts/write_backlog.py, the operator's view of the local write backlog.

list shows what waits (counts by kind, scope present or not, age, error
code), never a row's text; replay and clear change nothing without --apply.
No database: the provider the script starts is given a recording pool. Every
test uses a temporary directory as the profile home.
"""

import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
from tests.conftest import assert_no_secrets
from scripts import _common as common
from scripts import write_backlog as cli
from tests.test_write_backlog import SECRET, SECRETS, _FakeDb

SCOPE_USER = "u:telegram:4242"
# An epoch whose digits hold 4471, one of the secrets the reports are checked
# for: the seconds 1796944712 carry it from their sixth digit. About one epoch
# second in 2500 reads like this (#136).
CLOCK_WITH_SECRET_DIGITS = 1796944712.82


class _Case(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.home = Path(self._td.name) / "profile"
        self.home.mkdir()
        self.plugin = common.load_plugin()
        self.store = self.plugin._WriteBacklog(self.plugin._backlog_file(self.home))
        self._started = []

    def keep(
        self,
        memory_id,
        *,
        scope=None,
        kind="turn",
        code="DPY-4005",
        kept_at=None,
        session="sess-7",
    ):
        now = time.time() if kept_at is None else kept_at
        self.store.keep(
            {
                "memory_id": memory_id,
                "kind": kind,
                "session_id": session,
                "agent_id": "agent-a",
                "role": "turn",
                "target": "memory",
                "metadata": json.dumps({"kind": kind, "private": "Marlow"}),
                "content": SECRET,
                "scope_id": scope,
                "embed": False,
                "captured_at": now,
                "kept_at": now,
                "reason": "failed",
                "error_code": code,
                "error_line": f"{code}: the vault host dbhost.example.invalid timed out",
            }
        )

    def run_cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["--home", str(self.home), *argv])
        return rc, out.getvalue(), err.getvalue()

    def ids(self):
        return [r["memory_id"] for r in self.store.listing()]

    def fake_provider(self, db, *, scope=None):
        """What _start_provider returns, with a recording pool in place of a
        database: bound to the profile home and woken as initialize() does."""

        def start(plugin, home):
            p = plugin.OracleMemoryProvider()
            p._hermes_home, p._session_id, p._agent_id = (
                Path(home),
                cli.SESSION,
                "hermes",
            )
            p._scope_id, p._scope_bound, p._initialized = scope, True, True
            p._pool = db
            self._started.append(p)
            p._wake_backlog_replay()
            return p

        return patch.object(cli, "_start_provider", start)


class TestList(_Case):
    def test_no_store_file(self):
        rc, out, _ = self.run_cli("list")
        self.assertEqual(rc, 0)
        self.assertIn("No store file", out)
        self.assertFalse(
            self.plugin._backlog_file(self.home).parent.exists()
        )  # looking creates nothing

    def test_counts_by_kind_scope_age_and_error_and_never_content(self):
        now = time.time()
        self.keep("turn_1", kept_at=now - 3 * 3600 - 120)
        self.keep("sess_2", kind="session_end", code="ORA-12899", kept_at=now - 60)
        self.keep("turn_3", scope=SCOPE_USER, kept_at=now - 30)
        conn = sqlite3.connect(str(self.store.path))
        conn.execute(
            "UPDATE backlog SET parked = 1, replay_error = 'ORA-01400', failures = 3 WHERE memory_id = 'sess_2'"
        )
        conn.commit()
        conn.close()
        rc, out, err = self.run_cli("list")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("Rows waiting: 2, parked: 1, bytes: ", out)
        self.assertIn("By kind: session_end=1, turn=2", out)
        self.assertIn("By scope: without a scope=2, with a scope=1", out)
        self.assertIn("By error: DPY-4005=2, ORA-01400=1", out)
        self.assertIn("(3h2m ago)", out)
        lines = [
            line.strip() for line in out.splitlines() if line.startswith("  kind=")
        ]
        self.assertEqual(len(lines), 3)
        self.assertTrue(
            lines[0].startswith(
                "kind=turn memory_id=turn_1 session=sess-7 scope=no kept="
            ),
            lines[0],
        )
        self.assertTrue(
            lines[0].endswith(" age=3h2m error=DPY-4005 attempts=0 parked=no"), lines[0]
        )
        self.assertTrue(
            lines[1].endswith(" error=ORA-01400 attempts=0 parked=yes"), lines[1]
        )
        self.assertIn(" scope=yes ", lines[2])
        assert_no_secrets(
            self,
            out,
            (*SECRETS, SCOPE_USER, "4242", "dbhost", "example.invalid", "private"),
        )

    def test_json_has_the_same_and_no_content(self):
        self.keep("turn_1", scope=SCOPE_USER)
        rc, out, _ = self.run_cli("list", "--json")
        self.assertEqual(rc, 0)
        report = json.loads(out)
        self.assertEqual(
            (report["rows"], report["waiting"], report["by_scope"]["with a scope"]),
            (1, 1, 1),
        )
        self.assertEqual(report["entries"][0]["memory_id"], "turn_1")
        self.assertFalse(
            {"content", "metadata", "scope_id", "error_line"}
            & set(report["entries"][0])
        )
        assert_no_secrets(self, out, (*SECRETS, SCOPE_USER, "dbhost"))

    def test_json_passes_when_the_clock_prints_the_digits_of_a_secret(self):
        """#136: the report prints raw epoch times, and one checked secret is
        the number 4471, which sits inside the epoch 1796944712.82. A number
        is read as a whole token, so the report passes; the same check still
        fails on the value itself, wherever in the report it would sit."""
        with patch("time.time", return_value=CLOCK_WITH_SECRET_DIGITS):
            self.keep("turn_1", scope=SCOPE_USER)
            rc, out, _ = self.run_cli("list", "--json")
        self.assertEqual(rc, 0)
        self.assertIn(
            f'"kept_at": {CLOCK_WITH_SECRET_DIGITS}', out
        )  # the digits are really there
        self.assertIn("4471", out)
        assert_no_secrets(self, out, (*SECRETS, SCOPE_USER, "dbhost"))
        for leak in (
            f'"content": "{SECRET}"',
            '"scope_id": "u:telegram:4242"',
            '"code": 4471',
        ):
            with self.assertRaises(self.failureException):
                assert_no_secrets(self, out + leak, (*SECRETS, SCOPE_USER, "4242"))

    def test_list_passes_when_the_store_path_holds_the_digits_of_a_secret(self):
        """The text report names the store file, and the random name of a
        temporary directory holds digits of its own: a secret that is a
        number is not matched inside one of them either (#136)."""
        self.home = self.home.parent / "tmp4471ab8"
        self.home.mkdir()
        self.store = self.plugin._WriteBacklog(self.plugin._backlog_file(self.home))
        self.keep("turn_1", scope=SCOPE_USER)
        rc, out, err = self.run_cli("list")
        self.assertEqual((rc, err), (0, ""))
        self.assertIn("tmp4471ab8", out)  # the digits are really there
        assert_no_secrets(self, out, (*SECRETS, SCOPE_USER, "4242", "dbhost"))

    def test_a_store_that_cannot_be_read_is_reported_and_left(self):
        self.store.path.parent.mkdir()
        self.store.path.write_bytes(b"not a database " * 50)
        rc, out, err = self.run_cli("list")
        self.assertEqual(rc, 1)
        self.assertIn("left as it is: store unreadable", err)
        self.assertEqual(self.store.path.read_bytes(), b"not a database " * 50)


class TestReplay(_Case):
    def test_dry_run_is_the_default_and_changes_nothing(self):
        self.keep("turn_1")
        self.keep("turn_2", scope=SCOPE_USER)
        db = _FakeDb()
        with self.fake_provider(db):
            rc, out, _ = self.run_cli("replay")
        self.assertEqual(rc, 0)
        self.assertIn("Dry run (scoping off): 1 row(s) would be written again", out)
        self.assertIn("1 row(s) belong to another scope", out)
        self.assertIn("Nothing was changed", out)
        self.assertEqual((db.inserts, self._started), ([], []))
        self.assertEqual(self.ids(), ["turn_1", "turn_2"])

    def test_apply_writes_the_rows_of_its_own_scope_and_leaves_the_others(self):
        self.keep("turn_1")
        self.keep("turn_2", scope=SCOPE_USER)
        self.keep("turn_3")
        db = _FakeDb()
        db.rows["turn_3"] = ("stored earlier", ())
        with self.fake_provider(db):
            rc, out, err = self.run_cli("replay", "--apply")
        self.assertEqual((rc, err), (0, ""))
        self.assertEqual(db.inserts, ["turn_1"])
        self.assertIn(
            "Written again: 1; found already stored: 1; still waiting (scoping off): 0; parked: 0.",
            out,
        )
        self.assertEqual(
            self.ids(), ["turn_2"]
        )  # a user's row: not this shell's to write
        self.assertTrue(
            self._started[0]._write_stop.is_set()
        )  # the provider was shut down
        assert_no_secrets(self, out, (*SECRETS, SCOPE_USER))

    def test_the_scope_of_the_shell_is_derived_as_the_provider_derives_it(self):
        self.keep("turn_1", scope="global")
        with patch.dict(os.environ, {"HERMES_ORACLE_SCOPE_MODE": "required"}):
            rc, out, _ = self.run_cli("replay")
        self.assertEqual(rc, 0)
        self.assertIn("Dry run (scope global): 1 row(s) would be written again", out)

    def test_parked_rows_are_tried_again_only_on_request(self):
        self.keep("turn_1")
        conn = sqlite3.connect(str(self.store.path))
        conn.execute("UPDATE backlog SET parked = 1, failures = 3")
        conn.commit()
        conn.close()
        db = _FakeDb()
        with self.fake_provider(db):
            rc, out, _ = self.run_cli("replay", "--apply")
            self.assertEqual(db.inserts, [])
            self.assertIn("still waiting (scoping off): 0; parked: 1.", out)
            rc, out, _ = self.run_cli("replay", "--parked", "--apply")
        self.assertEqual(db.inserts, ["turn_1"])
        self.assertEqual(self.ids(), [])

    def test_without_a_database_connection_nothing_is_touched(self):
        self.keep("turn_1")

        def start(plugin, home):
            p = plugin.OracleMemoryProvider()
            p._init_error = "OCI_DB_PASSWORD or OCI_DB_DSN missing"
            return p

        with patch.object(cli, "_start_provider", start):
            rc, out, err = self.run_cli("replay", "--apply")
        self.assertEqual(rc, 1)
        self.assertIn(
            "No database connection: OCI_DB_PASSWORD or OCI_DB_DSN missing", err
        )
        self.assertEqual(self.ids(), ["turn_1"])

    def test_start_provider_initializes_a_shell_session_of_the_profile(self):
        calls = []

        class Provider:
            def initialize(self, session_id, **kwargs):
                calls.append((session_id, kwargs))

        plugin = type("P", (), {"OracleMemoryProvider": Provider})
        cli._start_provider(plugin, self.home)
        self.assertEqual(
            calls,
            [("write-backlog", {"hermes_home": str(self.home), "platform": "cli"})],
        )


class TestClear(_Case):
    def test_dry_run_is_the_default(self):
        self.keep("turn_1")
        rc, out, _ = self.run_cli("clear")
        self.assertEqual(rc, 0)
        self.assertIn("Dry run: 1 row(s) would be deleted", out)
        self.assertEqual(self.ids(), ["turn_1"])

    def test_apply_empties_the_store(self):
        self.keep("turn_1")
        self.keep("turn_2", scope=SCOPE_USER)
        rc, out, _ = self.run_cli("clear", "--apply")
        self.assertEqual(rc, 0)
        self.assertIn(
            "Deleted 2 row(s) from the store. They were not written to the database.",
            out,
        )
        self.assertEqual(self.ids(), [])
        self.assertNotIn(SECRET.encode(), self.store.path.read_bytes())

    def test_parked_only(self):
        self.keep("turn_1")
        self.keep("turn_2")
        conn = sqlite3.connect(str(self.store.path))
        conn.execute("UPDATE backlog SET parked = 1 WHERE memory_id = 'turn_2'")
        conn.commit()
        conn.close()
        rc, out, _ = self.run_cli("clear", "--parked", "--apply")
        self.assertIn("Deleted 1 parked row(s)", out)
        self.assertEqual(self.ids(), ["turn_1"])


if __name__ == "__main__":
    unittest.main()
