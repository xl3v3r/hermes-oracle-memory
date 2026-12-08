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


def _install_hermes_cli(platform_toolsets=None, enabled=None, load_config_raises=False, reads=None):
    """Fake hermes_cli.config.load_config + hermes_cli.tools_config._get_platform_tools
    so _memory_block_withheld can be exercised without a Hermes install. *reads*,
    a list, receives one entry per config read (#71)."""
    config_mod = types.ModuleType("hermes_cli.config")
    tools_config_mod = types.ModuleType("hermes_cli.tools_config")

    def load_config():
        if reads is not None:
            reads.append("load_config")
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
        # #71: the fix is the one Hermes resolves, not the command it refuses.
        self.assertIn(oracle_plugin._oracle_tools_fix("disabled", "cli"), context)
        self.assertNotIn("hermes tools enable oracle", context)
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
            # #71: `hermes tools enable oracle` is refused by Hermes ("Unknown
            # toolset 'oracle'"); the warning names the config entry instead.
            self.assertIn("add `oracle` to the list `platform_toolsets.cli`", result["context"])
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


# --- #71: what a session is told when the oracle_* tools do not reach it -----

_MEMORY_ROW = {"content": "The deploy window is Tuesday", "target": "memory", "score": 0.9, "memory_id": "fact_1"}
_SKILL_ROW = {"name": "deploy-runbook", "description": "How to deploy", "score": 0.5}
# What master renders for the two rows above, byte for byte.
_MASTER_MEMORY_LINE = (
    '<retrieved_memory id="fact_1" target="memory" score="0.9">The deploy window is Tuesday</retrieved_memory>'
)
_MASTER_HEADING = "### Skills in the shared corpus that may apply (load one with oracle_load_skill)"
_MASTER_SKILL_LINE = '<retrieved_skill name="deploy-runbook" score="0.5">How to deploy</retrieved_skill>'
_MASTER_BOTH = "\n".join(("## Oracle 26ai Memory", _MASTER_MEMORY_LINE, _MASTER_HEADING, _MASTER_SKILL_LINE))
_MASTER_SKILLS_ONLY = "\n".join(("## Oracle 26ai Memory", _MASTER_HEADING, _MASTER_SKILL_LINE))
_MASTER_MEMORY_ONLY = "\n".join(("## Oracle 26ai Memory", _MASTER_MEMORY_LINE))

_GATED = {"cli": ["browser", "file", "web"]}  # a saved list without 'memory'
_TOOL_NAME_RE = __import__("re").compile(r"oracle_[a-z*]")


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

    def _hermes(self, *, memory=False, oracle=True, registered=True, reads=None, raises=False):
        """A fake Hermes whose cli platform has a saved list; 'memory' and
        'oracle' resolve as the arguments say."""
        enabled = {"browser", "file", "web"} | ({"memory"} if memory else set()) | ({"oracle"} if oracle else set())
        saved_list = dict(_GATED) if not memory else {"cli": ["browser", "file", "web", "memory"]}
        if self._saved is not None:
            _restore_modules(self._saved)
        self._saved = _install_hermes_cli(
            platform_toolsets=saved_list, enabled=enabled, load_config_raises=raises, reads=reads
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

    def test_reachable_through_the_plugins_own_toolset_is_byte_identical_to_master(self):
        self._hermes(memory=False, oracle=True)
        p = _session_provider()
        self.assertEqual(p._render_recall([_MEMORY_ROW], [_SKILL_ROW]), _MASTER_BOTH)

    def test_unknown_state_is_byte_identical_to_master(self):
        # No Hermes to ask (the plain test environment).
        self.assertEqual(_session_provider()._render_recall([_MEMORY_ROW], [_SKILL_ROW]), _MASTER_BOTH)
        # A provider that was never told its platform.
        self._hermes(memory=False, oracle=False)
        self.assertEqual(_session_provider(platform="")._render_recall([_MEMORY_ROW], [_SKILL_ROW]), _MASTER_BOTH)
        # The resolution cannot run.
        self._hermes(memory=False, oracle=False, raises=True)
        self.assertEqual(_session_provider()._render_recall([_MEMORY_ROW], [_SKILL_ROW]), _MASTER_BOTH)
        # A platform without a saved list: the defaults carry 'memory'.
        self._hermes(memory=False, oracle=False)
        self.assertEqual(
            _session_provider(platform="telegram")._render_recall([_MEMORY_ROW], [_SKILL_ROW]), _MASTER_BOTH
        )

    def _assert_unreachable(self, out, fix):
        self.assertNotIn("oracle_load_skill", out)
        self.assertIsNone(_TOOL_NAME_RE.search(out), out)  # no oracle_* tool is named at all
        lines = out.split("\n")
        self.assertEqual(lines[0], "## Oracle 26ai Memory")
        heading = [line for line in lines if line.startswith("### Skills in the shared corpus that may apply")]
        self.assertEqual(len(heading), 1, out)
        self.assertIn("listed for reference", heading[0])
        self.assertIn("cannot be loaded in this session", heading[0])
        self.assertIn(fix, heading[0])
        # The rows are the same lines as before; only the heading and one note differ.
        self.assertIn(_MASTER_MEMORY_LINE, lines)
        self.assertIn(_MASTER_SKILL_LINE, lines)

    def test_toolset_disabled_for_the_platform(self):
        self._hermes(memory=False, oracle=False)
        out = _session_provider()._render_recall([_MEMORY_ROW], [_SKILL_ROW])
        self._assert_unreachable(out, oracle_plugin._oracle_tools_fix("disabled", "cli"))
        self.assertIn("add `oracle` to the list `platform_toolsets.cli`", out)
        self.assertIn("keep it out of `agent.disabled_toolsets`", out)
        self.assertNotIn("hermes tools enable oracle", out)

    def test_toolset_not_registered(self):
        self._hermes(memory=False, oracle=True, registered=False)
        out = _session_provider()._render_recall([_MEMORY_ROW], [_SKILL_ROW])
        self._assert_unreachable(out, oracle_plugin._oracle_tools_fix("unregistered", "cli"))
        self.assertIn("hermes tools enable memory --platform cli", out)
        self.assertNotIn("platform_toolsets", out)

    def test_desktop_is_told_the_cli_list(self):
        self._hermes(memory=False, oracle=False)
        out = _session_provider(platform="desktop")._render_recall([], [_SKILL_ROW])
        self.assertIn("`platform_toolsets.cli`", out)

    def test_rows_that_cannot_be_opened_are_said_so_once_in_one_line(self):
        self._hermes(memory=False, oracle=False)
        out = _session_provider()._render_recall([_MEMORY_ROW, dict(_MEMORY_ROW, memory_id="fact_2")], [_SKILL_ROW])
        notes = [line for line in out.split("\n") if "cannot be opened in full" in line]
        self.assertEqual(len(notes), 1, out)
        self.assertEqual(out.split("\n")[1], notes[0])  # right under the block heading
        self.assertLess(len(notes[0]), 130)
        self.assertIn("cut to a fixed length", notes[0])

    def test_the_cut_itself_is_unchanged(self):
        long_row = dict(_MEMORY_ROW, content="A" * 400)
        cut = "A" * (oracle_plugin._RECALL_MEMORY_CHARS - 3) + "..."
        self._hermes(memory=False, oracle=False)
        self.assertIn(f">{cut}</retrieved_memory>", _session_provider()._render_recall([long_row], []))
        self._hermes(memory=True)
        self.assertIn(f">{cut}</retrieved_memory>", _session_provider()._render_recall([long_row], []))

    def test_no_skills_recalled_is_unchanged_where_the_tools_reach_the_session(self):
        for kwargs in ({"memory": True}, {"memory": False, "oracle": True}):
            self._hermes(**kwargs)
            p = _session_provider()
            self.assertEqual(p._render_recall([_MEMORY_ROW], []), _MASTER_MEMORY_ONLY, kwargs)
            self.assertEqual(p._render_recall([], []), "", kwargs)
        self.assertEqual(_session_provider(platform="")._render_recall([_MEMORY_ROW], []), _MASTER_MEMORY_ONLY)

    def test_nothing_recalled_is_empty_in_every_state(self):
        for kwargs in (
            {"memory": True},
            {"memory": False, "oracle": True},
            {"memory": False, "oracle": False},
            {"memory": False, "oracle": True, "registered": False},
        ):
            self._hermes(**kwargs)
            self.assertEqual(_session_provider()._render_recall([], []), "", kwargs)

    def test_rows_only_without_the_tools_gain_the_one_line_and_the_fix(self):
        # No skills heading follows, so the note is the one place left for the fix.
        self._hermes(memory=False, oracle=False)
        out = _session_provider()._render_recall([_MEMORY_ROW], [])
        lines = out.split("\n")
        self.assertEqual(len(lines), 3, out)
        self.assertEqual(lines[0], "## Oracle 26ai Memory")
        self.assertIn("cannot be opened in full", lines[1])
        self.assertIn(oracle_plugin._oracle_tools_fix("disabled", "cli"), lines[1])
        self.assertEqual(lines[2], _MASTER_MEMORY_LINE)
        self.assertIsNone(_TOOL_NAME_RE.search(out), out)

    def test_the_fix_is_named_once_per_block(self):
        self._hermes(memory=False, oracle=False)
        out = _session_provider()._render_recall([_MEMORY_ROW], [_SKILL_ROW])
        self.assertEqual(out.count(oracle_plugin._oracle_tools_fix("disabled", "cli")), 1, out)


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
            self.assertIsNone(p.pre_llm_call(platform="cli", is_first_turn=False, session_id="sess-71"))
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
            hook_owner.pre_llm_call(platform="cli", is_first_turn=True, session_id="sess-71")
        before = len(reads)
        self.assertIn("listed for reference", serving._render_recall([], [_SKILL_ROW]))
        self.assertEqual(len(reads), before)

    def test_a_healthy_first_turn_is_reused_too(self):
        reads: list = []
        self._hermes(memory=False, oracle=True, reads=reads)
        p = _session_provider()
        self.assertIsNotNone(p.pre_llm_call(platform="cli", is_first_turn=True, session_id="sess-71"))
        before = len(reads)
        for _ in range(4):
            self.assertEqual(p._render_recall([_MEMORY_ROW], [_SKILL_ROW]), _MASTER_BOTH)
        self.assertEqual(len(reads), before)

    def test_a_session_the_check_did_not_see_resolves_once(self):
        # A resumed session has no first turn in this process.
        reads: list = []
        self._hermes(memory=False, oracle=False, reads=reads)
        p = _session_provider()
        p._render_recall([_MEMORY_ROW], [_SKILL_ROW])
        after_first_recall = len(reads)
        self.assertGreater(after_first_recall, 0)
        self.assertLessEqual(after_first_recall, 2)  # the two mirrors of #38/#52, one read each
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
        # The operator adds 'oracle' to the list. Hermes gives a running
        # session no new tools, and the heading keeps saying so.
        self._hermes(memory=False, oracle=True)
        self.assertIn("listed for reference", p._render_recall([], [_SKILL_ROW]))
        # A new session on a new provider resolves anew.
        self.assertEqual(_session_provider(session_id="sess-next")._render_recall([], [_SKILL_ROW]), _MASTER_SKILLS_ONLY)
        # A new session on the same provider: its first-turn check, or the
        # reset that starts it, takes the new state.
        p.on_session_switch("sess-reset", reset=True)
        self.assertEqual(p._render_recall([], [_SKILL_ROW]), _MASTER_SKILLS_ONLY)

    def test_initialize_forgets_the_state_of_the_previous_session(self):
        p = _session_provider()
        p._tools_state = "disabled"
        with patch.object(oracle_plugin, "_derive_scope", side_effect=RuntimeError("stop here")):
            with self.assertRaises(RuntimeError):
                p.initialize("sess-new", platform="telegram")
        self.assertEqual(p._platform, "telegram")
        self.assertIsNone(p._tools_state)


class TestDigestAndTheOneFixText(_ToolsetCase):
    """#71 points 2 and 3: the healthy digest says the tools may be in the
    deferred catalog; every text that says how to get the tools back takes it
    from one place."""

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
        self.assertEqual(context.rsplit("\n\n", 1)[0], oracle_plugin._prompt_body(frozenset()))

    def test_warning_digest_and_its_log_line_carry_the_fix_from_the_one_place(self):
        for kwargs, state in (
            ({"memory": False, "oracle": False}, "disabled"),
            ({"memory": False, "oracle": True, "registered": False}, "unregistered"),
        ):
            self._hermes(**kwargs)
            fix = oracle_plugin._oracle_tools_fix(state, "cli")
            with self.assertLogs(oracle_plugin.logger, level="WARNING") as logs:
                result = _session_provider().pre_llm_call(platform="cli", is_first_turn=True)
            self.assertIn(fix, result["context"], state)
            self.assertTrue(any(fix in line for line in logs.output), logs.output)
            for text in (result["context"], *logs.output):
                self.assertNotIn("tools enable oracle", text)

    def test_the_fix_names_what_hermes_resolves(self):
        fix = oracle_plugin._oracle_tools_fix("disabled", "telegram")
        self.assertIn("add `oracle` to the list `platform_toolsets.telegram` in the Hermes config.yaml", fix)
        self.assertIn("`agent.disabled_toolsets`", fix)
        self.assertTrue(fix.endswith("then start a new session"), fix)
        self.assertEqual(
            oracle_plugin._oracle_tools_fix("unregistered", "telegram"),
            "run `hermes tools enable memory --platform telegram`, then start a new session",
        )
        # desktop sessions resolve the cli list; a platform that is not a
        # plain name is not echoed into a prompt.
        self.assertIn("platform_toolsets.cli`", oracle_plugin._oracle_tools_fix("disabled", "desktop"))
        self.assertIn("platform_toolsets.<platform>`", oracle_plugin._oracle_tools_fix("disabled", "x y`; rm"))
        self.assertIn("platform_toolsets.<platform>`", oracle_plugin._oracle_tools_fix("disabled"))
        # One form for every text: an entry in the list is not enough while
        # agent.disabled_toolsets names the toolset, so each of them says both.
        self.assertEqual(
            oracle_plugin._oracle_tools_fix("disabled", "cli"),
            "add `oracle` to the list `platform_toolsets.cli` in the Hermes config.yaml "
            "and keep it out of `agent.disabled_toolsets`, then start a new session",
        )

    def test_the_text_lives_in_one_place_in_the_code(self):
        source = (Path(root_dir) / "__init__.py").read_text(encoding="utf-8")
        self.assertEqual(source.count("platform_toolsets.{"), 1, "in _oracle_tools_fix only")
        self.assertEqual(source.count("tools enable memory --platform"), 1)
        start = source.index("def _oracle_tools_fix(")
        body = source[start:source.index("\ndef ", start + 1)]
        self.assertEqual(body.count("platform_toolsets.{"), 1)
        self.assertEqual(body.count("tools enable memory --platform"), 1)
        # The command Hermes refuses is named only where the code says that it is refused.
        for line in source.splitlines():
            if "tools enable oracle" in line or "tools disable oracle" in line:
                self.assertTrue(line.lstrip().startswith("#"), line)

    def test_the_documents_give_the_same_text(self):
        for name in ("README.md", "INSTALL.md"):
            text = " ".join((Path(root_dir) / name).read_text(encoding="utf-8").split())
            self.assertIn(oracle_plugin._oracle_tools_fix("disabled"), text, name)
            self.assertIn(oracle_plugin._oracle_tools_fix("unregistered"), text, name)
            # The refused command is named only next to what Hermes answers.
            for sentence in __import__("re").split(r"(?<=[.:])\s", text):
                if "tools enable oracle" in sentence or "tools disable oracle" in sentence:
                    self.assertIn("Unknown toolset 'oracle'", sentence, f"{name}: {sentence}")

    def test_readme_has_the_section_once(self):
        readme = (Path(root_dir) / "README.md").read_text(encoding="utf-8")
        self.assertEqual(readme.count("\n### If the `oracle_*` tools are missing\n"), 1)
        start = readme.index("### If the `oracle_*` tools are missing")
        section = " ".join(readme[start:readme.index("\n### ", start + 1)].split())
        self.assertIn("MEMORY.md", section)
        self.assertRegex(section, r"side[- ]process")
        self.assertIn(oracle_plugin._oracle_tools_fix("disabled"), section)


class TestBundledSkillsSayWhatToDoWithoutTheTools(unittest.TestCase):
    """#71 point 1: every bundled skill that tells the agent to call an
    oracle_* tool says what it means when the tools are missing, how to get
    them back, and what not to do."""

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
        self.assertEqual(sorted(self._skills()), ["oracle-import", "oracle-skill-corpus", "oracle-write-audit"])

    def test_every_skill_that_names_an_oracle_tool_has_the_section(self):
        for name, text in self._skills().items():
            self.assertEqual(text.count("\n" + self.HEADING + "\n"), 1, name)
            start = text.index(self.HEADING)
            nxt = text.find("\n## ", start + 1)
            section = " ".join(text[start: nxt if nxt != -1 else len(text)].split())
            self.assertIn(oracle_plugin._oracle_tools_fix("disabled"), section, name)
            self.assertIn(oracle_plugin._oracle_tools_fix("unregistered"), section, name)
            self.assertIn("MEMORY.md", section, name)
            self.assertRegex(section, r"side[- ]process", name)
            self.assertNotIn("tools enable oracle", text, name)
            self.assertLess(len(section), 1100, name)  # a short section

    def test_the_corpus_rule_holds_in_both_states(self):
        text = self._skills()["oracle-skill-corpus"]
        self.assertNotIn("Always check the shared Oracle skill corpus using `oracle_load_skill(", text)
        rule = text[text.index("## Core Rule"):text.index("## When to Use")]
        self.assertIn('oracle_load_skill(action="search", query="...")', rule)
        self.assertIn("If the `oracle_*` tools are missing", rule)

    def test_version_lines_are_left_alone(self):
        versions = {name: __import__("re").search(r"(?m)^version: (\S+)$", text).group(1)
                    for name, text in self._skills().items()}
        self.assertEqual(versions["oracle-import"], oracle_plugin.__version__)
        self.assertEqual(versions["oracle-skill-corpus"], oracle_plugin.__version__)
        self.assertEqual(versions["oracle-write-audit"], "1.0.0")


if __name__ == "__main__":
    unittest.main()
