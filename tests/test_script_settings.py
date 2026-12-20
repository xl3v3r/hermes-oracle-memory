"""The scripts read a setting where the provider reads it, and when it is
set: --env-file and the options page are loaded before a default is taken, the
embedding window is read at use, and the audit recomputes over the provider's
window. Fully mocked; no database, no Hermes."""

import argparse
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)
scripts_dir = os.path.join(root_dir, "scripts")
if scripts_dir not in sys.path:
    sys.path.insert(0, scripts_dir)

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402
import audit_embeddings  # noqa: E402
import reembed_embeddings  # noqa: E402
from tests.test_options_page import ALL_NAMES, _Config, _no_env  # noqa: E402
from scripts.sync_skills import parse_skill_file, sync_skills_library  # noqa: E402

common = reembed_embeddings.common


class TestTheEmbeddingWindow(unittest.TestCase):
    def test_the_embedding_window_is_read_at_use(self):
        with _no_env("HERMES_ORACLE_EMBED_TEXT_CHARS"):
            self.assertEqual(common.embed_window_chars(), 1200)
            self.assertIn(",1200,1)", reembed_embeddings.content_expr("m"))
            with patch.dict(os.environ, {"HERMES_ORACLE_EMBED_TEXT_CHARS": "3000"}):
                self.assertEqual(common.embed_window_chars(), 3000)
                self.assertIn(",3000,1)", reembed_embeddings.content_expr("m"))
            for raw, want in (("50", 100), ("99999", 8000), ("x", 1200), ("", 1200)):
                with patch.dict(os.environ, {"HERMES_ORACLE_EMBED_TEXT_CHARS": raw}):
                    self.assertEqual(common.embed_window_chars(), want)

    def test_the_window_of_the_scripts_is_the_providers(self):
        # every kind of value an operator can leave there: in range, out of
        # range, not a whole number, zero, negative, not a number, not finite
        for raw in (
            "3000",
            "1200",
            "100",
            "8000",
            "50",
            "99999",
            "3000.7",
            "1e3",
            " 3000 ",
            "0",
            "-5",
            "-0.5",
            "x",
            "nan",
            "inf",
            "-inf",
            "3,000",
        ):
            with (
                self.subTest(raw=raw),
                patch.dict(os.environ, {"HERMES_ORACLE_EMBED_TEXT_CHARS": raw}),
                patch.object(oracle_plugin, "get_secret", return_value=None),
            ):
                # the expression the provider sets its window with
                provider = int(
                    oracle_plugin._env_number(
                        "HERMES_ORACLE_EMBED_TEXT_CHARS", 1200, lo=100, hi=8000
                    )
                )
                self.assertEqual(common.embed_window_chars(), provider)

    def test_a_window_of_zero_or_less_is_no_window(self):
        # The provider takes such a value as not set and embeds over its
        # default. A script that clamped it to the smallest window instead
        # would audit and re-embed over 100 characters of each row.
        for raw in ("0", "-5", "-0.5"):
            with patch.dict(os.environ, {"HERMES_ORACLE_EMBED_TEXT_CHARS": raw}):
                self.assertEqual(common.embed_window_chars(), 1200, raw)
                self.assertIn(",1200,1)", reembed_embeddings.content_expr("m"))


def _reembed_args(**over):
    base = dict(
        table=None, onnx_model=None, embed_chars=None, env_file=None, mode="reembed"
    )
    base.update(over)
    return argparse.Namespace(**base)


class TestReembedKnowsItsWindow(unittest.TestCase):
    def setUp(self):
        self._state = (
            common.SETTINGS_STATE,
            common.SETTINGS_APPLIED,
            common.SETTINGS_OVERRIDDEN,
        )
        self._override = reembed_embeddings._EMBED_CHARS_OVERRIDE

    def tearDown(self):
        common.SETTINGS_STATE, common.SETTINGS_APPLIED, common.SETTINGS_OVERRIDDEN = (
            self._state
        )
        reembed_embeddings._EMBED_CHARS_OVERRIDE = self._override

    def test_settings_left_open_come_from_the_env_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "x.env"
            env_file.write_text(
                "HERMES_ORACLE_TABLE=T9\nHERMES_ORACLE_ONNX_MODEL=M9\nHERMES_ORACLE_EMBED_TEXT_CHARS=2500\n",
                encoding="utf-8",
            )
            with _Config({}), _no_env(*ALL_NAMES):
                args = _reembed_args(env_file=str(env_file))
                self.assertEqual(reembed_embeddings._resolve_settings(args), "")
                self.assertEqual((args.table, args.onnx_model), ("T9", "M9"))
                self.assertIn(",2500,1)", reembed_embeddings.content_expr("m"))

    def test_the_command_line_wins(self):
        with _Config({"table": "PAGE", "embed_text_chars": 3000}), _no_env(*ALL_NAMES):
            args = _reembed_args(table="CLI", embed_chars=2000)
            self.assertEqual(reembed_embeddings._resolve_settings(args), "")
            self.assertEqual(args.table, "CLI")
            self.assertIn(",2000,1)", reembed_embeddings.content_expr("m"))

    def test_the_page_gives_the_window(self):
        with _Config({"embed_text_chars": 3000}), _no_env(*ALL_NAMES):
            self.assertEqual(reembed_embeddings._resolve_settings(_reembed_args()), "")
            self.assertIn(",3000,1)", reembed_embeddings.content_expr("m"))

    def _unreadable(self, tmp):
        (Path(tmp) / "config.yaml").write_text("plugins: {}\n", encoding="utf-8")
        return (
            _no_env(*ALL_NAMES),
            patch.dict(sys.modules, {"hermes_cli": None, "hermes_cli.config": None}),
            patch.object(common, "hermes_home", return_value=Path(tmp)),
        )

    def test_a_run_that_writes_vectors_does_not_start_on_an_unknown_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b, c = self._unreadable(tmp)
            with (
                a,
                b,
                c,
                self.assertLogs(reembed_embeddings.logger, level="WARNING") as logs,
            ):
                for mode in ("reembed", "stale", "nulls"):
                    self.assertEqual(
                        reembed_embeddings.run(_reembed_args(mode=mode)), 2
                    )
            self.assertIn("--embed-chars", "\n".join(logs.output))

    def test_a_stated_window_starts_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            a, b, c = self._unreadable(tmp)
            with a, b, c:
                self.assertEqual(
                    reembed_embeddings._resolve_settings(
                        _reembed_args(embed_chars=1200)
                    ),
                    "",
                )
                with patch.dict(os.environ, {"HERMES_ORACLE_EMBED_TEXT_CHARS": "1200"}):
                    self.assertEqual(
                        reembed_embeddings._resolve_settings(_reembed_args()), ""
                    )


class _AuditCursor:
    """A table of ten embedded rows, one of them drawn for the recompute."""

    def __init__(self):
        self.statements: list[str] = []
        self._last = ""

    def execute(self, sql, *args, **kwargs):
        self._last = sql
        self.statements.append(sql)

    def fetchall(self):
        if "GROUP BY" in self._last:
            found = re.search(r"VECTOR_EMBEDDING\((\w+) ", " ".join(self.statements))
            return [(found.group(1) if found else self.model, 10)]
        return [("m1",)] if "DBMS_RANDOM" in self._last else []

    def fetchone(self):
        if "LENGTH(m.content) > :win" in self._last:
            return (0, 0)  # the long rows, and those in several windows (#11)
        return (0.0,) if "VECTOR_DISTANCE" in self._last else (0,)


class TestAuditRecomputesOverTheProvidersWindow(unittest.TestCase):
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

    def _run(self, **over):
        cur = _AuditCursor()
        # the model every row is stamped with: the one the settings name
        cur.model = (
            oracle_plugin._config_setting("HERMES_ORACLE_ONNX_MODEL")
            or "BGE_BASE_EN_V1_5"
        )
        conn = MagicMock()
        conn.cursor.return_value = cur
        base = dict(
            table=None, expected_model=None, sample=5, tolerance=0.01, env_file=None
        )
        base.update(over)
        with patch("audit_embeddings.connect", return_value=conn):
            audit_embeddings.run(argparse.Namespace(**base))
        return next(s for s in cur.statements if "VECTOR_EMBEDDING" in s)

    def test_the_window_in_force_is_the_one_recomputed(self):
        with _Config({}), _no_env(*ALL_NAMES):
            self.assertIn("SUBSTR(m.content, 1200, 1)", self._run())
            with patch.dict(os.environ, {"HERMES_ORACLE_EMBED_TEXT_CHARS": "3000"}):
                self.assertIn("SUBSTR(m.content, 3000, 1)", self._run())
        with (
            _Config({"embed_text_chars": 2400, "table": "T7", "onnx_model": "M7"}),
            _no_env(*ALL_NAMES),
        ):
            sql = self._run()
            self.assertIn("SUBSTR(m.content, 2400, 1)", sql)
            self.assertIn("VECTOR_EMBEDDING(M7 ", sql)
            self.assertIn("FROM T7 m", sql)


class TestSkillSyncRunsOnTheProvidersIngestTimeout(unittest.TestCase):
    """Inside Hermes the tool hands the provider to the sync. The provider
    read the ingest timeout from the profile's settings; the process
    environment the script reads need not hold it."""

    def _first_timeout_set(self, provider):
        conn, cur = MagicMock(), MagicMock()
        timeout = PropertyMock()
        type(conn).call_timeout = timeout
        provider._pool.acquire.return_value.__enter__.return_value = conn
        conn.cursor.return_value.__enter__.return_value = cur
        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "demo"
            skill_dir.mkdir()
            (skill_dir / "SKILL.md").write_text(
                "---\nname: demo\ndescription: Demo.\n---\n", encoding="utf-8"
            )
            skill = parse_skill_file(skill_dir / "SKILL.md")
            cur.fetchall.return_value = [
                (
                    "skill:demo",
                    json.dumps({"hash": skill.content_hash, "skill_name": "demo"}),
                )
            ]
            sync_skills_library(provider=provider, mode="meta", dirs=[tmp])
        values = [call.args[0] for call in timeout.call_args_list if call.args]
        self.assertTrue(values, "the sync never set a call timeout")
        return values[0]

    def _provider(self, **attrs):
        provider = MagicMock()
        provider._table = "HERMES_AGENT_MEMORY"
        for name, value in attrs.items():
            setattr(provider, name, value)
        return provider

    def test_the_providers_timeout_is_used(self):
        with patch.dict(os.environ, {"HERMES_ORACLE_INGEST_TIMEOUT": "60"}):
            self.assertEqual(
                self._first_timeout_set(self._provider(_ingest_ms=900000)), 900000
            )

    def test_a_provider_without_one_leaves_the_environment_to_decide(self):
        for attrs in (
            {},
            {"_ingest_ms": 0},
            {"_ingest_ms": True},
            {"_ingest_ms": None},
        ):
            with (
                self.subTest(attrs=attrs),
                patch.dict(os.environ, {"HERMES_ORACLE_INGEST_TIMEOUT": "60"}),
            ):
                self.assertEqual(
                    self._first_timeout_set(self._provider(**attrs)), 60000
                )


if __name__ == "__main__":
    unittest.main()
