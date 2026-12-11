"""#64: the write failures that were still silent, and a loss summary.

Follow-up to #40/#42. Three paths failed with no WARNING and no count:

1. a turn row or a session-end note on a provider without a pool (start-up
   failed, or already shut down);
2. the built-in memory mirror (one attempt on the caller's thread, logged at
   DEBUG; a silent return without a pool). It is queued for the background
   writer now and reported after that writer's retries;
3. a skill event whose skill roots cannot be resolved, and a skill-usage row
   that fails to build.

Each is now a WARNING with its identifiers -- never the row content -- and a
count in health(). When a session ends or a provider shuts down with a
non-zero count, one WARNING states the counts by kind; it is not repeated for
the same counts and never logged at zero. Fully mocked; no database."""

import os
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
import __init__ as oracle_plugin

USER = "please remember that the deploy window is Tuesday"
MESSAGES = [
    {"role": "user", "content": "a message long enough to be kept as session notes"}
]
SUMMARY = "oracle write loss"
ZERO = {"background": 0, "lifecycle": 0}


def _tuning(*capture):
    return dict(
        oracle_plugin._read_tuning(use_module_values=True), capture=frozenset(capture)
    )


def _failed_start(*capture):
    """A provider whose start-up failed: initialize() left no pool and
    _initialized False (see the except branch of _initialize_pool_locked)."""
    p = oracle_plugin.OracleMemoryProvider()
    p._session_id = "sess-1"
    p._tuning = _tuning(*(capture or ("turn", "session")))
    return p


def _pooled(*capture):
    """A provider with a mocked pool, as a successful initialize() leaves one."""
    p = oracle_plugin.OracleMemoryProvider()
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = 1
    cur.fetchall.return_value = []
    cur.fetchone.return_value = None
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    p._initialized = True
    p._session_id = "sess-1"
    p._tuning = _tuning(*(capture or ("turn", "session")))
    return p


def _drain(p):
    """Let the background writer finish its queue, then stop it."""
    p._write_stop.set()
    worker = p._write_worker
    if worker is not None:
        worker.join(10)


def _settle(p):
    """Wait until the background writer has finished its queue, then stop
    it. Unlike _drain alone, the stop is not set while a retry ladder runs."""
    deadline = time.monotonic() + 10
    while p._write_queue.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.005)
    assert (
        not p._write_queue.unfinished_tasks
    ), "the background writer did not finish its queue"
    _drain(p)


def _messages(cm):
    return [r.getMessage() for r in cm.records]


def _summaries(cm):
    return [m for m in _messages(cm) if m.startswith(SUMMARY)]


class TestCaptureWithoutPool(unittest.TestCase):
    """Path 1: sync_turn and on_session_end returned before
    _queue_background_insert, so its reporting was never reached."""

    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def test_turn_on_a_provider_whose_start_up_failed_is_reported_and_counted(self):
        p = _failed_start()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.sync_turn(USER, "noted", session_id="s1")
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1)
        self.assertIn("oracle background insert dropped", msgs[0])
        self.assertIn("provider not initialized", msgs[0])
        self.assertIn("kind=turn", msgs[0])
        self.assertIn("memory_id=turn_", msgs[0])
        self.assertIn("session=s1", msgs[0])
        self.assertNotIn("deploy window", msgs[0])  # never the row content
        self.assertEqual(p.health()["write_drops"], {"background": 1, "lifecycle": 0})

    def test_every_dropped_turn_warns_and_is_counted(self):
        # The #40/#42 convention for the same row kind on a dead provider
        # (TestBackgroundWriterVisibility): every time, never once-then-quiet.
        p = _failed_start()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            for _ in range(3):
                p.sync_turn(USER, "noted", session_id="s1")
        self.assertEqual(len(cm.records), 3)
        self.assertEqual(p.health()["write_drops"]["background"], 3)

    def test_turn_on_a_shut_down_provider_without_a_peer_is_reported(self):
        # The issue's own snippet: initialized once, no pool now.
        p = _failed_start()
        p._initialized = True
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.sync_turn(USER, "noted", session_id="s1")
        self.assertIn("provider shut down", _messages(cm)[0])
        self.assertIn("kind=turn", _messages(cm)[0])
        self.assertEqual(p.health()["write_drops"]["background"], 1)

    def test_turn_on_a_shut_down_provider_goes_to_a_live_peer_of_its_scope(self):
        # What _queue_background_insert already did for a row that reached it:
        # a live provider of the same scope writes the row; nothing is lost.
        dead = _failed_start()
        dead._initialized = True
        dead._write_stop.set()
        live = _pooled()
        oracle_plugin._register_live_provider(live)
        with (
            patch.object(live, "_insert") as ins,
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            dead.sync_turn(USER, "noted", session_id="s1")
            _drain(live)
        ins.assert_called_once()
        self.assertEqual(ins.call_args.kwargs["metadata"], {"kind": "turn"})
        self.assertEqual(dead.health()["write_drops"], ZERO)
        self.assertEqual(live.health()["write_drops"], ZERO)

    def test_session_end_note_without_a_pool_is_reported_and_counted(self):
        p = _failed_start()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_session_end(MESSAGES)
        drops = [m for m in _messages(cm) if "oracle background insert dropped" in m]
        self.assertEqual(len(drops), 1)
        self.assertIn("kind=session_end", drops[0])
        self.assertIn("memory_id=sess_", drops[0])
        self.assertIn("session=sess-1", drops[0])
        self.assertNotIn("long enough", "\n".join(_messages(cm)))
        self.assertEqual(p.health()["write_drops"], {"background": 1, "lifecycle": 0})

    def test_session_end_note_that_cannot_be_queued_is_reported_and_counted(self):
        # The same hook swallowed its own errors at DEBUG: a note that is not
        # built or not queued is lost like any other row.
        p = _pooled()
        with (
            patch.object(
                p,
                "_queue_background_insert",
                side_effect=RuntimeError("can't start new thread\nmore"),
            ),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_session_end(MESSAGES)
        drops = [m for m in _messages(cm) if "oracle background insert dropped" in m]
        self.assertEqual(len(drops), 1)
        self.assertIn("session note not built", drops[0])
        self.assertIn("can't start new thread", drops[0])
        self.assertIn("kind=session_end", drops[0])
        self.assertIn("session=sess-1", drops[0])
        self.assertNotIn("long enough", "\n".join(_messages(cm)))
        self.assertEqual(p.health()["write_drops"], {"background": 1, "lifecycle": 0})
        self.assertEqual(len(_summaries(cm)), 1)  # and the session's summary states it

    def test_a_row_that_would_not_be_written_is_not_a_loss(self):
        # Capture off, a trivial prompt, a user-scoped session, a subagent, no
        # messages, too short a sample: with a pool none of these writes a row.
        off = _failed_start()
        off._tuning = _tuning()
        scoped = _failed_start()
        scoped._scope_id = "user-scope"
        sub = _failed_start()
        sub._agent_context = "subagent"
        plain = _failed_start()
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            off.sync_turn(USER, "noted")
            off.on_session_end(MESSAGES)
            scoped.sync_turn(USER, "noted")
            scoped.on_session_end(MESSAGES)
            sub.sync_turn(USER, "noted")
            with patch.object(oracle_plugin, "is_trivial_prompt", return_value=True):
                plain.sync_turn("ok", "noted")
            plain.sync_turn(None, "noted")  # type: ignore[arg-type]
            plain.on_session_end([])
            plain.on_session_end([{"role": "user", "content": "short"}])
        for p in (off, scoped, sub, plain):
            self.assertEqual(p.health()["write_drops"], ZERO)

    def test_healthy_provider_queues_both_rows_without_a_word(self):
        p = _pooled()
        with (
            patch.object(p, "_insert") as ins,
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p.sync_turn(USER, "noted", session_id="s1")
            p.on_session_end(MESSAGES)
            _drain(p)
        self.assertEqual(
            [c.kwargs["metadata"]["kind"] for c in ins.call_args_list],
            ["turn", "session_end"],
        )
        h = p.health()
        self.assertEqual(h["write_drops"], ZERO)
        self.assertEqual(h["write_failures"], 0)


class TestMemoryMirrorLoss(unittest.TestCase):
    """Path 2: the built-in memory mirror. It runs on the background writer
    with that writer's retry ladder; a write that still fails is a WARNING
    with the row kind and is counted."""

    def test_failed_insert_is_a_warning_with_the_row_kind_and_is_counted(self):
        p = _pooled()
        threads = []

        def fail(**kw):
            threads.append(threading.get_ident())
            raise RuntimeError(
                "DPY-4005: timed out waiting for the connection pool\nHelp: see the manual"
            )

        with (
            patch.object(p, "_insert", side_effect=fail),
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.01),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_memory_write("add", "memory", "user prefers metric units")
            _settle(p)
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1)
        self.assertIn("oracle memory mirror failed", msgs[0])
        self.assertIn("DPY-4005", msgs[0])
        self.assertIn("kind=builtin", msgs[0])
        self.assertIn("action=add", msgs[0])
        self.assertIn("step=insert", msgs[0])
        self.assertIn("target=memory", msgs[0])
        self.assertIn("session=sess-1", msgs[0])
        self.assertNotIn("Help:", msgs[0])  # the error's first line only
        self.assertNotIn("metric units", msgs[0])  # never the row content
        # Every attempt of the ladder, none of them on the caller's thread.
        self.assertEqual(len(threads), oracle_plugin._BG_INSERT_ATTEMPTS)
        self.assertEqual(len(set(threads)), 1)
        self.assertNotIn(threading.get_ident(), threads)
        h = p.health()
        self.assertEqual(h["write_failures"], 1)
        self.assertEqual(h["write_drops"], ZERO)

    def test_failed_delete_of_the_previous_mirror_is_reported_and_counted(self):
        p = _pooled()
        with (
            patch.object(p, "_insert") as ins,
            patch.object(
                p,
                "_delete_memory_mirror",
                side_effect=RuntimeError("ORA-03113: end-of-file"),
            ) as dele,
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.01),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_memory_write(
                "replace",
                "user",
                "likes green tea",
                {"previous_content": "likes black tea"},
            )
            _settle(p)
        # Each attempt sends the new entry and the DELETE in one transaction
        # (#87); none is committed, so the previous mirror is the only row.
        self.assertEqual(ins.call_count, oracle_plugin._BG_INSERT_ATTEMPTS)
        self.assertEqual(dele.call_count, oracle_plugin._BG_INSERT_ATTEMPTS)
        p._pool.acquire.return_value.commit.assert_not_called()
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1)
        self.assertIn("oracle memory mirror failed", msgs[0])
        self.assertIn("ORA-03113", msgs[0])
        self.assertIn("action=replace", msgs[0])
        self.assertIn("step=delete", msgs[0])
        self.assertIn("target=user", msgs[0])
        self.assertNotIn("tea", msgs[0])
        self.assertEqual(p.health()["write_failures"], 1)

    def test_every_failed_mirror_write_warns_and_is_counted(self):
        p = _pooled()
        with (
            patch.object(p, "_insert", side_effect=RuntimeError("DPY-4005: timed out")),
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.01),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_memory_write("add", "memory", "first entry")
            p.on_memory_write("add", "memory", "second entry")
            _settle(p)
        self.assertEqual(len(cm.records), 2)
        self.assertEqual(p.health()["write_failures"], 2)

    def test_without_a_pool_the_mirror_is_reported_and_counted_as_a_drop(self):
        p = _failed_start()
        with (
            patch.object(p, "_insert") as ins,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_memory_write("add", "user", "user prefers metric units")
            p.on_memory_write(
                "replace", "memory", "new entry", {"previous_content": "old entry"}
            )
            p.on_memory_write(
                "remove", "memory", "", {"previous_content": "gone entry"}
            )
        ins.assert_not_called()
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 3)
        self.assertTrue(all("oracle memory mirror dropped" in m for m in msgs))
        self.assertTrue(all("provider not initialized" in m for m in msgs))
        self.assertTrue(all("kind=builtin" in m for m in msgs))
        self.assertIn("action=add", msgs[0])
        self.assertIn("target=user", msgs[0])
        self.assertIn("action=replace", msgs[1])
        self.assertIn("action=remove", msgs[2])
        for text in ("metric units", "new entry", "old entry", "gone entry"):
            self.assertNotIn(text, "\n".join(msgs))
        h = p.health()
        self.assertEqual(h["write_drops"], {"background": 3, "lifecycle": 0})
        self.assertEqual(h["write_failures"], 0)

    def test_without_a_pool_a_shut_down_provider_names_its_state(self):
        p = _failed_start()
        p._initialized = True
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_memory_write("add", "memory", "user prefers metric units")
        self.assertIn("provider shut down", _messages(cm)[0])
        self.assertEqual(p.health()["write_drops"]["background"], 1)

    def test_without_a_pool_a_call_that_writes_nothing_is_not_a_loss(self):
        # With a pool none of these reaches the database either.
        p = _failed_start()
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p.on_memory_write("read", "memory", "an entry")  # not a mirrored action
            p.on_memory_write("add", "memory", "")  # nothing to store
            p.on_memory_write(
                "remove", "memory", "", {"old_text": "gone"}
            )  # no previous entry named
            p.on_memory_write("replace", "memory", "", {})
        self.assertEqual(p.health()["write_drops"], ZERO)

    def test_healthy_mirror_logs_and_counts_nothing(self):
        p = _pooled()
        with (
            patch.object(p, "_insert") as ins,
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p.on_memory_write("add", "user", "likes tea")
            p.on_memory_write(
                "replace", "memory", "new entry", {"previous_content": "old entry"}
            )
            p.on_memory_write("remove", "user", "", {"previous_content": "gone"})
            p.on_memory_write(
                "remove", "memory", "", {"old_text": "gone"}
            )  # old mirror kept, by design
            _settle(p)
        self.assertEqual(ins.call_count, 2)
        h = p.health()
        self.assertEqual(h["write_failures"], 0)
        self.assertEqual(h["write_drops"], ZERO)


class _BadTimestamp:
    def __str__(self):
        raise ValueError("timestamp cannot be read\nsecond line")


class TestSkillEventLoss(unittest.TestCase):
    """Path 3: a skill event that never reaches a writer."""

    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def _unresolvable(self):
        sync = MagicMock()
        sync.resolve_skill_roots.side_effect = RuntimeError(
            "no skill home\nsecond line"
        )
        return patch.object(oracle_plugin, "_sync_skills_module", return_value=sync)

    def test_unresolved_skill_roots_is_a_warning_naming_skill_and_action(self):
        p = _pooled()
        with (
            self._unresolvable(),
            patch.object(p, "_schedule_skill_lifecycle") as sched,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p._on_skill_lifecycle_impl("edited", "demo-skill")
            p._on_skill_lifecycle_impl(action="archived", skill_name="demo-skill")
        sched.assert_not_called()
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 2)  # every event, never once-then-quiet
        self.assertIn(
            "on_skill_lifecycle: dropping edited event for skill 'demo-skill'", msgs[0]
        )
        self.assertIn(
            "on_skill_lifecycle: dropping archived event for skill 'demo-skill'",
            msgs[1],
        )
        for m in msgs:
            self.assertIn("cannot resolve skill roots", m)
            self.assertIn("no skill home", m)
            self.assertNotIn("second line", m)
        self.assertEqual(p.health()["write_drops"], {"background": 0, "lifecycle": 2})

    def test_unresolved_skill_roots_through_the_hook_is_counted_on_the_writing_provider(
        self,
    ):
        p = _pooled()
        oracle_plugin._register_live_provider(p)
        with (
            self._unresolvable(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_skill_lifecycle("created", "demo-skill")
        self.assertIn("'demo-skill'", _messages(cm)[0])
        self.assertIn("created", _messages(cm)[0])
        self.assertEqual(p.health()["write_drops"]["lifecycle"], 1)

    def test_usage_row_that_fails_to_build_is_a_warning_naming_skill_and_action(self):
        p = _pooled("skill_usage")
        with (
            patch.object(p, "_queue_background_insert") as queued,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p._on_skill_lifecycle_impl(
                action="loaded", skill_name="probe", session_id="s1", ts=_BadTimestamp()
            )
        queued.assert_not_called()
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1)
        self.assertIn(
            "on_skill_lifecycle: dropping loaded event for skill 'probe'", msgs[0]
        )
        self.assertIn("usage row not built", msgs[0])
        self.assertIn("timestamp cannot be read", msgs[0])
        self.assertNotIn("second line", msgs[0])
        self.assertEqual(p.health()["write_drops"], {"background": 0, "lifecycle": 1})

    def test_healthy_events_log_and_count_nothing(self):
        p = _pooled("skill_usage")
        with (
            tempfile.TemporaryDirectory() as td,
            patch("pathlib.Path.home", return_value=Path(td)),
            patch.dict(sys.modules, {"hermes_constants": None}),
            patch.object(p, "_schedule_skill_lifecycle") as sched,
            patch.object(p, "_insert") as ins,
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p._on_skill_lifecycle_impl("edited", "demo-skill")
            p._on_skill_lifecycle_impl(
                action="loaded", skill_name="probe", session_id="s1"
            )
            _drain(p)
        sched.assert_called_once()
        self.assertEqual(sched.call_args[0][:2], ("demo-skill", "ingest"))
        ins.assert_called_once()
        self.assertEqual(ins.call_args.kwargs["metadata"]["kind"], "skill_usage")
        self.assertEqual(p.health()["write_drops"], ZERO)


class TestLossSummary(unittest.TestCase):
    """Nothing read the counts: a session could lose rows and end without a
    word. One WARNING with the counts by kind at session end and at shutdown."""

    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    @staticmethod
    def _lossy():
        """A pooled provider that lost two background rows, one lifecycle
        event and one row after its retries."""
        p = _pooled()
        p._record_drop("background")
        p._record_drop("background")
        p._record_drop("lifecycle")
        with p._counter_lock:
            p._write_failures += 1
        return p

    def test_session_end_states_the_counts_by_kind_once(self):
        p = self._lossy()
        with (
            patch.object(p, "_queue_background_insert"),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_session_end(MESSAGES)
        self.assertEqual(len(_messages(cm)), 1)
        msg = _summaries(cm)[0]
        self.assertIn("session end", msg)
        self.assertIn("4 write(s) dropped or failed", msg)
        self.assertIn("write_drops: background=2 lifecycle=1", msg)
        self.assertIn("write_failures=1", msg)
        self.assertIn("session=sess-1", msg)
        self.assertNotIn("long enough", msg)  # no session text

    def test_summary_is_logged_when_no_session_note_is_written(self):
        # An ended session with nothing to note still reports what it lost.
        p = self._lossy()
        p._tuning = _tuning()  # capture off
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_session_end([])
        self.assertEqual(len(_summaries(cm)), 1)

    def test_nothing_is_logged_when_every_count_is_zero(self):
        p = _pooled()
        p._write_worker = p._embed_worker = p._prefetch_thread = None
        with (
            patch.object(p, "_queue_background_insert"),
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p.on_session_end(MESSAGES)
            p.shutdown()
        fresh = oracle_plugin.OracleMemoryProvider()
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            fresh.on_session_end([])
            fresh.shutdown()

    def test_not_logged_twice_for_the_same_counts_when_both_hooks_run(self):
        p = self._lossy()
        with (
            patch.object(p, "_queue_background_insert"),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_session_end(MESSAGES)
            p.on_session_end(MESSAGES)
            p.shutdown()
        self.assertEqual(len(_summaries(cm)), 1)
        self.assertIn("session end", _summaries(cm)[0])

    def test_logged_again_when_a_count_moved_since_the_last_summary(self):
        p = self._lossy()
        with (
            patch.object(p, "_queue_background_insert"),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_session_end(MESSAGES)
            p._record_drop("lifecycle")
            p.shutdown()
        got = _summaries(cm)
        self.assertEqual(len(got), 2)
        self.assertIn("shutdown", got[1])
        self.assertIn("5 write(s) dropped or failed", got[1])
        self.assertIn("write_drops: background=2 lifecycle=2", got[1])

    def test_shutdown_alone_states_the_counts(self):
        p = self._lossy()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.shutdown()
        self.assertEqual(len(_summaries(cm)), 1)
        self.assertIn("shutdown", _summaries(cm)[0])
        self.assertIn("write_drops: background=2 lifecycle=1", _summaries(cm)[0])

    def test_shutdown_counts_the_rows_its_own_drain_failed(self):
        # The summary follows the drain: a row that fails while the writer is
        # being stopped is in the counts it states.
        p = _pooled()
        with (
            patch.object(p, "_insert", side_effect=RuntimeError("DPY-4005: timed out")),
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.01),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.sync_turn(USER, "noted", session_id="s1")
            p.shutdown()
        got = _summaries(cm)
        self.assertEqual(len(got), 1)
        self.assertIn("1 write(s) dropped or failed", got[0])
        self.assertIn("write_failures=1", got[0])
        self.assertEqual(
            _messages(cm).index(got[0]), len(_messages(cm)) - 1
        )  # after the row's own line

    def test_start_up_failure_end_to_end(self):
        # A session on a provider whose start-up failed: two turns, the
        # session note, then the end of the session and the shutdown.
        p = _failed_start()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.sync_turn(USER, "noted")
            p.sync_turn(USER + " again", "noted")
            p.on_session_end(MESSAGES)
            p.shutdown()
        msgs = _messages(cm)
        self.assertEqual(
            len([m for m in msgs if "oracle background insert dropped" in m]), 3
        )
        self.assertEqual(len(_summaries(cm)), 1)
        self.assertIn("3 write(s) dropped or failed", _summaries(cm)[0])
        self.assertIn("write_drops: background=3 lifecycle=0", _summaries(cm)[0])
        self.assertIn("write_failures=0", _summaries(cm)[0])
        self.assertNotIn("deploy window", "\n".join(msgs))
        self.assertNotIn("long enough", "\n".join(msgs))

    def test_deferred_end_of_a_busy_shutdown_reports_what_came_after(self):
        # shutdown() returned with a writer still busy; the row that writer
        # then lost is reported when the deferred teardown ends.
        p = self._lossy()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p._log_loss_summary("shutdown")
            p._record_drop("lifecycle")
            p._finish_shutdown_when_idle([], None)
            p._finish_shutdown_when_idle([], None)
        got = _summaries(cm)
        self.assertEqual(len(got), 2)
        self.assertIn("write_drops: background=2 lifecycle=2", got[1])

    def test_health_keys_are_unchanged(self):
        h = self._lossy().health()
        self.assertEqual(h["write_drops"], {"background": 2, "lifecycle": 1})
        self.assertEqual(h["write_failures"], 1)


class TestWriterThatCannotStart(unittest.TestCase):
    """#85 point 2: the row is put on the queue before the writer thread is
    started. When the start fails the row is still queued, and the next call
    that starts the writer stores it. That is not a loss: one WARNING says
    what happened, nothing is counted, and nothing is raised into the hook.
    It was counted as a drop for the session note ("session note not built")
    and for a skill-use row ("usage row not built"), and raised out of
    sync_turn."""

    NOT_STARTED = (
        r"^oracle background insert: writer not started \(can't start new thread\); the row stays queued; "
        r"kind=%s memory_id=%s_[0-9a-f]{16} session=%s$"
    )

    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def _no_thread(self):
        return patch.object(
            oracle_plugin,
            "_spawn_thread",
            side_effect=RuntimeError("can't start new thread\nmore"),
        )

    def _assert_one_line_and_no_count(self, p, cm, kind, prefix, session):
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1, msgs)
        self.assertRegex(msgs[0], self.NOT_STARTED % (kind, prefix, session))
        self.assertNotIn("more", msgs[0])  # the first line of the error only
        health = p.health()
        self.assertEqual((health["write_drops"], health["write_failures"]), (ZERO, 0))
        self.assertEqual(p._write_queue.qsize(), 1)  # the row waits

    def test_turn_stays_queued_and_is_not_counted(self):
        p = _pooled()
        with (
            self._no_thread(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            try:
                p.sync_turn(USER, "noted", session_id="s1")
            except RuntimeError as e:
                self.fail(
                    f"sync_turn raised into its caller with the row queued: {e!r}"
                )
        self._assert_one_line_and_no_count(p, cm, "turn", "turn", "s1")
        self.assertNotIn("deploy window", _messages(cm)[0])  # never the row content
        # A later turn starts the writer: both rows are stored, the count stays at zero.
        with (
            patch.object(p, "_insert") as ins,
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p.sync_turn(USER, "noted again", session_id="s1")
            _settle(p)
        self.assertEqual(
            [c.kwargs["metadata"]["kind"] for c in ins.call_args_list], ["turn", "turn"]
        )
        self.assertEqual(p.health()["write_drops"], ZERO)

    def test_session_note_stays_queued_and_is_not_counted(self):
        p = _pooled()
        with (
            self._no_thread(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_session_end(MESSAGES)
        self._assert_one_line_and_no_count(p, cm, "session_end", "sess", "sess-1")
        self.assertNotIn("not built", _messages(cm)[0])
        self.assertEqual(_summaries(cm), [])  # no loss, so no summary
        with (
            patch.object(p, "_insert") as ins,
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p.sync_turn(USER, "noted", session_id="s1")
            _settle(p)
            p._log_loss_summary("shutdown")
        self.assertEqual(
            [c.kwargs["metadata"]["kind"] for c in ins.call_args_list],
            ["session_end", "turn"],
        )
        self.assertEqual(p.health()["write_drops"], ZERO)

    def test_skill_use_row_stays_queued_and_is_not_counted(self):
        p = _pooled("turn", "skill_usage")
        with (
            self._no_thread(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p._on_skill_lifecycle_impl(
                action="used", skill_name="probe", session_id="s1"
            )
        self._assert_one_line_and_no_count(p, cm, "skill_usage", "skill", "s1")
        self.assertNotIn("on_skill_lifecycle: dropping", _messages(cm)[0])
        with (
            patch.object(p, "_insert") as ins,
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p.sync_turn(USER, "noted", session_id="s1")
            _settle(p)
        self.assertEqual(
            [c.kwargs["metadata"]["kind"] for c in ins.call_args_list],
            ["skill_usage", "turn"],
        )
        self.assertEqual(p.health()["write_drops"], ZERO)

    def test_the_line_names_the_row_by_what_it_has(self):
        # The kind is the row's kind, else its role, else "?"; a row without
        # a session id says "-". As on the line of a dropped row.
        p = _pooled()
        rows = (
            ({"kind": "turn"}, "fact", "s1", "kind=turn memory_id=m_1 session=s1"),
            ({}, "fact", "s1", "kind=fact memory_id=m_1 session=s1"),
            ({}, "", "", "kind=? memory_id=m_1 session=-"),
            (None, "", "s1", "kind=? memory_id=m_1 session=s1"),
        )
        for metadata, role, session_id, tail in rows:
            with (
                self.subTest(tail),
                self._no_thread(),
                self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
            ):
                p._queue_background_insert(
                    memory_id="m_1",
                    session_id=session_id,
                    role=role,
                    content="x",
                    target="memory",
                    metadata=metadata,  # type: ignore[arg-type]
                    embed=False,
                )
            self.assertEqual(
                _messages(cm),
                [
                    "oracle background insert: writer not started (can't start new thread); the row stays queued; "
                    + tail
                ],
            )
        self.assertEqual(p.health()["write_drops"], ZERO)

    def test_a_note_that_cannot_be_built_is_still_a_counted_loss(self):
        # The other half of the old "except": nothing was queued, so the
        # note is lost and the report says so.
        p = _pooled()
        with (
            patch.object(
                oracle_plugin,
                "_is_internal_gateway_turn",
                side_effect=RuntimeError("boom"),
            ),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_session_end(MESSAGES)
        drops = [
            m
            for m in _messages(cm)
            if m.startswith("oracle background insert dropped: session note not built")
        ]
        self.assertEqual(len(drops), 1, _messages(cm))
        self.assertTrue(p._write_queue.empty())
        self.assertEqual(p.health()["write_drops"], {"background": 1, "lifecycle": 0})
        self.assertEqual(len(_summaries(cm)), 1)

    def test_the_readme_names_the_line_and_says_it_is_not_counted(self):
        with open(os.path.join(root_dir, "README.md"), encoding="utf-8") as fh:
            section = fh.read().split("### Write failures\n", 1)[1].split("\n#", 1)[0]
        lines = [
            line
            for line in section.splitlines()
            if "`oracle background insert: writer not started`" in line
        ]
        self.assertEqual(len(lines), 1, lines)
        self.assertIn("not counted", lines[0])


if __name__ == "__main__":
    unittest.main()
