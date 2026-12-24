"""#19: the diagnostic report (scripts/diag.py), its three doors (the script,
`hermes oracle diag` through cli.py, the dashboard route) and the row a
provider keeps current for its host (HERMES_ORACLE_CAPTURE, host_report).

What is held here: the report is made when the database cannot be reached;
nothing in it is a secret, a name of the database or a line of a log,
whatever the host holds; every statement of the report itself reads; and the
one write, the host's row of <table>_HOSTS, replaces and never adds.
Fully mocked; no database."""

import argparse
import contextlib
import getpass
import io
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402
from tests import test_sterile  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
diag = oracle_plugin._diag_module()

# What a hostile host holds. None of these may be in a report.
PASSWORD = "Hostile-Pass-9431!"
WALLET_PASSWORD = "Hostile-Wallet-7755"
DB_USER = "HOSTILE_USER_NAME"
DB_HOST = "hostile-db-host.example.invalid"
DB_NAME = "hostiledbname"
DSN = (
    "(description=(retry_count=20)(retry_delay=3)(address=(protocol=tcps)(port=1522)"
    f"(host={DB_HOST}))(connect_data=(service_name={DB_NAME}_medium.adb.example.invalid))"
    "(security=(ssl_server_dn_match=yes)))"
)
TOKEN = "hostile-token-ghp-5521"
LOG_TEXT = "the quarterly figures of the hostile customer"
HOSTILE = (
    PASSWORD,
    WALLET_PASSWORD,
    DB_USER,
    DB_HOST,
    DB_NAME,
    TOKEN,
    LOG_TEXT,
    "hostile-feed-token",
    "hostile-reason-text",
    "HOSTILEDBUNIQUE",
    "HOSTILEPDB",
    "hostile role text",
    "hostile-other-token",
)
SECRETS = {
    "OCI_DB_USER": DB_USER,
    "OCI_DB_PASSWORD": PASSWORD,
    "OCI_DB_DSN": DSN,
    "OCI_WALLET_PASSWORD": WALLET_PASSWORD,
}


class _Cursor:
    def __init__(self, conn):
        self.conn, self.rows, self.rowcount = conn, [], 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, binds=None):
        self.conn.statements.append((" ".join(sql.split()), dict(binds or {})))
        answer = self.conn.answer(" ".join(sql.split()), dict(binds or {}))
        if isinstance(answer, BaseException):
            raise answer
        if isinstance(answer, int):
            self.rows, self.rowcount = [], answer
        else:
            self.rows, self.rowcount = list(answer or []), 0

    def fetchall(self):
        return self.rows


class _Conn:
    """A connection that answers each statement through one function."""

    version = "23.26.4.1.0"

    def __init__(self, answer):
        self.answer, self.statements, self.commits = answer, [], 0
        self.call_timeout = None

    def cursor(self):
        return _Cursor(self)

    def commit(self):
        self.commits += 1

    def close(self):
        pass

    def sql(self):
        return [statement for statement, _binds in self.statements]


def _opener(conn):
    @contextlib.contextmanager
    def open_it():
        yield conn

    return open_it


def _healthy(sql, binds):
    """A database with the plugin's schema and a few rows."""
    if "SYS_CONTEXT" in sql:
        return [("HOSTILEDBUNIQUE", "HOSTILEPDB", f"{DB_NAME}_medium.adb", DB_USER)]
    if "user_mining_models" in sql:
        return [(1,)]
    if "VECTOR_DIMENSION_COUNT" in sql:
        return [(768,)]
    if "WHERE 1 = 0" in sql:
        return []
    if "user_tab_columns" in sql:
        return [
            (name,)
            for name in (
                "MEMORY_ID SESSION_ID AGENT_ID ROLE CONTENT EMBEDDING METADATA CREATED_AT "
                "TARGET SCOPE_ID"
            ).split()
        ]
    if "GROUP BY NVL(role" in sql:
        return [
            ("fact", "tool", 3816, 12, datetime(2026, 12, 24, 9, 0, 0)),
            ("turn", "turn", 9701, 9701, datetime(2026, 12, 24, 9, 1, 0)),
            ("hostile role text!!", "hostile role text!!", 2, 0, None),
        ]
    if "DBMS_LOB.GETLENGTH" in sql:
        return [(901,)]
    if "COUNT(DISTINCT memory_id)" in sql:
        return [(5,)]
    if "COUNT(*) FROM" in sql:
        return [(7,)]
    if "user_indexes" in sql:
        return [
            (
                "HERMES_AGENT_MEMORY",
                "HERMES_AGENT_MEMORY_TXT_IDX",
                "DOMAIN",
                "VALID",
                "VALID",
                "VALID",
            ),
            ("HERMES_AGENT_MEMORY", "SYS_C008828", "NORMAL", "VALID", None, None),
        ]
    raise AssertionError(f"a statement the test does not know: {sql}")


def _home(tmp, *, log=True, record=None):
    home = Path(tmp)
    (home / ".env").write_text(
        "".join(f"{name}={value}\n" for name, value in SECRETS.items())
        + "HERMES_ORACLE_EMBED_TEXT_CHARS=3000\nSOME_OTHER_TOKEN=hostile-other-token\n",
        encoding="utf-8",
    )
    if log:
        (home / "logs").mkdir()
        (home / "logs" / "agent.log").write_text(
            "\n".join(
                [
                    "2026-12-23 10:00:00,100 INFO plugins.memory.oracle: Oracle 26ai memory pool ready (session=abc)",
                    f"2026-12-23 10:00:01,100 WARNING plugins.memory.oracle: oracle background insert failed: ORA-04036 {LOG_TEXT} {PASSWORD}",
                    f"2026-12-23 10:00:02,100 ERROR plugins.memory.oracle: something new went wrong ORA-01017 {DSN}",
                    f"2026-12-24 08:00:00,100 WARNING [sess] plugins.memory.oracle: Oracle memory schema: ORA-51962 {LOG_TEXT}",
                    f"2026-12-24 08:00:01,100 WARNING gateway.run: ORA-00600 not the plugin's line {LOG_TEXT}",
                    "2026-12-24 08:05:00,100 INFO plugins.memory.oracle: Oracle 26ai memory pool ready (session=def)",
                    f"Traceback line without a stamp {PASSWORD}",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
    (home / "plugins").mkdir()
    name = Path(oracle_plugin.__file__).resolve().parent.name
    (home / "plugins" / ".install-metadata.json").write_text(
        json.dumps(
            {
                name: record
                or {
                    "pinned": False,
                    "revision": "a" * 40,
                    "source": f"https://user:{TOKEN}@github.com/x/y.git",
                    "update_url": "https://example.invalid/feed.yml?token=hostile-feed-token",
                }
            }
        ),
        encoding="utf-8",
    )
    checks = home / "plugin-update-checks"
    checks.mkdir()
    (checks / "last-run").write_text("1798062192\n", encoding="utf-8")
    (checks / "results.json").write_text(
        json.dumps(
            [
                {
                    "name": name,
                    "class": "git",
                    "update_available": None,
                    "reason": "feed fetch failed: hostile-reason-text",
                    "latest": "hostile-reason-text with spaces and / slashes",
                }
            ]
        ),
        encoding="utf-8",
    )
    return home


def _report(home, *, conn=None, public=False, provider=None, database=True):
    with (
        patch.object(oracle_plugin, "get_secret", side_effect=SECRETS.get),
        patch.dict(os.environ, {"HERMES_ORACLE_EMBED_TEXT_CHARS": "3000"}),
        # The window a provider uses is read when its module is loaded.
        patch.object(oracle_plugin, "_EMBED_TEXT_CHARS", 3000),
    ):
        return diag.build_report(
            oracle_plugin,
            home=home,
            provider=provider,
            opener=_opener(conn if conn is not None else _Conn(_healthy)),
            database=database,
            public=public,
        )


def _text(report):
    return (
        json.dumps(report, sort_keys=True)
        + "\n"
        + "\n".join(diag.summary_lines(report))
    )


class TestNothingSecret(unittest.TestCase):
    def test_a_hostile_host_leaves_nothing_in_the_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = _report(_home(tmp))
        text = _text(report).lower()
        for needle in HOSTILE:
            with self.subTest(needle=needle):
                self.assertNotIn(needle.lower(), text)
        self.assertEqual(
            report["settings"]["credentials"],
            {name: "set" for name in SECRETS},
        )
        # What stands in their place.
        self.assertEqual(report["install"]["record"]["source"], "set")
        self.assertEqual(report["install"]["record"]["update_url"], "set")
        self.assertEqual(
            report["hermes"]["update_check"]["result"]["reason"], "feed fetch failed"
        )
        self.assertIsNone(report["hermes"]["update_check"]["result"]["latest"])
        self.assertIn("OCI_DB_PASSWORD", report["settings"]["env_file"])
        self.assertNotIn("SOME_OTHER_TOKEN", report["settings"]["env_file"])
        groups = report["database"]["tables"]["memory"]["rows"]["groups"]
        self.assertIn(
            {
                "role": "other",
                "kind": None,
                "rows": 2,
                "no_embedding": 0,
                "newest": None,
            },
            groups,
        )

    def test_an_error_of_the_driver_is_its_class_and_its_codes(self):
        boom = RuntimeError(
            f"ORA-12154: could not resolve {DSN} for {DB_USER}; DPY-6005: {DB_HOST}"
        )

        @contextlib.contextmanager
        def fails():
            raise boom
            yield  # pragma: no cover

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(oracle_plugin, "get_secret", side_effect=SECRETS.get):
                report = diag.build_report(oracle_plugin, home=_home(tmp), opener=fails)
        self.assertEqual(report["database"]["reached"], False)
        self.assertEqual(
            report["database"]["error"], "RuntimeError ORA-12154, DPY-6005"
        )
        for needle in HOSTILE:
            self.assertNotIn(needle.lower(), _text(report).lower())
        self.assertEqual(
            diag.error_name(ValueError("no code here, only " + PASSWORD)), "ValueError"
        )

    def test_a_statement_that_fails_is_named_in_its_place_and_the_rest_is_read(self):
        def answer(sql, binds):
            if "GROUP BY NVL(role" in sql:
                return RuntimeError(
                    f'ORA-00904: "{DB_USER}"."KIND": invalid identifier'
                )
            return _healthy(sql, binds)

        with tempfile.TemporaryDirectory() as tmp:
            report = _report(_home(tmp), conn=_Conn(answer))
        memory = report["database"]["tables"]["memory"]
        self.assertEqual(memory["rows"], {"error": "RuntimeError ORA-00904"})
        self.assertEqual(memory["long_rows"]["longer_than_window"], 901)
        self.assertEqual(report["database"]["model"]["dimensions"], 768)
        self.assertNotIn(DB_USER.lower(), _text(report).lower())

    def test_public_names_no_host_no_user_and_no_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = _home(tmp)
            with patch.dict(
                os.environ, {"OCI_WALLET_LOCATION": str(home / "wallet-dir")}
            ):
                public = _report(home, public=True)
                private = _report(home)
        text = _text(public)
        for needle in (str(home), str(REPO), socket.gethostname(), "wallet-dir"):
            if needle:
                with self.subTest(needle=needle):
                    self.assertNotIn(needle, text)
        if len(getpass.getuser()) > 3:
            self.assertNotIn(f"/{getpass.getuser()}/", text)
        self.assertNotIn("path", public["install"])
        self.assertNotIn("home", public["install"])
        self.assertEqual(
            public["settings"]["values"]["OCI_WALLET_LOCATION"]["value"], "set"
        )
        self.assertRegex(public["install"]["host_id"], r"^[0-9a-f]{12}$")
        # The private report is the one that says where things are.
        self.assertEqual(private["install"]["path"], str(REPO))
        self.assertEqual(private["install"]["host_id"], oracle_plugin.get_host_id())
        self.assertIn(
            "wallet-dir", private["settings"]["values"]["OCI_WALLET_LOCATION"]["value"]
        )
        # The repository's own scan of what may be published finds nothing.
        self.assertEqual(test_sterile.blocked_terms(text), [])

    def test_a_value_in_the_wrong_field_is_not_shown(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = _home(tmp)
            with patch.dict(
                os.environ, {"HERMES_ORACLE_SCOPE_SERVICE": f"s:x/{PASSWORD}"}
            ):
                report = _report(home)
        value = report["settings"]["values"]["HERMES_ORACLE_SCOPE_SERVICE"]
        self.assertEqual(value, {"value": "set, not shown", "source": "environment"})
        self.assertEqual(
            report["settings"]["values"]["HERMES_ORACLE_EMBED_TEXT_CHARS"],
            {"value": "3000", "source": "environment"},
        )
        self.assertEqual(
            report["settings"]["values"]["HERMES_ORACLE_TRASH_DAYS"],
            {"value": None, "source": "default"},
        )

    def test_a_placeholder_is_told_from_a_secret(self):
        for value, want in {
            None: "unset",
            "": "unset",
            "   ": "unset",
            "***": "placeholder",
            "••••••": "placeholder",
            "<your password>": "placeholder",
            "<REDACTED>": "placeholder",
            "[REDACTED]": "placeholder",
            "changeme": "placeholder",
            "YourPassword": "placeholder",
            "Tr0ub4dor&3": "set",
            "p*ss": "set",
        }.items():
            with self.subTest(value=value):
                self.assertEqual(diag.secret_state(value), want)
        with tempfile.TemporaryDirectory() as tmp:
            stars = dict(SECRETS, OCI_DB_PASSWORD="***")
            with patch.object(oracle_plugin, "get_secret", side_effect=stars.get):
                report = diag.build_report(
                    oracle_plugin, home=_home(tmp), database=False
                )
        self.assertEqual(
            report["settings"]["credentials"]["OCI_DB_PASSWORD"], "placeholder"
        )
        self.assertIn(
            "OCI_DB_PASSWORD is placeholder", "\n".join(diag.summary_lines(report))
        )


class TestConnectionString(unittest.TestCase):
    def test_what_is_said_of_a_descriptor(self):
        facts = diag.dsn_facts(DSN)
        self.assertEqual(
            {
                k: facts[k]
                for k in (
                    "state",
                    "form",
                    "lane",
                    "protocol",
                    "retry_count",
                    "retry_delay",
                )
            },
            {
                "state": "set",
                "form": "descriptor",
                "lane": "medium",
                "protocol": "tcps",
                "retry_count": 20,
                "retry_delay": 3,
            },
        )
        self.assertNotIn(DB_NAME, json.dumps(facts))
        self.assertNotIn(DB_HOST, json.dumps(facts))

    def test_three_ways_to_write_one_database_compare_equal(self):
        easy = diag.dsn_facts(
            f"tcps://{DB_HOST}:1522/{DB_NAME}_low.adb.example.invalid?retry_count=3"
        )
        with tempfile.TemporaryDirectory() as wallet:
            Path(wallet, "tnsnames.ora").write_text(
                f"other_high = (description=(address=(host=elsewhere))(connect_data=(service_name=other_high.x)))\n"
                f"{DB_NAME}_tp = {DSN.replace('_medium', '_tp')}\n",
                encoding="utf-8",
            )
            alias = diag.dsn_facts(f"{DB_NAME}_tp", wallet)
            unknown = diag.dsn_facts("not_in_the_file", wallet)
        descriptor = diag.dsn_facts(DSN)
        self.assertEqual(easy["form"], "easy connect")
        self.assertEqual(alias["form"], "alias")
        self.assertTrue(alias["alias_resolved"])
        self.assertFalse(unknown["alias_resolved"])
        self.assertEqual(
            {descriptor["database"], easy["database"], alias["database"]},
            {diag.short_hash(DB_NAME)},
        )
        self.assertEqual(
            {descriptor["host"], easy["host"], alias["host"]},
            {diag.short_hash(DB_HOST)},
        )
        self.assertEqual(
            [descriptor["lane"], easy["lane"], alias["lane"]], ["medium", "low", "tp"]
        )

    def test_the_high_lane_is_read_as_the_provider_reads_it(self):
        facts = diag.dsn_facts(DSN.replace("_medium", "_high"))
        self.assertEqual((facts["lane"], facts["lane_used"]), ("high", "low"))

    def test_unset_and_placeholder(self):
        self.assertEqual(diag.dsn_facts(None), {"state": "unset"})
        self.assertEqual(diag.dsn_facts("***"), {"state": "placeholder"})

    def test_the_user_is_hashed_with_its_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = _report(_home(tmp), database=False)
        user = report["settings"]["database_user"]
        self.assertRegex(user, r"^[0-9a-f]{12}$")
        self.assertNotEqual(user, diag.short_hash(DB_USER))

    def test_a_connection_of_the_reports_own_does_not_retry_for_a_minute(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(oracle_plugin, "get_secret", side_effect=SECRETS.get):
                kwargs = diag._connect_kwargs(oracle_plugin, Path(tmp))
        self.assertIn("(RETRY_COUNT=0)", kwargs["dsn"])
        self.assertNotIn("retry_count=20", kwargs["dsn"])
        self.assertEqual(kwargs["tcp_connect_timeout"], diag.CONNECT_TIMEOUT_SECS)
        with patch.object(oracle_plugin, "get_secret", return_value=None):
            with self.assertRaises(LookupError):
                diag._connect_kwargs(oracle_plugin, Path(tmp))


class TestItWorksWithoutTheDatabase(unittest.TestCase):
    def test_every_other_section_is_written(self):
        @contextlib.contextmanager
        def fails():
            raise TimeoutError("DPY-6005")
            yield  # pragma: no cover

        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(oracle_plugin, "get_secret", side_effect=SECRETS.get):
                report = diag.build_report(oracle_plugin, home=_home(tmp), opener=fails)
        self.assertEqual(
            sorted(report),
            [
                "database",
                "format",
                "hermes",
                "install",
                "log",
                "made_at",
                "public",
                "running",
                "settings",
            ],
        )
        self.assertEqual(report["format"], diag.FORMAT)
        self.assertFalse(report["database"]["reached"])
        self.assertEqual(report["install"]["plugin_version"], oracle_plugin.__version__)
        self.assertEqual(report["running"]["provider"], "none")
        self.assertIn(
            "NOT REACHED (TimeoutError DPY-6005)", "\n".join(diag.summary_lines(report))
        )
        json.dumps(report)

    def test_a_section_that_breaks_says_so_and_the_others_stand(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(
                diag, "_log", side_effect=RuntimeError("ORA-00001 " + PASSWORD)
            ):
                report = _report(_home(tmp))
        self.assertEqual(report["log"], {"error": "RuntimeError ORA-00001"})
        self.assertTrue(report["database"]["reached"])
        self.assertTrue(diag.summary_lines(report))

    def test_no_database_on_request(self):
        conn = _Conn(_healthy)
        with tempfile.TemporaryDirectory() as tmp:
            report = _report(_home(tmp), conn=conn, database=False)
        self.assertEqual(report["database"], {"reached": False, "skipped": True})
        self.assertEqual(conn.statements, [])

    def test_an_empty_schema_is_a_finding(self):
        def answer(sql, binds):
            if "WHERE 1 = 0" in sql:
                return RuntimeError("ORA-00942: table or view does not exist")
            if "VECTOR_DIMENSION_COUNT" in sql:
                return RuntimeError("ORA-40284: model does not exist")
            if "user_mining_models" in sql:
                return [(0,)]
            if "user_indexes" in sql:
                return []
            return _healthy(sql, binds)

        with tempfile.TemporaryDirectory() as tmp:
            report = _report(_home(tmp), conn=_Conn(answer))
        database = report["database"]
        self.assertEqual(
            {k: v["exists"] for k, v in database["tables"].items()},
            {"memory": False, "parts": False, "trash": False, "hosts": False},
        )
        self.assertEqual(
            database["model"],
            {"in_own_schema": False, "dimensions": {"error": "RuntimeError ORA-40284"}},
        )
        lines = "\n".join(diag.summary_lines(report))
        self.assertIn("model: NOT USABLE (RuntimeError ORA-40284)", lines)
        self.assertIn("memory table: NOT THERE", lines)


class TestTheDatabaseSection(unittest.TestCase):
    def test_every_statement_reads_and_is_bounded(self):
        conn = _Conn(_healthy)
        with tempfile.TemporaryDirectory() as tmp:
            report = _report(_home(tmp), conn=conn)
        self.assertTrue(report["database"]["reached"])
        self.assertEqual(conn.call_timeout, diag.QUERY_TIMEOUT_MS)
        self.assertEqual(conn.commits, 0)
        self.assertGreater(len(conn.sql()), 8)
        for sql in conn.sql():
            with self.subTest(sql=sql[:60]):
                self.assertTrue(sql.upper().startswith("SELECT"), sql)
                self.assertNotRegex(
                    sql.upper(),
                    r"\b(INSERT|UPDATE|DELETE|MERGE|CREATE|ALTER|DROP|TRUNCATE)\b",
                )

    def test_what_it_says_of_a_healthy_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = _report(_home(tmp))
        database = report["database"]
        self.assertEqual(database["version"], "23.26.4.1.0")
        self.assertEqual(database["identity"]["lane"], "medium")
        self.assertEqual(
            database["identity"]["database"],
            diag.short_hash("HOSTILEDBUNIQUE/HOSTILEPDB"),
        )
        self.assertEqual(
            database["model"],
            {
                "in_own_schema": True,
                "dimensions": 768,
                "one_window_of_dense_text": "accepted",
            },
        )
        memory = database["tables"]["memory"]
        self.assertEqual(memory["rows"]["total"], 3816 + 9701 + 2)
        self.assertEqual(
            memory["rows"]["groups"][0],
            {
                "role": "turn",
                "kind": "turn",
                "rows": 9701,
                "no_embedding": 9701,
                "newest": "2026-12-24T09:01:00Z",
            },
        )
        self.assertEqual(
            memory["long_rows"],
            {"window": 3000, "longer_than_window": 901, "with_later_windows": 5},
        )
        self.assertEqual(memory["columns"]["count"], 10)
        # An older table: the columns later releases added are named.
        self.assertIn("EMBEDDING_MODEL", memory["columns"]["missing"])
        self.assertNotIn("MEMORY_ID", memory["columns"]["missing"])
        self.assertTrue(memory["columns"]["scope_column"])
        self.assertEqual(database["tables"]["trash"], {"exists": True, "rows": 7})
        self.assertEqual(
            [index["name"] for index in database["indexes"]],
            ["HERMES_AGENT_MEMORY_TXT_IDX", "SYS_C008828"],
        )

    def test_a_model_that_refuses_a_full_window_is_said_to(self):
        def answer(sql, binds):
            if "VECTOR_DIMENSION_COUNT" in sql and "t" in binds:
                self.assertEqual(len(binds["t"]), 3000)
                return RuntimeError("ORA-54401: ONNX runtime error")
            return _healthy(sql, binds)

        with tempfile.TemporaryDirectory() as tmp:
            report = _report(_home(tmp), conn=_Conn(answer))
        self.assertEqual(
            report["database"]["model"]["one_window_of_dense_text"], "refused"
        )
        self.assertIn(
            "one window of dense text is refused", "\n".join(diag.summary_lines(report))
        )

    def test_a_live_providers_pool_is_the_one_used(self):
        conn = _Conn(_healthy)
        provider = MagicMock()
        provider._table = "hermes_agent_memory"
        provider._acquire_checked = _opener(conn)
        provider.health.return_value = {
            "pool": True,
            "pool_holders": 2,
            "rows": 100000,
            "last_write": "2026-12-24T09:00:00",
            "init_error": f"ORA-01017: logon denied for {DB_USER}",
            "schema_warnings": [f"ORA-51962 {LOG_TEXT}", "ORA-51962 again", "no code"],
            "vector_index": "missing",
            "scope": "off",
            "write_drops": {"queue_full": 1, "note": LOG_TEXT},
            "write_failures": 4,
            "write_backlog": {"store": "ok", "waiting": 2, "parked": 0, "bytes": 512},
            "refused": LOG_TEXT,
        }
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(oracle_plugin, "get_secret", side_effect=SECRETS.get):
                report = diag.build_report(
                    oracle_plugin, home=_home(tmp), provider=provider
                )
        self.assertEqual(report["database"]["through"], "the provider's pool")
        self.assertTrue(conn.statements)
        running = report["running"]
        self.assertEqual(running["provider"], "live")
        self.assertEqual(running["init_error"], {"set": True, "codes": ["ORA-01017"]})
        self.assertEqual(
            running["schema_warnings"], {"count": 3, "codes": ["ORA-51962"]}
        )
        self.assertEqual(
            running["write_drops"], {"queue_full": 1, "note": {"codes": []}}
        )
        self.assertEqual(running["write_backlog"]["waiting"], 2)
        self.assertNotIn("refused", running)
        for needle in HOSTILE:
            self.assertNotIn(needle.lower(), _text(report).lower())


class TestTheLog(unittest.TestCase):
    def test_lines_are_counted_and_never_copied(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = diag._log(_home(tmp))
        self.assertEqual((log["from"], log["to"]), ("2026-12-23", "2026-12-24"))
        self.assertEqual(log["plugin_lines"], 5)
        self.assertEqual(log["levels"], {"ERROR": 1, "INFO": 2, "WARNING": 2})
        self.assertEqual(log["pool_ready"], {"count": 2, "last": "2026-12-24T08:05:00"})
        self.assertEqual(
            log["codes"],
            {
                "ORA-01017": {"total": 1, "by_day": {"2026-12-23": 1}},
                "ORA-04036": {"total": 1, "by_day": {"2026-12-23": 1}},
                "ORA-51962": {"total": 1, "by_day": {"2026-12-24": 1}},
            },
        )
        self.assertEqual(
            log["warnings_by_beginning"],
            {
                "Oracle memory schema:": 1,
                "oracle background insert failed:": 1,
                "other": 1,
            },
        )

    def test_no_log_is_an_empty_count(self):
        with tempfile.TemporaryDirectory() as tmp:
            log = diag._log(_home(tmp, log=False))
        self.assertEqual(
            (log["from"], log["plugin_lines"], log["codes"]), (None, 0, {})
        )

    def test_only_the_newest_part_of_a_long_log_is_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = _home(tmp, log=False)
            (home / "logs").mkdir()
            line = "2026-12-20 10:00:00,100 WARNING plugins.memory.oracle: oracle write backlog: ORA-03113\n"
            (home / "logs" / "agent.log.1").write_text(line * 50, encoding="utf-8")
            (home / "logs" / "agent.log").write_text(
                line.replace("12-20", "12-21") * 10, encoding="utf-8"
            )
            with patch.object(diag, "LOG_BYTES", len(line) * 14 + 5):
                log = diag._log(home)
        # Ten lines of the newest file, and the last four whole lines of the one before.
        self.assertEqual(
            log["codes"]["ORA-03113"]["by_day"], {"2026-12-20": 4, "2026-12-21": 10}
        )

    def test_the_readme_names_how_much_of_the_log_is_read(self):
        # 1.1.502 shipped with "8 MB" here while the script read 24.
        megabytes, rest = divmod(diag.LOG_BYTES, 1024 * 1024)
        self.assertEqual(rest, 0)
        readme = (REPO / "README.md").read_text(encoding="utf-8")
        self.assertIn(f"the newest {megabytes} MB of the agent log", readme)


class TestHowItIsInstalled(unittest.TestCase):
    def _record(self, record, **manifest):
        with tempfile.TemporaryDirectory() as tmp:
            home, root = Path(tmp, "home"), Path(tmp, "home", "plugins", "oracle")
            root.mkdir(parents=True)
            (root / "plugin.yaml").write_text(
                "name: oracle\n"
                + "".join(f'{k}: "{v}"\n' for k, v in manifest.items()),
                encoding="utf-8",
            )
            if record is not None:
                (home / "plugins" / ".install-metadata.json").write_text(
                    json.dumps({"oracle": record}), encoding="utf-8"
                )
            if manifest.pop("_git", True):
                (root / ".git").mkdir()
                (root / ".git" / "HEAD").write_text("b" * 40 + "\n", encoding="utf-8")
            return diag._install_record(home, root)

    def test_what_an_install_follows(self):
        feed = "https://example.invalid/release-feed.yml"
        sha = "b" * 40
        self.assertEqual(
            self._record(
                {
                    "pinned": True,
                    "revision": sha,
                    "source": "https://github.com/x/y.git",
                }
            )["follows"],
            "pinned commit",
        )
        tracked = self._record(
            {
                "pinned": False,
                "revision": sha,
                "source": "https://github.com/x/y.git",
                "update_url": feed,
            },
            update_url=feed,
        )
        self.assertEqual(tracked["follows"], "release feed")
        self.assertTrue(tracked["update_url_matches_manifest"])
        self.assertTrue(tracked["revision_is_head"])
        self.assertEqual(tracked["source"], "https://github.com/x/y.git")
        self.assertEqual(
            self._record(
                {
                    "pinned": False,
                    "revision": sha,
                    "source": "https://github.com/x/y.git",
                }
            )["follows"],
            "branch head",
        )
        self.assertEqual(
            self._record(
                {"catalog": {"name": "oracle"}, "pinned": True, "revision": sha}
            )["follows"],
            "catalog",
        )
        self.assertEqual(
            self._record(None),
            {
                "recorded": False,
                "follows": "self-cloned checkout",
                "manifest_update_url": None,
            },
        )

    def test_an_address_that_differs_from_the_manifests_is_said(self):
        record = self._record(
            {
                "pinned": False,
                "revision": "c" * 40,
                "update_url": "https://example.invalid/old.yml",
            },
            update_url="https://example.invalid/new.yml",
        )
        self.assertFalse(record["update_url_matches_manifest"])
        self.assertFalse(record["revision_is_head"])
        report = {"install": {"record": record, "plugin_version": "1.1.502"}}
        self.assertIn(
            "hermes plugins trust-update-url", "\n".join(diag.summary_lines(report))
        )

    def test_a_hand_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp, "plugins", "oracle")
            root.mkdir(parents=True)
            self.assertEqual(
                diag._install_record(Path(tmp), root)["follows"], "hand copy"
            )

    def test_the_head_of_a_checkout_is_read_from_its_files(self):
        sha, other = "1" * 40, "2" * 40
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(diag.git_head(root), (None, None))
            git = root / ".git"
            (git / "refs" / "heads").mkdir(parents=True)
            (git / "HEAD").write_text(sha + "\n", encoding="utf-8")
            self.assertEqual(diag.git_head(root), (sha, None))
            (git / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
            (git / "refs" / "heads" / "master").write_text(
                other + "\n", encoding="utf-8"
            )
            self.assertEqual(diag.git_head(root), (other, "master"))
            (git / "refs" / "heads" / "master").unlink()
            (git / "packed-refs").write_text(
                f"# pack-refs\n{sha} refs/heads/master\n", encoding="utf-8"
            )
            self.assertEqual(diag.git_head(root), (sha, "master"))
            # A linked worktree: .git is a file that names the folder.
            tree = root / "tree"
            tree.mkdir()
            linked = git / "worktrees" / "tree"
            linked.mkdir(parents=True)
            (tree / ".git").write_text(f"gitdir: {linked}\n", encoding="utf-8")
            (linked / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
            (linked / "commondir").write_text("../..\n", encoding="utf-8")
            self.assertEqual(diag.git_head(tree), (sha, "master"))

    def test_an_address_with_credentials_is_not_passed_on(self):
        self.assertEqual(
            diag._repo_url("https://github.com/x/y.git"), "https://github.com/x/y.git"
        )
        self.assertEqual(
            diag._repo_url(f"https://user:{TOKEN}@github.com/x/y.git"), "set"
        )
        self.assertEqual(
            diag._repo_url("https://example.invalid/f.yml?token=abc"), "set"
        )
        self.assertEqual(diag._repo_url("ssh://git.example.invalid/x/y.git"), "set")
        self.assertIsNone(diag._repo_url(""))
        self.assertIsNone(diag._repo_url(None))

    def test_files_that_moved_under_a_running_process_are_said(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = _report(_home(tmp), database=False)
        self.assertFalse(report["install"]["restart_pending"])
        report["install"].update(version_file="9.9.9", restart_pending=True)
        self.assertIn(
            f"plugin: {oracle_plugin.__version__} running, 9.9.9 on disk (restart the gateway to load it)",
            diag.summary_lines(report)[0],
        )

    def test_the_desktop_page_is_compared_with_the_copy_of_this_host(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            facts = diag._desktop_facts(home, REPO)
            self.assertEqual((facts["installed"], facts["same"]), (None, None))
            self.assertRegex(facts["shipped"], r"^[0-9a-f]{16}$")
            target = home / "desktop-plugins" / REPO.name
            target.mkdir(parents=True)
            (target / "plugin.js").write_bytes(
                (REPO / "desktop" / "plugin.js").read_bytes()
            )
            (target / ".hermes-package.json").write_text(
                '{"version": "1.1.501"}', encoding="utf-8"
            )
            facts = diag._desktop_facts(home, REPO)
            self.assertEqual(
                (facts["same"], facts["installed_version"]), (True, "1.1.501")
            )
            (target / "plugin.js").write_text("older", encoding="utf-8")
            self.assertFalse(diag._desktop_facts(home, REPO)["same"])


class TestTheFile(unittest.TestCase):
    def test_it_is_written_under_the_home_for_its_owner_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = _home(tmp)
            report = _report(home, database=False)
            path = diag.write_report(report, home)
            self.assertEqual(path.parent, home / diag.REPORT_DIR)
            self.assertRegex(path.name, r"^[A-Za-z0-9_.:+\-]+-\d{8}T\d{6}Z\.json$")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), report)
            if os.name == "posix":
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)


def _table_answer(state):
    """<table>_HOSTS as a dict of host id to (version, report text)."""

    def answer(sql, binds):
        if "WHERE 1 = 0" in sql:
            return [] if state["exists"] else RuntimeError("ORA-00942: no such table")
        if sql.startswith("CREATE TABLE"):
            if state.get("create_fails"):
                return RuntimeError(state["create_fails"])
            state["exists"] = True
            state["ddl"] = sql
            return 0
        if sql.startswith("UPDATE"):
            if binds["h"] not in state["rows"]:
                return 0
            state["rows"][binds["h"]] = (binds["v"], binds["r"])
            return 1
        if sql.startswith("INSERT"):
            if state.get("insert_race"):
                state["insert_race"] = False
                state["rows"][binds["h"]] = ("other", "{}")
                return RuntimeError("ORA-00001: unique constraint violated")
            state["rows"][binds["h"]] = (binds["v"], binds["r"])
            return 1
        if sql.startswith("SELECT") and " host_id, updated_at," in sql:
            return [
                (host, datetime(2026, 12, 24, 9, 0, 0), version, text)
                for host, (version, text) in sorted(state["rows"].items())
            ]
        raise AssertionError(sql)

    return answer


def _host_report(host="alpha", window=1200, version="1.1.502", **install):
    return {
        "format": 1,
        "public": False,
        "install": {
            "host_id": host,
            "plugin_version": version,
            "version_file": version,
            "commit": "d" * 40,
            "record": {"follows": "release feed"},
            "hermes": {"version": "1.1.0"},
            **install,
        },
        "settings": {
            "in_force": {
                "embed_window_chars": window,
                "embed_parts": 16,
                "model": "BGE_BASE_EN_V1_5",
                "scope_mode": "off",
                "schema_policy": "CREATE_MISSING",
                "table": "HERMES_AGENT_MEMORY",
            }
        },
    }


class TestTheHostsRow(unittest.TestCase):
    def test_the_first_report_creates_the_table_and_one_row(self):
        state = {"exists": False, "rows": {}}
        conn = _Conn(_table_answer(state))
        done = diag.store_report(conn, "hermes_agent_memory", _host_report())
        self.assertEqual(
            done,
            {"stored": True, "host_id": "alpha", "table": "HERMES_AGENT_MEMORY_HOSTS"},
        )
        self.assertEqual(
            " ".join(diag.hosts_ddl("HERMES_AGENT_MEMORY").split()), state["ddl"]
        )
        self.assertEqual(list(state["rows"]), ["alpha"])
        self.assertEqual(conn.commits, 1)
        self.assertEqual(
            json.loads(state["rows"]["alpha"][1])["install"]["host_id"], "alpha"
        )

    def test_a_second_report_of_a_host_replaces_its_row(self):
        state = {"exists": True, "rows": {}}
        conn = _Conn(_table_answer(state))
        diag.store_report(conn, "hermes_agent_memory", _host_report(window=1200))
        diag.store_report(
            conn, "hermes_agent_memory", _host_report(window=3000, version="1.1.503")
        )
        diag.store_report(conn, "hermes_agent_memory", _host_report(host="beta"))
        self.assertEqual(sorted(state["rows"]), ["alpha", "beta"])
        self.assertEqual(state["rows"]["alpha"][0], "1.1.503")
        self.assertEqual(
            json.loads(state["rows"]["alpha"][1])["settings"]["in_force"][
                "embed_window_chars"
            ],
            3000,
        )
        self.assertFalse(any(sql.startswith("CREATE") for sql in conn.sql()))
        # Serial, as every write of the provider is: on a service with
        # parallel DML a second statement on the table would be refused.
        for sql in conn.sql():
            self.assertIn("/*+ NO_PARALLEL */", sql)
        # No statement of it names the memory table itself.
        for sql in conn.sql():
            self.assertNotRegex(sql, r"(?i)\bhermes_agent_memory\b(?!_HOSTS)")

    def test_two_starts_of_one_host_at_once_leave_one_row(self):
        state = {"exists": True, "rows": {}, "insert_race": True}
        conn = _Conn(_table_answer(state))
        self.assertTrue(diag.store_report(conn, "t", _host_report())["stored"])
        self.assertEqual(state["rows"]["alpha"][0], "1.1.502")
        self.assertEqual(
            [sql.split()[0] for sql in conn.sql()],
            ["SELECT", "UPDATE", "INSERT", "UPDATE"],
        )

    def test_a_schema_that_may_not_be_changed_gets_the_statement_instead(self):
        state = {"exists": False, "rows": {}}
        conn = _Conn(_table_answer(state))
        done = diag.store_report(
            conn, "hermes_agent_memory", _host_report(), policy="require_existing"
        )
        self.assertFalse(done["stored"])
        self.assertIn("REQUIRE_EXISTING", done["why"])
        self.assertEqual(done["ddl"], diag.hosts_ddl("HERMES_AGENT_MEMORY"))
        self.assertEqual([sql.split()[0] for sql in conn.sql()], ["SELECT"])
        self.assertEqual(conn.commits, 0)

    def test_a_table_another_host_made_meanwhile_is_used(self):
        state = {
            "exists": False,
            "rows": {},
            "create_fails": "ORA-00955: name is already used",
        }
        self.assertTrue(
            diag.store_report(_Conn(_table_answer(state)), "t", _host_report())[
                "stored"
            ]
        )
        state = {
            "exists": False,
            "rows": {},
            "create_fails": f"ORA-01031: insufficient privileges for {DB_USER}",
        }
        done = diag.store_report(_Conn(_table_answer(state)), "t", _host_report())
        self.assertFalse(done["stored"])
        self.assertIn("RuntimeError ORA-01031", done["why"])
        self.assertNotIn(DB_USER, done["why"])

    def test_a_public_report_is_not_stored(self):
        conn = _Conn(_table_answer({"exists": True, "rows": {}}))
        report = dict(_host_report(), public=True)
        self.assertFalse(diag.store_report(conn, "t", report)["stored"])
        self.assertEqual(conn.statements, [])

    def test_the_statement_in_the_install_guide_is_the_one_the_script_runs(self):
        guide = (REPO / "INSTALL.md").read_text(encoding="utf-8")
        self.assertIn(diag.hosts_ddl("HERMES_AGENT_MEMORY"), guide)


class TestTheFleet(unittest.TestCase):
    def test_a_stored_report_is_read_as_an_object_as_text_or_as_a_lob(self):
        report = _host_report()
        lob = MagicMock()
        lob.read.return_value = json.dumps(report)
        for stored in (report, json.dumps(report), json.dumps(report).encode(), lob):
            conn = _Conn(
                lambda sql, binds, stored=stored: (
                    []
                    if "WHERE 1 = 0" in sql
                    else [("alpha", datetime(2026, 12, 24, 9, 0), "1.1.502", stored)]
                )
            )
            entries = diag.fleet_reports(conn, "t")
            self.assertEqual(
                entries,
                [
                    {
                        "host_id": "alpha",
                        "updated_at": "2026-12-24T09:00:00Z",
                        "plugin_version": "1.1.502",
                        "report": report,
                    }
                ],
            )

    def test_a_row_that_is_no_report_is_listed_without_one(self):
        conn = _Conn(
            lambda sql, binds: (
                []
                if "WHERE 1 = 0" in sql
                else [("alpha", None, None, "not json"), ("beta", None, None, "[1]")]
            )
        )
        self.assertEqual(
            [entry["report"] for entry in diag.fleet_reports(conn, "t")], [None, None]
        )
        lines = diag.fleet_lines(diag.fleet_reports(conn, "t"))
        self.assertIn("2 host(s). No column differs.", lines)

    def test_no_table_is_no_host(self):
        conn = _Conn(lambda sql, binds: RuntimeError("ORA-00942"))
        self.assertEqual(diag.fleet_reports(conn, "t"), [])
        self.assertEqual(
            diag.fleet_lines([]), ["No host has stored a report in this database."]
        )

    def test_the_columns_in_which_the_hosts_differ_are_named(self):
        entries = [
            {
                "host_id": "alpha",
                "updated_at": "2026-12-24T09:00:00Z",
                "report": _host_report("alpha", 3000),
            },
            {
                "host_id": "beta",
                "updated_at": "2026-12-23T09:00:00Z",
                "report": _host_report("beta", 1200, version="1.1.501"),
            },
        ]
        lines = diag.fleet_lines(entries)
        self.assertRegex(
            lines[0],
            r"^host\s+stored\s+plugin\s+on disk\s+commit\s+follows\s+hermes\s+window",
        )
        self.assertRegex(
            lines[1],
            r"^alpha\s+2026-12-24T09:00\s+1\.1\.502\s+1\.1\.502\s+dddddddddddd\s+release feed\s+1\.1\.0\s+3000\b",
        )
        self.assertEqual(
            lines[-1], "2 host(s). The hosts differ in: plugin, on disk, window."
        )

    def test_a_host_that_waits_for_a_restart_is_named(self):
        entries = [
            {
                "host_id": "alpha",
                "updated_at": None,
                "report": _host_report(
                    "alpha", version_file="1.1.503", restart_pending=True
                ),
            },
            {"host_id": "beta", "updated_at": None, "report": _host_report("beta")},
        ]
        self.assertEqual(
            diag.fleet_lines(entries)[-1],
            "Updated on disk, running the older code until the gateway restarts: alpha.",
        )


class _Provider:
    """What refresh() needs of a provider."""

    def __init__(self, conn, policy="CREATE_MISSING"):
        self._pool = object()
        self._table = "hermes_agent_memory"
        self._schema_policy = policy
        self._pool_fingerprint = "user@dsn#1"
        self._conn = conn
        self._acquire_checked = _opener(conn)

    def health(self):
        return {"pool": True, "scope": "off"}


def _both(state):
    table = _table_answer(state)

    def answer(sql, binds):
        if "_HOSTS" in sql and (
            "WHERE 1 = 0" in sql
            or not sql.startswith("SELECT")
            or " host_id, updated_at," in sql
        ):
            return table(sql, binds)
        return _healthy(sql, binds)

    return answer


class TestAProviderKeepsItsRowCurrent(unittest.TestCase):
    def setUp(self):
        self._secrets = patch.object(
            oracle_plugin, "get_secret", side_effect=SECRETS.get
        )
        self._secrets.start()
        self.addCleanup(self._secrets.stop)

    def test_stored_once_then_not_due_for_a_day(self):
        state = {"exists": False, "rows": {}}
        with tempfile.TemporaryDirectory() as tmp:
            home = _home(tmp)
            provider = _Provider(_Conn(_both(state)))
            self.assertTrue(diag.refresh_due(oracle_plugin, provider, home))
            self.assertEqual(diag.refresh(oracle_plugin, provider, home), "stored")
            self.assertEqual(list(state["rows"]), [oracle_plugin.get_host_id()])
            stored = json.loads(state["rows"][oracle_plugin.get_host_id()][1])
            self.assertEqual(stored["running"]["provider"], "live")
            self.assertFalse(diag.refresh_due(oracle_plugin, provider, home))
            self.assertEqual(diag.refresh(oracle_plugin, provider, home), "not due")
            day = time.time() + diag.REFRESH_SECS + 5
            self.assertTrue(diag.refresh_due(oracle_plugin, provider, home, now=day))

    def test_another_version_table_or_database_is_due_at_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = _home(tmp)
            provider = _Provider(_Conn(_both({"exists": True, "rows": {}})))
            diag.refresh(oracle_plugin, provider, home)
            self.assertFalse(diag.refresh_due(oracle_plugin, provider, home))
            with patch.object(oracle_plugin, "__version__", "9.9.9"):
                self.assertTrue(diag.refresh_due(oracle_plugin, provider, home))
            provider._table = "another_table"
            self.assertTrue(diag.refresh_due(oracle_plugin, provider, home))
            provider._table = "hermes_agent_memory"
            provider._pool_fingerprint = "user@other#1"
            self.assertTrue(diag.refresh_due(oracle_plugin, provider, home))

    def test_a_schema_that_may_not_be_changed_is_asked_once_a_day_and_not_at_every_start(
        self,
    ):
        state = {"exists": False, "rows": {}}
        with tempfile.TemporaryDirectory() as tmp:
            home = _home(tmp)
            provider = _Provider(_Conn(_both(state)), policy="REQUIRE_EXISTING")
            self.assertIn(
                "REQUIRE_EXISTING", diag.refresh(oracle_plugin, provider, home)
            )
            self.assertEqual(state, {"exists": False, "rows": {}})
            self.assertEqual(diag.refresh(oracle_plugin, provider, home), "not due")

    def test_it_never_raises(self):
        provider = MagicMock()
        provider._table = "hermes_agent_memory"
        provider._pool_fingerprint = "x"
        provider._acquire_checked.side_effect = RuntimeError(f"DPY-4011 {PASSWORD}")
        with tempfile.TemporaryDirectory() as tmp:
            home = _home(tmp)
            with patch.object(
                diag, "build_report", side_effect=RuntimeError(f"ORA-00600 {PASSWORD}")
            ):
                self.assertEqual(
                    diag.refresh(oracle_plugin, provider, home),
                    "not stored (RuntimeError ORA-00600)",
                )
            self.assertTrue(diag.refresh_due(oracle_plugin, provider, home))


def _started(
    capture=("turn", "session", "host_report"),
    context="primary",
    scoped=False,
    home="/h",
):
    p = oracle_plugin.OracleMemoryProvider()
    p._pool = MagicMock()
    p._agent_context = context
    p._platform = "cli"
    p._hermes_home = Path(home)
    p._pool_fingerprint = f"fp-{time.monotonic_ns()}"
    p._tuning = dict(
        oracle_plugin._read_tuning(use_module_values=True), capture=frozenset(capture)
    )
    p._user_scoped = lambda: scoped
    return p


class TestWhenAProviderStartsIt(unittest.TestCase):
    """OracleMemoryProvider._start_host_report. The suite switches it off
    (tests/conftest.py); the real method is called here by its other name."""

    def setUp(self):
        self.module = MagicMock()
        self.module.refresh.return_value = "stored"
        self._diag = patch.object(
            oracle_plugin, "_diag_module", return_value=self.module
        )
        self._diag.start()
        self.addCleanup(self._diag.stop)
        self.threads = []
        real = oracle_plugin._spawn_thread

        def spawn(target, name=None, **kwargs):
            thread = real(target, name=name, **kwargs)
            self.threads.append(thread)
            return thread

        self._spawn = patch.object(oracle_plugin, "_spawn_thread", side_effect=spawn)
        self._spawn.start()
        self.addCleanup(self._spawn.stop)

    def _start(self, provider):
        provider._start_host_report_for_tests()
        for thread in self.threads:
            thread.join(10)

    def test_a_primary_agent_stores_it_in_the_background(self):
        provider = _started()
        self._start(provider)
        self.assertEqual(
            [thread.name for thread in self.threads], ["oracle-host-report"]
        )
        self.module.refresh.assert_called_once_with(oracle_plugin, provider, Path("/h"))

    def test_once_an_hour_for_one_pool_table_and_home(self):
        provider = _started()
        self._start(provider)
        self._start(provider)
        again = _started()
        again._pool_fingerprint = provider._pool_fingerprint
        self._start(again)
        self.assertEqual(self.module.refresh.call_count, 1)
        other_home = _started(home="/other")
        other_home._pool_fingerprint = provider._pool_fingerprint
        self._start(other_home)
        self.assertEqual(self.module.refresh.call_count, 2)
        key = (provider._pool_fingerprint, provider._table.upper(), "/h")
        with oracle_plugin._HOST_REPORT_LOCK:
            oracle_plugin._HOST_REPORT_NEXT[key] = time.monotonic() - 1
        self._start(provider)
        self.assertEqual(self.module.refresh.call_count, 3)

    def test_the_first_look_does_not_depend_on_how_long_the_machine_is_up(self):
        provider = _started()
        with patch.object(oracle_plugin.time, "monotonic", return_value=3.0):
            self._start(provider)
        self.assertEqual(self.module.refresh.call_count, 1)

    def test_who_does_not_store_one(self):
        for provider in (
            _started(capture=("turn", "session")),
            _started(capture=()),
            _started(context="subagent"),
            _started(scoped=True),
        ):
            self._start(provider)
        no_home = _started()
        no_home._hermes_home = None
        self._start(no_home)
        # One of the plugin's scripts, which names no platform.
        script = _started()
        script._platform = ""
        self._start(script)
        self.assertEqual(self.threads, [])
        self.module.refresh.assert_not_called()

    def test_shutdown_waits_for_a_report_that_is_being_made(self):
        """A process that ends while the thread is inside the driver can die
        there: a one-shot command printed its answer and exited with -11."""
        provider = oracle_plugin.OracleMemoryProvider()
        thread = MagicMock()
        thread.is_alive.return_value = True
        provider._host_report_thread = thread
        provider.shutdown()
        thread.join.assert_called_once_with(timeout=10.0)
        started = _started()
        self._start(started)
        self.assertIs(started._host_report_thread, self.threads[0])

    def test_a_failure_is_one_log_line_and_nothing_more(self):
        self.module.refresh.side_effect = RuntimeError(PASSWORD)
        provider = _started()
        with self.assertLogs(oracle_plugin.logger, level="INFO") as logs:
            self._start(provider)
        self.assertEqual(len(logs.output), 1)
        self.assertIn(
            "Oracle memory host report: not stored (RuntimeError)", logs.output[0]
        )
        self.assertNotIn(PASSWORD, logs.output[0])

    def test_what_the_database_refused_is_said_at_info(self):
        self.module.refresh.return_value = "no table HERMES_AGENT_MEMORY_HOSTS, and ..."
        with self.assertLogs(oracle_plugin.logger, level="INFO") as logs:
            self._start(_started())
        self.assertIn("host report: no table", logs.output[0])

    def test_it_is_the_default_and_a_list_without_it_turns_it_off(self):
        self.assertIn("host_report", oracle_plugin._parse_capture(""))
        self.assertNotIn("host_report", oracle_plugin._parse_capture("turn,session"))
        self.assertEqual(oracle_plugin._parse_capture("none"), frozenset())

    def test_initialize_starts_it_where_it_starts_the_backfill_scan(self):
        source = (REPO / "__init__.py").read_text(encoding="utf-8")
        self.assertRegex(
            source, r"self\._start_backfill_scan\(\)\n\s+self\._start_host_report\(\)\n"
        )

    def test_each_copy_of_the_provider_module_loads_its_own_report_module(self):
        """After an update Hermes may load the provider anew; that copy must
        not take the report module an older copy left in sys.modules."""
        self._diag.stop()
        try:
            first = oracle_plugin._diag_module()
            self.assertIs(oracle_plugin._diag_module(), first)
            with patch.object(oracle_plugin, "_DIAG_MODULE", None):
                second = oracle_plugin._diag_module()
                self.assertIsNot(second, first)
                self.assertEqual(second.FORMAT, first.FORMAT)
            self.assertIs(oracle_plugin._diag_module(), first)
        finally:
            sys.modules[oracle_plugin._DIAG_MOD_NAME] = first
            self._diag.start()


class TestTheCommand(unittest.TestCase):
    def _run(self, *argv, conn=None, plugin=oracle_plugin):
        parser = argparse.ArgumentParser()
        diag.add_arguments(parser)
        args = parser.parse_args(list(argv))
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            home = _home(tmp)
            with (
                patch.object(oracle_plugin, "get_secret", side_effect=SECRETS.get),
                patch.object(
                    diag, "direct_connection", _opener_for(conn or _Conn(_healthy))
                ),
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                code = diag.run(args, plugin, home)
            files = (
                sorted(p.name for p in (home / diag.REPORT_DIR).glob("*.json"))
                if (home / diag.REPORT_DIR).is_dir()
                else []
            )
        return code, out.getvalue(), err.getvalue(), files

    def test_a_file_and_a_summary(self):
        code, out, err, files = self._run()
        self.assertEqual((code, err, len(files)), (0, "", 1))
        self.assertIn("database: reached", out)
        self.assertRegex(out, r"(?m)^report: .*oracle-diag.*\.json$")
        self.assertLessEqual(len(out.splitlines()), 22)
        for needle in HOSTILE:
            self.assertNotIn(needle.lower(), out.lower())

    def test_stdout_is_the_report_and_nothing_else(self):
        code, out, err, files = self._run("--stdout", "--no-database")
        self.assertEqual((code, err, files), (0, "", []))
        self.assertEqual(
            json.loads(out)["database"], {"reached": False, "skipped": True}
        )

    def test_store_and_fleet(self):
        state = {"exists": False, "rows": {}}
        conn = _Conn(_both(state))
        code, out, err, _files = self._run("--store", conn=conn)
        self.assertEqual((code, err), (0, ""))
        self.assertIn(
            f"stored: row {oracle_plugin.get_host_id()} of HERMES_AGENT_MEMORY_HOSTS",
            out,
        )
        code, out, err, _files = self._run("--fleet", conn=conn)
        self.assertEqual((code, err), (0, ""))
        self.assertIn("1 host(s). No column differs.", out)
        code, out, _err, _files = self._run("--fleet", "--stdout", conn=conn)
        self.assertEqual(json.loads(out)[0]["host_id"], oracle_plugin.get_host_id())

    def test_a_store_that_cannot_be_done_is_exit_1_and_the_report_is_still_written(
        self,
    ):
        state = {"exists": False, "rows": {}}
        with patch.dict(
            os.environ, {"HERMES_ORACLE_SCHEMA_POLICY": "REQUIRE_EXISTING"}
        ):
            code, out, err, files = self._run("--store", conn=_Conn(_both(state)))
        self.assertEqual((code, len(files)), (1, 1))
        self.assertIn("NOT STORED: no table HERMES_AGENT_MEMORY_HOSTS", err)
        self.assertIn("Create it: CREATE TABLE HERMES_AGENT_MEMORY_HOSTS", err)

    def test_store_and_public_do_not_go_together(self):
        code, _out, err, files = self._run("--store", "--public")
        self.assertEqual((code, files), (2, []))
        self.assertIn("--public", err)

    def test_a_fleet_that_cannot_be_read_is_exit_1(self):
        conn = _Conn(lambda sql, binds: RuntimeError(f"ORA-01017 {PASSWORD}"))
        code, out, err, _files = self._run("--fleet", conn=conn)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("RuntimeError ORA-01017", err)
        self.assertNotIn(PASSWORD, err)


def _opener_for(conn):
    @contextlib.contextmanager
    def direct(plugin, home):
        yield conn

    return direct


class TestTheHermesCommand(unittest.TestCase):
    """cli.py: `hermes oracle diag`. Hermes imports this file alone while it
    builds its parser, and calls oracle_command() for the command."""

    def _cli(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "oracle_cli_under_test", REPO / "cli.py"
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_importing_it_does_not_load_the_provider(self):
        source = (REPO / "cli.py").read_text(encoding="utf-8")
        self.assertNotRegex(source, r"(?m)^(from \.|import __init__|from __init__)")
        self.assertNotIn("oracledb", source)

    def test_the_parser_hermes_gets(self):
        cli = self._cli()
        parser = argparse.ArgumentParser(prog="hermes oracle")
        cli.register_cli(parser)
        args = parser.parse_args(["diag", "--store", "--no-database"])
        self.assertEqual(
            (
                args.oracle_command,
                args.store,
                args.no_database,
                args.public,
                args.fleet,
                args.stdout,
            ),
            ("diag", True, True, False, False, False),
        )
        self.assertFalse(hasattr(args, "env_file"))
        self.assertTrue(callable(cli.oracle_command))

    def test_the_command_runs_the_report_and_passes_its_exit_code_on(self):
        cli = self._cli()
        parser = argparse.ArgumentParser(prog="hermes oracle")
        cli.register_cli(parser)
        module = MagicMock()
        module.run.return_value = 0
        with patch.object(cli, "_diag", return_value=module):
            self.assertIsNone(cli.oracle_command(parser.parse_args(["diag"])))
            module._common.return_value.load_env.assert_called_once_with(None)
            module.run.return_value = 1
            with self.assertRaises(SystemExit) as stop:
                cli.oracle_command(parser.parse_args(["diag", "--fleet"]))
            self.assertEqual(stop.exception.code, 1)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(SystemExit) as stop:
                cli.oracle_command(parser.parse_args([]))
        self.assertEqual(stop.exception.code, 2)
        self.assertIn("usage: hermes oracle diag", out.getvalue())

    def test_it_shares_the_report_module_with_the_provider(self):
        self.assertEqual(self._cli()._DIAG_MODULE, oracle_plugin._DIAG_MOD_NAME)

    def test_the_manifest_names_no_new_tool_and_no_new_hook(self):
        """A release that widens what the plugin registers is one no host
        takes unattended (#20). The report is a script, a command and a route."""
        manifest = (REPO / "plugin.yaml").read_text(encoding="utf-8")
        tools = manifest.split("provides_tools:")[1].split("provides_hooks:")[0]
        self.assertEqual(
            len([line for line in tools.splitlines() if line.startswith("  - ")]), 8
        )
        self.assertNotIn("diag", tools)


if __name__ == "__main__":
    unittest.main()
