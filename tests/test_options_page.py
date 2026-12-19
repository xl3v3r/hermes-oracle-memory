"""The options page: plugin.yaml declares it (config_schema), the provider
reads what it saved (plugins.entries.oracle.settings of config.yaml) below the
environment, and the scripts read a setting from the same places in the same
order. Fully mocked; no database, no Hermes."""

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
scripts_dir = os.path.join(root_dir, "scripts")
if scripts_dir not in sys.path:
    sys.path.insert(0, scripts_dir)

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402
import doctor  # noqa: E402

common = doctor.common
REPO = Path(root_dir)
MANIFEST = (REPO / "plugin.yaml").read_text(encoding="utf-8")
README = (REPO / "README.md").read_text(encoding="utf-8")

# The credentials: fields of the page that Hermes keeps in .env.
SECRETS = {
    "db_user": "OCI_DB_USER",
    "db_password": "OCI_DB_PASSWORD",
    "db_dsn": "OCI_DB_DSN",
    "wallet_password": "OCI_WALLET_PASSWORD",
}
# Types of a config_schema field that Hermes type-checks and renders.
KNOWN_TYPES = {"str", "int", "float", "bool", "secret"}


def _scalar(text: str):
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] == '"':
        return text[1:-1].replace('\\"', '"')
    if text.startswith("[") and text.endswith("]"):
        return [_scalar(item) for item in text[1:-1].split(",") if item.strip()]
    if text in ("true", "false"):
        return text == "true"
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if re.fullmatch(r"-?\d+\.\d+", text):
        return float(text)
    return text


def _schema(manifest: str) -> dict[str, dict]:
    """config_schema of plugin.yaml, read without a YAML library (the test
    environment has none): fields at two spaces, their keys at four, one line
    each. A line in any other shape fails the test that reads it."""
    lines = manifest.splitlines()
    start = lines.index("config_schema:")
    fields: dict[str, dict] = {}
    current = None
    for line in lines[start + 1 :]:
        if not line.strip() or line.lstrip().startswith("#"):
            if line and not line.startswith(" "):
                break  # a comment at the left margin ends the block
            continue
        if not line.startswith(" "):
            break
        field = re.fullmatch(r"  ([a-z][a-z0-9_]*):", line)
        if field:
            current = fields.setdefault(field.group(1), {})
            continue
        prop = re.fullmatch(r"    ([a-z_]+): (.+)", line)
        if not prop or current is None:
            raise AssertionError(
                f"plugin.yaml: unexpected line in config_schema: {line!r}"
            )
        current[prop.group(1)] = _scalar(prop.group(2))
    return fields


SCHEMA = _schema(MANIFEST)


class _Config:
    """A stand-in for hermes_cli.config: what Hermes would return for the
    profile's config.yaml."""

    def __init__(self, settings=None, raw=None, error=None):
        self.config = (
            raw
            if raw is not None
            else {"plugins": {"entries": {"oracle": {"settings": settings or {}}}}}
        )
        self.error = error

    def __enter__(self):
        hermes_cli = types.ModuleType("hermes_cli")
        config = types.ModuleType("hermes_cli.config")

        def load_config_readonly():
            if self.error:
                raise self.error
            return self.config

        config.load_config_readonly = load_config_readonly
        hermes_cli.config = config
        self._patch = patch.dict(
            sys.modules, {"hermes_cli": hermes_cli, "hermes_cli.config": config}
        )
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()


def _no_env(*names):
    """The environment without *names* (and with nothing else changed)."""
    kept = {k: v for k, v in os.environ.items() if k not in names}
    return patch.dict(os.environ, kept, clear=True)


ALL_NAMES = tuple(oracle_plugin._SETTING_KEYS)


class TestManifestDeclaresThePage(unittest.TestCase):
    def test_the_manifest_parser_agrees_with_a_yaml_library_where_there_is_one(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("no YAML library here; the reader above is what CI uses")
        self.assertEqual(yaml.safe_load(MANIFEST)["config_schema"], SCHEMA)

    def test_every_setting_the_provider_reads_from_the_page_is_a_field(self):
        for name, key in oracle_plugin._SETTING_KEYS.items():
            with self.subTest(name=name):
                self.assertIn(key, SCHEMA)
                self.assertEqual(SCHEMA[key].get("env"), name)
                self.assertNotEqual(SCHEMA[key].get("type"), "secret")

    def test_every_field_is_read_or_is_a_credential(self):
        keys = set(oracle_plugin._SETTING_KEYS.values())
        for key, spec in SCHEMA.items():
            with self.subTest(key=key):
                if spec.get("type") == "secret":
                    self.assertEqual(spec.get("env"), SECRETS.get(key))
                else:
                    self.assertIn(key, keys)
        self.assertEqual(
            {k for k, s in SCHEMA.items() if s.get("type") == "secret"}, set(SECRETS)
        )

    def test_a_credential_is_never_read_from_config_yaml(self):
        for name in SECRETS.values():
            self.assertNotIn(name, oracle_plugin._SETTING_KEYS)
        with (
            _Config({"db_password": "x", "db_user": "y", "db_dsn": "z"}),
            _no_env(*SECRETS.values()),
        ):
            for name in SECRETS.values():
                self.assertEqual(oracle_plugin._setting(name), "")

    def test_a_secret_field_is_not_marked_required(self):
        # Hermes warns at every load that a required key is missing from the
        # settings, and a secret is never in the settings: it is in .env.
        for key in SECRETS:
            self.assertNotIn("required", SCHEMA[key])

    def test_every_field_can_be_rendered_and_names_its_variable(self):
        for key, spec in SCHEMA.items():
            with self.subTest(key=key):
                self.assertIn(spec.get("type"), KNOWN_TYPES)
                self.assertTrue(spec.get("label"))
                self.assertIn(f"Variable: {spec['env']}", spec.get("description", ""))
                self.assertRegex(key, r"^[a-z][a-z0-9_]*$")
                if spec["type"] != "secret":
                    self.assertIn("default", spec)

    def test_a_list_of_choices_has_no_empty_choice_and_holds_its_default(self):
        for key, spec in SCHEMA.items():
            if "choices" in spec:
                with self.subTest(key=key):
                    self.assertTrue(
                        all(isinstance(c, str) and c for c in spec["choices"])
                    )
                    self.assertIn(spec["default"], spec["choices"])

    def test_the_scripts_know_the_same_fields(self):
        self.assertEqual(common.SETTING_KEYS, oracle_plugin._SETTING_KEYS)
        self.assertEqual(common.PLUGIN_ID, oracle_plugin._PLUGIN_ID)
        self.assertEqual(
            dict(common._SETTING_UNSET_CHOICES),
            dict(oracle_plugin._SETTING_UNSET_CHOICES),
        )
        for value in (
            True,
            False,
            0,
            7,
            3.0,
            0.85,
            " rrf ",
            "",
            ["a", " b ", ""],
            None,
            {},
            float("nan"),
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    common._setting_text(value), oracle_plugin._setting_text(value)
                )


class TestDefaultsOnThePageAreTheProvidersOwn(unittest.TestCase):
    def test_numbers(self):
        p = oracle_plugin
        expected = {
            "pool_min": p._DEFAULT_POOL_MIN,
            "pool_max": p._DEFAULT_POOL_MAX,
            "pool_increment": p._DEFAULT_POOL_INCREMENT,
            "pool_wait_timeout_ms": p._DEFAULT_POOL_WAIT_TIMEOUT_MS,
            "pool_idle_timeout": p._DEFAULT_POOL_IDLE_TIMEOUT_SECS,
            "search_timeout_ms": p._DEFAULT_SEARCH_TIMEOUT_MS,
            "ingest_timeout": p._DEFAULT_INGEST_TIMEOUT_SECS,
        }
        for key, value in expected.items():
            with self.subTest(key=key):
                self.assertEqual(SCHEMA[key]["default"], value)

    def test_what_an_unset_environment_gives_is_what_the_page_shows(self):
        with _no_env(*ALL_NAMES):
            tuning = oracle_plugin._read_tuning()
            self.assertEqual(SCHEMA["ranking"]["default"], tuning["ranking"])
            self.assertEqual(
                SCHEMA["add_similar_min"]["default"], tuning["add_similar_min"]
            )
            self.assertEqual(
                SCHEMA["skill_fetch_max_chunks"]["default"],
                tuning["skill_fetch_max_chunks"],
            )
            self.assertEqual(
                SCHEMA["min_candidate_pool"]["default"], tuning["min_candidate_pool"]
            )
            self.assertEqual(
                SCHEMA["max_chunks_per_skill"]["default"],
                tuning["max_chunks_per_source"],
            )
            self.assertEqual(
                SCHEMA["recency_floor"]["default"], tuning["recency_floor"]
            )
            self.assertEqual(
                SCHEMA["recency_scale_days"]["default"], tuning["recency_scale_days"]
            )
            self.assertEqual(
                SCHEMA["telemetry_weight"]["default"], tuning["telemetry_weight"]
            )
            self.assertEqual(
                SCHEMA["disable_rerank"]["default"], not tuning["rerank_enabled"]
            )
            self.assertEqual(
                SCHEMA["approx_vector_search"]["default"],
                tuning["approx_vector_search"],
            )
            self.assertEqual(
                SCHEMA["sync_skills_tool"]["default"], tuning["sync_skills_tool"]
            )
            self.assertEqual(
                oracle_plugin._parse_capture(SCHEMA["capture"]["default"]),
                tuning["capture"],
            )
            self.assertEqual(
                oracle_plugin._parse_optional_rules(
                    SCHEMA["optional_rules"]["default"]
                ),
                tuning["optional_rules"],
            )
            self.assertEqual(
                tuple(SCHEMA["no_memory_platforms"]["default"].split(",")),
                oracle_plugin._no_memory_list()[0],
            )
            self.assertEqual(oracle_plugin._pool_sizes(), (2, 6, 1))
        self.assertEqual(SCHEMA["embed_text_chars"]["default"], 1200)
        self.assertEqual(SCHEMA["prefetch_wait"]["default"], 3)
        self.assertEqual(SCHEMA["table"]["default"].lower(), "hermes_agent_memory")
        self.assertEqual(SCHEMA["onnx_model"]["default"], "BGE_BASE_EN_V1_5")

    def test_choices(self):
        self.assertEqual(
            set(SCHEMA["ranking"]["choices"]), set(oracle_plugin._RANKINGS)
        )
        self.assertEqual(
            tuple(SCHEMA["scope_mode"]["choices"]), oracle_plugin._SCOPE_MODES
        )
        self.assertEqual(SCHEMA["scope_mode"]["default"], "off")
        unset = oracle_plugin._SETTING_UNSET_CHOICES["HERMES_ORACLE_SCHEMA_POLICY"]
        self.assertEqual(
            set(SCHEMA["schema_policy"]["choices"]), set(unset) | {"REQUIRE_EXISTING"}
        )
        self.assertIn(SCHEMA["schema_policy"]["default"], unset)


class TestReadingOrder(unittest.TestCase):
    """The profile's .env, then the process environment, then the page."""

    NAME = "HERMES_ORACLE_RANKING"

    def test_the_page_is_read_when_the_environment_has_nothing(self):
        with _Config({"ranking": "weighted"}), _no_env(self.NAME):
            self.assertEqual(oracle_plugin._setting(self.NAME), "weighted")
            self.assertEqual(oracle_plugin._setting_source(self.NAME), "options page")
            self.assertEqual(oracle_plugin._read_tuning()["ranking"], "weighted")

    def test_the_process_environment_wins(self):
        with (
            _Config({"ranking": "weighted"}),
            patch.dict(os.environ, {self.NAME: "rrf"}),
        ):
            self.assertEqual(oracle_plugin._setting(self.NAME), "rrf")
            self.assertEqual(oracle_plugin._setting_source(self.NAME), "environment")

    def test_the_profiles_env_file_wins(self):
        with (
            _Config({"ranking": "weighted"}),
            _no_env(self.NAME),
            patch.object(oracle_plugin, "get_secret", return_value="rrf"),
        ):
            self.assertEqual(oracle_plugin._setting(self.NAME), "rrf")
            self.assertEqual(oracle_plugin._setting_source(self.NAME), "environment")

    def test_an_empty_variable_does_not_hide_the_page(self):
        with (
            _Config({"ranking": "weighted"}),
            patch.dict(os.environ, {self.NAME: "  "}),
        ):
            self.assertEqual(oracle_plugin._setting(self.NAME), "weighted")

    def test_nothing_anywhere_is_the_default(self):
        with _Config({}), _no_env(self.NAME):
            self.assertEqual(oracle_plugin._setting(self.NAME), "")
            self.assertEqual(oracle_plugin._setting(self.NAME, "rrf"), "rrf")
            self.assertEqual(oracle_plugin._setting_source(self.NAME), "")

    def test_without_hermes_the_page_is_not_read(self):
        with (
            _no_env(self.NAME),
            patch.dict(sys.modules, {"hermes_cli": None, "hermes_cli.config": None}),
        ):
            self.assertEqual(oracle_plugin._config_settings(), {})
            self.assertEqual(oracle_plugin._setting(self.NAME, "rrf"), "rrf")

    def test_a_config_that_cannot_be_read_is_a_setting_that_is_not_set(self):
        shapes = (
            {"plugins": None},
            {"plugins": []},
            {"plugins": {"entries": "x"}},
            {"plugins": {"entries": {"oracle": None}}},
            {"plugins": {"entries": {"oracle": {"settings": ["ranking"]}}}},
            {"plugins": {"entries": {"other": {"settings": {"ranking": "weighted"}}}}},
            [],
            None,
        )
        for raw in shapes:
            with (
                self.subTest(raw=raw),
                _Config(raw=raw if raw is not None else {}),
                _no_env(self.NAME),
            ):
                self.assertEqual(oracle_plugin._setting(self.NAME, "rrf"), "rrf")
        with (
            _Config(error=RuntimeError("config.yaml is not valid YAML")),
            _no_env(self.NAME),
        ):
            self.assertEqual(oracle_plugin._setting(self.NAME, "rrf"), "rrf")
        with (
            patch.dict(
                sys.modules,
                {"hermes_cli": MagicMock(), "hermes_cli.config": MagicMock()},
            ),
            _no_env(self.NAME),
        ):
            self.assertEqual(oracle_plugin._setting(self.NAME, "rrf"), "rrf")

    def test_a_name_the_page_has_no_field_for_is_not_looked_up(self):
        with (
            _Config({"host_id": "x", "search_timeout": 9}),
            _no_env("HERMES_HOST_ID", "HERMES_ORACLE_SEARCH_TIMEOUT"),
        ):
            self.assertEqual(oracle_plugin._setting("HERMES_HOST_ID"), "")
            self.assertEqual(oracle_plugin._setting("HERMES_ORACLE_SEARCH_TIMEOUT"), "")


class TestSavedValuesAreReadAsTheirVariablesWouldBe(unittest.TestCase):
    def test_a_switch(self):
        name = "HERMES_ORACLE_SYNC_SKILLS_TOOL"
        with _no_env(*ALL_NAMES):
            with _Config({"sync_skills_tool": True}):
                self.assertTrue(oracle_plugin._read_tuning()["sync_skills_tool"])
                self.assertEqual(oracle_plugin._setting(name), "true")
            with _Config({"sync_skills_tool": False}):
                self.assertFalse(oracle_plugin._read_tuning()["sync_skills_tool"])
            with _Config({"disable_rerank": True}):
                self.assertFalse(oracle_plugin._read_tuning()["rerank_enabled"])
            with _Config({"disable_rerank": False}):
                self.assertTrue(oracle_plugin._read_tuning()["rerank_enabled"])
            with _Config({"cron_unscheduled_memory": True}):
                self.assertIn(
                    oracle_plugin._setting(oracle_plugin._CRON_SETTING),
                    oracle_plugin._CRON_ON,
                )
            with _Config({"cron_unscheduled_memory": False}):
                self.assertNotIn(
                    oracle_plugin._setting(oracle_plugin._CRON_SETTING),
                    oracle_plugin._CRON_ON,
                )

    def test_numbers(self):
        with _no_env(*ALL_NAMES):
            with _Config({"pool_min": 0, "pool_max": 12, "pool_increment": 2}):
                self.assertEqual(oracle_plugin._pool_sizes(), (0, 12, 2))
            with _Config({"pool_max": 12.0}):
                self.assertEqual(oracle_plugin._pool_sizes()[1], 12)
            with _Config({"search_timeout_ms": 45000, "ingest_timeout": 900}):
                self.assertEqual(oracle_plugin._search_timeout_ms(), 45000)
                self.assertEqual(oracle_plugin._ingest_timeout_secs(), 900.0)
            with _Config({"recency_floor": 0.5, "add_similar_min": 0}):
                tuning = oracle_plugin._read_tuning()
                self.assertEqual(tuning["recency_floor"], 0.5)
                self.assertEqual(tuning["add_similar_min"], 0.0)
            with _Config({"pool_wait_timeout_ms": 5000, "pool_idle_timeout": 60}):
                self.assertEqual(oracle_plugin._pool_wait_timeout_ms(), 5000)
                self.assertEqual(oracle_plugin._pool_idle_timeout_secs(), 60)

    def test_a_number_out_of_range_is_clamped_as_the_variable_is(self):
        with _no_env(*ALL_NAMES), _Config({"pool_max": 500, "search_timeout_ms": 5}):
            self.assertEqual(
                oracle_plugin._pool_sizes()[1], oracle_plugin._POOL_SIZE_CEILING
            )
            self.assertEqual(oracle_plugin._search_timeout_ms(), 1000)

    def test_lists(self):
        with _no_env(*ALL_NAMES):
            with _Config({"capture": "turn"}):
                self.assertEqual(
                    oracle_plugin._read_tuning()["capture"], frozenset({"turn"})
                )
            with _Config({"capture": ["turn", "skill_usage"]}):
                self.assertEqual(
                    oracle_plugin._read_tuning()["capture"],
                    frozenset({"turn", "skill_usage"}),
                )
            with _Config({"optional_rules": "all"}):
                self.assertEqual(
                    oracle_plugin._read_tuning()["optional_rules"],
                    frozenset(oracle_plugin._OPTIONAL_RULES),
                )
            with _Config({"no_memory_platforms": "none"}):
                self.assertEqual(oracle_plugin._no_memory_list(), ((), "", True))
            with _Config({"no_memory_platforms": "cron, webhook"}):
                self.assertEqual(
                    oracle_plugin._no_memory_list()[0], ("cron", "webhook")
                )
            with _Config({"no_memory_platforms": ""}):
                self.assertEqual(
                    oracle_plugin._no_memory_list(),
                    (oracle_plugin._NO_MEMORY_DEFAULT, "", False),
                )

    def test_the_choice_that_stands_for_unset(self):
        name = "HERMES_ORACLE_SCHEMA_POLICY"
        with _no_env(name):
            with _Config({"schema_policy": "create_missing"}):
                self.assertEqual(oracle_plugin._setting(name), "")
                self.assertEqual(oracle_plugin._setting_source(name), "")
            with _Config({"schema_policy": "REQUIRE_EXISTING"}):
                self.assertEqual(oracle_plugin._setting(name), "REQUIRE_EXISTING")

    def test_a_value_of_no_kind_is_not_set(self):
        with (
            _no_env(*ALL_NAMES),
            _Config(
                {"ranking": {"a": 1}, "pool_max": None, "recency_floor": float("inf")}
            ),
        ):
            self.assertEqual(oracle_plugin._setting("HERMES_ORACLE_RANKING"), "")
            self.assertEqual(
                oracle_plugin._pool_sizes()[1], oracle_plugin._DEFAULT_POOL_MAX
            )
            self.assertEqual(oracle_plugin._read_tuning()["recency_floor"], 0.85)

    def test_the_wallet_directory(self):
        provider = oracle_plugin.OracleMemoryProvider()
        with (
            _no_env("OCI_WALLET_LOCATION", "TNS_ADMIN"),
            _Config({"wallet_location": "/srv/wallet"}),
        ):
            self.assertEqual(provider._find_wallet_dir(), "/srv/wallet")
        with (
            patch.dict(os.environ, {"OCI_WALLET_LOCATION": "/etc/wallet"}),
            _Config({"wallet_location": "/srv/wallet"}),
        ):
            self.assertEqual(provider._find_wallet_dir(), "/etc/wallet")


class TestScriptsReadThePage(unittest.TestCase):
    def setUp(self):
        self._state = (
            common.SETTINGS_STATE,
            common.SETTINGS_APPLIED,
            common.SETTINGS_OVERRIDDEN,
        )
        common.SETTINGS_APPLIED, common.SETTINGS_OVERRIDDEN = [], []

    def tearDown(self):
        common.SETTINGS_STATE, common.SETTINGS_APPLIED, common.SETTINGS_OVERRIDDEN = (
            self._state
        )

    def test_page_values_reach_the_environment_and_the_environment_wins(self):
        saved = {
            "table": "T2",
            "embed_text_chars": 3000,
            "sync_skills_tool": True,
            "ranking": "weighted",
        }
        with (
            _Config(saved),
            _no_env(*ALL_NAMES),
            patch.dict(os.environ, {"HERMES_ORACLE_RANKING": "rrf"}),
        ):
            applied = common.load_settings()
            self.assertEqual(os.environ["HERMES_ORACLE_TABLE"], "T2")
            self.assertEqual(os.environ["HERMES_ORACLE_EMBED_TEXT_CHARS"], "3000")
            self.assertEqual(os.environ["HERMES_ORACLE_SYNC_SKILLS_TOOL"], "true")
            self.assertEqual(os.environ["HERMES_ORACLE_RANKING"], "rrf")
            self.assertEqual(
                set(applied),
                {
                    "HERMES_ORACLE_TABLE",
                    "HERMES_ORACLE_EMBED_TEXT_CHARS",
                    "HERMES_ORACLE_SYNC_SKILLS_TOOL",
                },
            )
            self.assertEqual(common.SETTINGS_OVERRIDDEN, ["HERMES_ORACLE_RANKING"])
            self.assertEqual(common.SETTINGS_STATE, "read")
            # a second load finds its own values there and still calls them the page's
            self.assertEqual(set(common.load_settings()), set(applied))
            self.assertEqual(common.SETTINGS_OVERRIDDEN, ["HERMES_ORACLE_RANKING"])

    def test_the_env_file_wins_over_the_page(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "x.env"
            env_file.write_text("HERMES_ORACLE_TABLE=FROM_FILE\n", encoding="utf-8")
            with (
                _Config({"table": "FROM_PAGE", "onnx_model": "M2"}),
                _no_env(*ALL_NAMES),
            ):
                common.load_env(env_file)
                self.assertEqual(os.environ["HERMES_ORACLE_TABLE"], "FROM_FILE")
                self.assertEqual(os.environ["HERMES_ORACLE_ONNX_MODEL"], "M2")

    def test_no_config_file_is_no_page(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            _no_env(*ALL_NAMES),
            patch.dict(sys.modules, {"hermes_cli": None, "hermes_cli.config": None}),
            patch.object(common, "hermes_home", return_value=Path(tmp)),
        ):
            self.assertEqual(common.load_settings(), [])
            self.assertEqual(common.SETTINGS_STATE, "none")

    def test_a_config_file_and_no_hermes_is_said(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            _no_env(*ALL_NAMES),
            patch.dict(sys.modules, {"hermes_cli": None, "hermes_cli.config": None}),
            patch.object(common, "hermes_home", return_value=Path(tmp)),
            patch.object(common, "_SETTINGS_NOTE_SAID", False),
        ):
            (Path(tmp) / "config.yaml").write_text("plugins: {}\n", encoding="utf-8")
            self.assertEqual(common.load_settings(), [])
            self.assertEqual(common.SETTINGS_STATE, "unreadable")
            # every script loads its settings through load_env: said there,
            # as a warning, and once in a process
            with self.assertLogs(common.__name__, level="WARNING") as logs:
                common.load_env(None)
            self.assertEqual(len(logs.output), 1)
            self.assertIn("options page", logs.output[0])
            with self.assertNoLogs(common.__name__, level="WARNING"):
                common.load_env(None)

    def test_a_page_that_was_read_or_is_not_there_is_not_warned_about(self):
        with (
            _Config({"table": "T2"}),
            _no_env(*ALL_NAMES),
            patch.object(common, "_SETTINGS_NOTE_SAID", False),
            self.assertNoLogs(common.__name__, level="WARNING"),
        ):
            common.load_env(None)
        with (
            tempfile.TemporaryDirectory() as tmp,
            _no_env(*ALL_NAMES),
            patch.dict(sys.modules, {"hermes_cli": None, "hermes_cli.config": None}),
            patch.object(common, "hermes_home", return_value=Path(tmp)),
            patch.object(common, "_SETTINGS_NOTE_SAID", False),
            self.assertNoLogs(common.__name__, level="WARNING"),
        ):
            common.load_env(None)


class TestDoctorSaysWhatThePageContributes(unittest.TestCase):
    def setUp(self):
        self._state = (
            common.SETTINGS_STATE,
            common.SETTINGS_APPLIED,
            common.SETTINGS_OVERRIDDEN,
        )

    def tearDown(self):
        common.SETTINGS_STATE, common.SETTINGS_APPLIED, common.SETTINGS_OVERRIDDEN = (
            self._state
        )

    def _report(self):
        import contextlib
        import io

        found = doctor._Findings()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            doctor._report_options_page(found)
        return out.getvalue(), found

    def test_names_and_never_values(self):
        saved = {"table": "SECRET_TABLE_NAME", "ranking": "weighted"}
        with (
            _Config(saved),
            _no_env(*ALL_NAMES),
            patch.dict(os.environ, {"HERMES_ORACLE_RANKING": "rrf"}),
        ):
            doctor.common.load_settings()
            text, found = self._report()
        self.assertIn("in force from the page: HERMES_ORACLE_TABLE", text)
        self.assertIn("overridden by the environment", text)
        self.assertIn("HERMES_ORACLE_RANKING", text)
        self.assertNotIn("SECRET_TABLE_NAME", text)
        self.assertNotIn("weighted", text)
        self.assertEqual(found.not_checked, [])

    def test_nothing_saved(self):
        with _Config({}), _no_env(*ALL_NAMES):
            doctor.common.load_settings()
            text, found = self._report()
        self.assertIn("no setting is saved", text)
        self.assertEqual(found.not_checked, [])

    def test_a_page_that_could_not_be_read_is_a_check_not_made(self):
        doctor.common.SETTINGS_STATE = "unreadable"
        text, found = self._report()
        self.assertIn("NOT READ", text)
        self.assertEqual(found.not_checked, ["the options page"])


class TestReadmeDescribesThePage(unittest.TestCase):
    def _section(self):
        start = README.index("### Options page")
        end = re.search(r"(?m)^#{2,3} ", README[start + 5 :])
        return README[start : start + 5 + end.start()] if end else README[start:]

    def test_every_field_is_in_the_table_with_its_variable(self):
        section = self._section()
        rows = dict(
            re.findall(
                r"(?m)^\| `([a-z][a-z0-9_]*)` \| `([A-Z][A-Z0-9_]+)` \|", section
            )
        )
        self.assertEqual(rows, {key: spec["env"] for key, spec in SCHEMA.items()})

    def test_it_says_where_the_values_live_and_who_wins(self):
        section = self._section()
        for words in (
            "plugins.entries.oracle.settings",
            "hermes plugins config oracle",
            "Settings",
            ".env",
            "environment variable wins",
            "scripts/doctor.py",
            "terminal.env_passthrough",
        ):
            with self.subTest(words=words):
                self.assertIn(words, section)

    def test_the_variables_that_stay_in_the_environment_are_named(self):
        section = self._section()
        for name in ("HERMES_HOST_ID", "TNS_ADMIN"):
            self.assertIn(name, section)


if __name__ == "__main__":
    unittest.main()
