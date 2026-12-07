"""Tests for the #38 toolset: the plugin's own 'oracle' toolset, the registry
tool handlers and availability check, the memory-toolset gate mirror, and the
pre_llm_call / pre_tool_call hooks. No database."""

import json
import os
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


def _install_hermes_cli(platform_toolsets=None, enabled=None, load_config_raises=False):
    """Fake hermes_cli.config.load_config + hermes_cli.tools_config._get_platform_tools
    so _memory_block_withheld can be exercised without a Hermes install."""
    config_mod = types.ModuleType("hermes_cli.config")
    tools_config_mod = types.ModuleType("hermes_cli.tools_config")

    def load_config():
        if load_config_raises:
            raise RuntimeError("no config")
        return {"platform_toolsets": platform_toolsets}

    def _get_platform_tools(config, platform, include_default_mcp_servers=True):
        return enabled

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

        self.assertEqual(mock_ctx.register_tool.call_count, len(oracle_plugin.TOOL_SCHEMAS))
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
        self.checks = {c.kwargs["name"]: c.kwargs["check_fn"] for c in self.ctx.register_tool.call_args_list}
        self.all_names = [s["name"] for s in oracle_plugin.TOOL_SCHEMAS]

    def tearDown(self):
        oracle_plugin._reset_registration_state()
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()

    def _offered(self, setting=None, available=True):
        """The tools Hermes lists for a session: those whose check_fn passes
        (tools.registry.get_definitions), with the profile's setting as given."""
        secrets = {} if setting is None else {self.NAME: setting}
        with patch.object(oracle_plugin, "get_secret", side_effect=lambda k, d=None: secrets.get(k, d)), \
                patch.object(oracle_plugin._REGISTRY_PROVIDER, "is_available", return_value=available), \
                patch.dict(os.environ):
            os.environ.pop(self.NAME, None)
            return [name for name in self.all_names if self.checks[name]()]

    def test_absent_from_the_default_toolset(self):
        offered = self._offered()
        self.assertNotIn("oracle_sync_skills", offered)
        self.assertEqual(offered, [n for n in self.all_names if n != "oracle_sync_skills"])
        self.assertEqual(len(offered), len(oracle_plugin.TOOL_SCHEMAS) - 1)

    def test_present_when_requested(self):
        self.assertEqual(self._offered(setting="1"), self.all_names)

    def test_setting_values(self):
        for value in ("1", "true", "yes", "on", " TRUE "):
            self.assertIn("oracle_sync_skills", self._offered(setting=value), value)
        for value in ("", "0", "false", "no", "off"):
            self.assertNotIn("oracle_sync_skills", self._offered(setting=value), value)

    def test_setting_is_read_from_the_environment_too(self):
        with patch.object(oracle_plugin, "get_secret", return_value=None), \
                patch.object(oracle_plugin._REGISTRY_PROVIDER, "is_available", return_value=True), \
                patch.dict(os.environ, {self.NAME: "yes"}):
            self.assertTrue(self.checks["oracle_sync_skills"]())

    def test_the_profile_setting_wins_over_the_environment(self):
        with patch.object(oracle_plugin, "get_secret", side_effect={self.NAME: "0"}.get), \
                patch.object(oracle_plugin._REGISTRY_PROVIDER, "is_available", return_value=True), \
                patch.dict(os.environ, {self.NAME: "1"}):
            self.assertFalse(self.checks["oracle_sync_skills"]())

    def test_a_request_does_not_override_availability(self):
        # No driver or no OCI_DB_* settings: no oracle_* tool is offered,
        # whatever the profile asks for.
        self.assertEqual(self._offered(setting="1", available=False), [])
        oracle_plugin._REGISTRY_PROVIDER = None
        with patch.object(oracle_plugin, "get_secret", side_effect={self.NAME: "1"}.get):
            self.assertFalse(self.checks["oracle_sync_skills"]())

    def test_only_sync_skills_depends_on_the_setting(self):
        for name in self.all_names:
            if name == "oracle_sync_skills":
                self.assertIs(self.checks[name], oracle_plugin._registry_sync_tool_check_fn)
            else:
                self.assertIs(self.checks[name], oracle_plugin._registry_tool_check_fn, name)

    def test_still_registered_with_its_schema_untouched(self):
        # Registered either way, so a profile that asks for it needs no
        # restart-time decision; the schema Hermes shows is the full one.
        schemas = {c.kwargs["name"]: c.kwargs["schema"] for c in self.ctx.register_tool.call_args_list}
        self.assertEqual(self.ctx.register_tool.call_count, len(oracle_plugin.TOOL_SCHEMAS))
        want = next(s for s in oracle_plugin.TOOL_SCHEMAS if s["name"] == "oracle_sync_skills")
        self.assertIs(schemas["oracle_sync_skills"], want)

    def test_a_call_that_arrives_anyway_is_refused(self):
        # A session that kept the tool from before the setting was turned off
        # reaches the provider's own refusal, which names the setting.
        live = oracle_plugin.OracleMemoryProvider()
        live._pool = MagicMock()
        live._initialized = True
        live._session_id = "sess-sync"
        live._tuning = dict(oracle_plugin._read_tuning(use_module_values=True), sync_skills_tool=False)
        live.sync_skills = MagicMock()
        oracle_plugin._register_live_provider(live)
        handlers = {c.kwargs["name"]: c.kwargs["handler"] for c in self.ctx.register_tool.call_args_list}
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
        with patch.object(oracle_plugin, "_memory_block_withheld", return_value=True), \
                patch.object(oracle_plugin, "_TOOLSET_REGISTERED", True), \
                patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False):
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
        with patch.object(oracle_plugin, "_memory_block_withheld", return_value=True), \
                patch.object(oracle_plugin, "_TOOLSET_REGISTERED", True), \
                patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=True), \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            result = p.pre_llm_call(platform="cli", is_first_turn=True)
        assert isinstance(result, dict), result
        context = result["context"]
        self.assertIn("# Oracle 26ai Memory Rules", context)
        # Loud, actionable: names the situation, the fix, and what not to do.
        self.assertIn("WARNING: no oracle_* tool is offered", context)
        self.assertIn("'oracle' toolset is disabled for this platform", context)
        self.assertIn("hermes tools enable oracle", context)
        self.assertIn("MEMORY.md", context)
        self.assertTrue(any("no oracle_* tool can reach this session" in line for line in logs.output),
                        logs.output)

    def test_warns_when_registry_copy_never_registered(self):
        p = self._provider()
        with patch.object(oracle_plugin, "_memory_block_withheld", return_value=True), \
                patch.object(oracle_plugin, "_TOOLSET_REGISTERED", False), \
                patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False), \
                self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            result = p.pre_llm_call(platform="cli", is_first_turn=True)
        assert isinstance(result, dict), result
        context = result["context"]
        self.assertIn("WARNING: no oracle_* tool is offered", context)
        self.assertIn("did not register in this process", context)
        self.assertTrue(any("no oracle_* tool can reach this session" in line for line in logs.output),
                        logs.output)

    def test_no_warning_logged_when_tools_reach_the_session(self):
        p = self._provider()
        with patch.object(oracle_plugin, "_memory_block_withheld", return_value=True), \
                patch.object(oracle_plugin, "_TOOLSET_REGISTERED", True), \
                patch.object(oracle_plugin, "_oracle_toolset_disabled", return_value=False):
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
            result = p.pre_tool_call(tool_name="write_file", args={"path": str(home / "memories" / "MEMORY.md")})
            self.assertEqual(result["action"], "block")
            self.assertIn("oracle_only", result["message"])

    def test_blocks_patch_on_user_file(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "hermes"
            (home / "memories").mkdir(parents=True)
            p = self._oracle_only_provider()
            p._hermes_home = home
            result = p.pre_tool_call(tool_name="patch", args={"file": str(home / "memories" / "USER.md")})
            self.assertEqual(result["action"], "block")

    def test_allows_unrelated_file(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "hermes"
            (home / "memories").mkdir(parents=True)
            p = self._oracle_only_provider()
            p._hermes_home = home
            self.assertIsNone(p.pre_tool_call(tool_name="write_file", args={"path": str(Path(td) / "notes.txt")}))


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
            self.assertEqual(mock_ctx.register_tool.call_count, len(oracle_plugin.TOOL_SCHEMAS))
            names = [c.kwargs["name"] for c in mock_ctx.register_tool.call_args_list]
            self.assertEqual(names, [s["name"] for s in oracle_plugin.TOOL_SCHEMAS])
            self.assertTrue(all(c.kwargs["toolset"] == "oracle" for c in mock_ctx.register_tool.call_args_list))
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
            handlers = {c.kwargs["name"]: c.kwargs["handler"] for c in mock_ctx.register_tool.call_args_list}

            live = oracle_plugin.OracleMemoryProvider()
            live._pool = MagicMock()
            live._session_id = "sess-gated"
            live.handle_tool_call = MagicMock(return_value='{"result": "ok"}')
            oracle_plugin._register_live_provider(live)

            out = handlers["oracle_search"]({"query": "x"}, session_id="sess-gated")
            self.assertEqual(out, '{"result": "ok"}')
            live.handle_tool_call.assert_called_once_with("oracle_search", {"query": "x"})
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
            self.assertIn("hermes tools enable oracle", result["context"])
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
            self.assertEqual(mock_ctx.register_tool.call_count, len(oracle_plugin.TOOL_SCHEMAS))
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
        warnings = [line for line in logs.output if "no PluginContext.register_tool" in line]
        self.assertEqual(len(warnings), 1, logs.output)
        self.assertFalse(oracle_plugin._TOOLSET_REGISTERED)

    def test_warns_naming_tools_that_failed_to_register(self):
        mock_ctx = MagicMock()
        mock_ctx.register_tool.side_effect = lambda **kwargs: (_ for _ in ()).throw(
            RuntimeError("duplicate name")
        ) if kwargs.get("name") == "oracle_add" else None
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
            oracle_plugin.register(mock_ctx)
        self.assertTrue(oracle_plugin._TOOLSET_REGISTERED)  # guard still set
        joined = "\n".join(logs.output)
        self.assertIn("oracle_add", joined)
        self.assertIn("failed to register", joined)


if __name__ == "__main__":
    unittest.main()
