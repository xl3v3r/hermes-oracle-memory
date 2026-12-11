"""#136: the contract of the secret-absence helper in tests/conftest.py.

A test gives a fixture a value no report may repeat and then asserts that
value absent through ``assert_no_secrets``. Two ways of calling it assert
nothing at all, so the helper refuses both instead of passing quietly: a
*text* that is not a str (``in`` over a container compares whole elements,
and would miss a secret sitting inside one) and an empty secret (which is
in every text). Fully local; no DB.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
from tests.conftest import assert_no_secrets  # noqa: E402

REPORT = "the vault code is v4471q and the courier is Marlow"


class TestAssertNoSecretsContract(unittest.TestCase):
    def test_a_text_that_is_not_a_str_is_refused(self):
        # Each of these holds the secret, and `in` over it finds nothing.
        for text in ([REPORT], (REPORT,), {"content": REPORT}, 1796944712.82, None):
            with self.subTest(text=type(text).__name__):
                with self.assertRaises(TypeError) as caught:
                    assert_no_secrets(self, text, ("v4471q",))
                message = str(caught.exception)
                self.assertIn("as a str", message)
                self.assertIn(type(text).__name__, message)

    def test_an_empty_secret_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            assert_no_secrets(self, REPORT, ("Ashford", ""))
        self.assertIn("empty secret", str(caught.exception))

    def test_the_refusals_leave_a_real_call_alone(self):
        # A str text and secrets that carry a value: absent passes, and the
        # digits of the secret inside a longer token are not the value.
        assert_no_secrets(self, REPORT, ("Ashford", "4471", "1522"))
        with self.assertRaises(self.failureException):
            assert_no_secrets(self, REPORT, ("Ashford", "v4471q"))


if __name__ == "__main__":
    unittest.main()
