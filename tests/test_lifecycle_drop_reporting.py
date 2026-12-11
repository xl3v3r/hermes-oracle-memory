"""#67: the lifecycle drop-reporting branches that no test noticed.

#40/#42 made every skill-lifecycle event that cannot be delivered a WARNING
naming the skill and the operation, counted in health(), and route an event
once more through the live providers before it is given up. Each branch below
could be removed and the whole suite still passed:

1. the ingest writer finds the pool closed;
2. the archive writer finds the pool closed;
3. a coalesced event whose provider stopped is handed to a live peer;
4. a writer that cannot start, with no live peer, is reported;
5. an event is rerouted once: two providers that both cannot start a writer
   do not hand it back and forth;
6. an event that arrives while a writer start is being refused replaces the
   one being rerouted;
7. a skill the writer refuses to store (an invalid frontmatter name, a stored
   copy whose file is live elsewhere) is named in a WARNING.

#91: the WARNING of row 4 names the reason that applies. A writer is not
started for one of two reasons -- the provider has begun to shut down, or the
interpreter refused a new thread -- and the line said "provider shutting down"
for both.

Every event goes in through the public hook. Fully mocked; no database.
"""

import os
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
import __init__ as oracle_plugin

HOST = "host-a"
ZERO = {"background": 0, "lifecycle": 0}
ONE_EVENT = {"background": 0, "lifecycle": 1}


def _live_provider(sid=""):
    """A registered provider with a mocked pool, as initialize() leaves one.
    Returns the provider, its connection and its cursor."""
    p = oracle_plugin.OracleMemoryProvider()
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = 1
    cur.fetchall.return_value = []
    cur.fetchone.return_value = None  # no stored copy
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    p._initialized = True
    p._session_id = sid
    oracle_plugin._register_live_provider(p)
    return p, conn, cur


def _write_skill(base: Path, dirname: str, name: str) -> Path:
    d = base / dirname
    d.mkdir(parents=True)
    f = d / "SKILL.md"
    f.write_text(f"---\nname: {name}\ndescription: d\n---\n\nBody\n", encoding="utf-8")
    return f


@contextmanager
def _profile_home(*skills):
    """A Hermes home in a temp dir holding *skills*; yields its skills dir.
    The host id is fixed, so the rows of every test belong to one host."""
    with tempfile.TemporaryDirectory() as td:
        home = Path(td).resolve()
        skills_dir = home / ".hermes" / "skills"
        skills_dir.mkdir(parents=True)
        for name in skills:
            _write_skill(skills_dir, name, name)
        with (
            patch("pathlib.Path.home", return_value=home),
            patch.dict(sys.modules, {"hermes_constants": None}),
            patch.dict(os.environ, {"HERMES_HOST_ID": HOST}),
        ):
            yield skills_dir


def _messages(cm):
    return [r.getMessage() for r in cm.records]


def _join_writers(case, provider):
    """Wait for the lifecycle writers *provider* started; returns how many."""
    threads = list(provider._sync_threads)
    for t in threads:
        t.join(10)
        case.assertFalse(t.is_alive())
    return len(threads)


def _stops_before_its_writer_starts(p):
    """*p* is chosen while live and begins to shut down before its writer
    starts: the start is refused, as it is once shutdown() has begun."""
    start = p._start_sync_thread

    def refused(thread):
        p._write_stop.set()
        return start(thread)

    return patch.object(p, "_start_sync_thread", side_effect=refused)


def _no_new_threads():
    """The interpreter cannot start another thread (the limit is reached):
    Thread.start() raises, in every provider of the process alike."""
    return patch.object(
        threading.Thread, "start", side_effect=RuntimeError("can't start new thread")
    )


def _released(case, provider, skill):
    """No writer and no waiting event is left for *skill*: its next event runs."""
    key = provider._lifecycle_key(skill)
    case.assertNotIn(key, oracle_plugin._LIFECYCLE_IN_FLIGHT)
    case.assertNotIn(key, oracle_plugin._LIFECYCLE_PENDING)


class _LiveSetCase(unittest.TestCase):
    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()


class TestWriterFindsThePoolClosed(_LiveSetCase):
    """Rows 1 and 2: the pool closes after the writer was scheduled and before
    it reaches the write. The stored copy stays as it was, so the event is
    reported and counted, never skipped quietly."""

    def _event(self, p, action, skill, close_the_pool):
        scheduled = []
        with patch.object(
            p,
            "_start_sync_thread",
            side_effect=lambda t: (scheduled.append(t), True)[1],
        ):
            p.on_skill_lifecycle(action, skill)
        self.assertEqual(len(scheduled), 1)  # scheduled while the provider was live
        if close_the_pool:
            p._pool = None
        scheduled[0].run()

    def test_ingest_writer_reports_and_counts_the_event(self):
        p, conn, _cur = _live_provider("sess-A")
        with (
            _profile_home("pool-gone-a"),
            patch.object(p, "_insert_many", return_value=[]) as ins,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            self._event(p, "edited", "pool-gone-a", close_the_pool=True)
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1)
        self.assertIn("pool-gone-a", msgs[0])
        self.assertIn("ingest", msgs[0])
        ins.assert_not_called()
        conn.commit.assert_not_called()
        self.assertEqual(p.health()["write_drops"], ONE_EVENT)
        _released(self, p, "pool-gone-a")

    def test_archive_writer_reports_and_counts_the_event(self):
        p, conn, cur = _live_provider("sess-A")
        with (
            _profile_home(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            self._event(p, "archived", "pool-gone-b", close_the_pool=True)
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1)
        self.assertIn("pool-gone-b", msgs[0])
        self.assertIn("archive", msgs[0])
        cur.execute.assert_not_called()
        conn.commit.assert_not_called()
        self.assertEqual(p.health()["write_drops"], ONE_EVENT)
        _released(self, p, "pool-gone-b")

    def test_with_the_pool_open_the_same_events_are_written_without_a_word(self):
        # The contrast: only the closed pool makes the two tests above report.
        p, conn, cur = _live_provider("sess-A")
        with (
            _profile_home("pool-open-a"),
            patch.object(p, "_insert_many", return_value=[]) as ins,
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            self._event(p, "edited", "pool-open-a", close_the_pool=False)
            self._event(p, "archived", "pool-open-b", close_the_pool=False)
        ins.assert_called_once()
        deletes = [
            c
            for c in cur.execute.call_args_list
            if str(c[0][0]).lstrip().upper().startswith("DELETE")
        ]
        self.assertEqual(len(deletes), 2)  # the replaced copy, the archived copy
        self.assertEqual(conn.commit.call_count, 2)
        self.assertEqual(p.health()["write_drops"], ZERO)


class TestCoalescedEventOfAStoppedProvider(_LiveSetCase):
    """Row 3: provider A is busy writing a skill, a second event for that
    skill waits behind the write, and A shuts down. With a live peer the
    waiting event is written by the peer; nothing is dropped."""

    def _handed_over(self, skill, later_action):
        a, _, _ = _live_provider("sess-A")
        b, _, _ = _live_provider("sess-B")
        writing, release = threading.Event(), threading.Event()

        def busy(name, roots, host_id, sessions=()):
            writing.set()
            release.wait(10)

        with (
            _profile_home(skill),
            patch.object(a, "_skill_ingest_once", side_effect=busy),
            patch.object(a, "_skill_archive_once") as a_archive,
            patch.object(b, "_skill_ingest_once") as b_ingest,
            patch.object(b, "_skill_archive_once") as b_archive,
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            stopping = threading.Thread(target=a.shutdown, daemon=True)
            try:
                a.on_skill_lifecycle("edited", skill)
                self.assertTrue(writing.wait(10))  # A's writer holds the skill
                a.on_skill_lifecycle(later_action, skill)  # waits behind that write
                stopping.start()  # shutdown() waits for the busy writer
                self.assertTrue(a._write_stop.wait(10))
            finally:
                release.set()
            stopping.join(20)
            self.assertFalse(stopping.is_alive())
            self.assertEqual(
                _join_writers(self, b),
                1,
                "the live peer started no writer for the waiting event",
            )
            a_archive.assert_not_called()
        self.assertIsNone(a._pool)  # A really stopped
        self.assertEqual(a.health()["write_drops"], ZERO)
        self.assertEqual(b.health()["write_drops"], ZERO)
        _released(self, b, skill)
        return b_ingest, b_archive

    def test_waiting_edit_is_written_by_the_live_peer(self):
        b_ingest, b_archive = self._handed_over("handed-on-a", "edited")
        b_ingest.assert_called_once()
        self.assertEqual(b_ingest.call_args[0][0], "handed-on-a")
        self.assertEqual(
            b_ingest.call_args[0][2], HOST
        )  # the host id of the session that sent it
        b_archive.assert_not_called()

    def test_waiting_archive_is_run_by_the_live_peer_as_an_archive(self):
        b_ingest, b_archive = self._handed_over("handed-on-b", "archived")
        b_archive.assert_called_once()
        self.assertEqual(b_archive.call_args[0][0], "handed-on-b")
        self.assertEqual(b_archive.call_args[0][2], HOST)
        b_ingest.assert_not_called()


class TestWriterThatCannotStart(_LiveSetCase):
    """Row 4 and the one-hop limit: a writer that cannot start is rerouted to
    a live peer once; when no peer runs the event either, it is reported and
    counted once -- never silent, never passed on without end."""

    def test_refused_start_without_a_peer_is_reported_and_counted(self):
        for action, operation, skill in (
            ("edited", "ingest", "no-start-a"),
            ("archived", "archive", "no-start-b"),
        ):
            with self.subTest(action=action):
                p, _, cur = _live_provider("sess-A")
                with (
                    _profile_home(),
                    _stops_before_its_writer_starts(p),
                    patch.object(p, "_insert_many", return_value=[]) as ins,
                    self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
                ):
                    p.on_skill_lifecycle(action, skill)
                msgs = _messages(cm)
                self.assertEqual(len(msgs), 1)
                self.assertIn(skill, msgs[0])
                self.assertIn(operation, msgs[0])
                self.assertEqual(_join_writers(self, p), 0)  # no writer ran
                ins.assert_not_called()
                cur.execute.assert_not_called()
                self.assertEqual(p.health()["write_drops"], ONE_EVENT)
                _released(self, p, skill)

    def test_thread_that_cannot_be_started_is_reported_and_counted(self):
        # Not a shutdown: the interpreter refuses a new thread. The provider
        # stays live, and the event is still reported, not lost in a DEBUG line.
        p, _, _ = _live_provider("sess-A")
        with (
            _profile_home("no-thread"),
            _no_new_threads() as start,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_skill_lifecycle("edited", "no-thread")  # the hook does not raise
        self.assertEqual(start.call_count, 1)
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1)
        self.assertIn("no-thread", msgs[0])
        self.assertIn("ingest", msgs[0])
        self.assertEqual(p.health()["write_drops"], ONE_EVENT)
        _released(self, p, "no-thread")

    def test_two_providers_that_cannot_start_a_writer_do_not_pass_the_event_back_and_forth(
        self,
    ):
        # Both providers are live and neither can start a thread, so each is
        # the other's live peer. The event is handed over once, then reported.
        a, _, _ = _live_provider("sess-A")
        b, _, _ = _live_provider("sess-B")
        with (
            _profile_home("two-refusals"),
            _no_new_threads() as start,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            try:
                a.on_skill_lifecycle("edited", "two-refusals")
            except RecursionError:
                self.fail("the event was passed between the two providers without end")
        self.assertEqual(start.call_count, 2)  # A, then its peer B: one hop
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1)
        self.assertIn("two-refusals", msgs[0])
        self.assertIn("ingest", msgs[0])
        lost = (
            a.health()["write_drops"]["lifecycle"]
            + b.health()["write_drops"]["lifecycle"]
        )
        self.assertEqual(lost, 1)  # one event, counted once
        self.assertEqual(_join_writers(self, a) + _join_writers(self, b), 0)
        _released(self, a, "two-refusals")

    def test_event_that_arrives_during_the_refusal_is_the_one_rerouted(self):
        # A skill is edited, then archived while provider A is refusing the
        # edit's writer. The archive is the latest state: the peer must run
        # it, not the edit it replaced (an ingest of an archived skill finds
        # no file and leaves the stored copy in place).
        a, _, _ = _live_provider("sess-A")
        b, _, _ = _live_provider("sess-B")
        start = a._start_sync_thread

        def refused(thread):
            a._write_stop.set()  # A begins to shut down ...
            a.on_skill_lifecycle(
                "archived", "replaced"
            )  # ... and the next event arrives
            return start(thread)

        with (
            _profile_home("replaced"),
            patch.object(a, "_start_sync_thread", side_effect=refused),
            patch.object(b, "_skill_ingest_once") as b_ingest,
            patch.object(b, "_skill_archive_once") as b_archive,
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            a.on_skill_lifecycle("edited", "replaced")
            self.assertEqual(_join_writers(self, b), 1)
        b_archive.assert_called_once()
        self.assertEqual(b_archive.call_args[0][0], "replaced")
        b_ingest.assert_not_called()
        self.assertEqual(a.health()["write_drops"], ZERO)
        self.assertEqual(b.health()["write_drops"], ZERO)
        _released(self, b, "replaced")


class TestDropNamesTheReasonThatApplies(_LiveSetCase):
    """#91: a writer is not started either because shutdown has begun or
    because the thread could not be started. The WARNING names the one that
    happened: a provider that is live is not reported as shutting down, and
    the error of a start that raised is not left at DEBUG."""

    DROPPING = (
        "on_skill_lifecycle: dropping ingest of '%s': %s and no live peer to route to"
    )

    def test_refused_start_names_the_shutdown(self):
        p, _, _ = _live_provider("sess-A")
        with (
            _profile_home(),
            _stops_before_its_writer_starts(p),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_skill_lifecycle("edited", "why-stopping")
        self.assertTrue(p._write_stop.is_set())  # shutdown has begun
        self.assertEqual(
            _messages(cm), [self.DROPPING % ("why-stopping", "provider shutting down")]
        )
        self.assertEqual(p.health()["write_drops"], ONE_EVENT)

    def test_thread_that_cannot_be_started_names_the_thread_and_its_error(self):
        p, _, _ = _live_provider("sess-A")
        with (
            _profile_home("why-no-thread"),
            _no_new_threads(),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_skill_lifecycle("edited", "why-no-thread")
        # The provider is live: its pool is open and no shutdown has begun.
        self.assertFalse(p._write_stop.is_set())
        self.assertIsNotNone(p._pool)
        msgs = _messages(cm)
        self.assertEqual(
            msgs,
            [
                self.DROPPING
                % (
                    "why-no-thread",
                    "the writer thread could not be started (can't start new thread)",
                )
            ],
        )
        self.assertNotIn("shutting down", msgs[0])
        self.assertEqual(p.health()["write_drops"], ONE_EVENT)
        _released(self, p, "why-no-thread")

    def test_only_the_first_line_of_the_error_is_in_the_warning(self):
        p, _, _ = _live_provider("sess-A")
        error = RuntimeError("can't start new thread\nsecond line of the error")
        with (
            _profile_home(),
            patch.object(threading.Thread, "start", side_effect=error),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_skill_lifecycle("archived", "why-one-line")
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1)
        self.assertIn(
            "dropping archive of 'why-one-line': the writer thread could not be started",
            msgs[0],
        )
        self.assertIn("(can't start new thread)", msgs[0])
        self.assertNotIn("second line", msgs[0])

    def test_error_without_a_text_is_still_a_thread_that_could_not_be_started(self):
        p, _, _ = _live_provider("sess-A")
        with (
            _profile_home(),
            patch.object(threading.Thread, "start", side_effect=RuntimeError()),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            p.on_skill_lifecycle("edited", "why-no-text")
        self.assertEqual(
            _messages(cm),
            [
                self.DROPPING
                % (
                    "why-no-text",
                    "the writer thread could not be started (RuntimeError)",
                )
            ],
        )

    def test_rerouted_event_names_the_reason_of_the_provider_that_gave_it_up(self):
        # A has begun to shut down and hands the event to its live peer B,
        # which cannot start a thread. B is the one that drops it: the reason
        # is B's, and B is not shutting down.
        a, _, _ = _live_provider("sess-A")
        b, _, _ = _live_provider("sess-B")
        with (
            _profile_home("why-rerouted"),
            _stops_before_its_writer_starts(a),
            _no_new_threads() as start,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            a.on_skill_lifecycle("edited", "why-rerouted")
        self.assertEqual(
            start.call_count, 1
        )  # B's writer; A refused before starting one
        self.assertFalse(b._write_stop.is_set())
        self.assertEqual(
            _messages(cm),
            [
                self.DROPPING
                % (
                    "why-rerouted",
                    "the writer thread could not be started (can't start new thread)",
                )
            ],
        )
        self.assertEqual(a.health()["write_drops"], ZERO)
        self.assertEqual(b.health()["write_drops"], ONE_EVENT)
        _released(self, b, "why-rerouted")


class TestSkillTheWriterRefusesIsNamed(_LiveSetCase):
    """The ingest writer stores nothing for a skill whose frontmatter name is
    not a valid id, or whose stored copy belongs to a file that is live outside
    this profile. Both are a WARNING with what an operator needs to find the
    skill. (Neither is counted in health() today; these tests leave that open.)"""

    def _edited(self, p, skill):
        with patch.object(
            p, "_start_sync_thread", side_effect=lambda t: (t.run(), True)[1]
        ):
            p.on_skill_lifecycle("edited", skill)

    def test_invalid_frontmatter_name_is_a_warning_naming_the_skill_and_the_name(self):
        p, _, cur = _live_provider("sess-A")
        with (
            _profile_home() as skills_dir,
            patch.object(p, "_insert_many", return_value=[]) as ins,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            _write_skill(skills_dir, "okdir", "bad:name")
            self._edited(p, "okdir")
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1)
        self.assertIn("okdir", msgs[0])
        self.assertIn("bad:name", msgs[0])
        ins.assert_not_called()
        cur.execute.assert_not_called()

    def test_copy_live_outside_the_profile_is_a_warning_naming_skill_host_and_path(
        self,
    ):
        p, _, cur = _live_provider("sess-A")
        with (
            _profile_home("kept-copy") as skills_dir,
            patch.object(p, "_insert_many", return_value=[]) as ins,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            other = _write_skill(
                skills_dir.parent.parent / "other-profile" / "skills",
                "their-dir",
                "kept-copy",
            )
            cur.fetchone.return_value = ("old-hash", str(other))
            self._edited(p, "kept-copy")
        msgs = _messages(cm)
        self.assertEqual(len(msgs), 1)
        self.assertIn("kept-copy", msgs[0])
        self.assertIn(HOST, msgs[0])
        self.assertIn(str(other), msgs[0])
        ins.assert_not_called()
        self.assertFalse(
            any(
                str(c[0][0]).lstrip().upper().startswith("DELETE")
                for c in cur.execute.call_args_list
            )
        )


if __name__ == "__main__":
    unittest.main()
