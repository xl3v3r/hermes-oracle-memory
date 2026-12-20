"""#64: a session is told, in tool results, that rows were lost.

While a write-loss count of a provider is above zero, every oracle_* reply
that provider answers carries one extra key, "write_loss": the counts by kind
and what they mean. It is added in one place (handle_tool_call, which the
registry copy of the tools routes through as well), to success and error
replies alike. At zero the reply is the handler's own string, untouched. The
note is counts and fixed words: no row content, no id, no error text. Nothing
is added to the prompt, a tool schema or a tool description. Fully mocked; no
database."""

import json
import os
import re
import sys
import unittest
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
from tests.conftest import assert_no_secrets
import __init__ as oracle_plugin

KEY = "write_loss"
USER = "please remember that the deploy window is Tuesday"
# The whole note: fixed words and three counts, nothing else.
NOTE_RE = re.compile(
    r"Rows this session's memory provider writes in the background could not be stored\. "
    r"Counters since it started \(not this call\): "
    r"write_drops background=(\d+) lifecycle=(\d+); write_failures=(\d+)\. "
    r"Kept in a local store to be written again: (\d+)\."  # #63
)
TOOLS = sorted(oracle_plugin.OracleMemoryProvider._TOOL_HANDLERS)
# What a failing write could leak: row content, ids, a connect string, a user.
SECRET_CONTENT = "the vault code is 4471 and the courier is Marlow"
SECRET_ID = "md_feedfacecafe0001"
SECRET_SESSION = "sess-private-9f3c"
SECRET_ERROR = (
    "DPY-6005: cannot connect to database (CONNECTION_ID=Zq81xx). "
    "dsn=dbhost.example.invalid:1522/private_service_low user=APP_OWNER"
)
SECRETS = (
    SECRET_CONTENT,
    "vault",
    "Marlow",
    SECRET_ID,
    "feedface",
    SECRET_SESSION,
    "DPY-6005",
    "CONNECTION_ID",
    "dbhost",
    "example.invalid",
    "private_service_low",
    "APP_OWNER",
)


def _counts(note):
    """The three loss counts of a note; fails when the note is anything else."""
    found = NOTE_RE.fullmatch(note)
    if found is None:
        raise AssertionError(f"not the write-loss note: {note!r}")
    return found.groups()[:3]


def _tuning(*capture):
    # sync_skills_tool: the operator's tool is offered, so all eight answer.
    return dict(
        oracle_plugin._read_tuning(use_module_values=True),
        capture=frozenset(capture),
        sync_skills_tool=True,
    )


def _pooled(session_id="sess-1"):
    """A provider with a mocked pool, as a successful initialize() leaves one."""
    p = oracle_plugin.OracleMemoryProvider()
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = 1
    cur.fetchall.return_value = []
    cur.fetchone.return_value = None
    cur.description = []
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    p._initialized = True
    p._session_id = session_id
    p._tuning = _tuning("turn", "session")
    return p


def _failed_start():
    """A provider whose start-up failed: no pool, never initialized."""
    p = oracle_plugin.OracleMemoryProvider()
    p._session_id = "sess-1"
    p._init_error = "logon denied"
    p._tuning = _tuning("turn", "session")
    return p


def _lose(p, background=0, lifecycle=0, failures=0):
    for _ in range(background):
        p._record_drop("background")
    for _ in range(lifecycle):
        p._record_drop("lifecycle")
    with p._counter_lock:
        p._write_failures += failures
    return p


def _json_tool_error(msg, *args, **kwargs):
    """The shape of Hermes' own tool_error (the test stub answers with text)."""
    return json.dumps({"error": str(msg)}, ensure_ascii=False)


def _canned(name):
    return json.dumps(
        {
            "result": f"canned reply of {name}",
            "count": 2,
            "results": [{"memory_id": "m1"}],
        }
    )


class TestAbsentAtZero(unittest.TestCase):
    """A healthy session's replies are the handlers' own strings."""

    def test_every_tool_reply_is_the_handler_s_own_string(self):
        p = _pooled()
        for name in TOOLS:
            canned = _canned(name)
            with patch.object(p, p._TOOL_HANDLERS[name], return_value=canned):
                out = p.handle_tool_call(name, {"query": "x"})
            self.assertEqual(out, canned, name)
            self.assertNotIn(KEY, out, name)

    def test_real_handlers_answer_as_they_do_without_the_wrapper(self):
        p = _pooled()
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        for name, args in (
            ("oracle_search", {"query": "relay"}),
            ("oracle_get", {"memory_id": "fact_1"}),
            ("oracle_delete", {"memory_id": "fact_1"}),
            ("oracle_chunk", {"content": "a b c", "max_words": 0}),
            ("oracle_update", {}),
        ):
            with patch.object(
                oracle_plugin, "tool_error", side_effect=_json_tool_error
            ):
                direct = getattr(p, p._TOOL_HANDLERS[name])(dict(args))
                out = p.handle_tool_call(name, dict(args))
            self.assertEqual(out, direct, name)
            self.assertNotIn(KEY, out, name)

    def test_error_replies_are_unchanged(self):
        dead = _failed_start()
        self.assertEqual(
            dead.handle_tool_call("oracle_search", {"query": "x"}),
            json.dumps({"error": "Oracle memory not initialized: logon denied"}),
        )
        p = _pooled()
        with (
            patch.object(oracle_plugin, "tool_error", side_effect=_json_tool_error),
            patch.object(
                p, "_tool_get", side_effect=RuntimeError("ORA-03113: end-of-file")
            ),
            self.assertLogs(oracle_plugin.logger, level="ERROR"),
        ):
            self.assertEqual(
                p.handle_tool_call("oracle_nope", {}),
                '{"error": "Unknown tool: oracle_nope"}',
            )
            self.assertEqual(
                p.handle_tool_call("oracle_get", {}),
                '{"error": "ORA-03113: end-of-file"}',
            )

    def test_a_healthy_provider_next_to_a_lossy_one_stays_silent(self):
        # The counts are a provider's own: another provider's loss is not this one's.
        _lose(_pooled("sess-2"), background=3)
        p = _pooled()
        with patch.object(p, "_tool_get", return_value=_canned("oracle_get")):
            self.assertEqual(
                p.handle_tool_call("oracle_get", {}), _canned("oracle_get")
            )


class TestPresentWhileACountIsAboveZero(unittest.TestCase):
    def tearDown(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()
        oracle_plugin._reset_registration_state()

    def _reply(self, p, name="oracle_get", canned=None):
        canned = _canned(name) if canned is None else canned
        with patch.object(p, p._TOOL_HANDLERS[name], return_value=canned):
            return p.handle_tool_call(name, {}), canned

    def test_every_tool_reply_carries_the_note_and_keeps_its_own_keys(self):
        p = _lose(_pooled(), background=2, lifecycle=1, failures=1)
        for name in TOOLS:
            out, canned = self._reply(p, name)
            got = json.loads(out)
            self.assertEqual(
                got.pop(KEY),
                "Rows this session's memory provider writes in the background could not be stored. "
                "Counters since it started (not this call): "
                "write_drops background=2 lifecycle=1; write_failures=1. "
                "Kept in a local store to be written again: 0.",
                name,
            )
            self.assertEqual(got, json.loads(canned), name)  # same keys, same values
            self.assertTrue(
                out.startswith(canned[:-1]), name
            )  # same bytes, the key appended
            self.assertEqual(list(json.loads(out))[-1], KEY, name)

    def test_after_a_dropped_turn_an_error_reply_carries_it(self):
        # Start-up failed: every turn is dropped, and every tool call answers
        # with the "not initialized" error. That reply is where the session
        # learns that its turns are not being stored.
        p = _failed_start()
        with self.assertLogs(oracle_plugin.logger, level="WARNING"):
            p.sync_turn(USER, "noted", session_id="s1")
        got = json.loads(
            p.handle_tool_call("oracle_search", {"query": "deploy window"})
        )
        self.assertEqual(got["error"], "Oracle memory not initialized: logon denied")
        self.assertEqual(_counts(got[KEY]), ("1", "0", "0"))
        self.assertEqual(sorted(got), ["error", KEY])

    def test_after_a_failed_write_a_success_reply_carries_it(self):
        p = _pooled()
        item = {
            "memory_id": "turn_1",
            "session_id": "s1",
            "role": "turn",
            "content": USER,
            "target": "memory",
            "metadata": {"kind": "turn"},
            "embed": False,
        }
        with (
            patch.object(p, "_insert", side_effect=RuntimeError("DPY-4005: timed out")),
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.01),
            self.assertLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p._write_item_with_retry(item)
        got = json.loads(p.handle_tool_call("oracle_search", {"query": "relay"}))
        self.assertEqual(got["result"], "No relevant memories found.")
        self.assertEqual(got["count"], 0)
        self.assertEqual(_counts(got[KEY]), ("0", "0", "1"))

    def test_tool_error_replies_carry_it(self):
        # A refusal, an unknown tool, a bad argument and a handler that raised.
        p = _lose(_pooled(), lifecycle=4)
        with (
            patch.object(oracle_plugin, "tool_error", side_effect=_json_tool_error),
            patch.object(
                p, "_tool_get", side_effect=RuntimeError("ORA-03113: end-of-file")
            ),
            patch.object(
                p, "_caller_refusal", side_effect=["", "", "refused: other caller"]
            ),
            self.assertLogs(oracle_plugin.logger, level="ERROR"),
        ):
            replies = [
                p.handle_tool_call("oracle_nope", {}),
                p.handle_tool_call("oracle_get", {}),
                p.handle_tool_call("oracle_update", {}),
                p.handle_tool_call("oracle_search", {"query": "x"}),
            ]
        errors = []
        for out in replies:
            got = json.loads(out)
            self.assertEqual(_counts(got[KEY]), ("0", "4", "0"))
            errors.append(got["error"])
        self.assertEqual(
            errors,
            [
                "Unknown tool: oracle_nope",
                "ORA-03113: end-of-file",
                "memory_id and content (or tags) required; append adds to the text instead",
                "refused: other caller",
            ],
        )

    def test_the_note_follows_the_provider_s_running_totals(self):
        p = _pooled()
        self.assertNotIn(KEY, self._reply(p)[0])
        p._record_drop("background")
        self.assertEqual(_counts(json.loads(self._reply(p)[0])[KEY]), ("1", "0", "0"))
        p._record_drop("background")
        _lose(p, failures=3)
        self.assertEqual(_counts(json.loads(self._reply(p)[0])[KEY]), ("2", "0", "3"))

    def test_the_note_is_short(self):
        p = _lose(_pooled(), background=98765, lifecycle=43210, failures=12345)
        note = json.loads(self._reply(p)[0])[KEY]
        self.assertEqual(_counts(note), ("98765", "43210", "12345"))
        self.assertLess(len(note), 250)

    def test_the_note_carries_nothing_but_counts_and_fixed_words(self):
        # Losses of every kind, each with content, ids and a connect string
        # in reach: a failed queued row, a dropped row, a failed mirror, a
        # dropped skill event.
        p = _pooled(SECRET_SESSION)
        item = {
            "memory_id": SECRET_ID,
            "session_id": SECRET_SESSION,
            "role": "fact",
            "content": SECRET_CONTENT,
            "target": "memory",
            "metadata": {"kind": "turn", "host": "dbhost"},
            "embed": False,
        }
        sync = MagicMock()
        sync.resolve_skill_roots.side_effect = RuntimeError(SECRET_ERROR)
        with (
            patch.object(p, "_insert", side_effect=RuntimeError(SECRET_ERROR)),
            patch.object(oracle_plugin, "_BG_INSERT_RETRY_BASE_SECS", 0.01),
            patch.object(oracle_plugin, "_sync_skills_module", return_value=sync),
            self.assertLogs(oracle_plugin.logger, level="WARNING"),
        ):
            p._write_item_with_retry(item)
            p.on_memory_write("add", "memory", SECRET_CONTENT)
            p._write_stop.set()
            if p._write_worker is not None:
                p._write_worker.join(10)
            p._queue_background_insert(**item)  # shut down, no live peer: dropped
            p._on_skill_lifecycle_impl("edited", "vault-skill")
        self.assertEqual(p.health()["write_drops"], {"background": 1, "lifecycle": 1})
        self.assertEqual(p.health()["write_failures"], 2)
        with patch.object(oracle_plugin, "tool_error", side_effect=_json_tool_error):
            ok, _ = self._reply(p, "oracle_search")
            err = p.handle_tool_call("oracle_nope", {})
        for out in (ok, err):
            note = json.loads(out)[KEY]
            self.assertEqual(_counts(note), ("1", "1", "2"))
            assert_no_secrets(self, note, SECRETS)
        assert_no_secrets(self, err, SECRETS)  # and the error reply as a whole

    def test_registry_routed_tool_call_carries_it(self):
        # The plugin's own 'oracle' toolset answers through the same method.
        p = _lose(_pooled("sess-A"), background=1)
        oracle_plugin._register_live_provider(p)
        handler = oracle_plugin._make_registry_tool_handler("oracle_search")
        got = json.loads(handler({"query": "relay"}, session_id="sess-A"))
        self.assertEqual(got["result"], "No relevant memories found.")
        self.assertEqual(_counts(got[KEY]), ("1", "0", "0"))
        # No provider at all: nothing to count, the plain error.
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()
        self.assertNotIn(KEY, handler({"query": "relay"}, session_id="nobody"))


class TestReplyShapes(unittest.TestCase):
    """The key is appended to a JSON object and to nothing else."""

    def _wrapped(self, canned):
        p = _lose(_pooled(), failures=1)
        with patch.object(p, "_tool_get", return_value=canned):
            return p.handle_tool_call("oracle_get", {})

    def test_existing_bytes_are_kept(self):
        canned = json.dumps(
            {"result": "né — 東京", "score": 0.1, "big": 10**20}, ensure_ascii=False
        )
        out = self._wrapped(canned)
        self.assertTrue(out.startswith(canned[:-1]))
        got = json.loads(out)
        self.assertEqual(_counts(got.pop(KEY)), ("0", "0", "1"))
        self.assertEqual(got, json.loads(canned))

    def test_empty_object_and_padded_object(self):
        self.assertEqual(sorted(json.loads(self._wrapped("{}"))), [KEY])
        got = json.loads(self._wrapped(' {"a": 1} \n'))
        self.assertEqual(got["a"], 1)
        self.assertIn(KEY, got)

    def test_a_reply_that_is_not_a_json_object_is_returned_as_it_is(self):
        # No tool answers this way in Hermes (tool_error is a JSON object
        # there); the test stub's error text does. A caller that parses the
        # reply must get what the handler wrote.
        for canned in (
            "plain text",
            "error: Unknown tool: x",
            "[1, 2]",
            '"text"',
            "12",
            "",
            "{broken",
        ):
            self.assertEqual(self._wrapped(canned), canned)
        stub = oracle_plugin.tool_error("refused")
        self.assertIs(self._wrapped(stub), stub)

    def test_a_reply_that_has_the_key_already_is_not_given_a_second_one(self):
        canned = json.dumps({KEY: "handler's own", "count": 1})
        self.assertEqual(self._wrapped(canned), canned)


class TestReadme(unittest.TestCase):
    def test_the_example_in_the_readme_is_the_note(self):
        p = _lose(_pooled(), background=2, failures=1)
        with patch.object(p, "_tool_get", return_value="{}"):
            reply = p.handle_tool_call("oracle_get", {})
        readme = os.path.join(root_dir, "README.md")
        with open(readme, encoding="utf-8") as fh:
            self.assertIn(reply[1:-1], fh.read())


class TestNoPromptCost(unittest.TestCase):
    """The note lives in replies only: not in the prompt, a schema or a
    description, also while a count is above zero."""

    def test_schemas_and_prompt_do_not_mention_it(self):
        p = _lose(_pooled(), background=5, failures=5)
        texts = [
            json.dumps(oracle_plugin.TOOL_SCHEMAS),
            json.dumps(p.get_tool_schemas()),
            oracle_plugin._prompt_body(),
            oracle_plugin._prompt_body(p._tune("optional_rules")),
            p.system_prompt_block(),
        ]
        for text in texts:
            self.assertNotIn(KEY, text)
            self.assertNotIn("could not be stored", text)


if __name__ == "__main__":
    unittest.main()
