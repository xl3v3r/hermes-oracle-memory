"""#73: scripts/memory_cli.py, the operator's way to add, search, read and
delete a row outside a Hermes session. No database.

The script starts the plugin's provider and hands each command to the handler
the oracle_* tools use. Pinned here: the arguments it accepts, the one call it
makes for each command, its exit codes, and the two signatures of the provider
it relies on, so that a change of either fails a test and not an operator.
"""

import contextlib
import inspect
import io
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import create_autospec, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: E402,F401
import __init__ as oracle_plugin  # noqa: E402
from scripts import _common as common  # noqa: E402
from scripts import memory_cli as cli  # noqa: E402

REPO = Path(root_dir)
OK_REPLY = json.dumps({"result": "stored", "memory_id": "fact_0123456789abcdef"})
SECRETS = {
    "OCI_DB_USER": "CLI_TEST_USER_4d1a",
    "OCI_DB_PASSWORD": "cli-test-password-8e2f",
    "OCI_DB_DSN": "db.cli-test.invalid:1522/cli_test_service",
    "OCI_WALLET_LOCATION": "/srv/cli-test/wallet-6a3c",
}


def provider_mock(reply=OK_REPLY):
    """A provider with the real class's signatures: a call the real provider
    would refuse (a missing or an unknown argument) raises TypeError here."""
    provider = create_autospec(oracle_plugin.OracleMemoryProvider, instance=True)
    provider.handle_tool_call.return_value = reply
    return provider


def run_cli(argv, provider=None, env=None):
    """Run main() with *provider* as the started provider; returns
    (exit code, stdout, stderr, provider, the arguments _provider got)."""
    provider = provider if provider is not None else provider_mock()
    out, err = io.StringIO(), io.StringIO()
    with (
        patch.object(cli, "_provider", return_value=provider) as start,
        patch.object(sys, "argv", ["memory_cli.py", *argv]),
        patch.dict(os.environ, env or {}),
        contextlib.redirect_stdout(out),
        contextlib.redirect_stderr(err),
    ):
        try:
            cli.main()
        except SystemExit as exc:
            code = exc.code
        else:  # pragma: no cover - main() always exits
            code = None
    return code, out.getvalue(), err.getvalue(), provider, start


class TestCommands(unittest.TestCase):
    """One call of the tool handler per command, with the arguments given."""

    def _one_call(self, argv):
        code, out, err, provider, _ = run_cli(argv)
        self.assertEqual(code, 0, out + err)
        provider.handle_tool_call.assert_called_once()
        return provider.handle_tool_call.call_args.args

    def test_add(self):
        self.assertEqual(
            self._one_call(["add", "The deploy window is Tuesday"]),
            ("oracle_add", {"content": "The deploy window is Tuesday"}),
        )

    def test_add_with_every_option(self):
        args = self._one_call(
            [
                "add",
                "a fact",
                "--memory-id",
                "handoff:x:y",
                "--tags",
                "handoff, project:x,,",
                "--target",
                "user",
            ]
        )
        self.assertEqual(
            args,
            (
                "oracle_add",
                {
                    "content": "a fact",
                    "memory_id": "handoff:x:y",
                    "tags": ["handoff", "project:x"],
                    "target": "user",
                },
            ),
        )

    def test_search(self):
        self.assertEqual(
            self._one_call(["search", "deploy window"]),
            ("oracle_search", {"query": "deploy window"}),
        )

    def test_search_with_every_option(self):
        args = self._one_call(
            ["search", "deploy window", "--top-k", "3", "--mode", "text"]
        )
        self.assertEqual(
            args,
            ("oracle_search", {"query": "deploy window", "top_k": 3, "mode": "text"}),
        )

    def test_get_by_id(self):
        self.assertEqual(
            self._one_call(["get", "--memory-id", "fact_1"]),
            ("oracle_get", {"memory_id": "fact_1"}),
        )

    def test_get_by_tags_with_a_limit(self):
        args = self._one_call(["get", "--tags", "handoff,project:x", "--limit", "5"])
        self.assertEqual(
            args, ("oracle_get", {"tags": ["handoff", "project:x"], "limit": 5})
        )

    def test_get_delete(self):
        args = self._one_call(["get", "--memory-id", "fact_1", "--delete"])
        self.assertEqual(args, ("oracle_delete", {"memory_id": "fact_1"}))

    def test_get_delete_never_reads_and_takes_the_id_alone(self):
        code, _, _, provider, _ = run_cli(
            ["get", "--memory-id", "fact_1", "--tags", "a", "--limit", "9", "--delete"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(
            [c.args[0] for c in provider.handle_tool_call.call_args_list],
            ["oracle_delete"],
        )
        self.assertEqual(
            provider.handle_tool_call.call_args.args[1], {"memory_id": "fact_1"}
        )

    def test_split_tags(self):
        self.assertIsNone(cli._split_tags(None))
        self.assertIsNone(cli._split_tags(""))
        self.assertIsNone(cli._split_tags(" , ,"))
        self.assertEqual(cli._split_tags(" a ,b,, c:d "), ["a", "b", "c:d"])


class TestExitCodes(unittest.TestCase):
    def test_the_reply_is_printed_as_the_tool_gave_it(self):
        code, out, err, _, _ = run_cli(
            ["get", "--memory-id", "fact_1"],
            provider_mock('{"results": [], "count": 0}'),
        )
        self.assertEqual((code, out, err), (0, '{"results": [], "count": 0}\n', ""))

    def test_a_tool_error_is_exit_1(self):
        for command in (
            ["add", "x"],
            ["search", "x"],
            ["get", "--memory-id", "x"],
            ["get", "--memory-id", "x", "--delete"],
        ):
            with self.subTest(command=command):
                reply = json.dumps({"error": "Oracle memory not initialized"})
                code, out, _, provider, _ = run_cli(command, provider_mock(reply))
                self.assertEqual(code, 1)
                self.assertEqual(out, reply + "\n")
                provider.shutdown.assert_called_once_with()

    def test_a_reply_that_only_mentions_an_error_is_not_one(self):
        for reply in (
            '{"result": "no error"}',
            '["error"]',
            '"error"',
            "not json: error",
        ):
            with self.subTest(reply=reply):
                self.assertEqual(run_cli(["search", "x"], provider_mock(reply))[0], 0)

    def test_the_provider_is_shut_down_after_the_call(self):
        _, _, _, provider, _ = run_cli(["add", "x"])
        provider.shutdown.assert_called_once_with()
        names = [c[0] for c in provider.method_calls]
        self.assertEqual(names, ["handle_tool_call", "shutdown"])

    def test_the_provider_is_shut_down_when_the_call_raises(self):
        provider = provider_mock()
        provider.handle_tool_call.side_effect = RuntimeError("boom")
        with self.assertRaises(RuntimeError):
            run_cli(["add", "x"], provider)
        provider.shutdown.assert_called_once_with()


class TestUsage(unittest.TestCase):
    def test_usage_errors_are_exit_2_and_start_no_provider(self):
        for argv in (
            [],
            ["bogus"],
            ["add"],
            ["search"],
            ["search", "x", "--top-k", "many"],
            ["get", "--limit", "x"],
            ["add", "x", "--no-such-option"],
        ):
            with self.subTest(argv=argv):
                code, out, err, provider, start = run_cli(argv)
                self.assertEqual(code, 2, out + err)
                self.assertIn("usage:", err)
                start.assert_not_called()
                provider.handle_tool_call.assert_not_called()

    def test_delete_without_an_id_is_refused_before_the_provider_is_started(self):
        # A usage error must not open a connection to the database first.
        for argv in (["get", "--delete"], ["get", "--tags", "a", "--delete"]):
            with self.subTest(argv=argv):
                code, out, err, provider, start = run_cli(argv)
                self.assertEqual(code, 2)
                self.assertIn("--delete needs --memory-id", err)
                self.assertEqual(out, "")
                start.assert_not_called()
                provider.handle_tool_call.assert_not_called()

    def test_the_table_option_reaches_the_provider(self):
        _, _, _, _, start = run_cli(
            ["--table", "scratch_table", "get", "--memory-id", "x"]
        )
        start.assert_called_once_with("scratch_table")
        _, _, _, _, start = run_cli(["get", "--memory-id", "x"])
        start.assert_called_once_with(None)

    def test_the_env_file_is_loaded_before_the_provider_is_started(self):
        seen = {}
        provider = provider_mock()

        def start(table):
            seen["value"] = os.environ.get("HOM_CLI_TEST_KEY")
            return provider

        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ):
            os.environ.pop("HOM_CLI_TEST_KEY", None)
            env_file = Path(td) / "env"
            env_file.write_text("HOM_CLI_TEST_KEY=from-the-file\n", encoding="utf-8")
            with (
                patch.object(cli, "_provider", side_effect=start),
                patch.object(
                    sys,
                    "argv",
                    ["memory_cli.py", "--env-file", str(env_file), "search", "x"],
                ),
                contextlib.redirect_stdout(io.StringIO()),
                self.assertRaises(SystemExit) as done,
            ):
                cli.main()
        self.assertEqual(done.exception.code, 0)
        self.assertEqual(seen["value"], "from-the-file")

    def test_help_documents_the_four_uses(self):
        doc = cli.__doc__
        for use in (
            'add "fact"',
            'search "query"',
            "get --memory-id ID",
            "get --memory-id ID --delete",
        ):
            self.assertIn(f"scripts/memory_cli.py {use}", doc)
        for document in ("README.md", "INSTALL.md"):
            text = (REPO / document).read_text(encoding="utf-8")
            for use in (" add ", " search ", " get --memory-id ", " --delete"):
                self.assertRegex(
                    text,
                    rf"scripts/memory_cli\.py [^\n]*{use.strip()}",
                    f"{document}: {use}",
                )


class TestProviderStart(unittest.TestCase):
    """_provider(): how the script starts the plugin's provider, and the
    signatures of the provider that it relies on."""

    def _fake_plugin(self):
        plugin = types.ModuleType("fake_oracle_plugin")
        instance = provider_mock()
        plugin.OracleMemoryProvider = create_autospec(
            oracle_plugin.OracleMemoryProvider, return_value=instance
        )
        return plugin, instance

    def test_it_initializes_one_provider_under_the_active_hermes_home(self):
        plugin, instance = self._fake_plugin()
        with (
            tempfile.TemporaryDirectory() as td,
            patch.object(common, "load_plugin", return_value=plugin),
            patch.dict(os.environ, {"HERMES_HOME": td}),
        ):
            got = cli._provider(None)
            self.assertIs(got, instance)
            plugin.OracleMemoryProvider.assert_called_once_with()
            instance.initialize.assert_called_once_with(
                "memory-cli", hermes_home=Path(td)
            )
            self.assertNotIn("HERMES_ORACLE_TABLE", os.environ)

    def test_the_table_is_set_before_the_provider_reads_it(self):
        plugin, instance = self._fake_plugin()
        seen = {}
        instance.initialize.side_effect = lambda *a, **k: seen.update(
            table=os.environ.get("HERMES_ORACLE_TABLE")
        )
        with (
            patch.object(common, "load_plugin", return_value=plugin),
            patch.dict(os.environ),
        ):
            os.environ.pop("HERMES_ORACLE_TABLE", None)
            cli._provider("scratch_table")
        self.assertEqual(seen, {"table": "scratch_table"})

    def test_the_signatures_the_script_relies_on(self):
        provider = oracle_plugin.OracleMemoryProvider

        def shape(fn):
            return [
                (p.name, p.kind.name, p.default is inspect.Parameter.empty)
                for p in inspect.signature(fn).parameters.values()
            ]

        self.assertEqual(
            shape(provider.initialize),
            [
                ("self", "POSITIONAL_OR_KEYWORD", True),
                ("session_id", "POSITIONAL_OR_KEYWORD", True),
                ("kwargs", "VAR_KEYWORD", True),
            ],
        )
        self.assertEqual(
            shape(provider.handle_tool_call),
            [
                ("self", "POSITIONAL_OR_KEYWORD", True),
                ("tool_name", "POSITIONAL_OR_KEYWORD", True),
                ("args", "POSITIONAL_OR_KEYWORD", True),
                ("kwargs", "VAR_KEYWORD", True),
            ],
        )
        self.assertEqual(
            shape(provider.shutdown), [("self", "POSITIONAL_OR_KEYWORD", True)]
        )
        self.assertEqual(
            shape(provider.__init__)[1:], []
        )  # the script creates it without arguments

    def test_the_calls_the_script_makes_fit_those_signatures(self):
        provider = oracle_plugin.OracleMemoryProvider
        inspect.signature(provider.initialize).bind(
            object(), "memory-cli", hermes_home=Path(".")
        )
        inspect.signature(provider.handle_tool_call).bind(
            object(), "oracle_add", {"content": "x"}
        )
        inspect.signature(provider.shutdown).bind(object())

    def test_the_handler_reads_the_home_from_the_keyword_the_script_passes(self):
        # initialize() takes the home as kwargs["hermes_home"]: a rename there would
        # leave the script's provider on a default home without any error.
        src = inspect.getsource(oracle_plugin.OracleMemoryProvider.initialize)
        self.assertIn('kwargs.get("hermes_home")', src)

    def test_the_tools_the_script_calls_exist(self):
        offered = {schema["name"] for schema in oracle_plugin.TOOL_SCHEMAS}
        self.assertLessEqual(
            {"oracle_add", "oracle_search", "oracle_get", "oracle_delete"}, offered
        )
        by_name = {schema["name"]: schema for schema in oracle_plugin.TOOL_SCHEMAS}
        sent = {
            "oracle_add": {"content", "memory_id", "tags", "target"},
            "oracle_search": {"query", "top_k", "mode"},
            "oracle_get": {"memory_id", "tags", "limit"},
            "oracle_delete": {"memory_id"},
        }
        for name, keys in sent.items():
            properties = set(by_name[name]["parameters"]["properties"])
            self.assertLessEqual(keys, properties, name)


class TestNothingSecretIsPrinted(unittest.TestCase):
    def test_no_setting_value_reaches_the_output_or_the_tool_arguments(self):
        for argv in (
            ["add", "x"],
            ["search", "x"],
            ["get", "--memory-id", "x"],
            ["get", "--memory-id", "x", "--delete"],
            ["get", "--delete"],
            [],
        ):
            with self.subTest(argv=argv):
                _, out, err, provider, _ = run_cli(argv, env=SECRETS)
                sent = json.dumps(
                    [list(c.args) for c in provider.handle_tool_call.call_args_list]
                )
                for secret in SECRETS.values():
                    self.assertNotIn(secret, out + err + sent)

    def test_values_of_an_env_file_are_not_printed(self):
        with tempfile.TemporaryDirectory() as td, patch.dict(os.environ):
            for name in SECRETS:
                os.environ.pop(name, None)
            env_file = Path(td) / "env"
            env_file.write_text(
                "".join(f'export {k}="{v}"\n' for k, v in SECRETS.items()),
                encoding="utf-8",
            )
            code, out, err, _, _ = run_cli(["--env-file", str(env_file), "search", "x"])
        self.assertEqual(code, 0)
        for secret in SECRETS.values():
            self.assertNotIn(secret, out + err)

    def test_the_script_prints_the_reply_and_fixed_words_only(self):
        # As tests/test_script_hygiene.py does for every script: by the source.
        import re

        src = (REPO / "scripts" / "memory_cli.py").read_text(encoding="utf-8")
        self.assertNotRegex(src, r'Path\.home\(\)\s*/\s*"\.hermes"')
        prints = re.findall(r"print\((?:[^()]|\([^()]*\))*\)", src)
        self.assertEqual(len(prints), 3, prints)
        for statement in prints:
            self.assertNotRegex(statement, r"environ|connect_kwargs|wallet", statement)


if __name__ == "__main__":
    unittest.main()
