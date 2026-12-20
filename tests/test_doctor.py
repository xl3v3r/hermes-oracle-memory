"""#73: scripts/doctor.py, the operator's check of a deployment. No database.

What is pinned here: the report per platform for the four combinations of the
`memory` and `oracle` toolsets (with a saved toolset list and without one), the
terminal-UI mapping, the optional rules, both built-in memory switches, the run
that cannot read the Hermes configuration, and the last line and exit code of
each case. Hermes itself is a fake that resolves toolsets by the rules run on
Hermes 0.21.6 and 0.23.6: a saved list is what the platform gets, a platform
without one gets its defaults, and agent.disabled_toolsets is taken away last.
"""

import contextlib
import io
import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: E402,F401
import __init__ as oracle_plugin  # noqa: E402
from scripts import doctor  # noqa: E402

REPO = Path(root_dir)

# Values no output may ever carry. They look like what an operator has.
SECRET_USER = "DOCTOR_TEST_USER_9f3a"
SECRET_PASSWORD = "doctor-test-password-7c1e"
SECRET_DSN = (
    "(DESCRIPTION=(ADDRESS=(PROTOCOL=tcps)(HOST=db.doctor-test.invalid)(PORT=1522)))"
)
SECRET_WALLET = "/srv/doctor-test/wallet-5b2d"
SECRETS = (
    SECRET_USER,
    SECRET_PASSWORD,
    SECRET_DSN,
    "db.doctor-test.invalid",
    SECRET_WALLET,
    "wallet-5b2d",
)
SETTINGS = {
    "OCI_DB_USER": SECRET_USER,
    "OCI_DB_PASSWORD": SECRET_PASSWORD,
    "OCI_DB_DSN": SECRET_DSN,
    "OCI_WALLET_LOCATION": SECRET_WALLET,
    "OCI_WALLET_PASSWORD": SECRET_PASSWORD,
}

# The default toolsets of the fake's platforms. `webhook` has no `memory`
# toolset by default, as on Hermes 0.21.6 and 0.23.6.
DEFAULTS = {
    "cli": {"terminal", "web", "memory", "oracle"},
    "telegram": {"terminal", "web", "memory", "oracle"},
    "webhook": {"terminal", "oracle"},
}
_HERMES_MODULES = (
    "hermes_cli",
    "hermes_cli.config",
    "hermes_cli.tools_config",
    "plugins",
    "plugins.memory",
    "tools.memory_tool",
)


def _truthy(value, default=True):
    if value is None:
        return default
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return bool(value)


@contextlib.contextmanager
def fake_hermes(
    config=None,
    *,
    provider="default",
    load_config_raises=None,
    platforms=None,
    calls=None,
):
    """Hermes as the doctor asks it: load_config, the platform registry, the
    toolset resolution, the loader of a memory provider and the reader of the
    built-in memory switches. *provider* is what load_memory_provider returns
    ("default": a provider of this plugin)."""
    config = {} if config is None else config
    config.setdefault("memory", {}).setdefault("provider", "oracle")
    calls = calls if calls is not None else []

    def load_config():
        if load_config_raises is not None:
            raise load_config_raises
        return config

    def _get_platform_tools(cfg, platform, include_default_mcp_servers=True):
        saved = (cfg.get("platform_toolsets") or {}).get(platform)
        off = set((cfg.get("agent") or {}).get("disabled_toolsets") or [])
        base = (
            set(saved)
            if isinstance(saved, list)
            else set(DEFAULTS.get(platform, {"terminal"}))
        )
        return base - off

    def load_memory_provider(name, **kwargs):
        calls.append(("load_memory_provider", name))
        return (
            oracle_plugin.OracleMemoryProvider() if provider == "default" else provider
        )

    def get_builtin_memory_store_flags(cfg=None):
        section = (cfg or {}).get("memory") or {}
        return tuple(
            _truthy(section.get(k)) for k in ("memory_enabled", "user_profile_enabled")
        )

    mods = {name: types.ModuleType(name) for name in _HERMES_MODULES}
    mods["hermes_cli.config"].load_config = load_config
    mods["hermes_cli.tools_config"]._get_platform_tools = _get_platform_tools
    mods["hermes_cli.tools_config"].PLATFORMS = {p: {} for p in (platforms or DEFAULTS)}
    mods["plugins.memory"].load_memory_provider = load_memory_provider
    mods["tools.memory_tool"].get_builtin_memory_store_flags = (
        get_builtin_memory_store_flags
    )
    with (
        patch.dict(sys.modules, mods),
        patch.object(oracle_plugin, "_TOOLSET_REGISTERED", True),
        patch.object(doctor.common, "load_plugin", return_value=oracle_plugin),
    ):
        yield config


@contextlib.contextmanager
def no_hermes():
    """An interpreter that is not the one Hermes runs on: the import fails."""
    with (
        patch.dict(sys.modules, {name: None for name in _HERMES_MODULES}),
        patch.object(doctor.common, "load_plugin", return_value=oracle_plugin),
    ):
        yield


def run_doctor(
    argv=(), env=SETTINGS, probe=(True, "SELECT 1 ok"), driver=(True, "imports")
):
    """Run the doctor's main() and return (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    patches = [
        patch.dict(os.environ, env),
        patch.object(sys, "argv", ["doctor.py", *argv]),
    ]
    if probe is not None:
        patches.append(patch.object(doctor, "_probe", return_value=probe))
    if driver is not None:
        patches.append(patch.object(doctor, "_driver_ok", return_value=driver))
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(contextlib.redirect_stdout(out))
        stack.enter_context(contextlib.redirect_stderr(err))
        try:
            doctor.main()
        except SystemExit as exc:
            code = exc.code
        else:  # pragma: no cover - main() always exits
            code = None
    return code, out.getvalue(), err.getvalue()


def line_of(text, prefix):
    found = [line for line in text.splitlines() if line.startswith(prefix)]
    assert len(found) == 1, f"{len(found)} lines start with {prefix!r} in:\n{text}"
    return found[0]


def last_line(text):
    return text.rstrip("\n").splitlines()[-1]


def toolset_config(memory, oracle, saved):
    """A configuration in which `cli` has the toolsets asked for: through a
    saved list, or (no saved list) through agent.disabled_toolsets."""
    if saved:
        chosen = (
            ["terminal"]
            + (["memory"] if memory else [])
            + (["oracle"] if oracle else [])
        )
        return {"platform_toolsets": {"cli": chosen}}
    return {
        "agent": {
            "disabled_toolsets": [
                t for t, on in (("memory", memory), ("oracle", oracle)) if not on
            ]
        }
    }


class TestToolsetsPerPlatform(unittest.TestCase):
    """The four combinations of the two toolsets, with a saved list and without."""

    CASES = (
        # memory, oracle, the consequence, the first words of the last line
        (True, True, "yes", "doctor: OK"),
        (True, False, "yes", "doctor: OK"),
        (False, True, "only through the tool catalog", "doctor: OK"),
        (False, False, "no", "doctor: ATTENTION"),
    )

    def test_the_four_combinations_with_and_without_a_saved_list(self):
        for saved in (True, False):
            for memory, oracle, reach, verdict in self.CASES:
                with self.subTest(saved=saved, memory=memory, oracle=oracle):
                    # `webhook`, which has no `memory` toolset of its own, has its tests below
                    with fake_hermes(
                        toolset_config(memory, oracle, saved),
                        platforms=("cli", "telegram"),
                    ):
                        code, out, err = run_doctor()
                    line = line_of(out, "platform cli ")
                    self.assertIn("(saved list" if saved else "(no saved list", line)
                    self.assertIn(
                        f"memory {'on' if memory else 'off'}, oracle {'on' if oracle else 'off'}",
                        line,
                    )
                    self.assertTrue(
                        line.endswith(f"the oracle_* tools reach it: {reach}"), line
                    )
                    self.assertEqual(code, 0, out + err)
                    self.assertEqual(err, "")
                    self.assertTrue(last_line(out).startswith(verdict), last_line(out))
                    if verdict == "doctor: OK":
                        self.assertEqual(last_line(out), "doctor: OK")

    def test_a_platform_without_tools_is_named_in_the_last_line_and_is_not_a_plain_ok(
        self,
    ):
        with fake_hermes(toolset_config(False, False, saved=True)):
            code, out, _ = run_doctor()
        self.assertEqual(code, 0)
        verdict = last_line(out)
        self.assertNotIn("doctor: OK", out)
        self.assertRegex(
            verdict, r"^doctor: ATTENTION: no oracle_\* tool reaches cli\b"
        )
        # the other platforms of the fake have their defaults, and their tools
        self.assertNotIn("telegram", verdict)
        self.assertNotIn("webhook", verdict)

    def test_the_fix_is_the_plugins_own_text_for_operators(self):
        with fake_hermes(toolset_config(False, False, saved=True)):
            _, out, _ = run_doctor()
        fix = oracle_plugin._oracle_tools_fix("disabled", "cli")
        self.assertIn("platform_toolsets.cli", fix)
        self.assertEqual(
            line_of(out, "to get the tools back on "),
            f"to get the tools back on cli: {fix}",
        )

    def test_several_platforms_without_tools_share_one_fix_line(self):
        with fake_hermes(toolset_config(False, False, saved=False)):
            code, out, _ = run_doctor()
        fix = oracle_plugin._oracle_tools_fix("disabled")
        self.assertIn("platform_toolsets.<platform>", fix)
        # `webhook` is on the plugin's no-memory list: it is not a platform the tools do not reach
        self.assertEqual(
            line_of(out, "to get the tools back on "),
            f"to get the tools back on cli, telegram: {fix}",
        )
        self.assertEqual(
            last_line(out),
            "doctor: ATTENTION: no oracle_* tool reaches cli, telegram; everything else that was checked is fine",
        )
        self.assertEqual(code, 0)

    def test_no_fix_line_where_every_platform_has_its_tools(self):
        with fake_hermes(toolset_config(False, True, saved=True)):
            _, out, _ = run_doctor()
        self.assertNotIn("to get the tools back", out)

    def test_a_platform_without_a_saved_list_is_listed(self):
        with fake_hermes({"platform_toolsets": {"cli": ["terminal"]}}):
            _, out, _ = run_doctor()
        self.assertIn("(no saved list)", line_of(out, "platform telegram "))
        self.assertTrue(
            line_of(out, "platform telegram ").endswith(
                "memory on, oracle on; the oracle_* tools reach it: yes"
            )
        )
        self.assertIn("(saved list", line_of(out, "platform cli "))

    def test_every_platform_hermes_knows_is_listed_and_so_is_one_that_only_has_a_saved_list(
        self,
    ):
        with fake_hermes({"platform_toolsets": {"matrix": ["terminal", "memory"]}}):
            _, out, _ = run_doctor()
        listed = re.findall(r"(?m)^platform (\S+) ", out)
        # and every platform of the plugin's no-memory list, which Hermes's registry need not hold
        self.assertEqual(
            listed, ["cli", "matrix", "msgraph_webhook", "telegram", "webhook"]
        )
        self.assertTrue(
            line_of(out, "platform matrix ").endswith(
                "memory on, oracle off; the oracle_* tools reach it: yes"
            )
        )

    def test_a_key_of_the_saved_lists_that_is_no_platform_name_is_not_echoed(self):
        with fake_hermes(
            {"platform_toolsets": {"cli; rm -rf": ["terminal"], 7: ["terminal"]}}
        ):
            code, out, err = run_doctor()
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("rm -rf", out + err)

    def test_the_terminal_ui_and_the_desktop_app_are_shown_with_cli(self):
        with fake_hermes(toolset_config(False, False, saved=True)):
            _, out, _ = run_doctor()
        line = line_of(out, "platform cli ")
        self.assertIn("tui and desktop sessions run on it", line)
        self.assertNotIn("run on it", line_of(out, "platform telegram "))

    def test_a_saved_tui_list_does_not_decide_what_a_tui_session_gets(self):
        # Hermes gives a terminal-UI session the `cli` toolsets, so that is what the line says.
        config = {
            "platform_toolsets": {
                "cli": ["terminal"],
                "tui": ["terminal", "memory", "oracle"],
            }
        }
        with fake_hermes(config):
            _, out, _ = run_doctor()
        self.assertTrue(
            line_of(out, "platform tui ").endswith(
                "memory off, oracle off; the oracle_* tools reach it: no"
            )
        )
        self.assertIn("(saved list)", line_of(out, "platform tui "))

    def test_a_tui_line_says_whether_the_list_it_runs_on_is_saved(self):
        config = {"platform_toolsets": {"cli": ["terminal", "memory"]}}
        with fake_hermes(config, platforms=("cli", "tui")):
            _, out, _ = run_doctor()
        self.assertEqual(
            line_of(out, "platform tui "),
            "platform tui (saved list): memory on, oracle off; the oracle_* tools reach it: yes",
        )

    def test_the_toolset_that_did_not_register_counts_as_off(self):
        with fake_hermes(
            toolset_config(False, True, saved=True), platforms=("cli", "telegram")
        ):
            with patch.object(oracle_plugin, "_TOOLSET_REGISTERED", False):
                code, out, _ = run_doctor()
        self.assertTrue(
            line_of(out, "platform cli ").endswith(
                "memory off, oracle off; the oracle_* tools reach it: no"
            )
        )
        self.assertIn("did not register", line_of(out, "oracle toolset: "))
        fix = oracle_plugin._oracle_tools_fix("unregistered", "cli")
        self.assertIn("hermes tools enable memory --platform cli", fix)
        self.assertEqual(
            line_of(out, "to get the tools back on "),
            f"to get the tools back on cli: {fix}",
        )
        self.assertRegex(
            last_line(out), r"^doctor: ATTENTION: no oracle_\* tool reaches cli\b"
        )
        self.assertEqual(code, 0)

    def test_with_memory_on_the_tools_reach_a_platform_without_the_registered_toolset(
        self,
    ):
        with fake_hermes(
            toolset_config(True, True, saved=True), platforms=("cli", "telegram")
        ):
            with patch.object(oracle_plugin, "_TOOLSET_REGISTERED", False):
                code, out, _ = run_doctor()
        self.assertTrue(
            line_of(out, "platform cli ").endswith(
                "memory on, oracle off; the oracle_* tools reach it: yes"
            )
        )
        self.assertEqual(last_line(out), "doctor: OK")
        self.assertEqual(code, 0)


NO_MEMORY = "HERMES_ORACLE_NO_MEMORY_PLATFORMS"
ON_THE_LIST = f"no memory for a session of this platform: it is on the plugin's no-memory list ({NO_MEMORY})"


class TestWhereThePluginAnswersDifferently(unittest.TestCase):
    """A platform whose defaults have no `memory` toolset: Hermes resolves it
    as off, the plugin's own check does not count that as switched off. The
    doctor reports what Hermes resolves, and says where the plugin differs.
    `webhook` is such a platform, and it is on the plugin's no-memory list by
    default (TestPlatformsWithoutMemory); here the list is emptied, so that
    its sessions are served."""

    ENV = dict(SETTINGS, **{NO_MEMORY: "none"})

    def test_the_facts_are_what_hermes_resolves(self):
        with fake_hermes({}):
            code, out, _ = run_doctor(env=self.ENV)
            self.assertFalse(
                oracle_plugin._toolset_off("webhook", "memory")
            )  # the plugin: not off
        line = line_of(out, "platform webhook ")
        self.assertTrue(
            line.endswith(
                "memory off, oracle on; the oracle_* tools reach it: only through the tool catalog"
            )
        )
        self.assertEqual(last_line(out), "doctor: OK")
        self.assertEqual(code, 0)

    def test_one_line_says_that_the_plugin_differs_and_what_a_session_gets(self):
        with fake_hermes({}):
            _, out, _ = run_doctor(env=self.ENV)
        lines = out.splitlines()
        note = lines[lines.index(line_of(out, "platform webhook ")) + 1]
        self.assertTrue(
            note.startswith("  note: Hermes resolves no `memory` toolset here"), note
        )
        self.assertIn("no rules digest", note)
        self.assertEqual(
            out.count("  note: Hermes resolves no"), 1, out
        )  # cli and telegram agree

    def test_without_the_oracle_toolset_such_a_platform_has_no_tools(self):
        with fake_hermes({"agent": {"disabled_toolsets": ["oracle"]}}):
            code, out, _ = run_doctor(env=self.ENV)
        self.assertTrue(
            line_of(out, "platform webhook ").endswith(
                "memory off, oracle off; the oracle_* tools reach it: no"
            )
        )
        self.assertTrue(
            line_of(out, "platform cli ").endswith(
                "memory on, oracle off; the oracle_* tools reach it: yes"
            )
        )
        self.assertRegex(
            last_line(out), r"^doctor: ATTENTION: no oracle_\* tool reaches webhook\b"
        )
        self.assertEqual(code, 0)

    def test_no_note_where_both_agree(self):
        for memory, oracle, _, _ in TestToolsetsPerPlatform.CASES:
            with self.subTest(memory=memory, oracle=oracle):
                with fake_hermes(
                    toolset_config(memory, oracle, saved=True), platforms=("cli",)
                ):
                    _, out, _ = run_doctor(env=self.ENV)
                self.assertNotIn("note: Hermes resolves no", out)


class TestPlatformsWithoutMemory(unittest.TestCase):
    """The plugin's no-memory list: the doctor prints the list in force and
    where it comes from, and says for each platform on it that its sessions
    get no memory. Both are asked of the plugin's own code."""

    def run_with(self, value=None, config=None, **kwargs):
        env = dict(SETTINGS) if value is None else dict(SETTINGS, **{NO_MEMORY: value})
        with fake_hermes({} if config is None else config, **kwargs):
            return run_doctor(env=env)

    def test_the_default_list(self):
        code, out, err = self.run_with()
        self.assertEqual(
            line_of(out, "platforms without memory: "),
            f"platforms without memory: webhook, msgraph_webhook (the default list; {NO_MEMORY} is not set here)",
        )
        self.assertEqual(
            line_of(out, "platform webhook "),
            f"platform webhook (no saved list): memory off, oracle on; {ON_THE_LIST}",
        )
        # a platform of the list that Hermes's registry does not hold has its line too
        self.assertEqual(
            line_of(out, "platform msgraph_webhook "),
            f"platform msgraph_webhook (no saved list): memory off, oracle off; {ON_THE_LIST}",
        )
        self.assertTrue(
            line_of(out, "platform cli ").endswith("the oracle_* tools reach it: yes")
        )
        # nothing is said about tools that reach such a platform, and the note about `memory` is not printed for it
        self.assertNotIn("note:", out)
        self.assertNotIn(
            "the oracle_* tools reach it", line_of(out, "platform webhook ")
        )
        self.assertEqual((code, err, last_line(out)), (0, "", "doctor: OK"))
        self.assertLess(
            out.index("platforms without memory: "),
            out.index("toolsets, as Hermes resolves them"),
        )

    def test_the_list_is_the_one_the_provider_applies(self):
        for value in (
            None,
            "none",
            "email",
            "Telegram, CLI",
            "webhook,msgraph_webhook,telegram",
        ):
            with self.subTest(value=value):
                _, out, _ = self.run_with(value)
                with patch.dict(
                    os.environ, {} if value is None else {NO_MEMORY: value}
                ):
                    platforms, error, _ = oracle_plugin._no_memory_list()
                    self.assertEqual(error, "")
                    shown = (
                        line_of(out, "platforms without memory: ")
                        .split(": ", 1)[1]
                        .split(" (")[0]
                    )
                    self.assertEqual(shown, ", ".join(platforms) or "none")
                    for name in re.findall(r"(?m)^platform (\S+) ", out):
                        refused = bool(oracle_plugin._no_memory_refusal(name))
                        self.assertEqual(
                            line_of(out, f"platform {name} ").endswith(ON_THE_LIST),
                            refused,
                            name,
                        )
                        self.assertEqual(
                            "the oracle_* tools reach it"
                            in line_of(out, f"platform {name} "),
                            not refused,
                        )

    def test_the_list_is_read_once_and_every_platform_is_judged_by_it(self):
        # the first reading names telegram; a second one would name cli
        answers = iter([(("telegram",), "", True)])
        with (
            fake_hermes({}),
            patch.object(
                oracle_plugin,
                "_no_memory_list",
                side_effect=lambda: next(answers, (("cli",), "", True)),
            ),
        ):
            _, out, _ = run_doctor()
        self.assertEqual(
            line_of(out, "platforms without memory: "),
            f"platforms without memory: telegram (from {NO_MEMORY})",
        )
        self.assertTrue(line_of(out, "platform telegram ").endswith(ON_THE_LIST))
        self.assertTrue(
            line_of(out, "platform cli ").endswith("the oracle_* tools reach it: yes")
        )

    def test_a_platform_on_the_list_is_not_one_the_tools_do_not_reach(self):
        # with the `oracle` toolset off, `webhook` has no tools by its toolsets; the list is the reason it has none
        code, out, _ = self.run_with(
            config={"agent": {"disabled_toolsets": ["oracle"]}}
        )
        self.assertEqual(
            line_of(out, "platform webhook "),
            f"platform webhook (no saved list): memory off, oracle off; {ON_THE_LIST}",
        )
        self.assertNotIn("to get the tools back", out)
        self.assertEqual((code, last_line(out)), (0, "doctor: OK"))

    def test_a_saved_list_with_the_memory_toolset_changes_nothing_for_such_a_platform(
        self,
    ):
        _, out, _ = self.run_with(
            config={"platform_toolsets": {"webhook": ["terminal", "memory", "oracle"]}}
        )
        self.assertEqual(
            line_of(out, "platform webhook "),
            f"platform webhook (saved list): memory on, oracle on; {ON_THE_LIST}",
        )

    def test_an_emptied_list(self):
        code, out, err = self.run_with("none")
        lines = out.splitlines()
        at = lines.index(f"platforms without memory: none (from {NO_MEMORY})")
        self.assertEqual(
            lines[at + 1],
            "  note: the default list has webhook, msgraph_webhook: sessions of them get memory because the setting says so",
        )
        self.assertTrue(
            line_of(out, "platform webhook ").endswith(
                "the oracle_* tools reach it: only through the tool catalog"
            )
        )
        self.assertNotIn(
            "platform msgraph_webhook ", out
        )  # not on the list, and not a platform this Hermes lists
        self.assertNotIn("no memory for a session", out)
        self.assertEqual((code, err, last_line(out)), (0, "", "doctor: OK"))

    def test_one_more_platform(self):
        code, out, _ = self.run_with("webhook, msgraph_webhook, Telegram")
        lines = out.splitlines()
        at = lines.index(
            f"platforms without memory: webhook, msgraph_webhook, telegram (from {NO_MEMORY})"
        )
        self.assertFalse(lines[at + 1].startswith("  note:"), lines[at + 1])
        self.assertEqual(
            line_of(out, "platform telegram "),
            f"platform telegram (no saved list): memory on, oracle on; {ON_THE_LIST}",
        )
        self.assertTrue(line_of(out, "platform webhook ").endswith(ON_THE_LIST))
        self.assertTrue(
            line_of(out, "platform cli ").endswith("the oracle_* tools reach it: yes")
        )
        self.assertEqual((code, last_line(out)), (0, "doctor: OK"))

    def test_a_list_that_lacks_one_default_platform_says_which(self):
        _, out, _ = self.run_with("webhook,email")
        lines = out.splitlines()
        at = lines.index(f"platforms without memory: webhook, email (from {NO_MEMORY})")
        self.assertEqual(
            lines[at + 1],
            "  note: the default list has msgraph_webhook: sessions of it get memory because the setting says so",
        )
        self.assertTrue(line_of(out, "platform email ").endswith(ON_THE_LIST))

    def test_tui_and_desktop_follow_their_own_names(self):
        # the provider is told the platform of the session, so a list that names cli does not name tui
        _, out, _ = self.run_with("cli", platforms=("cli", "tui"))
        self.assertTrue(line_of(out, "platform cli ").endswith(ON_THE_LIST))
        self.assertTrue(
            line_of(out, "platform tui ").endswith("the oracle_* tools reach it: yes")
        )

    def test_an_invalid_value_is_a_problem(self):
        code, out, err = self.run_with("webhook, tele gram")
        why = "entry 2 is not a platform name (letters, digits, '_' and '-')"
        self.assertEqual(
            line_of(out, "platforms without memory: "),
            f"platforms without memory: every platform: {NO_MEMORY} is not valid ({why})",
        )
        for name in ("cli", "telegram", "webhook"):
            self.assertTrue(
                line_of(out, f"platform {name} ").endswith(
                    f"no memory for a session of this platform: {NO_MEMORY} is not valid"
                ),
                name,
            )
        self.assertEqual(code, 1)
        self.assertEqual(
            err,
            f"PROBLEM: {NO_MEMORY} is not valid ({why}), so no session of any platform gets memory: correct it in "
            "the profile's .env and restart Hermes\n",
        )
        self.assertEqual(
            last_line(out), "doctor: FAILED: 1 problem, see the PROBLEM line"
        )
        self.assertNotIn("tele gram", out + err)

    def test_the_list_is_reported_without_hermes_too(self):
        with no_hermes():
            _, out, _ = run_doctor(env=dict(SETTINGS, **{NO_MEMORY: "email"}))
        self.assertEqual(
            line_of(out, "platforms without memory: "),
            f"platforms without memory: email (from {NO_MEMORY})",
        )
        self.assertNotRegex(out, r"(?m)^platform ")

    def test_a_list_that_cannot_be_read_is_not_checked(self):
        with (
            fake_hermes({}),
            patch.object(
                oracle_plugin, "_no_memory_list", side_effect=RuntimeError("SECRET")
            ),
        ):
            code, out, err = run_doctor()
        self.assertEqual(
            line_of(out, "platforms without memory: "),
            "platforms without memory: NOT READ (RuntimeError)",
        )
        self.assertNotIn("SECRET", out + err)
        self.assertEqual(code, 3)
        self.assertIn("the platforms without memory", last_line(out))
        # the platforms are still reported, by their toolsets alone
        self.assertTrue(
            line_of(out, "platform webhook ").endswith("only through the tool catalog")
        )

    def test_the_list_is_the_one_of_the_copy_hermes_loads(self):
        other = types.ModuleType("another_oracle_plugin_with_its_own_list")
        other.__version__ = "9.9.9"
        other.__file__ = str(REPO / "elsewhere" / "__init__.py")
        other._no_memory_list = lambda: (("matrix",), "", True)
        other._NO_MEMORY_SETTING, other._NO_MEMORY_DEFAULT = NO_MEMORY, ("matrix",)

        class Provider:
            pass

        Provider.__module__ = other.__name__
        with (
            patch.dict(sys.modules, {other.__name__: other}),
            fake_hermes({}, provider=Provider()),
        ):
            _, out, _ = run_doctor()
        self.assertEqual(
            line_of(out, "platforms without memory: "),
            f"platforms without memory: matrix (from {NO_MEMORY})",
        )

    def test_a_loaded_copy_without_the_list_is_not_answered_from_this_script(self):
        older = types.ModuleType("older_oracle_plugin_without_the_list")
        older.__version__ = "1.1.302"
        older.__file__ = str(REPO / "elsewhere" / "__init__.py")

        class Provider:
            pass

        Provider.__module__ = older.__name__
        with (
            patch.dict(sys.modules, {older.__name__: older}),
            fake_hermes({}, provider=Provider()),
        ):
            code, out, _ = run_doctor()
        self.assertEqual(
            line_of(out, "platforms without memory: "),
            "platforms without memory: NOT CHECKED: the plugin Hermes loads has no such list "
            "(another version of the plugin)",
        )
        self.assertEqual(code, 3)
        self.assertIn("the platforms without memory", last_line(out))


class TestConfigurationNotRead(unittest.TestCase):
    """Run with an interpreter that cannot import Hermes: the toolset state is
    not looked at, and the run must not end with OK."""

    def test_everything_else_fine_is_incomplete_with_its_own_exit_code(self):
        with no_hermes():
            code, out, err = run_doctor()
        self.assertEqual(code, 3, out + err)
        self.assertEqual(err, "")
        self.assertNotIn("doctor: OK", out)
        verdict = last_line(out)
        self.assertTrue(
            verdict.startswith("doctor: INCOMPLETE: not checked: "), verdict
        )
        for what in ("memory.provider", "memory switches", "toolsets"):
            self.assertIn(what, verdict)
        self.assertNotRegex(out, r"(?m)^platform ")

    def test_it_says_how_to_run_it_so_that_it_can(self):
        with no_hermes():
            _, out, _ = run_doctor()
        self.assertIn("NOT READ", line_of(out, "hermes configuration: "))
        self.assertIn(
            "this interpreter cannot import Hermes",
            line_of(out, "hermes configuration: "),
        )
        how = out[out.index("hermes configuration: ") :]
        self.assertIn("scripts/doctor.py --env-file", how)
        self.assertIn("`hermes doctor`", how)
        self.assertIn("/bin/python", how)

    def test_a_problem_still_decides_the_exit_code_and_the_skipped_checks_are_named(
        self,
    ):
        env = {k: v for k, v in SETTINGS.items() if k != "OCI_DB_DSN"}
        with no_hermes(), patch.dict(os.environ):
            os.environ.pop("OCI_DB_DSN", None)
            code, out, err = run_doctor(env=env)
        self.assertEqual(code, 1)
        self.assertIn("PROBLEM: missing required settings: OCI_DB_DSN", err)
        verdict = last_line(out)
        self.assertTrue(verdict.startswith("doctor: FAILED: 1 problem"), verdict)
        self.assertIn("not checked: ", verdict)

    def test_a_configuration_hermes_cannot_load_is_not_read_either(self):
        boom = RuntimeError(f"bad yaml near password: {SECRET_PASSWORD}")
        with fake_hermes(load_config_raises=boom):
            code, out, err = run_doctor()
        self.assertEqual(code, 3, out + err)
        self.assertIn("NOT READ", line_of(out, "hermes configuration: "))
        self.assertIn("RuntimeError", line_of(out, "hermes configuration: "))
        self.assertNotIn(SECRET_PASSWORD, out + err)
        self.assertTrue(last_line(out).startswith("doctor: INCOMPLETE: not checked: "))
        self.assertNotRegex(out, r"(?m)^platform ")

    def test_a_platform_that_cannot_be_resolved_is_not_checked(self):
        with fake_hermes({}) as _config:
            real = sys.modules["hermes_cli.tools_config"]._get_platform_tools

            def flaky(cfg, platform, include_default_mcp_servers=True):
                if platform == "telegram":
                    raise KeyError(SECRET_PASSWORD)
                return real(cfg, platform, include_default_mcp_servers)

            sys.modules["hermes_cli.tools_config"]._get_platform_tools = flaky
            code, out, err = run_doctor()
        self.assertEqual(code, 3, out + err)
        self.assertIn("NOT RESOLVED (KeyError)", line_of(out, "platform telegram"))
        self.assertTrue(line_of(out, "platform cli ").endswith("yes"))
        self.assertIn("telegram", last_line(out))
        self.assertTrue(last_line(out).startswith("doctor: INCOMPLETE: not checked: "))
        self.assertNotIn(SECRET_PASSWORD, out + err)


class TestProviderSelection(unittest.TestCase):
    """memory.provider decides whether a session loads the plugin at all: on
    Hermes 0.21.6 and 0.23.6 an empty value is the built-in store alone."""

    def test_selected(self):
        with fake_hermes({}):
            code, out, _ = run_doctor()
        self.assertEqual(line_of(out, "memory.provider: "), "memory.provider: oracle")
        self.assertEqual(code, 0)

    def test_not_set_is_a_problem_that_says_what_was_found(self):
        for value in ("", None, "  "):
            with self.subTest(value=value):
                with fake_hermes({"memory": {"provider": value}}):
                    code, out, err = run_doctor()
                self.assertEqual(code, 1)
                self.assertIn("not set", line_of(out, "memory.provider: "))
                problem = line_of(err, "PROBLEM: memory.provider")
                self.assertIn("is not set", problem)
                self.assertIn("hermes config set memory.provider oracle", problem)
                self.assertTrue(
                    last_line(out).startswith("doctor: FAILED: 1 problem"),
                    last_line(out),
                )

    def test_another_provider_is_a_problem_that_names_it(self):
        with fake_hermes({"memory": {"provider": "honcho"}}):
            code, out, err = run_doctor()
        self.assertEqual(code, 1)
        self.assertIn("honcho", line_of(out, "memory.provider: "))
        self.assertIn("is `honcho`", line_of(err, "PROBLEM: memory.provider"))
        # the toolsets are still shown, as they apply once the provider is selected
        self.assertRegex(out, r"(?m)^platform cli ")
        self.assertEqual(
            line_of(out, "toolsets, as Hermes resolves them"),
            "toolsets, as Hermes resolves them for a new session (they apply once memory.provider is oracle):",
        )
        with fake_hermes({}):
            _, out, _ = run_doctor()
        self.assertEqual(
            line_of(out, "toolsets, as Hermes resolves them"),
            "toolsets, as Hermes resolves them for a new session:",
        )

    def test_a_value_that_is_no_provider_name_is_not_echoed(self):
        with fake_hermes({"memory": {"provider": f"x {SECRET_PASSWORD}"}}):
            code, out, err = run_doctor()
        self.assertEqual(code, 1)
        self.assertNotIn(SECRET_PASSWORD, out + err)
        self.assertIn("PROBLEM: memory.provider", err)

    def test_a_plugin_hermes_does_not_load_is_a_problem(self):
        calls = []
        with fake_hermes({}, provider=None, calls=calls):
            code, out, err = run_doctor()
        self.assertEqual(calls, [("load_memory_provider", "oracle")])
        self.assertEqual(code, 1)
        self.assertIn(
            "PROBLEM: Hermes does not load a memory provider named `oracle`", err
        )
        self.assertNotRegex(out, r"(?m)^platform ")
        self.assertTrue(last_line(out).startswith("doctor: FAILED: 1 problem"))

    def test_a_plugin_whose_loading_raises_is_a_problem_too(self):
        with fake_hermes({}):
            sys.modules["plugins.memory"].load_memory_provider = MagicMock(
                side_effect=RuntimeError(SECRET_PASSWORD)
            )
            code, out, err = run_doctor()
        self.assertEqual(code, 1)
        self.assertEqual(
            line_of(out, "plugin as Hermes loads it: "),
            "plugin as Hermes loads it: NOT LOADED (RuntimeError)",
        )
        self.assertIn(
            "PROBLEM: Hermes does not load a memory provider named `oracle`", err
        )
        self.assertNotIn(SECRET_PASSWORD, out + err)

    def test_the_name_asked_for_is_the_providers_own(self):
        self.assertEqual(doctor._PROVIDER, oracle_plugin.OracleMemoryProvider().name)
        self.assertRegex(
            (REPO / "plugin.yaml").read_text(encoding="utf-8"),
            rf"(?m)^name: {doctor._PROVIDER}$",
        )

    def test_a_copy_of_the_plugin_without_the_resolvers_is_not_asked(self):
        older = types.ModuleType("older_oracle_plugin")
        older.__version__ = "1.1.200"
        older.__file__ = str(REPO / "elsewhere" / "__init__.py")

        class Provider:
            pass

        Provider.__module__ = older.__name__
        with (
            patch.dict(sys.modules, {older.__name__: older}),
            fake_hermes({}, provider=Provider()),
        ):
            code, out, err = run_doctor()
        self.assertEqual(code, 3, out + err)
        self.assertIn("1.1.200", line_of(out, "plugin as Hermes loads it: "))
        self.assertIn("NOT CHECKED", line_of(out, "toolsets: "))
        self.assertNotRegex(out, r"(?m)^platform ")
        self.assertIn("toolsets", last_line(out))

    def test_the_copy_hermes_loads_is_named_when_it_is_not_this_one(self):
        with fake_hermes({}):
            _, out, _ = run_doctor()
            self.assertEqual(
                line_of(out, "plugin as Hermes loads it: "),
                f"plugin as Hermes loads it: version {oracle_plugin.__version__}",
            )
            with patch.object(
                oracle_plugin, "__file__", str(REPO / "elsewhere" / "__init__.py")
            ):
                _, out, _ = run_doctor()
        self.assertIn("another copy", line_of(out, "plugin as Hermes loads it: "))


class TestRulesAndSwitches(unittest.TestCase):
    def test_no_optional_rule_by_default(self):
        with fake_hermes({}), patch.dict(os.environ):
            os.environ.pop("HERMES_ORACLE_OPTIONAL_RULES", None)
            _, out, _ = run_doctor()
        self.assertEqual(
            line_of(out, "optional rules in force: "),
            "optional rules in force: none (HERMES_ORACLE_OPTIONAL_RULES is not set here)",
        )

    def test_the_rules_are_read_as_the_provider_reads_them(self):
        for raw, shown in (
            ("oracle_only", "oracle_only"),
            ("confidence-tags, oracle_only", "oracle_only, confidence_tags"),
            ("all", "oracle_only, confidence_tags"),
            ("none", "none"),
            ("no_such_rule", "none"),
        ):
            with self.subTest(raw=raw):
                with fake_hermes({}):
                    _, out, _ = run_doctor(
                        env=dict(SETTINGS, HERMES_ORACLE_OPTIONAL_RULES=raw)
                    )
                self.assertEqual(
                    line_of(out, "optional rules in force: "),
                    f"optional rules in force: {shown}",
                )
                with patch.dict(os.environ, {"HERMES_ORACLE_OPTIONAL_RULES": raw}):
                    provider_reads = oracle_plugin._read_tuning()["optional_rules"]
                self.assertEqual(set(shown.split(", ")) - {"none"}, set(provider_reads))

    def test_the_rules_are_reported_without_hermes_too(self):
        with no_hermes():
            _, out, _ = run_doctor(
                env=dict(SETTINGS, HERMES_ORACLE_OPTIONAL_RULES="oracle_only")
            )
        self.assertEqual(
            line_of(out, "optional rules in force: "),
            "optional rules in force: oracle_only",
        )

    def test_the_rules_can_come_from_the_env_file(self):
        with tempfile.TemporaryDirectory() as td, no_hermes(), patch.dict(os.environ):
            env_file = Path(td) / "env"
            env_file.write_text(
                "HERMES_ORACLE_OPTIONAL_RULES=write_ahead\n", encoding="utf-8"
            )
            _, out, _ = run_doctor(argv=["--env-file", str(env_file)])
        self.assertEqual(
            line_of(out, "optional rules in force: "),
            "optional rules in force: none (write_ahead is retired and adds no rule)",
        )

    def test_rules_that_cannot_be_read_are_not_checked(self):
        with (
            fake_hermes({}),
            patch.object(
                oracle_plugin, "_read_tuning", side_effect=KeyError(SECRET_PASSWORD)
            ),
        ):
            code, out, err = run_doctor()
        self.assertEqual(code, 3, out + err)
        self.assertIn("NOT READ (KeyError)", line_of(out, "optional rules in force: "))
        self.assertIn("optional rules", last_line(out))
        self.assertNotIn(SECRET_PASSWORD, out + err)

    def test_both_switches_are_reported_as_hermes_reads_them(self):
        for memory, profile in (
            (True, True),
            (False, True),
            (True, False),
            ("false", "off"),
        ):
            with self.subTest(memory=memory, profile=profile):
                config = {
                    "memory": {
                        "memory_enabled": memory,
                        "user_profile_enabled": profile,
                    }
                }
                with fake_hermes(config):
                    code, out, _ = run_doctor()
                self.assertEqual(
                    line_of(out, "memory.memory_enabled: "),
                    f"memory.memory_enabled: {'on' if _truthy(memory) else 'off'}",
                )
                self.assertEqual(
                    line_of(out, "memory.user_profile_enabled: "),
                    f"memory.user_profile_enabled: {'on' if _truthy(profile) else 'off'}",
                )
                self.assertEqual(code, 0)

    def test_switches_default_to_on(self):
        with fake_hermes({}):
            _, out, _ = run_doctor()
        self.assertEqual(
            line_of(out, "memory.memory_enabled: "), "memory.memory_enabled: on"
        )
        self.assertEqual(
            line_of(out, "memory.user_profile_enabled: "),
            "memory.user_profile_enabled: on",
        )

    def test_switches_hermes_cannot_read_are_not_checked(self):
        with fake_hermes({}):
            sys.modules["tools.memory_tool"].get_builtin_memory_store_flags = MagicMock(
                side_effect=ValueError("x")
            )
            code, out, _ = run_doctor()
        self.assertEqual(code, 3)
        self.assertIn("NOT READ (ValueError)", line_of(out, "memory.memory_enabled"))
        self.assertIn("memory switches", last_line(out))


class TestProblems(unittest.TestCase):
    def test_everything_fine(self):
        with fake_hermes({}):
            code, out, err = run_doctor()
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(last_line(out), "doctor: OK")
        self.assertEqual(
            line_of(out, "version: "), f"version: {oracle_plugin.__version__}"
        )
        self.assertEqual(line_of(out, "probe: "), "probe: SELECT 1 ok")

    def test_a_failed_probe_is_exit_1_whatever_the_toolsets_say(self):
        with fake_hermes(toolset_config(False, False, saved=True)):
            code, out, err = run_doctor(
                probe=(False, "connect failed: ORA-12541 (OperationalError)")
            )
        self.assertEqual(code, 1)
        self.assertIn("PROBLEM: database probe failed", err)
        verdict = last_line(out)
        self.assertTrue(verdict.startswith("doctor: FAILED: 1 problem"), verdict)
        self.assertIn("no oracle_* tool reaches cli", verdict)

    def test_missing_settings_and_driver(self):
        with fake_hermes({}), patch.dict(os.environ):
            for name in SETTINGS:
                os.environ.pop(name, None)
            code, out, err = run_doctor(
                env={}, driver=(False, "No module named 'oracledb'"), probe=None
            )
        self.assertEqual(code, 1)
        self.assertEqual(line_of(out, "settings set: "), "settings set: (none)")
        self.assertIn("PROBLEM: oracledb does not import in this interpreter", err)
        self.assertIn(
            "PROBLEM: missing required settings: OCI_DB_USER, OCI_DB_PASSWORD, OCI_DB_DSN",
            err,
        )
        self.assertNotIn("probe:", out)
        self.assertTrue(
            last_line(out).startswith("doctor: FAILED: 2 problems"), last_line(out)
        )

    def test_the_exit_codes_are_the_documented_ones(self):
        doc = doctor.__doc__
        for code, word in (
            (0, "OK"),
            (0, "ATTENTION"),
            (1, "FAILED"),
            (3, "INCOMPLETE"),
        ):
            self.assertRegex(doc, rf"(?m)^\s+{code}\s+doctor: {word}\b")
        install = (REPO / "INSTALL.md").read_text(encoding="utf-8")
        for word in (
            "doctor: OK",
            "doctor: ATTENTION",
            "doctor: INCOMPLETE",
            "doctor: FAILED",
        ):
            self.assertIn(word, install)


class TestRunAsAScript(unittest.TestCase):
    """The script in a process of its own, with an interpreter that has no
    Hermes and nothing mocked: it finds the plugin by its path."""

    def setUp(self):
        import importlib.util

        if importlib.util.find_spec("hermes_cli") is not None:
            self.skipTest(
                "this interpreter has Hermes: the run would read a Hermes configuration"
            )

    def _run(self, **env):
        import subprocess

        with tempfile.TemporaryDirectory() as home:
            return subprocess.run(
                [sys.executable, str(REPO / "scripts" / "doctor.py")],
                cwd=home,
                env={
                    "PATH": "/usr/bin:/bin",
                    "LANG": "en_US.UTF-8",
                    "HOME": home,
                    **env,
                },
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                timeout=120,
                check=False,
            )

    def test_no_settings_and_no_hermes(self):
        proc = self._run()
        out = proc.stdout
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn(
            "PROBLEM: missing required settings: OCI_DB_USER, OCI_DB_PASSWORD, OCI_DB_DSN",
            out,
        )
        self.assertEqual(
            line_of(out, "hermes configuration: "),
            "hermes configuration: NOT READ: this interpreter cannot import Hermes (no module hermes_cli)",
        )
        self.assertEqual(
            line_of(out, "optional rules in force: "),
            "optional rules in force: none (HERMES_ORACLE_OPTIONAL_RULES is not set here)",
        )
        self.assertNotIn("doctor: OK", out)
        # the PROBLEM lines follow the report, and the verdict is the last line of the two streams together
        self.assertLess(out.index("optional rules in force: "), out.index("PROBLEM: "))
        self.assertRegex(
            last_line(out),
            r"^doctor: FAILED: \d problems?, see the PROBLEM lines?; not checked: memory\.provider, ",
        )

    def test_the_rules_of_the_environment(self):
        proc = self._run(HERMES_ORACLE_OPTIONAL_RULES="oracle_only,write_ahead")
        self.assertEqual(
            line_of(proc.stdout, "optional rules in force: "),
            "optional rules in force: oracle_only (write_ahead is retired and adds no rule)",
        )


class TestNothingSecretIsPrinted(unittest.TestCase):
    """Names of settings, error codes and fixed words only: never a value, a
    connect string, a wallet directory or a row."""

    def _assert_clean(self, text):
        for secret in SECRETS:
            self.assertNotIn(secret, text)

    def test_a_full_report_carries_no_setting_value(self):
        for config in (
            {},
            toolset_config(False, False, saved=True),
            {"memory": {"provider": ""}},
        ):
            with fake_hermes(config):
                _, out, err = run_doctor()
            self._assert_clean(out + err)
        with no_hermes():
            _, out, err = run_doctor()
        self._assert_clean(out + err)
        self.assertEqual(
            line_of(out, "settings set: "),
            "settings set: OCI_DB_USER, OCI_DB_PASSWORD, OCI_DB_DSN, OCI_WALLET_LOCATION, OCI_WALLET_PASSWORD",
        )

    def test_values_of_an_env_file_are_not_printed(self):
        with tempfile.TemporaryDirectory() as td, no_hermes(), patch.dict(os.environ):
            for name in SETTINGS:
                os.environ.pop(name, None)
            env_file = Path(td) / "env"
            env_file.write_text(
                "".join(f"{k}='{v}'\n" for k, v in SETTINGS.items()), encoding="utf-8"
            )
            code, out, err = run_doctor(argv=["--env-file", str(env_file)], env={})
        self.assertEqual(code, 3, out + err)
        self.assertIn("OCI_DB_DSN", line_of(out, "settings set: "))
        self._assert_clean(out + err)

    def test_a_failed_connection_is_reported_by_its_error_codes_only(self):
        message = (
            f"DPY-6005: cannot connect to database (CONNECTION_ID=abc). {SECRET_DSN}\n"
            f"ORA-12541: no listener at db.doctor-test.invalid; wallet {SECRET_WALLET}/cwallet.sso; "
            f"user {SECRET_USER}/{SECRET_PASSWORD}"
        )
        driver = sys.modules["oracledb"]
        with (
            fake_hermes({}),
            patch.object(driver, "connect", side_effect=OSError(message)) as connect,
        ):
            code, out, err = run_doctor(probe=None)
        self.assertEqual(connect.call_count, 1)
        self.assertEqual(code, 1)
        self.assertEqual(
            line_of(out, "probe: "),
            "probe: connect failed: DPY-6005, ORA-12541 (OSError)",
        )
        self.assertIn("PROBLEM: database probe failed", err)
        self._assert_clean(out + err)

    def test_a_failed_statement_is_reported_by_its_error_codes_only(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        cursor.execute.side_effect = RuntimeError(
            f"ORA-00942 for {SECRET_USER}.T at {SECRET_DSN}"
        )
        with (
            fake_hermes({}),
            patch.object(sys.modules["oracledb"], "connect", return_value=conn),
        ):
            code, out, err = run_doctor(probe=None)
        self.assertEqual(code, 1)
        self.assertEqual(
            line_of(out, "probe: "), "probe: SELECT 1 failed: ORA-00942 (RuntimeError)"
        )
        conn.close.assert_called_once_with()
        self._assert_clean(out + err)

    def test_an_error_without_a_code_shows_its_type_alone(self):
        with (
            fake_hermes({}),
            patch.object(
                sys.modules["oracledb"], "connect", side_effect=ValueError(SECRET_DSN)
            ),
        ):
            _, out, err = run_doctor(probe=None)
        self.assertEqual(
            line_of(out, "probe: "), "probe: connect failed: no error code (ValueError)"
        )
        self._assert_clean(out + err)

    def test_the_probe_runs_one_statement_and_closes_the_connection(self):
        conn = MagicMock()
        cursor = conn.cursor.return_value.__enter__.return_value
        with (
            fake_hermes({}),
            patch.object(
                sys.modules["oracledb"], "connect", return_value=conn
            ) as connect,
        ):
            code, out, err = run_doctor(probe=None)
        self.assertEqual(code, 0, out + err)
        self.assertEqual(line_of(out, "probe: "), "probe: SELECT 1 ok")
        self.assertEqual(connect.call_args.kwargs["user"], SECRET_USER)
        self.assertEqual(connect.call_args.kwargs["dsn"], SECRET_DSN)
        cursor.execute.assert_called_once_with("SELECT 1 FROM DUAL")
        conn.close.assert_called_once_with()
        self._assert_clean(out + err)

    def test_no_probe_without_the_settings(self):
        with (
            no_hermes(),
            patch.dict(os.environ),
            patch.object(
                sys.modules["oracledb"], "connect", side_effect=AssertionError("no")
            ) as connect,
        ):
            for name in SETTINGS:
                os.environ.pop(name, None)
            code, out, _ = run_doctor(env={}, probe=None)
        connect.assert_not_called()
        self.assertEqual(code, 1)
        self.assertNotIn("probe:", out)

    def test_the_script_reads_no_file_on_its_own_and_prints_no_environment_value(self):
        # As tests/test_script_hygiene.py does for every script: by the source.
        src = (REPO / "scripts" / "doctor.py").read_text(encoding="utf-8")
        self.assertNotRegex(src, r'Path\.home\(\)\s*/\s*"\.hermes"')
        self.assertNotIn('.env"', src)
        for statement in re.findall(r"print\((?:[^()]|\([^()]*\))*\)", src):
            self.assertNotRegex(statement, r"environ(\.get)?[\[(]", statement)
            self.assertNotIn("connect_kwargs", statement)


if __name__ == "__main__":
    unittest.main()
