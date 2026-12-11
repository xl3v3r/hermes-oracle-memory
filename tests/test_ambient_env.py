"""#51: the suite does not inherit the calling shell's settings. No DB.

A configured Hermes host exports its deployment's settings (HERMES_*) and
often cloud CLI credentials (OCI_*). tests/conftest.py drops them before the
plugin is imported and again around every test, so the suite runs as it does
on a clean CI runner. Planted values here are fakes.
"""

import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest as conftest  # noqa: E402
import __init__ as oracle_plugin  # noqa: E402

CHECKOUT = Path(__file__).resolve().parent.parent
LIVE = os.environ.get("HERMES_ORACLE_LIVE_TESTS") == "1"

PLANTED = {
    "HERMES_HOST_ID": "planted-host",
    "HERMES_ORACLE_OPTIONAL_RULES": "oracle_only",
    "HERMES_ORACLE_SCOPE_MODE": "required",
    "HERMES_SESSION_ID": "planted-session",
    "OCI_CLI_PASSPHRASE": "planted",
    "OCI_KEY_PASSPHRASE": "planted",
    "OCI_DB_DSN": "planted.invalid:1/none",
    "TNS_ADMIN": "/planted/tns",
    "HOSTNAME": "planted-hostname",
}
KEPT = {"HOM51_UNRELATED": "1", "HERMES_ORACLE_DRIFT_DIR": ""}


def _child(code, **extra_env):
    env = {k: v for k, v in os.environ.items() if k != "HERMES_ORACLE_LIVE_TESTS"}
    env.update(PLANTED)
    env.update(KEPT)
    env.update(extra_env)
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(CHECKOUT),
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip().splitlines()


_NAMES = sorted([*PLANTED, *KEPT, "HERMES_ORACLE_LIVE_TESTS"])
_LEFT = f"print(','.join(k for k in {_NAMES!r} if k in os.environ))\n"


class TestConftestImport(unittest.TestCase):
    """The first pass, at import: the plugin reads settings when it is loaded."""

    def test_planted_settings_are_dropped_and_the_run_switches_kept(self):
        out = _child(
            "import os, tests.conftest\n" + _LEFT, HERMES_ORACLE_LIVE_TESTS="0"
        )
        self.assertEqual(
            out, ["HERMES_ORACLE_DRIFT_DIR,HERMES_ORACLE_LIVE_TESTS,HOM51_UNRELATED"]
        )

    def test_plugin_loads_with_its_defaults(self):
        out = _child(
            "import tests.conftest\n"
            "import __init__ as p\n"
            "print(sorted(p._OPTIONAL_RULES_ON))\n"
            "print(p._bare_host_id() in ('planted-host', 'planted-hostname'))\n"
        )
        self.assertEqual(out, ["[]", "False"])

    def test_live_run_keeps_its_environment(self):
        out = _child(
            "import os, tests.conftest\n" + _LEFT, HERMES_ORACLE_LIVE_TESTS="1"
        )
        self.assertEqual(out, [",".join(_NAMES)])


class TestAmbientNames(unittest.TestCase):
    def test_which_names_are_ambient(self):
        for name in (
            *PLANTED,
            "HERMES_HOME",
            "HERMES_ANYTHING",
            "OCI_ANYTHING",
            "OCI_WALLET_PASSWORD",
        ):
            self.assertTrue(conftest.is_ambient_setting(name), name)
        for name in (
            "HERMES_ORACLE_LIVE_TESTS",
            "HERMES_ORACLE_DRIFT_DIR",
            "HOME",
            "PATH",
            "TMPDIR",
            "MY_HERMES_HOME",
            "ORACLE_HOME",
            "hermes_home",
        ):
            self.assertFalse(conftest.is_ambient_setting(name), name)

    @unittest.skipIf(LIVE, "live run: the environment is kept")
    def test_strip_returns_what_it_removed(self):
        with patch.dict(os.environ, dict(PLANTED, HOM51_UNRELATED="1")):
            self.assertEqual(conftest.strip_ambient_env(), PLANTED)
            self.assertEqual([k for k in PLANTED if k in os.environ], [])
            self.assertEqual(os.environ["HOM51_UNRELATED"], "1")
            self.assertEqual(conftest.strip_ambient_env(), {})


@unittest.skipIf(LIVE, "live run: the environment is kept")
class TestEveryTestStartsClean(unittest.TestCase):
    """The second pass, the autouse fixture. setUpClass runs before it, so
    what is planted there stands for a setting left in os.environ by anything
    that ran earlier."""

    @classmethod
    def setUpClass(cls):
        os.environ.update(PLANTED)

    @classmethod
    def tearDownClass(cls):
        for name in PLANTED:
            os.environ.pop(name, None)

    def test_planted_settings_are_gone_inside_a_test(self):
        self.assertEqual([k for k in PLANTED if k in os.environ], [])
        self.assertNotIn(
            oracle_plugin._bare_host_id(), ("planted-host", "planted-hostname")
        )

    def test_a_test_still_sets_what_it_needs(self):
        with patch.dict(os.environ, {"HERMES_HOST_ID": "Box-9"}):
            self.assertEqual(oracle_plugin._bare_host_id(), "Box-9")
        self.assertNotIn("HERMES_HOST_ID", os.environ)


@unittest.skipIf(LIVE, "live run: the environment is kept")
class TestLeftoversAreDropped(unittest.TestCase):
    """Both tests leave a setting behind. Whichever runs second would see it."""

    def _leave_one_behind(self):
        self.assertNotIn("HERMES_HOM51_LEFTOVER", os.environ)
        self.assertNotIn("OCI_HOM51_LEFTOVER", os.environ)
        os.environ["HERMES_HOM51_LEFTOVER"] = "1"
        os.environ["OCI_HOM51_LEFTOVER"] = "1"

    def test_one(self):
        self._leave_one_behind()

    def test_two(self):
        self._leave_one_behind()


if __name__ == "__main__":
    unittest.main()
