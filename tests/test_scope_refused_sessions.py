"""A session refused for its memory scope is refused on every path (#74).

#74 promises that a session which got no memory scope -- an API-server session
nobody can be named for, a required mode without an identity, a fork whose
parent has no live provider, a scope setting that cannot be read -- is not
served by another provider of the process. Its oracle_* tool calls and its
first-turn digest are refused, and its skill-use rows are stored by no provider
of the process, the way the sessions of the no-memory platforms are. The agents
it starts are refused as well.

These tests run each one with a second, healthy provider live in the same
process, as the plugin's toolset copy and the skill hook are bound to one
provider of the process. Nothing is handed to that provider and it answers
nothing for the refused session. A corpus event of such a session keeps the
report #111 gives it: the shared skill corpus is the operator's data, not the
session's memory. No database: pools are mocks.
"""

import json
import os
import sys
import tempfile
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

# The sentence a session refused for its scope is answered with, and the one a
# call that names such a session past the bound of its registry gets. Fixed
# words, true for every reason the scope rules refuse for.
SCOPE_REFUSAL = (
    "Oracle memory is off here: no memory scope could be bound for this session, so nothing is recalled, "
    "stored or searched for it or the agents it starts."
)
SCOPE_UNKNOWN = (
    "Oracle memory is off for this call: this process no longer keeps track of every session it refused "
    "for its memory scope, and this session has no memory provider of its own and is not known as the "
    "sub-agent of a session that has one. Restarting Hermes ends this."
)
WEBHOOK_REFUSAL = (
    "Oracle memory is off here: platform 'webhook' is on the plugin's no-memory list "
    f"({SETTING}), so nothing is recalled, stored or searched for its sessions or the agents they start, "
    "and only the operator can change that."
)


def scope_not_known(action, skill="pdf"):
    """The line for a skill event not stored because its session is not known to be a served one,
    once the bound of the scope-refused registry was reached."""
    return (
        f"on_skill_lifecycle: dropping {action} event for skill '{skill}': this process no longer keeps track of "
        "every session it refused for its memory scope and the session of this event is not known to be a "
        "served one; restarting Hermes ends this"
    )


@contextmanager
def settings(mode=None, **more):
    """The profile's settings as the provider reads them: the database settings
    as placeholders, the scope mode under test, and the environment cleared of
    the settings a test must not inherit."""
    secrets = {
        "OCI_DB_PASSWORD": "pw",
        "OCI_DB_DSN": "db_low",
        "OCI_DB_USER": "MEM",
        **more,
    }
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
    session_id,
    *,
    mode="off",
    platform="cli",
    user_id=None,
    key=None,
    setting=None,
    provider=None,
    **over,
):
    """initialize() with the pool build replaced. A provider that reaches the
    pool build gets a mock pool and is registered as live, as the real build
    does; one refused for its scope never reaches it. Returns (provider, the
    pool-build mock)."""
    p = provider or oracle_plugin.OracleMemoryProvider()

    def build(*_a, **_k):
        p._pool, p._initialized, p._init_error = MagicMock(), True, ""
        p._write_stop.clear()
        oracle_plugin._register_live_provider(p)

    kwargs = {"platform": platform, "hermes_home": str(home)}
    if user_id is not None:
        kwargs["user_id"] = user_id
    if key:
        kwargs["gateway_session_key"] = key
    kwargs.update(over)
    secrets = {
        "OCI_DB_PASSWORD": "pw",
        "OCI_DB_DSN": "db_low",
        "OCI_DB_USER": "MEM",
        "HERMES_ORACLE_CAPTURE": "all",
        "HERMES_ORACLE_SCOPE_MODE": mode,
    }
    if setting is not None:
        secrets["HERMES_ORACLE_SCOPE_API_SESSION"] = setting
    with (
        patch.object(
            oracle_plugin, "get_secret", side_effect=lambda n, d=None: secrets.get(n, d)
        ),
        patch.object(p, "_initialize_pool_locked", side_effect=build) as builder,
    ):
        p.initialize(session_id, **kwargs)
    return p, builder


def is_live(p):
    with oracle_plugin._LIVE_PROVIDERS_LOCK:
        return p in oracle_plugin._LIVE_PROVIDERS


def messages(cm):
    return [record.getMessage() for record in cm.records]


def reset_process_state():
    with oracle_plugin._LIVE_PROVIDERS_LOCK:
        oracle_plugin._LIVE_PROVIDERS.clear()
    oracle_plugin._reset_registration_state()
    oracle_plugin._reset_no_memory_state()


# What Hermes passes to initialize() for an API-server session that came
# without a route or key: the platform, and the constant user id it passes for
# every API caller. None of it may show in a text of the refusal.
API = {"platform": "api_server", "user_id": "api"}
MARKERS = ("PAYLOADMARK", "ROUTEMARK", "KEYMARK", "USERMARK")
TOOL_NAMES = [schema["name"] for schema in oracle_plugin.TOOL_SCHEMAS]
TOOL_ARGS = {
    "oracle_search": {"query": "PAYLOADMARK find the deploy window"},
    "oracle_add": {"content": "PAYLOADMARK the deploy window is Tuesday"},
    "oracle_update": {"memory_id": "fact_1", "content": "PAYLOADMARK"},
    "oracle_get": {"memory_id": "fact_1"},
    "oracle_delete": {"memory_id": "fact_1"},
    "oracle_chunk": {"content": "PAYLOADMARK"},
    "oracle_sync_skills": {},
    "oracle_load_skill": {"action": "search", "query": "PAYLOADMARK"},
}

# name, HERMES_ORACLE_SCOPE_MODE, HERMES_ORACLE_SCOPE_API_SESSION, extra kwargs
# to initialize(), words of the refusal. Every one is a session that got no
# memory scope.
REFUSED = (
    (
        "API session without a key, required",
        "required",
        "",
        API,
        "without a session route or key",
    ),
    ("API session without a key, auto", "auto", "", API, "so it has no memory"),
    (
        "route, setting unset, required",
        "required",
        "",
        dict(API, gateway_session_key="agent:main:api_server:dm:ROUTEMARK-chat"),
        "is not set",
    ),
    (
        "route that names no user, required",
        "required",
        "owui",
        dict(API, gateway_session_key="agent:main:api_server:dm:plain-chat-1"),
        "names no user",
    ),
    (
        "other platform without an identity, required",
        "required",
        "",
        {"platform": "telegram"},
        "no session key or user id",
    ),
    (
        "fork whose parent has no live provider",
        "auto",
        "",
        {
            "platform": "subagent",
            "agent_context": "subagent",
            "parent_session_id": "parent-gone",
        },
        "parent session has no live memory provider",
    ),
    ("unknown mode", "strict", "", {"platform": "cli"}, "is not one of"),
    (
        "setting that cannot be read",
        "auto",
        "nosuchpreset",
        dict(API, gateway_session_key="agent:main:api_server:dm:ROUTEMARK-chat"),
        "neither a known preset",
    ),
)


class _Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        reset_process_state()
        self.addCleanup(reset_process_state)

    def other(self, session_id="tg-1", platform="cli", mode="off", **over):
        """A second provider of the same process that serves its session: a
        pool open, registered as live, not user-scoped so it would process a
        skill event."""
        p, builder = start(self.home, session_id, mode=mode, platform=platform, **over)
        builder.assert_called_once()
        self.assertTrue(is_live(p))
        p._tuning = dict(
            p._tuning, capture=frozenset({"turn", "session", "skill_usage"})
        )
        return p

    def scope_refused(self, case, session_id="api-9", **over):
        """A provider whose initialize() ended in the scope refusal of *case*:
        one ERROR, the pool builder never reached, and the session kept as
        refused for its scope."""
        _name, mode, setting, kwargs, words = case
        kw = dict(kwargs)
        kw.update(over)
        with self.assertLogs(oracle_plugin.logger, level="ERROR") as logs:
            p, builder = start(
                self.home, session_id, mode=mode, setting=setting or None, **kw
            )
        self.assertEqual(len(logs.records), 1, messages(logs))
        builder.assert_not_called()
        self.assertIsNone(p._pool)
        self.assertFalse(is_live(p))
        self.assertIn(words, p._init_error)
        return p

    def registry_call(self, name, session_id, args=None):
        handler = oracle_plugin._make_registry_tool_handler(name)
        payload = dict(TOOL_ARGS[name]) if args is None else dict(args)
        with settings():
            return handler(payload, session_id=session_id)

    def assertRefusal(self, reply, sentence):
        self.assertEqual(json.loads(reply), {"error": sentence})

    def assertStoreUntouched(self):
        self.assertFalse(
            (self.home / "oracle_backlog").exists(), "a local store was created"
        )


# --------------------------------------------------------------------------
# the three paths, with another provider live
# --------------------------------------------------------------------------


class TestAScopeRefusedSessionGetsNothing(_Case):
    """Every test runs with a second, healthy provider live in the same
    process: nothing is handed to it and it answers nothing for the refused
    session, on the toolset copy, on the first-turn digest and on the skill
    hook alike."""

    PATCHED = (
        "_queue_background_insert",
        "_queue_memory_mirror",
        "handle_tool_call",
        "_keep_row",
        "_on_skill_lifecycle_impl",
        "_schedule_skill_lifecycle",
        "_standing_rows",
        "_search",
    )

    def setUp(self):
        super().setUp()
        self.other_p = self.other(agent_identity="default")
        oracle_plugin._REGISTRY_PROVIDER = self.other_p
        oracle_plugin._TOOLSET_REGISTERED = True
        for name in self.PATCHED:
            patcher = patch.object(
                self.other_p, name, return_value='{"rows": ["operator row"]}'
            )
            setattr(self, "other_" + name.lstrip("_"), patcher.start())
            self.addCleanup(patcher.stop)

    def assertNothingReachedTheOther(self):
        for name in self.PATCHED:
            getattr(self, "other_" + name.lstrip("_")).assert_not_called()
        self.other_p._pool.acquire.assert_not_called()

    def test_the_session_is_kept_as_refused_for_its_scope(self):
        for n, case in enumerate(REFUSED):
            with self.subTest(case[0]):
                sid = f"refused-{n}"
                p = self.scope_refused(case, session_id=sid)
                self.assertEqual(p._no_memory, "")  # not a no-memory-platform refusal
                self.assertTrue(p._refused)
                self.assertIn(sid, oracle_plugin._SCOPE_REFUSED_SESSIONS)
                self.assertNotIn(sid, oracle_plugin._NO_MEMORY_SESSIONS)

    def test_every_tool_of_the_plugins_toolset_answers_with_the_sentence(self):
        p = self.scope_refused(REFUSED[0])
        for name in TOOL_NAMES:
            with (
                self.subTest(tool=name),
                self.assertNoLogs(oracle_plugin.logger, level="INFO"),
            ):
                self.assertRefusal(
                    self.registry_call(name, p._session_id), SCOPE_REFUSAL
                )
        self.assertNothingReachedTheOther()

    def test_no_rules_digest_on_the_first_turn_whatever_provider_the_hook_is_bound_to(
        self,
    ):
        # Hermes binds the hook to one provider of the process, whichever session the turn belongs to
        for bound in (self.scope_refused(REFUSED[0]), self.other_p):
            bound._tuning = dict(
                bound._tuning, optional_rules=frozenset({"oracle_only"})
            )
            with (
                self.subTest(bound=getattr(bound, "_platform", "?")),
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
                            platform="api_server",
                            is_first_turn=first,
                            session_id="api-9",
                            user_message="PAYLOADMARK",
                        )
                    )
                    self.assertIsNone(
                        bound.pre_llm_call(
                            {
                                "platform": "api_server",
                                "is_first_turn": first,
                                "session_id": "api-9",
                            }
                        )
                    )
                standing.assert_not_called()
        self.assertNothingReachedTheOther()

    def test_a_skill_use_event_of_the_session_is_neither_stored_nor_reported(self):
        # the hook is bound to one provider of the process: the refused one, or another
        p = self.scope_refused(REFUSED[0])
        for bound in (p, self.other_p):
            for action in ("used", "loaded"):
                with (
                    self.subTest(bound=getattr(bound, "_platform", "?"), action=action),
                    patch.object(bound, "_revive_with_last_config") as revive,
                    self.assertNoLogs(oracle_plugin.logger, level="INFO"),
                    settings(),
                ):
                    bound.on_skill_lifecycle(
                        action=action, skill_name="pdf", session_id=p._session_id
                    )
                    bound.on_skill_lifecycle(
                        {
                            "action": action,
                            "skill_name": "pdf",
                            "session_id": p._session_id,
                        }
                    )
                    revive.assert_not_called()
        self.assertNothingReachedTheOther()
        self.assertStoreUntouched()

    def test_the_texts_carry_nothing_of_the_session(self):
        p = self.scope_refused(REFUSED[0])
        for name in TOOL_NAMES:
            with self.subTest(tool=name):
                reply = self.registry_call(name, p._session_id)
                self.assertRefusal(reply, SCOPE_REFUSAL)
                for marker in MARKERS:
                    self.assertNotIn(marker, reply)
                self.assertNotIn(p._session_id, reply)

    def test_a_session_id_the_provider_is_switched_to_is_refused_for_its_scope_as_well(
        self,
    ):
        # The refusal goes with the provider: a session refused for its scope
        # keeps the refusal under the session id Hermes switches it to, kept
        # in the registry of that reason and nowhere else.
        p = self.scope_refused(REFUSED[0])
        p.on_session_switch("api-10")
        self.assertIn("api-10", oracle_plugin._SCOPE_REFUSED_SESSIONS)
        self.assertNotIn("api-10", oracle_plugin._NO_MEMORY_SESSIONS)
        self.assertRefusal(self.registry_call("oracle_search", "api-9"), SCOPE_REFUSAL)
        self.assertRefusal(self.registry_call("oracle_search", "api-10"), SCOPE_REFUSAL)


class TestTheAutoModeCase(_Case):
    """Point 1 of the owner's item: a route-less API-server session in auto
    mode has no memory by design. A live provider must not answer it either."""

    def setUp(self):
        super().setUp()
        self.other_p = self.other()
        oracle_plugin._REGISTRY_PROVIDER = self.other_p
        oracle_plugin._TOOLSET_REGISTERED = True
        for name in (
            "handle_tool_call",
            "_on_skill_lifecycle_impl",
            "_queue_background_insert",
        ):
            patcher = patch.object(self.other_p, name, return_value='{"rows": []}')
            setattr(self, "other_" + name.lstrip("_"), patcher.start())
            self.addCleanup(patcher.stop)

    def test_an_auto_mode_session_without_a_key_is_refused_on_every_path(self):
        p = self.scope_refused(REFUSED[1])  # API session without a key, auto
        self.assertIn("so it has no memory", p._init_error)
        self.assertRefusal(
            self.registry_call("oracle_get", p._session_id), SCOPE_REFUSAL
        )
        with (
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=True),
            patch.object(oracle_plugin, "_TOOLSET_REGISTERED", True),
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False),
            settings(),
        ):
            self.assertIsNone(
                self.other_p.pre_llm_call(
                    platform="api_server", is_first_turn=True, session_id=p._session_id
                )
            )
        with settings(), self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            self.other_p.on_skill_lifecycle(
                action="used", skill_name="pdf", session_id=p._session_id
            )
        self.other_handle_tool_call.assert_not_called()
        self.other_on_skill_lifecycle_impl.assert_not_called()
        self.other_queue_background_insert.assert_not_called()


class TestSessionsThatAreNotRefusedAreUnchanged(_Case):
    """Point 3 of the owner's item: a session that is not refused behaves
    exactly as before, beside refused ones."""

    def setUp(self):
        super().setUp()
        self.refused = self.scope_refused(REFUSED[0])
        self.served = self.other(session_id="tg-1")  # scope off, not user-scoped
        oracle_plugin._REGISTRY_PROVIDER = self.served
        oracle_plugin._TOOLSET_REGISTERED = True

    def test_a_served_session_is_answered_by_its_own_provider(self):
        with patch.object(
            self.served, "handle_tool_call", return_value='{"rows": ["mine"]}'
        ) as handle:
            self.assertEqual(
                self.registry_call("oracle_get", "tg-1"), '{"rows": ["mine"]}'
            )
        handle.assert_called_once()

    def test_a_session_nobody_refused_and_without_a_provider_is_answered_as_before(
        self,
    ):
        with patch.object(
            self.served, "handle_tool_call", return_value='{"rows": []}'
        ) as handle:
            self.assertEqual(
                self.registry_call("oracle_get", "tg-child"), '{"rows": []}'
            )
        handle.assert_called_once()

    def test_a_served_session_still_stores_its_skill_event(self):
        with patch.object(self.served, "_on_skill_lifecycle_impl") as impl:
            with settings():
                self.served.on_skill_lifecycle(
                    action="used", skill_name="pdf", session_id="tg-1"
                )
        impl.assert_called_once()

    def test_a_served_session_gets_its_rules_digest(self):
        with (
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=True),
            patch.object(oracle_plugin, "_TOOLSET_REGISTERED", True),
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False),
            settings(),
        ):
            result = self.served.pre_llm_call(
                platform="cli", is_first_turn=True, session_id="tg-1"
            )
        self.assertIsInstance(result, dict)
        self.assertIn("Oracle 26ai Memory Rules", result["context"])


# --------------------------------------------------------------------------
# sub-agents of a refused session
# --------------------------------------------------------------------------


class TestSubAgentsOfAScopeRefusedSession(_Case):
    """Its sub-agents are treated as #110 treats the sub-agents of a refused
    session: learned as refused, so no provider answers them either."""

    def setUp(self):
        super().setUp()
        self.other_p = self.other()
        oracle_plugin._REGISTRY_PROVIDER = self.other_p
        oracle_plugin._TOOLSET_REGISTERED = True
        for name in ("handle_tool_call", "_on_skill_lifecycle_impl"):
            patcher = patch.object(self.other_p, name, return_value='{"rows": []}')
            setattr(self, "other_" + name.lstrip("_"), patcher.start())
            self.addCleanup(patcher.stop)

    def test_a_sub_agent_without_a_provider_is_refused(self):
        p = self.scope_refused(REFUSED[0])
        oracle_plugin._on_subagent_start(
            parent_session_id=p._session_id, child_session_id="child-a"
        )
        self.assertRefusal(
            self.registry_call("oracle_search", "child-a"), SCOPE_REFUSAL
        )
        with settings(), self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            self.other_p.on_skill_lifecycle(
                action="used", skill_name="pdf", session_id="child-a"
            )
        self.other_handle_tool_call.assert_not_called()
        self.other_on_skill_lifecycle_impl.assert_not_called()

    def test_a_sub_agent_is_learned_from_its_first_turn(self):
        p = self.scope_refused(REFUSED[0])
        with (
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=True),
            patch.object(oracle_plugin, "_TOOLSET_REGISTERED", True),
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False),
            settings(),
        ):
            self.assertIsNone(
                self.other_p.pre_llm_call(
                    platform="subagent",
                    session_id="child-b",
                    parent_session_id=p._session_id,
                    is_first_turn=True,
                )
            )
        self.assertRefusal(
            self.registry_call("oracle_search", "child-b"), SCOPE_REFUSAL
        )

    def test_a_sub_agent_of_a_served_session_is_still_served(self):
        oracle_plugin._on_subagent_start(
            parent_session_id="tg-1", child_session_id="tg-child"
        )
        with patch.object(
            self.other_p, "handle_tool_call", return_value='{"rows": []}'
        ) as handle:
            self.assertEqual(
                self.registry_call("oracle_get", "tg-child"), '{"rows": []}'
            )
        handle.assert_called_once()

    def test_a_live_provider_learned_as_refused_for_its_scope_is_kept_in_the_scope_registry(
        self,
    ):
        # A session that was served before Hermes said whose sub-agent it is:
        # the turn learns it as refused for its scope, its provider stops
        # serving here, and the id is kept in the registry of that reason.
        self.scope_refused(REFUSED[0], session_id="api-9")
        x, builder = start(self.home, "x-1", mode="off", platform="cli")
        builder.assert_called_once()
        self.assertTrue(is_live(x))
        with (
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=True),
            patch.object(oracle_plugin, "_TOOLSET_REGISTERED", True),
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False),
            settings(),
        ):
            self.assertIsNone(
                self.other_p.pre_llm_call(
                    platform="subagent",
                    session_id="x-1",
                    parent_session_id="api-9",
                    is_first_turn=True,
                )
            )
        self.assertFalse(is_live(x))
        self.assertTrue(x._refused)
        self.assertIn("x-1", oracle_plugin._SCOPE_REFUSED_SESSIONS)
        self.assertNotIn("x-1", oracle_plugin._NO_MEMORY_SESSIONS)
        self.assertRefusal(self.registry_call("oracle_get", "x-1"), SCOPE_REFUSAL)


# --------------------------------------------------------------------------
# the bound of the scope-refused registry (owner's Option B)
# --------------------------------------------------------------------------


class TestTheScopeBound(_Case):
    """The scope-refused ids have their own bound, separate from the
    no-memory-platform registry. A flood of them never evicts a no-memory
    refusal, never trips _NO_MEMORY_FORGOT and never fires the line that names
    the no-memory list. Past their own bound a session that is no longer known
    is still refused and never served."""

    MAX = 4

    def setUp(self):
        super().setUp()
        self.other_p = self.other()
        oracle_plugin._REGISTRY_PROVIDER = self.other_p
        oracle_plugin._TOOLSET_REGISTERED = True
        for name in (
            "handle_tool_call",
            "_on_skill_lifecycle_impl",
            "_queue_background_insert",
        ):
            patcher = patch.object(self.other_p, name, return_value='{"rows": []}')
            setattr(self, "other_" + name.lstrip("_"), patcher.start())
            self.addCleanup(patcher.stop)
        patcher = patch.object(oracle_plugin, "_SCOPE_REFUSED_SESSIONS_MAX", self.MAX)
        patcher.start()
        self.addCleanup(patcher.stop)

    def refuse_webhook(self, count, first=1):
        ids = [f"w-{n}" for n in range(first, first + count)]
        for sid in ids:
            start(self.home, sid, mode="off", platform="webhook")
        return ids

    def refuse_scope(self, count, first=1):
        ids = [f"a-{n}" for n in range(first, first + count)]
        for sid in ids:
            start(self.home, sid, mode="required", platform="api_server", user_id="api")
        return ids

    def kept_scope(self):
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            return list(oracle_plugin._SCOPE_REFUSED_SESSIONS)

    def test_up_to_the_bound_the_two_registries_are_separate(self):
        webhooks = self.refuse_webhook(self.MAX)
        scopes = self.refuse_scope(self.MAX)
        self.assertFalse(oracle_plugin._NO_MEMORY_FORGOT)
        self.assertFalse(oracle_plugin._SCOPE_REFUSAL_FORGOT)
        for sid in webhooks:
            self.assertIn(sid, oracle_plugin._NO_MEMORY_SESSIONS)
            self.assertNotIn(sid, oracle_plugin._SCOPE_REFUSED_SESSIONS)
        for sid in scopes:
            self.assertIn(sid, oracle_plugin._SCOPE_REFUSED_SESSIONS)
            self.assertNotIn(sid, oracle_plugin._NO_MEMORY_SESSIONS)

    def test_a_flood_past_the_scope_bound_never_trips_the_no_memory_flag(self):
        self.refuse_webhook(2)
        with self.assertLogs(oracle_plugin.logger, level="ERROR") as logs:
            self.refuse_scope(self.MAX + 3)
        self.assertTrue(oracle_plugin._SCOPE_REFUSAL_FORGOT)
        self.assertFalse(
            oracle_plugin._NO_MEMORY_FORGOT
        )  # the no-memory flag is untouched
        for sid in ("w-1", "w-2"):  # the no-memory refusals are still kept
            self.assertIn(sid, oracle_plugin._NO_MEMORY_SESSIONS)
        said = messages(logs)
        self.assertFalse(
            any(SETTING in m for m in said), said
        )  # the line naming the no-memory list
        self.assertTrue(
            any("memory scope" in m for m in said), said
        )  # a line of its own, naming the scope
        self.assertTrue(
            any("kept track of" in m for m in said), said
        )  # the eviction line itself

    def test_past_the_scope_bound_no_refused_session_is_served(self):
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            ids = self.refuse_scope(self.MAX + 2)
        kept = ids[-self.MAX :]
        self.assertEqual(self.kept_scope(), kept)  # the oldest were dropped
        self.assertTrue(oracle_plugin._SCOPE_REFUSAL_FORGOT)
        for sid in ids:
            self.assertRefusal(
                self.registry_call("oracle_get", sid),
                SCOPE_REFUSAL if sid in kept else SCOPE_UNKNOWN,
            )
        self.other_handle_tool_call.assert_not_called()

    def test_past_the_scope_bound_a_session_with_a_live_provider_is_served(self):
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            self.refuse_scope(self.MAX + 2)
        self.assertTrue(oracle_plugin._SCOPE_REFUSAL_FORGOT)
        self.assertEqual(self.registry_call("oracle_get", "tg-1"), '{"rows": []}')
        self.other_handle_tool_call.assert_called_once()

    def test_past_the_scope_bound_a_skill_event_of_an_unknown_session_is_said(self):
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            self.refuse_scope(self.MAX + 1)
        with settings(), self.assertLogs(oracle_plugin.logger, level="INFO") as cm:
            self.other_p.on_skill_lifecycle(
                action="used", skill_name="pdf", session_id="never-seen"
            )
        self.assertEqual(messages(cm), [scope_not_known("used")])
        self.other_on_skill_lifecycle_impl.assert_not_called()
        self.other_queue_background_insert.assert_not_called()

    def test_the_scope_bound_does_not_evict_a_no_memory_refusal(self):
        # a no-memory refusal recorded first survives a flood of scope refusals
        self.refuse_webhook(1)
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            self.refuse_scope(self.MAX + 5)
        self.assertIn("w-1", oracle_plugin._NO_MEMORY_SESSIONS)
        self.assertRefusal(self.registry_call("oracle_get", "w-1"), WEBHOOK_REFUSAL)
        self.other_handle_tool_call.assert_not_called()

    def test_past_the_scope_bound_a_use_event_of_an_unknown_session_is_silent_when_skill_usage_is_not_captured(
        self,
    ):
        """The twin of the no-memory bound's silence test: no row would have
        been written whatever the bound, so the event is neither reported nor
        counted -- #96's principle, pinned here."""
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            self.refuse_scope(self.MAX + 1)
        self.assertTrue(oracle_plugin._SCOPE_REFUSAL_FORGOT)
        quiet, _ = start(self.home, "tg-quiet", platform="cli")
        quiet._tuning = dict(
            quiet._tuning or {}, capture=frozenset({"turn", "session"})
        )
        self.assertNotIn("skill_usage", quiet._tune("capture"))
        for action in ("used", "loaded"):
            with settings(), self.assertNoLogs(oracle_plugin.logger, level="INFO"):
                quiet.on_skill_lifecycle(
                    action=action, skill_name="pdf", session_id="never-seen"
                )
        health = quiet.health()
        self.assertEqual(
            (
                health["write_drops"]["background"],
                health["write_drops"]["lifecycle"],
                health["write_failures"],
            ),
            (0, 0, 0),
        )
        self.other_on_skill_lifecycle_impl.assert_not_called()

    def test_a_failed_re_initialization_does_not_move_a_record_in_the_queue(self):
        # The queue orders records by first refusal, and the bound evicts by
        # that order. A session refused again keeps its record and its place:
        # only a served session leaves the queue, and a refusal that fails
        # again neither drops it nor refreshes its age.
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            ids = self.refuse_scope(self.MAX)
        self.assertEqual(self.kept_scope(), ids)
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            start(self.home, "a-1", mode="strict", platform="cli")  # refused again
        self.assertEqual(self.kept_scope(), ids)
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            start(
                self.home,
                "a-new",
                mode="required",
                platform="api_server",
                user_id="api",
            )
        self.assertEqual(self.kept_scope(), ids[1:] + ["a-new"])  # the oldest left
        self.assertRefusal(self.registry_call("oracle_get", "a-1"), SCOPE_UNKNOWN)
        self.assertRefusal(self.registry_call("oracle_get", "a-2"), SCOPE_REFUSAL)


# --------------------------------------------------------------------------
# a session served after its refusal
# --------------------------------------------------------------------------


class TestASessionServedAfterItsRefusal(_Case):
    """A session refused for its scope and started again in the same process
    is served by the new provider: the record of the earlier refusal ends
    where initialize() decides to serve, so it cannot outrank the provider
    that serves it -- on the toolset copy, on the first-turn digest and in
    health() alike. What must not change: the child of a refused session
    stays refused after its own initialize, and a session that is never
    served keeps its record on every path."""

    def setUp(self):
        super().setUp()
        self.other_p = self.other(agent_identity="default")
        oracle_plugin._REGISTRY_PROVIDER = self.other_p
        oracle_plugin._TOOLSET_REGISTERED = True
        for name in (
            "handle_tool_call",
            "_on_skill_lifecycle_impl",
            "_queue_background_insert",
        ):
            patcher = patch.object(self.other_p, name, return_value='{"rows": []}')
            setattr(self, "other_" + name.lstrip("_"), patcher.start())
            self.addCleanup(patcher.stop)

    def refuse_then_restart_served(self, sid="api-9"):
        """The sequence of the review probe: a scope-refused session (an
        API-server session without a key, required mode) starts again in this
        process on a served platform, and is served."""
        p = self.scope_refused(REFUSED[0], session_id=sid)
        self.assertIn(sid, oracle_plugin._SCOPE_REFUSED_SESSIONS)
        q, builder = start(self.home, sid, mode="off", platform="cli")
        builder.assert_called_once()
        self.assertTrue(is_live(q))
        self.assertFalse(q._refused)
        return p, q

    def test_a_registry_call_after_the_restart_is_answered_by_its_own_provider(self):
        _p, q = self.refuse_then_restart_served()
        # The record of the earlier refusal ends where the session is served.
        self.assertNotIn("api-9", oracle_plugin._SCOPE_REFUSED_SESSIONS)
        with patch.object(
            q, "handle_tool_call", return_value='{"rows": ["mine"]}'
        ) as htc:
            reply = self.registry_call("oracle_get", "api-9")
        self.assertEqual(reply, '{"rows": ["mine"]}')
        htc.assert_called_once()

    def test_a_turn_after_the_restart_leaves_the_serving_provider_alive(self):
        _p, q = self.refuse_then_restart_served()
        with (
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=True),
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False),
            settings(),
        ):
            q.pre_llm_call(platform="cli", is_first_turn=True, session_id="api-9")
        self.assertTrue(is_live(q))
        self.assertFalse(q._refused)
        self.assertIsNotNone(q._pool)
        self.assertNotEqual(q.health()["scope"], "refused")

    def test_a_child_of_a_refused_session_stays_refused_after_its_own_initialize(self):
        self.scope_refused(REFUSED[0], session_id="api-9")
        oracle_plugin._on_subagent_start(
            parent_session_id="api-9", child_session_id="child-a"
        )
        self.assertIn("child-a", oracle_plugin._SCOPE_REFUSED_SESSIONS)
        self.assertNotIn("child-a", oracle_plugin._NO_MEMORY_SESSIONS)
        # The child's own initialize: its parent has no live provider, so it
        # is refused again -- and kept as refused.
        case = (
            "fork of the refused session",
            "auto",
            "",
            {
                "platform": "subagent",
                "agent_context": "subagent",
                "parent_session_id": "api-9",
            },
            "parent session has no live memory provider",
        )
        self.scope_refused(case, session_id="child-a")
        self.assertIn("child-a", oracle_plugin._SCOPE_REFUSED_SESSIONS)
        self.assertNotIn("child-a", oracle_plugin._NO_MEMORY_SESSIONS)
        self.assertRefusal(
            self.registry_call("oracle_search", "child-a"), SCOPE_REFUSAL
        )

    def test_a_session_that_is_never_served_keeps_its_record(self):
        sid = "api-9"
        self.scope_refused(REFUSED[0], session_id=sid)
        # It starts again twice and is refused both times, for one reason and
        # then for another: the record stands after each.
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            start(self.home, sid, mode="required", platform="api_server", user_id="api")
        self.assertIn(sid, oracle_plugin._SCOPE_REFUSED_SESSIONS)
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            start(self.home, sid, mode="strict", platform="cli")
        self.assertIn(sid, oracle_plugin._SCOPE_REFUSED_SESSIONS)
        # And every path still refuses it.
        self.assertRefusal(self.registry_call("oracle_get", sid), SCOPE_REFUSAL)
        with (
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=True),
            patch.object(oracle_plugin, "_TOOLSET_REGISTERED", True),
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False),
            settings(),
        ):
            self.assertIsNone(
                self.other_p.pre_llm_call(
                    platform="api_server", is_first_turn=True, session_id=sid
                )
            )
        with settings(), self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            self.other_p.on_skill_lifecycle(
                action="used", skill_name="pdf", session_id=sid
            )
        self.other_handle_tool_call.assert_not_called()
        self.other_on_skill_lifecycle_impl.assert_not_called()

    def test_a_corpus_event_of_a_refused_session_keeps_its_routing(self):
        # The corpus is the operator's data. A corpus event of a known
        # scope-refused session keeps #111's routing and reporting: it goes
        # to a live peer that writes skill events, as it does on base.
        self.scope_refused(REFUSED[0], session_id="api-9")
        for action in ("created", "edited"):
            with self.subTest(action=action), settings():
                self.other_p.on_skill_lifecycle(
                    action=action, skill_name="pdf", session_id="api-9"
                )
        self.assertEqual(self.other_on_skill_lifecycle_impl.call_count, 2)
        # A skill-use row of the same session is still skipped in silence.
        with settings(), self.assertNoLogs(oracle_plugin.logger, level="INFO"):
            self.other_p.on_skill_lifecycle(
                action="used", skill_name="pdf", session_id="api-9"
            )
        self.assertEqual(self.other_on_skill_lifecycle_impl.call_count, 2)
        self.assertStoreUntouched()


# --------------------------------------------------------------------------
# a scope refusal ends the record of served sessions
# --------------------------------------------------------------------------


class TestAScopeRefusalTakesTheSessionOffTheServedRecord(_Case):
    """A session refused for its memory scope is no longer kept as served: the
    scope refusal takes it off the record of served sessions in the one
    acquisition of the lock, as a no-memory refusal already does, and leaves no
    parent-provenance record behind. So once the bound of the scope registry is
    reached and its oldest ids are dropped, a session refused for its scope is
    still refused and never reads as a served one. The sessions that were never
    refused, and the no-memory path, are unchanged."""

    MAX = 3

    def setUp(self):
        super().setUp()
        self.other_p = self.other()  # tg-1: a live provider, so its session is served
        oracle_plugin._REGISTRY_PROVIDER = self.other_p
        oracle_plugin._TOOLSET_REGISTERED = True
        for name in (
            "handle_tool_call",
            "_on_skill_lifecycle_impl",
            "_queue_background_insert",
        ):
            patcher = patch.object(self.other_p, name, return_value='{"rows": []}')
            setattr(self, "other_" + name.lstrip("_"), patcher.start())
            self.addCleanup(patcher.stop)
        patcher = patch.object(oracle_plugin, "_SCOPE_REFUSED_SESSIONS_MAX", self.MAX)
        patcher.start()
        self.addCleanup(patcher.stop)

    def keep_as_served(self, session_id, parent_id="tg-1"):
        """Hermes announces *session_id* as the sub-agent of the served
        *parent_id*: it is kept as served, with no provider of its own."""
        oracle_plugin._on_subagent_start(
            parent_session_id=parent_id, child_session_id=session_id
        )
        self.assertIn(session_id, oracle_plugin._NO_MEMORY_SERVED)

    def flood_past_the_scope_bound(self):
        with self.assertLogs(oracle_plugin.logger, level="ERROR"):
            for n in range(self.MAX + 1):
                start(
                    self.home,
                    f"a-{n}",
                    mode="required",
                    platform="api_server",
                    user_id="api",
                )
        self.assertTrue(oracle_plugin._SCOPE_REFUSAL_FORGOT)

    def test_a_scope_refusal_takes_the_session_off_the_record_of_served_sessions(self):
        self.keep_as_served("kid-1")
        self.scope_refused(REFUSED[0], session_id="kid-1")  # now refused for its scope
        self.assertNotIn("kid-1", oracle_plugin._NO_MEMORY_SERVED)
        self.assertIn("kid-1", oracle_plugin._SCOPE_REFUSED_SESSIONS)
        self.assertEqual(oracle_plugin._no_memory_session("kid-1"), SCOPE_REFUSAL)

    def test_past_the_bound_a_scope_refused_session_is_still_refused_and_never_served(
        self,
    ):
        self.keep_as_served("kid-1")
        self.scope_refused(REFUSED[0], session_id="kid-1")
        self.flood_past_the_scope_bound()  # kid-1 is the oldest and is dropped
        self.assertNotIn("kid-1", oracle_plugin._SCOPE_REFUSED_SESSIONS)
        self.assertNotIn("kid-1", oracle_plugin._NO_MEMORY_SERVED)
        self.assertEqual(oracle_plugin._no_memory_session("kid-1"), SCOPE_UNKNOWN)
        self.assertRefusal(self.registry_call("oracle_get", "kid-1"), SCOPE_UNKNOWN)
        self.other_handle_tool_call.assert_not_called()

    def test_a_served_sub_agent_announced_again_under_a_scope_refused_parent_is_no_longer_served(
        self,
    ):
        self.keep_as_served("kid-2")  # served under tg-1
        self.scope_refused(REFUSED[0], session_id="par-r")
        oracle_plugin._on_subagent_start(
            parent_session_id="par-r", child_session_id="kid-2"
        )
        self.assertNotIn("kid-2", oracle_plugin._NO_MEMORY_SERVED)
        self.assertIn("kid-2", oracle_plugin._SCOPE_REFUSED_SESSIONS)
        self.assertEqual(oracle_plugin._no_memory_session("kid-2"), SCOPE_REFUSAL)

    def test_a_scope_refusal_leaves_no_parent_provenance_record_behind(self):
        oracle_plugin._no_memory_note("kid-p", WEBHOOK_REFUSAL, through_parent="tg-1")
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertIn("kid-p", oracle_plugin._NO_MEMORY_PARENTS)
        oracle_plugin._scope_refusal_note("kid-p", SCOPE_REFUSAL)
        with oracle_plugin._NO_MEMORY_SESSIONS_LOCK:
            self.assertNotIn("kid-p", oracle_plugin._NO_MEMORY_PARENTS)
            self.assertNotIn("kid-p", oracle_plugin._NO_MEMORY_SERVED)

    def test_a_session_that_was_never_refused_stays_kept_as_served(self):
        self.keep_as_served("kid-3")
        self.assertEqual(oracle_plugin._no_memory_session("kid-3"), "")
        self.flood_past_the_scope_bound()
        self.assertIn(
            "kid-3", oracle_plugin._NO_MEMORY_SERVED
        )  # never refused: it stays
        self.assertEqual(oracle_plugin._no_memory_session("kid-3"), "")

    def test_a_no_memory_refusal_still_takes_the_session_off_the_served_record(self):
        self.keep_as_served("kid-4")
        start(
            self.home, "kid-4", mode="off", platform="webhook"
        )  # refused for its platform
        self.assertNotIn("kid-4", oracle_plugin._NO_MEMORY_SERVED)
        self.assertIn("kid-4", oracle_plugin._NO_MEMORY_SESSIONS)
        self.assertEqual(oracle_plugin._no_memory_session("kid-4"), WEBHOOK_REFUSAL)
