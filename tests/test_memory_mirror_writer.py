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
- two writes made in order are applied in order, also across a retry;
- a unit that still fails is one WARNING and one write_failures count; without
  a pool it goes to a live provider of the same scope and agent id, or is a
  WARNING and a write_drops count;
- shutdown drains the queue, and stops the ladder;
- the caller is never slowed by the database and never sees an exception.

Fully mocked; no database."""

import os
import re
import sys
import threading
import time
import unittest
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
    assert not p._write_queue.unfinished_tasks, "the background writer did not finish its queue"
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
        self.assertEqual(kw, {
            "session_id": "sess-1", "role": "fact", "content": "likes tea", "target": "user",
            "metadata": {"tool_name": "memory", "kind": "builtin", "host": "host-a"},
        })  # no embed=False: the row is embedded, as before
        self.assertEqual(p.threads, ["oracle-write-worker"])
        self.assertNotEqual(threading.current_thread().name, "oracle-write-worker")

    def test_replace_inserts_the_new_entry_then_deletes_the_previous_mirror(self):
        p = _pooled()
        p._agent_id = "agent-a"
        with patch.dict(os.environ, {"HERMES_HOST_ID": "host-a"}):
            p.on_memory_write(
                "replace", "memory", "new entry",
                {"previous_content": "old entry", "old_text": "old", "tool_name": "memory"},
            )
            _drain(p)
        self.assertEqual(_steps(p), ["insert", "delete"])
        kw = p.log[0][1]
        self.assertEqual(kw["content"], "new entry")
        self.assertEqual(kw["metadata"], {"tool_name": "memory", "kind": "builtin", "host": "host-a"})
        _, sql, binds = p.log[1]
        self.assertIn("DELETE /*+ NO_PARALLEL */ FROM HERMES_AGENT_MEMORY", sql)
        self.assertIn("memory_id LIKE 'md\\_%' ESCAPE '\\'", sql)
        self.assertIn("DBMS_LOB.COMPARE(content, TO_CLOB(:c)) = 0", sql)
        self.assertEqual(binds, {"aid": "agent-a", "tgt": "memory", "host": "host-a", "c": "old entry"})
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
        p.on_memory_write("replace", "memory", "same", {"previous_content": "same"})  # nothing to delete
        p.on_memory_write("replace", "memory", "new", {})  # no previous entry named: old mirror kept
        p.on_memory_write("replace", "memory", "", {"previous_content": "old"})  # nothing to store
        p.on_memory_write("add", "elsewhere", "an entry")  # an unknown target is "memory"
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
        p.on_memory_write("remove", "memory", "", {"old_text": "gone"})  # old_text is not authoritative
        p.on_memory_write("remove", "memory", "", {"previous_content": ""})
        p.on_memory_write("replace", "memory", "", {})
        self.assertTrue(p._write_queue.empty())
        self.assertIsNone(p._write_worker)  # no writer thread was started for them
        self.assertEqual(p.log, [])

    def test_session_and_host_are_those_of_the_call_not_of_the_write(self):
        # The row is built when the memory tool calls, on its thread and in
        # its environment; the writer stores it later, elsewhere.
        p = _pooled("sess-then")
        with patch.object(p, "_ensure_write_worker"), patch.dict(os.environ, {"HERMES_HOST_ID": "host-then"}):
            p.on_memory_write("replace", "memory", "new entry", {"previous_content": "old entry"})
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
        meta = {"previous_content": "old entry", "old_text": "old", "tool_name": "memory"}
        p.on_memory_write("replace", "memory", "new entry", meta)
        _drain(p)
        self.assertEqual(meta, {"previous_content": "old entry", "old_text": "old", "tool_name": "memory"})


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
        self.assertEqual(p.log[1][1], "SELECT 1 FROM HERMES_AGENT_MEMORY WHERE memory_id = :id")
        self.assertEqual(p.log[1][2], {"id": p.log[0][1]["memory_id"]})
        h = p.health()
        self.assertEqual((h["write_failures"], h["write_drops"]), (0, ZERO))

    def test_a_retry_cannot_store_a_second_copy(self):
        # The first attempt's INSERT was committed but its answer was lost:
        # the retry finds the id and does not insert again.
        p = _pooled()

        def insert(**kw):
            p.log.append(("insert", kw))
            p.cur.fetchone.return_value = (1,)  # the row is in the table now
            raise RuntimeError("DPY-4011: the database or network closed the connection")

        p._insert.side_effect = insert
        with _fast_ladder(), self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p.on_memory_write("replace", "memory", "new entry", {"previous_content": "old entry"})
            _drain(p)
        self.assertEqual(_steps(p), ["insert", "lookup", "delete"])
        self.assertEqual(p.health()["write_failures"], 0)

    def test_a_failed_delete_is_retried_without_a_second_insert(self):
        # replace is one unit of two statements: when the second fails, the
        # unit runs again and the statement already committed is not repeated.
        p = _pooled()
        failing = iter([RuntimeError("ORA-03113: end-of-file on communication channel")])

        def execute(sql, binds=None):
            p.log.append(("sql", " ".join(sql.split()), binds))
            for err in failing:
                raise err

        p.cur.execute.side_effect = execute
        with _fast_ladder(), self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p.on_memory_write("replace", "user", "likes green tea", {"previous_content": "likes black tea"})
            _drain(p)
        self.assertEqual(_steps(p), ["insert", "delete", "delete"])
        self.assertEqual(p.log[1][1:], p.log[2][1:])
        self.assertEqual(p.health()["write_failures"], 0)

    def test_an_exhausted_ladder_is_one_warning_and_one_count(self):
        p = _pooled()

        def insert(**kw):
            p.threads.append(threading.current_thread().name)
            raise RuntimeError(BUSY)

        p._insert.side_effect = insert
        with _fast_ladder(), self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_memory_write("add", "memory", "user prefers metric units")
            _drain(p)
        self.assertEqual(p._insert.call_count, oracle_plugin._BG_INSERT_ATTEMPTS)
        self.assertEqual(len({c.kwargs["memory_id"] for c in p._insert.call_args_list}), 1)
        self.assertEqual(
            _messages(cm),
            ["oracle memory mirror failed: DPY-4005: timed out waiting for the connection pool; "
             "kind=builtin action=add step=insert target=memory session=sess-1"],
        )  # the error's first line; never the row content
        self.assertEqual(set(p.threads), {"oracle-write-worker"})
        h = p.health()
        self.assertEqual((h["write_failures"], h["write_drops"]), (1, ZERO))

    def test_an_exhausted_delete_names_its_step_and_the_new_entry_stays_mirrored(self):
        p = _pooled()

        def execute(sql, binds=None):
            p.log.append(("sql", " ".join(sql.split()), binds))
            raise RuntimeError("ORA-03113: end-of-file")

        p.cur.execute.side_effect = execute
        with _fast_ladder(), self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_memory_write("replace", "user", "likes green tea", {"previous_content": "likes black tea"})
            _drain(p)
        self.assertEqual(_steps(p), ["insert"] + ["delete"] * oracle_plugin._BG_INSERT_ATTEMPTS)
        self.assertEqual(
            _messages(cm),
            ["oracle memory mirror failed: ORA-03113: end-of-file; "
             "kind=builtin action=replace step=delete target=user session=sess-1"],
        )
        self.assertEqual(p.health()["write_failures"], 1)

    def test_every_failed_unit_warns_and_is_counted(self):
        p = _pooled()
        p._insert.side_effect = RuntimeError("DPY-4005: timed out")
        with _fast_ladder(), self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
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
            p.on_memory_write("remove", "memory", "", {"previous_content": f"entry {i}"})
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
        p._tuning = dict(oracle_plugin._read_tuning(use_module_values=True), capture=frozenset({"turn"}))
        p.on_memory_write("add", "memory", "first")
        p.sync_turn("please remember that the deploy window is Tuesday", "noted")
        p.on_memory_write("add", "memory", "second")
        _drain(p)
        self.assertEqual(
            [e[1]["metadata"]["kind"] for e in p.log if e[0] == "insert"], ["builtin", "turn", "builtin"]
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
        with patch.dict(os.environ, {"HERMES_HOST_ID": "host-a"}), \
                self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            dead.on_memory_write("replace", "memory", "new entry", {"previous_content": "old entry"})
            _drain(live)
        self.assertEqual(_steps(live), ["insert", "delete"])
        self.assertEqual(live.log[0][1]["session_id"], "sess-1")
        self.assertEqual(live.log[0][1]["metadata"], {"kind": "builtin", "host": "host-a"})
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
                    dead.on_memory_write("remove", "memory", "", {"previous_content": "gone"})
                    _drain(live)
                self.assertEqual(live.log, [])
                self.assertEqual(
                    _messages(cm),
                    ["oracle memory mirror dropped: provider shut down; "
                     "kind=builtin action=remove target=memory session=sess-1"],
                )
                self.assertEqual(dead.health()["write_drops"], {"background": 1, "lifecycle": 0})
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
            ["oracle memory mirror dropped: provider not initialized; "
             "kind=builtin action=add target=user session=sess-1"],
        )
        self.assertEqual(dead.health()["write_drops"], {"background": 1, "lifecycle": 0})
        self.assertEqual(dead.health()["write_failures"], 0)

    def test_without_a_peer_every_write_is_reported_and_counted(self):
        dead = _dead()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            dead.on_memory_write("add", "user", "user prefers metric units")
            dead.on_memory_write("replace", "memory", "new entry", {"previous_content": "old entry"})
            dead.on_memory_write("remove", "memory", "", {"previous_content": "gone entry"})
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 3)
        self.assertTrue(all(m.startswith("oracle memory mirror dropped: provider shut down; kind=builtin") for m in msgs))
        for text in ("metric units", "new entry", "old entry", "gone entry"):
            self.assertNotIn(text, "\n".join(msgs))
        self.assertEqual(dead.health()["write_drops"], {"background": 3, "lifecycle": 0})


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
        with _fast_ladder(), self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_memory_write("add", "memory", "likes tea")
            p.shutdown()
        msgs = _messages(cm)
        self.assertEqual(len([m for m in msgs if m.startswith("oracle memory mirror failed")]), 1)
        self.assertIn("oracle write loss at shutdown: 1 write(s) dropped or failed", msgs[-1])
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
        p.on_memory_write("add", "memory", "likes tea")  # returns: the insert is still held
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
            with patch.object(oracle_plugin, "_bare_host_id", side_effect=OSError("no host name\nsecond line")):
                p.on_memory_write("add", "memory", "likes tea")
            with patch.object(p._write_queue, "put", side_effect=MemoryError("queue refused")):
                p.on_memory_write("remove", "user", "", {"previous_content": "likes tea"})
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 3)
        for m in msgs:
            self.assertTrue(m.startswith("oracle memory mirror dropped: not queued ("), m)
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
        with patch.object(oracle_plugin, "_spawn_thread", side_effect=RuntimeError("can't start new thread")), \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_memory_write("add", "memory", "first")
        self.assertEqual(
            _messages(cm),
            ["oracle memory mirror: writer not started (can't start new thread); the write stays queued; "
             "kind=builtin action=add target=memory session=sess-1"],
        )
        h = p.health()
        self.assertEqual((h["write_failures"], h["write_drops"]), (0, ZERO))
        p.on_memory_write("add", "memory", "second")
        _drain(p)
        self.assertEqual(_inserted(p), ["first", "second"])


if __name__ == "__main__":
    unittest.main()
