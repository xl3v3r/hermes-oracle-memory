"""No memory for a session of a platform on the plugin's no-memory list.

Hermes gives the sessions of some platforms no `memory` toolset, because what
they are sent is third-party content. The plugin follows that: a session of a
platform on the list (`webhook` and `msgraph_webhook` by default,
HERMES_ORACLE_NO_MEMORY_PLATFORMS to change it) gets no recall, no capture, no
standing instructions and no oracle_* tool that works, and nothing of it is
handed to another provider of the process. No database: pools are mocks.
"""

import json
import os
import sys
import tempfile
import threading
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

SETTING = "HERMES_ORACLE_NO_MEMORY_PLATFORMS"
DEFAULT = ("webhook", "msgraph_webhook")
HEADING = "# Oracle 26ai Memory\n"


def refused(platform):
    """The one sentence a session of *platform* is refused with."""
    return (
        f"Oracle memory is off here: platform '{platform}' is on the plugin's no-memory list "
        f"({SETTING}), so nothing is recalled, stored or searched for its sessions or the agents they "
        "start, and only the operator can change that."
    )


def invalid(why):
    """The one sentence every session is refused with while the setting is not valid."""
    return (
        f"Oracle memory is off for every session: {SETTING} is not valid ({why}), so nothing is recalled, "
        "stored or searched until the operator corrects it."
    )


UNKNOWN = (
    "Oracle memory is off for this call: this process no longer keeps track of every session it refused "
    f"under the plugin's no-memory list ({SETTING}), and this session has no memory provider of "
    "its own and is not known as the sub-agent of a session that has one. Restarting Hermes ends this."
)


def not_known(action, skill="pdf"):
    """The line for a skill event that is not stored because its session is not known to be a served one."""
    return (
        f"on_skill_lifecycle: dropping {action} event for skill '{skill}': this process no longer keeps track of "
        f"every session it refused under the plugin's no-memory list ({SETTING}) and the session of this event is "
        "not known to be a served one; restarting Hermes ends this"
    )


NO_PLATFORM = "it names no platform; write none for an empty list"
NONE_AND_NAMES = "none cannot stand beside platform names"


def bad_entry(position):
    return f"entry {position} is not a platform name (letters, digits, '_' and '-')"


# What a session carries. None of it may show in a text of the refusal.
MARKERS = ("PAYLOADMARK", "ROUTEMARK", "KEYMARK", "USERMARK", "CHATMARK", "SESSMARK")
SID = "SESSMARK-1"
PAYLOAD = "PAYLOADMARK please remember that the deploy window is Tuesday afternoon"
TOOL_NAMES = [schema["name"] for schema in oracle_plugin.TOOL_SCHEMAS]
TOOL_ARGS = {
    "oracle_search": {"query": PAYLOAD},
    "oracle_add": {"content": PAYLOAD},
    "oracle_update": {"memory_id": "fact_1", "content": PAYLOAD},
    "oracle_get": {"memory_id": "fact_1"},
    "oracle_delete": {"memory_id": "fact_1"},
    "oracle_chunk": {"content": PAYLOAD},
    "oracle_sync_skills": {},
    "oracle_load_skill": {"action": "search", "query": PAYLOAD},
}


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


@contextmanager
def _null():
    yield


@contextmanager
def scheduled_cron():
    """The record Hermes binds for a cron run the schedule started (#117).

    This file is about platforms, not about how a run started: the `cron`
    rows of the tables below keep their meaning -- a session of a platform
    that is not on the no-memory list is served -- with the record such a run
    has. The rule itself is tested in tests/test_cron_schedule_only.py."""
    pkg = types.ModuleType("cron")
    pkg.__path__ = []
    mod = types.ModuleType("cron.execution_identity")
    mod.current_cron_execution = lambda: types.SimpleNamespace(
        source="builtin", scheduled_instant="2026-12-10T02:40:23.050037+00:00"
    )
    with patch.dict(sys.modules, {"cron": pkg, "cron.execution_identity": mod}):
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
    cron = scheduled_cron() if kwargs.get("platform") == "cron" else _null()
    with (
        cron,
        settings(no_memory, mode, **(more or {})),
        patch.object(p, "_initialize_pool_locked", side_effect=build) as pool_build,
    ):
        p.initialize(session_id, **kwargs)
    return p, pool_build


def is_live(p):
    with oracle_plugin._LIVE_PROVIDERS_LOCK:
        return p in oracle_plugin._LIVE_PROVIDERS


def messages(cm):
    return [record.getMessage() for record in cm.records]


def reset_process_state():
    with oracle_plugin._LIVE_PROVIDERS_LOCK:
        oracle_plugin._LIVE_PROVIDERS.clear()
    oracle_plugin._reset_registration_state()
    # absent on the commit before this change, where TestOtherPlatformsUnchanged runs too
    getattr(oracle_plugin, "_reset_no_memory_state", lambda: None)()


class _Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        reset_process_state()
        self.addCleanup(reset_process_state)

    def webhook(self, session_id=SID, platform="webhook", **over):
        """A provider refused for its platform; the line of the refusal is taken here."""
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p, pool_build = start(
                self.home, session_id, **session_kwargs(self.home, platform), **over
            )
        pool_build.assert_not_called()
        return p

    def healthy(self, session_id="tg-1", platform="telegram", **over):
        """A second provider of the same process that serves its session: scope off, pool open."""
        p, pool_build = start(
            self.home, session_id, platform=platform, user_id="42", **over
        )
        pool_build.assert_called_once()
        self.assertTrue(is_live(p))
        return p

    def registry_call(self, name, session_id, args=None):
        handler = oracle_plugin._make_registry_tool_handler(name)
        with settings():
            return handler(
                dict(TOOL_ARGS[name] if args is None else args), session_id=session_id
            )

    def assertRefusal(self, reply, sentence):
        self.assertEqual(json.loads(reply), {"error": sentence})

    def assertStoreUntouched(self):
        self.assertFalse(
            (self.home / "oracle_backlog").exists(), "a local store was created"
        )


# --------------------------------------------------------------------------
# the list and the setting
# --------------------------------------------------------------------------


class TestTheList(unittest.TestCase):
    """HERMES_ORACLE_NO_MEMORY_PLATFORMS: platform names separated by commas
    replace the default list; the word none empties it. Entries are compared
    in lower case, blanks around an entry and empty entries are dropped, a
    repeated name counts once. Anything else is not valid."""

    def listing(self, value):
        with settings(value):
            return oracle_plugin._no_memory_list()

    def test_the_default_list(self):
        self.assertEqual(oracle_plugin._NO_MEMORY_DEFAULT, DEFAULT)
        self.assertEqual(oracle_plugin._NO_MEMORY_SESSIONS_MAX, 50000)
        self.assertFalse(oracle_plugin._NO_MEMORY_FORGOT)
        self.assertEqual(oracle_plugin._NO_MEMORY_SETTING, SETTING)
        self.assertEqual(self.listing(None), (DEFAULT, "", False))

    def test_a_blank_value_is_no_value(self):
        for value in ("", "   ", "\t"):
            with self.subTest(value=value):
                self.assertEqual(self.listing(value), (DEFAULT, "", False))

    def test_the_process_environment_is_read_too(self):
        with settings(), patch.dict(os.environ, {SETTING: "email"}):
            self.assertEqual(oracle_plugin._no_memory_list(), (("email",), "", True))

    def test_none_empties_the_list(self):
        for value in ("none", "NONE", " None ", "none,", ",none", "none,none"):
            with self.subTest(value=value):
                self.assertEqual(self.listing(value), ((), "", True))

    def test_the_list_replaces_the_default(self):
        self.assertEqual(self.listing("email"), (("email",), "", True))
        self.assertEqual(
            self.listing("webhook,msgraph_webhook,email"),
            (("webhook", "msgraph_webhook", "email"), "", True),
        )

    def test_how_entries_are_normalised(self):
        # lower case, blanks around an entry dropped, empty entries dropped, a repeated name once, order kept
        self.assertEqual(
            self.listing("  WebHook , ,EMAIL,webhook,,Api_Server ,my-platform2,"),
            (("webhook", "email", "api_server", "my-platform2"), "", True),
        )

    def test_values_that_are_not_valid(self):
        cases = (
            (",", NO_PLATFORM),
            (" , ,", NO_PLATFORM),
            ("none,webhook", NONE_AND_NAMES),
            ("webhook, NONE", NONE_AND_NAMES),
            ("web hook", bad_entry(1)),
            ("webhook,*", bad_entry(2)),
            ("webhook,,email,tele gram", bad_entry(3)),  # empty entries are not counted
            ("webhook;email", bad_entry(1)),
            ("all!", bad_entry(1)),
            ("-webhook", bad_entry(1)),
            ("webhook,_x", bad_entry(2)),
            ("webhook," + "a" * 65, bad_entry(2)),
            ("wébhook", bad_entry(1)),
        )
        for value, why in cases:
            with self.subTest(value=value):
                self.assertEqual(self.listing(value), ((), why, True))
        self.assertEqual(self.listing("a" * 64), (("a" * 64,), "", True))

    def test_the_reason_of_an_invalid_value_never_repeats_the_value(self):
        for value in ("SECRETVALUE one", "webhook,SECRET VALUE", "none,SECRETVALUE"):
            _, why, _ = self.listing(value)
            self.assertTrue(why)
            self.assertNotIn("SECRET", why.upper().replace("NONE", ""))

    def test_the_refusal_of_a_platform(self):
        with settings():
            for platform in DEFAULT:
                self.assertEqual(
                    oracle_plugin._no_memory_refusal(platform), refused(platform)
                )
            # the platform Hermes passes is compared as an entry is
            self.assertEqual(
                oracle_plugin._no_memory_refusal("  WebHook "), refused("webhook")
            )
            for platform in (
                "telegram",
                "cli",
                "api_server",
                "subagent",
                "cron",
                "webhooks",
                "",
                None,
                7,
                True,
            ):
                self.assertEqual(
                    oracle_plugin._no_memory_refusal(platform), "", platform
                )
            # one object for a platform's sentence: every refused session that is kept refers to it
            self.assertIs(
                oracle_plugin._no_memory_refusal("webhook"),
                oracle_plugin._no_memory_refusal("webhook"),
            )
        with settings("none"):
            for platform in (*DEFAULT, "telegram"):
                self.assertEqual(oracle_plugin._no_memory_refusal(platform), "")
        with settings("email"):
            self.assertEqual(
                oracle_plugin._no_memory_refusal("email"), refused("email")
            )
            self.assertEqual(oracle_plugin._no_memory_refusal("webhook"), "")

    def test_an_invalid_value_refuses_every_platform(self):
        with settings("web hook"):
            for platform in (
                "webhook",
                "msgraph_webhook",
                "telegram",
                "cli",
                "cron",
                "subagent",
                "",
                None,
            ):
                self.assertEqual(
                    oracle_plugin._no_memory_refusal(platform),
                    invalid(bad_entry(1)),
                    platform,
                )
            self.assertIs(
                oracle_plugin._no_memory_refusal("cli"),
                oracle_plugin._no_memory_refusal("tui"),
            )

    def test_the_reset_the_tests_use(self):
        self.addCleanup(reset_process_state)
        with patch.object(oracle_plugin, "_NO_MEMORY_SESSIONS_MAX", 1):
            with self.assertLogs(oracle_plugin.logger, level="ERROR"):
                oracle_plugin._no_memory_note("s-1", refused("webhook"))
                oracle_plugin._no_memory_note("s-2", refused("webhook"))
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            oracle_plugin._NO_MEMORY_SERVED["c-1"] = None
        self.assertTrue(oracle_plugin._no_memory_once("a line"))
        self.assertTrue(oracle_plugin._NO_MEMORY_FORGOT)
        oracle_plugin._reset_no_memory_state()
        self.assertEqual(
            (
                dict(oracle_plugin._NO_MEMORY_SESSIONS),
                dict(oracle_plugin._NO_MEMORY_SERVED),
                set(oracle_plugin._NO_MEMORY_LOGGED),
                oracle_plugin._NO_MEMORY_FORGOT,
            ),
            ({}, {}, set(), False),
        )


# --------------------------------------------------------------------------
# initialize(): the refusal
# --------------------------------------------------------------------------


class TestRefusedAtStart(_Case):
    def assertRefused(self, p, pool_build, sentence):
        pool_build.assert_not_called()
        self.assertIsNone(p._pool)
        self.assertFalse(p._initialized)
        self.assertFalse(is_live(p))
        self.assertEqual(p._init_error, sentence)
        self.assertEqual(p._no_memory, sentence)
        health = p.health()
        self.assertEqual(health["init_error"], sentence)
        self.assertEqual(
            (health["pool"], health["scope"]), (False, "refused")
        )  # not "off": scoping is not off (#103)
        self.assertEqual(p.system_prompt_block(), HEADING + sentence)
        self.assertFalse(p._backlog_scope_known())

    def test_the_default_list_in_every_scope_mode(self):
        # off, auto, required, and a mode that is not one: the list is decided before the scope rules
        for platform in DEFAULT:
            for mode in (None, "off", "auto", "required", "bogus"):
                with self.subTest(platform=platform, mode=mode):
                    reset_process_state()
                    with self.assertLogs(oracle_plugin.logger, level="WARNING"):
                        p, pool_build = start(
                            self.home, mode=mode, **session_kwargs(self.home, platform)
                        )
                    self.assertRefused(p, pool_build, refused(platform))
                    self.assertNotIn("SCOPE_MODE", p._init_error)

    def test_a_webhook_session_without_any_identity(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p, pool_build = start(self.home, mode="required", platform="webhook")
        self.assertRefused(p, pool_build, refused("webhook"))

    def test_a_refused_session_without_an_id_is_not_kept_under_the_empty_id(self):
        # a call that names no session must not be taken for this one
        other, _ = start(self.home, "tg-1", platform="telegram", user_id="42")
        oracle_plugin._REGISTRY_PROVIDER = other
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p, pool_build = start(self.home, "", **session_kwargs(self.home))
        self.assertRefused(p, pool_build, refused("webhook"))
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertEqual(dict(oracle_plugin._NO_MEMORY_SESSIONS), {})
        with patch.object(
            other, "handle_tool_call", return_value='{"rows": []}'
        ) as answered:
            self.assertEqual(self.registry_call("oracle_get", ""), '{"rows": []}')
        answered.assert_called_once()

    def test_the_platform_is_compared_as_an_entry_is(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p, pool_build = start(self.home, platform=" WebHook ")
        self.assertRefused(p, pool_build, refused("webhook"))

    def test_none_gives_these_sessions_memory_as_before(self):
        for platform in DEFAULT:
            for mode, scope in (
                (None, None),
                (
                    "auto",
                    "u:" + session_kwargs(self.home, platform)["gateway_session_key"],
                ),
            ):
                with self.subTest(platform=platform, mode=mode):
                    reset_process_state()
                    with self.assertLogs(
                        oracle_plugin.logger, level="WARNING"
                    ):  # the list lacks the defaults
                        p, pool_build = start(
                            self.home,
                            no_memory="none",
                            mode=mode,
                            **session_kwargs(self.home, platform),
                        )
                    pool_build.assert_called_once()
                    self.assertTrue(is_live(p))
                    self.assertEqual(
                        (p._init_error, p._no_memory, p._scope_id), ("", "", scope)
                    )
                    self.assertTrue(
                        p.system_prompt_block().startswith(
                            "# Oracle 26ai Memory (Primary Store)"
                        )
                    )

    def test_one_more_platform(self):
        value = "webhook,msgraph_webhook,email"
        for platform in ("email", *DEFAULT):
            with self.subTest(platform=platform):
                reset_process_state()
                with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
                    p, pool_build = start(
                        self.home,
                        no_memory=value,
                        **session_kwargs(self.home, platform),
                    )
                self.assertRefused(p, pool_build, refused(platform))
                self.assertEqual(
                    len(cm.records), 1, messages(cm)
                )  # no line about a default taken off the list
        p, pool_build = start(
            self.home, "tg-1", no_memory=value, platform="telegram", user_id="42"
        )
        pool_build.assert_called_once()
        self.assertEqual(p._no_memory, "")

    def test_an_invalid_value_refuses_every_session_and_says_so(self):
        sentence = invalid(bad_entry(2))
        for platform, mode in (
            ("webhook", None),
            ("telegram", None),
            ("cli", "required"),
            ("cron", "auto"),
            ("api_server", "required"),
            ("subagent", None),
            ("", None),
        ):
            with self.subTest(platform=platform, mode=mode):
                reset_process_state()
                with self.assertLogs(oracle_plugin.logger, level="ERROR") as cm:
                    p, pool_build = start(
                        self.home,
                        no_memory="webhook,tele gram",
                        mode=mode,
                        **session_kwargs(self.home, platform),
                    )
                self.assertRefused(p, pool_build, sentence)
                self.assertEqual(messages(cm), [f"Oracle memory: {sentence}"])

    def test_an_invalid_value_is_an_error_line_for_every_session(self):
        for n in range(3):
            with self.assertLogs(oracle_plugin.logger, level="INFO") as cm:
                start(
                    self.home, f"s-{n}", no_memory="none,webhook", platform="telegram"
                )
            self.assertEqual(
                [(r.levelname, r.getMessage()) for r in cm.records],
                [("ERROR", f"Oracle memory: {invalid(NONE_AND_NAMES)}")],
            )

    def test_one_line_per_process_and_platform(self):
        with self.assertLogs(oracle_plugin.logger, level="INFO") as cm:
            start(self.home, "w-1", **session_kwargs(self.home))
        self.assertEqual(
            [(r.levelname, r.getMessage()) for r in cm.records],
            [
                (
                    "WARNING",
                    f"Oracle memory: {refused('webhook')} This is logged once per process for this platform.",
                )
            ],
        )
        with self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            for n in range(2, 5):
                start(self.home, f"w-{n}", **session_kwargs(self.home))
        with self.assertLogs(oracle_plugin.logger, level="INFO") as cm:
            start(self.home, "m-1", **session_kwargs(self.home, "msgraph_webhook"))
        self.assertEqual(len(cm.records), 1)
        self.assertIn("platform 'msgraph_webhook'", messages(cm)[0])

    def test_a_default_platform_taken_off_the_list_is_one_warning_per_process(self):
        expected = (
            f"Oracle memory: {SETTING} is set and the list in force lacks webhook, msgraph_webhook: sessions of "
            "these platforms get memory because the setting says so. This is logged once per process."
        )
        with self.assertLogs(oracle_plugin.logger, level="INFO") as cm:
            p, pool_build = start(
                self.home, "tg-1", no_memory="email", platform="telegram", user_id="42"
            )
        pool_build.assert_called_once()
        self.assertEqual(
            [(r.levelname, r.getMessage()) for r in cm.records], [("WARNING", expected)]
        )
        with self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            start(
                self.home, "tg-2", no_memory="email", platform="telegram", user_id="43"
            )
            p, pool_build = start(
                self.home, "w-1", no_memory="email", **session_kwargs(self.home)
            )
        pool_build.assert_called_once()  # the webhook session is served: the setting says so
        self.assertEqual(p._no_memory, "")

    def test_the_warning_names_only_the_platforms_that_are_missing(self):
        with self.assertLogs(oracle_plugin.logger, level="INFO") as cm:
            start(
                self.home,
                "tg-1",
                no_memory="webhook,email",
                platform="telegram",
                user_id="42",
            )
        self.assertEqual(len(cm.records), 1)
        self.assertIn(
            "the list in force lacks msgraph_webhook: sessions", messages(cm)[0]
        )
        with self.assertLogs(
            oracle_plugin.logger, level="INFO"
        ) as cm:  # another gap: said once as well
            start(
                self.home, "tg-2", no_memory="none", platform="telegram", user_id="42"
            )
        self.assertIn(
            "the list in force lacks webhook, msgraph_webhook: sessions",
            messages(cm)[0],
        )

    def test_no_warning_without_the_setting_or_with_the_defaults_on_it(self):
        with self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            start(self.home, "tg-1", platform="telegram", user_id="42")
            start(
                self.home,
                "tg-2",
                no_memory="msgraph_webhook, webhook",
                platform="telegram",
                user_id="42",
            )
            start(
                self.home,
                "tg-3",
                no_memory="email,webhook,msgraph_webhook",
                platform="telegram",
                user_id="42",
            )

    def test_an_earlier_pool_of_the_instance_is_retired(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p, _ = start(
                self.home, no_memory="none", mode="auto", **session_kwargs(self.home)
            )
        self.assertTrue(is_live(p))
        self.assertTrue(p._user_scoped())
        pool = p._pool
        with (
            patch.object(oracle_plugin, "_release_pool_ref") as release,
            self.assertLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p, pool_build = start(
                self.home, provider=p, mode="auto", **session_kwargs(self.home)
            )
        self.assertRefused(p, pool_build, refused("webhook"))
        self.assertEqual(release.call_args[0][0], pool)
        # nothing of the earlier scope is left on the instance
        self.assertEqual(
            (p._scope_id, p._scope_key, p._scope_inherited), (None, "", False)
        )
        self.assertFalse(p._user_scoped())

    def test_a_refused_instance_that_is_started_again_for_a_served_platform_serves(
        self,
    ):
        p = self.webhook()
        self.assertRefusal(self.registry_call("oracle_get", SID), refused("webhook"))
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p, pool_build = start(
                self.home, provider=p, no_memory="none", **session_kwargs(self.home)
            )
        pool_build.assert_called_once()
        self.assertEqual((p._no_memory, p._init_error), ("", ""))
        with patch.object(p, "_tool_get", return_value='{"rows": []}') as tool:
            self.assertEqual(
                p.handle_tool_call("oracle_get", {"memory_id": "fact_1"}),
                '{"rows": []}',
            )
            # and the copy of the tools in the plugin's own toolset serves the session again
            self.assertEqual(self.registry_call("oracle_get", SID), '{"rows": []}')
        self.assertEqual(tool.call_count, 2)


# --------------------------------------------------------------------------
# a refused session gets nothing, and nothing of it reaches another provider
# --------------------------------------------------------------------------


class TestARefusedSessionGetsNothing(_Case):
    """Every test runs with a second, healthy provider live in the same
    process (scope off, as the refused one would have been): nothing is
    handed to it and it answers nothing for the refused session."""

    def setUp(self):
        super().setUp()
        self.other = self.healthy(
            agent_identity="default"
        )  # the agent id of the refused one: a mirror is handed over by it
        self.other._tuning = dict(
            self.other._tuning, capture=frozenset({"turn", "session", "skill_usage"})
        )
        self.p = self.webhook()
        self.p._tuning = dict(
            self.p._tuning, capture=frozenset({"turn", "session", "skill_usage"})
        )
        oracle_plugin._REGISTRY_PROVIDER = self.other
        oracle_plugin._TOOLSET_REGISTERED = True
        for name in (
            "_queue_background_insert",
            "_queue_memory_mirror",
            "handle_tool_call",
            "_keep_row",
            "_on_skill_lifecycle_impl",
            "_schedule_skill_lifecycle",
            "_standing_rows",
            "_search",
        ):
            patcher = patch.object(self.other, name)
            setattr(self, "other_" + name.lstrip("_"), patcher.start())
            self.addCleanup(patcher.stop)

    def assertNothingReachedTheOther(self):
        for name in (
            "_queue_background_insert",
            "_queue_memory_mirror",
            "handle_tool_call",
            "_keep_row",
            "_on_skill_lifecycle_impl",
            "_schedule_skill_lifecycle",
            "_standing_rows",
            "_search",
        ):
            getattr(self, "other_" + name.lstrip("_")).assert_not_called()
        self.other._pool.acquire.assert_not_called()

    def assertNothingCounted(self, p):
        health = p.health()
        self.assertEqual(health["write_drops"], {"background": 0, "lifecycle": 0})
        self.assertEqual(health["write_failures"], 0)
        self.assertEqual(
            {k: health["write_backlog"][k] for k in ("kept", "not_kept", "evicted")},
            {"kept": 0, "not_kept": 0, "evicted": 0},
        )
        self.assertEqual(p._write_loss_note(), "")

    def assertNothingQueued(self, p):
        self.assertTrue(p._write_queue.empty())
        self.assertIsNone(p._write_worker)
        self.assertIsNone(p._prefetch_thread)
        self.assertFalse(p._embed_pending)

    def test_recall(self):
        with (
            self.assertNoLogs(oracle_plugin.logger, level="INFO"),
            settings(),
            patch.object(self.p, "_search") as search,
        ):
            self.p.on_turn_start(1, PAYLOAD)
            self.assertEqual(self.p.prefetch(PAYLOAD, session_id=SID), "")
            self.p.queue_prefetch(PAYLOAD, session_id=SID)
            self.assertIsNone(self.p.recall_status())
        search.assert_not_called()
        self.assertNothingQueued(self.p)
        self.assertNothingReachedTheOther()

    def test_capture_of_the_turn_and_of_the_session(self):
        with (
            self.assertNoLogs(oracle_plugin.logger, level="INFO"),
            settings(),
            patch.object(self.p, "_keep_row") as keep,
        ):
            self.p.sync_turn(PAYLOAD, "noted", session_id=SID)
            self.p.sync_turn(PAYLOAD, "noted")
            self.p.on_session_end(
                [
                    {"role": "user", "content": PAYLOAD},
                    {"role": "assistant", "content": "noted"},
                ]
            )
        keep.assert_not_called()
        self.assertNothingQueued(self.p)
        self.assertNothingCounted(self.p)
        self.assertNothingReachedTheOther()
        self.assertStoreUntouched()

    def test_a_row_is_not_handed_over_whatever_state_the_instance_is_in(self):
        # as after a start that got as far as a pool, and after a shutdown
        for initialized, stopped in (
            (True, False),
            (True, True),
            (False, True),
            (False, False),
        ):
            with self.subTest(initialized=initialized, stopped=stopped):
                self.p._initialized = initialized
                self.p._write_stop.set() if stopped else self.p._write_stop.clear()
                with (
                    self.assertNoLogs(oracle_plugin.logger, level="INFO"),
                    settings(),
                    patch.object(self.p, "_keep_row") as keep,
                ):
                    self.p._queue_background_insert(
                        memory_id="turn_1",
                        session_id=SID,
                        role="turn",
                        content=PAYLOAD,
                        target="memory",
                        metadata={"kind": "turn"},
                        embed=False,
                    )
                keep.assert_not_called()
                self.assertNothingQueued(self.p)
                self.assertNothingCounted(self.p)
                self.assertNothingReachedTheOther()
        self.assertStoreUntouched()

    def test_standing_instructions_are_not_read_for_the_block(self):
        self.p._tuning = dict(self.p._tuning, optional_rules=frozenset({"oracle_only"}))
        with (
            self.assertNoLogs(oracle_plugin.logger, level="INFO"),
            settings(),
            patch.object(self.p, "_standing_rows") as rows,
            patch.object(self.p, "_read_standing_section") as read,
        ):
            self.assertEqual(self.p.system_prompt_block(), HEADING + refused("webhook"))
        rows.assert_not_called()
        read.assert_not_called()
        self.assertIsNone(self.p._standing)
        self.assertNothingReachedTheOther()

    def test_no_rules_digest_and_no_standing_instructions_on_the_first_turn(self):
        # Hermes binds the hook to one provider of the process, whichever session the turn belongs to
        for bound in (self.p, self.other):
            bound._tuning = dict(
                bound._tuning, optional_rules=frozenset({"oracle_only"})
            )
            with (
                self.subTest(bound=bound._platform),
                patch.object(
                    oracle_plugin, "_memory_block_withheld", return_value=True
                ),
                patch.object(
                    oracle_plugin, "_oracle_toolset_disabled", return_value=False
                ),
                patch.object(bound, "_standing_for_session") as standing,
                self.assertNoLogs(oracle_plugin.logger, level="INFO"),
                settings(),
            ):
                for first in (True, False):
                    self.assertIsNone(
                        bound.pre_llm_call(
                            platform="webhook",
                            is_first_turn=first,
                            session_id=SID,
                            user_message=PAYLOAD,
                        )
                    )
                    self.assertIsNone(
                        bound.pre_llm_call(
                            {
                                "platform": "webhook",
                                "is_first_turn": first,
                                "session_id": SID,
                            }
                        )
                    )
                standing.assert_not_called()
        self.assertNothingReachedTheOther()

    def test_every_tool_of_the_provider_answers_with_the_sentence(self):
        self.assertEqual(sorted(TOOL_NAMES), sorted(TOOL_ARGS))
        for name in TOOL_NAMES:
            with (
                self.subTest(tool=name),
                patch.object(self.p, self.p._TOOL_HANDLERS[name]) as tool,
                self.assertNoLogs(oracle_plugin.logger, level="INFO"),
                settings(),
            ):
                self.assertRefusal(
                    self.p.handle_tool_call(name, dict(TOOL_ARGS[name])),
                    refused("webhook"),
                )
                self.assertRefusal(
                    self.p.handle_tool_call(
                        name,
                        dict(TOOL_ARGS[name]),
                        caller_gsk="agent:main:webhook:KEYMARK",
                    ),
                    refused("webhook"),
                )
                tool.assert_not_called()
        self.assertRefusal(
            self.p.handle_tool_call("oracle_nothing", {}), refused("webhook")
        )
        self.assertNothingReachedTheOther()

    def test_every_tool_of_the_plugins_toolset_answers_with_the_sentence(self):
        for name in TOOL_NAMES:
            with (
                self.subTest(tool=name),
                self.assertNoLogs(oracle_plugin.logger, level="INFO"),
            ):
                self.assertRefusal(self.registry_call(name, SID), refused("webhook"))
        self.assertNothingReachedTheOther()

    def test_the_tools_stay_listed(self):
        self.assertEqual(
            [s["name"] for s in self.p.get_tool_schemas()],
            [s["name"] for s in self.other.get_tool_schemas()],
        )

    def test_a_skill_event_of_the_session(self):
        # the hook is bound to one provider of the process: the refused one, or another
        for bound in (self.p, self.other):
            for action in (
                "used",
                "loaded",
                "created",
                "edited",
                "patched",
                "installed",
                "restored",
                "archived",
            ):
                with (
                    self.subTest(bound=bound._platform, action=action),
                    patch.object(self.p, "_on_skill_lifecycle_impl") as own,
                    patch.object(bound, "_revive_with_last_config") as revive,
                    self.assertNoLogs(oracle_plugin.logger, level="INFO"),
                    settings(),
                ):
                    bound.on_skill_lifecycle(
                        action=action, skill_name="pdf", session_id=SID
                    )
                    bound.on_skill_lifecycle(
                        {"action": action, "skill_name": "pdf", "session_id": SID}
                    )
                    own.assert_not_called()
                    revive.assert_not_called()
        self.assertNothingReachedTheOther()
        self.assertNothingQueued(self.p)
        self.assertNothingCounted(self.p)
        self.assertNothingCounted(self.other)
        self.assertStoreUntouched()

    def test_a_built_in_memory_write_is_not_mirrored(self):
        for rules in (frozenset(), frozenset({"oracle_only"})):
            self.p._tuning = dict(self.p._tuning, optional_rules=rules)
            with (
                self.subTest(rules=sorted(rules)),
                self.assertNoLogs(oracle_plugin.logger, level="INFO"),
                settings(),
                patch.object(self.p, "_queue_memory_mirror") as mirror,
            ):
                self.p.on_memory_write("add", "memory", PAYLOAD)
                self.p.on_memory_write(
                    "replace",
                    "user",
                    PAYLOAD,
                    {"previous_content": "PAYLOADMARK before"},
                )
                self.p.on_memory_write(
                    "remove", "memory", "", {"previous_content": PAYLOAD}
                )
                mirror.assert_not_called()
        self.assertNothingQueued(self.p)
        self.assertNothingCounted(self.p)
        self.assertNothingReachedTheOther()

    def test_a_mirror_write_is_not_handed_over_whatever_state_the_instance_is_in(self):
        self.assertEqual(self.other._agent_id, self.p._agent_id)
        unit = {
            "action": "add",
            "target": "memory",
            "session_id": SID,
            "host": "h",
            "step": "insert",
            "insert": {"memory_id": "builtin_1", "content": PAYLOAD},
            "delete": None,
        }
        for initialized, stopped in (
            (True, False),
            (True, True),
            (False, True),
            (False, False),
        ):
            with self.subTest(initialized=initialized, stopped=stopped):
                self.p._initialized = initialized
                self.p._write_stop.set() if stopped else self.p._write_stop.clear()
                with self.assertNoLogs(oracle_plugin.logger, level="INFO"), settings():
                    self.p._queue_memory_mirror(dict(unit))
                self.assertNothingQueued(self.p)
                self.assertNothingCounted(self.p)
                self.assertNothingReachedTheOther()

    def test_after_the_provider_has_shut_down(self):
        with self.assertNoLogs(oracle_plugin.logger, level="INFO"), settings():
            self.p.on_session_end([{"role": "user", "content": PAYLOAD}])
            self.p.shutdown()
            self.p.sync_turn(PAYLOAD, "noted", session_id=SID)
            self.p.on_memory_write("add", "memory", PAYLOAD)
            self.assertEqual(self.p.prefetch(PAYLOAD), "")
            self.other.on_skill_lifecycle(
                action="used", skill_name="pdf", session_id=SID
            )
            self.p.on_skill_lifecycle(action="edited", skill_name="pdf", session_id=SID)
            for name in TOOL_NAMES:
                self.assertRefusal(
                    self.p.handle_tool_call(name, dict(TOOL_ARGS[name])),
                    refused("webhook"),
                )
        for name in TOOL_NAMES:
            with self.assertNoLogs(oracle_plugin.logger, level="INFO"):
                self.assertRefusal(self.registry_call(name, SID), refused("webhook"))
        self.assertIsNone(self.p._pool)
        self.assertEqual(self.p.health()["init_error"], refused("webhook"))
        self.assertEqual(self.p.system_prompt_block(), HEADING + refused("webhook"))
        self.assertNothingQueued(self.p)
        self.assertNothingCounted(self.p)
        self.assertNothingReachedTheOther()
        self.assertStoreUntouched()

    def test_a_session_id_the_provider_is_switched_to_is_refused_as_well(self):
        self.p.on_session_switch("SESSMARK-2", parent_session_id=SID)
        self.assertRefusal(
            self.registry_call("oracle_search", "SESSMARK-2"), refused("webhook")
        )
        self.assertRefusal(self.registry_call("oracle_search", SID), refused("webhook"))
        with self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            self.other.on_skill_lifecycle(
                action="used", skill_name="pdf", session_id="SESSMARK-2"
            )
        self.assertNothingReachedTheOther()

    def test_no_line_per_turn_and_none_at_the_end(self):
        with self.assertNoLogs(oracle_plugin.logger, level="INFO"), settings():
            for turn in range(1, 4):
                self.p.on_turn_start(turn, PAYLOAD)
                self.p.prefetch(PAYLOAD, session_id=SID)
                self.other.pre_llm_call(
                    platform="webhook", is_first_turn=turn == 1, session_id=SID
                )
                self.p.handle_tool_call("oracle_search", {"query": PAYLOAD})
                oracle_plugin._make_registry_tool_handler("oracle_add")(
                    {"content": PAYLOAD}, session_id=SID
                )
                self.other.on_skill_lifecycle(
                    action="used", skill_name="pdf", session_id=SID
                )
                self.p.on_memory_write("add", "memory", PAYLOAD)
                self.p.sync_turn(PAYLOAD, "noted", session_id=SID)
                self.p.queue_prefetch(PAYLOAD, session_id=SID)
            self.p.on_session_end([{"role": "user", "content": PAYLOAD}])
            self.p.shutdown()
        self.assertNothingCounted(self.p)
        self.assertNothingReachedTheOther()

    def test_the_texts_carry_nothing_of_the_session(self):
        reset_process_state()
        texts = []
        with self.assertLogs(oracle_plugin.logger, level="DEBUG") as cm:
            p, _ = start(self.home, **session_kwargs(self.home))
            with settings():
                texts.append(p.system_prompt_block())
                texts.append(
                    p.handle_tool_call(
                        "oracle_search", {"query": PAYLOAD}, caller_gsk="KEYMARK"
                    )
                )
                texts.append(
                    oracle_plugin._make_registry_tool_handler("oracle_add")(
                        {"content": PAYLOAD}, session_id=SID
                    )
                )
                texts.append(json.dumps(p.health(), default=str))
                p.sync_turn(PAYLOAD, "noted", session_id=SID)
                p.on_skill_lifecycle(action="used", skill_name="pdf", session_id=SID)
                p.on_session_end([{"role": "user", "content": PAYLOAD}])
                p.shutdown()
        texts.extend(messages(cm))
        self.assertEqual(texts[0], HEADING + refused("webhook"))
        for text in texts:
            for marker in MARKERS:
                self.assertNotIn(marker, text)
        # and the sentence is the same one for another session of the platform
        with self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            q, _ = start(
                self.home,
                "other-session",
                **session_kwargs(
                    self.home,
                    gateway_session_key="agent:main:webhook:other",
                    user_id="webhook:other",
                ),
            )
        self.assertEqual(q._init_error, p._init_error)

    def test_no_revive(self):
        """An instance that once had a pool has a configuration to open one
        again with (the skill-event path does that for a retired instance).
        Refused, it opens none: for an event of its own session, of another
        session and of no session, with no other provider live."""
        reset_process_state()
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p, _ = start(self.home, no_memory="none", **session_kwargs(self.home))
        self.assertTrue(p._dsn and p._user)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p, _ = start(self.home, provider=p, **session_kwargs(self.home))
        self.assertEqual(p._no_memory, refused("webhook"))
        # the events are ones that write a row: a skill that changed, and a use that is captured
        p._tuning = dict(
            p._tuning, capture=frozenset({"turn", "session", "skill_usage"})
        )
        with settings(), patch.object(p, "_initialize_pool_locked") as pool_build:
            self.assertFalse(p._revive_with_last_config())
            for action in ("edited", "used"):
                with self.assertNoLogs(oracle_plugin.logger, level="INFO"):
                    p.on_skill_lifecycle(
                        action=action, skill_name="pdf", session_id=SID
                    )
                for sid in ("tg-9", ""):
                    with (
                        self.subTest(action=action, sid=sid),
                        self.assertLogs(oracle_plugin.logger, level="INFO") as cm,
                    ):
                        p.on_skill_lifecycle(
                            action=action, skill_name="pdf", session_id=sid
                        )
                    self.assertEqual(
                        messages(cm),
                        [
                            f"on_skill_lifecycle: dropping {action} event for skill 'pdf': the provider this event "
                            "reached serves a session without memory and no other provider is live in this process"
                        ],
                    )
        pool_build.assert_not_called()
        self.assertIsNone(p._pool)
        self.assertFalse(is_live(p))
        # the refused provider counts no loss: it writes for nobody
        self.assertNothingCounted(p)
        with self.assertNoLogs(oracle_plugin.logger, level="INFO"), settings():
            p.on_session_end([{"role": "user", "content": PAYLOAD}])
            p.shutdown()
            self.assertRefusal(
                p.handle_tool_call("oracle_get", {"memory_id": "fact_1"}),
                refused("webhook"),
            )

    def test_an_event_of_another_session_still_reaches_a_live_provider(self):
        # the hook is bound to the refused provider; the event is the telegram session's
        with settings():
            self.p.on_skill_lifecycle(
                action="used", skill_name="pdf", session_id="tg-1"
            )
        self.other_on_skill_lifecycle_impl.assert_called_once()

    def test_the_registering_provider_answers_for_nobody_once_it_is_refused(self):
        """A session without a provider of its own is answered by a live
        provider of the process, else by the registering one. A refused
        registering provider is not an answer: its sentence names another
        session's platform."""
        oracle_plugin._REGISTRY_PROVIDER = self.p
        self.other_handle_tool_call.return_value = '{"rows": []}'
        self.assertEqual(
            self.registry_call("oracle_get", "tg-child"), '{"rows": []}'
        )  # the live one
        self.other.shutdown()
        self.other_handle_tool_call.reset_mock()
        reply = json.loads(self.registry_call("oracle_get", "tg-child"))
        self.assertTrue(
            reply["error"].startswith(
                "Oracle memory is not available in this session."
            ),
            reply,
        )
        self.assertNotIn("webhook", reply["error"])
        self.other_handle_tool_call.assert_not_called()


# --------------------------------------------------------------------------
# forks and sub-agents
# --------------------------------------------------------------------------


class TestForksAndSubAgents(_Case):
    def setUp(self):
        super().setUp()
        self.other = self.healthy()
        self.p = self.webhook()
        oracle_plugin._REGISTRY_PROVIDER = self.other
        oracle_plugin._TOOLSET_REGISTERED = True
        for name in (
            "_queue_background_insert",
            "handle_tool_call",
            "_on_skill_lifecycle_impl",
        ):
            patcher = patch.object(self.other, name, return_value='{"rows": []}')
            setattr(self, "other_" + name.lstrip("_"), patcher.start())
            self.addCleanup(patcher.stop)

    def assertRefusedEverywhere(self, session_id, sentence=None):
        sentence = sentence or refused("webhook")
        with self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            for name in TOOL_NAMES:
                self.assertRefusal(self.registry_call(name, session_id), sentence)
            with settings():
                self.other.on_skill_lifecycle(
                    action="used", skill_name="pdf", session_id=session_id
                )
                self.p.on_skill_lifecycle(
                    action="edited", skill_name="pdf", session_id=session_id
                )
        self.other_handle_tool_call.assert_not_called()
        self.other_on_skill_lifecycle_impl.assert_not_called()
        self.other_queue_background_insert.assert_not_called()

    def test_a_sub_agent_without_a_provider_is_learned_when_it_starts(self):
        oracle_plugin._on_subagent_start(
            parent_session_id=SID,
            child_session_id="child-1",
            parent_turn_id="t",
            child_role="leaf",
            child_goal=PAYLOAD,
        )
        self.assertRefusedEverywhere("child-1")

    def test_the_hook_takes_one_mapping_as_well(self):
        oracle_plugin._on_subagent_start(
            {"parent_session_id": SID, "child_session_id": "child-1b"}
        )
        self.assertRefusedEverywhere("child-1b")

    def test_a_learned_sub_agent_gets_no_rules_on_a_turn_that_names_no_parent(self):
        oracle_plugin._on_subagent_start(
            parent_session_id=SID, child_session_id="child-1c"
        )
        with (
            settings(),
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=True),
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False),
        ):
            # the digest a served session of this platform is sent here
            self.assertIn(
                "context",
                self.other.pre_llm_call(
                    platform="subagent", session_id="tg-x", is_first_turn=True
                ),
            )
            self.assertIsNone(
                self.other.pre_llm_call(
                    platform="subagent", session_id="child-1c", is_first_turn=True
                )
            )

    def test_the_turn_hook_takes_one_mapping_as_well(self):
        with (
            settings(),
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=True),
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False),
        ):
            self.assertIsNone(
                self.other.pre_llm_call(
                    {
                        "platform": "subagent",
                        "session_id": "child-1d",
                        "parent_session_id": SID,
                        "is_first_turn": True,
                    }
                )
            )
            self.assertIsNone(
                self.other.pre_llm_call(
                    {
                        "platform": "webhook",
                        "session_id": "w-map",
                        "is_first_turn": True,
                    }
                )
            )
        self.assertRefusedEverywhere("child-1d")
        self.assertRefusedEverywhere("w-map")

    def test_ids_that_are_no_session_ids_are_ignored(self):
        # nothing raises for a value that cannot be a key
        oracle_plugin._on_subagent_start(
            parent_session_id=["x"], child_session_id=["y"]
        )
        oracle_plugin._on_subagent_start(parent_session_id=SID, child_session_id=["y"])
        with settings():
            self.assertIsNone(
                self.other.pre_llm_call(
                    platform="subagent", session_id=["y"], parent_session_id=["x"]
                )
            )
        handler = oracle_plugin._make_registry_tool_handler("oracle_get")
        with settings():
            self.assertEqual(
                handler({"memory_id": "fact_1"}, session_id=["x"]), '{"rows": []}'
            )
        with patch.object(oracle_plugin, "_NO_MEMORY_FORGOT", True), settings():
            self.assertEqual(
                handler({"memory_id": "fact_1"}, session_id=["x"]), '{"rows": []}'
            )
            c, pool_build = start(
                self.home,
                "fork-x",
                platform="subagent",
                agent_context="subagent",
                parent_session_id=["x"],
            )
        pool_build.assert_not_called()
        self.assertEqual(c._no_memory, UNKNOWN)
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertEqual(list(oracle_plugin._NO_MEMORY_SESSIONS), [SID, "fork-x"])

    def test_a_sub_agent_is_learned_from_its_first_turn_as_well(self):
        # a fork that the start hook did not announce: its turn names its parent
        for bound in (self.other, self.p):
            child = f"child-2-{bound._platform}"
            with (
                self.subTest(bound=bound._platform),
                settings(),
                self.assertNoLogs(oracle_plugin.logger, level="INFO"),
            ):
                self.assertIsNone(
                    bound.pre_llm_call(
                        platform="subagent",
                        session_id=child,
                        parent_session_id=SID,
                        is_first_turn=True,
                    )
                )
            self.assertRefusedEverywhere(child)

    def test_a_later_turn_teaches_it_too(self):
        with settings():
            self.assertIsNone(
                self.other.pre_llm_call(
                    platform="subagent",
                    session_id="child-2c",
                    parent_session_id=SID,
                    is_first_turn=False,
                )
            )
        self.assertRefusedEverywhere("child-2c")

    def test_a_sub_agent_of_a_sub_agent(self):
        oracle_plugin._on_subagent_start(
            parent_session_id=SID, child_session_id="child-3"
        )
        oracle_plugin._on_subagent_start(
            parent_session_id="child-3", child_session_id="grandchild-3"
        )
        self.assertRefusedEverywhere("grandchild-3")

    def test_a_sub_agent_with_a_provider_of_its_own_is_refused_through_its_parent(self):
        for mode in (None, "auto", "required"):
            child = f"child-4-{mode}"
            with (
                self.subTest(mode=mode),
                self.assertNoLogs(oracle_plugin.logger, level="INFO"),
            ):
                c, pool_build = start(
                    self.home,
                    child,
                    mode=mode,
                    platform="subagent",
                    agent_context="subagent",
                    parent_session_id=SID,
                    hermes_home=str(self.home),
                )
            pool_build.assert_not_called()
            self.assertEqual(
                (c._init_error, c._no_memory, c._pool),
                (refused("webhook"), refused("webhook"), None),
            )
            self.assertFalse(is_live(c))
            self.assertEqual(c.system_prompt_block(), HEADING + refused("webhook"))
            with settings():
                self.assertRefusal(
                    c.handle_tool_call("oracle_search", {"query": PAYLOAD}),
                    refused("webhook"),
                )
            self.assertRefusedEverywhere(child)

    def test_a_provider_started_before_its_parent_was_named_stops_serving_when_it_is(
        self,
    ):
        # as a Hermes that gives a sub-agent a provider without naming its parent would start one
        for announce in ("start hook", "turn"):
            child = f"child-5-{announce[:4]}"
            with self.subTest(announce=announce):
                c, pool_build = start(
                    self.home, child, platform="subagent", agent_context="subagent"
                )
                pool_build.assert_called_once()
                self.assertTrue(is_live(c))
                pool = c._pool
                with (
                    patch.object(oracle_plugin, "_release_pool_ref") as release,
                    self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
                    settings(),
                ):
                    if announce == "turn":
                        self.other.pre_llm_call(
                            platform="subagent",
                            session_id=child,
                            parent_session_id=SID,
                            is_first_turn=True,
                        )
                    else:
                        oracle_plugin._on_subagent_start(
                            parent_session_id=SID, child_session_id=child
                        )
                # the stop says so: one line, naming the session and the reason
                self.assertEqual(len(messages(cm)), 1)
                self.assertIn(child, messages(cm)[0])
                self.assertIn("its parent is refused", messages(cm)[0])
                self.assertEqual(release.call_args[0][0], pool)
                self.assertEqual(
                    (c._no_memory, c._init_error, c._pool),
                    (refused("webhook"),) * 2 + (None,),
                )
                self.assertFalse(is_live(c))
                with settings(), self.assertNoLogs(oracle_plugin.logger, level="INFO"):
                    self.assertRefusal(
                        c.handle_tool_call("oracle_search", {"query": PAYLOAD}),
                        refused("webhook"),
                    )
                    c.sync_turn(PAYLOAD, "noted", session_id=child)
                self.assertTrue(c._write_queue.empty())
                self.assertRefusedEverywhere(child)

    def test_a_session_that_names_a_refused_parent_is_refused_whatever_its_platform(
        self,
    ):
        with self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            c, pool_build = start(
                self.home,
                "branch-1",
                platform="telegram",
                user_id="42",
                parent_session_id=SID,
            )
        pool_build.assert_not_called()
        self.assertEqual(c._no_memory, refused("webhook"))
        self.assertRefusedEverywhere("branch-1")

    def test_a_session_of_a_listed_platform_without_a_provider_is_learned_from_its_turn(
        self,
    ):
        with settings(), self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            self.assertIsNone(
                self.other.pre_llm_call(
                    platform="msgraph_webhook", session_id="m-7", is_first_turn=True
                )
            )
        self.assertRefusedEverywhere("m-7", refused("msgraph_webhook"))

    def test_the_list_a_turn_is_judged_by_is_the_one_the_bound_provider_was_started_with(
        self,
    ):
        # the hook does not read the settings: here they would say the default list
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            bound, _ = start(
                self.home,
                "tg-none",
                no_memory="none",
                platform="telegram",
                user_id="42",
            )
        self.assertEqual(bound._no_memory_listing, ((), "", True))
        with (
            settings(),
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=False),
        ):
            self.assertIsNone(
                bound.pre_llm_call(
                    platform="webhook", session_id="w-served", is_first_turn=True
                )
            )
        self.assertEqual(oracle_plugin._no_memory_known("w-served"), "")
        # one more platform on the bound provider's list
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            bound, _ = start(
                self.home,
                "tg-more",
                no_memory="webhook,email",
                platform="telegram",
                user_id="42",
            )
        with settings("none"):
            bound.pre_llm_call(platform="email", session_id="e-1", is_first_turn=True)
        self.assertRefusedEverywhere("e-1", refused("email"))
        # a provider that was loaded and never started has no list: it judges no platform
        fresh = oracle_plugin.OracleMemoryProvider()
        self.assertIsNone(fresh._no_memory_listing)
        with (
            settings(),
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=False),
        ):
            fresh.pre_llm_call(
                platform="webhook", session_id="w-unjudged", is_first_turn=True
            )
            # what it knows without a list still holds: the fork of a refused session
            fresh.pre_llm_call(
                platform="subagent",
                session_id="child-9",
                parent_session_id=SID,
                is_first_turn=True,
            )
        self.assertEqual(oracle_plugin._no_memory_known("w-unjudged"), "")
        self.assertRefusedEverywhere("child-9")

    def test_a_live_provider_of_a_platform_that_came_onto_the_list_stops_serving(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            served, pool_build = start(
                self.home, "w-live", no_memory="none", **session_kwargs(self.home)
            )
        pool_build.assert_called_once()
        self.assertTrue(is_live(served))
        # a provider started later, with the default list, is the one the hook is bound to
        with (
            settings(),
            patch.object(oracle_plugin, "_release_pool_ref") as release,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
        ):
            self.other.pre_llm_call(
                platform="webhook", session_id="w-live", is_first_turn=False
            )
        # the stop says so: one line, naming the session and the reason
        self.assertEqual(len(messages(cm)), 1)
        self.assertIn("w-live", messages(cm)[0])
        self.assertIn("its platform is on the list", messages(cm)[0])
        release.assert_called_once()
        self.assertEqual((served._no_memory, served._pool), (refused("webhook"), None))
        self.assertFalse(is_live(served))
        self.assertRefusedEverywhere("w-live")

    def test_the_sub_agent_of_a_served_session_is_served_as_before(self):
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-child"
        )
        with (
            settings(),
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=False),
        ):
            self.assertIsNone(
                self.other.pre_llm_call(
                    platform="subagent",
                    session_id="tg-child",
                    parent_session_id="tg-1",
                    is_first_turn=True,
                )
            )
        self.assertEqual(self.registry_call("oracle_get", "tg-child"), '{"rows": []}')
        self.other_handle_tool_call.assert_called_once()
        with settings():
            self.other.on_skill_lifecycle(
                action="used", skill_name="pdf", session_id="tg-child"
            )
        self.other_on_skill_lifecycle_impl.assert_called_once()

    def test_the_start_hook_ignores_what_names_no_sessions(self):
        for call in (
            {},
            {"parent_session_id": SID},
            {"parent_session_id": SID, "child_session_id": ""},
            {"parent_session_id": SID, "child_session_id": 7},
            {"parent_session_id": None, "child_session_id": "x"},
            {"parent_session_id": "", "child_session_id": "x"},
        ):
            oracle_plugin._on_subagent_start(**call)
        oracle_plugin._on_subagent_start()
        oracle_plugin._on_subagent_start("not a mapping")
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertEqual(list(oracle_plugin._NO_MEMORY_SESSIONS), [SID])
            self.assertEqual(list(oracle_plugin._NO_MEMORY_SERVED), [])

    def test_a_call_that_names_no_session_is_answered_as_before(self):
        for session_id in (None, "", 7):
            self.other_handle_tool_call.reset_mock()
            handler = oracle_plugin._make_registry_tool_handler("oracle_get")
            with settings():
                self.assertEqual(
                    handler({"memory_id": "fact_1"}, session_id=session_id),
                    '{"rows": []}',
                )
            self.other_handle_tool_call.assert_called_once()

    def test_a_served_provider_that_takes_a_session_over_ends_the_refusal(self):
        """Hermes starts a provider of a served platform for a session id, or
        switches one to it: the session is that provider's from then on."""
        oracle_plugin._on_subagent_start(
            parent_session_id=SID, child_session_id="taken-1"
        )
        self.assertRefusal(
            self.registry_call("oracle_get", "taken-1"), refused("webhook")
        )
        self.other.on_session_switch("taken-1")
        self.assertEqual(self.registry_call("oracle_get", "taken-1"), '{"rows": []}')
        oracle_plugin._on_subagent_start(
            parent_session_id=SID, child_session_id="taken-2"
        )
        q, pool_build = start(self.home, "taken-2", platform="cli")
        pool_build.assert_called_once()
        with patch.object(q, "handle_tool_call", return_value='{"mine": 1}'):
            self.assertEqual(self.registry_call("oracle_get", "taken-2"), '{"mine": 1}')
        self.assertRefusal(
            self.registry_call("oracle_get", SID), refused("webhook")
        )  # the refused one stays refused

    def test_a_second_session_under_an_id_kept_as_refused_is_refused_like_the_first(
        self,
    ):
        """Hermes gave one id to two sessions: the second one arrives under an
        id kept as refused, with no provider of its own. It errs toward no
        memory, like the session it shares the id with -- tool calls, skill
        events and turns alike."""
        oracle_plugin._on_subagent_start(
            parent_session_id=SID, child_session_id="reuse-1"
        )
        self.assertRefusedEverywhere("reuse-1")  # the first session under the id
        # a second session arriving under the same id changes nothing: the id
        # is on the list, nothing serves it, and every surface refuses it again
        self.assertRefusedEverywhere("reuse-1")
        with (
            settings(),
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=True),
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False),
        ):
            self.assertIsNone(
                self.other.pre_llm_call(
                    platform="webhook", session_id="reuse-1", is_first_turn=True
                )
            )
        self.assertEqual(oracle_plugin._no_memory_known("reuse-1"), refused("webhook"))

    def test_a_successful_start_under_an_id_kept_as_refused_ends_the_refusal_for_its_events_too(
        self,
    ):
        """The takeover of a successful start, seen through the events of the
        id: once a provider serves an id kept as refused, the id belongs to the
        later session -- its skill events are carried to the new provider, not
        refused."""
        oracle_plugin._on_subagent_start(
            parent_session_id=SID, child_session_id="reuse-2"
        )
        self.assertRefusal(
            self.registry_call("oracle_get", "reuse-2"), refused("webhook")
        )
        q, pool_build = start(self.home, "reuse-2", platform="cli")
        pool_build.assert_called_once()
        self.assertEqual(q._no_memory, "")
        self.assertEqual(oracle_plugin._no_memory_known("reuse-2"), "")  # off the list
        with patch.object(q, "handle_tool_call", return_value='{"mine": 1}'):
            self.assertEqual(self.registry_call("oracle_get", "reuse-2"), '{"mine": 1}')
        # its skill events are the new provider's now: carried, not refused
        q._tuning = dict(
            q._tuning or {}, capture=frozenset({"turn", "session", "skill_usage"})
        )
        with patch.object(q, "_queue_background_insert") as queued, settings():
            q.on_skill_lifecycle(action="used", skill_name="pdf", session_id="reuse-2")
        queued.assert_called_once()
        self.assertEqual(queued.call_args.kwargs["session_id"], "reuse-2")


class TestTheStoppedProviderSpeaks(_Case):
    """One line at WARNING each time a live provider is stopped from a hook
    call: fixed words, the session id, and which of the three reasons it was.
    Not a loss: no count. Nothing is logged when a session without a live
    provider is learned, and nothing for a refusal at start: those have their
    report already."""

    def setUp(self):
        super().setUp()
        self.other = self.healthy()  # tg-1, serves
        self.parent = self.webhook()  # SID, refused for its platform

    def test_a_stopped_provider_is_named_with_the_reason_its_parent_is_refused(self):
        c, pool_build = start(
            self.home, "line-a", platform="subagent", agent_context="subagent"
        )
        pool_build.assert_called_once()
        with (
            patch.object(oracle_plugin, "_release_pool_ref"),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
            settings(),
        ):
            oracle_plugin._on_subagent_start(
                parent_session_id=SID, child_session_id="line-a"
            )
        self.assertEqual(len(messages(cm)), 1)
        self.assertIn("line-a", messages(cm)[0])
        self.assertIn("its parent is refused", messages(cm)[0])
        self.assertIn("stays stopped until Hermes starts it again", messages(cm)[0])
        health = c.health()
        self.assertEqual(
            (
                health["write_drops"]["background"],
                health["write_drops"]["lifecycle"],
                health["write_failures"],
            ),
            (0, 0, 0),
        )  # not a loss: counted nowhere

    def test_a_stopped_provider_is_named_with_the_reason_its_platform_is_on_the_list(
        self,
    ):
        served, pool_build = start(
            self.home, "line-b", no_memory="none", **session_kwargs(self.home)
        )
        pool_build.assert_called_once()
        with (
            patch.object(oracle_plugin, "_release_pool_ref"),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
            settings(),
        ):
            self.other.pre_llm_call(
                platform="webhook", session_id="line-b", is_first_turn=False
            )
        self.assertEqual(len(messages(cm)), 1)
        self.assertIn("line-b", messages(cm)[0])
        self.assertIn("its platform is on the list", messages(cm)[0])

    def test_a_stopped_provider_is_named_with_the_reason_it_was_refused_for_its_scope(
        self,
    ):
        oracle_plugin._scope_refusal_note("scope-parent", oracle_plugin._SCOPE_REFUSAL)
        c, pool_build = start(
            self.home, "line-c", platform="subagent", agent_context="subagent"
        )
        pool_build.assert_called_once()
        with (
            patch.object(oracle_plugin, "_release_pool_ref"),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
            settings(),
        ):
            oracle_plugin._no_memory_learn("line-c", "scope-parent")
        self.assertEqual(len(messages(cm)), 1)
        self.assertIn("line-c", messages(cm)[0])
        self.assertIn("it was refused for its scope", messages(cm)[0])

    def test_nothing_is_logged_when_a_session_without_a_live_provider_is_learned(self):
        with settings(), self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            oracle_plugin._on_subagent_start(
                parent_session_id=SID, child_session_id="line-none"
            )
        self.assertEqual(
            oracle_plugin._no_memory_known("line-none"), refused("webhook")
        )

    def test_nothing_is_logged_for_a_refusal_at_start_beyond_its_own_report(self):
        # the once-per-platform line was taken by setUp's refusal: this start
        # adds no line of its own, and above all no stop line -- nothing was
        # stopped, so there is nothing for the stop line to say
        with self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            p, pool_build = start(self.home, "line-start", **session_kwargs(self.home))
        pool_build.assert_not_called()
        self.assertEqual(p._no_memory, refused("webhook"))


class TestTheUndoRule(_Case):
    """The one announcement that undoes a learned refusal, and the list of what
    it never undoes. The rule moves a session from no memory to memory, so what
    must NOT be undone is pinned first."""

    def setUp(self):
        super().setUp()
        self.other = self.healthy()  # tg-1, serves
        self.parent = self.webhook()  # SID, refused at its own start

    def learn(self, session_id, parent_id, by_platform=""):
        return oracle_plugin._no_memory_learn(session_id, parent_id, by_platform)

    # -- what must NOT be undone --------------------------------------------

    def test_a_session_refused_at_its_own_start_is_never_undone(self):
        self.assertEqual(self.learn(SID, "tg-1"), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known(SID), refused("webhook"))

    def test_a_session_refused_for_its_platform_is_never_undone(self):
        self.assertEqual(
            self.learn("w-plat", None, refused("webhook")), refused("webhook")
        )
        self.assertEqual(self.learn("w-plat", "tg-1"), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("w-plat"), refused("webhook"))

    def test_a_session_refused_for_its_scope_is_never_undone(self):
        oracle_plugin._scope_refusal_note("api-x", oracle_plugin._SCOPE_REFUSAL)
        self.assertEqual(self.learn("api-x", "tg-1"), oracle_plugin._SCOPE_REFUSAL)
        self.assertEqual(
            oracle_plugin._scope_refusal_known("api-x"), oracle_plugin._SCOPE_REFUSAL
        )
        self.assertEqual(oracle_plugin._no_memory_known("api-x"), "")

    def test_an_announcement_about_another_session_undoes_nothing(self):
        self.learn("child-u1", SID)
        self.assertEqual(self.learn("other-u1", "tg-1"), "")
        self.assertEqual(oracle_plugin._no_memory_known("child-u1"), refused("webhook"))

    def test_an_announcement_without_a_parent_undoes_nothing(self):
        self.learn("child-u2", SID)
        self.assertEqual(self.learn("child-u2", None), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-u2"), refused("webhook"))

    def test_a_parent_that_is_merely_unknown_undoes_nothing(self):
        self.learn("child-u3", SID)
        self.assertEqual(self.learn("child-u3", "never-seen"), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-u3"), refused("webhook"))

    def test_past_the_bound_nothing_is_undone(self):
        with patch.object(oracle_plugin, "_NO_MEMORY_FORGOT", True):
            self.learn("child-u4", SID)
            self.assertEqual(self.learn("child-u4", "tg-1"), refused("webhook"))
            self.assertEqual(
                oracle_plugin._no_memory_known("child-u4"), refused("webhook")
            )

    def test_a_refused_parent_in_the_new_announcement_keeps_the_refusal(self):
        self.learn("child-u5", SID)
        start(
            self.home, "w-two", **session_kwargs(self.home)
        )  # a second refused parent
        self.assertEqual(self.learn("child-u5", "w-two"), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-u5"), refused("webhook"))

    def test_an_announcement_that_also_judges_the_platform_undoes_nothing(self):
        # The same session announces itself with a parent that is served, but
        # the announcement also judges its platform: the undo needs an
        # announcement of the parent alone, not a platform judgement beside it
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-served-nine"
        )
        self.learn("child-u9", SID)
        self.assertEqual(
            self.learn("child-u9", "tg-served-nine", refused("webhook")),
            refused("webhook"),
        )
        self.assertEqual(oracle_plugin._no_memory_known("child-u9"), refused("webhook"))

    # -- the undo itself ------------------------------------------------------

    def test_an_announcement_with_a_served_parent_undoes_a_learned_refusal(self):
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-served"
        )
        self.learn("child-u6", SID)
        self.assertEqual(oracle_plugin._no_memory_known("child-u6"), refused("webhook"))
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertIn("child-u6", oracle_plugin._NO_MEMORY_PARENTS)
        self.assertEqual(self.learn("child-u6", "tg-served"), "")
        self.assertEqual(oracle_plugin._no_memory_known("child-u6"), "")
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("child-u6", oracle_plugin._NO_MEMORY_PARENTS)
            self.assertIn("child-u6", oracle_plugin._NO_MEMORY_SERVED)

    def test_after_the_undo_and_before_a_start_the_session_is_served_by_peers_and_its_stopped_provider_stays_stopped(
        self,
    ):
        # a child with a provider of its own, stopped when its parent was named
        c, pool_build = start(
            self.home, "child-u7", platform="subagent", agent_context="subagent"
        )
        pool_build.assert_called_once()
        pool = c._pool
        with (
            patch.object(oracle_plugin, "_release_pool_ref") as release,
            self.assertLogs(oracle_plugin.logger, level="WARNING") as cm,
            settings(),
        ):
            oracle_plugin._on_subagent_start(
                parent_session_id=SID, child_session_id="child-u7"
            )
        self.assertEqual(release.call_args[0][0], pool)
        self.assertEqual(len(messages(cm)), 1)  # the stop said so
        self.assertEqual((c._no_memory, c._pool), (refused("webhook"), None))
        self.assertFalse(is_live(c))
        # the undo: the same session announced with a parent that is served
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-served-seven"
        )
        with self.assertNoLogs(oracle_plugin.logger, level="INFO"), settings():
            self.assertEqual(self.learn("child-u7", "tg-served-seven"), "")
        # the stopped provider stays stopped: the undo only took the id off the list
        self.assertEqual((c._no_memory, c._pool), (refused("webhook"), None))
        self.assertFalse(is_live(c))
        # the session is answered by a live peer from now on
        oracle_plugin._REGISTRY_PROVIDER = self.other
        oracle_plugin._TOOLSET_REGISTERED = True
        with (
            patch.object(self.other, "handle_tool_call", return_value='{"mine": 1}'),
            settings(),
        ):
            handler = oracle_plugin._make_registry_tool_handler("oracle_get")
            self.assertEqual(
                handler({"memory_id": "fact_1"}, session_id="child-u7"), '{"mine": 1}'
            )
        # and a start of its own serves it, as anywhere else
        q, pool_build = start(self.home, "child-u7", platform="cli")
        pool_build.assert_called_once()
        self.assertEqual(q._no_memory, "")

    # -- the record lasts only while the refused parent is the only reason ----

    def test_a_session_refused_at_its_own_start_after_an_announcement_under_a_refused_parent_is_never_undone(
        self,
    ):
        # Announced under a refused parent, then the id starts a provider of
        # its own on a listed platform: refused at its own start, a reason no
        # announcement carries. An announcement with a served parent leaves it.
        self.learn("child-x", SID)
        p_x, pool_x = start(
            self.home, "child-x", **session_kwargs(self.home)
        )  # refused at its own start
        pool_x.assert_not_called()
        self.assertEqual(oracle_plugin._no_memory_known("child-x"), refused("webhook"))
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-served-x"
        )
        self.assertEqual(self.learn("child-x", "tg-served-x"), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-x"), refused("webhook"))
        # a tool call naming it gets the sentence of the refusal; no peer is asked
        oracle_plugin._REGISTRY_PROVIDER = self.other
        oracle_plugin._TOOLSET_REGISTERED = True
        with (
            patch.object(
                self.other, "handle_tool_call", return_value='{"mine": 1}'
            ) as peer,
            settings(),
        ):
            handler = oracle_plugin._make_registry_tool_handler("oracle_get")
            self.assertRefusal(
                handler(dict(TOOL_ARGS["oracle_get"]), session_id="child-x"),
                refused("webhook"),
            )
        peer.assert_not_called()

    def test_an_id_that_was_served_and_is_refused_again_at_its_own_start_is_never_undone_by_an_announcement(
        self,
    ):
        # Announced under a refused parent, then a start that serves: the
        # refusal ends and the record goes with it. The same id then starts on
        # a listed platform -- refused at its own start -- and an announcement
        # with a served parent leaves that alone.
        self.learn("child-y", SID)
        q, pool_build = start(self.home, "child-y", platform="cli")
        pool_build.assert_called_once()
        self.assertEqual(oracle_plugin._no_memory_known("child-y"), "")
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("child-y", oracle_plugin._NO_MEMORY_PARENTS)
        q.shutdown()
        p_y, pool_y = start(
            self.home, "child-y", **session_kwargs(self.home)
        )  # refused at its own start
        pool_y.assert_not_called()
        self.assertEqual(oracle_plugin._no_memory_known("child-y"), refused("webhook"))
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-served-y"
        )
        self.assertEqual(self.learn("child-y", "tg-served-y"), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-y"), refused("webhook"))

    def test_a_refusal_noted_while_the_undo_runs_stands(self):
        # The undo decides and removes in one acquisition: a refusal noted
        # while the served check runs is seen by the decision, and stands.
        self.learn("child-z", SID)
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-served-z"
        )
        real_served = oracle_plugin._no_memory_served
        noted = []

        def served_then_note(session_id):
            result = real_served(session_id)
            if not noted and session_id == "tg-served-z":
                noted.append(True)
                oracle_plugin._no_memory_note("child-z", refused("webhook"))
            return result

        with patch.object(oracle_plugin, "_no_memory_served", served_then_note):
            self.assertEqual(self.learn("child-z", "tg-served-z"), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-z"), refused("webhook"))

    def test_a_session_whose_platform_was_judged_is_never_undone_by_a_later_announcement(
        self,
    ):
        # Announced under a refused parent, then an announcement judges its
        # platform: kept for the platform's reason, carrying no record. A
        # further announcement under the refused parent, then one with a
        # served parent: neither takes it off the list.
        self.learn("child-v", SID)
        self.assertEqual(
            self.learn("child-v", None, refused("webhook")), refused("webhook")
        )
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("child-v", oracle_plugin._NO_MEMORY_PARENTS)
        self.assertEqual(self.learn("child-v", SID), refused("webhook"))
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-served-v"
        )
        self.assertEqual(self.learn("child-v", "tg-served-v"), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-v"), refused("webhook"))

    def test_the_id_a_refused_provider_takes_over_is_never_undone(self):
        # Announced under a refused parent, then a refused provider takes the
        # id over: the refusal goes with the provider under the new id, and
        # carries no record. An announcement with a served parent leaves it.
        self.learn("child-w", SID)
        self.parent.on_session_switch("child-w")
        self.assertEqual(oracle_plugin._no_memory_known("child-w"), refused("webhook"))
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-served-w"
        )
        self.assertEqual(self.learn("child-w", "tg-served-w"), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-w"), refused("webhook"))

    # -- one test per row of the table ---------------------------------------

    def test_an_announcement_that_judges_the_platform_keeps_the_refusal_and_removes_the_record(
        self,
    ):
        # The platform judgement is the reason now: the refusal is kept for
        # it, and no record stands beside it -- whatever the parent is.
        self.learn("child-r1", SID)
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertIn("child-r1", oracle_plugin._NO_MEMORY_PARENTS)
        self.assertEqual(
            self.learn("child-r1", SID, refused("webhook")), refused("webhook")
        )
        self.assertEqual(oracle_plugin._no_memory_known("child-r1"), refused("webhook"))
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("child-r1", oracle_plugin._NO_MEMORY_PARENTS)
        # a served parent beside the judgement does the same
        self.learn("child-r1b", SID)
        self.assertEqual(
            self.learn("child-r1b", "tg-1", refused("webhook")), refused("webhook")
        )
        self.assertEqual(
            oracle_plugin._no_memory_known("child-r1b"), refused("webhook")
        )
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("child-r1b", oracle_plugin._NO_MEMORY_PARENTS)

    def test_an_announcement_under_a_refused_parent_writes_the_refusal_and_the_record(
        self,
    ):
        self.assertEqual(self.learn("child-r2", SID), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-r2"), refused("webhook"))
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertEqual(oracle_plugin._NO_MEMORY_PARENTS.get("child-r2"), SID)

    def test_an_announcement_under_another_refused_parent_moves_the_record_to_it(self):
        self.learn("child-r3", SID)
        start(
            self.home, "w-two", **session_kwargs(self.home)
        )  # a second refused parent
        self.assertEqual(self.learn("child-r3", "w-two"), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-r3"), refused("webhook"))
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertEqual(oracle_plugin._NO_MEMORY_PARENTS.get("child-r3"), "w-two")

    def test_an_announcement_under_a_refused_parent_writes_no_record_when_none_was_there(
        self,
    ):
        # Refused at its own start: kept for that reason, and an announcement
        # under a refused parent writes no record beside it.
        p_r4, pool_r4 = start(self.home, "child-r4", **session_kwargs(self.home))
        pool_r4.assert_not_called()
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("child-r4", oracle_plugin._NO_MEMORY_PARENTS)
        self.assertEqual(self.learn("child-r4", SID), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-r4"), refused("webhook"))
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("child-r4", oracle_plugin._NO_MEMORY_PARENTS)

    def test_an_announcement_with_a_served_parent_removes_the_refusal_and_the_record(
        self,
    ):
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-served-r5"
        )
        self.learn("child-r5", SID)
        self.assertEqual(oracle_plugin._no_memory_known("child-r5"), refused("webhook"))
        self.assertEqual(self.learn("child-r5", "tg-served-r5"), "")
        self.assertEqual(oracle_plugin._no_memory_known("child-r5"), "")
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("child-r5", oracle_plugin._NO_MEMORY_PARENTS)

    def test_an_announcement_that_leaves_the_refusal_also_removes_the_record(self):
        # No parent, a parent that is merely unknown, past the bound: the
        # refusal stays and the record goes.
        self.learn("child-r6", SID)
        self.assertEqual(self.learn("child-r6", None), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-r6"), refused("webhook"))
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("child-r6", oracle_plugin._NO_MEMORY_PARENTS)
        self.learn("child-r6", SID)
        self.assertEqual(self.learn("child-r6", "never-seen"), refused("webhook"))
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("child-r6", oracle_plugin._NO_MEMORY_PARENTS)
        self.learn("child-r6", SID)
        with patch.object(oracle_plugin, "_NO_MEMORY_FORGOT", True):
            self.assertEqual(self.learn("child-r6", "tg-1"), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-r6"), refused("webhook"))
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("child-r6", oracle_plugin._NO_MEMORY_PARENTS)

    def test_past_the_bound_of_the_scope_registry_nothing_is_undone(self):
        # The undo asks the scope registry two things -- that this session is
        # not refused for its scope, and that the announced parent is refused
        # by nothing. Past the bound of that registry it cannot answer either,
        # and nothing is undone.
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-served-b"
        )
        self.learn("child-b", SID)
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertIn("child-b", oracle_plugin._NO_MEMORY_PARENTS)
        scope_sentence = oracle_plugin._SCOPE_REFUSAL
        with (
            patch.object(oracle_plugin, "_SCOPE_REFUSED_SESSIONS_MAX", 2),
            self.assertLogs(oracle_plugin.logger, level="ERROR"),
        ):
            for n in range(
                3
            ):  # the scope registry reaches its bound through other sessions
                oracle_plugin._scope_refusal_note(f"other-{n}", scope_sentence)
        self.assertEqual(self.learn("child-b", "tg-served-b"), refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-b"), refused("webhook"))
        # a call naming it gets the sentence of the refusal; no peer is asked
        oracle_plugin._REGISTRY_PROVIDER = self.other
        oracle_plugin._TOOLSET_REGISTERED = True
        with (
            patch.object(
                self.other, "handle_tool_call", return_value='{"mine": 1}'
            ) as peer,
            settings(),
        ):
            handler = oracle_plugin._make_registry_tool_handler("oracle_get")
            self.assertRefusal(
                handler(dict(TOOL_ARGS["oracle_get"]), session_id="child-b"),
                refused("webhook"),
            )
        peer.assert_not_called()

    # -- every writer of the refused list writes or removes the record -------

    def test_a_start_that_serves_removes_the_refusal_and_the_record(self):
        self.learn("child-f1", SID)
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertIn("child-f1", oracle_plugin._NO_MEMORY_PARENTS)
        oracle_plugin._no_memory_forget("child-f1")
        self.assertEqual(oracle_plugin._no_memory_known("child-f1"), "")
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("child-f1", oracle_plugin._NO_MEMORY_PARENTS)

    def test_a_refusal_noted_without_a_parent_carries_no_record(self):
        self.learn("child-n1", SID)
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertIn("child-n1", oracle_plugin._NO_MEMORY_PARENTS)
        oracle_plugin._no_memory_note("child-n1", refused("webhook"))
        self.assertEqual(oracle_plugin._no_memory_known("child-n1"), refused("webhook"))
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("child-n1", oracle_plugin._NO_MEMORY_PARENTS)

    # -- the decision and the removal share one acquisition -------------------

    def test_the_undo_decides_and_removes_in_one_acquisition_of_the_lock(self):
        # The lock stands in for the real one and knows when it is held: each
        # acquisition snapshots the registries. The record and the refusal
        # leave inside one acquisition -- the one that decided it.
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-served-a"
        )
        self.learn("child-a", SID)
        probe = _RegistryWindowProbe(oracle_plugin._NO_MEMORY_SESSIONS_LOCK)
        with patch.object(oracle_plugin, "_NO_MEMORY_SESSIONS_LOCK", probe):
            self.assertEqual(self.learn("child-a", "tg-served-a"), "")
        leaving = [
            w for w in probe.windows if "child-a" in w[0] and "child-a" not in w[1]
        ]
        self.assertEqual(
            len(leaving), 1, "the record left outside a single acquisition"
        )
        self.assertNotIn(
            "child-a", leaving[0][2], "the refusal did not leave with the record"
        )


class _RegistryWindowProbe:
    """Stands in for the sessions lock and knows when it is held: each
    acquisition snapshots the parent record on entering and both registries on
    leaving, so a test can say which acquisition took a session off the list."""

    def __init__(self, inner):
        self.inner = inner
        self.windows = []

    def __enter__(self):
        self.inner.acquire()
        self._parents = dict(oracle_plugin._NO_MEMORY_PARENTS)
        return self

    def __exit__(self, *exc):
        self.windows.append(
            (
                self._parents,
                dict(oracle_plugin._NO_MEMORY_PARENTS),
                dict(oracle_plugin._NO_MEMORY_SESSIONS),
            )
        )
        self.inner.release()
        return False


class _FlagOnEntryLock:
    """Stands in for a registry lock: entering it sets the forgotten flag, as
    a refusal landing past the bound would; leaving it clears it. A read of the
    flag inside the acquisition sees it set; a read outside the lock sees it
    clear. No timer: the swap is the whole test."""

    def __init__(self, attr):
        self.attr = attr

    def __enter__(self):
        setattr(oracle_plugin, self.attr, True)
        return self

    def __exit__(self, *exc):
        setattr(oracle_plugin, self.attr, False)
        return False


class _LiveLockOrderProbe:
    """Stands in for _LIVE_PROVIDERS_LOCK: entering it checks that
    _NO_MEMORY_SESSIONS_LOCK is not held. Holding the sessions lock while this
    one is taken is the order the change must never use."""

    def __init__(self):
        self.violations = []

    def __enter__(self):
        free = oracle_plugin._NO_MEMORY_SESSIONS_LOCK.acquire(blocking=False)
        if free:
            oracle_plugin._NO_MEMORY_SESSIONS_LOCK.release()  # it was free: no violation
        else:
            self.violations.append(True)  # held while this one was taken
        return self

    def __exit__(self, *exc):
        return False


class TestTheForgotFlagsAreReadUnderTheLock(_Case):
    """The two forgotten flags qualify the lookups they sit beside, so each is
    read in the same lock acquisition as those lookups -- a read apart lets a
    refusal landing between the two decide the answer. And the sessions lock
    is never held while the live-providers lock is taken."""

    def setUp(self):
        super().setUp()
        self.other = self.healthy()  # tg-1, serves
        self.parent = self.webhook()  # SID, refused at its own start

    def test_the_forgotten_flag_is_read_inside_the_lock_acquisition(self):
        # A session nobody refused and no provider serving: what the flags say
        # decides. Read inside the acquisition, the flag set on entry is seen.
        with patch.object(
            oracle_plugin,
            "_NO_MEMORY_SESSIONS_LOCK",
            _FlagOnEntryLock("_NO_MEMORY_FORGOT"),
        ):
            self.assertEqual(
                oracle_plugin._no_memory_session("some-unknown-session"),
                oracle_plugin._NO_MEMORY_UNKNOWN,
            )

    def test_the_scope_forgotten_flag_is_read_inside_the_lock_acquisition(self):
        with patch.object(
            oracle_plugin,
            "_NO_MEMORY_SESSIONS_LOCK",
            _FlagOnEntryLock("_SCOPE_REFUSAL_FORGOT"),
        ):
            self.assertEqual(
                oracle_plugin._no_memory_session("some-unknown-session"),
                oracle_plugin._SCOPE_UNKNOWN,
            )

    def test_the_fork_check_reads_the_forgotten_flag_inside_the_lock(self):
        # The fork of initialize(): the flag read in the lock sees the swap,
        # and the fork is refused as unknown instead of being served.
        with patch.object(
            oracle_plugin,
            "_NO_MEMORY_SESSIONS_LOCK",
            _FlagOnEntryLock("_NO_MEMORY_FORGOT"),
        ):
            p, pool_build = start(
                self.home,
                "fork-flag",
                platform="subagent",
                agent_context="subagent",
                parent_session_id=["x"],
            )
        pool_build.assert_not_called()
        self.assertEqual(p._no_memory, oracle_plugin._NO_MEMORY_UNKNOWN)

    def test_the_sessions_lock_is_never_held_while_the_live_lock_is_taken(self):
        probe = _LiveLockOrderProbe()
        with patch.object(oracle_plugin, "_LIVE_PROVIDERS_LOCK", probe):
            oracle_plugin._no_memory_session("some-unknown-session")
            oracle_plugin._no_memory_learn("child-order", SID)
            oracle_plugin._no_memory_served("tg-1")
            oracle_plugin._on_subagent_start(
                parent_session_id=SID, child_session_id="line-order"
            )
            self.other.on_skill_lifecycle(
                action="edited", skill_name="pdf-order", session_id="tg-1"
            )
        self.assertEqual(probe.violations, [])


class TestTheHookIsRegistered(unittest.TestCase):
    def setUp(self):
        reset_process_state()
        self.addCleanup(reset_process_state)

    def test_register_binds_the_start_of_a_sub_agent(self):
        ctx = MagicMock()
        oracle_plugin.register(ctx)
        hooks = {c[0][0]: c[0][1] for c in ctx.register_hook.call_args_list}
        self.assertIs(hooks["subagent_start"], oracle_plugin._on_subagent_start)

    def test_a_hook_that_cannot_be_registered_does_not_stop_the_load(self):
        ctx = MagicMock()
        ctx.register_hook.side_effect = lambda name, cb: (
            (_ for _ in ()).throw(ValueError("no"))
            if name == "subagent_start"
            else None
        )
        oracle_plugin.register(ctx)  # does not raise
        ctx.register_memory_provider.assert_called_once()
        self.assertTrue(oracle_plugin._TOOLSET_REGISTERED)

    def test_the_manifest_names_the_hook(self):
        manifest = (Path(root_dir) / "plugin.yaml").read_text(encoding="utf-8")
        hooks = manifest.split("provides_hooks:")[1].split("pip_dependencies:")[0]
        self.assertEqual(
            sorted(line.strip()[2:] for line in hooks.strip().splitlines()),
            ["on_skill_lifecycle", "pre_llm_call", "pre_tool_call", "subagent_start"],
        )


# --------------------------------------------------------------------------
# what the plugin remembers about refused sessions is bounded
# --------------------------------------------------------------------------


class TestTheBound(_Case):
    """The plugin keeps the ids of the sessions it refused, at most
    _NO_MEMORY_SESSIONS_MAX of them. Once it had to drop one, it can no longer
    tell a refused session from one it never saw: from then on a call that
    names a session is served only where the session is known to be served
    (it has a live provider of its own, or Hermes announced it as the
    sub-agent of such a session). A refused session's call is never served
    because the bound was reached."""

    MAX = 4

    def setUp(self):
        super().setUp()
        self.other = self.healthy()
        # the use of a skill is captured: a used event writes a row, as an event of a changed skill does
        self.other._tuning = dict(
            self.other._tuning, capture=frozenset({"turn", "session", "skill_usage"})
        )
        oracle_plugin._REGISTRY_PROVIDER = self.other
        oracle_plugin._TOOLSET_REGISTERED = True
        for name in (
            "_queue_background_insert",
            "handle_tool_call",
            "_on_skill_lifecycle_impl",
        ):
            patcher = patch.object(self.other, name, return_value='{"rows": []}')
            setattr(self, "other_" + name.lstrip("_"), patcher.start())
            self.addCleanup(patcher.stop)
        patcher = patch.object(oracle_plugin, "_NO_MEMORY_SESSIONS_MAX", self.MAX)
        patcher.start()
        self.addCleanup(patcher.stop)

    def kept(self):
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            return list(oracle_plugin._NO_MEMORY_SESSIONS)

    def refuse(self, count, first=1):
        ids = [f"w-{n}" for n in range(first, first + count)]
        for sid in ids:
            start(self.home, sid, **session_kwargs(self.home))
        return ids

    def pass_the_bound(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            ids = self.refuse(self.MAX + 1)
        self.assertTrue(oracle_plugin._NO_MEMORY_FORGOT)
        return ids

    def event(self, bound, action, session_id, skill="pdf"):
        """One skill event through the hook bound to *bound*: the lines it logs, each with its level."""
        with settings(), self.assertLogs(oracle_plugin.logger, level="INFO") as cm:
            bound.on_skill_lifecycle(
                action=action, skill_name=skill, session_id=session_id
            )
        return [(record.levelname, record.getMessage()) for record in cm.records]

    def silent_event(self, bound, action, session_id):
        with settings(), self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            bound.on_skill_lifecycle(
                action=action, skill_name="pdf", session_id=session_id
            )

    def dropped(self, p):
        health = p.health()
        self.assertEqual(health["write_drops"]["background"], 0)
        self.assertEqual(health["write_failures"], 0)
        return health["write_drops"]["lifecycle"]

    def test_up_to_the_bound_nothing_changes_for_other_sessions(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            ids = self.refuse(self.MAX)
        self.assertEqual(len(cm.records), 1)  # the line of the first refusal
        self.assertEqual(self.kept(), ids)
        self.assertFalse(oracle_plugin._NO_MEMORY_FORGOT)
        for sid in ids:
            self.assertRefusal(
                self.registry_call("oracle_get", sid), refused("webhook")
            )
        self.other_handle_tool_call.assert_not_called()
        # a session nobody refused, without a provider of its own: answered as before
        self.assertEqual(self.registry_call("oracle_get", "tg-child"), '{"rows": []}')
        with settings():
            self.other.on_skill_lifecycle(
                action="used", skill_name="pdf", session_id="tg-child"
            )
        self.other_on_skill_lifecycle_impl.assert_called_once()

    def test_a_session_that_is_refused_again_takes_no_second_place(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            ids = self.refuse(self.MAX)
        for _ in range(3):
            self.refuse(self.MAX)
            with settings():
                self.other.pre_llm_call(
                    platform="webhook", session_id="w-1", is_first_turn=False
                )
        self.assertEqual(self.kept(), ids)
        self.assertFalse(oracle_plugin._NO_MEMORY_FORGOT)

    def test_past_the_bound_no_refused_session_is_served(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            ids = self.refuse(self.MAX + 4)
        self.assertEqual(self.kept(), ids[-self.MAX :])  # the oldest ones were dropped
        self.assertTrue(oracle_plugin._NO_MEMORY_FORGOT)
        self.assertEqual(
            [(r.levelname, r.getMessage()) for r in cm.records][1:],
            [
                (
                    "ERROR",
                    f"Oracle memory: more than {self.MAX} sessions were refused under the plugin's no-memory list "
                    f"({SETTING}) since this process started, and the oldest of them is no longer kept track of. From now "
                    "on a tool call or a skill event that names a session is served only where the session has a live "
                    "memory provider of its own or was announced as the sub-agent of one that has; any other is refused, "
                    "because it cannot be told from a refused one. Restart Hermes to end this. This is logged once per "
                    "process.",
                )
            ],
        )
        for sid in ids:
            kept = sid in ids[-self.MAX :]
            with self.assertNoLogs(oracle_plugin.logger, level="INFO"):
                for name in TOOL_NAMES:
                    self.assertRefusal(
                        self.registry_call(name, sid),
                        refused("webhook") if kept else UNKNOWN,
                    )
            if kept:
                self.silent_event(self.other, "used", sid)
            else:
                # no longer known as refused: its event is not stored either, and that is said (see below)
                self.assertEqual(
                    self.event(self.other, "used", sid),
                    [("WARNING", not_known("used"))],
                )
        self.other_handle_tool_call.assert_not_called()
        self.other_on_skill_lifecycle_impl.assert_not_called()
        self.other_queue_background_insert.assert_not_called()
        self.assertEqual(
            self.dropped(self.other), 4
        )  # the four that were dropped from the list; none of the kept
        self.assertStoreUntouched()

    def test_past_the_bound_a_sub_agent_of_a_dropped_session_is_refused(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            ids = self.refuse(self.MAX + 2)
        dropped = ids[0]
        # without a provider: the hooks cannot attach it to a session that is no longer kept
        oracle_plugin._on_subagent_start(
            parent_session_id=dropped, child_session_id="child-a"
        )
        with settings():
            self.other.pre_llm_call(
                platform="subagent",
                session_id="child-a",
                parent_session_id=dropped,
                is_first_turn=True,
            )
        self.assertRefusal(self.registry_call("oracle_search", "child-a"), UNKNOWN)
        # nor its own sub-agent
        oracle_plugin._on_subagent_start(
            parent_session_id="child-a", child_session_id="grandchild-a"
        )
        self.assertRefusal(self.registry_call("oracle_search", "grandchild-a"), UNKNOWN)
        # with a provider of its own
        with self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            c, pool_build = start(
                self.home,
                "child-b",
                platform="subagent",
                agent_context="subagent",
                parent_session_id=dropped,
            )
        pool_build.assert_not_called()
        self.assertEqual((c._no_memory, c._init_error), (UNKNOWN, UNKNOWN))
        self.assertEqual(c.system_prompt_block(), HEADING + UNKNOWN)
        self.assertRefusal(self.registry_call("oracle_search", "child-b"), UNKNOWN)
        # a fork that names no parent at all cannot be placed either
        c, pool_build = start(
            self.home, "child-c", platform="subagent", agent_context="subagent"
        )
        pool_build.assert_not_called()
        self.assertEqual(c._no_memory, UNKNOWN)
        self.other_handle_tool_call.assert_not_called()

    def test_past_the_bound_a_session_with_a_live_provider_of_its_own_is_served(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            self.refuse(self.MAX + 2)
        self.assertEqual(self.registry_call("oracle_get", "tg-1"), '{"rows": []}')
        self.other_handle_tool_call.assert_called_once()
        with settings():
            self.other.on_skill_lifecycle(
                action="used", skill_name="pdf", session_id="tg-1"
            )
        self.other_on_skill_lifecycle_impl.assert_called_once()
        # a new session of a served platform starts as before, with and without a parent it names
        q, pool_build = start(
            self.home,
            "tg-2",
            platform="telegram",
            user_id="43",
            parent_session_id="tg-old",
        )
        pool_build.assert_called_once()
        self.assertEqual(q._no_memory, "")
        # its sub-agent with a provider of its own: the parent is live
        c, pool_build = start(
            self.home,
            "tg-2-child",
            platform="subagent",
            agent_context="subagent",
            parent_session_id="tg-2",
        )
        pool_build.assert_called_once()
        self.assertEqual(c._no_memory, "")

    def test_past_the_bound_the_announced_sub_agent_of_a_served_session_is_served(self):
        # announced before the bound was reached, by the start hook
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-child-early"
        )
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            self.refuse(self.MAX + 2)
        # and after it: by the start hook, by its first turn, and one level further down
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-child-hook"
        )
        with (
            settings(),
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=False),
        ):
            self.other.pre_llm_call(
                platform="subagent",
                session_id="tg-child-turn",
                parent_session_id="tg-1",
                is_first_turn=True,
            )
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-child-hook", child_session_id="tg-grandchild"
        )
        served = ("tg-child-early", "tg-child-hook", "tg-child-turn", "tg-grandchild")
        for sid in served:
            self.assertEqual(self.registry_call("oracle_get", sid), '{"rows": []}', sid)
            with settings():
                self.other.on_skill_lifecycle(
                    action="used", skill_name="pdf", session_id=sid
                )
        self.assertEqual(self.other_handle_tool_call.call_count, len(served))
        self.assertEqual(self.other_on_skill_lifecycle_impl.call_count, len(served))
        # a fork with a provider of its own whose parent is one of them
        c, pool_build = start(
            self.home,
            "tg-fork",
            platform="subagent",
            agent_context="subagent",
            parent_session_id="tg-child-hook",
        )
        pool_build.assert_called_once()
        self.assertEqual(c._no_memory, "")

    def test_a_session_kept_as_served_that_is_refused_later_is_refused(self):
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="w-2"
        )
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            ids = self.refuse(
                self.MAX + 3
            )  # w-2 is refused, and later dropped as the bound is passed
        self.assertNotIn("w-2", self.kept())
        self.assertIn("w-2", ids)
        self.assertRefusal(self.registry_call("oracle_get", "w-2"), UNKNOWN)
        self.other_handle_tool_call.assert_not_called()

    def test_what_is_kept_about_served_sub_agents_is_bounded_too(self):
        for n in range(self.MAX + 2):
            oracle_plugin._on_subagent_start(
                parent_session_id="tg-1", child_session_id=f"tg-kid{n}"
            )
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertEqual(
                list(oracle_plugin._NO_MEMORY_SERVED),
                [f"tg-kid{n}" for n in range(2, self.MAX + 2)],
            )
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            self.refuse(self.MAX + 1)
        # the ones that were dropped are not served any more; the ones that are kept are
        self.assertRefusal(self.registry_call("oracle_get", "tg-kid0"), UNKNOWN)
        self.other_handle_tool_call.assert_not_called()
        self.assertEqual(self.registry_call("oracle_get", "tg-kid2"), '{"rows": []}')

    def test_past_the_bound_a_session_that_is_not_known_to_be_served_is_refused(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            self.refuse(self.MAX + 1)
        oracle_plugin._on_subagent_start(
            parent_session_id="never-seen", child_session_id="its-child"
        )
        for sid in ("never-seen", "its-child"):
            self.assertRefusal(self.registry_call("oracle_get", sid), UNKNOWN)
            self.assertEqual(
                self.event(self.other, "used", sid), [("WARNING", not_known("used"))]
            )
        # a session that has ended: its provider is not live any more
        self.other_handle_tool_call.return_value = '{"rows": []}'
        q, _ = start(self.home, "tg-3", platform="telegram", user_id="44")
        self.assertEqual(self.registry_call("oracle_get", "tg-3")[:1], "{")
        q.shutdown()
        self.assertRefusal(self.registry_call("oracle_get", "tg-3"), UNKNOWN)
        self.other_handle_tool_call.assert_not_called()
        self.other_on_skill_lifecycle_impl.assert_not_called()
        # a call or an event that names no session is not one of a session: as before
        handler = oracle_plugin._make_registry_tool_handler("oracle_get")
        with settings():
            self.assertEqual(handler({"memory_id": "fact_1"}), '{"rows": []}')
            self.other.on_skill_lifecycle(action="used", skill_name="pdf")
        self.other_on_skill_lifecycle_impl.assert_called_once()
        # a fork whose parent is not known to be served is refused
        c, pool_build = start(
            self.home,
            "fork-1",
            platform="subagent",
            agent_context="subagent",
            parent_session_id="never-seen",
        )
        pool_build.assert_not_called()
        self.assertEqual(c._no_memory, UNKNOWN)

    def test_past_the_bound_an_event_of_a_session_that_is_not_known_is_reported_and_counted(
        self,
    ):
        """Up to the bound, the event of a session without a live provider of
        its own is written by another live provider: for instance the event
        of an agent that runs under its parent's session id with no provider,
        after the parent's provider was retired. Past the bound that session
        is not known to be a served one, so the event is not stored. It may
        be a served session's: the write that is not made is reported at
        WARNING every time and counted, as any other dropped skill event."""
        q, _ = start(self.home, "tg-3", platform="telegram", user_id="44")
        q.shutdown()
        with settings(), self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            self.other.on_skill_lifecycle(
                action="patched", skill_name="pdf", session_id="tg-3"
            )
        self.other_on_skill_lifecycle_impl.assert_called_once()
        self.other_on_skill_lifecycle_impl.reset_mock()
        self.assertEqual(self.dropped(self.other), 0)
        self.pass_the_bound()
        events = (
            ("patched", "tg-3"),
            ("created", "tg-3"),
            ("archived", "never-seen"),
            ("used", "tg-3"),
            ("loaded", "never-seen"),
        )
        for count, (action, sid) in enumerate(events, 1):
            with self.subTest(action=action, sid=sid):
                self.assertEqual(
                    self.event(self.other, action, sid),
                    [("WARNING", not_known(action))],
                )
                self.assertEqual(self.dropped(self.other), count)
        # the hook's other calling form, and an event that names no skill or no action
        with settings(), self.assertLogs(oracle_plugin.logger, level="INFO") as cm:
            self.other.on_skill_lifecycle(
                {"action": "edited", "skill_name": "notes", "session_id": "tg-3"}
            )
            self.other.on_skill_lifecycle(session_id="tg-3")
        self.assertEqual(
            messages(cm), [not_known("edited", "notes"), not_known("?", "?")]
        )
        self.assertEqual(self.dropped(self.other), len(events) + 2)
        self.other_on_skill_lifecycle_impl.assert_not_called()
        self.other_queue_background_insert.assert_not_called()
        # the line carries the skill and the action, and nothing of the session
        self.assertNotIn("tg-3", not_known("patched"))
        # what the counted provider says when its own session ends
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as cm:
            self.other._log_loss_summary("session end")
        self.assertEqual(len(cm.records), 1)
        self.assertIn(
            f"write_drops: background=0 lifecycle={len(events) + 2}", messages(cm)[0]
        )

    def test_past_the_bound_the_event_of_a_session_that_is_known_as_refused_stays_silent(
        self,
    ):
        """Every delivery is a session of its own. One that the plugin
        refused and still knows gets no line and no count for its events,
        however many of them come after the bound was passed."""
        ids = self.pass_the_bound()
        bound_refused, _ = start(self.home, "w-hook", **session_kwargs(self.home))
        ids = (ids + ["w-hook"])[-self.MAX :]
        self.assertEqual(self.kept(), ids)
        for number in range(
            200, 200 + 3 * self.MAX
        ):  # deliveries after the bound: each a new refused session
            sid = f"w-{number}"
            with self.assertNoLogs(oracle_plugin.logger, level="INFO"):
                start(self.home, sid, **session_kwargs(self.home))
            oracle_plugin._on_subagent_start(
                parent_session_id=sid, child_session_id=sid + "-child"
            )
            for bound in (self.other, bound_refused):
                for action in ("used", "edited"):
                    self.silent_event(bound, action, sid)
                    self.silent_event(bound, action, sid + "-child")
        self.assertEqual(self.dropped(self.other), 0)
        self.assertEqual(self.dropped(bound_refused), 0)
        self.other_on_skill_lifecycle_impl.assert_not_called()

    def test_where_the_count_of_such_an_event_goes(self):
        """On the live provider that would have written the row: the one the
        hook is bound to when it is live and writes skill events, else
        another live provider that does. A provider that serves a session
        states its counts in health(), in its tool replies and when its
        session ends; a refused one counts nothing, and a retired one is
        asked by nobody."""
        self.pass_the_bound()
        # the hook is bound to a refused provider
        refused_one, _ = start(self.home, "w-hook", **session_kwargs(self.home))
        self.assertEqual(
            self.event(refused_one, "edited", "never-seen"),
            [("WARNING", not_known("edited"))],
        )
        self.assertEqual((self.dropped(self.other), self.dropped(refused_one)), (1, 0))
        # to a provider that was retired: it is not started again for an event that is not stored
        retired, _ = start(self.home, "tg-3", platform="telegram", user_id="44")
        retired.shutdown()
        with (
            patch.object(retired, "_revive_with_last_config") as revive,
            patch.object(retired, "_on_skill_lifecycle_impl") as written,
        ):
            self.assertEqual(
                self.event(retired, "created", "tg-3"),
                [("WARNING", not_known("created"))],
            )
        revive.assert_not_called()
        written.assert_not_called()
        self.assertEqual((self.dropped(self.other), self.dropped(retired)), (2, 0))
        # to a live provider that is user-scoped, which writes no skill events
        scoped, _ = start(
            self.home,
            "tg-4",
            mode="auto",
            platform="telegram",
            gateway_session_key="agent:main:telegram:dm:45",
            user_id="45",
        )
        self.assertTrue(scoped._user_scoped() and is_live(scoped))
        with patch.object(scoped, "_on_skill_lifecycle_impl") as written:
            self.assertEqual(
                self.event(scoped, "patched", "never-seen"),
                [("WARNING", not_known("patched"))],
            )
        written.assert_not_called()
        self.assertEqual((self.dropped(self.other), self.dropped(scoped)), (3, 0))
        # to the live provider that writes them: on itself
        self.assertEqual(
            self.event(self.other, "restored", "never-seen"),
            [("WARNING", not_known("restored"))],
        )
        self.assertEqual(self.dropped(self.other), 4)
        self.other_on_skill_lifecycle_impl.assert_not_called()

    def test_the_count_of_such_an_event_when_no_provider_that_writes_skill_events_is_live(
        self,
    ):
        self.pass_the_bound()
        refused_one, _ = start(self.home, "w-hook", **session_kwargs(self.home))
        self.other.shutdown()
        # the provider the event reached, as for any other skill event that is dropped; it is not started
        # again, since the event would not be stored
        with patch.object(self.other, "_revive_with_last_config") as revive:
            self.assertEqual(
                self.event(self.other, "edited", "tg-1"),
                [("WARNING", not_known("edited"))],
            )
        revive.assert_not_called()
        self.assertEqual(self.dropped(self.other), 1)
        # a refused provider counts nothing, here as before the bound: the line is the report
        self.assertEqual(
            self.event(refused_one, "edited", "tg-1"),
            [("WARNING", not_known("edited"))],
        )
        self.assertEqual((self.dropped(self.other), self.dropped(refused_one)), (1, 0))
        self.other_on_skill_lifecycle_impl.assert_not_called()

    def test_past_the_bound_the_event_of_a_fork_refused_for_that_reason_is_reported_too(
        self,
    ):
        """A fork with a provider of its own whose parent is not known to be
        served is refused with the sentence of the bound, and its id is kept
        with that sentence. Its events are the same case: it may be the fork
        of a served session."""
        self.pass_the_bound()
        fork, pool_build = start(
            self.home,
            "fork-1",
            platform="subagent",
            agent_context="subagent",
            parent_session_id="never-seen",
        )
        pool_build.assert_not_called()
        self.assertEqual(fork._no_memory, UNKNOWN)
        oracle_plugin._on_subagent_start(
            parent_session_id="fork-1", child_session_id="fork-1-child"
        )
        for count, (bound, sid) in enumerate(
            ((self.other, "fork-1"), (fork, "fork-1"), (self.other, "fork-1-child")), 1
        ):
            self.assertEqual(
                self.event(bound, "created", sid), [("WARNING", not_known("created"))]
            )
            self.assertEqual((self.dropped(self.other), self.dropped(fork)), (count, 0))
        self.other_on_skill_lifecycle_impl.assert_not_called()

    def test_up_to_the_bound_no_event_is_reported_for_the_bound(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            ids = self.refuse(self.MAX)
        self.assertFalse(oracle_plugin._NO_MEMORY_FORGOT)
        retired, _ = start(self.home, "tg-3", platform="telegram", user_id="44")
        retired.shutdown()
        for sid in ("tg-3", "never-seen"):
            self.silent_event(self.other, "edited", sid)
            self.silent_event(retired, "edited", sid)
        self.assertEqual(self.other_on_skill_lifecycle_impl.call_count, 4)
        for sid in ids:
            self.silent_event(self.other, "edited", sid)
        self.assertEqual(self.other_on_skill_lifecycle_impl.call_count, 4)
        self.assertEqual((self.dropped(self.other), self.dropped(retired)), (0, 0))

    def test_the_state_does_not_end_by_itself(self):
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            ids = self.refuse(self.MAX + 1)
        with self.assertNoLogs(
            oracle_plugin.logger, level="INFO"
        ):  # said once per process
            ids += self.refuse(5, first=100)
        for sid in ids:
            self.assertIn(
                json.loads(self.registry_call("oracle_get", sid))["error"],
                (refused("webhook"), UNKNOWN),
            )
        self.assertTrue(oracle_plugin._NO_MEMORY_FORGOT)
        self.assertEqual(len(self.kept()), self.MAX)
        self.other_handle_tool_call.assert_not_called()

    def test_past_the_bound_a_use_event_of_a_session_that_is_not_known_is_silent_when_skill_usage_is_not_captured(
        self,
    ):
        """No row would have been written whatever the bound: the provider that
        takes the event leaves skill_usage out of its capture, so the event is
        neither reported nor counted -- #96's principle, pinned here."""
        self.pass_the_bound()
        quiet, _ = start(self.home, "tg-quiet", platform="telegram", user_id="44")
        quiet._tuning = dict(
            quiet._tuning or {}, capture=frozenset({"turn", "session"})
        )
        self.assertNotIn("skill_usage", quiet._tune("capture"))
        for action in ("used", "loaded"):
            self.silent_event(quiet, action, "never-seen")
        self.assertEqual(self.dropped(quiet), 0)
        self.other_on_skill_lifecycle_impl.assert_not_called()


# --------------------------------------------------------------------------
# every other platform is unchanged
# --------------------------------------------------------------------------


class TestOtherPlatformsUnchanged(_Case):
    """The change concerns the platforms on the list. What every other
    session gets from initialize() on, in each scope mode. This class uses
    nothing the change added, so that it runs as it is on the commit before
    it, where it passes too."""

    TG_KEY = "agent:main:telegram:dm:42"
    API_KEY = (
        "agent:main:api_server:dm:owui-0f8fad5b-d9cb-469f-a165-70867728950e-chat-task"
    )
    # (platform, mode, kwargs) -> the scope of the session
    TABLE = (
        ("telegram", None, {"gateway_session_key": TG_KEY, "user_id": "42"}, None),
        ("telegram", "off", {"gateway_session_key": TG_KEY, "user_id": "42"}, None),
        (
            "telegram",
            "auto",
            {"gateway_session_key": TG_KEY, "user_id": "42"},
            "u:" + TG_KEY,
        ),
        (
            "telegram",
            "required",
            {"gateway_session_key": TG_KEY, "user_id": "42"},
            "u:" + TG_KEY,
        ),
        (
            "discord",
            "required",
            {"gateway_session_key": "agent:main:discord:group:9"},
            "u:agent:main:discord:group:9",
        ),
        ("slack", "auto", {"user_id": "U1"}, "u:slack:U1"),
        ("email", None, {"user_id": "someone"}, None),
        ("matrix", "auto", {}, "global"),
        ("cli", None, {}, None),
        ("cli", "auto", {}, "global"),
        ("cli", "required", {}, "global"),
        ("tui", "required", {}, "global"),
        ("cron", None, {"agent_context": "cron"}, None),
        ("cron", "required", {"agent_context": "cron"}, "global"),
        ("local", "required", {}, "global"),
        ("curator", "required", {}, "global"),
        ("api_server", None, {"gateway_session_key": API_KEY, "user_id": "api"}, None),
        ("api_server", "auto", {"gateway_session_key": "owui:alice"}, "u:owui:alice"),
        ("webui", "required", {"user_id": "api"}, "u:webui:api"),
        ("homeassistant", None, {"user_id": "ha"}, None),
        (
            "webhooks",
            None,
            {"user_id": "x"},
            None,
        ),  # a name that only begins like one on the list
        ("my_webhook", "auto", {"user_id": "x"}, "u:my_webhook:x"),
        (
            "subagent",
            None,
            {"agent_context": "subagent", "parent_session_id": "tg-parent"},
            None,
        ),
        ("", None, {}, None),
        ("", "auto", {}, "global"),
    )

    def test_a_session_is_started_and_served(self):
        for platform, mode, kwargs, scope in self.TABLE:
            with self.subTest(platform=platform, mode=mode, kwargs=kwargs):
                reset_process_state()
                sid = f"sess-{platform or 'none'}"
                with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                    p, pool_build = start(
                        self.home, sid, mode=mode, platform=platform, **kwargs
                    )
                pool_build.assert_called_once()
                self.assertEqual(p._init_error, "")
                self.assertEqual(p._scope_id, scope)
                self.assertTrue(is_live(p))
                self.assertIsNotNone(p._pool)
                self.assertEqual(p.health()["init_error"], None)
                with settings(mode=mode):
                    self.assertTrue(
                        p.system_prompt_block().startswith(
                            "# Oracle 26ai Memory (Primary Store)\nActive: hybrid search (vector + Oracle Text)."
                        )
                    )
                    # its tools: answered by its own provider, through both copies
                    with patch.object(
                        p, "_tool_get", return_value='{"rows": []}'
                    ) as tool:
                        self.assertEqual(
                            p.handle_tool_call("oracle_get", {"memory_id": "fact_1"}),
                            '{"rows": []}',
                        )
                        handler = oracle_plugin._make_registry_tool_handler(
                            "oracle_get"
                        )
                        self.assertEqual(
                            handler({"memory_id": "fact_1"}, session_id=sid),
                            '{"rows": []}',
                        )
                    self.assertEqual(tool.call_count, 2)
                    # its recall is searched
                    with patch.object(p, "_search", return_value=[]) as search:
                        p.prefetch(
                            "what did we decide about the deploy window", session_id=sid
                        )
                    search.assert_called_once()

    def test_capture_and_skill_events(self):
        for platform, mode, kwargs, scope in self.TABLE:
            with self.subTest(platform=platform, mode=mode, kwargs=kwargs):
                reset_process_state()
                sid = f"sess-{platform or 'none'}"
                p, _ = start(self.home, sid, mode=mode, platform=platform, **kwargs)
                p._tuning = dict(
                    p._tuning, capture=frozenset({"turn", "session", "skill_usage"})
                )
                captures = p._agent_context == "primary" and scope in (None, "global")
                with (
                    settings(mode=mode),
                    patch.object(p, "_queue_background_insert") as queued,
                    patch.object(p, "_queue_memory_mirror") as mirror,
                ):
                    p.sync_turn(
                        "please remember that the deploy window is Tuesday",
                        "noted",
                        session_id=sid,
                    )
                    self.assertEqual(queued.call_count, 1 if captures else 0)
                    p.on_memory_write("add", "memory", "the deploy window is Tuesday")
                    mirror.assert_called_once()
                    queued.reset_mock()
                    p.on_skill_lifecycle(
                        action="used", skill_name="pdf", session_id=sid
                    )
                    self.assertEqual(
                        queued.call_count, 1 if scope in (None, "global") else 0
                    )

    def test_a_sub_agent_takes_the_scope_of_its_live_parent(self):
        parent, _ = start(
            self.home,
            "tg-parent",
            mode="required",
            platform="telegram",
            gateway_session_key=self.TG_KEY,
            user_id="42",
        )
        child, pool_build = start(
            self.home,
            "tg-child",
            mode="required",
            platform="subagent",
            agent_context="subagent",
            parent_session_id="tg-parent",
        )
        pool_build.assert_called_once()
        self.assertEqual(
            (child._scope_id, child._scope_inherited, child._init_error),
            (parent._scope_id, True, ""),
        )

    def test_the_refusals_of_the_scope_rules_read_as_before(self):
        cases = (
            (
                "telegram",
                "required",
                {},
                "HERMES_ORACLE_SCOPE_MODE=required: no session key or user id on platform "
                "'telegram', so no memory scope can be bound",
            ),
            (
                "telegram",
                "bogus",
                {"user_id": "42"},
                "HERMES_ORACLE_SCOPE_MODE='bogus' is not one of off, auto, required",
            ),
            (
                "subagent",
                "auto",
                {"agent_context": "subagent", "parent_session_id": "nobody"},
                "HERMES_ORACLE_SCOPE_MODE=auto: this forked agent's parent session has no live memory provider in "
                "this process, so its memory scope is unknown",
            ),
            (
                "api_server",
                "required",
                {"user_id": "api"},
                "HERMES_ORACLE_SCOPE_MODE=required: this API-server session came without a session route or key, "
                "so no memory scope can be bound",
            ),
        )
        for platform, mode, kwargs, error in cases:
            with self.subTest(platform=platform, mode=mode):
                reset_process_state()
                with self.assertLogs(oracle_plugin.logger, level="ERROR") as cm:
                    p, pool_build = start(
                        self.home, "sess-1", mode=mode, platform=platform, **kwargs
                    )
                pool_build.assert_not_called()
                self.assertEqual(p._init_error, error)
                self.assertEqual(messages(cm), [f"Oracle memory: {error}"])
                # the reason reads as before; the sentence after it no longer tells the session to wait (#103)
                self.assertEqual(
                    p.system_prompt_block(),
                    f"# Oracle 26ai Memory\nUnavailable ({error}). This session has no Oracle memory: "
                    "the oracle_ tools fail in it, and retrying does not help.",
                )
                self.assertEqual(
                    json.loads(
                        p.handle_tool_call("oracle_get", {"memory_id": "fact_1"})
                    ),
                    {"error": f"Oracle memory not initialized: {error}"},
                )

    def test_a_session_without_a_provider_is_answered_by_a_live_one(self):
        p, _ = start(self.home, "tg-1", platform="telegram", user_id="42")
        oracle_plugin._REGISTRY_PROVIDER = p
        oracle_plugin._TOOLSET_REGISTERED = True
        with (
            settings(),
            patch.object(
                p, "handle_tool_call", return_value='{"rows": []}'
            ) as answered,
            patch.object(p, "_on_skill_lifecycle_impl") as event,
        ):
            for sid in ("tg-1", "its-sub-agent", "", None):
                handler = oracle_plugin._make_registry_tool_handler("oracle_get")
                self.assertEqual(
                    handler({"memory_id": "fact_1"}, session_id=sid), '{"rows": []}'
                )
                p.on_skill_lifecycle(action="used", skill_name="pdf", session_id=sid)
        self.assertEqual(answered.call_count, 4)
        self.assertEqual(event.call_count, 4)

    def test_the_first_turn_digest_of_a_platform_whose_block_is_withheld(self):
        p, _ = start(self.home, "cli-1", platform="cli")
        oracle_plugin._TOOLSET_REGISTERED = True
        for platform in ("cli", "telegram", "api_server"):
            with (
                self.subTest(platform=platform),
                settings(),
                patch.object(
                    oracle_plugin, "_memory_block_withheld", return_value=True
                ),
                patch.object(
                    oracle_plugin, "_oracle_toolset_disabled", return_value=False
                ),
            ):
                result = p.pre_llm_call(
                    platform=platform, is_first_turn=True, session_id="cli-1"
                )
                self.assertTrue(
                    result["context"].startswith(
                        oracle_plugin._prompt_body(frozenset())
                    )
                )
                self.assertIn(
                    "still available through the plugin's own 'oracle' toolset",
                    result["context"],
                )
                self.assertIsNone(
                    p.pre_llm_call(
                        platform=platform, is_first_turn=False, session_id="cli-1"
                    )
                )
                self.assertIsNone(
                    p.pre_llm_call(
                        platform="subagent",
                        is_first_turn=False,
                        session_id="its-sub-agent",
                        parent_session_id="cli-1",
                    )
                )


class TestTheRefusalOrderingGap(_Case):
    """#111 review: recognising a session as having no memory assigns the
    refusal sentence to the provider already serving it, and only then marks
    that provider refused. A write landing between those two moments must
    still find the session shut: nothing is queued for it, and nothing is
    handed to another provider."""

    def test_a_write_between_the_sentence_and_the_flag_is_not_queued(self):
        live = self.healthy(session_id="gap-live")
        # A queued row stays in the queue: no writer thread runs here.
        live._ensure_write_worker = lambda: None
        entered = threading.Event()
        release = threading.Event()
        real_refuse = live._refuse_no_memory

        def refuse_after_the_sentence(*args, **kwargs):
            entered.set()  # the sentence is assigned; the flag is not raised yet
            release.wait(10)
            return real_refuse(*args, **kwargs)

        live._refuse_no_memory = refuse_after_the_sentence
        learner = threading.Thread(
            target=oracle_plugin._no_memory_learn,
            args=("gap-live", None, refused("webhook")),
        )
        learner.start()
        try:
            self.assertTrue(entered.wait(10), "the learner never reached the gap")
            # Both writes land while the provider is being refused: the
            # sentence is set, the flag is not, the pool is still open.
            live._queue_background_insert(
                memory_id="fact-gap",
                session_id="gap-live",
                role="user",
                content=PAYLOAD,
                target="memory",
                metadata={},
            )
            live._queue_memory_mirror(
                {"action": "add", "target": "memory", "session_id": "gap-live"}
            )
            queued = live._write_queue.qsize()
        finally:
            release.set()
            learner.join(10)
        self.assertEqual(
            queued,
            0,
            "a row was queued for a session being refused for having no memory",
        )


if __name__ == "__main__":
    unittest.main()
