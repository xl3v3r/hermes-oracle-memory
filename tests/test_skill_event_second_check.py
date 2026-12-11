"""The session of a skill event is checked again where the event is carried out
and where it is handed to another provider (follow-ups to #110).

The gate at the top of on_skill_lifecycle asks whether the session of the event
has memory. The event is then scheduled, run on a writer thread, coalesced with
later events for the same skill, or handed to another live provider. Each of
those steps asks the question again, with the gate's own rule: a session known
as refused for its platform loses every skill event without a line and
without a count; a session refused for its scope loses its used and loaded rows
in silence while its corpus events go on as before; a session that is only not
known past the bound is not written for, and that is reported and counted.

Events for one skill fold into one write: a folded write is carried out when at
least one of the events folded into it belongs to a session that still has
memory or names no session, and is dropped only when every one of them belongs
to a refused session. An event that names no session is handled as before.

Each test below holds a thread at one of those steps while the session of the
event is refused, through _no_memory_learn as Hermes would, and says whether the
event is written or handed on. No database: pools are mocks. Threaded tests wait
on an event or a thread join, never on a timer.
"""

import os
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402

SETTING = "HERMES_ORACLE_NO_MEMORY_PLATFORMS"
SID = "SESSMARK-1"


def session_kwargs(home, platform="webhook", **over):
    """What Hermes passes to initialize() for a session of a webhook platform."""
    kwargs = {
        "platform": platform,
        "gateway_session_key": f"agent:main:{platform}:webhook:webhook:v2:KEYMARK:webhook:ROUTEMARK",
        "user_id": "webhook:USERMARK",
        "user_name": "ROUTEMARK",
        "chat_id": "webhook:v2:CHATMARK",
        "chat_name": "webhook/ROUTEMARK",
        "chat_type": "webhook",
        "agent_context": "primary",
        "agent_identity": "default",
        "agent_workspace": "hermes",
        "hermes_home": str(home),
    }
    kwargs.update(over)
    return kwargs


@contextmanager
def settings(no_memory=None, mode=None, **more):
    """The profile's settings as the provider reads them: the three database
    settings as placeholders, and the two under test."""
    secrets = {
        "OCI_DB_PASSWORD": "pw",
        "OCI_DB_DSN": "db_low",
        "OCI_DB_USER": "MEM",
        **more,
    }
    if no_memory is not None:
        secrets[SETTING] = no_memory
    if mode is not None:
        secrets["HERMES_ORACLE_SCOPE_MODE"] = mode
    with (
        patch.object(
            oracle_plugin, "get_secret", side_effect=lambda n, d=None: secrets.get(n, d)
        ),
        patch.dict(os.environ, {}, clear=False),
    ):
        for name in (
            SETTING,
            "HERMES_ORACLE_SCOPE_MODE",
            "HERMES_ORACLE_SCOPE_API_SESSION",
            "HERMES_ORACLE_OPTIONAL_RULES",
            "HERMES_ORACLE_CAPTURE",
        ):
            os.environ.pop(name, None)
        yield


def start(
    home,
    session_id=SID,
    *,
    provider=None,
    no_memory=None,
    mode=None,
    more=None,
    **kwargs,
):
    """initialize() with the pool build replaced: a provider that gets as far
    as the pool build gets a mock pool and is registered as live, as the real
    build does. Returns (provider, the pool-build mock)."""
    p = provider or oracle_plugin.OracleMemoryProvider()

    def build(_password, fingerprint, *_a, **_k):
        p._pool, p._pool_ref = MagicMock(), None
        p._initialized, p._pool_fingerprint, p._init_error = True, fingerprint, ""
        p._write_stop.clear()
        oracle_plugin._register_live_provider(p)

    kwargs.setdefault("hermes_home", str(home))
    with (
        settings(no_memory, mode, **(more or {})),
        patch.object(p, "_initialize_pool_locked", side_effect=build) as pool_build,
    ):
        p.initialize(session_id, **kwargs)
    return p, pool_build


def is_live(p):
    with oracle_plugin._LIVE_PROVIDERS_LOCK:
        return p in oracle_plugin._LIVE_PROVIDERS


def reset_process_state():
    with oracle_plugin._LIVE_PROVIDERS_LOCK:
        oracle_plugin._LIVE_PROVIDERS.clear()
    oracle_plugin._reset_registration_state()
    oracle_plugin._reset_no_memory_state()


def fake_sync():
    """The sync module as these tests read it: no skill roots under any home."""
    return SimpleNamespace(resolve_skill_roots=lambda: [])


class _Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        reset_process_state()
        self.addCleanup(reset_process_state)
        # The lifecycle state is process-wide: keep it clean around every test.
        self.clear_lifecycle()
        self.addCleanup(self.clear_lifecycle)

    def clear_lifecycle(self):
        with oracle_plugin._LIFECYCLE_LOCK:
            oracle_plugin._LIFECYCLE_IN_FLIGHT.clear()
            oracle_plugin._LIFECYCLE_PENDING.clear()

    def webhook(self, session_id=SID, platform="webhook", **over):
        """A provider refused for its platform; the line of the refusal is taken here."""
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p, pool_build = start(
                self.home, session_id, **session_kwargs(self.home, platform), **over
            )
        pool_build.assert_not_called()
        return p

    def healthy(self, session_id="tg-1", platform="telegram", **over):
        """A second provider of the same process that serves its session: pool open."""
        over.setdefault("user_id", "42")
        p, pool_build = start(self.home, session_id, platform=platform, **over)
        pool_build.assert_called_once()
        self.assertTrue(is_live(p))
        return p

    def refuse(self, session_id):
        """Refuse *session_id* through its parent, as Hermes announces it."""
        return oracle_plugin._no_memory_learn(session_id, SID)

    def capture_starts(self, p):
        """p's writer threads are created but not started: the test starts each
        one when it chooses, so no writer runs on its own."""
        held = []
        patcher = patch.object(
            p, "_start_sync_thread", side_effect=lambda t: (held.append(t), True)[1]
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        return held

    def run_captured(self, threads):
        """Start each captured writer thread and wait for it to finish."""
        for t in list(threads):
            t.start()
            t.join(10)
            self.assertFalse(t.is_alive(), "a writer thread did not finish")

    def join_threads(self, threads):
        """Wait for already-started writer threads to finish."""
        for t in list(threads):
            t.join(10)
            self.assertFalse(t.is_alive(), "a writer thread did not finish")


class TestTheSecondCheck(_Case):
    """One test per place where the event is carried out or handed on: the
    thread waits there while the session of the event is refused, and the test
    says whether the event is written or handed on."""

    def setUp(self):
        super().setUp()
        self.parent = self.webhook()  # SID, refused for its platform
        self.other = self.healthy()  # tg-1, serves, writes skill events
        self.other._tuning = dict(
            self.other._tuning, capture=frozenset({"turn", "session", "skill_usage"})
        )
        for name in ("_sync_skills_module",):
            patcher = patch.object(oracle_plugin, name, fake_sync)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(oracle_plugin, "get_host_id", lambda: "hosta")
        patcher.start()
        self.addCleanup(patcher.stop)

    def event(self, p, action, session_id, skill):
        """One skill event through the hook bound to *p*, on its own thread."""
        t = threading.Thread(
            target=p.on_skill_lifecycle,
            kwargs={"action": action, "skill_name": skill, "session_id": session_id},
        )
        t.daemon = True
        t.start()
        return t

    # -- the call into the writer impl --------------------------------------

    def test_the_event_of_a_refused_session_is_not_carried_out(self):
        other = self.other
        entered, release = threading.Event(), threading.Event()
        real_route = other._live_provider_for

        def held_route(*args, **kwargs):
            entered.set()
            release.wait(10)
            return real_route(*args, **kwargs)

        impl = MagicMock()
        with (
            patch.object(other, "_live_provider_for", new=held_route),
            patch.object(other, "_on_skill_lifecycle_impl", impl),
        ):
            t = self.event(other, "edited", "child-x", "pdf-l1")
            self.assertTrue(
                entered.wait(10), "the event never reached the routing step"
            )
            self.refuse("child-x")
            release.set()
            t.join(10)
        self.assertFalse(t.is_alive())
        impl.assert_not_called()

    # -- the usage row on its way through the background queue ---------------

    def test_the_usage_row_of_a_refused_session_is_not_queued(self):
        other = self.other
        other._ensure_write_worker = lambda: None  # a queued row stays in the queue
        entered, release = threading.Event(), threading.Event()
        real_queue = other._queue_background_insert

        def held_queue(**kwargs):
            entered.set()
            release.wait(10)
            return real_queue(**kwargs)

        with patch.object(other, "_queue_background_insert", new=held_queue):
            t = self.event(other, "used", "child-x", "pdf-l2")
            self.assertTrue(entered.wait(10), "the usage row never reached the queue")
            self.refuse("child-x")
            release.set()
            t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(other._write_queue.qsize(), 0)

    def test_the_handed_on_usage_row_of_a_refused_session_is_not_handed_on(self):
        queuer, peer = self.other, self.healthy(session_id="tg-2", user_id="43")
        queuer._pool = None  # the queuing provider has no pool: the row goes to a peer
        queuer._ensure_write_worker = lambda: None
        peer._ensure_write_worker = lambda: None
        entered, release = threading.Event(), threading.Event()
        real_route = queuer._live_provider_for

        def held_route(*args, **kwargs):
            entered.set()
            release.wait(10)
            return real_route(*args, **kwargs)

        with patch.object(queuer, "_live_provider_for", new=held_route):
            t = threading.Thread(
                target=queuer._queue_background_insert,
                kwargs={
                    "memory_id": "skill_hand",
                    "session_id": "child-x",
                    "role": "fact",
                    "content": "[skill_usage] [skill:pdf-l3] [action:used] [ts:x] [session:child-x] x",
                    "target": "memory",
                    "metadata": {
                        "kind": "skill_usage",
                        "skill": "pdf-l3",
                        "action": "used",
                    },
                    "embed": False,
                },
            )
            t.daemon = True
            t.start()
            self.assertTrue(
                entered.wait(10), "the row never reached the hand-over step"
            )
            self.refuse("child-x")
            release.set()
            t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(peer._write_queue.qsize(), 0)

    # -- the mirror hand-over -------------------------------------------------

    def test_the_handed_on_mirror_unit_of_a_refused_session_is_not_handed_on(self):
        queuer, peer = self.other, self.healthy(session_id="tg-2", user_id="43")
        queuer._pool = None
        queuer._ensure_write_worker = lambda: None
        peer._ensure_write_worker = lambda: None
        entered, release = threading.Event(), threading.Event()
        real_route = queuer._live_provider_for

        def held_route(*args, **kwargs):
            entered.set()
            release.wait(10)
            return real_route(*args, **kwargs)

        unit = {"action": "add", "target": "memory", "session_id": "child-x"}
        with patch.object(queuer, "_live_provider_for", new=held_route):
            t = threading.Thread(target=queuer._queue_memory_mirror, args=(unit,))
            t.daemon = True
            t.start()
            self.assertTrue(
                entered.wait(10), "the mirror never reached the hand-over step"
            )
            self.refuse("child-x")
            release.set()
            t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(peer._write_queue.qsize(), 0)

    # -- the scheduler: start, and the re-route when the writer cannot start ---

    def test_the_writer_of_a_refused_session_is_not_scheduled(self):
        other = self.other
        held = self.capture_starts(other)
        entered, release = threading.Event(), threading.Event()
        real_schedule = other._schedule_skill_lifecycle

        def held_schedule(*args, **kwargs):
            entered.set()
            release.wait(10)
            return real_schedule(*args, **kwargs)

        ingest = MagicMock()
        with (
            patch.object(other, "_schedule_skill_lifecycle", new=held_schedule),
            patch.object(other, "_skill_ingest_once", ingest),
        ):
            t = self.event(other, "edited", "child-x", "pdf-l5")
            self.assertTrue(entered.wait(10), "the event never reached the scheduler")
            self.refuse("child-x")
            release.set()
            t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(held, [], "a writer was scheduled for a refused session")
        ingest.assert_not_called()

    def test_the_event_of_a_refused_session_is_not_rerouted(self):
        other, peer = self.other, self.healthy(session_id="tg-2", user_id="43")
        peer_held = self.capture_starts(peer)
        entered, release = threading.Event(), threading.Event()
        schedules = []
        real_peer_schedule = peer._schedule_skill_lifecycle

        def spy_schedule(*args, **kwargs):
            schedules.append((args, kwargs))
            return real_peer_schedule(*args, **kwargs)

        def refusing_start(thread):
            entered.set()
            release.wait(10)
            return False  # this provider cannot start its writer

        ingest = MagicMock()
        with (
            patch.object(other, "_start_sync_thread", new=refusing_start),
            patch.object(peer, "_schedule_skill_lifecycle", new=spy_schedule),
            patch.object(peer, "_skill_ingest_once", ingest),
        ):
            t = self.event(other, "edited", "child-x", "pdf-l6")
            self.assertTrue(entered.wait(10), "the writer never reached the start step")
            self.refuse("child-x")
            release.set()
            t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(
            schedules,
            [],
            "the event was handed to another provider for a refused session",
        )
        self.run_captured(peer_held)
        ingest.assert_not_called()

    # -- the writer loop: each write, the coalesced event, the hand-over,
    #    and the re-route when this provider stopped --------------------------

    def blocked_writer(self, p, skill, session_id, action="edited"):
        """Fire one event whose writer blocks at its first write; returns
        (entered, release, calls, ingest) and leaves the writer running."""
        entered, release = threading.Event(), threading.Event()
        calls = []
        real_write = p._skill_lifecycle_write

        def held_write(*args, **kwargs):
            calls.append(args)
            if len(calls) == 1:
                entered.set()
                release.wait(10)
            return real_write(*args, **kwargs)

        ingest = MagicMock()
        patcher_w = patch.object(p, "_skill_lifecycle_write", new=held_write)
        patcher_i = patch.object(p, "_skill_ingest_once", ingest)
        patcher_w.start()
        patcher_i.start()
        self.addCleanup(patcher_w.stop)
        self.addCleanup(patcher_i.stop)
        p.on_skill_lifecycle(action=action, skill_name=skill, session_id=session_id)
        self.assertTrue(entered.wait(10), "the writer never reached its first write")
        return entered, release, calls, ingest

    def test_the_writer_does_not_write_for_a_refused_session(self):
        other = self.other
        held = self.capture_starts(other)
        ingest = MagicMock()
        with patch.object(other, "_skill_ingest_once", ingest):
            other.on_skill_lifecycle(
                action="edited", skill_name="pdf-l7", session_id="child-x"
            )
            self.assertEqual(len(held), 1)
            self.refuse("child-x")
            held[0].run()  # the writer runs with the refusal kept
        ingest.assert_not_called()
        self.assertNotIn(
            other._lifecycle_key("pdf-l7"), oracle_plugin._LIFECYCLE_IN_FLIGHT
        )

    def test_the_coalesced_event_of_a_refused_session_is_dropped(self):
        other = self.other
        entered, release, calls, ingest = self.blocked_writer(other, "pdf-l8", "")
        try:
            other.on_skill_lifecycle(
                action="edited", skill_name="pdf-l8", session_id="child-x"
            )
            self.refuse("child-x")
        finally:
            release.set()
        self.join_threads([other._sync_threads[0]])
        self.assertEqual(
            len(calls), 1, "the coalesced event of a refused session was written"
        )
        self.assertEqual(ingest.call_count, 1)

    def test_the_coalesced_event_of_a_refused_session_is_not_handed_to_another_provider(
        self,
    ):
        other, peer = self.other, self.healthy(session_id="tg-2", user_id="43")
        peer_held = self.capture_starts(peer)
        schedules = []
        real_peer_schedule = peer._schedule_skill_lifecycle

        def spy_schedule(*args, **kwargs):
            schedules.append((args, kwargs))
            return real_peer_schedule(*args, **kwargs)

        peer_ingest = MagicMock()
        with (
            patch.object(peer, "_schedule_skill_lifecycle", new=spy_schedule),
            patch.object(peer, "_skill_ingest_once", peer_ingest),
        ):
            entered, release, calls, ingest = self.blocked_writer(
                other, "pdf-l9", "child-a"
            )
            try:
                peer.on_skill_lifecycle(
                    action="edited", skill_name="pdf-l9", session_id="child-x"
                )
                schedules.clear()  # the fold above is the coalescing, not a hand-over
                self.refuse("child-x")
            finally:
                release.set()
            self.join_threads([other._sync_threads[0]])
            self.run_captured(peer_held)
        self.assertEqual(
            schedules, [], "the coalesced event was handed on for a refused session"
        )
        peer_ingest.assert_not_called()

    def test_the_coalesced_event_of_a_refused_session_is_not_rerouted(self):
        other, peer = self.other, self.healthy(session_id="tg-2", user_id="43")
        peer_held = self.capture_starts(peer)
        schedules = []
        real_peer_schedule = peer._schedule_skill_lifecycle

        def spy_schedule(*args, **kwargs):
            schedules.append((args, kwargs))
            return real_peer_schedule(*args, **kwargs)

        peer_ingest = MagicMock()
        with (
            patch.object(peer, "_schedule_skill_lifecycle", new=spy_schedule),
            patch.object(peer, "_skill_ingest_once", peer_ingest),
        ):
            entered, release, calls, ingest = self.blocked_writer(
                other, "pdf-l10", "child-a"
            )
            try:
                other.on_skill_lifecycle(
                    action="edited", skill_name="pdf-l10", session_id="child-x"
                )
                self.refuse("child-x")
                other._write_stop.set()  # this provider has stopped
            finally:
                release.set()
            self.join_threads([other._sync_threads[0]])
            self.run_captured(peer_held)
            other._write_stop.clear()
        self.assertEqual(
            schedules, [], "the coalesced event was rerouted for a refused session"
        )
        peer_ingest.assert_not_called()

    # -- where an event ends because no provider can take it ------------------

    def test_the_event_of_a_refused_session_that_no_provider_takes_ends_without_a_line_or_a_count(
        self,
    ):
        other = self.other
        entered, release = threading.Event(), threading.Event()

        def refusing_start(thread):
            entered.set()
            release.wait(10)
            return False  # this provider cannot start its writer

        with (
            patch.object(other, "_start_sync_thread", new=refusing_start),
            self.assertNoLogs(oracle_plugin.logger, level="WARNING"),
        ):
            t = self.event(other, "edited", "child-x", "pdf-e1")
            self.assertTrue(entered.wait(10), "the writer never reached the start step")
            self.refuse("child-x")
            release.set()
            t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(other.health()["write_drops"]["lifecycle"], 0)

    def test_the_event_of_a_session_that_has_memory_that_no_provider_takes_ends_with_the_line_and_one_count(
        self,
    ):
        other = self.other
        entered, release = threading.Event(), threading.Event()

        def refusing_start(thread):
            entered.set()
            release.wait(10)
            return False  # this provider cannot start its writer

        with (
            patch.object(other, "_start_sync_thread", new=refusing_start),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            t = self.event(other, "edited", "child-mem", "pdf-e2")
            self.assertTrue(entered.wait(10), "the writer never reached the start step")
            release.set()
            t.join(10)
        self.assertFalse(t.is_alive())
        lines = cm.output
        self.assertEqual(len(lines), 1)
        self.assertIn("provider shutting down and no live peer to route to", lines[0])
        self.assertEqual(other.health()["write_drops"]["lifecycle"], 1)

    def test_the_coalesced_event_of_a_refused_session_that_no_provider_takes_ends_without_a_line_or_a_count(
        self,
    ):
        other = self.other
        entered, release, calls, ingest = self.blocked_writer(other, "pdf-e3", "")
        try:
            other.on_skill_lifecycle(
                action="edited", skill_name="pdf-e3", session_id="child-x"
            )
            self.refuse("child-x")
            other._write_stop.set()  # this provider has stopped
        finally:
            release.set()
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            self.join_threads([other._sync_threads[0]])
        other._write_stop.clear()
        self.assertEqual(len(calls), 1, "the first event was written")
        self.assertEqual(ingest.call_count, 1)
        self.assertEqual(other.health()["write_drops"]["lifecycle"], 0)

    def test_the_coalesced_event_of_a_session_that_has_memory_that_no_provider_takes_ends_with_the_line_and_one_count(
        self,
    ):
        other = self.other
        entered, release, calls, ingest = self.blocked_writer(other, "pdf-e4", "")
        try:
            other.on_skill_lifecycle(
                action="edited", skill_name="pdf-e4", session_id="child-mem"
            )
            other._write_stop.set()  # this provider has stopped
        finally:
            release.set()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            self.join_threads([other._sync_threads[0]])
        other._write_stop.clear()
        self.assertEqual(len(calls), 1, "the first event was written")
        self.assertEqual(ingest.call_count, 1)
        lines = cm.output
        self.assertEqual(len(lines), 1)
        self.assertIn("provider shutting down; dropping coalesced", lines[0])
        self.assertIn("pdf-e4", lines[0])
        self.assertEqual(other.health()["write_drops"]["lifecycle"], 1)

    # -- the last responsible moment: the ingest and the archive themselves ----

    def held_write_at(self, p, entered, release):
        real_write = p._skill_lifecycle_write

        def held_write(*args, **kwargs):
            entered.set()
            release.wait(10)
            return real_write(*args, **kwargs)

        return patch.object(p, "_skill_lifecycle_write", new=held_write)

    def test_the_ingest_of_a_refused_session_is_not_performed(self):
        other = self.other
        held = self.capture_starts(other)
        entered, release = threading.Event(), threading.Event()
        found = MagicMock(return_value=None)  # the real ingest stops here: no database
        with (
            self.held_write_at(other, entered, release),
            patch.object(other, "_find_skill_file", found),
        ):
            other.on_skill_lifecycle(
                action="edited", skill_name="pdf-l11", session_id="child-x"
            )
            held[0].start()  # the writer passes the loop's check
            self.assertTrue(entered.wait(10), "the writer never reached the write")
            self.refuse("child-x")
            release.set()
            held[0].join(10)
        self.assertFalse(held[0].is_alive())
        found.assert_not_called()

    def test_the_archive_of_a_refused_session_is_not_performed(self):
        other = self.other
        held = self.capture_starts(other)
        entered, release = threading.Event(), threading.Event()
        found = MagicMock(
            return_value=Path("/nonexistent/SKILL.md")
        )  # the archive stops here
        with (
            self.held_write_at(other, entered, release),
            patch.object(other, "_find_skill_file", found),
        ):
            other.on_skill_lifecycle(
                action="archived", skill_name="pdf-l12", session_id="child-x"
            )
            held[0].start()
            self.assertTrue(entered.wait(10), "the writer never reached the write")
            self.refuse("child-x")
            release.set()
            held[0].join(10)
        self.assertFalse(held[0].is_alive())
        found.assert_not_called()

    # -- the fold rule: what a folded write is carried out for ----------------

    def test_a_folded_write_is_carried_out_when_one_of_its_events_names_a_session_that_has_memory(
        self,
    ):
        other = self.other
        entered, release, calls, ingest = self.blocked_writer(other, "pdf-f1", "")
        try:
            other.on_skill_lifecycle(
                action="edited", skill_name="pdf-f1", session_id="child-x"
            )
            other.on_skill_lifecycle(
                action="edited", skill_name="pdf-f1", session_id="child-a"
            )
            self.refuse("child-x")  # child-a is not refused: the write is carried out
        finally:
            release.set()
        self.join_threads([other._sync_threads[0]])
        self.assertEqual(ingest.call_count, 2)  # the first write and the folded one

    def test_a_folded_write_is_dropped_only_when_every_one_of_its_events_names_a_refused_session(
        self,
    ):
        other = self.other
        entered, release, calls, ingest = self.blocked_writer(other, "pdf-f2", "")
        try:
            other.on_skill_lifecycle(
                action="edited", skill_name="pdf-f2", session_id="child-x"
            )
            other.on_skill_lifecycle(
                action="edited", skill_name="pdf-f2", session_id="child-y"
            )
            self.refuse("child-x")
            self.refuse("child-y")
        finally:
            release.set()
        self.join_threads([other._sync_threads[0]])
        self.assertEqual(
            ingest.call_count, 1, "a folded write of refused sessions was carried out"
        )

    def test_an_event_that_names_no_session_is_carried_out_as_before(self):
        other = self.other
        self.refuse("child-x")
        held = self.capture_starts(other)
        ingest = MagicMock()
        with patch.object(other, "_skill_ingest_once", ingest):
            other.on_skill_lifecycle(action="edited", skill_name="pdf-f3")
            self.assertEqual(len(held), 1)
            held[0].run()
        ingest.assert_called_once()
        self.assertNotIn(
            other._lifecycle_key("pdf-f3"), oracle_plugin._LIFECYCLE_IN_FLIGHT
        )


if __name__ == "__main__":
    unittest.main()
