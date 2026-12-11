"""#64: the built-in memory mirror goes through the background writer.

on_memory_write() used to mirror a write of the built-in memory tool with one
attempt on the caller's thread. It now queues the write as one unit for the
provider's single writer thread, so it gets the bounded retry ladder of the
turn rows (_write_item_with_retry). What is pinned here:

- the statements are the ones the mirror ran before: the same INSERT call
  (md_ id, session, role, target, metadata with kind and bare host id,
  embedded) and the same DELETE of the previous entry's mirror;
- a unit is retried as a whole and cannot store a second copy: its id is
  fixed when it is queued, and a retry first looks the id up;
- a replace is one transaction (#87): its INSERT and its DELETE are committed
  together or not at all, so a DELETE that fails on every attempt leaves the
  previous mirror as the only row of the entry;
- two writes made in order are applied in order, also across a retry;
- a unit that still fails is one WARNING and one write_failures count; without
  a pool it goes to a live provider of the same scope and agent id, or is a
  WARNING and a write_drops count;
- shutdown drains the queue, and stops the ladder;
- the caller is never slowed by the database and never sees an exception.

Fully mocked; no database. The tests of the transaction run the provider's
own statements against a small table that keeps what a session wrote to
itself until the session commits (_Database)."""

import logging
import os
import re
import sys
import threading
import time
import unittest
from typing import Callable
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
import __init__ as oracle_plugin

ZERO = {"background": 0, "lifecycle": 0}
MD_ID = re.compile(r"md_[0-9a-f]{16}")
BUSY = "DPY-4005: timed out waiting for the connection pool\nHelp: see the manual"


class _Recorded(oracle_plugin.OracleMemoryProvider):
    """A provider with a log of what reaches the database: ("insert", kwargs)
    for each _insert call, ("sql", statement, binds) for each statement of a
    cursor, and the name of the thread each of them ran on."""

    def __init__(self) -> None:
        super().__init__()
        self.log: list = []
        self.threads: list = []
        self.conn, self.cur = MagicMock(), MagicMock()


def _pooled(session_id="sess-1"):
    """A recorded provider with a mocked pool, as a successful initialize()
    leaves one."""
    p = _Recorded()
    conn, cur = p.conn, p.cur
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = 1
    cur.fetchall.return_value = []
    cur.fetchone.return_value = None  # the id of a retried insert is not stored yet
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    p._initialized = True
    p._session_id = session_id
    p._table = "HERMES_AGENT_MEMORY"

    def insert(**kw):
        p.threads.append(threading.current_thread().name)
        p.log.append(("insert", kw))

    def execute(sql, binds=None):
        p.threads.append(threading.current_thread().name)
        p.log.append(("sql", " ".join(sql.split()), binds))

    p._insert = MagicMock(side_effect=insert)
    cur.execute.side_effect = execute
    return p


def _dead(initialized=True, session_id="sess-1"):
    """A provider without a pool: shut down (initialized once), or one whose
    start-up failed."""
    p = oracle_plugin.OracleMemoryProvider()
    p._initialized = initialized
    p._session_id = session_id
    p._write_stop.set()
    return p


def _drain(p):
    """Let the background writer finish its queue, then tell it to stop. The
    stop is set only once the queue is done: set earlier, it would end a
    retry ladder as a shutdown does. The idle writer then ends on its own."""
    deadline = time.monotonic() + 10
    while p._write_queue.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.005)
    assert (
        not p._write_queue.unfinished_tasks
    ), "the background writer did not finish its queue"
    p._write_stop.set()


def _steps(p):
    """The log as short words: insert, lookup, delete. The row count that
    health() reads is not a write and is left out."""
    out = []
    for entry in p.log:
        if entry[0] == "insert":
            out.append("insert")
        elif entry[1].startswith("SELECT COUNT(*)"):
            continue
        elif entry[1].startswith("SELECT"):
            out.append("lookup")
        elif entry[1].startswith("DELETE"):
            out.append("delete")
        else:
            out.append(entry[1])
    return out


def _inserted(p):
    """The content of every row an INSERT stored, in order."""
    return [entry[1]["content"] for entry in p.log if entry[0] == "insert"]


def _messages(cm):
    return [r.getMessage() for r in cm.records]


def _fast_ladder():
    return patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.01)


class TestSameStatementsOnTheWriterThread(unittest.TestCase):
    def test_add_is_the_same_insert(self):
        p = _pooled()
        with patch.dict(os.environ, {"HERMES_HOST_ID": "host-a"}):
            p.on_memory_write("add", "user", "likes tea", {"tool_name": "memory"})
            _drain(p)
        self.assertEqual(_steps(p), ["insert"])
        kw = p.log[0][1]
        self.assertTrue(MD_ID.fullmatch(kw.pop("memory_id")))
        self.assertIsNone(
            kw.pop("scope")
        )  # the unit carries the scope it was queued under; None here
        self.assertEqual(
            kw,
            {
                "session_id": "sess-1",
                "role": "fact",
                "content": "likes tea",
                "target": "user",
                "metadata": {
                    "tool_name": "memory",
                    "kind": "builtin",
                    "host": "host-a",
                },
            },
        )  # no embed=False: the row is embedded, as before
        self.assertEqual(p.threads, ["oracle-write-worker"])
        self.assertNotEqual(threading.current_thread().name, "oracle-write-worker")

    def test_replace_inserts_the_new_entry_then_deletes_the_previous_mirror(self):
        p = _pooled()
        p._agent_id = "agent-a"
        with patch.dict(os.environ, {"HERMES_HOST_ID": "host-a"}):
            p.on_memory_write(
                "replace",
                "memory",
                "new entry",
                {
                    "previous_content": "old entry",
                    "old_text": "old",
                    "tool_name": "memory",
                },
            )
            _drain(p)
        self.assertEqual(_steps(p), ["insert", "delete"])
        kw = p.log[0][1]
        self.assertEqual(kw["content"], "new entry")
        self.assertEqual(
            kw["metadata"], {"tool_name": "memory", "kind": "builtin", "host": "host-a"}
        )
        _, sql, binds = p.log[1]
        self.assertIn("DELETE /*+ NO_PARALLEL */ FROM HERMES_AGENT_MEMORY", sql)
        self.assertIn("memory_id LIKE 'md\\_%' ESCAPE '\\'", sql)
        self.assertIn("DBMS_LOB.COMPARE(content, TO_CLOB(:c)) = 0", sql)
        self.assertEqual(
            binds,
            {"aid": "agent-a", "tgt": "memory", "host": "host-a", "c": "old entry"},
        )
        p.conn.commit.assert_called_once()
        self.assertEqual(set(p.threads), {"oracle-write-worker"})

    def test_remove_deletes_only(self):
        p = _pooled()
        p.on_memory_write("remove", "user", "", {"previous_content": "gone"})
        _drain(p)
        self.assertEqual(_steps(p), ["delete"])
        self.assertEqual(p.log[0][2]["c"], "gone")
        self.assertEqual(p.log[0][2]["tgt"], "user")
        self.assertEqual(p.threads, ["oracle-write-worker"])

    def test_the_cases_that_wrote_one_statement_or_none_still_do(self):
        p = _pooled()
        p.on_memory_write(
            "replace", "memory", "same", {"previous_content": "same"}
        )  # nothing to delete
        p.on_memory_write(
            "replace", "memory", "new", {}
        )  # no previous entry named: old mirror kept
        p.on_memory_write(
            "replace", "memory", "", {"previous_content": "old"}
        )  # nothing to store
        p.on_memory_write(
            "add", "elsewhere", "an entry"
        )  # an unknown target is "memory"
        _drain(p)
        self.assertEqual(_steps(p), ["insert", "insert", "delete", "insert"])
        self.assertEqual(_inserted(p), ["same", "new", "an entry"])
        self.assertEqual(p.log[2][2]["c"], "old")
        self.assertEqual(p.log[3][1]["target"], "memory")

    def test_a_call_that_wrote_nothing_queues_nothing(self):
        p = _pooled()
        p.on_memory_write("read", "memory", "an entry")  # not a mirrored action
        p.on_memory_write("add", "memory", "")
        p.on_memory_write("add", "memory", None)  # type: ignore[arg-type]
        p.on_memory_write(
            "remove", "memory", "", {"old_text": "gone"}
        )  # old_text is not authoritative
        p.on_memory_write("remove", "memory", "", {"previous_content": ""})
        p.on_memory_write("replace", "memory", "", {})
        self.assertTrue(p._write_queue.empty())
        self.assertIsNone(p._write_worker)  # no writer thread was started for them
        self.assertEqual(p.log, [])

    def test_session_and_host_are_those_of_the_call_not_of_the_write(self):
        # The row is built when the memory tool calls, on its thread and in
        # its environment; the writer stores it later, elsewhere.
        p = _pooled("sess-then")
        with (
            patch.object(p, "_ensure_write_worker"),
            patch.dict(os.environ, {"HERMES_HOST_ID": "host-then"}),
        ):
            p.on_memory_write(
                "replace", "memory", "new entry", {"previous_content": "old entry"}
            )
        p._session_id = "sess-later"
        with patch.dict(os.environ, {"HERMES_HOST_ID": "host-later"}):
            p._ensure_write_worker()
            _drain(p)
        self.assertEqual(_steps(p), ["insert", "delete"])
        self.assertEqual(p.log[0][1]["session_id"], "sess-then")
        self.assertEqual(p.log[0][1]["metadata"]["host"], "host-then")
        self.assertEqual(p.log[1][2]["host"], "host-then")

    def test_the_caller_s_metadata_is_not_changed(self):
        p = _pooled()
        meta = {
            "previous_content": "old entry",
            "old_text": "old",
            "tool_name": "memory",
        }
        p.on_memory_write("replace", "memory", "new entry", meta)
        _drain(p)
        self.assertEqual(
            meta,
            {"previous_content": "old entry", "old_text": "old", "tool_name": "memory"},
        )


class TestRetryLadder(unittest.TestCase):
    def test_a_transient_failure_is_retried_and_the_row_is_stored_once(self):
        p = _pooled()
        failing = iter([RuntimeError(BUSY)])

        def insert(**kw):
            p.log.append(("insert", kw))
            for err in failing:
                raise err

        p._insert.side_effect = insert
        with _fast_ladder(), self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p.on_memory_write("add", "memory", "likes tea")
            _drain(p)
        # The second attempt looks the id up before it inserts again.
        self.assertEqual(_steps(p), ["insert", "lookup", "insert"])
        self.assertEqual(p.log[0][1], p.log[2][1])  # the same row under the same id
        self.assertEqual(
            p.log[1][1], "SELECT 1 FROM HERMES_AGENT_MEMORY WHERE memory_id = :id"
        )
        self.assertEqual(p.log[1][2], {"id": p.log[0][1]["memory_id"]})
        h = p.health()
        self.assertEqual((h["write_failures"], h["write_drops"]), (0, ZERO))

    def test_a_retry_cannot_store_a_second_copy(self):
        # The first attempt's INSERT was committed but its answer was lost:
        # the retry finds the id and does not insert again. (An add: the
        # INSERT of a replace is committed with its DELETE, see
        # TestAReplaceIsOneTransaction.)
        p = _pooled()

        def insert(**kw):
            p.log.append(("insert", kw))
            p.cur.fetchone.return_value = (1,)  # the row is in the table now
            raise RuntimeError(
                "DPY-4011: the database or network closed the connection"
            )

        p._insert.side_effect = insert
        with _fast_ladder(), self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p.on_memory_write("add", "memory", "new entry")
            _drain(p)
        self.assertEqual(_steps(p), ["insert", "lookup"])
        self.assertEqual(p.health()["write_failures"], 0)

    def test_a_failed_delete_is_retried_together_with_the_insert(self):
        # replace is one unit of two statements in one transaction (#87):
        # when the second fails nothing was committed, and the unit runs
        # again from its INSERT, under the same id.
        p = _pooled()
        failing = iter(
            [RuntimeError("ORA-03113: end-of-file on communication channel")]
        )

        def execute(sql, binds=None):
            p.log.append(("sql", " ".join(sql.split()), binds))
            for err in failing:
                raise err

        p.cur.execute.side_effect = execute
        with _fast_ladder(), self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p.on_memory_write(
                "replace",
                "user",
                "likes green tea",
                {"previous_content": "likes black tea"},
            )
            _drain(p)
        self.assertEqual(_steps(p), ["insert", "delete", "lookup", "insert", "delete"])
        self.assertEqual(p.log[0][1], p.log[3][1])  # the same row under the same id
        self.assertEqual(p.log[1][1:], p.log[4][1:])
        p.conn.rollback.assert_called_once()
        p.conn.commit.assert_called_once()
        self.assertEqual(p.health()["write_failures"], 0)

    def test_an_exhausted_ladder_is_one_warning_and_one_count(self):
        p = _pooled()

        def insert(**kw):
            p.threads.append(threading.current_thread().name)
            raise RuntimeError(BUSY)

        p._insert.side_effect = insert
        with (
            _fast_ladder(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_memory_write("add", "memory", "user prefers metric units")
            _drain(p)
        self.assertEqual(p._insert.call_count, oracle_plugin._BG_INSERT_ATTEMPTS)
        self.assertEqual(
            len({c.kwargs["memory_id"] for c in p._insert.call_args_list}), 1
        )
        self.assertEqual(
            _messages(cm),
            [
                "oracle memory mirror failed: DPY-4005: timed out waiting for the connection pool; "
                "kind=builtin action=add step=insert target=memory session=sess-1"
            ],
        )  # the error's first line; never the row content
        self.assertEqual(set(p.threads), {"oracle-write-worker"})
        h = p.health()
        self.assertEqual((h["write_failures"], h["write_drops"]), (1, ZERO))

    def test_an_exhausted_delete_names_its_step_and_nothing_is_committed(self):
        p = _pooled()

        def execute(sql, binds=None):
            p.log.append(("sql", " ".join(sql.split()), binds))
            if sql.lstrip().startswith("DELETE"):
                raise RuntimeError("ORA-03113: end-of-file")

        p.cur.execute.side_effect = execute
        with (
            _fast_ladder(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_memory_write(
                "replace",
                "user",
                "likes green tea",
                {"previous_content": "likes black tea"},
            )
            _drain(p)
        retry = ["lookup", "insert", "delete"]
        self.assertEqual(
            _steps(p),
            ["insert", "delete"] + retry * (oracle_plugin._BG_INSERT_ATTEMPTS - 1),
        )
        p.conn.commit.assert_not_called()
        self.assertEqual(
            _messages(cm),
            [
                "oracle memory mirror failed: ORA-03113: end-of-file; "
                "kind=builtin action=replace step=delete target=user session=sess-1"
            ],
        )
        self.assertEqual(p.health()["write_failures"], 1)

    def test_every_failed_unit_warns_and_is_counted(self):
        p = _pooled()
        p._insert.side_effect = RuntimeError("DPY-4005: timed out")
        with (
            _fast_ladder(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_memory_write("add", "memory", "first entry")
            p.on_memory_write("add", "memory", "second entry")
            _drain(p)
        self.assertEqual(len(cm.records), 2)
        self.assertEqual(p.health()["write_failures"], 2)


class TestOrder(unittest.TestCase):
    def test_add_then_remove_ends_with_the_row_gone(self):
        # A table of one row kind: content of the md_ rows present.
        p = _pooled()
        table = []
        p._insert.side_effect = lambda **kw: table.append(kw["content"])

        def execute(sql, binds=None):
            if sql.lstrip().startswith("DELETE"):
                table[:] = [c for c in table if c != binds["c"]]

        p.cur.execute.side_effect = execute
        for i in range(20):
            p.on_memory_write("add", "memory", f"entry {i}")
            p.on_memory_write(
                "remove", "memory", "", {"previous_content": f"entry {i}"}
            )
        p.on_memory_write("add", "memory", "kept")
        _drain(p)
        self.assertEqual(table, ["kept"])

    def test_order_is_kept_across_a_retry_of_the_first_write(self):
        # The add fails once. The remove queued behind it must wait for the
        # add's retry, or the row would be stored after its own removal.
        p = _pooled()
        table = []
        failing = iter([RuntimeError(BUSY)])

        def insert(**kw):
            p.log.append(("insert", kw))
            for err in failing:
                raise err
            table.append(kw["content"])

        def execute(sql, binds=None):
            p.log.append(("sql", " ".join(sql.split()), binds))
            if sql.lstrip().startswith("DELETE"):
                table[:] = [c for c in table if c != binds["c"]]

        p._insert.side_effect = insert
        p.cur.execute.side_effect = execute
        with _fast_ladder(), self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p.on_memory_write("add", "memory", "likes tea")
            p.on_memory_write("remove", "memory", "", {"previous_content": "likes tea"})
            _drain(p)
        self.assertEqual(_steps(p), ["insert", "lookup", "insert", "delete"])
        self.assertEqual(table, [])

    def test_mirror_writes_and_turn_rows_share_one_queue_in_order(self):
        p = _pooled()
        p._tuning = dict(
            oracle_plugin._read_tuning(use_module_values=True),
            capture=frozenset({"turn"}),
        )
        p.on_memory_write("add", "memory", "first")
        p.sync_turn("please remember that the deploy window is Tuesday", "noted")
        p.on_memory_write("add", "memory", "second")
        _drain(p)
        self.assertEqual(
            [e[1]["metadata"]["kind"] for e in p.log if e[0] == "insert"],
            ["builtin", "turn", "builtin"],
        )
        self.assertEqual([e[1].get("embed", True) for e in p.log], [True, False, True])


class TestWithoutAPool(unittest.TestCase):
    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def test_a_shut_down_provider_hands_the_write_to_a_live_peer_of_its_scope(self):
        dead = _dead()
        live = _pooled("sess-1")
        oracle_plugin._register_live_provider(live)
        with (
            patch.dict(os.environ, {"HERMES_HOST_ID": "host-a"}),
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            dead.on_memory_write(
                "replace", "memory", "new entry", {"previous_content": "old entry"}
            )
            _drain(live)
        self.assertEqual(_steps(live), ["insert", "delete"])
        self.assertEqual(live.log[0][1]["session_id"], "sess-1")
        self.assertEqual(
            live.log[0][1]["metadata"], {"kind": "builtin", "host": "host-a"}
        )
        self.assertEqual(dead.health()["write_drops"], ZERO)
        self.assertEqual(live.health()["write_drops"], ZERO)

    def test_a_peer_of_another_scope_or_another_agent_id_is_not_used(self):
        # The mirror of an entry is matched by agent id: a peer with another
        # one would store the row where its own removal never finds it, and
        # would delete that agent's mirror instead.
        for attr, value in (("_scope_id", "scope-b"), ("_agent_id", "agent-b")):
            with self.subTest(attr=attr):
                dead = _dead()
                live = _pooled()
                setattr(live, attr, value)
                oracle_plugin._register_live_provider(live)
                with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
                    dead.on_memory_write(
                        "remove", "memory", "", {"previous_content": "gone"}
                    )
                    _drain(live)
                self.assertEqual(live.log, [])
                self.assertEqual(
                    _messages(cm),
                    [
                        "oracle memory mirror dropped: provider shut down; "
                        "kind=builtin action=remove target=memory session=sess-1"
                    ],
                )
                self.assertEqual(
                    dead.health()["write_drops"], {"background": 1, "lifecycle": 0}
                )
                with oracle_plugin._LIVE_PROVIDERS_LOCK:
                    oracle_plugin._LIVE_PROVIDERS.clear()

    def test_a_provider_whose_start_up_failed_hands_nothing_over(self):
        dead = _dead(initialized=False)
        dead._write_stop.clear()
        live = _pooled()
        oracle_plugin._register_live_provider(live)
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            dead.on_memory_write("add", "user", "user prefers metric units")
            _drain(live)
        self.assertEqual(live.log, [])
        self.assertEqual(
            _messages(cm),
            [
                "oracle memory mirror dropped: provider not initialized; "
                "kind=builtin action=add target=user session=sess-1"
            ],
        )
        self.assertEqual(
            dead.health()["write_drops"], {"background": 1, "lifecycle": 0}
        )
        self.assertEqual(dead.health()["write_failures"], 0)

    def test_without_a_peer_every_write_is_reported_and_counted(self):
        dead = _dead()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            dead.on_memory_write("add", "user", "user prefers metric units")
            dead.on_memory_write(
                "replace", "memory", "new entry", {"previous_content": "old entry"}
            )
            dead.on_memory_write(
                "remove", "memory", "", {"previous_content": "gone entry"}
            )
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 3)
        self.assertTrue(
            all(
                m.startswith(
                    "oracle memory mirror dropped: provider shut down; kind=builtin"
                )
                for m in msgs
            )
        )
        for text in ("metric units", "new entry", "old entry", "gone entry"):
            self.assertNotIn(text, "\n".join(msgs))
        self.assertEqual(
            dead.health()["write_drops"], {"background": 3, "lifecycle": 0}
        )


class TestShutdown(unittest.TestCase):
    def test_queued_mirror_writes_are_drained_at_shutdown(self):
        p = _pooled()
        gate = threading.Event()
        inner = p._insert.side_effect

        def insert(**kw):
            gate.wait(10)
            inner(**kw)

        p._insert.side_effect = insert
        p.on_memory_write("add", "memory", "first")
        p.on_memory_write("replace", "memory", "second", {"previous_content": "first"})
        p.on_memory_write("remove", "memory", "", {"previous_content": "second"})
        self.assertEqual(p.log, [])  # nothing written yet: the caller did not wait
        threading.Timer(0.05, gate.set).start()
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p.shutdown()
        self.assertEqual(_steps(p), ["insert", "insert", "delete", "delete"])
        self.assertIsNone(p._pool)
        self.assertEqual(p.health()["write_failures"], 0)

    def test_once_shutdown_has_begun_the_ladder_stops_and_the_write_is_reported(self):
        p = _pooled()
        p._insert.side_effect = RuntimeError("DPY-4005: timed out")
        with patch.object(p, "_ensure_write_worker"):  # queued, no writer yet
            p.on_memory_write("add", "memory", "likes tea")
        item = p._write_queue.get_nowait()
        p._write_stop.set()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p._write_item_with_retry(item)
        self.assertEqual(p._insert.call_count, 1)  # one attempt, no wait
        self.assertIn("oracle memory mirror failed: DPY-4005", _messages(cm)[0])
        self.assertEqual(p.health()["write_failures"], 1)

    def test_a_write_that_fails_during_the_drain_is_in_the_shutdown_summary(self):
        p = _pooled()
        p._insert.side_effect = RuntimeError("DPY-4005: timed out")
        with (
            _fast_ladder(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_memory_write("add", "memory", "likes tea")
            p.shutdown()
        msgs = _messages(cm)
        self.assertEqual(
            len([m for m in msgs if m.startswith("oracle memory mirror failed")]), 1
        )
        self.assertIn(
            "oracle write loss at shutdown: 1 write(s) dropped or failed", msgs[-1]
        )
        self.assertIn("write_failures=1", msgs[-1])


class TestTheCallerIsNotSlowedAndNotFailed(unittest.TestCase):
    def test_returns_while_the_database_is_still_busy(self):
        p = _pooled()
        gate, entered = threading.Event(), threading.Event()
        inner = p._insert.side_effect

        def insert(**kw):
            entered.set()
            gate.wait(10)
            inner(**kw)

        p._insert.side_effect = insert
        p.on_memory_write(
            "add", "memory", "likes tea"
        )  # returns: the insert is still held
        self.assertTrue(entered.wait(5))
        self.assertEqual(p.log, [])
        gate.set()
        _drain(p)
        self.assertEqual(_steps(p), ["insert"])

    def test_never_raises_into_the_memory_tool(self):
        # Arguments of the wrong shape, a host id that cannot be read, a
        # queue that refuses: reported and counted, never raised.
        p = _pooled()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_memory_write("add", "memory", "likes tea", metadata=["not", "a", "mapping"])  # type: ignore[arg-type]
            with patch.object(
                oracle_plugin,
                "_bare_host_id",
                side_effect=OSError("no host name\nsecond line"),
            ):
                p.on_memory_write("add", "memory", "likes tea")
            with patch.object(
                p._write_queue, "put", side_effect=MemoryError("queue refused")
            ):
                p.on_memory_write(
                    "remove", "user", "", {"previous_content": "likes tea"}
                )
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 3)
        for m in msgs:
            self.assertTrue(
                m.startswith("oracle memory mirror dropped: not queued ("), m
            )
            self.assertIn("kind=builtin", m)
            self.assertIn("session=sess-1", m)
            self.assertNotIn("likes tea", m)
        self.assertIn("no host name", msgs[1])
        self.assertNotIn("second line", msgs[1])
        self.assertIn("action=remove target=user", msgs[2])
        self.assertEqual(p.health()["write_drops"], {"background": 3, "lifecycle": 0})
        self.assertEqual(_steps(p), [])
        for bad in (None, 7, ["add"]):
            p.on_memory_write(bad, bad, bad, bad)  # type: ignore[arg-type]
        self.assertEqual(p.health()["write_drops"], {"background": 3, "lifecycle": 0})

    def test_a_writer_that_cannot_start_leaves_the_write_queued_and_uncounted(self):
        # The write is in the queue; the next call that starts the writer
        # stores it. Counting it as lost would overstate (#85).
        p = _pooled()
        with (
            patch.object(
                oracle_plugin,
                "_spawn_thread",
                side_effect=RuntimeError("can't start new thread"),
            ),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_memory_write("add", "memory", "first")
        self.assertEqual(
            _messages(cm),
            [
                "oracle memory mirror: writer not started (can't start new thread); the write stays queued; "
                "kind=builtin action=add target=memory session=sess-1"
            ],
        )
        h = p.health()
        self.assertEqual((h["write_failures"], h["write_drops"]), (0, ZERO))
        p.on_memory_write("add", "memory", "second")
        _drain(p)
        self.assertEqual(_inserted(p), ["first", "second"])


OLD, NEW = "likes black tea", "likes green tea"
OLD_ID = "md_00000000000000aa"
# The database rolled the statement back; the session and its transaction live on.
DEADLOCK = "ORA-00060: deadlock detected while waiting for resource"
# The session is gone, and with it what it had not committed.
SESSION_LOST = ("ORA-03113", "DPY-4011")
LOST = "ORA-03113: end-of-file on communication channel"
NOT_A_WRITE = ("count", "savepoint", "to savepoint")
STATEMENTS = (
    ("INSERT", "insert"),
    ("DELETE", "delete"),
    ("SELECT 1 FROM", "lookup"),
    ("SELECT COUNT(*)", "count"),
    ("SAVEPOINT", "savepoint"),
    ("ROLLBACK TO SAVEPOINT", "to savepoint"),
)


class _AnswerLost(RuntimeError):
    """For _Database.fail: the call is carried out, then its answer is lost
    and this error is raised."""


class _Cursor:
    def __init__(self, session):
        self.session, self.rowcount, self.row = session, 0, None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, binds=None):
        self.session.statement(self, sql, binds)

    def executemany(self, sql, binds_list):
        for binds in binds_list:
            self.session.statement(self, sql, binds)

    def fetchone(self):
        return self.row


class _Session:
    """One session of a _Database, behind the connection calls the mirror
    makes. What it writes is seen by itself alone until commit(); a statement
    that fails changes nothing; rollback() drops what was not committed."""

    def __init__(self, db, number):
        self.db, self.number = db, number
        self.work = (
            []
        )  # not committed: ("insert", memory_id, content, embedded) or ("delete", memory_id)
        self.mark = 0  # the savepoint: how much of the work it keeps
        self.broken = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def cursor(self):
        return _Cursor(self)

    def close(self):
        self.db.free.append(self)

    def seen(self):
        """The table as this session reads it: memory_id -> (content, embedded)."""
        rows = dict(self.db.rows)
        for step in self.work:
            if step[0] == "insert":
                rows[step[1]] = (step[2], step[3])
            else:
                rows.pop(step[1], None)
        return rows

    def call(self, kind, run):
        """One call to the database: logged, failed when the test says so,
        else carried out."""
        self.db.log.append((self.number, kind))
        if self.broken:
            raise RuntimeError("DPY-1001: not connected to database")
        err = self.db.fail(kind)
        if err is None or isinstance(err, _AnswerLost):
            run()
        if err is not None:
            if str(err).startswith(SESSION_LOST):
                self.broken, self.work = True, []
            raise err

    def commit(self):
        def land():
            self.db.rows, self.work = self.seen(), []
            self.db.commits += 1

        self.call("commit", land)

    def rollback(self):
        self.call("rollback", self.work.clear)

    def statement(self, cur, sql, binds):
        text = " ".join(sql.split())
        kind = next(kind for start, kind in STATEMENTS if text.startswith(start))
        # The driver refuses a bind the statement has no placeholder for,
        # and a placeholder without a value.
        named, numbered = set(re.findall(r":([A-Za-z_]\w*)", text)), set(
            re.findall(r":(\d+)", text)
        )
        if isinstance(binds, dict):
            assert named == set(binds) and not numbered, (text, sorted(binds))
        else:
            assert not named and len(numbered) == len(binds or ()), (text, binds)

        def run():
            rows = self.seen()
            if kind == "insert":
                memory_id, content = binds[0], binds[4]
                if memory_id in rows:
                    raise RuntimeError(
                        "ORA-00001: unique constraint (HERMES.SYS_C0012345) violated"
                    )
                self.work.append(
                    ("insert", memory_id, content, "VECTOR_EMBEDDING(" in text)
                )
            elif kind == "delete":
                hit = [
                    m
                    for m, (content, _) in rows.items()
                    if m.startswith("md_") and content == binds["c"]
                ]
                self.work += [("delete", m) for m in hit]
                cur.rowcount = len(hit)
            elif kind == "lookup":
                cur.row = (1,) if binds["id"] in rows else None
            elif kind == "count":
                cur.row = (len(rows),)
            elif kind == "savepoint":
                self.mark = len(self.work)
            else:
                del self.work[self.mark :]

        self.call(kind, run)


class _Database:
    """A table of mirror rows with transactions, and the pool in front of it.

    A session that is released keeps what it neither committed nor rolled
    back, and is the next one handed out: a transaction left open would be
    committed by whoever uses the session next. (The driver rolls back on
    release; the mirror is held to more than that.) *fail(kind)* is asked
    before every call and returns the error to raise, or None."""

    def __init__(self, rows):
        self.rows = dict(rows)  # committed: memory_id -> (content, embedded)
        self.free, self.dropped, self.opened = [], [], 0
        self.log = []  # (session number, kind of call), in order
        self.commits = 0  # the commits that reached the table
        self.fail: Callable[[str], BaseException | None] = lambda kind: None

    def acquire(self):
        if self.free:
            return self.free.pop()
        self.opened += 1
        return _Session(self, self.opened)

    def drop(self, session):
        session.work = []
        self.dropped.append(session)

    def mirror(self):
        """The content of every mirror row in the table."""
        return sorted(content for content, _ in self.rows.values())

    def calls(self):
        """What the mirror asked of the database, in order."""
        return [kind for _, kind in self.log if kind not in NOT_A_WRITE]


def _on_a_table(rows=((OLD_ID, (OLD, True)),)):
    """A provider whose pool is a _Database holding the mirror of one entry.
    Nothing of the provider is mocked: its own INSERT, DELETE and commits
    reach the table."""
    db = _Database(rows)
    p = oracle_plugin.OracleMemoryProvider()
    p._pool = db
    p._initialized = True
    p._session_id = "sess-1"
    p._table = "HERMES_AGENT_MEMORY"
    p._onnx_model = "BGE_BASE_EN_V1_5"
    return p, db


def _failing(kind, *errors):
    """A _Database.fail that answers the first calls of *kind* with *errors*,
    one each, and lets every later call through."""
    queue = iter(errors)
    return lambda asked: next(queue, None) if asked == kind else None


def _always(kind, text):
    return lambda asked: RuntimeError(text) if asked == kind else None


def _replace(p):
    p.on_memory_write("replace", "user", NEW, {"previous_content": OLD})


FAILED_DELETE = "oracle memory mirror failed: %s; kind=builtin action=replace step=delete target=user session=sess-1"


class TestAReplaceIsOneTransaction(unittest.TestCase):
    """#87: the INSERT of the new entry and the DELETE of the previous
    entry's mirror are committed together or not at all."""

    def test_a_replace_swaps_the_mirror_with_one_commit_on_one_session(self):
        p, db = _on_a_table()
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            _replace(p)
            _drain(p)
        self.assertEqual(db.calls(), ["insert", "delete", "commit"])
        self.assertEqual(len({session for session, _ in db.log}), 1)
        self.assertEqual(list(db.rows.values()), [(NEW, True)])  # one row, embedded
        self.assertTrue(MD_ID.fullmatch(next(iter(db.rows))))
        self.assertEqual(db.commits, 1)

    def test_a_delete_that_fails_on_every_attempt_leaves_the_previous_mirror_as_the_only_row(
        self,
    ):
        # The session of a failed attempt lives on (a deadlock), or is gone.
        for text in (DEADLOCK, LOST):
            p, db = _on_a_table()
            db.fail = _always("delete", text)
            with (
                _fast_ladder(),
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
            ):
                _replace(p)
                _drain(p)
            self.assertEqual(
                db.rows, {OLD_ID: (OLD, True)}, text
            )  # exactly one mirror row: the previous one
            self.assertEqual(
                db.calls().count("delete"), oracle_plugin._BG_INSERT_ATTEMPTS, text
            )
            self.assertEqual(
                db.calls().count("insert"), oracle_plugin._BG_INSERT_ATTEMPTS, text
            )
            self.assertEqual(db.commits, 0, text)
            self.assertEqual(
                _messages(cm), [FAILED_DELETE % text]
            )  # reported once, with the DELETE's own error
            h = p.health()
            self.assertEqual(
                (h["write_failures"], h["write_drops"]), (1, ZERO), text
            )  # counted once
            self.assertEqual(
                len(db.dropped),
                oracle_plugin._BG_INSERT_ATTEMPTS if text == LOST else 0,
                text,
            )

    def test_nothing_of_a_failed_replace_is_committed_by_the_next_write(self):
        # The session that ran the failed attempts goes back to the pool with
        # nothing pending: the next write commits its own row only.
        p, db = _on_a_table()
        db.fail = _always("delete", DEADLOCK)
        with (
            _fast_ladder(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            _replace(p)
            p.on_memory_write("add", "user", "walks to work")
            _drain(p)
        self.assertEqual(_messages(cm), [FAILED_DELETE % DEADLOCK])
        self.assertEqual(db.mirror(), [OLD, "walks to work"])
        self.assertEqual(db.opened, 1)  # the one session, released after each attempt
        self.assertEqual(
            db.calls().count("rollback"), oracle_plugin._BG_INSERT_ATTEMPTS
        )
        self.assertEqual(p.health()["write_failures"], 1)

    def test_a_rollback_that_fails_is_noted_and_does_not_hide_the_error_of_the_delete(
        self,
    ):
        # The session is gone, so the rollback cannot be sent either.
        p, db = _on_a_table()
        db.fail = _always("delete", LOST)
        with _fast_ladder(), self.assertLogs(oracle_plugin.logger, level="DEBUG") as cm:
            _replace(p)
            _drain(p)
        self.assertEqual(
            [m for m in _messages(cm) if "rollback failed" in m],
            [
                "oracle memory mirror rollback failed: DPY-1001: not connected to database"
            ]
            * oracle_plugin._BG_INSERT_ATTEMPTS,
        )
        self.assertEqual(
            [r.getMessage() for r in cm.records if r.levelno >= logging.WARNING],
            [FAILED_DELETE % LOST],
        )

    def test_an_attempt_that_is_interrupted_is_rolled_back_as_well(self):
        # Not an Exception: the thread is being ended under the DELETE.
        p, db = _on_a_table()
        db.fail = lambda kind: KeyboardInterrupt() if kind == "delete" else None
        with patch.object(p, "_ensure_write_worker"):  # queued, no writer
            _replace(p)
        unit = p._write_queue.get_nowait()["mirror"]
        with self.assertRaises(KeyboardInterrupt):
            p._apply_memory_mirror(unit)
        self.assertEqual(db.calls(), ["insert", "delete", "rollback"])
        self.assertEqual(db.rows, {OLD_ID: (OLD, True)})

    def test_a_delete_that_fails_once_is_retried_with_its_insert_and_the_new_entry_is_the_only_row(
        self,
    ):
        p, db = _on_a_table()
        db.fail = _failing("delete", RuntimeError(DEADLOCK))
        with _fast_ladder(), self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            _replace(p)
            _drain(p)
        self.assertEqual(
            db.calls(),
            ["insert", "delete", "rollback", "lookup", "insert", "delete", "commit"],
        )
        self.assertEqual(db.mirror(), [NEW])
        self.assertEqual(db.commits, 1)
        self.assertEqual(p.health()["write_failures"], 0)

    def test_a_commit_whose_answer_was_lost_is_not_followed_by_a_second_copy(self):
        # The transaction was committed, but the commit raised: the retry
        # finds the id and sends nothing more.
        p, db = _on_a_table()
        db.fail = _failing(
            "commit",
            _AnswerLost("DPY-4011: the database or network closed the connection"),
        )
        with _fast_ladder(), self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            _replace(p)
            _drain(p)
        self.assertEqual(
            db.calls(), ["insert", "delete", "commit", "rollback", "lookup"]
        )
        self.assertEqual(db.mirror(), [NEW])
        self.assertEqual(db.commits, 1)
        self.assertEqual(p.health()["write_failures"], 0)

    def test_a_commit_that_fails_on_every_attempt_leaves_the_previous_mirror_as_the_only_row(
        self,
    ):
        p, db = _on_a_table()
        db.fail = _always("commit", LOST)
        with (
            _fast_ladder(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            _replace(p)
            _drain(p)
        self.assertEqual(db.rows, {OLD_ID: (OLD, True)})
        self.assertEqual(db.calls().count("delete"), oracle_plugin._BG_INSERT_ATTEMPTS)
        # The step is the last statement before the commit.
        self.assertEqual(_messages(cm), [FAILED_DELETE % LOST])
        self.assertEqual(p.health()["write_failures"], 1)

    def test_an_insert_that_fails_on_every_attempt_sends_no_delete_and_names_its_step(
        self,
    ):
        # The session breaks under the INSERT: the attempt ends there, with
        # no second statement on that session, and the next one starts over.
        p, db = _on_a_table()
        db.fail = _always("insert", LOST)
        with (
            _fast_ladder(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            _replace(p)
            _drain(p)
        attempt = ["insert", "rollback"]
        self.assertEqual(
            db.calls(),
            attempt + (["lookup"] + attempt) * (oracle_plugin._BG_INSERT_ATTEMPTS - 1),
        )
        self.assertEqual(db.rows, {OLD_ID: (OLD, True)})
        self.assertEqual(
            _messages(cm),
            [
                f"oracle memory mirror failed: transaction connection broken: {LOST}; "
                "kind=builtin action=replace step=insert target=user session=sess-1"
            ],
        )
        self.assertEqual(p.health()["write_failures"], 1)
        self.assertFalse(
            p._onnx_in_cooldown()
        )  # a lost session is no fault of the model

    def test_an_insert_on_a_session_that_broke_is_sent_again_whole_on_another_one(self):
        p, db = _on_a_table()
        db.fail = _failing("insert", RuntimeError(LOST))
        with _fast_ladder(), self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            _replace(p)
            _drain(p)
        self.assertEqual(
            db.calls(), ["insert", "rollback", "lookup", "insert", "delete", "commit"]
        )
        self.assertEqual(
            [session for session, kind in db.log if kind == "insert"], [1, 2]
        )
        self.assertEqual(list(db.rows.values()), [(NEW, True)])  # with its embedding

    def test_a_row_stored_without_its_embedding_is_queued_for_it_after_the_commit(self):
        # The model refuses once (a transient condition): the row goes in
        # with a NULL embedding inside the same transaction, and the backfill
        # hears of it only once the row can be seen.
        p, db = _on_a_table()
        db.fail = _failing(
            "insert",
            RuntimeError("ORA-04031: unable to allocate 4096 bytes of shared memory"),
        )
        queued = []
        p._queue_embed_backfill = lambda memory_id, content: queued.append(
            (memory_id, content, db.commits)
        )
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            _replace(p)
            _drain(p)
        self.assertEqual(len(cm.records), 1)
        self.assertIn("inserting with null embedding", _messages(cm)[0])
        self.assertEqual(db.calls(), ["insert", "insert", "delete", "commit"])
        self.assertEqual(list(db.rows.values()), [(NEW, False)])
        self.assertEqual(queued, [(next(iter(db.rows)), NEW, 1)])
        self.assertEqual(p.health()["write_failures"], 0)

    def test_a_row_that_was_never_committed_is_not_queued_for_its_embedding(self):
        p, db = _on_a_table()
        p._onnx_failed_at = (
            time.monotonic()
        )  # in the cooldown the row is sent without its embedding
        db.fail = _always("delete", DEADLOCK)
        queued = []
        p._queue_embed_backfill = lambda memory_id, content: queued.append(memory_id)
        with (
            _fast_ladder(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            _replace(p)
            _drain(p)
        self.assertEqual(_messages(cm), [FAILED_DELETE % DEADLOCK])
        self.assertEqual(db.rows, {OLD_ID: (OLD, True)})
        self.assertEqual(queued, [])

    def test_the_delete_in_a_caller_s_transaction_is_not_committed_and_returns_its_count(
        self,
    ):
        p, db = _on_a_table()
        conn = db.acquire()
        self.assertEqual(
            p._delete_memory_mirror("user", OLD, host="host-a", tx_conn=conn), 1
        )
        self.assertEqual(
            p._delete_memory_mirror(
                "user", "no such entry", host="host-a", tx_conn=conn
            ),
            0,
        )
        self.assertEqual(db.calls(), ["delete", "delete"])
        self.assertEqual({session for session, _ in db.log}, {conn.number})
        self.assertEqual(db.mirror(), [OLD])  # the caller has not committed
        conn.commit()
        self.assertEqual(db.mirror(), [])

    def test_an_add_and_a_remove_commit_on_their_own_as_before(self):
        p, db = _on_a_table()
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p.on_memory_write("add", "user", NEW)
            p.on_memory_write("remove", "user", "", {"previous_content": OLD})
            _drain(p)
        self.assertEqual(db.calls(), ["insert", "commit", "delete", "commit"])
        self.assertEqual(db.mirror(), [NEW])


if __name__ == "__main__":
    unittest.main()
