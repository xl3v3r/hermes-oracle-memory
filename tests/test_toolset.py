"""Tests for the #38 toolset: the plugin's own 'oracle' toolset, the registry
tool handlers and availability check, the memory-toolset gate mirror, and the
pre_llm_call / pre_tool_call hooks. No database."""

import json
import os
import re
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: E402,F401
import __init__ as oracle_plugin  # noqa: E402


def _install_hermes_cli(
    platform_toolsets=None,
    enabled=None,
    load_config_raises=False,
    reads=None,
    defaults=None,
    disabled=None,
):
    """Fake hermes_cli.config.load_config + hermes_cli.tools_config._get_platform_tools
    so _memory_block_withheld can be exercised without a Hermes install. *reads*,
    a list, receives one entry per config read (#71).

    *defaults* (#71) makes the fake resolve a platform WITHOUT a saved list the
    way Hermes does: the platform's default toolsets (a dict by platform; a
    platform Hermes has no defaults for gets next to nothing) minus what
    agent.disabled_toolsets (*disabled*) names. A platform with a saved list
    resolves to *enabled*, as before."""
    config_mod = types.ModuleType("hermes_cli.config")
    tools_config_mod = types.ModuleType("hermes_cli.tools_config")

    def load_config():
        if reads is not None:
            reads.append("load_config")
        if load_config_raises:
            raise RuntimeError("no config")
        config = {"platform_toolsets": platform_toolsets}
        if disabled is not None:
            config["agent"] = {"disabled_toolsets": disabled}
        return config

    def _get_platform_tools(config, platform, include_default_mcp_servers=True):
        if (
            defaults is None
            or (config.get("platform_toolsets") or {}).get(platform) is not None
        ):
            return enabled
        off = (config.get("agent") or {}).get("disabled_toolsets") or []
        return set(defaults.get(platform, {"oracle"})) - set(off)

    config_mod.load_config = load_config
    tools_config_mod._get_platform_tools = _get_platform_tools

    hermes_cli = types.ModuleType("hermes_cli")
    hermes_cli.config = config_mod
    hermes_cli.tools_config = tools_config_mod

    names = ("hermes_cli", "hermes_cli.config", "hermes_cli.tools_config")
    saved = {name: sys.modules.get(name) for name in names}
    sys.modules["hermes_cli"] = hermes_cli
    sys.modules["hermes_cli.config"] = config_mod
    sys.modules["hermes_cli.tools_config"] = tools_config_mod
    return saved


def _restore_modules(saved):
    for name, module in saved.items():
        if module is None:
            sys.modules.pop(name, None)
        else:
            sys.modules[name] = module


class TestToolsetRegistration(unittest.TestCase):
    def setUp(self):
        oracle_plugin._reset_registration_state()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def tearDown(self):
        oracle_plugin._reset_registration_state()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def test_register_tools_under_oracle_toolset(self):
        mock_ctx = MagicMock()
        oracle_plugin.register(mock_ctx)

        self.assertEqual(
            mock_ctx.register_tool.call_count, len(oracle_plugin.TOOL_SCHEMAS)
        )
        expected_names = [s["name"] for s in oracle_plugin.TOOL_SCHEMAS]
        seen_names = [c.kwargs["name"] for c in mock_ctx.register_tool.call_args_list]
        self.assertEqual(seen_names, expected_names)

        schemas_by_name = {s["name"]: s for s in oracle_plugin.TOOL_SCHEMAS}
        for call in mock_ctx.register_tool.call_args_list:
            kwargs = call.kwargs
            self.assertEqual(kwargs["toolset"], "oracle")
            self.assertIs(kwargs["schema"], schemas_by_name[kwargs["name"]])
            self.assertTrue(callable(kwargs["handler"]), kwargs["name"])
            self.assertTrue(callable(kwargs["check_fn"]), kwargs["name"])

    def test_register_is_guarded_against_duplicate_registration(self):
        mock_ctx = MagicMock()
        oracle_plugin.register(mock_ctx)
        first_count = mock_ctx.register_tool.call_count
        oracle_plugin.register(MagicMock())
        self.assertEqual(mock_ctx.register_tool.call_count, first_count)

    def test_the_manifest_declares_every_registered_tool(self):
        # `hermes plugins validate` refuses a plugin that registers a tool its
        # manifest does not declare under provides_tools.
        manifest = (Path(root_dir) / "plugin.yaml").read_text(encoding="utf-8")
        block = manifest.split("provides_tools:")[1].split("provides_hooks:")[0]
        declared = [
            line.strip()[2:]
            for line in block.splitlines()
            if line.strip().startswith("- ")
        ]
        mock_ctx = MagicMock()
        oracle_plugin.register(mock_ctx)
        registered = [c.kwargs["name"] for c in mock_ctx.register_tool.call_args_list]
        self.assertEqual(sorted(declared), sorted(registered))
        self.assertEqual(len(declared), len(set(declared)))
        self.assertEqual(len(declared), 8)


class TestSyncCheckIsConfigBacked(unittest.TestCase):
    """Hermes reads a declared tool's availability check as "the plugin lacks
    its credentials" (the Plugins page shows a sign-in notice for a check that
    answered False). The check of oracle_sync_skills answers False wherever the
    profile did not ask for the tool, which is the default and says nothing of
    credentials. Hermes has a mark for such a check, tools.registry.
    no_cache_check_fn ("a local, config-backed availability check"): its
    verdict is never cached, and the notice reads cached verdicts only."""

    def setUp(self):
        oracle_plugin._reset_registration_state()
        self.registry_mod = sys.modules["tools.registry"]
        self.had = hasattr(self.registry_mod, "no_cache_check_fn")
        self.before = getattr(self.registry_mod, "no_cache_check_fn", None)

    def tearDown(self):
        oracle_plugin._reset_registration_state()
        if self.had:
            self.registry_mod.no_cache_check_fn = self.before
        elif hasattr(self.registry_mod, "no_cache_check_fn"):
            del self.registry_mod.no_cache_check_fn

    def _register(self):
        ctx = MagicMock()
        oracle_plugin.register(ctx)
        return {
            c.kwargs["name"]: c.kwargs["check_fn"]
            for c in ctx.register_tool.call_args_list
        }

    def test_the_sync_check_alone_is_marked(self):
        marked = []
        self.registry_mod.no_cache_check_fn = lambda fn: marked.append(fn) or fn
        checks = self._register()
        self.assertEqual(marked, [checks["oracle_sync_skills"]])
        others = {fn for name, fn in checks.items() if name != "oracle_sync_skills"}
        self.assertEqual(len(others), 1)
        self.assertNotIn(checks["oracle_sync_skills"], others)

    def test_the_marked_check_still_answers_for_the_setting(self):
        self.registry_mod.no_cache_check_fn = lambda fn: fn
        checks = self._register()
        with (
            patch.object(oracle_plugin, "get_secret", side_effect=lambda k, d=None: d),
            patch.object(
                oracle_plugin._REGISTRY_PROVIDER, "is_available", return_value=True
            ),
            patch.dict(os.environ),
        ):
            os.environ.pop("HERMES_ORACLE_SYNC_SKILLS_TOOL", None)
            self.assertFalse(checks["oracle_sync_skills"]())
            os.environ["HERMES_ORACLE_SYNC_SKILLS_TOOL"] = "1"
            self.assertTrue(checks["oracle_sync_skills"]())

    def test_a_hermes_without_the_mark_registers_all_the_same(self):
        if hasattr(self.registry_mod, "no_cache_check_fn"):
            del self.registry_mod.no_cache_check_fn
        checks = self._register()
        self.assertEqual(len(checks), 8)
        self.assertIs(
            checks["oracle_sync_skills"], oracle_plugin._registry_sync_tool_check_fn
        )

    def test_a_mark_that_fails_does_not_stop_the_registration(self):
        def broken(fn):
            raise RuntimeError("no")

        self.registry_mod.no_cache_check_fn = broken
        checks = self._register()
        self.assertEqual(len(checks), 8)
        self.assertIs(
            checks["oracle_sync_skills"], oracle_plugin._registry_sync_tool_check_fn
        )


class TestRegistryToolHandler(unittest.TestCase):
    def setUp(self):
        oracle_plugin._reset_registration_state()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def tearDown(self):
        oracle_plugin._reset_registration_state()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def _live(self, sid):
        p = oracle_plugin.OracleMemoryProvider()
        p._pool = MagicMock()
        p._initialized = True
        p._session_id = sid
        oracle_plugin._register_live_provider(p)
        return p

    def test_routes_to_live_provider_of_the_session(self):
        live = self._live("sess-A")
        live.handle_tool_call = MagicMock(return_value='{"ok": true}')
        handler = oracle_plugin._make_registry_tool_handler("oracle_search")
        result = handler({"query": "x"}, session_id="sess-A")
        self.assertEqual(result, '{"ok": true}')
        live.handle_tool_call.assert_called_once_with("oracle_search", {"query": "x"})

    def test_no_provider_returns_not_available_json(self):
        handler = oracle_plugin._make_registry_tool_handler("oracle_add")
        result = json.loads(handler({"content": "x"}, session_id="nobody"))
        self.assertIn("error", result)
        self.assertIn("not available", result["error"])


class TestRegistryToolCheckFn(unittest.TestCase):
    def tearDown(self):
        oracle_plugin._reset_registration_state()

    def test_false_when_no_registry_provider(self):
        oracle_plugin._REGISTRY_PROVIDER = None
        self.assertFalse(oracle_plugin._registry_tool_check_fn())

    def test_tracks_provider_availability(self):
        provider = MagicMock()
        oracle_plugin._REGISTRY_PROVIDER = provider
        provider.is_available.return_value = True
        self.assertTrue(oracle_plugin._registry_tool_check_fn())
        provider.is_available.return_value = False
        self.assertFalse(oracle_plugin._registry_tool_check_fn())


class TestSyncSkillsToolOnRequest(unittest.TestCase):
    """#28 item 4: oracle_sync_skills is an operator action with the largest
    schema of the tool set. Its copy in the 'oracle' toolset is offered only
    where the profile asks for it with HERMES_ORACLE_SYNC_SKILLS_TOOL, as the
    provider's own tool list already does. The other seven tools do not depend
    on the setting."""

    NAME = "HERMES_ORACLE_SYNC_SKILLS_TOOL"

    def setUp(self):
        oracle_plugin._reset_registration_state()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()
        self.ctx = MagicMock()
        oracle_plugin.register(self.ctx)
        self.checks = {
            c.kwargs["name"]: c.kwargs["check_fn"]
            for c in self.ctx.register_tool.call_args_list
        }
        self.all_names = [s["name"] for s in oracle_plugin.TOOL_SCHEMAS]

    def tearDown(self):
        oracle_plugin._reset_registration_state()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def _offered(self, setting=None, available=True):
        """The tools Hermes lists for a session: those whose check_fn passes
        (tools.registry.get_definitions), with the profile's setting as given."""
        secrets = {} if setting is None else {self.NAME: setting}
        with (
            patch.object(
                oracle_plugin,
                "get_secret",
                side_effect=lambda k, d=None: secrets.get(k, d),
            ),
            patch.object(
                oracle_plugin._REGISTRY_PROVIDER, "is_available", return_value=available
            ),
            patch.dict(os.environ),
        ):
            os.environ.pop(self.NAME, None)
            return [name for name in self.all_names if self.checks[name]()]

    def test_absent_from_the_default_toolset(self):
        offered = self._offered()
        self.assertNotIn("oracle_sync_skills", offered)
        self.assertEqual(
            offered, [n for n in self.all_names if n != "oracle_sync_skills"]
        )
        self.assertEqual(len(offered), len(oracle_plugin.TOOL_SCHEMAS) - 1)

    def test_present_when_requested(self):
        self.assertEqual(self._offered(setting="1"), self.all_names)

    def test_setting_values(self):
        for value in ("1", "true", "yes", "on", " TRUE "):
            self.assertIn("oracle_sync_skills", self._offered(setting=value), value)
        for value in ("", "0", "false", "no", "off"):
            self.assertNotIn("oracle_sync_skills", self._offered(setting=value), value)

    def test_setting_is_read_from_the_environment_too(self):
        with (
            patch.object(oracle_plugin, "get_secret", return_value=None),
            patch.object(
                oracle_plugin._REGISTRY_PROVIDER, "is_available", return_value=True
            ),
            patch.dict(os.environ, {self.NAME: "yes"}),
        ):
            self.assertTrue(self.checks["oracle_sync_skills"]())

    def test_the_profile_setting_wins_over_the_environment(self):
        with (
            patch.object(oracle_plugin, "get_secret", side_effect={self.NAME: "0"}.get),
            patch.object(
                oracle_plugin._REGISTRY_PROVIDER, "is_available", return_value=True
            ),
            patch.dict(os.environ, {self.NAME: "1"}),
        ):
            self.assertFalse(self.checks["oracle_sync_skills"]())

    def test_a_request_does_not_override_availability(self):
        # No driver or no OCI_DB_* settings: no oracle_* tool is offered,
        # whatever the profile asks for.
        self.assertEqual(self._offered(setting="1", available=False), [])
        oracle_plugin._REGISTRY_PROVIDER = None
        with patch.object(
            oracle_plugin, "get_secret", side_effect={self.NAME: "1"}.get
        ):
            self.assertFalse(self.checks["oracle_sync_skills"]())

    def test_only_sync_skills_depends_on_the_setting(self):
        for name in self.all_names:
            if name == "oracle_sync_skills":
                self.assertIs(
                    self.checks[name], oracle_plugin._registry_sync_tool_check_fn
                )
            else:
                self.assertIs(
                    self.checks[name], oracle_plugin._registry_tool_check_fn, name
                )

    def test_still_registered_with_its_schema_untouched(self):
        # Registered either way, so a profile that asks for it needs no
        # restart-time decision; the schema Hermes shows is the full one.
        schemas = {
            c.kwargs["name"]: c.kwargs["schema"]
            for c in self.ctx.register_tool.call_args_list
        }
        self.assertEqual(
            self.ctx.register_tool.call_count, len(oracle_plugin.TOOL_SCHEMAS)
        )
        want = next(
            s for s in oracle_plugin.TOOL_SCHEMAS if s["name"] == "oracle_sync_skills"
        )
        self.assertIs(schemas["oracle_sync_skills"], want)

    def test_a_call_that_arrives_anyway_is_refused(self):
        # A session that kept the tool from before the setting was turned off
        # reaches the provider's own refusal, which names the setting.
        live = oracle_plugin.OracleMemoryProvider()
        live._pool = MagicMock()
        live._initialized = True
        live._session_id = "sess-sync"
        live._tuning = dict(
            oracle_plugin._read_tuning(use_module_values=True), sync_skills_tool=False
        )
        live.sync_skills = MagicMock()
        oracle_plugin._register_live_provider(live)
        handlers = {
            c.kwargs["name"]: c.kwargs["handler"]
            for c in self.ctx.register_tool.call_args_list
        }
        out = handlers["oracle_sync_skills"]({}, session_id="sess-sync")
        self.assertIn(self.NAME, out)
        self.assertIn("not offered", out)
        live.sync_skills.assert_not_called()


class TestMemoryBlockWithheld(unittest.TestCase):
    def test_true_when_memory_absent(self):
        saved = _install_hermes_cli(
            platform_toolsets={"cli": ["files", "web"]},
            enabled=["files", "web"],
        )
        try:
            self.assertTrue(oracle_plugin._memory_block_withheld("cli"))
        finally:
            _restore_modules(saved)

    def test_false_when_memory_present(self):
        saved = _install_hermes_cli(
            platform_toolsets={"cli": ["memory", "files"]},
            enabled=["memory", "files"],
        )
        try:
            self.assertFalse(oracle_plugin._memory_block_withheld("cli"))
        finally:
            _restore_modules(saved)

    def test_false_when_platform_has_no_saved_list(self):
        saved = _install_hermes_cli(platform_toolsets={}, enabled=[])
        try:
            self.assertFalse(oracle_plugin._memory_block_withheld("cli"))
        finally:
            _restore_modules(saved)

    def test_desktop_resolves_as_cli(self):
        saved = _install_hermes_cli(
            platform_toolsets={"cli": ["files"]},
            enabled=["files"],
        )
        try:
            self.assertTrue(oracle_plugin._memory_block_withheld("desktop"))
        finally:
            _restore_modules(saved)

    def test_false_on_exception(self):
        saved = _install_hermes_cli(load_config_raises=True)
        try:
            self.assertFalse(oracle_plugin._memory_block_withheld("cli"))
        finally:
            _restore_modules(saved)


class TestPreLlmCallHook(unittest.TestCase):
    def _provider(self):
        p = oracle_plugin.OracleMemoryProvider()
        p._tuning = {"optional_rules": frozenset()}
        return p

    def test_none_when_not_first_turn(self):
        p = self._provider()
        with patch.object(oracle_plugin, "_memory_block_withheld", return_value=True):
            self.assertIsNone(p.pre_llm_call(platform="cli", is_first_turn=False))

    def test_none_when_block_present(self):
        p = self._provider()
        with patch.object(oracle_plugin, "_memory_block_withheld", return_value=False):
            self.assertIsNone(p.pre_llm_call(platform="cli", is_first_turn=True))

    def test_injects_rules_when_withheld_on_first_turn(self):
        p = self._provider()
        with (
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=True),
            patch.object(oracle_plugin, "_TOOLSET_REGISTERED", True),
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False),
        ):
            result = p.pre_llm_call(platform="cli", is_first_turn=True)
        assert isinstance(result, dict), result
        self.assertIn("context", result)
        self.assertIn("# Oracle 26ai Memory Rules", result["context"])
        self.assertIn("'memory' toolset", result["context"])
        # Healthy gated session: the tools do reach the model, so the note must
        # not cry warning (#38).
        self.assertNotIn("WARNING", result["context"])

    def test_warns_when_oracle_toolset_also_disabled(self):
        p = self._provider()
        with (
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=True),
            patch.object(oracle_plugin, "_TOOLSET_REGISTERED", True),
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=True),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as logs,
        ):
            result = p.pre_llm_call(platform="cli", is_first_turn=True)
        assert isinstance(result, dict), result
        context = result["context"]
        self.assertIn("# Oracle 26ai Memory Rules", context)
        # Loud, actionable: names the situation, the fix, and what not to do.
        self.assertIn("WARNING: no oracle_* tool is offered", context)
        self.assertIn("'oracle' toolset is disabled for this platform", context)
        # #71: what Hermes resolves, not the command it refuses, and worded as
        # what an operator or the user can do, not as an order to the agent.
        self.assertIn(
            oracle_plugin._oracle_tools_fix("disabled", "cli", audience="agent"),
            context,
        )
        self.assertNotIn(oracle_plugin._oracle_tools_fix("disabled", "cli"), context)
        self.assertNotIn("hermes tools enable oracle", context)
        self.assertIn("MEMORY.md", context)
        self.assertTrue(
            any(
                "no oracle_* tool can reach this session" in line
                for line in logs.output
            ),
            logs.output,
        )

    def test_warns_when_registry_copy_never_registered(self):
        p = self._provider()
        with (
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=True),
            patch.object(oracle_plugin, "_TOOLSET_REGISTERED", False),
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False),
            self.assertLogs(oracle_plugin.logger, level="WARNING") as logs,
        ):
            result = p.pre_llm_call(platform="cli", is_first_turn=True)
        assert isinstance(result, dict), result
        context = result["context"]
        self.assertIn("WARNING: no oracle_* tool is offered", context)
        self.assertIn("did not register in this process", context)
        self.assertTrue(
            any(
                "no oracle_* tool can reach this session" in line
                for line in logs.output
            ),
            logs.output,
        )

    def test_no_warning_logged_when_tools_reach_the_session(self):
        p = self._provider()
        with (
            patch.object(oracle_plugin, "_memory_block_withheld", return_value=True),
            patch.object(oracle_plugin, "_TOOLSET_REGISTERED", True),
            patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False),
        ):
            with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
                result = p.pre_llm_call(platform="cli", is_first_turn=True)
        self.assertIsNotNone(result)


class TestPreToolCallHook(unittest.TestCase):
    def test_none_without_oracle_only(self):
        p = oracle_plugin.OracleMemoryProvider()
        p._tuning = {"optional_rules": frozenset()}
        self.assertIsNone(p.pre_tool_call(tool_name="memory", args={}))

    def _oracle_only_provider(self):
        p = oracle_plugin.OracleMemoryProvider()
        p._tuning = {"optional_rules": frozenset({"oracle_only"})}
        return p

    def test_blocks_builtin_memory_tool(self):
        p = self._oracle_only_provider()
        result = p.pre_tool_call(tool_name="memory", args={})
        self.assertEqual(result["action"], "block")
        self.assertIn("HERMES_ORACLE_OPTIONAL_RULES", result["message"])

    def test_blocks_write_file_on_memory_file(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "hermes"
            (home / "memories").mkdir(parents=True)
            p = self._oracle_only_provider()
            p._hermes_home = home
            result = p.pre_tool_call(
                tool_name="write_file",
                args={"path": str(home / "memories" / "MEMORY.md")},
            )
            self.assertEqual(result["action"], "block")
            self.assertIn("oracle_only", result["message"])

    def test_blocks_patch_on_user_file(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "hermes"
            (home / "memories").mkdir(parents=True)
            p = self._oracle_only_provider()
            p._hermes_home = home
            result = p.pre_tool_call(
                tool_name="patch", args={"file": str(home / "memories" / "USER.md")}
            )
            self.assertEqual(result["action"], "block")

    def test_allows_unrelated_file(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "hermes"
            (home / "memories").mkdir(parents=True)
            p = self._oracle_only_provider()
            p._hermes_home = home
            self.assertIsNone(
                p.pre_tool_call(
                    tool_name="write_file", args={"path": str(Path(td) / "notes.txt")}
                )
            )


class TestOracleToolsetDisabled(unittest.TestCase):
    """The mirror of Hermes' resolution for the plugin's own 'oracle' toolset
    (#38): only a successful resolution that leaves 'oracle' out counts."""

    def test_true_when_oracle_absent_from_saved_list(self):
        saved = _install_hermes_cli(
            platform_toolsets={"cli": ["browser", "file", "web"]},
            enabled={"browser", "file", "web"},
        )
        try:
            self.assertTrue(oracle_plugin._oracle_toolset_disabled("cli"))
        finally:
            _restore_modules(saved)

    def test_false_when_oracle_present(self):
        saved = _install_hermes_cli(
            platform_toolsets={"cli": ["browser", "file", "web", "oracle"]},
            enabled={"browser", "file", "web", "oracle"},
        )
        try:
            self.assertFalse(oracle_plugin._oracle_toolset_disabled("cli"))
        finally:
            _restore_modules(saved)

    def test_false_when_platform_has_no_saved_list(self):
        # No saved list: plugin toolsets default on, memory included or not.
        saved = _install_hermes_cli(platform_toolsets={}, enabled=set())
        try:
            self.assertFalse(oracle_plugin._oracle_toolset_disabled("cli"))
        finally:
            _restore_modules(saved)

    def test_desktop_resolves_as_cli(self):
        saved = _install_hermes_cli(
            platform_toolsets={"cli": ["browser"]},
            enabled={"browser"},
        )
        try:
            self.assertTrue(oracle_plugin._oracle_toolset_disabled("desktop"))
        finally:
            _restore_modules(saved)

    def test_false_on_exception(self):
        saved = _install_hermes_cli(load_config_raises=True)
        try:
            self.assertFalse(oracle_plugin._oracle_toolset_disabled("cli"))
        finally:
            _restore_modules(saved)


class TestGatedSessionSimulation(unittest.TestCase):
    """#38 end to end, without a database: a session whose platform toolset
    list has no 'memory' entry still gets the eight oracle_* tools (registry
    copy under the plugin's own toolset) and the rule block (pre_llm_call),
    and a tool call through the registry handler reaches the live provider."""

    def setUp(self):
        oracle_plugin._reset_registration_state()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def tearDown(self):
        oracle_plugin._reset_registration_state()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def _gated_config(self, *, oracle_enabled=True):
        """A saved cli list without 'memory'; 'oracle' in or out of the resolved
        set as the argument says."""
        enabled = {"browser", "file", "web"} | ({"oracle"} if oracle_enabled else set())
        return _install_hermes_cli(
            platform_toolsets={"cli": ["browser", "file", "web"]},
            enabled=enabled,
        )

    def test_tools_and_rules_present_with_memory_toolset_off(self):
        saved = self._gated_config()
        try:
            mock_ctx = MagicMock()
            oracle_plugin.register(mock_ctx)

            # The eight oracle_* tools are registered under the plugin's own
            # 'oracle' toolset — independent of the gated-off 'memory' one.
            self.assertEqual(
                mock_ctx.register_tool.call_count, len(oracle_plugin.TOOL_SCHEMAS)
            )
            names = [c.kwargs["name"] for c in mock_ctx.register_tool.call_args_list]
            self.assertEqual(names, [s["name"] for s in oracle_plugin.TOOL_SCHEMAS])
            self.assertTrue(
                all(
                    c.kwargs["toolset"] == "oracle"
                    for c in mock_ctx.register_tool.call_args_list
                )
            )
            self.assertTrue(oracle_plugin._TOOLSET_REGISTERED)

            # The rule block arrives through pre_llm_call, and says the tools
            # are available (they are: registry copy + enabled toolset).
            provider = mock_ctx.register_memory_provider.call_args[0][0]
            result = provider.pre_llm_call(platform="cli", is_first_turn=True)
            self.assertIsInstance(result, dict)
            self.assertIn("# Oracle 26ai Memory Rules", result["context"])
            self.assertNotIn("WARNING", result["context"])
        finally:
            _restore_modules(saved)

    def test_registry_handler_reaches_the_live_provider(self):
        saved = self._gated_config()
        try:
            mock_ctx = MagicMock()
            oracle_plugin.register(mock_ctx)
            handlers = {
                c.kwargs["name"]: c.kwargs["handler"]
                for c in mock_ctx.register_tool.call_args_list
            }

            live = oracle_plugin.OracleMemoryProvider()
            live._pool = MagicMock()
            live._session_id = "sess-gated"
            live.handle_tool_call = MagicMock(return_value='{"result": "ok"}')
            oracle_plugin._register_live_provider(live)

            out = handlers["oracle_search"]({"query": "x"}, session_id="sess-gated")
            self.assertEqual(out, '{"result": "ok"}')
            live.handle_tool_call.assert_called_once_with(
                "oracle_search", {"query": "x"}
            )
        finally:
            _restore_modules(saved)

    def test_warning_path_when_oracle_toolset_also_off(self):
        saved = self._gated_config(oracle_enabled=False)
        try:
            mock_ctx = MagicMock()
            oracle_plugin.register(mock_ctx)
            provider = mock_ctx.register_memory_provider.call_args[0][0]
            with self.assertLogs(oracle_plugin.logger, level="WARNING"):
                result = provider.pre_llm_call(platform="cli", is_first_turn=True)
            self.assertIn("WARNING: no oracle_* tool is offered", result["context"])
            # #71: `hermes tools enable oracle` is refused by Hermes ("Unknown
            # toolset 'oracle'"); the warning names the config entries instead,
            # as something an operator or the user can do.
            self.assertIn(
                "An operator or the user can switch the tools back on by taking `oracle` out of "
                "`agent.disabled_toolsets` in the Hermes config.yaml and, where the list "
                "`platform_toolsets.cli` exists, adding `oracle` to it",
                result["context"],
            )
            self.assertIn("Do not make this change yourself", result["context"])
            self.assertNotIn("hermes tools enable oracle", result["context"])
        finally:
            _restore_modules(saved)

    def test_normal_setup_unchanged_with_memory_on(self):
        # memory present: nothing withheld, so pre_llm_call stays silent even
        # though the registry copy exists (redundant but harmless, README).
        saved = _install_hermes_cli(
            platform_toolsets={"cli": ["memory", "browser"]},
            enabled={"memory", "browser", "oracle"},
        )
        try:
            mock_ctx = MagicMock()
            oracle_plugin.register(mock_ctx)
            self.assertEqual(
                mock_ctx.register_tool.call_count, len(oracle_plugin.TOOL_SCHEMAS)
            )
            provider = mock_ctx.register_memory_provider.call_args[0][0]
            self.assertIsNone(provider.pre_llm_call(platform="cli", is_first_turn=True))
        finally:
            _restore_modules(saved)


class _BareCtxWithoutRegisterTool:
    """A PluginContext shape from a Hermes build without register_tool (#38)."""

    def __init__(self):
        self.providers = []
        self.hooks = []

    def register_memory_provider(self, provider):
        self.providers.append(provider)

    def register_hook(self, name, fn):
        self.hooks.append(name)


class TestRegisterWarnings(unittest.TestCase):
    def setUp(self):
        oracle_plugin._reset_registration_state()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def tearDown(self):
        oracle_plugin._reset_registration_state()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def test_warns_once_when_register_tool_is_absent(self):
        ctx = _BareCtxWithoutRegisterTool()
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            oracle_plugin.register(ctx)
            oracle_plugin.register(ctx)  # second load must not re-warn
        self.assertEqual(len(ctx.providers), 2)  # provider still registers
        self.assertEqual(len([h for h in ctx.hooks if h == "pre_llm_call"]), 2)
        warnings = [
            line for line in logs.output if "no PluginContext.register_tool" in line
        ]
        self.assertEqual(len(warnings), 1, logs.output)
        self.assertFalse(oracle_plugin._TOOLSET_REGISTERED)

    def test_warns_naming_tools_that_failed_to_register(self):
        mock_ctx = MagicMock()
        mock_ctx.register_tool.side_effect = lambda **kwargs: (
            (_ for _ in ()).throw(RuntimeError("duplicate name"))
            if kwargs.get("name") == "oracle_add"
            else None
        )
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            oracle_plugin.register(mock_ctx)
        self.assertTrue(oracle_plugin._TOOLSET_REGISTERED)  # guard still set
        joined = "\n".join(logs.output)
        self.assertIn("oracle_add", joined)
        self.assertIn("failed to register", joined)


# --- #71: what a session is told when the oracle_* tools do not reach it -----

_MEMORY_ROW = {
    "content": "The deploy window is Tuesday",
    "target": "memory",
    "score": 0.9,
    "memory_id": "fact_1",
}
_SKILL_ROW = {"name": "deploy-runbook", "description": "How to deploy", "score": 0.5}
# What master renders for the two rows above, byte for byte.
_MASTER_MEMORY_LINE = '<retrieved_memory id="fact_1" target="memory" score="0.9">The deploy window is Tuesday</retrieved_memory>'
_MASTER_HEADING = (
    "### Skills in the shared corpus that may apply (load one with oracle_load_skill)"
)
_MASTER_SKILL_LINE = (
    '<retrieved_skill name="deploy-runbook" score="0.5">How to deploy</retrieved_skill>'
)
_MASTER_BOTH = "\n".join(
    ("## Oracle 26ai Memory", _MASTER_MEMORY_LINE, _MASTER_HEADING, _MASTER_SKILL_LINE)
)
_MASTER_SKILLS_ONLY = "\n".join(
    ("## Oracle 26ai Memory", _MASTER_HEADING, _MASTER_SKILL_LINE)
)
_MASTER_MEMORY_ONLY = "\n".join(("## Oracle 26ai Memory", _MASTER_MEMORY_LINE))

_GATED = {"cli": ["browser", "file", "web"]}  # a saved list without 'memory'
_TOOL_NAME_RE = re.compile(r"oracle_[a-z*]")
# What a fix names: a configuration key, the file, or a command. A sentence the
# model reads that carries one of these must say whose change it is.
_FIX_MARKS = (
    "platform_toolsets",
    "disabled_toolsets",
    "config.yaml",
    "hermes tools",
    "hermes config",
)
# The texts the tests below pin, word for word.
_WHO = "An operator or the user can switch the tools back on"
_NOT_YOURS = (
    "Do not make this change yourself: tell the user when the missing tools matter for what they asked, "
    "and change the Hermes configuration only if the user asks you to."
)
_POINTER = "the operator can switch the tools back on, not you: see this session's first note or the README"
_HEADING_WITHOUT_TOOLS = (
    "### Skills in the shared corpus that may apply (listed for reference: they cannot be loaded in this "
    f"session; {_POINTER})"
)
_ROWS_LINE = (
    "(No Oracle memory tool is offered in this session: these rows are cut to a fixed length and cannot be "
    "opened in full.)"
)
_ROWS_LINE_WITH_POINTER = _ROWS_LINE[:-2] + f"; {_POINTER}.)"
# Hermes's defaults for a platform without a saved list, as far as these tests
# need them: the built-in 'memory' toolset and the plugin's own toolset are on.
_DEFAULTS = {
    "cli": {"browser", "file", "web", "memory", "oracle"},
    "telegram": {"browser", "file", "web", "memory", "oracle"},
}


def _sentences(text):
    flat = " ".join(text.split())
    return [
        part.strip()
        for part in re.split(r"(?<=[.!?])\s+(?=[A-Z(#-])", flat)
        if part.strip()
    ]


def _session_provider(platform="cli", session_id="sess-71"):
    """A provider as initialize() leaves it for a session of *platform*."""
    p = oracle_plugin.OracleMemoryProvider()
    p._tuning = {"optional_rules": frozenset()}
    p._platform = platform
    p._session_id = session_id
    return p


class _ToolsetCase(unittest.TestCase):
    def setUp(self):
        oracle_plugin._reset_registration_state()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()
        self._saved = None

    def tearDown(self):
        if self._saved is not None:
            _restore_modules(self._saved)
        oracle_plugin._reset_registration_state()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def _install(self, **kwargs):
        if self._saved is not None:
            _restore_modules(self._saved)
        self._saved = _install_hermes_cli(**kwargs)

    def _hermes(
        self, *, memory=False, oracle=True, registered=True, reads=None, raises=False
    ):
        """A fake Hermes whose cli platform has a saved list; 'memory' and
        'oracle' resolve as the arguments say."""
        enabled = (
            {"browser", "file", "web"}
            | ({"memory"} if memory else set())
            | ({"oracle"} if oracle else set())
        )
        saved_list = (
            dict(_GATED)
            if not memory
            else {"cli": ["browser", "file", "web", "memory"]}
        )
        self._install(
            platform_toolsets=saved_list,
            enabled=enabled,
            load_config_raises=raises,
            reads=reads,
        )
        oracle_plugin._TOOLSET_REGISTERED = registered

    def _no_saved_list(self, disabled, *, registered=True, reads=None):
        """A fake Hermes with no saved toolset list at all: every platform
        resolves to its defaults minus what agent.disabled_toolsets names."""
        self._install(
            platform_toolsets={},
            enabled=None,
            defaults=_DEFAULTS,
            disabled=disabled,
            reads=reads,
        )
        oracle_plugin._TOOLSET_REGISTERED = registered


class TestRecallNamesAToolOnlyWhenItReachesTheSession(_ToolsetCase):
    """#71 point 1: the skills heading of recall names oracle_load_skill only
    when the tool reaches the session. Unknown stays "available", as in the
    first-turn check (#52)."""

    def test_reachable_through_the_memory_toolset_is_byte_identical_to_master(self):
        self._hermes(memory=True, oracle=False)
        p = _session_provider()
        self.assertEqual(p._render_recall([_MEMORY_ROW], [_SKILL_ROW]), _MASTER_BOTH)
        self.assertEqual(p._render_recall([], [_SKILL_ROW]), _MASTER_SKILLS_ONLY)

    def test_reachable_through_the_plugins_own_toolset_is_byte_identical_to_master(
        self,
    ):
        self._hermes(memory=False, oracle=True)
        p = _session_provider()
        self.assertEqual(p._render_recall([_MEMORY_ROW], [_SKILL_ROW]), _MASTER_BOTH)

    def test_unknown_state_is_byte_identical_to_master(self):
        # No Hermes to ask (the plain test environment).
        self.assertEqual(
            _session_provider()._render_recall([_MEMORY_ROW], [_SKILL_ROW]),
            _MASTER_BOTH,
        )
        # A provider that was never told its platform.
        self._hermes(memory=False, oracle=False)
        self.assertEqual(
            _session_provider(platform="")._render_recall([_MEMORY_ROW], [_SKILL_ROW]),
            _MASTER_BOTH,
        )
        # The resolution cannot run.
        self._hermes(memory=False, oracle=False, raises=True)
        self.assertEqual(
            _session_provider()._render_recall([_MEMORY_ROW], [_SKILL_ROW]),
            _MASTER_BOTH,
        )
        # A platform Hermes has no defaults for (a sub-agent's): it resolves
        # to next to nothing, and that is not "off".
        self._no_saved_list(["memory", "oracle"])
        self.assertEqual(
            _session_provider(platform="subagent")._render_recall(
                [_MEMORY_ROW], [_SKILL_ROW]
            ),
            _MASTER_BOTH,
        )

    def _assert_unreachable(self, out):
        self.assertIsNone(
            _TOOL_NAME_RE.search(out), out
        )  # no oracle_* tool is named at all
        lines = out.split("\n")
        self.assertEqual(lines[0], "## Oracle 26ai Memory")
        heading = [
            line
            for line in lines
            if line.startswith("### Skills in the shared corpus that may apply")
        ]
        self.assertEqual(heading, [_HEADING_WITHOUT_TOOLS], out)
        # Sent on every turn: no configuration key, file or command in it.
        for mark in _FIX_MARKS:
            self.assertNotIn(mark, out)
        # The rows are the same lines as before; only the heading and one note differ.
        self.assertEqual(
            lines,
            [
                "## Oracle 26ai Memory",
                _ROWS_LINE,
                _MASTER_MEMORY_LINE,
                _HEADING_WITHOUT_TOOLS,
                _MASTER_SKILL_LINE,
            ],
        )

    def test_toolset_disabled_for_the_platform(self):
        self._hermes(memory=False, oracle=False)
        self._assert_unreachable(
            _session_provider()._render_recall([_MEMORY_ROW], [_SKILL_ROW])
        )

    def test_toolset_not_registered(self):
        self._hermes(memory=False, oracle=True, registered=False)
        self._assert_unreachable(
            _session_provider()._render_recall([_MEMORY_ROW], [_SKILL_ROW])
        )

    def test_no_saved_list_and_both_toolsets_in_agent_disabled_toolsets(self):
        self._no_saved_list(["memory", "oracle"])
        self._assert_unreachable(
            _session_provider()._render_recall([_MEMORY_ROW], [_SKILL_ROW])
        )
        self._assert_unreachable(
            _session_provider(platform="telegram")._render_recall(
                [_MEMORY_ROW], [_SKILL_ROW]
            )
        )

    def test_the_per_turn_text_is_short(self):
        self.assertEqual(oracle_plugin._oracle_tools_fix(audience="pointer"), _POINTER)
        # The heading was 292 characters when it carried the configuration key
        # (first round); the rows line with the fix in it was 288.
        self.assertLess(len(_HEADING_WITHOUT_TOOLS), 210)
        self.assertLess(len(_ROWS_LINE), 130)
        self.assertLess(len(_ROWS_LINE_WITH_POINTER), 220)

    def test_rows_that_cannot_be_opened_are_said_so_once_in_one_line(self):
        self._hermes(memory=False, oracle=False)
        out = _session_provider()._render_recall(
            [_MEMORY_ROW, dict(_MEMORY_ROW, memory_id="fact_2")], [_SKILL_ROW]
        )
        notes = [line for line in out.split("\n") if "cannot be opened in full" in line]
        self.assertEqual(notes, [_ROWS_LINE], out)
        self.assertEqual(
            out.split("\n")[1], _ROWS_LINE
        )  # right under the block heading

    def test_the_cut_itself_is_unchanged(self):
        long_row = dict(_MEMORY_ROW, content="A" * 400)
        cut = "A" * (oracle_plugin._RECALL_MEMORY_CHARS - 3) + "..."
        self._hermes(memory=False, oracle=False)
        self.assertIn(
            f">{cut}</retrieved_memory>",
            _session_provider()._render_recall([long_row], []),
        )
        self._hermes(memory=True)
        self.assertIn(
            f">{cut}</retrieved_memory>",
            _session_provider()._render_recall([long_row], []),
        )

    def test_no_skills_recalled_is_unchanged_where_the_tools_reach_the_session(self):
        for kwargs in ({"memory": True}, {"memory": False, "oracle": True}):
            self._hermes(**kwargs)
            p = _session_provider()
            self.assertEqual(
                p._render_recall([_MEMORY_ROW], []), _MASTER_MEMORY_ONLY, kwargs
            )
            self.assertEqual(p._render_recall([], []), "", kwargs)
        self.assertEqual(
            _session_provider(platform="")._render_recall([_MEMORY_ROW], []),
            _MASTER_MEMORY_ONLY,
        )

    def test_nothing_recalled_is_empty_in_every_state(self):
        for kwargs in (
            {"memory": True},
            {"memory": False, "oracle": True},
            {"memory": False, "oracle": False},
            {"memory": False, "oracle": True, "registered": False},
        ):
            self._hermes(**kwargs)
            self.assertEqual(_session_provider()._render_recall([], []), "", kwargs)

    def test_rows_only_without_the_tools_gain_the_one_line_with_the_pointer(self):
        # No skills heading follows, so the note is the one place left for it.
        self._hermes(memory=False, oracle=False)
        out = _session_provider()._render_recall([_MEMORY_ROW], [])
        self.assertEqual(
            out.split("\n"),
            ["## Oracle 26ai Memory", _ROWS_LINE_WITH_POINTER, _MASTER_MEMORY_LINE],
        )
        self.assertIsNone(_TOOL_NAME_RE.search(out), out)
        for mark in _FIX_MARKS:
            self.assertNotIn(mark, out)

    def test_the_pointer_is_given_once_per_block(self):
        self._hermes(memory=False, oracle=False)
        p = _session_provider()
        for rows, skills in (
            ([_MEMORY_ROW], [_SKILL_ROW]),
            ([_MEMORY_ROW], []),
            ([], [_SKILL_ROW]),
        ):
            self.assertEqual(p._render_recall(rows, skills).count(_POINTER), 1)


class TestRecallReadsNoConfigPerTurn(_ToolsetCase):
    """#71: recall runs on every turn; the state is resolved once per session
    (by the first-turn check where it ran) and kept."""

    def test_the_first_turn_check_is_reused(self):
        reads: list = []
        self._hermes(memory=False, oracle=False, reads=reads)
        p = _session_provider()
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p.pre_llm_call(platform="cli", is_first_turn=True, session_id="sess-71")
        after_first_turn = len(reads)
        self.assertGreater(after_first_turn, 0)
        for turn in range(5):
            self.assertIsNone(
                p.pre_llm_call(
                    platform="cli", is_first_turn=False, session_id="sess-71"
                )
            )
            out = p._render_recall([_MEMORY_ROW], [_SKILL_ROW])
            self.assertIn("listed for reference", out, turn)
        self.assertEqual(len(reads), after_first_turn)

    def test_the_first_turn_check_reaches_the_live_provider_of_the_session(self):
        # The hook is bound to one provider instance; the session may be
        # served by another one.
        reads: list = []
        self._hermes(memory=False, oracle=False, reads=reads)
        hook_owner = _session_provider(session_id="some-other-session")
        serving = _session_provider(session_id="sess-71")
        serving._pool = MagicMock()
        oracle_plugin._register_live_provider(serving)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            hook_owner.pre_llm_call(
                platform="cli", is_first_turn=True, session_id="sess-71"
            )
        before = len(reads)
        self.assertIn("listed for reference", serving._render_recall([], [_SKILL_ROW]))
        self.assertEqual(len(reads), before)

    def test_a_healthy_first_turn_is_reused_too(self):
        reads: list = []
        self._hermes(memory=False, oracle=True, reads=reads)
        p = _session_provider()
        self.assertIsNotNone(
            p.pre_llm_call(platform="cli", is_first_turn=True, session_id="sess-71")
        )
        before = len(reads)
        for _ in range(4):
            self.assertEqual(
                p._render_recall([_MEMORY_ROW], [_SKILL_ROW]), _MASTER_BOTH
            )
        self.assertEqual(len(reads), before)

    def test_a_session_the_check_did_not_see_resolves_once(self):
        # A resumed session has no first turn in this process.
        for install in (
            lambda reads: self._hermes(memory=False, oracle=False, reads=reads),
            lambda reads: self._no_saved_list(["memory", "oracle"], reads=reads),
        ):
            reads: list = []
            install(reads)
            p = _session_provider()
            self.assertIn(
                "listed for reference", p._render_recall([_MEMORY_ROW], [_SKILL_ROW])
            )
            after_first_recall = len(reads)
            self.assertGreater(after_first_recall, 0)
            self.assertLessEqual(
                after_first_recall, 2
            )  # the two mirrors of #38/#52, one read each
            for _ in range(6):
                p._render_recall([_MEMORY_ROW], [_SKILL_ROW])
                p._render_recall([_MEMORY_ROW], [])
            self.assertEqual(len(reads), after_first_recall)

    def test_nothing_recalled_reads_nothing(self):
        reads: list = []
        self._hermes(memory=False, oracle=False, reads=reads)
        self.assertEqual(_session_provider()._render_recall([], []), "")
        self.assertEqual(reads, [])

    def test_a_change_shows_in_the_next_session_not_in_this_one(self):
        self._hermes(memory=False, oracle=False)
        p = _session_provider()
        self.assertIn("listed for reference", p._render_recall([], [_SKILL_ROW]))
        # The operator switches the toolset back on. Hermes gives a running
        # session no new tools, and the heading keeps saying so.
        self._hermes(memory=False, oracle=True)
        self.assertIn("listed for reference", p._render_recall([], [_SKILL_ROW]))
        # A new session on a new provider resolves anew.
        self.assertEqual(
            _session_provider(session_id="sess-next")._render_recall([], [_SKILL_ROW]),
            _MASTER_SKILLS_ONLY,
        )
        # A new session on the same provider: its first-turn check, or the
        # reset that starts it, takes the new state.
        p.on_session_switch("sess-reset", reset=True)
        self.assertEqual(p._render_recall([], [_SKILL_ROW]), _MASTER_SKILLS_ONLY)

    def test_initialize_forgets_the_state_of_the_previous_session(self):
        p = _session_provider()
        p._tools_state = "disabled"
        with patch.object(
            oracle_plugin, "_derive_scope", side_effect=RuntimeError("stop here")
        ):
            with self.assertRaises(RuntimeError):
                p.initialize("sess-new", platform="telegram")
        self.assertEqual(p._platform, "telegram")
        self.assertIsNone(p._tools_state)


class TestNoSavedListFollowsAgentDisabledToolsets(_ToolsetCase):
    """#71: with no saved toolset list for the platform Hermes resolves the
    platform's defaults minus what agent.disabled_toolsets names. The two
    mirrors used to answer "not off" as soon as there was no list, so a session
    that had lost a toolset that way was told nothing."""

    def test_both_toolsets_named(self):
        self._no_saved_list(["memory", "oracle"])
        self.assertTrue(oracle_plugin._memory_block_withheld("cli"))
        self.assertTrue(oracle_plugin._oracle_toolset_disabled("cli"))
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            result = _session_provider().pre_llm_call(
                platform="cli", is_first_turn=True, session_id="sess-71"
            )
        self.assertIn(
            "WARNING: no oracle_* tool is offered in this session", result["context"]
        )
        self.assertIn(
            oracle_plugin._oracle_tools_fix("disabled", "cli", audience="agent"),
            result["context"],
        )
        self.assertTrue(
            any(
                oracle_plugin._oracle_tools_fix("disabled", "cli") in line
                for line in logs.output
            )
        )

    def test_only_memory_named_the_plugins_toolset_carries_the_tools(self):
        self._no_saved_list(["memory"])
        self.assertTrue(oracle_plugin._memory_block_withheld("cli"))
        self.assertFalse(oracle_plugin._oracle_toolset_disabled("cli"))
        p = _session_provider()
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            result = p.pre_llm_call(
                platform="cli", is_first_turn=True, session_id="sess-71"
            )
        # The rules digest is sent (it was not before), with the healthy note.
        self.assertIn("# Oracle 26ai Memory Rules", result["context"])
        self.assertNotIn("WARNING", result["context"])
        self.assertIn(
            "still available through the plugin's own 'oracle' toolset",
            result["context"],
        )
        self.assertEqual(p._render_recall([_MEMORY_ROW], [_SKILL_ROW]), _MASTER_BOTH)

    def test_only_memory_named_and_the_plugins_toolset_did_not_register(self):
        self._no_saved_list(["memory"], registered=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            result = _session_provider().pre_llm_call(
                platform="cli", is_first_turn=True
            )
        self.assertIn(
            "WARNING: no oracle_* tool is offered in this session", result["context"]
        )
        self.assertIn("did not register in this process", result["context"])

    def test_only_oracle_named_the_memory_toolset_carries_the_tools(self):
        self._no_saved_list(["oracle"])
        self.assertFalse(oracle_plugin._memory_block_withheld("cli"))
        self.assertTrue(
            oracle_plugin._oracle_toolset_disabled("cli")
        )  # true, and nothing asks
        p = _session_provider()
        with self.assertNoLogs(oracle_plugin.logger, level="WARNING"):
            self.assertIsNone(
                p.pre_llm_call(platform="cli", is_first_turn=True, session_id="sess-71")
            )
        self.assertEqual(p._render_recall([_MEMORY_ROW], [_SKILL_ROW]), _MASTER_BOTH)

    def test_nothing_named_is_as_before(self):
        for disabled in (None, [], ["web"]):
            self._no_saved_list(disabled)
            self.assertFalse(oracle_plugin._memory_block_withheld("cli"), disabled)
            self.assertFalse(oracle_plugin._oracle_toolset_disabled("cli"), disabled)
            self.assertIsNone(
                _session_provider().pre_llm_call(platform="cli", is_first_turn=True),
                disabled,
            )

    def test_a_platform_hermes_has_no_defaults_for_is_not_off(self):
        # Hermes resolves a sub-agent's or an empty platform name to next to
        # nothing, with or without agent.disabled_toolsets. Such a session has
        # its toolsets from elsewhere: unknown is not off.
        for disabled in ([], ["memory"], ["memory", "oracle"]):
            self._no_saved_list(disabled)
            for platform in ("subagent", "no-such-platform", ""):
                self.assertFalse(
                    oracle_plugin._memory_block_withheld(platform), (platform, disabled)
                )
            for platform in (
                "subagent",
                "no-such-platform",
            ):  # the hook takes "" as cli
                self.assertIsNone(
                    _session_provider(platform=platform).pre_llm_call(
                        platform=platform, is_first_turn=True
                    )
                )

    def test_the_defaults_are_asked_without_touching_the_loaded_configuration(self):
        seen = []
        self._no_saved_list(["memory", "oracle"])
        real = sys.modules["hermes_cli.tools_config"]._get_platform_tools
        loaded = sys.modules["hermes_cli.config"].load_config()
        sys.modules["hermes_cli.config"].load_config = lambda: loaded

        def spy(config, platform, include_default_mcp_servers=True):
            seen.append(
                (
                    config is loaded,
                    list((config.get("agent") or {}).get("disabled_toolsets") or []),
                )
            )
            return real(config, platform, include_default_mcp_servers)

        sys.modules["hermes_cli.tools_config"]._get_platform_tools = spy
        self.assertTrue(oracle_plugin._memory_block_withheld("cli"))
        self.assertEqual(seen, [(True, ["memory", "oracle"]), (False, [])])
        self.assertEqual(
            loaded["agent"]["disabled_toolsets"], ["memory", "oracle"]
        )  # not edited in place

    def test_a_failure_of_the_second_resolution_answers_false(self):
        self._no_saved_list(["memory", "oracle"])
        real = sys.modules["hermes_cli.tools_config"]._get_platform_tools
        calls = []

        def flaky(config, platform, include_default_mcp_servers=True):
            calls.append(platform)
            if len(calls) % 2 == 0:
                raise RuntimeError("cannot resolve the defaults")
            return real(config, platform, include_default_mcp_servers)

        sys.modules["hermes_cli.tools_config"]._get_platform_tools = flaky
        self.assertFalse(oracle_plugin._memory_block_withheld("cli"))
        self.assertFalse(oracle_plugin._oracle_toolset_disabled("cli"))
        self.assertEqual(len(calls), 4)

    def test_a_saved_list_is_answered_as_before(self):
        # The cases the mirrors already answered: what Hermes resolves from
        # the saved list, whatever agent.disabled_toolsets says, with one
        # resolution each and no second look at the defaults.
        for listed, enabled, memory_off, oracle_off in (
            (["file", "web"], {"file", "web", "oracle"}, True, False),
            (["file", "web"], {"file", "web"}, True, True),
            (["file", "memory"], {"file", "memory"}, False, True),
            (["file", "memory", "oracle"], {"file", "memory", "oracle"}, False, False),
            ([], set(), True, True),
        ):
            for disabled in (None, ["memory", "oracle"]):
                self._install(
                    platform_toolsets={"cli": listed},
                    enabled=enabled,
                    disabled=disabled,
                    defaults=_DEFAULTS,
                )
                calls = []
                real = sys.modules["hermes_cli.tools_config"]._get_platform_tools

                def counting(
                    config,
                    platform,
                    include_default_mcp_servers=True,
                    _real=real,
                    _calls=calls,
                ):
                    _calls.append(platform)
                    return _real(config, platform, include_default_mcp_servers)

                sys.modules["hermes_cli.tools_config"]._get_platform_tools = counting
                self.assertEqual(
                    oracle_plugin._memory_block_withheld("cli"),
                    memory_off,
                    (listed, disabled),
                )
                self.assertEqual(
                    oracle_plugin._oracle_toolset_disabled("cli"),
                    oracle_off,
                    (listed, disabled),
                )
                self.assertEqual(calls, ["cli", "cli"])

    def test_the_terminal_ui_resolves_the_cli_list_like_the_desktop_app(self):
        # Hermes runs a terminal-UI session as platform "tui" on the toolsets
        # of the cli list (run on 0.21.6 and 0.23.6), as it does for "desktop".
        self._hermes(memory=False, oracle=False)
        for platform in ("tui", "desktop", "cli"):
            self.assertTrue(oracle_plugin._memory_block_withheld(platform), platform)
            self.assertTrue(oracle_plugin._oracle_toolset_disabled(platform), platform)
        self._no_saved_list(["memory", "oracle"])
        self.assertTrue(oracle_plugin._memory_block_withheld("tui"))
        self.assertTrue(oracle_plugin._oracle_toolset_disabled("tui"))


class TestDigestAndTheOneFixText(_ToolsetCase):
    """#71 points 2 and 3: the healthy digest says the tools may be in the
    deferred catalog; every text that says how to get the tools back takes it
    from one place, and a text the model reads says whose change that is."""

    def test_healthy_digest_carries_the_catalog_clause(self):
        self._hermes(memory=False, oracle=True)
        result = _session_provider().pre_llm_call(platform="cli", is_first_turn=True)
        context = result["context"]
        note = context.rsplit("\n\n", 1)[1]
        self.assertIn("still available through the plugin's own 'oracle' toolset", note)
        self.assertIn("deferred tool catalog", note)
        self.assertRegex(note, r"tool_search, then tool_describe, then tool_call")
        self.assertEqual(note.count("."), 1, note)  # one sentence, one added clause
        # The rules themselves are not changed.
        self.assertEqual(
            context.rsplit("\n\n", 1)[0], oracle_plugin._prompt_body(frozenset())
        )

    def _warning(self, state, platform="cli"):
        if state == "disabled":
            self._hermes(memory=False, oracle=False)
        else:
            self._hermes(memory=False, oracle=True, registered=False)
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            result = _session_provider(platform).pre_llm_call(
                platform=platform, is_first_turn=True
            )
        return result["context"].rsplit("\n\n", 1)[1], logs.output

    def test_the_log_line_keeps_the_plain_instruction(self):
        for state in ("disabled", "unregistered"):
            note, log_lines = self._warning(state)
            fix = oracle_plugin._oracle_tools_fix(state, "cli")
            self.assertTrue(
                any(line.endswith(f"Fix: {fix}.") for line in log_lines), log_lines
            )
            for text in (note, *log_lines):
                self.assertNotIn("tools enable oracle", text)

    def test_the_warning_says_whose_change_it_is(self):
        for state in ("disabled", "unregistered"):
            note, _ = self._warning(state)
            self.assertIn(
                oracle_plugin._oracle_tools_fix(state, "cli", audience="agent"),
                note,
                state,
            )
            # Not the instruction as the operator gets it.
            self.assertNotIn(oracle_plugin._oracle_tools_fix(state, "cli"), note, state)
            self.assertIn("A toolset that is off can be the operator's choice.", note)
            # What #52 already said stays.
            self.assertIn(
                "Do not work around this by importing the plugin in a side process",
                note,
            )
            self.assertIn("do not write facts to MEMORY.md", note)
            self.assertIn("they cannot be searched, stored, or opened in full", note)

    def test_the_warning_as_it_reads(self):
        note, _ = self._warning("disabled")
        self.assertEqual(
            note,
            "WARNING: no oracle_* tool is offered in this session. The 'memory' toolset is disabled for this "
            "platform and the plugin's own 'oracle' toolset is disabled for this platform. A toolset that is "
            "off can be the operator's choice. Do not work around this by importing the plugin in a side "
            "process, and do not write facts to MEMORY.md. An operator or the user can switch the tools back "
            "on by taking `oracle` out of `agent.disabled_toolsets` in the Hermes config.yaml and, where the "
            "list `platform_toolsets.cli` exists, adding `oracle` to it; a session started after that has "
            "them. Do not make this change yourself: tell the user when the missing tools matter for what "
            "they asked, and change the Hermes configuration only if the user asks you to. Any Oracle rows "
            "recalled into this conversation are read-only context until then: they cannot be searched, "
            "stored, or opened in full.",
        )

    def test_a_desktop_or_terminal_ui_session_is_told_the_cli_list(self):
        for platform in ("desktop", "tui"):
            note, log_lines = self._warning("disabled", platform)
            self.assertIn("`platform_toolsets.cli`", note)
            self.assertTrue(
                any("`platform_toolsets.cli`" in line for line in log_lines)
            )

    def test_no_model_facing_text_orders_a_configuration_change(self):
        """Every sentence the model reads that names a configuration key, the
        configuration file or a command is framed as what an operator or the
        user can do, and the text says in the same breath that the agent does
        not make the change itself."""
        texts = {}
        for state in ("disabled", "unregistered"):
            texts[f"warning ({state})"], _ = self._warning(state)
            p = _session_provider()
            for name, rows, skills in (
                ("both", [_MEMORY_ROW], [_SKILL_ROW]),
                ("rows", [_MEMORY_ROW], []),
                ("skills", [], [_SKILL_ROW]),
            ):
                texts[f"recall ({state}, {name})"] = p._render_recall(rows, skills)
        for path in sorted((Path(root_dir) / "skills").glob("*/SKILL.md")):
            text = path.read_text(encoding="utf-8")
            start = text.index("## If the `oracle_*` tools are missing")
            end = text.find("\n## ", start + 1)
            texts[f"skill {path.parent.name}"] = text[
                start : end if end != -1 else len(text)
            ]
        self.assertEqual(len(texts), 2 + 6 + 3)
        order = re.compile(
            r"(?:^|[.;:(]\s*|\band\s+|\bthen\s+|\*\*\s*)"
            r"(?:add|take|put|set|edit|remove|run|enable|restore|re-enable|switch)\b",
            re.IGNORECASE,
        )
        for name, text in texts.items():
            flat = " ".join(text.split())
            # Never the instruction as the operator gets it.
            for state in ("disabled", "unregistered"):
                for platform in ("cli", "<platform>"):
                    self.assertNotIn(
                        oracle_plugin._oracle_tools_fix(state, platform), flat, name
                    )
            named = [
                s for s in _sentences(text) if any(mark in s for mark in _FIX_MARKS)
            ]
            for sentence in named:
                self.assertIn(_WHO, sentence, f"{name}: {sentence}")
                self.assertIsNone(order.search(sentence), f"{name}: {sentence}")
            if named:
                # ... and right after it, that this is not the agent's change.
                self.assertIn(_NOT_YOURS, flat, name)
                self.assertLess(flat.index(_WHO), flat.index(_NOT_YOURS), name)
                between = flat[flat.index(_WHO) : flat.index(_NOT_YOURS)]
                self.assertLessEqual(len(_sentences(between)), 2, f"{name}: {between}")
            else:
                self.assertTrue(name.startswith("recall"), name)
                self.assertIn(
                    "the operator can switch the tools back on, not you", flat, name
                )

    def test_the_texts_word_for_word(self):
        fix = oracle_plugin._oracle_tools_fix
        self.assertEqual(oracle_plugin._TOOLS_FIX_WHO, _WHO)
        self.assertEqual(oracle_plugin._TOOLS_FIX_NOT_YOURS, _NOT_YOURS)
        # For the operator: the log line, README, INSTALL.
        self.assertEqual(
            fix("disabled", "telegram"),
            "take `oracle` out of `agent.disabled_toolsets` in the Hermes config.yaml and, where the list "
            "`platform_toolsets.telegram` exists, add `oracle` to it, then start a new session",
        )
        self.assertEqual(
            fix("unregistered", "telegram"),
            "run `hermes tools enable memory --platform telegram`, then start a new session",
        )
        # For the model: who can do it, how, and that it is not the agent's change.
        self.assertEqual(
            fix("disabled", "telegram", audience="agent"),
            f"{_WHO} by taking `oracle` out of `agent.disabled_toolsets` in the Hermes config.yaml and, where "
            "the list `platform_toolsets.telegram` exists, adding `oracle` to it; a session started after that "
            f"has them. {_NOT_YOURS}",
        )
        self.assertEqual(
            fix("unregistered", "telegram", audience="agent"),
            f"{_WHO} by running `hermes tools enable memory --platform telegram`; a session started after that "
            f"has them. {_NOT_YOURS}",
        )
        # The clause alone, for a text that lists the cases under one framing (the skills).
        self.assertEqual(
            fix("unregistered", audience="how"),
            "by running `hermes tools enable memory --platform <platform>`",
        )
        for state in ("disabled", "unregistered"):
            self.assertTrue(
                fix(state, "cli", audience="agent").startswith(
                    f"{_WHO} {fix(state, 'cli', audience='how')};"
                )
            )
        # The pointer of the recall block is the same in every state.
        self.assertEqual(fix("disabled", "cli", audience="pointer"), _POINTER)
        self.assertEqual(fix("unregistered", "telegram", audience="pointer"), _POINTER)
        with self.assertRaises(ValueError):
            fix("disabled", "cli", audience="model")
        # desktop and terminal-UI sessions resolve the cli list; a platform
        # that is not a plain name is not echoed into a prompt.
        for audience in ("operator", "agent", "how"):
            self.assertIn(
                "platform_toolsets.cli`", fix("disabled", "desktop", audience=audience)
            )
            self.assertIn(
                "platform_toolsets.cli`", fix("disabled", "tui", audience=audience)
            )
            self.assertIn(
                "platform_toolsets.<platform>`",
                fix("disabled", "x y`; rm", audience=audience),
            )
            self.assertIn(
                "platform_toolsets.<platform>`", fix("disabled", audience=audience)
            )

    def test_the_text_lives_in_one_place_in_the_code(self):
        source = (Path(root_dir) / "__init__.py").read_text(encoding="utf-8")
        start = source.index("def _oracle_tools_fix(")
        body = source[start : source.index("\ndef ", start + 1)]
        for needle in (
            "platform_toolsets.{",
            "tools enable memory --platform",
            "out of `agent.disabled_toolsets`",
        ):
            self.assertEqual(source.count(needle), 1, needle)
            self.assertEqual(body.count(needle), 1, needle)
        for constant in ("_TOOLS_FIX_WHO = ", "_TOOLS_FIX_NOT_YOURS = "):
            self.assertEqual(source.count(constant), 1, constant)
        self.assertEqual(source.count(_WHO), 1)
        self.assertEqual(source.count("Do not make this change yourself"), 1)
        self.assertEqual(source.count("not you: see"), 1)
        # The command Hermes refuses is named only where the code says that it is refused.
        for line in source.splitlines():
            if "tools enable oracle" in line or "tools disable oracle" in line:
                self.assertTrue(line.lstrip().startswith("#"), line)

    def test_the_documents_give_the_operator_the_plain_instruction(self):
        for name in ("README.md", "INSTALL.md"):
            text = " ".join((Path(root_dir) / name).read_text(encoding="utf-8").split())
            self.assertIn(oracle_plugin._oracle_tools_fix("disabled"), text, name)
            self.assertIn(oracle_plugin._oracle_tools_fix("unregistered"), text, name)
            # The refused command is named only next to what Hermes answers.
            for sentence in re.split(r"(?<=[.:])\s", text):
                if (
                    "tools enable oracle" in sentence
                    or "tools disable oracle" in sentence
                ):
                    self.assertIn(
                        "Unknown toolset 'oracle'", sentence, f"{name}: {sentence}"
                    )

    def test_readme_has_the_section_once(self):
        readme = (Path(root_dir) / "README.md").read_text(encoding="utf-8")
        self.assertEqual(readme.count("\n### If the `oracle_*` tools are missing\n"), 1)
        start = readme.index("### If the `oracle_*` tools are missing")
        section = " ".join(readme[start : readme.index("\n### ", start + 1)].split())
        self.assertIn("MEMORY.md", section)
        self.assertRegex(section, r"side[- ]process")
        self.assertIn(oracle_plugin._oracle_tools_fix("disabled"), section)
        self.assertIn(oracle_plugin._oracle_tools_fix("unregistered"), section)
        # An agent may read it too: it says that the change is not the agent's to make.
        self.assertIn("An agent does not make this change on its own", section)
        # The limit the first round stated went with the gap it described.
        self.assertNotIn("only on a platform that has a saved toolset list", section)
        self.assertIn("with or without a saved toolset list", section)


class TestBundledSkillsSayWhatToDoWithoutTheTools(unittest.TestCase):
    """#71 point 1: every bundled skill that tells the agent to call an
    oracle_* tool says what it means when the tools are missing, who can get
    them back and how, and what not to do."""

    HEADING = "## If the `oracle_*` tools are missing"

    def _skills(self):
        names = [s["name"] for s in oracle_plugin.TOOL_SCHEMAS]
        found = {}
        for path in sorted((Path(root_dir) / "skills").glob("*/SKILL.md")):
            text = path.read_text(encoding="utf-8")
            if any(name in text for name in names) or "oracle_*" in text:
                found[path.parent.name] = text
        return found

    def test_the_walk_finds_the_bundled_skills(self):
        self.assertEqual(
            sorted(self._skills()),
            ["oracle-import", "oracle-skill-corpus", "oracle-write-audit"],
        )

    def test_every_skill_that_names_an_oracle_tool_has_the_section(self):
        fix = oracle_plugin._oracle_tools_fix
        for name, text in self._skills().items():
            self.assertEqual(text.count("\n" + self.HEADING + "\n"), 1, name)
            start = text.index(self.HEADING)
            nxt = text.find("\n## ", start + 1)
            section = " ".join(text[start : nxt if nxt != -1 else len(text)].split())
            # Who, how in each case, and that it is not the agent's change: one passage.
            self.assertIn(
                f"{_WHO}: where the plugin's `oracle` toolset is switched off, {fix('disabled', audience='how')}; "
                f"where it did not register, {fix('unregistered', audience='how')}. A session started after that "
                f"has them. {_NOT_YOURS}",
                section,
                name,
            )
            self.assertIn("That can be the operator's choice.", section, name)
            self.assertIn("MEMORY.md", section, name)
            self.assertRegex(section, r"side[- ]process", name)
            self.assertNotIn("tools enable oracle", text, name)
            self.assertLess(len(section), 1500, name)  # a short section

    def test_the_corpus_rule_holds_in_both_states(self):
        text = self._skills()["oracle-skill-corpus"]
        self.assertNotIn(
            "Always check the shared Oracle skill corpus using `oracle_load_skill(",
            text,
        )
        rule = text[text.index("## Core Rule") : text.index("## When to Use")]
        self.assertIn('oracle_load_skill(action="search", query="...")', rule)
        self.assertIn("If the `oracle_*` tools are missing", rule)

    def test_version_lines_are_left_alone(self):
        versions = {
            name: re.search(r"(?m)^version: (\S+)$", text).group(1)
            for name, text in self._skills().items()
        }
        self.assertEqual(versions["oracle-import"], oracle_plugin.__version__)
        self.assertEqual(versions["oracle-skill-corpus"], oracle_plugin.__version__)
        self.assertEqual(versions["oracle-write-audit"], "1.0.0")


if __name__ == "__main__":
    unittest.main()
