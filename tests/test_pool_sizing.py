"""#48: pool sizing is configurable per deployment through
HERMES_ORACLE_POOL_MIN / HERMES_ORACLE_POOL_MAX / HERMES_ORACLE_POOL_INCREMENT.
Defaults preserve the previous hardcoded behaviour (min=2, max=6, increment=1);
invalid values fall back to the default and out-of-range values clamp, both at
WARNING -- the same policy as the rest of the HERMES_ORACLE_POOL_* family.
Mock-based like the other pool tests; no database needed."""

import os
import sys
import unittest
from unittest.mock import patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
import __init__ as oracle_plugin


class TestPoolSizing(unittest.TestCase):
    SECRETS = {
        "OCI_DB_USER": "ADMIN",
        "OCI_DB_PASSWORD": "***",
        "OCI_DB_DSN": "adb_dsn_high",
    }
    SIZING_VARS = (
        "HERMES_ORACLE_POOL_MIN",
        "HERMES_ORACLE_POOL_MAX",
        "HERMES_ORACLE_POOL_INCREMENT",
    )

    def _init_with_env(self, env):
        """Initialize one provider with *env* merged over a host-clean
        environment; return (SessionPool kwargs, pool fingerprint)."""
        clean = {k: v for k, v in os.environ.items() if k not in self.SIZING_VARS}
        clean.update(env)
        with (
            patch.dict(os.environ, clean, clear=True),
            patch.object(
                oracle_plugin,
                "get_secret",
                side_effect=lambda k, *a: self.SECRETS.get(k),
            ),
            patch("oracledb.SessionPool") as pool,
            patch.object(oracle_plugin.OracleMemoryProvider, "_ensure_schema"),
        ):
            provider = oracle_plugin.OracleMemoryProvider()
            provider.initialize("pool-sizing")
            return pool.call_args[1], provider._pool_fingerprint

    # --- defaults -------------------------------------------------------------

    def test_defaults_unchanged(self):
        """No configuration: exactly the sizes that were hardcoded before."""
        kw, fp = self._init_with_env({})
        self.assertEqual(kw["min"], 2)
        self.assertEqual(kw["max"], 6)
        self.assertEqual(kw["increment"], 1)
        self.assertIn(":mn=2:mx=6:in=1", fp)

    def test_pool_sizes_helper_defaults(self):
        clean = {k: v for k, v in os.environ.items() if k not in self.SIZING_VARS}
        with patch.dict(os.environ, clean, clear=True):
            self.assertEqual(oracle_plugin._pool_sizes(), (2, 6, 1))

    # --- configured sizes honoured --------------------------------------------

    def test_configured_sizes_honored(self):
        kw, fp = self._init_with_env(
            {
                "HERMES_ORACLE_POOL_MIN": "1",
                "HERMES_ORACLE_POOL_MAX": "4",
                "HERMES_ORACLE_POOL_INCREMENT": "2",
            }
        )
        self.assertEqual((kw["min"], kw["max"], kw["increment"]), (1, 4, 2))
        self.assertIn(":mn=1:mx=4:in=2", fp)

    def test_min_zero_allows_a_fully_lazy_floor(self):
        """The point of #48: the min=2 floor could not be lowered before."""
        kw, _ = self._init_with_env({"HERMES_ORACLE_POOL_MIN": "0"})
        self.assertEqual(kw["min"], 0)
        self.assertEqual((kw["max"], kw["increment"]), (6, 1))

    def test_sizing_env_change_rebuilds_the_pool(self):
        """Sizing participates in the fingerprint like the timeout knobs: a
        long-lived process re-creates its pool when these env vars change."""
        clean = {k: v for k, v in os.environ.items() if k not in self.SIZING_VARS}
        with (
            patch.dict(os.environ, clean, clear=True),
            patch.object(
                oracle_plugin,
                "get_secret",
                side_effect=lambda k, *a: self.SECRETS.get(k),
            ),
            patch("oracledb.SessionPool") as pool,
            patch.object(oracle_plugin.OracleMemoryProvider, "_ensure_schema"),
        ):
            provider = oracle_plugin.OracleMemoryProvider()
            provider.initialize("rebuild-1")
            self.assertEqual(pool.call_count, 1)
            with patch.dict(
                os.environ,
                {"HERMES_ORACLE_POOL_MIN": "0", "HERMES_ORACLE_POOL_MAX": "3"},
            ):
                provider.initialize("rebuild-2")
            self.assertEqual(pool.call_count, 2)
            self.assertEqual(pool.call_args[1]["min"], 0)
            self.assertEqual(pool.call_args[1]["max"], 3)

    # --- validation: fallback + clamp, never a hard failure --------------------

    def test_invalid_values_fall_back_to_defaults(self):
        kw, _ = self._init_with_env(
            {
                "HERMES_ORACLE_POOL_MIN": "soon",  # not a number
                "HERMES_ORACLE_POOL_MAX": "-3",  # negative
                "HERMES_ORACLE_POOL_INCREMENT": "0",  # zero growth step
            }
        )
        self.assertEqual((kw["min"], kw["max"], kw["increment"]), (2, 6, 1))

    def test_out_of_range_values_clamp_to_the_ceiling(self):
        kw, _ = self._init_with_env(
            {
                "HERMES_ORACLE_POOL_MIN": "999",
                "HERMES_ORACLE_POOL_MAX": "999",
                "HERMES_ORACLE_POOL_INCREMENT": "999",
            }
        )
        self.assertEqual((kw["min"], kw["max"], kw["increment"]), (64, 64, 64))

    def test_min_above_max_clamps_down_to_max_with_a_warning(self):
        """The driver refuses min > max (DPY-2064); max is the operator's
        stated ceiling on sessions this process may hold, so it wins."""
        with self.assertLogs(oracle_plugin.logger, level="WARNING") as caught:
            kw, _ = self._init_with_env(
                {"HERMES_ORACLE_POOL_MIN": "8", "HERMES_ORACLE_POOL_MAX": "4"}
            )
        self.assertEqual((kw["min"], kw["max"]), (4, 4))
        self.assertTrue(any("clamping min to max" in line for line in caught.output))

    def test_increment_capped_at_max(self):
        kw, _ = self._init_with_env(
            {"HERMES_ORACLE_POOL_MAX": "3", "HERMES_ORACLE_POOL_INCREMENT": "10"}
        )
        self.assertEqual((kw["max"], kw["increment"]), (3, 3))


if __name__ == "__main__":
    unittest.main()
