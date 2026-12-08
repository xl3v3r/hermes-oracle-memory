"""#85 point 1 and #103: a session that has no memory by design is not an outage.

A provider that failed closed for its scope (an API-server session nobody can
be named for, a required mode without an identity, a fork without its parent,
a scope setting that cannot be read) has nothing to store and nothing to wait
for. It used to be reported like a database that is down:

1. every turn, the session note and every skill-use row was a WARNING and a
   count, the session ended with a loss summary, and tool replies carried the
   write-loss note;
2. its prompt said the oracle_ tools fail "until it is reachable";
3. under oracle_only the prompt also said the standing instructions could
   not be read, with one WARNING for the read that was never possible;
4. health()["scope"] read "off".

The refusal is one ERROR, when it happens. After that such a provider logs,
counts and queues nothing, and says what is true for it. A provider without a
pool for any other reason reports every row as before.

Every provider here goes through initialize(), with the settings of a profile
and the pool builder replaced. Fully mocked; no database.
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402

SESSION = "sess-9"
USER = "please remember that the deploy window is Tuesday"
MESSAGES = [{"role": "user", "content": "a message long enough to be kept as session notes"}]
ZERO = {"background": 0, "lifecycle": 0}
LOGON = "ORA-01017: invalid credential name or password; logon denied"

UUID_A = "11111111-1111-4111-8111-111111111111"
ROUTE_USER = f"agent:main:api_server:dm:owui-{UUID_A}-chat1-chat"
ROUTE_NOBODY = "agent:main:api_server:dm:plain-chat-1"
API = {"platform": "api_server", "user_id": "api"}

# name, HERMES_ORACLE_SCOPE_MODE, HERMES_ORACLE_SCOPE_API_SESSION, what Hermes
# passes to initialize(), words of the refusal.
REFUSED = (
    ("API session without a key, auto: no memory", "auto", "", API, "so it has no memory"),
    ("API session without a key, required", "required", "", API, "without a session route or key"),
    ("route, setting unset, required", "required", "", dict(API, gateway_session_key=ROUTE_USER), "is not set"),
    ("route that names no user, required", "required", "owui", dict(API, gateway_session_key=ROUTE_NOBODY),
     "names no user"),
    ("other platform without an identity, required", "required", "", {"platform": "telegram"},
     "no session key or user id"),
    ("fork whose parent has no live provider", "auto", "",
     {"platform": "subagent", "agent_context": "subagent", "parent_session_id": "parent-gone"},
     "parent session has no live memory provider"),
    ("unknown mode", "strict", "", {"platform": "cli"}, "is not one of"),
    ("setting that cannot be read", "auto", "nosuchpreset", dict(API, gateway_session_key=ROUTE_USER),
     "neither a known preset"),
)

# The closing sentence of the prompt block of a provider without a pool.
NO_MEMORY = "This session has no Oracle memory: the oracle_ tools fail in it, and retrying does not help."
OUTAGE = "The oracle_ tools fail until it is reachable."
ORACLE_ONLY = "No memory store is available. Local memory is prohibited."


def _start(mode, setting="", *, home, rules="", provider=None, session_id=SESSION, pool=None, fail="",
           password="pw", **kwargs):
    """initialize() as Hermes calls it; returns (provider, the pool builder mock).

    The builder is replaced. With *pool* it leaves that pool, as a start-up
    that worked does; with *fail* it leaves none and that error, as a logon
    the database refused does. A refusal never reaches it."""
    secrets = {"OCI_DB_DSN": "db_low", "OCI_DB_USER": "MEM", "HERMES_ORACLE_SCOPE_MODE": mode,
               "HERMES_ORACLE_CAPTURE": "all"}
    if password:
        secrets["OCI_DB_PASSWORD"] = password
    if setting:
        secrets["HERMES_ORACLE_SCOPE_API_SESSION"] = setting
    if rules:
        secrets["HERMES_ORACLE_OPTIONAL_RULES"] = rules
    p = provider or oracle_plugin.OracleMemoryProvider()

    def build(*_args, **_kwargs):
        if pool is not None:
            p._pool, p._initialized, p._init_error = pool, True, ""
            p._write_stop.clear()
        else:
            p._pool, p._initialized, p._init_error = None, False, fail

    with patch.object(oracle_plugin, "get_secret", side_effect=lambda n, d=None: secrets.get(n, d)), \
            patch.object(p, "_initialize_pool_locked", side_effect=build) as builder:
        p.initialize(session_id, hermes_home=str(home), **kwargs)
    return p, builder


def _messages(cm):
    return [r.getMessage() for r in cm.records]


def _settle(p):
    """Wait until the background writer has finished its queue, then stop it."""
    deadline = time.monotonic() + 10
    while p._write_queue.unfinished_tasks and time.monotonic() < deadline:
        time.sleep(0.005)
    assert not p._write_queue.unfinished_tasks, "the background writer did not finish its queue"
    p._write_stop.set()
    if p._write_worker is not None:
        p._write_worker.join(10)


def _digest(p, **kwargs):
    """What pre_llm_call hands to a first turn whose block Hermes withheld."""
    with patch.object(oracle_plugin, "_memory_block_withheld", return_value=True), \
            patch.object(oracle_plugin, "_TOOLSET_REGISTERED", True), \
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False):
        result = p.pre_llm_call(platform="cli", is_first_turn=True, **kwargs)
    assert isinstance(result, dict), result
    return result["context"]


class _Case(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp(prefix="hom-refused-"))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.addCleanup(self._forget_live_providers)

    @staticmethod
    def _forget_live_providers():
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def refused(self, case, **settings):
        """A provider whose initialize() ended in the refusal of *case*: one
        ERROR, and the pool builder was never reached."""
        _name, mode, setting, kwargs, words = case
        with self.assertLogs(oracle_plugin.logger, level="ERROR") as logs:
            p, builder = _start(mode, setting, home=self.home, **settings, **kwargs)
        self.assertEqual(len(logs.records), 1, _messages(logs))
        builder.assert_not_called()
        self.assertIsNone(p._pool)
        self.assertIn(words, p._init_error)
        return p

    def outage(self, mode="off", **settings):
        """A provider whose scope was bound and whose logon then failed."""
        p, builder = _start(mode, home=self.home, fail=LOGON, **settings)
        builder.assert_called_once()
        self.assertIsNone(p._pool)
        return p

    def assert_nothing_lost(self, p):
        health = p.health()
        self.assertEqual((health["write_drops"], health["write_failures"]), (ZERO, 0))
        backlog = health["write_backlog"]
        self.assertEqual((backlog["kept"], backlog["not_kept"]), (0, 0))
        self.assertTrue(p._write_queue.empty())
        self.assertIsNone(p._write_worker)
        self.assertFalse(oracle_plugin._backlog_file(self.home).exists())  # type: ignore[union-attr]


class TestARefusedSessionLosesNothing(_Case):
    """#85 point 1, #103 point 1: nothing is queued, logged or counted after
    the refusal, over several turns and to the end of the session."""

    def test_turns_and_the_session_note_are_neither_logged_nor_counted(self):
        for case in REFUSED:
            with self.subTest(case[0]):
                p = self.refused(case)
                with patch.object(p, "_insert") as insert, \
                        self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                    for n in range(3):
                        p.sync_turn(f"{USER} ({n})", "noted", session_id=SESSION)
                    p.on_session_end(MESSAGES)
                    p.shutdown()
                insert.assert_not_called()
                self.assert_nothing_lost(p)

    def test_no_tool_reply_carries_the_write_loss_note(self):
        for case in REFUSED:
            with self.subTest(case[0]):
                p = self.refused(case)
                for n in range(3):
                    p.sync_turn(f"{USER} ({n})", "noted", session_id=SESSION)
                p.on_session_end(MESSAGES)
                for tool in sorted(oracle_plugin.OracleMemoryProvider._TOOL_HANDLERS):
                    reply = json.loads(p.handle_tool_call(tool, {"query": "x", "content": "x", "memory_id": "m"}))
                    self.assertEqual(list(reply), ["error"], tool)
                    self.assertIn(case[4], reply["error"])

    def test_a_skill_use_row_is_neither_queued_nor_counted(self):
        for case in REFUSED:
            with self.subTest(case[0]):
                p = self.refused(case)
                with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                    p._on_skill_lifecycle_impl(action="used", skill_name="pdf", session_id=SESSION)
                    p._on_skill_lifecycle_impl(action="loaded", skill_name="pdf")
                self.assert_nothing_lost(p)

    def test_a_skill_use_event_of_its_own_session_ends_at_it_without_a_report(self):
        # The hook is bound to one provider of the process. When that one is
        # the refused session's own, and no other provider is live, the event
        # is the session's: skipped, as a user-scoped session's is (#66).
        for case in REFUSED:
            with self.subTest(case[0]):
                p = self.refused(case)
                with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                    p.on_skill_lifecycle(action="used", skill_name="pdf", session_id=SESSION)
                    p.on_skill_lifecycle(action="loaded", skill_name="pdf")  # names no session
                self.assert_nothing_lost(p)

    def test_a_skill_use_event_of_another_session_is_reported_as_before(self):
        # Not this session's row: another session's event that found no
        # provider to write it is a loss, wherever the hook is bound.
        p = self.refused(REFUSED[1])
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_skill_lifecycle(action="used", skill_name="pdf", session_id="sess-other")
        self.assertEqual(
            _messages(cm),
            ["on_skill_lifecycle: dropping used event for skill 'pdf': no usable Oracle provider in this process"],
        )
        self.assertEqual(p.health()["write_drops"], {"background": 0, "lifecycle": 1})

    def test_a_corpus_event_is_reported_as_before(self):
        # The shared skill corpus is the operator's data, not this session's
        # memory: an edit that reaches no writer is still said and counted.
        p = self.refused(REFUSED[1])
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.on_skill_lifecycle(action="edited", skill_name="pdf", session_id=SESSION)
        self.assertEqual(
            _messages(cm),
            ["on_skill_lifecycle: dropping edited event for skill 'pdf': no usable Oracle provider in this process"],
        )
        self.assertEqual(p.health()["write_drops"], {"background": 0, "lifecycle": 1})


class TestMemoryMirrorOfARefusedSession(_Case):
    """Not named in #85 or #103, and held to the same rule here: the entry is
    in the built-in memory file, the session has no Oracle memory to mirror
    it into, and a count would put the write-loss note on a session that
    lost nothing."""

    def test_a_built_in_memory_write_is_neither_logged_nor_counted(self):
        for case in REFUSED:
            with self.subTest(case[0]):
                p = self.refused(case)
                with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                    p.on_memory_write("add", "memory", "the launch date is the tenth")
                    p.on_memory_write("replace", "user", "prefers metric units",
                                      {"previous_content": "prefers imperial units"})
                    p.on_memory_write("remove", "memory", "", {"previous_content": "the launch date is the tenth"})
                self.assert_nothing_lost(p)


class TestAnOutageIsReportedAsBefore(_Case):
    """The other side of the rule: a provider that would have stored the row
    reports every one, whatever the scope mode."""

    OUTAGES = (
        ("off", {}),
        ("auto", {"platform": "cli"}),
        ("required", {"platform": "cli"}),
        ("auto", {"platform": "telegram"}),
    )

    def test_a_failed_logon_reports_every_turn_and_the_note(self):
        for mode, kwargs in self.OUTAGES:
            with self.subTest(mode=mode, kwargs=kwargs):
                shutil.rmtree(self.home, True)
                p = self.outage(mode, **kwargs)
                with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
                    for n in range(3):
                        p.sync_turn(f"{USER} ({n})", "noted", session_id=SESSION)
                    p.on_session_end(MESSAGES)
                msgs = _messages(cm)
                dropped = [m for m in msgs if m.startswith("oracle background insert dropped: provider not initialized")]
                self.assertEqual([m.split("kind=")[1].split()[0] for m in dropped],
                                 ["turn", "turn", "turn", "session_end"])
                self.assertEqual(len([m for m in msgs if m.startswith("oracle write loss at session end")]), 1)
                self.assertEqual(len(msgs), 5)
                self.assertEqual(p.health()["write_drops"], {"background": 4, "lifecycle": 0})
                reply = json.loads(p.handle_tool_call("oracle_get", {"memory_id": "m"}))
                self.assertEqual(list(reply), ["error", "write_loss"])

    def test_missing_credentials_report_every_turn(self):
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            p, builder = _start("required", home=self.home, password="", platform="cli")
        builder.assert_not_called()
        self.assertEqual(p._init_error, "OCI_DB_PASSWORD or OCI_DB_DSN missing")
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            for n in range(3):
                p.sync_turn(f"{USER} ({n})", "noted", session_id=SESSION)
        self.assertEqual(len(_messages(cm)), 3)
        self.assertEqual(p.health()["write_drops"]["background"], 3)

    def test_a_refused_provider_whose_next_start_fails_reports_from_then_on(self):
        # Hermes can initialize one instance again. What it was before does
        # not make it quiet: the second start bound a scope and lost its logon.
        p = self.refused(REFUSED[4])
        p.sync_turn(USER, "noted", session_id=SESSION)
        _start("required", home=self.home, provider=p, session_id="sess-10", fail=LOGON, platform="cli")
        self.assertEqual((p._scope_id, p._pool), ("global", None))
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            p.sync_turn(USER, "noted", session_id="sess-10")
            p.on_memory_write("add", "memory", "the launch date is the tenth")
        self.assertEqual(len(_messages(cm)), 2)
        self.assertTrue(_messages(cm)[0].startswith("oracle background insert dropped: provider not initialized"))
        self.assertTrue(_messages(cm)[1].startswith("oracle memory mirror dropped: provider not initialized"))
        self.assertEqual(p.health()["write_drops"], {"background": 2, "lifecycle": 0})
        self.assertEqual(p.health()["scope"], "global")
        self.assertEqual(
            p.system_prompt_block(), f"# Oracle 26ai Memory\nUnavailable ({LOGON}). {OUTAGE}")

    def test_a_refused_provider_whose_next_start_works_stores_its_turns(self):
        p = self.refused(REFUSED[4])
        p.sync_turn(USER, "noted", session_id=SESSION)
        _start("required", home=self.home, provider=p, session_id="sess-10", pool=MagicMock(), platform="cli")
        with patch.object(p, "_insert") as insert, self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            p.sync_turn(USER, "noted", session_id="sess-10")
            _settle(p)
        insert.assert_called_once()
        self.assertEqual(insert.call_args.kwargs["session_id"], "sess-10")
        self.assertEqual(p.health()["write_drops"], ZERO)
        self.assertEqual(p.health()["scope"], "global")


class TestPromptOfARefusedSession(_Case):
    """#103 points 2 and 3: the block ends with a sentence that is true for
    the session, in both rule sets, and carries no failed-read line."""

    def test_the_block_does_not_tell_the_session_to_wait(self):
        for case in REFUSED:
            with self.subTest(case[0]):
                p = self.refused(case)
                block = p.system_prompt_block()
                self.assertEqual(block, f"# Oracle 26ai Memory\nUnavailable ({p._init_error}). {NO_MEMORY}")
                self.assertNotIn("reachable", block)

    def test_under_oracle_only_the_block_has_one_sentence_and_no_failed_read(self):
        for case in REFUSED:
            with self.subTest(case[0]):
                p = self.refused(case, rules="oracle_only")
                with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                    block = p.system_prompt_block()
                    self.assertEqual(p.system_prompt_block(), block)  # the same on every turn
                self.assertEqual(block, f"# Oracle 26ai Memory\nUnavailable ({p._init_error}). {ORACLE_ONLY}")
                self.assertNotIn("Standing instructions", block)

    def test_the_first_turn_digest_has_no_failed_read_line_either(self):
        for case in REFUSED:
            with self.subTest(case[0]):
                p = self.refused(case, rules="oracle_only")
                with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                    context = _digest(p, session_id=SESSION)
                self.assertNotIn("Standing instructions", context)
                self.assertNotIn("could not be read", context)

    def test_an_outage_still_says_until_it_is_reachable(self):
        p = self.outage()
        self.assertEqual(p.system_prompt_block(), f"# Oracle 26ai Memory\nUnavailable ({LOGON}). {OUTAGE}")

    def test_an_outage_under_oracle_only_keeps_the_failed_read_line_and_its_warning(self):
        p = self.outage(rules="oracle_only")
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            block = p.system_prompt_block()
        unread = oracle_plugin._STANDING_UNREAD.format(why="no database connection")
        self.assertEqual(block, f"# Oracle 26ai Memory\nUnavailable ({LOGON}). {ORACLE_ONLY}\n{unread}")
        self.assertEqual(len(_messages(cm)), 1)
        self.assertTrue(_messages(cm)[0].startswith("oracle standing instructions not read (no pool): "))


class TestHealthOfARefusedSession(_Case):
    """#103 point 4: health() tells a refused provider from scoping off, and
    agrees with init_error."""

    def test_scope_reads_refused(self):
        for case in REFUSED:
            with self.subTest(case[0]):
                health = self.refused(case).health()
                self.assertEqual(health["scope"], "refused")
                self.assertIn(case[4], health["init_error"])
                self.assertFalse(health["pool"])

    def test_the_other_values_are_as_before(self):
        never = oracle_plugin.OracleMemoryProvider()  # never initialized
        never._hermes_home = self.home
        self.assertEqual(never.health()["scope"], "off")
        self.assertEqual(self.outage("off").health()["scope"], "off")
        self.assertEqual(self.outage("auto", platform="cli").health()["scope"], "global")
        self.assertEqual(self.outage("required", platform="telegram", user_id="42").health()["scope"], "user")
        started, _ = _start("off", home=self.home, pool=MagicMock())
        self.assertEqual(started.health()["scope"], "off")
        again = self.refused(REFUSED[1])
        _start("auto", home=self.home, provider=again, fail=LOGON, platform="cli")
        self.assertEqual(again.health()["scope"], "global")


class TestReadme(unittest.TestCase):
    """The README says what a refusal does to the counts and to health()."""

    @classmethod
    def setUpClass(cls):
        with open(os.path.join(root_dir, "README.md"), encoding="utf-8") as fh:
            cls.readme = fh.read()

    def test_write_failures_says_a_refused_session_counts_nothing(self):
        section = self.readme.split("### Write failures\n", 1)[1].split("\n#", 1)[0]
        bullets = [line for line in section.splitlines() if line.startswith("- ") and "refused" in line]
        self.assertEqual(len(bullets), 1, bullets)
        self.assertIn("counts nothing", bullets[0])
        self.assertIn("no memory", bullets[0])

    def test_the_scope_value_of_health_is_listed(self):
        self.assertTrue('`health()["scope"]` is `refused`' in self.readme, "the README does not name the value")


if __name__ == "__main__":
    unittest.main()
