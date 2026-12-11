"""Cron runs get memory only when the schedule started them (#117).

The build's first step measured what Hermes records for a cron run at v1.0.0,
v0.23.6 and v0.21.6. `cron.execution_identity.current_cron_execution()`
is bound when the provider's initialize() runs:

    case  how the run started                         source     scheduled_instant
    A     the scheduler's tick                        builtin    a timestamp
    B     a signed webhook delivery with cron_job     direct     None
    C     `hermes cron run <job>`                     direct     None
    D     POST /api/jobs/<id>/run with a prompt       builtin    None

D is why the rule reads both fields: that endpoint only marks the job due and
the tick fires it, so `source` alone would serve it.

The rule: a session on the `cron` platform is served when no record is bound
(Hermes without the API), and when source == "builtin" and scheduled_instant is
a non-empty string; every other record refuses it with one fixed sentence. A
setting, off by default, serves unscheduled cron runs as before. The no-memory
list still wins when it names `cron`. No database: pools are mocks.
"""

import json
import os
import re
import sys
import tempfile
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402

SETTING = "HERMES_ORACLE_CRON_UNSCHEDULED_MEMORY"
SID = "cron-SESSMARK-1"
SLOT = "2026-12-10T02:40:23.050037+00:00"
# The one sentence a refused cron run is answered with. Fixed words, no
# session, route or payload; it names the setting that serves such runs.
SENTENCE = (
    "Oracle memory is off for this cron run: Hermes's built-in scheduler did not start it from the schedule, "
    "so nothing is recalled, stored or searched for it or the agents it starts "
    f"({SETTING} serves such runs), and only the operator can change that."
)
# The sentence the no-memory list answers with for a platform it names. When both
# would refuse, the list's wins and this rule is not read at all.
LIST_SENTENCE = (
    "Oracle memory is off here: platform 'cron' is on the plugin's no-memory list "
    "(HERMES_ORACLE_NO_MEMORY_PLATFORMS), so nothing is recalled, stored or searched for its "
    "sessions or the agents they start, and only the operator can change that."
)


class Record:
    """The fields of Hermes's CronExecution the rule reads."""

    def __init__(self, source, scheduled_instant):
        self.source = source
        self.scheduled_instant = scheduled_instant


@contextmanager
def cron_api(record):
    """Hermes with cron.execution_identity, returning *record* (None for no
    run, an Exception instance for a read that raises)."""
    pkg = types.ModuleType("cron")
    pkg.__path__ = []
    mod = types.ModuleType("cron.execution_identity")
    if isinstance(record, Exception):

        def call():
            raise record

        mod.current_cron_execution = call
    else:
        mod.current_cron_execution = lambda: record
    with patch.dict(sys.modules, {"cron": pkg, "cron.execution_identity": mod}):
        yield


@contextmanager
def cron_api_missing():
    """A Hermes version without cron.execution_identity: the import must fail."""
    with patch.dict(sys.modules, {"cron": None, "cron.execution_identity": None}):
        yield


def settings(**more):
    """The profile's settings as the provider reads them: database placeholders
    and the settings under test."""
    secrets = {
        "OCI_DB_PASSWORD": "pw",
        "OCI_DB_DSN": "db_low",
        "OCI_DB_USER": "MEM",
        **more,
    }
    patcher = patch.object(
        oracle_plugin, "get_secret", side_effect=lambda n, d=None: secrets.get(n, d)
    )
    return patcher


def start(
    home, session_id=SID, platform="cron", setting=None, no_memory=None, **kwargs
):
    """initialize() with the pool build replaced. Returns (provider, pool_build)."""
    p = oracle_plugin.OracleMemoryProvider()

    def build(_password, fingerprint, *_a, **_k):
        p._pool, p._pool_ref = MagicMock(), None
        p._initialized, p._pool_fingerprint, p._init_error = True, fingerprint, ""
        p._write_stop.clear()
        oracle_plugin._register_live_provider(p)

    more = {}
    if setting is not None:
        more[SETTING] = setting
    if no_memory is not None:
        more["HERMES_ORACLE_NO_MEMORY_PLATFORMS"] = no_memory
    kwargs.setdefault("hermes_home", str(home))
    kwargs.setdefault("agent_context", "cron")
    with (
        settings(**more),
        patch.object(p, "_initialize_pool_locked", side_effect=build) as pool_build,
    ):
        p.initialize(session_id, platform=platform, **kwargs)
    return p, pool_build


def reset_process_state():
    with oracle_plugin._LIVE_PROVIDERS_LOCK:
        oracle_plugin._LIVE_PROVIDERS.clear()
    oracle_plugin._reset_registration_state()
    getattr(oracle_plugin, "_reset_no_memory_state", lambda: None)()


class _Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        reset_process_state()
        self.addCleanup(reset_process_state)

    def served(self, record, session_id=SID):
        with cron_api(record):
            p, pool_build = start(self.home, session_id)
        pool_build.assert_called_once()
        self.assertEqual(p._no_memory, "")
        self.assertFalse(p._refused)
        return p

    def refused(self, record, session_id=SID):
        with cron_api(record):
            p, pool_build = start(self.home, session_id)
        pool_build.assert_not_called()
        self.assertEqual(p._no_memory, SENTENCE)
        self.assertTrue(p._refused)
        self.assertEqual(oracle_plugin._no_memory_known(session_id), SENTENCE)
        self.assertIn(SENTENCE, p.system_prompt_block())
        reply = oracle_plugin._make_registry_tool_handler("oracle_search")(
            {"query": "PAYLOADMARK"}, session_id=session_id
        )
        self.assertEqual(json.loads(reply), {"error": SENTENCE})
        self.assertFalse(
            (self.home / "oracle_backlog").exists(), "a local store was created"
        )
        return p


class TestTheFourMeasuredCases(_Case):
    """The record shapes step 1 measured, at the provider level."""

    def test_case_a_the_schedulers_tick_is_served(self):
        self.served(Record("builtin", SLOT))

    def test_case_b_a_webhook_delivery_is_refused(self):
        self.refused(Record("direct", None))

    def test_case_d_an_api_manual_run_is_refused_because_the_tick_fires_it(self):
        # source is builtin here; scheduled_instant is what tells it apart
        self.refused(Record("builtin", None))

    def test_no_record_bound_is_served_as_before(self):
        self.served(None)

    def test_a_hermes_without_the_api_is_served_as_before(self):
        with cron_api_missing():
            p, pool_build = start(self.home)
        pool_build.assert_called_once()
        self.assertEqual(p._no_memory, "")

    def test_the_rule_reads_the_cron_platform_only(self):
        # the same refusing record on another platform changes nothing
        with cron_api(Record("direct", None)):
            p, pool_build = start(self.home, platform="telegram", user_id="42")
        pool_build.assert_called_once()
        self.assertEqual(p._no_memory, "")


class TestTheSetting(_Case):
    """HERMES_ORACLE_CRON_UNSCHEDULED_MEMORY serves unscheduled runs as before;
    it is off by default, and a value that is not one of its on-words leaves
    the rule on."""

    def test_case_c_a_manual_run_without_a_prompt_is_refused(self):
        with cron_api(Record("direct", None)):
            p, pool_build = start(self.home)
        pool_build.assert_not_called()
        self.assertEqual(p._no_memory, SENTENCE)

    def test_the_setting_serves_unscheduled_runs(self):
        # the last record is a run another scheduler provider fired for its
        # slot: the setting serves that install's runs too, slot or no slot
        for record in (
            Record("direct", None),
            Record("builtin", None),
            Record("", SLOT),
            Record("chronos", SLOT),
        ):
            with self.subTest(record=(record.source, record.scheduled_instant)):
                reset_process_state()
                with cron_api(record):
                    p, pool_build = start(
                        self.home,
                        session_id=f"s-{record.source or 'empty'}",
                        setting="1",
                    )
                pool_build.assert_called_once()
                self.assertEqual(p._no_memory, "")
                self.assertFalse(p._refused)

    def test_the_setting_is_off_by_default(self):
        with cron_api(Record("direct", None)):
            p, pool_build = start(self.home)
        pool_build.assert_not_called()
        self.assertEqual(p._no_memory, SENTENCE)

    def test_every_on_word_of_the_setting_serves_and_anything_else_does_not(self):
        for value in ("1", "true", "TRUE", " yes ", "on", "On"):
            with self.subTest(value=value):
                reset_process_state()
                with cron_api(Record("direct", None)):
                    p, pool_build = start(self.home, setting=value)
                pool_build.assert_called_once()
                self.assertEqual(p._no_memory, "")
        for value in ("", "0", "off", "false", "no", "maybe", "2"):
            with self.subTest(value=value):
                reset_process_state()
                with cron_api(Record("direct", None)):
                    p, pool_build = start(self.home, setting=value)
                pool_build.assert_not_called()
                self.assertEqual(p._no_memory, SENTENCE)


class TestTheEdgeCases(_Case):
    def test_an_empty_source_is_refused(self):
        for source in ("", None, "builtin ", "DIRECT"):
            with self.subTest(source=source):
                reset_process_state()
                with cron_api(Record(source, SLOT)):
                    p, pool_build = start(self.home)
                pool_build.assert_not_called()
                self.assertEqual(p._no_memory, SENTENCE)

    def test_a_scheduled_instant_that_is_not_a_non_empty_string_is_refused(self):
        for instant in (None, "", "   ", 0, False):
            with self.subTest(instant=instant):
                reset_process_state()
                with cron_api(Record("builtin", instant)):
                    p, pool_build = start(self.home)
                pool_build.assert_not_called()
                self.assertEqual(p._no_memory, SENTENCE)

    def test_the_no_memory_list_still_wins_when_it_names_cron(self):
        # a scheduled run of a cron platform that the list names: the list's
        # own sentence, not this rule's, and the rule is not read
        with cron_api(Record("builtin", SLOT)):
            p, pool_build = start(self.home, no_memory="cron")
        pool_build.assert_not_called()
        self.assertNotEqual(p._no_memory, SENTENCE)
        self.assertEqual(p._no_memory, LIST_SENTENCE)

    def test_the_no_memory_list_outranks_the_rule_for_an_unscheduled_run(self):
        # both would refuse; the list's sentence is the one the session gets,
        # so an inversion of the two checks cannot pass here
        with cron_api(Record("direct", None)):
            p, pool_build = start(self.home, no_memory="cron")
        pool_build.assert_not_called()
        self.assertNotEqual(p._no_memory, SENTENCE)
        self.assertEqual(p._no_memory, LIST_SENTENCE)
        self.assertEqual(oracle_plugin._no_memory_known(SID), LIST_SENTENCE)

    def test_a_record_that_cannot_be_read_is_served_as_before(self):
        # the guard around the read promises this: a raising current_cron_execution()
        # must not reach out of initialize()
        with cron_api(RuntimeError("the ledger row cannot be read")):
            p, pool_build = start(self.home)
        pool_build.assert_called_once()
        self.assertEqual(p._no_memory, "")
        self.assertFalse(p._refused)

    def test_only_builtin_is_accepted_even_with_a_scheduled_instant(self):
        # pins the whitelist: a scheduler provider's name is refused too, the
        # one Hermes ships and one it does not
        for source in ("direct", "chronos", "kairos"):
            with self.subTest(source=source):
                reset_process_state()
                self.refused(Record(source, SLOT), session_id=f"w-{source}")

    def test_a_child_of_a_refused_run_is_refused(self):
        with cron_api(Record("direct", None)):
            parent, parent_build = start(self.home)
        parent_build.assert_not_called()
        self.assertEqual(parent._no_memory, SENTENCE)
        # a delegated child arrives with the parent's id and, in its own
        # thread, may have no record of its own
        with cron_api(None):
            child, child_build = start(
                self.home,
                session_id="cron-child-1",
                parent_session_id=SID,
                agent_context="subagent",
            )
        child_build.assert_not_called()
        self.assertEqual(child._no_memory, SENTENCE)
        self.assertEqual(oracle_plugin._no_memory_known("cron-child-1"), SENTENCE)
        # and the announcement Hermes sends before the child starts is enough
        oracle_plugin._on_subagent_start(
            {"child_session_id": "cron-child-2", "parent_session_id": SID}
        )
        self.assertEqual(oracle_plugin._no_memory_known("cron-child-2"), SENTENCE)

    def test_a_child_of_a_scheduled_run_is_served(self):
        with cron_api(Record("builtin", SLOT)):
            parent, parent_build = start(self.home)
        parent_build.assert_called_once()
        with cron_api(None):
            child, child_build = start(
                self.home,
                session_id="cron-child-3",
                parent_session_id=SID,
                agent_context="subagent",
            )
        child_build.assert_called_once()
        self.assertEqual(child._no_memory, "")


class TestTheDocumentedSentence(unittest.TestCase):
    """A refused run is told one fixed sentence, and it lives in three places:
    the plugin's constant, this file's SENTENCE and the quote in README. The
    quote is what an operator reads, so it is compared with the value the
    provider builds -- round 2 had to change all three by hand."""

    def test_the_readme_quote_is_the_sentence_the_provider_gives(self):
        readme = Path(__file__).resolve().parent.parent / "README.md"
        text = readme.read_text(encoding="utf-8")
        start = text.index("### Cron runs")
        nxt = text.find("\n## ", start)
        section = text[start:] if nxt == -1 else text[start:nxt]
        blocks = re.findall(r"```text\n(.*?)```", section, flags=re.S)
        self.assertEqual(
            len(blocks),
            1,
            f"{readme.name}: expected one fenced block under '### Cron runs', found {len(blocks)}",
        )
        quoted = blocks[0].strip()
        given = oracle_plugin._CRON_REFUSAL
        self.assertEqual(
            quoted,
            given,
            f"{readme.name} quotes {quoted!r} but the provider gives {given!r}",
        )
