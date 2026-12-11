"""A service scope: HERMES_ORACLE_SCOPE_SERVICE=<name> binds "s:<name>" for the
local sessions of a process, in place of a scope per session.

A Kanban worker is a new local session at every run; its key is a route of
its own, so each run got a scope of its own and recalled nothing of the last.
No database: the derivation is a function, and initialize() is run up to the
point where the scope is bound, with the connection refused by a missing
password.
"""

import os
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402

WORKER_1 = "agent:main:local:dm:local-0a1b2c3d4e5f6071"
WORKER_2 = "agent:main:local:dm:local-ffeeddccbbaa9988"


def _derive(mode, service, **kwargs):
    return oracle_plugin._derive_scope(mode, kwargs, service=service)


class TestServiceScope(unittest.TestCase):
    def test_without_the_setting_each_worker_run_has_a_scope_of_its_own(self):
        a = _derive("auto", "", gateway_session_key=WORKER_1, platform="cli")
        b = _derive("auto", "", gateway_session_key=WORKER_2, platform="cli")
        self.assertEqual(a.scope, "u:" + WORKER_1)
        self.assertNotEqual(a.scope, b.scope)

    def test_two_worker_runs_share_the_service_scope(self):
        for mode in ("auto", "required"):
            for platform in ("cli", "local", "kanban", "tool", ""):
                with self.subTest(mode=mode, platform=platform):
                    a = _derive(
                        mode,
                        "atlas-mail",
                        gateway_session_key=WORKER_1,
                        platform=platform,
                    )
                    b = _derive(
                        mode,
                        "atlas-mail",
                        gateway_session_key=WORKER_2,
                        platform=platform,
                    )
                    self.assertEqual((a.scope, a.error), ("s:atlas-mail", ""))
                    self.assertEqual(b.scope, "s:atlas-mail")

    def test_the_key_stays_the_sessions_own(self):
        d = _derive("auto", "atlas-mail", gateway_session_key=WORKER_1, platform="cli")
        self.assertEqual(d.key, WORKER_1)
        self.assertFalse(d.inherited)

    def test_a_named_profiles_local_route_counts(self):
        d = _derive(
            "auto",
            "atlas-mail",
            gateway_session_key="agent:mailer:local:dm:local-01",
            platform="cli",
        )
        self.assertEqual(d.scope, "s:atlas-mail")

    def test_no_key_on_a_local_platform(self):
        for platform in sorted(oracle_plugin._SCOPE_LOCAL_PLATFORMS):
            with self.subTest(platform=platform):
                self.assertEqual(
                    _derive("auto", "atlas-mail", platform=platform).scope,
                    "s:atlas-mail",
                )
                self.assertEqual(
                    _derive("required", "atlas-mail", platform=platform).scope,
                    "s:atlas-mail",
                )
                self.assertEqual(_derive("auto", "", platform=platform).scope, "global")

    def test_no_key_on_another_platform_is_as_before(self):
        self.assertEqual(
            _derive("auto", "atlas-mail", platform="telegram").scope, "global"
        )
        d = _derive("required", "atlas-mail", platform="telegram")
        self.assertIsNone(d.scope)
        self.assertIn("required", d.error)
        self.assertEqual(
            _derive("auto", "atlas-mail", platform="telegram", user_id="42").scope,
            "u:telegram:42",
        )

    def test_it_is_a_scope_of_its_own_kind(self):
        for name in ("global", "u", "owui", "agent"):
            with self.subTest(name=name):
                scope = _derive(
                    "auto", name, gateway_session_key=WORKER_1, platform="cli"
                ).scope
                self.assertEqual(scope, "s:" + name)
                self.assertNotEqual(scope, oracle_plugin._SCOPE_GLOBAL)
                self.assertFalse(scope.startswith("u:"))

    def test_an_api_server_session_never_gets_it(self):
        route = (
            "agent:main:api_server:dm:owui-11111111-1111-4111-8111-111111111111-c1-t1"
        )
        for mode in ("auto", "required"):
            with self.subTest(mode=mode):
                with_it = oracle_plugin._derive_scope(
                    mode,
                    {"gateway_session_key": route, "platform": "api_server"},
                    api_session="owui",
                    service="atlas-mail",
                )
                without = oracle_plugin._derive_scope(
                    mode,
                    {"gateway_session_key": route, "platform": "api_server"},
                    api_session="owui",
                )
                self.assertEqual(tuple(with_it), tuple(without))
                self.assertEqual(
                    with_it.scope, "u:owui:11111111-1111-4111-8111-111111111111"
                )
        # also not when its key is shaped like a local route, and not without a key
        d = _derive(
            "auto", "atlas-mail", gateway_session_key=WORKER_1, platform="api_server"
        )
        self.assertEqual(d.scope, "u:" + WORKER_1)
        self.assertIsNone(_derive("auto", "atlas-mail", platform="api_server").scope)

    def test_other_keys_are_unchanged(self):
        for key in (
            "agent:main:telegram:dm:123",
            "agent:main:discord:group:9:7",
            "owui:alice",
            "local",
            "agent:main:localx:dm:1",
            "xagent:main:local:dm:1",
            "agent:main:api_server:dm:local-1",
            "agent::local:dm:1",
        ):
            with self.subTest(key=key):
                with_it = _derive(
                    "auto", "atlas-mail", gateway_session_key=key, platform="telegram"
                )
                self.assertEqual(with_it.scope, "u:" + key)
                self.assertEqual(
                    tuple(with_it),
                    tuple(
                        _derive(
                            "auto", "", gateway_session_key=key, platform="telegram"
                        )
                    ),
                )

    def test_off_mode_ignores_it(self):
        for mode in ("off", ""):
            d = _derive(
                mode, "atlas-mail", gateway_session_key=WORKER_1, platform="cli"
            )
            self.assertEqual((d.scope, d.error), (None, ""))

    def test_a_fork_takes_its_parents_scope(self):
        parent = oracle_plugin.OracleMemoryProvider()
        parent._scope_id, parent._scope_key = "s:atlas-mail", WORKER_1
        d = oracle_plugin._derive_scope(
            "auto",
            {
                "platform": "subagent",
                "agent_context": "subagent",
                "parent_session_id": "p1",
            },
            parent=parent,
            service="another",
        )
        self.assertEqual(
            (d.scope, d.key, d.inherited), ("s:atlas-mail", WORKER_1, True)
        )
        orphan = oracle_plugin._derive_scope(
            "auto",
            {
                "platform": "subagent",
                "parent_session_id": "p1",
                "gateway_session_key": WORKER_1,
            },
            service="atlas-mail",
        )
        self.assertIsNone(orphan.scope)
        self.assertIn("parent", orphan.error)

    def test_a_value_that_is_no_name_fails_closed(self):
        for bad in (
            "Atlas-Mail",
            "atlas mail",
            "u:pat",
            "s:atlas",
            "-atlas",
            ".atlas",
            "a" * 64,
            "atlas/mail",
            "atläs",
            "a\nb",
            "global;x",
        ):
            with self.subTest(bad=bad):
                d = _derive("auto", bad, gateway_session_key=WORKER_1, platform="cli")
                self.assertIsNone(d.scope)
                self.assertEqual(d.error, oracle_plugin._SERVICE_INVALID)
                self.assertNotIn(bad, d.error)
                # and it changes nothing for a session the setting does not apply to
                other = _derive(
                    "auto",
                    bad,
                    gateway_session_key="agent:main:telegram:dm:123",
                    platform="telegram",
                )
                self.assertEqual(other.scope, "u:agent:main:telegram:dm:123")

    def test_names_that_are_names(self):
        for good in ("a", "9", "atlas-mail", "atlas.mail_2", "a" * 63, " atlas-mail "):
            with self.subTest(good=good):
                self.assertEqual(
                    _derive(
                        "auto", good, gateway_session_key=WORKER_1, platform="cli"
                    ).scope,
                    "s:" + good.strip(),
                )

    def test_blank_or_not_text_is_not_set(self):
        for unset in ("", "   ", None, 7, ["atlas-mail"]):
            with self.subTest(unset=unset):
                self.assertEqual(
                    _derive(
                        "auto", unset, gateway_session_key=WORKER_1, platform="cli"
                    ).scope,
                    "u:" + WORKER_1,
                )

    def test_the_scope_fits_the_column(self):
        scope = _derive(
            "auto", "a" * 63, gateway_session_key=WORKER_1, platform="cli"
        ).scope
        self.assertLessEqual(len(scope.encode()), oracle_plugin._SCOPE_MAX_BYTES)


class TestInitializeReadsTheSetting(unittest.TestCase):
    """initialize() hands the setting to the derivation: from the profile's
    secret scope, else from the process environment."""

    def setUp(self):
        # A session that is refused for its scope is kept by its id for the rest of
        # the process: leave no such record behind for the tests that run after.
        oracle_plugin._reset_no_memory_state()
        self.addCleanup(oracle_plugin._reset_no_memory_state)

    def _bound(self, settings, environ=None, **kwargs):
        p = oracle_plugin.OracleMemoryProvider()
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("HERMES_ORACLE_", "OCI_DB_"))
        }
        env.update(environ or {})
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(
                oracle_plugin,
                "get_secret",
                side_effect=lambda k, d=None: settings.get(k, d),
            ),
        ):
            p.initialize(
                "service-scope-sess", **kwargs
            )  # no password: nothing is connected
        return p

    def test_from_the_process_environment(self):
        p = self._bound(
            {"HERMES_ORACLE_SCOPE_MODE": "auto"},
            {"HERMES_ORACLE_SCOPE_SERVICE": "atlas-mail"},
            gateway_session_key=WORKER_1,
            platform="cli",
        )
        self.assertEqual((p._scope_id, p._scope_key), ("s:atlas-mail", WORKER_1))
        self.assertTrue(p._user_scoped())
        self.assertIsNone(p._pool)

    def test_from_the_profiles_settings(self):
        p = self._bound(
            {
                "HERMES_ORACLE_SCOPE_MODE": "required",
                "HERMES_ORACLE_SCOPE_SERVICE": "atlas-mail",
            },
            gateway_session_key=WORKER_2,
            platform="cli",
        )
        self.assertEqual(p._scope_id, "s:atlas-mail")

    def test_not_set_is_the_scope_of_the_route(self):
        p = self._bound(
            {"HERMES_ORACLE_SCOPE_MODE": "auto"},
            gateway_session_key=WORKER_1,
            platform="cli",
        )
        self.assertEqual(p._scope_id, "u:" + WORKER_1)

    def test_an_invalid_value_leaves_the_session_without_memory(self):
        p = self._bound(
            {"HERMES_ORACLE_SCOPE_MODE": "auto"},
            {"HERMES_ORACLE_SCOPE_SERVICE": "Not A Name"},
            gateway_session_key=WORKER_1,
            platform="cli",
        )
        self.assertIsNone(p._scope_id)
        self.assertIn("HERMES_ORACLE_SCOPE_SERVICE", p._init_error)
        self.assertNotIn("Not A Name", p._init_error)

    def test_an_api_server_session_in_the_same_process_is_unchanged(self):
        route = (
            "agent:main:api_server:dm:owui-11111111-1111-4111-8111-111111111111-c1-t1"
        )
        p = self._bound(
            {
                "HERMES_ORACLE_SCOPE_MODE": "auto",
                "HERMES_ORACLE_SCOPE_API_SESSION": "owui",
            },
            {"HERMES_ORACLE_SCOPE_SERVICE": "atlas-mail"},
            gateway_session_key=route,
            platform="api_server",
        )
        self.assertEqual(p._scope_id, "u:owui:11111111-1111-4111-8111-111111111111")


if __name__ == "__main__":
    unittest.main()
