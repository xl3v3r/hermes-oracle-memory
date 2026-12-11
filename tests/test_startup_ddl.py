"""#76: the schema bootstrap looks before it sends. It reads from the data
dictionary what the memory table has and runs only the statements whose object
is missing, so a start on a table at the current schema runs no DDL. A needed
statement that loses a lock or DDL race (ORA-00054, ORA-14411) is judged by
what the dictionary shows afterwards and retried once. When the dictionary
does not list the table, the whole sequence runs as it did before. No
database: the cursor is a fake that keeps a schema.
"""

import os
import re
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402

T = "HERMES_AGENT_MEMORY"
ALICE = "u:owui:alice"
LOST = "lost a lock or DDL race"
RACES = (
    "ORA-14411: The DDL cannot be run concurrently with other DDLs",
    'ORA-00054: Failed to acquire a lock (Type: "TM", Name: "DML") because it is currently held by another session',
)

# Every column of TABLE_DDL by upper-case name: the width of a VARCHAR2 column, 0 for any other.
COLUMNS = {
    name.upper(): oracle_plugin._DDL_COLUMN_WIDTHS.get(name.upper(), 0)
    for name in re.findall(r"(?m)^\s+(\w+)\s", oracle_plugin.TABLE_DDL)
}
SCOPED_COLUMNS = dict(COLUMNS, SCOPE_ID=oracle_plugin._SCOPE_MAX_BYTES)
# The table as the first release created it: none of the columns added later.
FIRST_RELEASE = {
    name: width
    for name, width in COLUMNS.items()
    if name not in {column.upper() for column, _ in oracle_plugin._UPGRADE_COLUMNS}
}

# (index_name, index_type, index_subtype, ityp_name, domidx_opstatus, column_name)
PK = ("SYS_C001", "NORMAL", None, None, None, "MEMORY_ID")
TXT = (f"{T}_TXT_IDX", "DOMAIN", None, "CONTEXT_V2", "VALID", "CONTENT")
TXT_FAILED = (f"{T}_TXT_IDX", "DOMAIN", None, "CONTEXT_V2", "FAILED", "CONTENT")
HNSW = (
    f"{T}_VEC_IDX",
    "VECTOR",
    "INMEMORY_NEIGHBOR_GRAPH_HNSW",
    None,
    None,
    "EMBEDDING",
)
SCOPE = (f"{T}_SCOPE_IDX", "NORMAL", None, None, None, "SCOPE_ID")
INDEXES = [PK, TXT, HNSW]

TABLE = oracle_plugin.TABLE_DDL.format(table_name=T)
TEXT_INDEX = f"CREATE SEARCH INDEX {T}_TXT_IDX ON {T} (content)"
VECTOR_INDEX = f"CREATE VECTOR INDEX {T}_VEC_IDX ON {T} (embedding) ORGANIZATION INMEMORY NEIGHBOR GRAPH"
SCOPE_COLUMN = f"ALTER TABLE {T} ADD (scope_id VARCHAR2(300) DEFAULT 'global' NOT NULL)"
SCOPE_INDEX = f"CREATE INDEX {T}_SCOPE_IDX ON {T} (scope_id)"


def _add(column):
    return (
        f"ALTER TABLE {T} ADD ({column} {dict(oracle_plugin._UPGRADE_COLUMNS)[column]})"
    )


# What every start sent before #76, in this order.
FULL = [TABLE, TEXT_INDEX, VECTOR_INDEX] + [
    _add(column) for column, _ in oracle_plugin._UPGRADE_COLUMNS
]
FULL_SCOPED = FULL + [SCOPE_COLUMN, SCOPE_INDEX]


class FakeCursor:
    """A cursor on a schema it keeps. *columns* is the table (None: there is
    none) and *indexes* its index rows; DDL that runs changes them, and DDL
    for an object that is there answers the error the database gives.

    *listed* False: the table belongs to another schema, so the dictionary
    lists neither its columns nor its indexes. *errors* maps a pattern to the
    errors its next matching DDL statements end with, one each; a pattern in
    *appears* means another session creates the object while that error is
    raised. *read_errors* maps USER_TAB_COLUMNS or USER_INDEXES to the error
    every read of it raises.
    """

    def __init__(
        self,
        columns=None,
        indexes=(),
        listed=True,
        errors=None,
        appears=(),
        read_errors=None,
    ):
        self.columns = None if columns is None else dict(columns)
        self.indexes = list(indexes)
        self.listed = listed
        self.errors = {
            pattern: list(queue) for pattern, queue in (errors or {}).items()
        }
        self.appears = set(appears)
        self.read_errors = dict(read_errors or {})
        self.statements: list[str] = []
        self.description = None
        self._last = ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    # -- the schema ----------------------------------------------------------

    def _index_names(self):
        return {str(row[0]).upper() for row in self.indexes}

    def _already_there(self, sql):
        """The database's answer to DDL for an object that exists, or ""."""
        upper = sql.upper()
        if upper.startswith("CREATE TABLE"):
            return (
                "ORA-00955: name is already used by an existing object"
                if self.columns is not None
                else ""
            )
        if self.columns is None:
            return "ORA-00942: table or view does not exist"
        added = re.match(r"ALTER TABLE \w+ ADD \((\w+)\s", sql, re.I)
        if added:
            if added.group(1).upper() in self.columns:
                return "ORA-01430: column being added already exists in table"
            return ""
        name = (
            re.match(
                r"(?:CREATE (?:SEARCH |VECTOR )?INDEX|DROP INDEX) (\w+)", sql, re.I
            )
            .group(1)
            .upper()
        )
        if upper.startswith("DROP INDEX"):
            return (
                ""
                if name in self._index_names()
                else "ORA-01418: specified index does not exist"
            )
        if name in self._index_names():
            return "ORA-00955: name is already used by an existing object"
        if upper.startswith("CREATE SEARCH INDEX") and any(
            r[1] == "DOMAIN" and r[5] == "CONTENT" for r in self.indexes
        ):
            return "ORA-29879: cannot create multiple domain indexes on a column list using same indextype"
        if upper.startswith("CREATE VECTOR INDEX") and any(
            r[1] == "VECTOR" for r in self.indexes
        ):
            return "ORA-01408: such column list already indexed"
        if upper.startswith("CREATE INDEX") and any(
            r[1] == "NORMAL" and r[5] == "SCOPE_ID" for r in self.indexes
        ):
            return "ORA-01408: such column list already indexed"
        return ""

    def _apply(self, sql):
        upper = sql.upper()
        if upper.startswith("CREATE TABLE"):
            self.columns = dict(COLUMNS)
            self.indexes.append(PK)
            return
        added = re.match(r"ALTER TABLE \w+ ADD \((\w+)\s+(.*)\)$", sql, re.I | re.S)
        if added:
            width = re.match(r"VARCHAR2\((\d+)\)", added.group(2), re.I)
            self.columns[added.group(1).upper()] = int(width.group(1)) if width else 0
            return
        name = (
            re.match(
                r"(?:CREATE (?:SEARCH |VECTOR )?INDEX|DROP INDEX) (\w+)", sql, re.I
            )
            .group(1)
            .upper()
        )
        if upper.startswith("DROP INDEX"):
            self.indexes = [row for row in self.indexes if str(row[0]).upper() != name]
        elif upper.startswith("CREATE SEARCH INDEX"):
            self.indexes.append(
                (name, "DOMAIN", None, "CONTEXT_V2", "VALID", "CONTENT")
            )
        elif upper.startswith("CREATE VECTOR INDEX"):
            self.indexes.append(
                (
                    name,
                    "VECTOR",
                    "INMEMORY_NEIGHBOR_GRAPH_HNSW",
                    None,
                    None,
                    "EMBEDDING",
                )
            )
        else:
            self.indexes.append((name, "NORMAL", None, None, None, "SCOPE_ID"))

    # -- the cursor ----------------------------------------------------------

    def execute(self, sql, binds=None, **kw):
        self._last = sql
        self.statements.append(sql)
        self.description = None
        upper = sql.upper()
        for view, err in self.read_errors.items():
            if view in upper:
                raise Exception(err)
        if not re.match(r"\s*(CREATE|ALTER|DROP)\b", sql, re.I):
            if "USER_" in upper:
                return
            if self.columns is None:
                raise Exception("ORA-00942: table or view does not exist")
            if (
                re.search(r"SELECT\s.*\bscope_id FROM", sql, re.I)
                and "SCOPE_ID" not in self.columns
            ):
                raise Exception('ORA-00904: "SCOPE_ID": invalid identifier')
            if re.match(r"\s*SELECT\s+\*", sql, re.I):
                self.description = [
                    (
                        name,
                        "DB_TYPE_VARCHAR" if width else "DB_TYPE_NUMBER",
                        width or None,
                        width or None,
                        None,
                        None,
                        True,
                    )
                    for name, width in self.columns.items()
                ]
            return
        for pattern, queue in self.errors.items():
            if queue and re.search(pattern, sql, re.I | re.S):
                err = queue.pop(0)
                if pattern in self.appears and not self._already_there(sql):
                    self._apply(sql)
                raise Exception(err)
        err = self._already_there(sql)
        if err:
            raise Exception(err)
        self._apply(sql)

    def fetchone(self):
        return (0,)

    def fetchall(self):
        last = self._last.upper()
        if not self.listed:
            return []
        if "USER_INDEXES" in last:
            return list(self.indexes)
        if "USER_TAB_COLUMNS" in last:
            return sorted((self.columns or {}).items())
        return []

    # -- what was sent -------------------------------------------------------

    def ddl(self):
        return [
            s for s in self.statements if re.match(r"\s*(CREATE|ALTER|DROP)\b", s, re.I)
        ]

    def column_reads(self):
        return [s for s in self.statements if "USER_TAB_COLUMNS" in s.upper()]

    def index_reads(self):
        return [s for s in self.statements if "USER_INDEXES" in s.upper()]


def _provider(cur, scope=None):
    p = oracle_plugin.OracleMemoryProvider()
    p._table = T
    p._scope_id = scope
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value = cur
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    return p


def _bootstrap(cur, scope=None, policy=None):
    p = _provider(cur, scope)
    with patch.dict(os.environ):
        os.environ.pop("HERMES_ORACLE_SCHEMA_POLICY", None)
        if policy:
            os.environ["HERMES_ORACLE_SCHEMA_POLICY"] = policy
        p._ensure_schema()
    return p


class _Case(unittest.TestCase):
    def setUp(self):
        oracle_plugin._SCHEMA_WARNINGS_LOGGED.clear()
        self.addCleanup(oracle_plugin._SCHEMA_WARNINGS_LOGGED.clear)
        sleeper = patch.object(oracle_plugin.time, "sleep")
        self.sleep = sleeper.start()
        self.addCleanup(sleeper.stop)

    def _quiet(self, cur, scope=None, policy=None):
        """A bootstrap that logs no warning and keeps none in health()."""
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p = _bootstrap(cur, scope, policy)
        self.assertEqual(p.health()["schema_warnings"], [])
        return p

    def _warned(self, cur, scope=None):
        """A bootstrap that warns: the provider and its WARNING lines."""
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            p = _bootstrap(cur, scope)
        return p, [r.getMessage() for r in logs.records if r.levelname == "WARNING"]

    def waits(self):
        return [call.args[0] for call in self.sleep.call_args_list]


class TestTheFakeSchema(unittest.TestCase):
    def test_columns_are_those_of_the_ddl(self):
        self.assertEqual(len(COLUMNS), 16)
        self.assertEqual(len([w for w in COLUMNS.values() if w]), 9)
        self.assertEqual(
            sorted(FIRST_RELEASE),
            ["AGENT_ID", "CONTENT", "EMBEDDING", "MEMORY_ID", "ROLE", "SESSION_ID"],
        )

    def test_the_sequence_before_this_change(self):
        self.assertEqual((len(FULL), len(FULL_SCOPED)), (13, 15))


class TestCurrentSchema(_Case):
    def test_a_start_on_a_current_schema_sends_no_ddl(self):
        cur = FakeCursor(COLUMNS, INDEXES)
        p = self._quiet(cur)
        self.assertEqual(cur.ddl(), [])
        self.assertEqual(p.health()["vector_index"], "HNSW")
        self.assertEqual(p._column_widths, oracle_plugin._DDL_COLUMN_WIDTHS)

    def test_with_a_bound_scope_it_sends_none_either(self):
        cur = FakeCursor(SCOPED_COLUMNS, INDEXES + [SCOPE])
        p = self._quiet(cur, scope=ALICE)
        self.assertEqual(cur.ddl(), [])
        self.assertEqual(p._column_widths["SCOPE_ID"], 300)

    def test_scope_column_of_another_session_is_no_concern_without_a_scope(self):
        for columns, indexes in (
            (SCOPED_COLUMNS, INDEXES + [SCOPE]),
            (COLUMNS, INDEXES),
        ):
            cur = FakeCursor(columns, indexes)
            self._quiet(cur)
            self.assertEqual(cur.ddl(), [])

    def test_the_dictionary_is_read_once_for_columns_and_once_for_indexes(self):
        cur = FakeCursor(COLUMNS, INDEXES)
        self._quiet(cur)
        self.assertEqual((len(cur.column_reads()), len(cur.index_reads())), (1, 1))

    def test_every_start_of_a_process_and_of_another_sends_none(self):
        cur = FakeCursor(COLUMNS, INDEXES)
        for _ in range(3):
            self._quiet(cur)
        self.assertEqual(cur.ddl(), [])

    def test_width_drift_is_still_reported_and_nothing_is_sent_for_it(self):
        cur = FakeCursor(dict(COLUMNS, MEMORY_ID=64, ROLE=32), INDEXES)
        p, lines = self._warned(cur)
        self.assertEqual(cur.ddl(), [])
        self.assertEqual(len(lines), 2, lines)
        self.assertIn(f"{T}.MEMORY_ID holds 64 characters", "\n".join(lines))
        self.assertEqual(p._column_widths["MEMORY_ID"], 64)

    def test_absent_vector_index_is_sent_again_and_warned_about_as_before(self):
        """A database without a vector pool refuses the index on every start:
        that one statement is the only one sent, and the warning stays."""
        refused = "ORA-51962: The vector memory area is out of space for the current container."
        cur = FakeCursor(
            COLUMNS, [PK, TXT], errors={"CREATE VECTOR INDEX": [refused] * 2}
        )
        for _ in range(2):
            oracle_plugin._SCHEMA_WARNINGS_LOGGED.clear()
            p, lines = self._warned(cur)
            self.assertEqual(
                lines,
                [
                    f"Oracle memory schema: no vector index on {T}.EMBEDDING (creating it failed: {refused})"
                    ": vector search compares every row"
                ],
            )
            self.assertEqual(p.health()["vector_index"], "none")
        self.assertEqual(cur.ddl(), [VECTOR_INDEX] * 2)
        self.assertEqual(self.waits(), [])


class TestPartialSchema(_Case):
    def test_an_empty_schema_gets_the_whole_sequence_in_the_same_order(self):
        cur = FakeCursor()
        p = self._quiet(cur)
        self.assertEqual(cur.ddl(), FULL)
        self.assertEqual(cur.columns, COLUMNS)
        self.assertEqual(cur.indexes, [PK, TXT, HNSW])
        self.assertEqual(p._column_widths, oracle_plugin._DDL_COLUMN_WIDTHS)

    def test_an_empty_schema_with_a_bound_scope(self):
        cur = FakeCursor()
        self._quiet(cur, scope=ALICE)
        self.assertEqual(cur.ddl(), FULL_SCOPED)
        self.assertEqual(cur.columns, SCOPED_COLUMNS)
        self.assertEqual(cur.indexes, [PK, TXT, HNSW, SCOPE])

    def test_the_start_after_the_first_one_sends_nothing(self):
        cur = FakeCursor()
        self._quiet(cur, scope=ALICE)
        del cur.statements[:]
        self._quiet(cur, scope=ALICE)
        self.assertEqual(cur.ddl(), [])

    def test_one_missing_column_sends_exactly_its_statement(self):
        for column, _ in oracle_plugin._UPGRADE_COLUMNS:
            with self.subTest(column=column):
                cur = FakeCursor(
                    {k: v for k, v in COLUMNS.items() if k != column.upper()}, INDEXES
                )
                self._quiet(cur)
                self.assertEqual(cur.ddl(), [_add(column)])
                self.assertEqual(cur.columns, COLUMNS)

    def test_one_missing_index_sends_exactly_its_statement(self):
        for kept, statement in (([PK, HNSW], TEXT_INDEX), ([PK, TXT], VECTOR_INDEX)):
            with self.subTest(statement=statement):
                cur = FakeCursor(COLUMNS, kept)
                self._quiet(cur)
                self.assertEqual(cur.ddl(), [statement])

    def test_table_of_the_first_release_gets_every_later_column_in_order(self):
        cur = FakeCursor(FIRST_RELEASE, INDEXES)
        self._quiet(cur)
        self.assertEqual(
            cur.ddl(), [_add(column) for column, _ in oracle_plugin._UPGRADE_COLUMNS]
        )

    def test_a_bound_scope_adds_its_column_and_its_index_once(self):
        cur = FakeCursor(COLUMNS, INDEXES)
        self._quiet(cur, scope=ALICE)
        self.assertEqual(cur.ddl(), [SCOPE_COLUMN, SCOPE_INDEX])
        cur = FakeCursor(SCOPED_COLUMNS, INDEXES)
        self._quiet(cur, scope=ALICE)
        self.assertEqual(cur.ddl(), [SCOPE_INDEX])

    def test_index_on_the_columns_under_another_name_counts_as_there(self):
        """Before, the statement was sent and the database answered "already
        indexed" (ORA-29879, ORA-01408). Nothing is sent for it now."""
        other = [
            PK,
            ("CUSTOM_TEXT", "DOMAIN", None, "CONTEXT", "VALID", "CONTENT"),
            (
                "CUSTOM_VECTOR",
                "VECTOR",
                "NEIGHBOR_PARTITIONS_IVF",
                None,
                None,
                "EMBEDDING",
            ),
            ("CUSTOM_SCOPE", "NORMAL", None, None, None, "SCOPE_ID"),
        ]
        cur = FakeCursor(SCOPED_COLUMNS, other)
        p = self._quiet(cur, scope=ALICE)
        self.assertEqual(cur.ddl(), [])
        self.assertEqual(p.health()["vector_index"], "IVF")

    def test_index_that_only_starts_with_the_scope_column_is_not_the_scope_index(self):
        wider = [
            ("CUSTOM_PAIR", "NORMAL", None, None, None, "SCOPE_ID"),
            ("CUSTOM_PAIR", "NORMAL", None, None, None, "ROLE"),
        ]
        cur = FakeCursor(SCOPED_COLUMNS, INDEXES + wider)
        _bootstrap(cur, scope=ALICE)
        self.assertEqual(cur.ddl(), [SCOPE_INDEX])

    def test_index_name_taken_by_another_index_is_reported_as_before(self):
        """The name of the text index on another column: the statement used
        to answer ORA-00955 and the missing text index was a warning. The
        warning stays; the statement is no longer sent."""
        taken = (f"{T}_TXT_IDX", "DOMAIN", None, "CONTEXT_V2", "VALID", "METADATA")
        cur = FakeCursor(COLUMNS, [PK, taken, HNSW])
        p, lines = self._warned(cur)
        self.assertEqual(cur.ddl(), [])
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(f"no Oracle Text index on {T}.CONTENT:", lines[0])

    def test_failed_text_index_is_dropped_and_created_again(self):
        cur = FakeCursor(COLUMNS, [PK, TXT_FAILED, HNSW])
        p, lines = self._warned(cur)
        self.assertEqual(cur.ddl(), [f"DROP INDEX {T}_TXT_IDX FORCE", TEXT_INDEX])
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("marked FAILED", lines[0])
        self.assertEqual(p.health()["schema_warnings"], [])
        self.assertEqual(cur.indexes, [PK, HNSW, TXT])

    def test_failed_text_index_that_cannot_be_dropped_still_stops_the_start(self):
        cur = FakeCursor(
            COLUMNS,
            [PK, TXT_FAILED, HNSW],
            errors={"DROP INDEX": ["ORA-01031: insufficient privileges"]},
        )
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            with self.assertRaisesRegex(RuntimeError, "ORA-29861"):
                _bootstrap(cur)
        self.assertEqual(cur.ddl(), [f"DROP INDEX {T}_TXT_IDX FORCE", TEXT_INDEX])

    def test_a_start_that_sent_ddl_reads_the_dictionary_once_more(self):
        """Before: one column read and two index reads on every start. A
        start that sends a statement now makes one read more than that."""
        cur = FakeCursor(
            {k: v for k, v in COLUMNS.items() if k != "TURN_INDEX"}, INDEXES
        )
        self._quiet(cur)
        self.assertEqual((len(cur.column_reads()), len(cur.index_reads())), (2, 2))


class TestLostRace(_Case):
    """ORA-14411 and ORA-00054 say another session was in the way, not that
    the statement is wrong."""

    MISSING_COLUMN = {k: v for k, v in COLUMNS.items() if k != "TURN_INDEX"}
    TURN_INDEX = r"ADD \(turn_index"

    def test_object_there_on_the_second_look_is_success(self):
        for race in RACES:
            for name, cur, statement in (
                (
                    "column",
                    FakeCursor(
                        self.MISSING_COLUMN,
                        INDEXES,
                        errors={self.TURN_INDEX: [race]},
                        appears=[self.TURN_INDEX],
                    ),
                    _add("turn_index"),
                ),
                (
                    "text index",
                    FakeCursor(
                        COLUMNS,
                        [PK, HNSW],
                        errors={"CREATE SEARCH INDEX": [race]},
                        appears=["CREATE SEARCH INDEX"],
                    ),
                    TEXT_INDEX,
                ),
                (
                    "vector index",
                    FakeCursor(
                        COLUMNS,
                        [PK, TXT],
                        errors={"CREATE VECTOR INDEX": [race]},
                        appears=["CREATE VECTOR INDEX"],
                    ),
                    VECTOR_INDEX,
                ),
            ):
                with self.subTest(race=race[:9], step=name):
                    self.sleep.reset_mock()
                    self._quiet(cur)
                    self.assertEqual(cur.ddl(), [statement])
                    self.assertEqual(self.waits(), [])

    def test_scope_column_and_index_there_on_the_second_look(self):
        for race in RACES:
            with self.subTest(race=race[:9]):
                cur = FakeCursor(
                    COLUMNS,
                    INDEXES,
                    errors={"scope_id": [race, race]},
                    appears=["scope_id"],
                )
                self._quiet(cur, scope=ALICE)
                self.assertEqual(cur.ddl(), [SCOPE_COLUMN, SCOPE_INDEX])
                self.assertEqual(cur.columns, SCOPED_COLUMNS)

    def test_still_missing_is_retried_once_after_a_wait(self):
        for race in RACES:
            with self.subTest(race=race[:9]):
                self.sleep.reset_mock()
                cur = FakeCursor(
                    self.MISSING_COLUMN, INDEXES, errors={self.TURN_INDEX: [race]}
                )
                self._quiet(cur)
                self.assertEqual(cur.ddl(), [_add("turn_index")] * 2)
                self.assertEqual(self.waits(), [oracle_plugin._DDL_RACE_WAIT_SECS])
                self.assertEqual(cur.columns, COLUMNS)

    def test_retry_answered_already_there_is_success(self):
        """The other session created the object during the wait."""
        cur = FakeCursor(
            self.MISSING_COLUMN, INDEXES, errors={self.TURN_INDEX: [RACES[0]]}
        )
        self.sleep.side_effect = lambda secs: cur.columns.update(TURN_INDEX=0)
        self._quiet(cur)
        self.assertEqual(cur.ddl(), [_add("turn_index")] * 2)

    def test_still_missing_after_the_retry_is_one_warning_that_names_the_race(self):
        for race in RACES:
            with self.subTest(race=race[:9]):
                oracle_plugin._SCHEMA_WARNINGS_LOGGED.clear()
                self.sleep.reset_mock()
                cur = FakeCursor(
                    self.MISSING_COLUMN, INDEXES, errors={self.TURN_INDEX: [race, race]}
                )
                p, lines = self._warned(cur)
                self.assertEqual(cur.ddl(), [_add("turn_index")] * 2)
                self.assertEqual(self.waits(), [oracle_plugin._DDL_RACE_WAIT_SECS])
                self.assertEqual(len(lines), 1, lines)
                self.assertIn("creating the column turn_index failed", lines[0])
                self.assertIn(LOST, lines[0])
                self.assertIn("still missing after one retry", lines[0])
                self.assertIn(race, lines[0])
                self.assertEqual(
                    p.health()["schema_warnings"],
                    [lines[0].removeprefix("Oracle memory schema: ")],
                )

    def test_index_still_missing_after_the_retry_is_one_warning_too(self):
        cur = FakeCursor(
            COLUMNS, [PK, HNSW], errors={"CREATE SEARCH INDEX": [RACES[1]] * 2}
        )
        p, lines = self._warned(cur)
        self.assertEqual(cur.ddl(), [TEXT_INDEX] * 2)
        self.assertEqual(len(lines), 1, lines)
        self.assertIn(
            f"no Oracle Text index on {T}.CONTENT (creating it failed: it {LOST}",
            lines[0],
        )
        self.assertIn("ORA-00054", lines[0])
        self.assertEqual(len(p.health()["schema_warnings"]), 1)

    def test_object_there_after_the_retry_lost_again_is_success(self):
        cur = FakeCursor(
            self.MISSING_COLUMN, INDEXES, errors={self.TURN_INDEX: [RACES[0], RACES[1]]}
        )
        # Missing when the first error is looked into, there when the second is.
        looks = []
        read = cur.fetchall

        def fetchall():
            if "USER_TAB_COLUMNS" in cur._last.upper():
                looks.append(1)
                if len(looks) == 3:  # the start, the first error, the second error
                    cur.columns["TURN_INDEX"] = 0
            return read()

        cur.fetchall = fetchall
        self._quiet(cur)
        self.assertEqual(cur.ddl(), [_add("turn_index")] * 2)

    def test_real_error_is_reported_as_before_and_not_retried(self):
        denied = "ORA-01031: insufficient privileges"
        cur = FakeCursor(
            self.MISSING_COLUMN, INDEXES, errors={self.TURN_INDEX: [denied]}
        )
        p, lines = self._warned(cur)
        self.assertEqual(
            lines,
            [f"Oracle memory schema: creating the column turn_index failed: {denied}"],
        )
        self.assertEqual(
            p.health()["schema_warnings"],
            [f"creating the column turn_index failed: {denied}"],
        )
        self.assertEqual(cur.ddl(), [_add("turn_index")])
        self.assertEqual(self.waits(), [])

    def test_real_error_on_the_retry_is_reported_as_itself(self):
        denied = "ORA-01031: insufficient privileges"
        cur = FakeCursor(
            self.MISSING_COLUMN, INDEXES, errors={self.TURN_INDEX: [RACES[0], denied]}
        )
        p, lines = self._warned(cur)
        self.assertEqual(
            lines,
            [f"Oracle memory schema: creating the column turn_index failed: {denied}"],
        )
        self.assertNotIn(LOST, lines[0])
        self.assertEqual(cur.ddl(), [_add("turn_index")] * 2)

    def test_missing_scope_column_after_a_lost_race_stops_the_start_and_says_so(self):
        cur = FakeCursor(
            COLUMNS, INDEXES + [SCOPE], errors={r"ADD \(scope_id": [RACES[0]] * 2}
        )
        with self.assertRaises(RuntimeError) as stopped:
            _bootstrap(cur, scope=ALICE)
        self.assertIn(
            f"{T} has no SCOPE_ID column (adding it failed: it {LOST}",
            str(stopped.exception),
        )
        self.assertEqual(cur.ddl(), [SCOPE_COLUMN] * 2)

    def test_the_waits_of_one_start_are_bounded(self):
        """Every statement of an old table loses twice: each is retried once,
        and the waits together stay within the budget of one start."""
        cur = FakeCursor(
            FIRST_RELEASE, INDEXES, errors={"ALTER TABLE": [RACES[0]] * 20}
        )
        p, lines = self._warned(cur)
        self.assertEqual(
            cur.ddl(),
            [
                s
                for column, _ in oracle_plugin._UPGRADE_COLUMNS
                for s in [_add(column)] * 2
            ],
        )
        self.assertEqual(len(lines), 10)
        self.assertEqual(len(p.health()["schema_warnings"]), 10)
        self.assertEqual(sum(self.waits()), oracle_plugin._DDL_RACE_WAIT_MAX_SECS)
        self.assertLessEqual(oracle_plugin._DDL_RACE_WAIT_MAX_SECS, 3.0)
        self.assertLessEqual(max(self.waits()), oracle_plugin._DDL_RACE_WAIT_SECS)

    def test_race_codes_are_not_already_there_codes(self):
        self.assertEqual(oracle_plugin._DDL_RACE_CODES, ("ORA-14411", "ORA-00054"))
        self.assertEqual(
            oracle_plugin._DDL_ALREADY_EXISTS,
            ("ORA-00955", "ORA-01430", "ORA-01408", "ORA-29879", "ORA-29880"),
        )


class TestDictionaryCannotAnswer(_Case):
    """The table belongs to another schema and is reached through a synonym,
    or the read fails: the dictionary lists nothing, which says nothing about
    the table. The start then runs as it did before."""

    def test_table_the_dictionary_does_not_list_gets_the_whole_sequence(self):
        for scope, columns, indexes, full in (
            (None, COLUMNS, INDEXES, FULL),
            (ALICE, SCOPED_COLUMNS, INDEXES + [SCOPE], FULL_SCOPED),
        ):
            with self.subTest(scope=scope):
                cur = FakeCursor(columns, indexes, listed=False)
                p = self._quiet(cur, scope=scope)
                self.assertEqual(cur.ddl(), full)
                self.assertEqual(p.health()["vector_index"], "unknown")
                # The widths come from the table's own description, as before.
                self.assertEqual(p._column_widths["MEMORY_ID"], 128)

    def test_failed_column_read_gets_the_whole_sequence(self):
        cur = FakeCursor(
            COLUMNS,
            INDEXES,
            read_errors={
                "USER_TAB_COLUMNS": "ORA-03113: end-of-file on communication channel"
            },
        )
        self._quiet(cur)
        self.assertEqual(cur.ddl(), FULL)

    def test_both_reads_failing_gets_the_whole_sequence(self):
        gone = "ORA-00942: table or view does not exist"
        cur = FakeCursor(
            COLUMNS,
            INDEXES,
            read_errors={"USER_TAB_COLUMNS": gone, "USER_INDEXES": gone},
        )
        self._quiet(cur)
        self.assertEqual(cur.ddl(), FULL)

    def test_unlisted_indexes_of_a_listed_table_are_sent_as_before(self):
        """The columns are known, so no column statement is sent; nothing is
        known about the indexes, so their statements are."""
        cur = FakeCursor(
            COLUMNS,
            INDEXES,
            read_errors={"USER_INDEXES": "ORA-01031: insufficient privileges"},
        )
        self._quiet(cur)
        self.assertEqual(cur.ddl(), [TEXT_INDEX, VECTOR_INDEX])
        cur = FakeCursor({k: v for k, v in COLUMNS.items() if k != "TURN_ID"}, [])
        self._quiet(cur)
        self.assertEqual(cur.ddl(), [TEXT_INDEX, VECTOR_INDEX, _add("turn_id")])

    def test_nothing_is_called_missing_on_an_empty_read(self):
        """A race error on a table the dictionary does not list is reported
        with its own text, as before: no retry, and no claim about what is
        missing."""
        for race in RACES:
            with self.subTest(race=race[:9]):
                oracle_plugin._SCHEMA_WARNINGS_LOGGED.clear()
                cur = FakeCursor(
                    COLUMNS, INDEXES, listed=False, errors={r"ADD \(turn_index": [race]}
                )
                p, lines = self._warned(cur)
                self.assertEqual(
                    lines,
                    [
                        f"Oracle memory schema: creating the column turn_index failed: {race}"
                    ],
                )
                self.assertEqual(
                    p.health()["schema_warnings"],
                    [f"creating the column turn_index failed: {race}"],
                )
                self.assertEqual(cur.ddl(), FULL)
                self.assertEqual(self.waits(), [])

    def test_index_race_on_an_unlisted_table_is_reported_as_before(self):
        cur = FakeCursor(
            COLUMNS, INDEXES, listed=False, errors={"CREATE SEARCH INDEX": [RACES[1]]}
        )
        p, lines = self._warned(cur)
        self.assertEqual(
            lines, [f"Oracle memory schema: creating the text index failed: {RACES[1]}"]
        )
        self.assertEqual(cur.ddl(), FULL)
        self.assertEqual(self.waits(), [])

    def test_race_on_a_table_this_start_created_is_judged_by_the_dictionary(self):
        """Two processes bootstrap an empty schema together: the dictionary
        listed nothing at the start, and lists the table by the time a
        statement loses the race."""
        for race in RACES:
            with self.subTest(race=race[:9]):
                cur = FakeCursor(
                    errors={r"ADD \(created_at": [race], "CREATE VECTOR INDEX": [race]},
                    appears=["CREATE VECTOR INDEX"],
                )
                self._quiet(cur)
                self.assertEqual(cur.ddl(), FULL)
                self.assertEqual(self.waits(), [])
                self.assertEqual(cur.indexes, [PK, TXT, HNSW])

    def test_table_created_by_another_session_meanwhile(self):
        cur = FakeCursor(errors={"CREATE TABLE": [RACES[0]]}, appears=["CREATE TABLE"])
        self._quiet(cur)
        self.assertEqual(cur.ddl(), FULL)

    def test_no_table_and_no_right_to_create_one_fails_the_start_as_before(self):
        cur = FakeCursor(
            errors={"CREATE TABLE": ["ORA-01031: insufficient privileges"]}
        )
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            with self.assertRaisesRegex(Exception, "ORA-00942"):
                _bootstrap(cur)
        self.assertIn(f"creating table {T} failed: ORA-01031", "\n".join(logs.output))
        self.assertEqual(cur.ddl(), FULL)


class TestUnchanged(_Case):
    def test_require_existing_sends_no_ddl(self):
        for columns, indexes in ((COLUMNS, INDEXES), (FIRST_RELEASE, [PK, HNSW])):
            with self.subTest(columns=len(columns)):
                oracle_plugin._SCHEMA_WARNINGS_LOGGED.clear()
                cur = FakeCursor(columns, indexes)
                p = _bootstrap(cur, policy="REQUIRE_EXISTING")
                self.assertEqual(cur.ddl(), [])
                self.assertEqual(
                    (len(cur.column_reads()), len(cur.index_reads())), (1, 1)
                )
                self.assertEqual(
                    len(p.health()["schema_warnings"]), 0 if TXT in indexes else 1
                )

    def test_require_existing_without_the_scope_column_names_the_statement(self):
        cur = FakeCursor(COLUMNS, INDEXES)
        with self.assertRaisesRegex(RuntimeError, re.escape(SCOPE_COLUMN)):
            _bootstrap(cur, scope=ALICE, policy="REQUIRE_EXISTING")
        self.assertEqual(cur.ddl(), [])

    def _every_start(self):
        """(name, cursor) after a bootstrap of every kind of start above."""
        race = RACES[0]
        starts = {
            "empty": (FakeCursor(), ALICE),
            "current": (FakeCursor(SCOPED_COLUMNS, INDEXES + [SCOPE]), ALICE),
            "first release": (FakeCursor(FIRST_RELEASE, [PK]), ALICE),
            "narrow": (FakeCursor(dict(COLUMNS, MEMORY_ID=64, ROLE=32), INDEXES), None),
            "unlisted": (
                FakeCursor(SCOPED_COLUMNS, INDEXES + [SCOPE], listed=False),
                ALICE,
            ),
            "unreadable": (
                FakeCursor(
                    COLUMNS,
                    INDEXES,
                    read_errors={"USER_TAB_COLUMNS": "ORA-03113: gone"},
                ),
                None,
            ),
            "lost races": (
                FakeCursor(
                    FIRST_RELEASE,
                    [PK],
                    errors={"ALTER TABLE": [race] * 30, "INDEX": [race] * 6},
                ),
                ALICE,
            ),
            "failed text index": (FakeCursor(COLUMNS, [PK, TXT_FAILED, HNSW]), None),
        }
        for name, (cur, scope) in starts.items():
            oracle_plugin._SCHEMA_WARNINGS_LOGGED.clear()
            try:
                _bootstrap(cur, scope)
            except RuntimeError:
                self.assertEqual(
                    name, "lost races"
                )  # the scope column is still missing
            yield name, cur

    def test_no_start_modifies_or_drops_anything(self):
        """This change takes statements away and adds none: no start sends a
        MODIFY, and the only DROP is the repair of the FAILED text index."""
        seen = 0
        for name, cur in self._every_start():
            with self.subTest(start=name):
                for s in cur.statements:
                    self.assertNotRegex(s, r"(?i)\bMODIFY\b", s)
                    self.assertNotRegex(
                        s, r"(?i)\b(RENAME|TRUNCATE|DELETE|UPDATE|INSERT)\b", s
                    )
                drops = [s for s in cur.statements if re.search(r"(?i)\bDROP\b", s)]
                self.assertEqual(
                    drops,
                    (
                        [f"DROP INDEX {T}_TXT_IDX FORCE"]
                        if name == "failed text index"
                        else []
                    ),
                )
                seen += len(cur.ddl())
        self.assertGreater(seen, 60)

    def test_every_statement_sent_is_one_the_bootstrap_sent_before(self):
        allowed = set(FULL_SCOPED) | {f"DROP INDEX {T}_TXT_IDX FORCE"}
        for name, cur in self._every_start():
            with self.subTest(start=name):
                self.assertEqual([s for s in cur.ddl() if s not in allowed], [])
                # ... and in the order it sent them
                order = [
                    FULL_SCOPED.index(s)
                    for s in dict.fromkeys(cur.ddl())
                    if s in FULL_SCOPED
                ]
                self.assertEqual(order, sorted(order))

    def test_the_ddl_itself_names_no_modify_and_no_drop(self):
        text = "\n".join(
            [
                oracle_plugin.TABLE_DDL,
                oracle_plugin.TEXT_INDEX_DDL,
                oracle_plugin.VECTOR_INDEX_DDL,
                oracle_plugin._SCOPE_COLUMN_DDL,
                oracle_plugin._SCOPE_INDEX_DDL,
                *(
                    f"{column} {definition}"
                    for column, definition in oracle_plugin._UPGRADE_COLUMNS
                ),
            ]
        )
        self.assertNotRegex(text, r"(?i)\b(MODIFY|DROP)\b")

    def test_shared_bootstrap_hands_on_what_the_one_start_found(self):
        oracle_plugin._reset_pool_registry()
        self.addCleanup(oracle_plugin._reset_pool_registry)
        cur = FakeCursor(dict(COLUMNS, MEMORY_ID=64), [PK, TXT])
        first, second = _provider(cur), _provider(cur)
        first._schema_policy = second._schema_policy = ""
        refused = {
            "CREATE VECTOR INDEX": [
                "ORA-51962: The vector memory area is out of space for the current container."
            ]
        }
        cur.errors = refused
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            first._bootstrap_schema("key", 1.0)
        second._bootstrap_schema("key", 1.0)
        self.assertEqual(cur.ddl(), [VECTOR_INDEX])
        self.assertEqual(len(first.health()["schema_warnings"]), 2)
        self.assertEqual(
            second.health()["schema_warnings"], first.health()["schema_warnings"]
        )
        self.assertEqual(second._column_widths["MEMORY_ID"], 64)


if __name__ == "__main__":
    unittest.main()
