"""#63: a background row that cannot be written is kept and written again.

A turn, session or skill-use row that fails its retry ladder, or is dropped
because no provider can write it, goes into a small SQLite file in the
profile's Hermes home (<home>/oracle_backlog/backlog.db, owner-only). The
background writer writes kept rows again once writes work: after a write that
succeeded, and once after initialize() has a pool. A row is written with the
values it was kept with, only by a provider of the scope it was kept under,
and an id the database already holds counts as done.

Fully mocked: no database. Every test uses a temporary directory as the
profile home.
"""

import json
import os
import sqlite3
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
from tests.conftest import assert_no_secrets
import __init__ as oracle_plugin

SECRET = "the vault code is 4471 and the courier is Marlow"
SECRETS = (SECRET, "vault", "4471", "Marlow")
POSIX = os.name == "posix"


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def _tuning(*capture):
    return dict(
        oracle_plugin._read_tuning(use_module_values=True), capture=frozenset(capture)
    )


def _provider(home, *, scope=None, pool=True, agent="agent-a", session="sess-1"):
    """A provider as initialize() leaves it: profile home and scope bound
    (scope None is HERMES_ORACLE_SCOPE_MODE=off), a mocked pool unless
    pool=False (start-up failed after the scope was bound)."""
    p = oracle_plugin.OracleMemoryProvider()
    p._hermes_home = Path(home)
    p._session_id = session
    p._agent_id = agent
    p._scope_id = scope
    p._scope_bound = True
    p._tuning = _tuning("turn", "session", "skill_usage")
    if pool:
        p._pool = MagicMock()
        p._initialized = True
    p._insert = MagicMock()
    return p


def _item(memory_id="turn_0001", content=SECRET, **over):
    item = {
        "memory_id": memory_id,
        "session_id": "sess-9",
        "role": "turn",
        "content": content,
        "target": "memory",
        "metadata": {"kind": "turn"},
        "embed": False,
    }
    item.update(over)
    return item


def _store(home):
    return oracle_plugin._WriteBacklog(oracle_plugin._backlog_file(Path(home)))


def _rows(home):
    """Every column of every kept row, oldest first, read with a plain connection."""
    conn = sqlite3.connect(str(oracle_plugin._backlog_file(Path(home))))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM backlog ORDER BY seq")]
    finally:
        conn.close()


def _messages(cm):
    return [r.getMessage() for r in cm.records]


def _fail_ladder(p, item, error="DPY-4005: timed out"):
    """Run the writer's ladder for *item* with every attempt failing."""
    p._insert.side_effect = RuntimeError(error)
    with patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.001):
        p._write_item_with_retry(dict(item))
    p._insert.side_effect = None
    p._insert.reset_mock()


def _stop(p):
    p._write_stop.set()
    worker = p._write_worker
    if worker is not None:
        worker.join(10)


def _settle(p):
    """Wait for the writer: its queue is done and no replay is due or running."""
    p._write_queue.join()
    assert p._backlog_idle.wait(10), "the replay did not finish"
    p._write_queue.join()


class _FakeDb:
    """A pool that records every statement. An INSERT of an id it already
    holds is answered as the database answers it: ORA-00001."""

    def __init__(self):
        self.rows = {}
        self.inserts = []
        self.errors = []

    def acquire(self):
        return _FakeConn(self)

    def drop(self, conn):
        pass


class _FakeConn:
    def __init__(self, db):
        self.db = db
        self.call_timeout = 0
        self._one = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def commit(self):
        pass

    def close(self):
        pass

    def execute(self, sql, binds=None):
        if sql.lstrip().upper().startswith("INSERT"):
            if self.db.errors:
                raise self.db.errors.pop(0)
            if binds[0] in self.db.rows:
                raise RuntimeError(
                    "ORA-00001: unique constraint (APP.SYS_C0012345) violated"
                )
            self.db.rows[binds[0]] = (sql, tuple(binds))
            self.db.inserts.append(binds[0])
        else:
            self._one = (1,) if binds["id"] in self.db.rows else None

    def fetchone(self):
        return self._one


def _db_provider(home, **kw):
    """A provider whose real _insert runs against a _FakeDb."""
    p = _provider(home, **kw)
    del p._insert
    p._pool = _FakeDb()
    return p


class _Home(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.home = Path(self._td.name) / "profile"
        self.home.mkdir()
        self._providers = []
        self.addCleanup(self._stop_all)
        # The refused-session registries are process state: one test's refusal
        # must not decide another test's write. Reset before and after, as the
        # other test files do.
        oracle_plugin._reset_no_memory_state()
        self.addCleanup(oracle_plugin._reset_no_memory_state)

    def _stop_all(self):
        for p in self._providers:
            _stop(p)
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def provider(self, **kw):
        p = _provider(self.home, **kw)
        self._providers.append(p)
        return p

    def db_provider(self, **kw):
        p = _db_provider(self.home, **kw)
        self._providers.append(p)
        return p

    def store_file(self):
        return oracle_plugin._backlog_file(self.home)


class TestRowIsKept(_Home):
    def test_the_issues_example_the_failed_row_is_in_the_store_with_every_field(self):
        p = self.provider()
        before = time.time()
        item = _item(memory_id="turn_x", session_id="s1", content="USER: remember X")
        item[oracle_plugin._CAPTURED_KEY] = before - 40.0
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            _fail_ladder(p, item, "DPY-4005: timed out waiting\nfor the pool")
        self.assertEqual(p.health()["write_failures"], 1)
        self.assertTrue(p._write_queue.empty())
        rows = _rows(self.home)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(
            {
                k: row[k]
                for k in (
                    "memory_id",
                    "kind",
                    "session_id",
                    "agent_id",
                    "role",
                    "target",
                    "content",
                )
            },
            {
                "memory_id": "turn_x",
                "kind": "turn",
                "session_id": "s1",
                "agent_id": "agent-a",
                "role": "turn",
                "target": "memory",
                "content": "USER: remember X",
            },
        )
        self.assertEqual(json.loads(row["metadata"]), {"kind": "turn"})
        self.assertEqual((row["scoped"], row["scope_id"], row["embed"]), (0, None, 0))
        self.assertAlmostEqual(row["captured_at"], before - 40.0, places=3)
        self.assertGreaterEqual(row["kept_at"], before)
        self.assertEqual((row["reason"], row["error_code"]), ("failed", "DPY-4005"))
        self.assertEqual(row["error_line"], "DPY-4005: timed out waiting")
        self.assertEqual((row["attempts"], row["failures"], row["parked"]), (0, 0, 0))
        self.assertIsNone(row["claim_owner"])
        self.assertEqual(
            _messages(cm),
            [
                "oracle background insert failed: DPY-4005: timed out waiting\nfor the pool; "
                "kind=turn memory_id=turn_x session=s1 attempt=3/3 kept=yes"
            ],
        )

    def test_a_row_dropped_before_queueing_is_kept(self):
        # Start-up failed after the scope was bound: no pool, no live peer.
        p = self.provider(pool=False)
        before = time.time()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p._queue_background_insert(
                memory_id="sess_0002",
                session_id="",
                role="session",
                content=SECRET,
                target="memory",
                metadata={"kind": "session_end"},
                embed=False,
            )
        self.assertEqual(
            _messages(cm),
            [
                "oracle background insert dropped: provider not initialized; kind=session_end "
                "memory_id=sess_0002 session=- kept=yes"
            ],
        )
        self.assertEqual(p.health()["write_drops"]["background"], 1)
        row = _rows(self.home)[0]
        self.assertEqual(
            (row["memory_id"], row["kind"], row["role"], row["content"]),
            ("sess_0002", "session_end", "session", SECRET),
        )
        # The session the insert would have bound: the provider's own.
        self.assertEqual(row["session_id"], "sess-1")
        self.assertEqual(
            (row["reason"], row["error_code"], row["error_line"]),
            ("dropped", None, "provider not initialized"),
        )
        self.assertGreaterEqual(row["captured_at"], before)

    def test_a_row_dropped_after_shutdown_is_kept(self):
        p = self.provider()
        p._write_stop.set()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p._queue_background_insert(**_item(memory_id="turn_late"))
        self.assertIn("provider shut down", _messages(cm)[0])
        self.assertTrue(_messages(cm)[0].endswith(" kept=yes"))
        self.assertEqual([r["memory_id"] for r in _rows(self.home)], ["turn_late"])

    def test_the_three_capture_rows_are_kept_with_their_flag_and_kind(self):
        p = self.provider(pool=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p.sync_turn("please remember that the deploy window is Tuesday", "noted")
            p.on_session_end(
                [
                    {
                        "role": "user",
                        "content": "a message long enough to be kept as session notes",
                    }
                ]
            )
            p._on_skill_lifecycle_impl(
                action="used", skill_name="pdf", session_id="sess-1"
            )
        rows = _rows(self.home)
        self.assertEqual(
            [(r["kind"], r["role"], r["embed"]) for r in rows],
            [
                ("turn", "turn", 0),
                ("session_end", "session", 0),
                ("skill_usage", "fact", 0),
            ],
        )
        self.assertEqual(
            json.loads(rows[2]["metadata"]),
            {"kind": "skill_usage", "skill": "pdf", "action": "used"},
        )

    def test_an_embedded_row_keeps_its_flag_and_a_scoped_row_its_scope(self):
        p = self.provider(pool=False, scope="u:telegram:42")
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p._queue_background_insert(**_item(memory_id="fact_1", embed=True))
        row = _rows(self.home)[0]
        self.assertEqual(
            (row["embed"], row["scoped"], row["scope_id"]), (1, 1, "u:telegram:42")
        )

    def test_a_queued_row_carries_the_time_it_was_captured(self):
        p = self.provider()
        before = time.time()
        with patch.object(p, "_ensure_write_worker"):
            p._queue_background_insert(**_item())
        item = p._write_queue.get_nowait()
        self.assertGreaterEqual(item[oracle_plugin._CAPTURED_KEY], before)
        # The writer does not pass it to an ordinary insert.
        p._write_item_with_retry(item)
        self.assertNotIn(oracle_plugin._CAPTURED_KEY, p._insert.call_args.kwargs)
        # The row also carries the scope it was queued under (None here: scoping
        # off), and the writer passes it to the insert as scope=.
        self.assertEqual(
            set(p._insert.call_args.kwargs),
            {
                "memory_id",
                "session_id",
                "role",
                "content",
                "target",
                "metadata",
                "embed",
                "scope",
            },
        )
        self.assertIsNone(p._insert.call_args.kwargs["scope"])

    def test_the_same_row_kept_twice_is_one_row(self):
        p = self.provider()
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            _fail_ladder(p, _item())
            _fail_ladder(p, _item())
        self.assertEqual(len(_rows(self.home)), 1)


class TestNotKept(_Home):
    def test_a_mirror_unit_that_fails_is_not_kept(self):
        p = self.provider()
        p._apply_memory_mirror = MagicMock(
            side_effect=RuntimeError("DPY-4005: timed out")
        )
        unit = {
            "mirror": {
                "action": "add",
                "target": "memory",
                "session_id": "sess-1",
                "host": "h",
                "insert": _item(memory_id="md_1"),
                "delete": None,
            }
        }
        with (
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.001),
        ):
            p._write_item_with_retry(unit)
        self.assertTrue(
            _messages(cm)[0].startswith("oracle memory mirror failed: DPY-4005")
        )
        self.assertNotIn("kept=", _messages(cm)[0])
        self.assertFalse(self.store_file().exists())
        self.assertEqual(p.health()["write_backlog"]["kept"], 0)

    def test_a_mirror_unit_that_is_dropped_is_not_kept(self):
        p = self.provider(pool=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_memory_write("add", "memory", SECRET)
        self.assertTrue(_messages(cm)[0].startswith("oracle memory mirror dropped:"))
        self.assertNotIn("kept=", _messages(cm)[0])
        self.assertFalse(self.store_file().exists())

    def test_a_skill_event_that_is_dropped_is_not_kept(self):
        p = self.provider(pool=False)
        with (
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
            patch.object(p, "_revive_with_last_config", return_value=False),
        ):
            p.on_skill_lifecycle(action="edited", skill_name="pdf")
        self.assertTrue(
            any(m.startswith("on_skill_lifecycle: dropping") for m in _messages(cm)),
            _messages(cm),
        )
        self.assertFalse(any("kept=" in m for m in _messages(cm)))
        self.assertFalse(self.store_file().exists())

    def test_a_provider_that_failed_closed_keeps_nothing(self):
        p = oracle_plugin.OracleMemoryProvider()
        with (
            patch.object(
                oracle_plugin,
                "get_secret",
                lambda k, d=None: "required" if k == "HERMES_ORACLE_SCOPE_MODE" else d,
            ),
            self.assertLogs(oracle_plugin.logger, level="ERROR"),
        ):
            p.initialize("sess-1", hermes_home=str(self.home), platform="telegram")
        self.assertIn("no memory scope can be bound", p._init_error)
        p._tuning = _tuning("turn")
        # It has no row to keep: the turn is not queued, not reported and
        # not counted (#85, #103), so the store is never asked.
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p.sync_turn("please remember that the deploy window is Tuesday", "noted")
        self.assertFalse(self.store_file().parent.exists())
        health = p.health()
        self.assertEqual(health["write_drops"]["background"], 0)
        self.assertEqual(
            (health["write_backlog"]["kept"], health["write_backlog"]["not_kept"]),
            (0, 0),
        )

    def test_a_provider_that_was_never_initialized_keeps_nothing(self):
        p = oracle_plugin.OracleMemoryProvider()
        p._hermes_home = self.home
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p._queue_background_insert(**_item())
        self.assertTrue(_messages(cm)[0].endswith(" kept=no (no memory scope)"))
        self.assertFalse(self.store_file().parent.exists())

    def test_a_row_handed_to_a_live_peer_is_not_kept(self):
        dead, live = self.provider(), self.provider()
        dead._write_stop.set()
        with (
            patch.object(dead, "_live_provider_for", return_value=live),
            patch.object(live, "_ensure_write_worker"),
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            dead._queue_background_insert(**_item())
        self.assertEqual(live._write_queue.qsize(), 1)
        self.assertFalse(self.store_file().exists())


class TestStoreFailures(_Home):
    """The store cannot take the row: it is lost as before, the WARNING says
    why it was not kept, nothing raises."""

    def _dropped(self, p, **item):
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p._queue_background_insert(**_item(**item))
        return _messages(cm)

    def _assert_not_kept(self, p, why, messages):
        self.assertTrue(
            messages[0].startswith(
                "oracle background insert dropped: provider not initialized; "
            )
        )
        self.assertTrue(messages[0].endswith(f" kept=no ({why})"), messages[0])
        health = p.health()
        self.assertEqual(health["write_drops"]["background"], 1)
        self.assertEqual(
            (health["write_backlog"]["kept"], health["write_backlog"]["not_kept"]),
            (0, 1),
        )
        for m in messages:
            assert_no_secrets(self, m, SECRETS)

    def test_no_profile_folder(self):
        p = _provider(self.home / "gone", pool=False)
        self._assert_not_kept(p, "no profile folder", self._dropped(p))
        self.assertFalse((self.home / "gone").exists())  # never created

    def test_home_not_known(self):
        p = self.provider(pool=False)
        p._hermes_home = None
        with patch.object(oracle_plugin, "_hermes_home_path", return_value=None):
            messages = self._dropped(p)
            self._assert_not_kept(p, "no profile folder", messages)

    @unittest.skipUnless(
        POSIX and os.geteuid() != 0, "needs a file mode the user cannot write through"
    )
    def test_unwritable_folder(self):
        p = self.provider(pool=False)
        os.chmod(self.home, 0o500)
        try:
            self._assert_not_kept(p, "store not writable", self._dropped(p))
        finally:
            os.chmod(self.home, 0o700)

    def test_locked_beyond_the_timeout_does_not_block_the_caller(self):
        p = self.provider(pool=False)
        self._dropped(p, memory_id="turn_first")
        holder = sqlite3.connect(str(self.store_file()), isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("BEGIN IMMEDIATE")
        with patch.object(oracle_plugin, "_BACKLOG_BUSY_TIMEOUT_SECS", 0.05):
            started = time.monotonic()
            messages = self._dropped(p, memory_id="turn_second")
            elapsed = time.monotonic() - started
        self.assertTrue(messages[0].endswith(" kept=no (store locked)"), messages[0])
        self.assertLess(elapsed, 5.0)
        holder.execute("ROLLBACK")
        self.assertEqual([r["memory_id"] for r in _rows(self.home)], ["turn_first"])

    def test_corrupt_file_is_left_alone(self):
        self.store_file().parent.mkdir()
        garbage = b"this is not a database " * 40
        self.store_file().write_bytes(garbage)
        p = self.provider(pool=False)
        self._assert_not_kept(p, "store unreadable", self._dropped(p))
        self.assertEqual(self.store_file().read_bytes(), garbage)
        self.assertEqual(p.health()["write_backlog"]["store"], "store unreadable")

    def test_newer_schema_is_left_alone(self):
        p = self.provider(pool=False)
        self._dropped(p, memory_id="turn_old")
        conn = sqlite3.connect(str(self.store_file()))
        conn.execute("PRAGMA user_version = 99")
        conn.commit()
        conn.close()
        before = self.store_file().read_bytes()
        q = self.provider(pool=False)
        self._assert_not_kept(
            q,
            "store schema is not this version's",
            self._dropped(q, memory_id="turn_new"),
        )
        self.assertEqual(self.store_file().read_bytes(), before)
        health = q.health()["write_backlog"]
        self.assertEqual(
            (health["store"], health["waiting"]),
            ("store schema is not this version's", None),
        )
        # A replay leaves it alone as well, and says so once.
        live = self.provider()
        live._backlog_pending = True
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            live._replay_backlog()
            live._backlog_pending = True
            live._replay_backlog()
        self.assertEqual(
            _messages(cm),
            [
                "oracle write backlog: the local store cannot be used and is left as it is "
                "(store schema is not this version's)"
            ],
        )
        live._insert.assert_not_called()
        self.assertEqual(self.store_file().read_bytes(), before)

    def test_a_file_of_another_program_is_left_alone(self):
        self.store_file().parent.mkdir()
        conn = sqlite3.connect(str(self.store_file()))
        conn.execute("CREATE TABLE other (x)")
        conn.commit()
        conn.close()
        before = self.store_file().read_bytes()
        p = self.provider(pool=False)
        self._assert_not_kept(p, "store unreadable", self._dropped(p))
        self.assertEqual(self.store_file().read_bytes(), before)

    def test_a_store_error_never_raises_into_the_writer(self):
        p = self.provider()
        with (
            patch.object(
                oracle_plugin._WriteBacklog, "keep", side_effect=ValueError(SECRET)
            ),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            _fail_ladder(p, _item())
        self.assertTrue(_messages(cm)[0].endswith(" attempt=3/3 kept=no (store error)"))
        self.assertEqual(p.health()["write_failures"], 1)

    def test_a_full_disk_is_named(self):
        import errno

        p = self.provider(pool=False)
        # While the file is created, and while SQLite writes it.
        for where, error in (
            ("_secure", OSError(errno.ENOSPC, "No space left on device")),
            ("_open", sqlite3.OperationalError("database or disk is full")),
        ):
            with (
                self.subTest(where=where),
                patch.object(oracle_plugin._WriteBacklog, where, side_effect=error),
            ):
                messages = self._dropped(p)
                self.assertTrue(
                    messages[0].endswith(" kept=no (disk full)"), messages[0]
                )

    def test_the_reasons_are_fixed_words(self):
        import errno

        cases = (
            (sqlite3.OperationalError("database is locked"), "store locked"),
            (
                sqlite3.OperationalError("attempt to write a readonly database"),
                "store not writable",
            ),
            (
                sqlite3.OperationalError("unable to open database file"),
                "store not writable",
            ),
            (sqlite3.OperationalError(f"near {SECRET}"), "store error"),
            (sqlite3.DatabaseError("file is not a database"), "store unreadable"),
            (
                sqlite3.DatabaseError("database disk image is malformed"),
                "store unreadable",
            ),
            (PermissionError(errno.EACCES, "Permission denied"), "store not writable"),
            (
                FileNotFoundError(errno.ENOENT, "No such file or directory"),
                "no profile folder",
            ),
            (OSError(errno.EIO, f"Input/output error {SECRET}"), "store error"),
            (ValueError(SECRET), "store error"),
            (oracle_plugin._BacklogUnavailable("store locked"), "store locked"),
        )
        for error, words in cases:
            with self.subTest(error=repr(error)[:50]):
                self.assertEqual(oracle_plugin._backlog_reason(error), words)

    def test_a_row_without_text_is_not_kept(self):
        p = self.provider(pool=False)
        messages = self._dropped(p, content=None)
        self.assertTrue(
            messages[0].endswith(" kept=no (row not storable)"), messages[0]
        )


@unittest.skipUnless(POSIX, "file modes")
class TestPrivacy(_Home):
    def _keep_one(self, **item):
        p = self.provider(pool=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p._queue_background_insert(**_item(**item))
        return p, _messages(cm)

    def test_directory_and_file_are_created_private(self):
        old = os.umask(0o022)
        try:
            self._keep_one()
        finally:
            os.umask(old)
        self.assertEqual(self.store_file().parent.name, "oracle_backlog")
        self.assertEqual(_mode(self.store_file().parent), 0o700)
        self.assertEqual(_mode(self.store_file()), 0o600)

    def test_the_modes_are_set_when_the_two_are_created_not_corrected_afterwards(self):
        old = os.umask(0)
        try:
            with patch.object(oracle_plugin.os, "chmod") as chmod:
                self._keep_one()
        finally:
            os.umask(old)
        chmod.assert_not_called()
        self.assertEqual(_mode(self.store_file().parent), 0o700)
        self.assertEqual(_mode(self.store_file()), 0o600)

    def test_modes_found_wider_are_corrected(self):
        self._keep_one()
        os.chmod(self.store_file().parent, 0o755)
        os.chmod(self.store_file(), 0o644)
        stray = Path(str(self.store_file()) + "-wal")
        stray.write_bytes(b"")
        os.chmod(stray, 0o644)
        self._keep_one(memory_id="turn_0002")
        self.assertEqual(_mode(self.store_file().parent), 0o700)
        self.assertEqual(_mode(self.store_file()), 0o600)
        if stray.exists():
            self.assertEqual(_mode(stray), 0o600)
        # A read corrects them too.
        os.chmod(self.store_file(), 0o664)
        self.provider().health()
        self.assertEqual(_mode(self.store_file()), 0o600)

    def test_the_journal_of_an_open_write_is_private_and_gone_afterwards(self):
        self._keep_one()
        journal = Path(str(self.store_file()) + "-journal")
        old = os.umask(0o022)
        conn = sqlite3.connect(str(self.store_file()), isolation_level=None)
        try:
            self.assertEqual(
                conn.execute("PRAGMA journal_mode").fetchone()[0], "delete"
            )
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("UPDATE backlog SET attempts = attempts + 1")
            self.assertTrue(journal.exists())
            self.assertEqual(_mode(journal), 0o600)
            conn.execute("COMMIT")
        finally:
            conn.close()
            os.umask(old)
        self.assertEqual(
            sorted(f.name for f in self.store_file().parent.iterdir()), ["backlog.db"]
        )

    def test_text_of_a_row_that_left_the_store_is_not_in_the_file(self):
        self._keep_one()
        self.assertIn(SECRET.encode(), self.store_file().read_bytes())
        store = _store(self.home)
        row = store.claim(None, "owner-1", 5)[0]
        store.done(row["seq"])
        self.assertNotIn(SECRET.encode(), self.store_file().read_bytes())
        self.assertNotIn(b"Marlow", self.store_file().read_bytes())

    def test_no_content_in_a_warning_or_in_health(self):
        p = self.provider()
        with self.assertLogs(oracle_plugin.logger, level="DEBUG") as cm:
            _fail_ladder(p, _item(), "ORA-12899: value too large")
            p._insert.side_effect = RuntimeError("ORA-12899: value too large")
            with patch.object(oracle_plugin, "_BACKLOG_ROW_RETRY_SECS", 0.0):
                for _ in range(oracle_plugin._BACKLOG_PARK_AFTER):
                    p._backlog_pending = True
                    p._replay_backlog()
            with patch.object(oracle_plugin, "_BACKLOG_MAX_ROWS", 1):
                _fail_ladder(
                    p, _item(memory_id="turn_0002"), "ORA-12899: value too large"
                )
            p._log_loss_summary("session end")
        text = "\n".join(_messages(cm)) + json.dumps(p.health()) + p._write_loss_note()
        self.assertIn("parked", text)
        self.assertIn("evicted", text)
        assert_no_secrets(self, text, SECRETS)


class TestReplay(_Home):
    def _kept(self, p=None, **item):
        p = p or self.provider(pool=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p._queue_background_insert(**_item(**item))
        return p

    def test_a_replay_stores_the_row_once_with_the_values_it_was_kept_with(self):
        keeper = self.provider(pool=False, agent="agent-keeper", session="sess-keeper")
        self._kept(keeper, memory_id="turn_a", session_id="sess-then")
        captured = time.time() - 3600.0
        conn = sqlite3.connect(str(self.store_file()))
        conn.execute("UPDATE backlog SET captured_at = ?", (captured,))
        conn.commit()
        conn.close()
        p = self.db_provider(agent="agent-now", session="sess-now")
        p._backlog_pending = True
        p._replay_backlog()
        self.assertEqual(p._pool.inserts, ["turn_a"])
        sql, binds = p._pool.rows["turn_a"]
        self.assertEqual(
            sql,
            "INSERT /*+ NO_PARALLEL */ INTO hermes_agent_memory (memory_id, session_id, agent_id, role, content, "
            "embedding, created_at, target, metadata, content_txt, embedding_model, embedding_updated_at) "
            "VALUES (:1, :2, :3, :4, :5, NULL, SYSTIMESTAMP - NUMTODSINTERVAL(:6, 'SECOND'), :7, :8, :9, NULL, "
            "SYSTIMESTAMP)",
        )
        self.assertEqual(
            binds[:5], ("turn_a", "sess-then", "agent-keeper", "turn", SECRET)
        )
        self.assertAlmostEqual(binds[5], 3600.0, delta=30.0)
        self.assertEqual(binds[6:], ("memory", json.dumps({"kind": "turn"}), SECRET))
        self.assertEqual(_rows(self.home), [])
        health = p.health()["write_backlog"]
        self.assertEqual(
            (health["waiting"], health["written_again"], health["already_stored"]),
            (0, 1, 0),
        )
        # A second replay stores nothing.
        p._backlog_pending = True
        p._replay_backlog()
        self.assertEqual(p._pool.inserts, ["turn_a"])

    def test_an_ordinary_write_keeps_its_statement(self):
        p = self.db_provider()
        p._insert(
            memory_id="turn_live",
            session_id="s",
            role="turn",
            content="c",
            target="memory",
            metadata={"kind": "turn"},
            embed=False,
        )
        sql, binds = p._pool.rows["turn_live"]
        self.assertEqual(
            sql,
            "INSERT /*+ NO_PARALLEL */ INTO hermes_agent_memory (memory_id, session_id, agent_id, role, content, "
            "embedding, created_at, target, metadata, content_txt, embedding_model, embedding_updated_at) "
            "VALUES (:1, :2, :3, :4, :5, NULL, SYSTIMESTAMP, :6, :7, :8, NULL, SYSTIMESTAMP)",
        )
        self.assertEqual(
            binds,
            (
                "turn_live",
                "s",
                "agent-a",
                "turn",
                "c",
                "memory",
                json.dumps({"kind": "turn"}),
                "c",
            ),
        )

    def test_an_embedded_row_is_embedded_again_and_a_scoped_row_carries_its_scope(self):
        keeper = self.provider(pool=False, scope="u:telegram:42")
        self._kept(keeper, memory_id="fact_1", embed=True)
        p = self.db_provider(scope="u:telegram:42")
        p._backlog_pending = True
        p._replay_backlog()
        sql, binds = p._pool.rows["fact_1"]
        self.assertIn("VECTOR_EMBEDDING(", sql)
        self.assertIn("SYSTIMESTAMP - NUMTODSINTERVAL(:7, 'SECOND')", sql)
        self.assertTrue(sql.endswith(":12)"))
        self.assertEqual(len(binds), 12)
        self.assertEqual((binds[0], binds[-1]), ("fact_1", "u:telegram:42"))

    def test_a_row_already_stored_is_recognised_and_removed_without_a_second_row(self):
        self._kept(memory_id="turn_a")
        p = self.db_provider()
        p._pool.rows["turn_a"] = ("earlier", ())
        p._backlog_pending = True
        p._replay_backlog()
        self.assertEqual(p._pool.inserts, [])
        self.assertEqual(p._pool.rows["turn_a"], ("earlier", ()))
        self.assertEqual(_rows(self.home), [])
        health = p.health()["write_backlog"]
        self.assertEqual((health["written_again"], health["already_stored"]), (0, 1))

    def test_a_crash_between_the_commit_and_the_removal_ends_in_one_row(self):
        self._kept(memory_id="turn_a")
        p = self.db_provider()
        p._backlog_pending = True
        # The insert commits; the process dies before the row leaves the store.
        with (
            patch.object(
                oracle_plugin._WriteBacklog, "done", side_effect=SystemExit("killed")
            ),
            patch.object(oracle_plugin._WriteBacklog, "release"),
            self.assertRaises(SystemExit),
        ):
            p._replay_backlog()
        self.assertEqual(p._pool.inserts, ["turn_a"])
        self.assertEqual([r["memory_id"] for r in _rows(self.home)], ["turn_a"])
        # The next process: the claim of the dead one has to run out first.
        q = self.db_provider()
        q._pool = p._pool
        q._backlog_pending = True
        q._replay_backlog()
        self.assertEqual([r["memory_id"] for r in _rows(self.home)], ["turn_a"])
        with patch.object(oracle_plugin, "_BACKLOG_CLAIM_LEASE_SECS", 0.0):
            q._backlog_pending = True
            q._replay_backlog()
        self.assertEqual(p._pool.inserts, ["turn_a"])  # one row, never a second
        self.assertEqual(_rows(self.home), [])
        self.assertEqual(q.health()["write_backlog"]["already_stored"], 1)

    def test_a_unique_error_the_table_does_not_confirm_is_not_taken_for_stored(self):
        self._kept(memory_id="turn_a")
        p = self.db_provider()
        p._pool.errors.append(
            RuntimeError("ORA-00001: unique constraint (APP.SOME_OTHER_UK) violated")
        )
        p._backlog_pending = True
        p._replay_backlog()
        rows = _rows(self.home)
        self.assertEqual(
            [(r["memory_id"], r["failures"], r["replay_error"]) for r in rows],
            [("turn_a", 1, "ORA-00001")],
        )
        self.assertEqual(p.health()["write_backlog"]["already_stored"], 0)

    def test_oldest_first_and_a_bounded_number_per_pass(self):
        keeper = self.provider(pool=False)
        for n in range(7):
            self._kept(keeper, memory_id=f"turn_{n}")
        p = self.db_provider()
        with patch.object(oracle_plugin, "_BACKLOG_PASS_ROWS", 3):
            p._backlog_pending = True
            p._replay_backlog()
            self.assertEqual(p._pool.inserts, ["turn_0", "turn_1", "turn_2"])
            self.assertTrue(p._replay_due)  # more are waiting: the writer goes on
            p._replay_backlog()
            p._replay_backlog()
        self.assertEqual(p._pool.inserts, [f"turn_{n}" for n in range(7)])
        self.assertFalse(p._replay_due)
        self.assertFalse(p._backlog_pending)

    def test_a_transient_error_stops_the_pass_and_leaves_the_rows(self):
        keeper = self.provider(pool=False)
        for n in range(3):
            self._kept(keeper, memory_id=f"turn_{n}")
        for error in (
            "DPY-4005: timed out waiting for the pool",
            "ORA-00060: deadlock detected",
            "ORA-03113: end-of-file on communication channel",
            "DPY-4024: call timeout exceeded",
        ):
            with self.subTest(error=error):
                p = self.db_provider()
                p._pool.errors.append(RuntimeError(error))
                p._backlog_pending = True
                p._replay_backlog()
                self.assertEqual(
                    p._pool.inserts, []
                )  # the rows behind it were not tried
                rows = _rows(self.home)
                self.assertEqual(
                    [
                        (r["memory_id"], r["failures"], r["parked"], r["claim_owner"])
                        for r in rows
                    ],
                    [(f"turn_{n}", 0, 0, None) for n in range(3)],
                )
                self.assertFalse(p._replay_due)
                self.assertTrue(p._backlog_pending)
                # Not at once after the next good write either.
                p._note_write_ok()
                self.assertFalse(p._replay_due)
                p._backlog_not_before = 0.0
                p._note_write_ok()
                self.assertTrue(p._replay_due)

    def test_a_lost_pool_stops_the_pass(self):
        self._kept(memory_id="turn_a")
        p = self.provider()
        p._backlog_pending = True

        def insert(**kw):
            p._pool = None
            raise RuntimeError("pool not initialized")

        p._insert.side_effect = insert
        p._replay_backlog()
        self.assertEqual(
            [(r["failures"], r["claim_owner"]) for r in _rows(self.home)], [(0, None)]
        )

    def test_a_permanent_error_parks_the_row_after_the_limit_and_the_rows_behind_it_are_written(
        self,
    ):
        keeper = self.provider(pool=False)
        for n in range(3):
            self._kept(keeper, memory_id=f"turn_{n}")
        p = self.db_provider()
        bad = 'ORA-12899: value too large for column "APP"."T"."ROLE" (actual: 70, maximum: 64)'
        with (
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
            patch.object(oracle_plugin, "_BACKLOG_ROW_RETRY_SECS", 0.0),
        ):
            for attempt in range(1, oracle_plugin._BACKLOG_PARK_AFTER + 1):
                p._pool.errors.append(RuntimeError(bad))
                p._backlog_pending = True
                p._replay_backlog()
                row = _rows(self.home)[0]
                self.assertEqual(
                    (row["memory_id"], row["failures"], row["attempts"]),
                    ("turn_0", attempt, attempt),
                )
        # The rows behind it went in on the first pass.
        self.assertEqual(p._pool.inserts, ["turn_1", "turn_2"])
        row = _rows(self.home)[0]
        self.assertEqual(
            (row["parked"], row["replay_error"], row["error_code"]),
            (1, "ORA-12899", None),
        )
        self.assertEqual(
            _messages(cm),
            [
                "oracle write backlog: row parked after 3 failed attempts to write it again (ORA-12899); "
                "kind=turn memory_id=turn_0 session=sess-9"
            ],
        )
        # Parked: kept, shown, not tried again.
        p._backlog_pending = True
        p._replay_backlog()
        self.assertEqual(p._pool.inserts, ["turn_1", "turn_2"])
        health = p.health()["write_backlog"]
        self.assertEqual((health["waiting"], health["parked"]), (0, 1))

    def test_a_row_that_failed_is_not_tried_again_before_its_wait_is_over(self):
        keeper = self.provider(pool=False)
        for n in range(2):
            self._kept(keeper, memory_id=f"turn_{n}")
        p = self.db_provider()
        p._pool.errors.append(RuntimeError("ORA-01653: unable to extend table APP.T"))
        p._backlog_pending = True
        p._replay_backlog()
        self.assertEqual(p._pool.inserts, ["turn_1"])
        # Still waiting, so a later write looks again; but not this row, yet.
        self.assertTrue(p._backlog_pending)
        for _ in range(3):
            p._backlog_pending = True
            p._replay_backlog()
        row = _rows(self.home)[0]
        self.assertEqual(
            (row["memory_id"], row["failures"], row["attempts"], row["parked"]),
            ("turn_0", 1, 1, 0),
        )
        self.assertAlmostEqual(
            row["retry_at"],
            time.time() + oracle_plugin._BACKLOG_ROW_RETRY_SECS,
            delta=60,
        )
        store = _store(self.home)
        self.assertEqual(store.claim(None, "o1", 5, now=row["retry_at"] - 1), [])
        self.assertEqual(
            [
                r["memory_id"]
                for r in store.claim(None, "o1", 5, now=row["retry_at"] + 1)
            ],
            ["turn_0"],
        )

    def test_three_refusals_in_a_row_end_the_pass(self):
        keeper = self.provider(pool=False)
        for n in range(6):
            self._kept(keeper, memory_id=f"turn_{n}")
        p = self.db_provider()
        p._pool.errors += [
            RuntimeError("ORA-01653: unable to extend table APP.T") for _ in range(4)
        ]
        p._backlog_pending = True
        p._replay_backlog()
        self.assertEqual(p._pool.inserts, [])
        self.assertEqual([r["failures"] for r in _rows(self.home)], [1, 1, 1, 0, 0, 0])
        self.assertFalse(p._replay_due)
        p._note_write_ok()  # and the next pass waits, as after a transient error
        self.assertFalse(p._replay_due)
        # One refusal between rows that go in does not end a pass.
        p._pool.errors[:] = [RuntimeError("ORA-12899: value too large")]
        p._backlog_not_before = 0.0
        p._replay_backlog()
        self.assertEqual(p._pool.inserts, ["turn_4", "turn_5"])
        self.assertEqual(
            [(r["memory_id"], r["failures"]) for r in _rows(self.home)],
            [("turn_0", 1), ("turn_1", 1), ("turn_2", 1), ("turn_3", 1)],
        )

    def test_an_error_without_a_database_code_counts_once_and_stops_the_pass(self):
        keeper = self.provider(pool=False)
        for n in range(2):
            self._kept(keeper, memory_id=f"turn_{n}")
        p = self.db_provider()
        p._pool.errors.append(RuntimeError("DPY-6005: cannot connect to database"))
        p._backlog_pending = True
        p._replay_backlog()
        self.assertEqual(p._pool.inserts, [])
        self.assertEqual(
            [(r["memory_id"], r["failures"]) for r in _rows(self.home)],
            [("turn_0", 1), ("turn_1", 0)],
        )

    def test_an_id_too_long_for_the_table_is_a_permanent_error(self):
        self._kept(memory_id="turn_" + "x" * 40)
        p = self.db_provider()
        p._column_widths = {"MEMORY_ID": 32}
        p._recheck_column_widths = MagicMock()
        p._backlog_pending = True
        p._replay_backlog()
        self.assertEqual(
            [(r["failures"], r["replay_error"]) for r in _rows(self.home)],
            [(1, "_IdTooLong")],
        )

    def test_nothing_is_replayed_without_a_pool_or_after_shutdown(self):
        self._kept(memory_id="turn_a")
        p = self.provider(pool=False)
        p._backlog_pending = True
        p._replay_backlog()
        q = self.provider()
        q._write_stop.set()
        q._backlog_pending = True
        q._replay_backlog()
        q._insert.assert_not_called()
        self.assertEqual(len(_rows(self.home)), 1)


class TestScope(_Home):
    def _kept_under(self, scope):
        keeper = self.provider(pool=False, scope=scope)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            keeper._queue_background_insert(**_item(memory_id="turn_a"))

    def _replays(self, scope):
        p = self.provider(scope=scope)
        p._backlog_pending = True
        p._replay_backlog()
        return p._insert.call_count

    def test_a_users_row_is_written_only_by_a_provider_of_its_own_scope(self):
        self._kept_under("u:telegram:42")
        self.assertEqual(self._replays("global"), 0)  # the operator's
        self.assertEqual(self._replays("u:telegram:43"), 0)  # another user's
        self.assertEqual(self._replays("u:TELEGRAM:42"), 0)  # exactly, not nearly
        self.assertEqual(self._replays(None), 0)  # scoping off
        self.assertEqual(len(_rows(self.home)), 1)
        self.assertEqual(self._replays("u:telegram:42"), 1)
        self.assertEqual(_rows(self.home), [])

    def test_a_row_kept_with_scoping_off_is_its_own_case(self):
        self._kept_under(None)
        self.assertEqual(self._replays("global"), 0)
        self.assertEqual(self._replays("u:telegram:42"), 0)
        self.assertEqual(self._replays(None), 1)

    def test_the_operators_row_is_not_written_by_a_user_or_with_scoping_off(self):
        self._kept_under("global")
        self.assertEqual(self._replays("u:telegram:42"), 0)
        self.assertEqual(self._replays(None), 0)
        self.assertEqual(self._replays("global"), 1)

    def test_a_provider_that_failed_closed_replays_nothing(self):
        self._kept_under(None)
        p = self.provider()
        p._scope_bound = False
        p._initialized = False
        p._backlog_pending = True
        p._replay_backlog()
        p._insert.assert_not_called()

    def test_the_replayed_row_carries_the_scope_it_was_kept_under(self):
        self._kept_under("global")
        p = self.db_provider(scope="global")
        p._backlog_pending = True
        p._replay_backlog()
        self.assertEqual(p._pool.rows["turn_a"][1][-1], "global")


class _DriverPool(_FakeDb):
    """What the mocked driver hands out as its session pool."""

    busy, max = 0, 6

    def close(self, *args, **kwargs):
        pass


class TestScopeBound(_Home):
    """Only a provider whose last initialize() bound a scope takes part in
    the store (scoping off is one). An open pool alone is not enough: #97
    describes a provider that was refused for its scope and has its pool
    opened again without one. It has no scope and it is not "scoping off"."""

    def setUp(self):
        super().setUp()
        self.secrets = {
            "OCI_DB_USER": "MEM",
            "OCI_DB_PASSWORD": "pw",
            "OCI_DB_DSN": "db_low",
        }
        get_secret = patch.object(
            oracle_plugin,
            "get_secret",
            side_effect=lambda k, d=None: self.secrets.get(k, d),
        )
        get_secret.start()
        self.addCleanup(get_secret.stop)
        oracle_plugin._reset_pool_registry()
        self.addCleanup(oracle_plugin._reset_pool_registry)

    def driver(self, *pools):
        """Mock the driver: SessionPool hands out *pools* in order; no schema
        work and no startup scan. Returns the SessionPool mock."""
        for target, attribute, value in (
            (oracle_plugin.OracleMemoryProvider, "_ensure_schema", lambda self: None),
            (
                oracle_plugin.OracleMemoryProvider,
                "_start_backfill_scan",
                lambda self: None,
            ),
        ):
            patcher = patch.object(target, attribute, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch("oracledb.SessionPool", side_effect=list(pools))
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _waiting_without_a_scope(self):
        keeper = self.provider(pool=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            keeper._queue_background_insert(**_item(memory_id="turn_a"))
        rows = _rows(self.home)
        self.assertEqual(
            [
                (r["memory_id"], r["scoped"], r["attempts"], r["claim_owner"])
                for r in rows
            ],
            [("turn_a", 0, 0, None)],
        )
        return rows

    @staticmethod
    def _claims(p):
        """Record every claim this provider makes in the store (its own
        only: another provider's writer thread is not counted)."""
        claims, real_store = [], p._backlog_store

        def store():
            opened = real_store()
            if opened is not None:
                real_claim = opened.claim
                opened.claim = lambda *a, **kw: (
                    claims.append(a),
                    real_claim(*a, **kw),
                )[1]
            return opened

        p._backlog_store = store
        return claims

    def _row_that_cannot_be_written(self, p, db, memory_id):
        """Queue one row for the background writer; *db* fails every attempt."""
        db.errors = [
            RuntimeError("DPY-4005: timed out")
        ] * oracle_plugin._BG_INSERT_ATTEMPTS
        with (
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.001),
        ):
            p._queue_background_insert(**_item(memory_id=memory_id))
            _settle(p)
        self.assertEqual(db.errors, [])
        return _messages(cm)

    def test_a_provider_refused_for_its_scope_is_not_opened_again_and_keeps_and_replays_nothing(
        self,
    ):
        waiting = self._waiting_without_a_scope()
        first, second = _DriverPool(), _DriverPool()
        session_pool = self.driver(first, second)
        self.secrets["HERMES_ORACLE_SCOPE_MODE"] = "required"
        p = oracle_plugin.OracleMemoryProvider()
        self._providers.append(p)
        p.initialize(
            "sess-1",
            hermes_home=str(self.home),
            platform="api_server",
            gateway_session_key="owui:alice",
        )
        self.assertEqual(
            (p._scope_id, p._scope_bound, p._initialized), ("u:owui:alice", True, True)
        )
        _settle(
            p
        )  # initialize() found the store file and had the writer look: nothing waits under this scope
        self.assertEqual(_rows(self.home), waiting)
        # The same instance again, now with nothing that names a user: refused.
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            p.initialize("sess-2", hermes_home=str(self.home), platform="api_server")
        self.assertIn("HERMES_ORACLE_SCOPE_MODE=required", p._init_error)
        self.assertEqual(
            (p._pool, p._scope_id, p._scope_bound, p._initialized),
            (None, None, False, False),
        )
        # A skill event no live provider serves does not open its pool again
        # (#97): the second pool is never asked for, and the event is said.
        p._tuning = _tuning("turn")
        claims = self._claims(p)
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_skill_lifecycle(
                action="edited", skill_name="pdf", session_id="sess-gone"
            )
        self.assertEqual(len(_messages(cm)), 1)
        self.assertIn("serves a session without memory", _messages(cm)[0])
        self.assertEqual(
            (session_pool.call_count, p._pool, p._initialized), (1, None, False)
        )
        self.assertEqual((p._scope_id, p._scope_bound), (None, False))
        self.assertIn("HERMES_ORACLE_SCOPE_MODE=required", p._init_error)

        # So it has no pool to replay with or to write to: a row that reaches
        # it is not queued, not kept and not counted, and the row kept with
        # scoping off stays where it is.
        p._backlog_pending = True
        p._replay_backlog()
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p._queue_background_insert(**_item(memory_id="turn_b"))
        self.assertEqual(claims, [])
        self.assertEqual((first.inserts, second.inserts), ([], []))
        self.assertEqual(_rows(self.home), waiting)
        counts = p._backlog_health()
        self.assertEqual(
            (counts["kept"], counts["not_kept"], counts["written_again"]), (0, 0, 0)
        )
        self.assertEqual(
            (p.health()["write_failures"], p.health()["write_drops"]["background"]),
            (0, 0),
        )

    def test_an_open_pool_without_a_bound_scope_keeps_and_replays_nothing(self):
        waiting = self._waiting_without_a_scope()
        p = self.provider()
        p._scope_bound = False
        self.assertTrue(p._initialized)
        self.assertFalse(p._backlog_scope_known())
        claims = self._claims(p)
        p._backlog_pending = True
        p._replay_backlog()
        self.assertEqual(claims, [])
        p._insert.assert_not_called()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            _fail_ladder(p, _item(memory_id="turn_b"))
        self.assertTrue(
            _messages(cm)[0].endswith(" attempt=3/3 kept=no (no memory scope)"),
            _messages(cm),
        )
        self.assertEqual(_rows(self.home), waiting)
        health = p.health()["write_backlog"]
        self.assertEqual(
            (health["kept"], health["not_kept"], health["waiting"]), (0, 1, 1)
        )

    def test_a_provider_initialized_with_scoping_off_keeps_and_replays(self):
        db = _DriverPool()
        self.driver(db)
        p = oracle_plugin.OracleMemoryProvider()
        self._providers.append(p)
        p.initialize(
            "sess-1", hermes_home=str(self.home)
        )  # no HERMES_ORACLE_SCOPE_MODE: off
        self.assertEqual(
            (p._scope_id, p._scope_bound, p._initialized), (None, True, True)
        )
        self.assertTrue(p._backlog_scope_known())
        self.assertEqual(
            self._row_that_cannot_be_written(p, db, "turn_a"),
            [
                "oracle background insert failed: DPY-4005: timed out; kind=turn memory_id=turn_a session=sess-9 "
                "attempt=3/3 kept=yes"
            ],
        )
        self.assertEqual(
            [(r["memory_id"], r["scoped"], r["scope_id"]) for r in _rows(self.home)],
            [("turn_a", 0, None)],
        )
        # The next write that works brings the kept row along.
        claims = self._claims(p)
        p._queue_background_insert(**_item(memory_id="turn_b"))
        _settle(p)
        self.assertEqual(
            [c[0] for c in claims][:1], [None]
        )  # the scope it claims under: none
        self.assertEqual(db.inserts, ["turn_b", "turn_a"])
        self.assertEqual(_rows(self.home), [])
        counts = p._backlog_health()
        self.assertEqual(
            (counts["kept"], counts["not_kept"], counts["written_again"]), (1, 0, 1)
        )


class TestBounds(_Home):
    def test_the_constants(self):
        self.assertEqual(oracle_plugin._BACKLOG_MAX_ROWS, 5000)
        self.assertEqual(oracle_plugin._BACKLOG_MAX_BYTES, 32 * 1024 * 1024)
        self.assertEqual(oracle_plugin._BACKLOG_PASS_ROWS, 25)
        self.assertEqual(oracle_plugin._BACKLOG_PARK_AFTER, 3)

    def _keep(self, p, n, content="x" * 100):
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p._queue_background_insert(
                **_item(memory_id=f"turn_{n}", session_id=f"sess-{n}", content=content)
            )
        return _messages(cm)

    def test_rows_the_oldest_waiting_row_is_evicted_with_a_warning_and_a_count(self):
        p = self.provider(pool=False)
        with patch.object(oracle_plugin, "_BACKLOG_MAX_ROWS", 3):
            for n in range(3):
                self.assertEqual(len(self._keep(p, n)), 1)
            messages = self._keep(p, 3, content=SECRET)
        self.assertEqual(
            messages,
            [
                "oracle write backlog: evicted the oldest waiting row to make room; "
                "kind=turn memory_id=turn_0 session=sess-0",
                "oracle background insert dropped: provider not initialized; kind=turn memory_id=turn_3 "
                "session=sess-3 kept=yes",
            ],
        )
        self.assertEqual(
            [r["memory_id"] for r in _rows(self.home)], ["turn_1", "turn_2", "turn_3"]
        )
        health = p.health()["write_backlog"]
        self.assertEqual(
            (health["waiting"], health["evicted"], health["kept"]), (3, 1, 4)
        )

    def test_bytes(self):
        p = self.provider(pool=False)
        with patch.object(oracle_plugin, "_BACKLOG_MAX_BYTES", 2500):
            for n in range(2):
                self._keep(p, n, content="y" * 1000)
            self.assertEqual(p.health()["write_backlog"]["evicted"], 0)
            messages = self._keep(p, 2, content="é" * 600)  # 1200 bytes
        self.assertEqual(
            len([m for m in messages if m.startswith("oracle write backlog: evicted")]),
            1,
        )
        self.assertEqual(
            [r["memory_id"] for r in _rows(self.home)], ["turn_1", "turn_2"]
        )
        health = p.health()["write_backlog"]
        self.assertEqual(health["evicted"], 1)
        self.assertLessEqual(health["bytes"], 2500)
        self.assertGreaterEqual(health["bytes"], 2200)

    def test_a_row_larger_than_the_whole_store_is_not_kept(self):
        p = self.provider(pool=False)
        with patch.object(oracle_plugin, "_BACKLOG_MAX_BYTES", 500):
            messages = self._keep(p, 0, content="z" * 600)
        self.assertTrue(
            messages[0].endswith(" kept=no (row larger than the store)"), messages[0]
        )

    def test_a_parked_row_is_evicted_only_when_no_row_is_waiting(self):
        p = self.provider(pool=False)
        for n in range(2):
            self._keep(p, n)
        conn = sqlite3.connect(str(self.store_file()))
        conn.execute("UPDATE backlog SET parked = 1 WHERE memory_id = 'turn_0'")
        conn.commit()
        conn.close()
        with patch.object(oracle_plugin, "_BACKLOG_MAX_ROWS", 2):
            self._keep(p, 2)
            self.assertEqual(
                [r["memory_id"] for r in _rows(self.home)], ["turn_0", "turn_2"]
            )
        with patch.object(oracle_plugin, "_BACKLOG_MAX_ROWS", 1):
            self._keep(p, 3)
        self.assertEqual([r["memory_id"] for r in _rows(self.home)], ["turn_3"])


class TestTwoProcesses(_Home):
    """Two connections to one file stand for two processes of one profile."""

    def setUp(self):
        super().setUp()
        keeper = self.provider(pool=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            for n in range(4):
                keeper._queue_background_insert(**_item(memory_id=f"turn_{n}"))
        self.a, self.b = _store(self.home), _store(self.home)

    def test_a_row_claimed_by_one_pass_is_not_taken_by_another(self):
        first = self.a.claim(None, "proc-a", 3)
        second = self.b.claim(None, "proc-b", 3)
        self.assertEqual(
            [r["memory_id"] for r in first], ["turn_0", "turn_1", "turn_2"]
        )
        self.assertEqual([r["memory_id"] for r in second], ["turn_3"])
        self.assertEqual(self.b.claim(None, "proc-c", 3), [])
        # Only the owner of a claim may write the row.
        self.assertFalse(self.b.take(first[0]["seq"], "proc-b"))
        self.assertTrue(self.a.take(first[0]["seq"], "proc-a"))

    def test_an_expired_claim_is_taken_again(self):
        now = time.time()
        self.a.claim(
            None, "proc-a", 4, now=now - oracle_plugin._BACKLOG_CLAIM_LEASE_SECS - 1
        )
        self.assertEqual(
            self.b.claim(
                None, "proc-b", 4, now=now - oracle_plugin._BACKLOG_CLAIM_LEASE_SECS + 5
            ),
            [],
        )
        taken = self.b.claim(None, "proc-b", 4, now=now)
        self.assertEqual(len(taken), 4)
        # The first owner lost its claim with the lease.
        self.assertFalse(self.a.take(taken[0]["seq"], "proc-a"))

    def test_a_released_claim_is_free_at_once(self):
        self.a.claim(None, "proc-a", 4)
        self.a.release("proc-a")
        self.assertEqual(len(self.b.claim(None, "proc-b", 4)), 4)

    def test_two_providers_replaying_at_once_write_every_row_once(self):
        db = _FakeDb()
        providers = []
        for _ in range(2):
            p = self.db_provider()
            p._pool = db
            p._backlog_pending = True
            providers.append(p)
        start = threading.Barrier(2)

        def run(p):
            start.wait(10)
            p._replay_backlog()

        threads = [threading.Thread(target=run, args=(p,)) for p in providers]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual(sorted(db.inserts), [f"turn_{n}" for n in range(4)])
        # Rows one pass held while the other looked are written by a later pass.
        for p in providers:
            p._backlog_pending = True
            p._replay_backlog()
        self.assertEqual(_rows(self.home), [])
        self.assertEqual(sorted(db.inserts), [f"turn_{n}" for n in range(4)])


class TestWriterThread(_Home):
    """When a replay runs, and on which thread."""

    def _insert_recorder(self, p, fail):
        calls = []

        def insert(**kw):
            if fail["on"]:
                raise RuntimeError("DPY-4005: timed out")
            calls.append((kw["memory_id"], threading.get_ident()))

        p._insert = insert
        return calls

    def test_kept_rows_are_written_again_after_the_next_good_write_on_the_writer_thread(
        self,
    ):
        p = self.provider()
        fail = {"on": True}
        calls = self._insert_recorder(p, fail)
        with (
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.001),
            self.assertLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p._queue_background_insert(**_item(memory_id="turn_a"))
            p._queue_background_insert(**_item(memory_id="turn_b"))
            _settle(p)
        self.assertEqual(
            [r["memory_id"] for r in _rows(self.home)], ["turn_a", "turn_b"]
        )
        fail["on"] = False
        p._queue_background_insert(**_item(memory_id="turn_c"))
        _settle(p)
        self.assertEqual([c[0] for c in calls], ["turn_c", "turn_a", "turn_b"])
        self.assertEqual({c[1] for c in calls}, {p._write_worker.ident})
        self.assertNotEqual(p._write_worker.ident, threading.get_ident())
        self.assertEqual(_rows(self.home), [])
        health = p.health()["write_backlog"]
        self.assertEqual(
            (health["kept"], health["written_again"], health["waiting"]), (2, 2, 0)
        )

    def test_a_good_write_with_nothing_waiting_starts_no_replay(self):
        p = self.provider()
        with patch.object(oracle_plugin._WriteBacklog, "claim") as claim:
            p._queue_background_insert(**_item())
            _settle(p)
        claim.assert_not_called()

    def test_initialize_wakes_the_writer_once_when_a_store_file_exists(self):
        keeper = self.provider(pool=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            keeper._queue_background_insert(**_item(memory_id="turn_a"))
        p = self.provider()
        calls = self._insert_recorder(p, {"on": False})
        p._wake_backlog_replay()
        _settle(p)
        self.assertEqual([c[0] for c in calls], ["turn_a"])
        self.assertEqual(calls[0][1], p._write_worker.ident)
        self.assertNotEqual(calls[0][1], threading.get_ident())

    def test_initialize_calls_the_wake_up_when_it_has_a_pool(self):
        p = oracle_plugin.OracleMemoryProvider()
        self._providers.append(p)
        secrets = {"OCI_DB_PASSWORD": "pw", "OCI_DB_DSN": "db_low", "OCI_DB_USER": "U"}
        with (
            patch.object(
                oracle_plugin, "get_secret", lambda k, d=None: secrets.get(k, d)
            ),
            patch.object(
                p,
                "_initialize_pool_locked",
                lambda *a: setattr(p, "_pool", MagicMock()),
            ),
            patch.object(p, "_wake_backlog_replay") as wake,
        ):
            p.initialize("sess-1", hermes_home=str(self.home))
        wake.assert_called_once_with()
        self.assertTrue(p._scope_bound)

    def test_initialize_without_a_pool_wakes_nothing(self):
        p = oracle_plugin.OracleMemoryProvider()
        with (
            patch.object(oracle_plugin, "get_secret", lambda k, d=None: d),
            patch.object(p, "_wake_backlog_replay") as wake,
            self.assertLogs(oracle_plugin.logger, level="ERROR"),
        ):
            p.initialize("sess-1", hermes_home=str(self.home))
        wake.assert_not_called()
        self.assertTrue(p._scope_bound)  # the scope was bound before the pool failed

    def test_without_a_store_file_initialize_starts_no_writer(self):
        p = self.provider()
        p._wake_backlog_replay()
        self.assertIsNone(p._write_worker)
        self.assertTrue(p._write_queue.empty())
        self.assertFalse(self.store_file().parent.exists())

    def test_a_sub_agents_provider_does_not_replay_at_start(self):
        keeper = self.provider(pool=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            keeper._queue_background_insert(**_item())
        p = self.provider()
        p._agent_context = "subagent"
        p._wake_backlog_replay()
        self.assertIsNone(p._write_worker)

    def test_a_new_row_of_the_live_session_goes_before_the_rows_still_waiting(self):
        keeper = self.provider(pool=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            for n in range(3):
                keeper._queue_background_insert(**_item(memory_id=f"kept_{n}"))
        p = self.provider()
        order = []

        def insert(**kw):
            order.append(kw["memory_id"])
            if kw["memory_id"] == "kept_0":
                # A turn of the live session arrives while the first kept row is written.
                p._queue_background_insert(**_item(memory_id="live_1"))

        p._insert = insert
        p._wake_backlog_replay()
        _settle(p)
        self.assertEqual(order, ["kept_0", "live_1", "kept_1", "kept_2"])

    def test_shutdown_ends_a_replay_between_two_rows(self):
        keeper = self.provider(pool=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            for n in range(3):
                keeper._queue_background_insert(**_item(memory_id=f"kept_{n}"))
        p = self.provider()
        order = []

        def insert(**kw):
            order.append(kw["memory_id"])
            p._write_stop.set()

        p._insert = insert
        p._wake_backlog_replay()
        p._write_worker.join(10)
        self.assertFalse(p._write_worker.is_alive())
        self.assertEqual(order, ["kept_0"])
        self.assertEqual(
            [(r["memory_id"], r["claim_owner"]) for r in _rows(self.home)],
            [("kept_1", None), ("kept_2", None)],
        )


class TestSuccessPath(_Home):
    """A healthy write does no file work on the caller's thread, and a
    provider that never lost a row opens no store."""

    def test_no_store_is_opened_and_nothing_is_created_when_nothing_ever_failed(self):
        p = self.provider()
        store_threads = []

        def spy(name):
            real = getattr(oracle_plugin._WriteBacklog, name)

            def wrapper(self, *a, **kw):
                store_threads.append((name, threading.get_ident()))
                return real(self, *a, **kw)

            return patch.object(oracle_plugin._WriteBacklog, name, wrapper)

        with (
            spy("_open"),
            spy("exists"),
            spy("keep"),
            spy("claim"),
            spy("stats"),
            patch.object(
                oracle_plugin.sqlite3,
                "connect",
                side_effect=AssertionError("store opened"),
            ),
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p._wake_backlog_replay()  # what initialize() does once it has a pool
            p.sync_turn("please remember that the deploy window is Tuesday", "noted")
            p.on_session_end(
                [
                    {
                        "role": "user",
                        "content": "a message long enough to be kept as session notes",
                    }
                ]
            )
            p._on_skill_lifecycle_impl(
                action="used", skill_name="pdf", session_id="sess-1"
            )
            _settle(p)
        self.assertEqual(p._insert.call_count, 3)
        # One look for the file at start-up; no other call into the store, on any thread.
        self.assertEqual(store_threads, [("exists", threading.get_ident())])
        self.assertEqual(sorted(f.name for f in self.home.iterdir()), [])
        self.assertFalse(p._replay_due)

    def test_health_creates_nothing(self):
        p = self.provider()
        self.assertEqual(
            p.health()["write_backlog"],
            {
                "store": "none",
                "waiting": 0,
                "parked": 0,
                "bytes": 0,
                "kept": 0,
                "written_again": 0,
                "already_stored": 0,
                "evicted": 0,
                "not_kept": 0,
            },
        )
        self.assertEqual(sorted(f.name for f in self.home.iterdir()), [])

    def test_the_callers_thread_does_no_store_work_while_the_writer_keeps_and_replays(
        self,
    ):
        p = self.provider()
        fail = {"on": True}
        store_threads = set()
        real_open = oracle_plugin._WriteBacklog._open

        def spy_open(self, create):
            store_threads.add(threading.get_ident())
            return real_open(self, create)

        def insert(**kw):
            if fail["on"]:
                raise RuntimeError("DPY-4005: timed out")

        p._insert = insert
        with (
            patch.object(oracle_plugin._WriteBacklog, "_open", spy_open),
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.001),
            self.assertLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p.sync_turn("please remember that the deploy window is Tuesday", "noted")
            _settle(p)
            fail["on"] = False
            p.sync_turn("please remember that the deploy window is Wednesday", "noted")
            _settle(p)
        self.assertEqual(store_threads, {p._write_worker.ident})
        self.assertEqual(_rows(self.home), [])


class TestReporting(_Home):
    def test_health_counts(self):
        p = self.provider()
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            _fail_ladder(p, _item(memory_id="turn_a", content="abc"))
            _fail_ladder(p, _item(memory_id="turn_b", content="defg"))
        health = p.health()
        self.assertEqual(health["write_failures"], 2)
        backlog = health["write_backlog"]
        self.assertEqual(
            (backlog["store"], backlog["waiting"], backlog["parked"]), ("ok", 2, 0)
        )
        self.assertGreater(backlog["bytes"], 7)
        self.assertEqual(
            (
                backlog["kept"],
                backlog["written_again"],
                backlog["already_stored"],
                backlog["evicted"],
                backlog["not_kept"],
            ),
            (2, 0, 0, 0, 0),
        )
        # Counts only: the scope names a user, the rows hold text.
        self.assertEqual(
            set(backlog),
            {
                "store",
                "waiting",
                "parked",
                "bytes",
                "kept",
                "written_again",
                "already_stored",
                "evicted",
                "not_kept",
            },
        )

    def test_the_note_says_how_many_rows_are_kept(self):
        p = self.provider()
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            _fail_ladder(p, _item(memory_id="turn_a"))
            with patch.object(
                oracle_plugin._WriteBacklog,
                "keep",
                side_effect=oracle_plugin._BacklogUnavailable("store locked"),
            ):
                _fail_ladder(p, _item(memory_id="turn_b"))
        self.assertEqual(
            p._write_loss_note(),
            "Rows this session's memory provider writes in the background could not be stored. "
            "Counters since it started (not this call): write_drops background=0 lifecycle=0; write_failures=2. "
            "Kept in a local store to be written again: 1.",
        )
        reply = json.loads(p._with_write_loss(json.dumps({"ok": True})))
        self.assertEqual(reply["write_loss"], p._write_loss_note())

    def test_the_note_says_zero_when_nothing_was_kept(self):
        p = oracle_plugin.OracleMemoryProvider()
        p._record_drop("lifecycle")
        self.assertTrue(
            p._write_loss_note().endswith(
                "write_failures=0. Kept in a local store to be written again: 0."
            )
        )

    def test_the_summary_says_how_many_rows_are_kept(self):
        p = self.provider()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            _fail_ladder(p, _item(memory_id="turn_a"))
            p._record_drop("lifecycle")
            p._log_loss_summary("session end")
        self.assertEqual(
            _messages(cm)[-1],
            "oracle write loss at session end: 2 write(s) dropped or failed since this provider started "
            "(write_drops: background=0 lifecycle=1; write_failures=1); session=sess-1 kept_for_retry=1",
        )

    def test_a_session_note_that_was_not_built_says_it_was_not_kept(self):
        p = self.provider()
        with (
            patch.object(
                p, "_queue_background_insert", side_effect=RuntimeError("boom")
            ),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_session_end(
                [
                    {
                        "role": "user",
                        "content": "a message long enough to be kept as session notes",
                    }
                ]
            )
        self.assertEqual(
            _messages(cm)[0],
            "oracle background insert dropped: session note not built (boom); kind=session_end memory_id=- "
            "session=sess-1 kept=no (not built)",
        )
        self.assertEqual(p.health()["write_backlog"]["not_kept"], 0)  # no row existed

    def test_a_replay_is_logged_at_info_with_counts_only(self):
        keeper = self.provider(pool=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            keeper._queue_background_insert(**_item(memory_id="turn_a"))
        p = self.provider()
        p._backlog_pending = True
        with self.assertLogs(oracle_plugin.logger, level="INFO") as cm:
            p._replay_backlog()
        self.assertEqual(
            _messages(cm),
            [
                "oracle write backlog: 1 kept row(s) written again, 0 found already stored, 0 failed"
            ],
        )
        self.assertEqual(cm.records[0].levelname, "INFO")


if __name__ == "__main__":
    unittest.main()
