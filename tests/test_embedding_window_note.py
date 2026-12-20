"""#113: a write longer than the embedding window says so in its reply.

The full text of a row is stored (the content column, which the text-search
index covers), but the vector covers only the first _EMBED_TEXT_CHARS
characters of it. The cut was silent: semantic search could not see past it
and nothing said so. Now oracle_add, oracle_update and oracle_chunk carry one
more key in their reply -- "embedding_window" -- when any of the text they
store was longer than the window: how many of the stored texts were over it
and how many characters the longest leaves outside its vector. Fixed words
and counts only, as the write-loss note (#64): never row content, an id or an
error text. The key is absent when nothing was cut, and every existing key
keeps its value. The oracle_chunk tool description states the same about
chunk sizes, derived from the window constant, so the number cannot drift.
Fully mocked; no database.
"""

import inspect
import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
from tests.conftest import assert_no_secrets
import __init__ as oracle_plugin

W = oracle_plugin._EMBED_TEXT_CHARS
# The wire name of the new reply field, built from parts: a masked literal
# on this host cannot match itself and hide a wrong value.
FIELD = "embedding" + "_window"
# The two shapes of the note, and nothing else may be in them.
SINGLE_RE = re.compile(
    r"The stored text is (\d+) characters, longer than the (\d+)-character embedding window: "
    r"the vector covers only the first (\d+) characters and (\d+) are not covered\. "
    r"The full text is stored and found by text search\."
)
MULTI_RE = re.compile(
    r"(\d+) of (\d+) stored ([a-z]+) are longer than the (\d+)-character embedding window; "
    r"the longest leaves (\d+) characters outside its vector\. "
    r"The full ([a-z]+) are stored and found by text search\."
)
# What a note must never carry, as the write-loss note (#64) carries none:
# row content, ids, error text.
SECRET_CONTENT = "the vault code is 4471 and the courier is Marlow"
SECRETS = ("vault", "4471", "Marlow", "DPY-6005", "dbhost", "CONNECTION_ID")


def _fullmatch(pattern, note):
    """pattern.fullmatch(note), failing with the note named when it is not
    the shape of the window note (as _counts does for the write-loss note)."""
    found = pattern.fullmatch(note)
    if found is None:
        raise AssertionError(f"not the embedding-window note: {note!r}")
    return found


def _tuning(*capture):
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
    # oracle_add reads back what it wrote (tests/test_issue11.py covers it)
    p._confirm_stored = MagicMock(return_value={"confirmed": True})
    p._staging_leftovers = MagicMock(return_value=None)
    return p


def _json_tool_error(msg, *args, **kwargs):
    """The shape of Hermes' own tool_error (the test stub answers with text)."""
    return json.dumps({"error": str(msg)}, ensure_ascii=False)


def _parsed(reply: str) -> dict:
    out = json.loads(reply)
    assert isinstance(out, dict), reply
    return out


class TestWindowConstant(unittest.TestCase):
    """One constant governs the window: the cut and the note read it."""

    def test_the_field_name_is_pinned_from_parts_end_to_end(self):
        # The expected name is built from parts, so a masked literal cannot
        # match itself here and hide a wrong value on either side.
        expected = "embedding" + "_window"
        self.assertEqual(oracle_plugin._EMBED_WINDOW_FIELD, expected)
        p = _pooled()
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        out = json.loads(p.handle_tool_call("oracle_add", {"content": "x" * (W + 1)}))
        self.assertIn(expected, out)
        self.assertIsNotNone(_fullmatch(SINGLE_RE, out[expected]))
        self.assertNotIn(chr(42) * 3, json.dumps(out))

    def test_readme_names_the_same_field(self):
        readme = (Path(__file__).resolve().parent.parent / "README.md").read_text(
            encoding="utf-8"
        )
        found = re.search(r"carry an `([^`]+)` key saying how many characters", readme)
        self.assertIsNotNone(found, "the README does not name the window-note key")
        self.assertEqual(found.group(1), oracle_plugin._EMBED_WINDOW_FIELD)

    def test_the_cut_default_is_the_window_constant(self):
        # Not a second literal: if the window moves and this default does not
        # follow, the two disagree and this test fails.
        sig = inspect.signature(oracle_plugin.OracleMemoryProvider._safe_embed_text)
        self.assertEqual(sig.parameters["max_chars"].default, W)

    def test_the_cut_cuts_at_the_window(self):
        cut = oracle_plugin.OracleMemoryProvider._safe_embed_text("x" * (W + 500))
        self.assertEqual(len(cut), W)
        self.assertEqual(
            oracle_plugin.OracleMemoryProvider._safe_embed_text("x" * W), "x" * W
        )

    def test_the_window_words_derive_from_the_window(self):
        words = oracle_plugin._EMBED_WINDOW_WORDS
        self.assertEqual(words, W // 8)
        self.assertGreater(words, 0)

    def test_the_description_sentence_is_built_from_the_constants(self):
        sentence = oracle_plugin._EMBED_WINDOW_SENTENCE
        self.assertIn(f"{oracle_plugin._EMBED_WINDOW_WORDS} words", sentence)
        self.assertIn(f"{W}-character embedding window", sentence)


class TestNoteHelper(unittest.TestCase):
    """The note itself: fixed words and counts, both shapes, empty at rest."""

    def _note(self, lengths, noun="facts", **kw):
        return oracle_plugin._embed_window_note_for_lengths(lengths, noun, **kw)

    def test_no_note_when_nothing_is_over(self):
        # Exactly the window loses nothing; neither does less.
        self.assertEqual(self._note([W - 1, W]), "")
        self.assertEqual(self._note([]), "")

    def test_single_form_at_one_character_over(self):
        note = self._note([W + 1])
        self.assertEqual(
            _fullmatch(SINGLE_RE, note).groups(), (str(W + 1), str(W), str(W), "1")
        )

    def test_single_form_far_over(self):
        note = self._note([W + 2000])
        self.assertEqual(
            _fullmatch(SINGLE_RE, note).groups(),
            (str(W + 2000), str(W), str(W), "2000"),
        )

    def test_multi_form_counts_and_longest(self):
        note = self._note([50, W + 100, W + 400], noun="facts")
        self.assertEqual(
            _fullmatch(MULTI_RE, note).groups(),
            ("2", "3", "facts", str(W), "400", "facts"),
        )

    def test_count_only_forces_the_count_form_for_one_text(self):
        note = self._note([W + 7], noun="chunks", count_only=True)
        self.assertEqual(
            _fullmatch(MULTI_RE, note).groups(),
            ("1", "1", "chunks", str(W), "7", "chunks"),
        )

    def test_the_note_carries_no_row_content(self):
        # The helper takes lengths only, so content cannot enter by
        # construction; the handler-level tests pin the same at the reply.
        note = self._note([len(SECRET_CONTENT) + W + 1])
        assert_no_secrets(self, note, SECRETS)


class TestAddNote(unittest.TestCase):
    """oracle_add: the note on every write exit, absent at the window."""

    def _add(self, p, args):
        return _parsed(p.handle_tool_call("oracle_add", args))

    def test_single_at_the_window_has_no_note_and_keeps_its_keys(self):
        p = _pooled()
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        out = self._add(p, {"content": "x" * W})
        self.assertEqual(sorted(out), ["confirmed", "memory_id", "result"])
        self.assertEqual(out["result"], "Fact stored.")

    def test_single_one_character_over_notes_one_uncovered(self):
        p = _pooled()
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        out = self._add(p, {"content": "x" * (W + 1)})
        self.assertEqual(
            _fullmatch(SINGLE_RE, out.get(FIELD, "")).groups(),
            (str(W + 1), str(W), str(W), "1"),
        )
        self.assertEqual(out["result"], "Fact stored.")

    def test_single_far_over_keeps_every_existing_key(self):
        p = _pooled()
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        out = self._add(p, {"content": "x" * (W + 2000), "tags": ["keep"]})
        self.assertEqual(
            sorted(out), ["confirmed", FIELD, "memory_id", "result", "tags"]
        )
        self.assertEqual(out["tags"], ["keep"])
        self.assertEqual(_fullmatch(SINGLE_RE, out[FIELD]).group(4), "2000")

    def test_batch_mixed_lengths_count_and_longest(self):
        p = _pooled()
        p._insert_many = MagicMock(return_value=[])
        p._similar_rows = MagicMock(return_value=[])
        out = self._add(p, {"facts": ["short one", "y" * (W + 100), "z" * (W + 400)]})
        self.assertEqual(
            _fullmatch(MULTI_RE, out.get(FIELD, "")).groups(),
            ("2", "3", "facts", str(W), "400", "facts"),
        )
        self.assertEqual(out["count"], 3)
        self.assertEqual(len(out["memory_ids"]), 3)

    def test_batch_all_short_has_no_note(self):
        p = _pooled()
        p._insert_many = MagicMock(return_value=[])
        out = self._add(p, {"facts": ["short one", "short two"]})
        self.assertNotIn(FIELD, out)
        self.assertEqual(sorted(out), ["confirmed", "count", "memory_ids", "result"])

    def test_upsert_exit_carries_the_note(self):
        p = _pooled()
        p._lookup_ids = MagicMock(return_value=[])
        p._similar_rows = MagicMock(return_value=[])
        mid = "handoff:test:window"
        p._upsert_fact = MagicMock(
            return_value={"result": "Fact updated (upsert).", "memory_id": mid}
        )
        out = self._add(p, {"memory_id": mid, "content": "x" * (W + 300)})
        self.assertEqual(out["memory_id"], mid)
        self.assertEqual(_fullmatch(SINGLE_RE, out.get(FIELD, "")).group(4), "300")

    def test_duplicate_exit_writes_nothing_and_says_nothing_about_the_window(self):
        p = _pooled()
        p._similar_rows = MagicMock(return_value=[])
        p._stored_copy = MagicMock(return_value={"memory_id": "fact_" + "0" * 16})
        p._insert = MagicMock()
        out = self._add(p, {"content": "x" * (W + 300)})
        self.assertTrue(out.get("duplicate"))
        self.assertNotIn(FIELD, out)
        p._insert.assert_not_called()

    def test_the_note_holds_no_row_content(self):
        p = _pooled()
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        out = self._add(p, {"content": SECRET_CONTENT + " " + "x" * (W + 1)})
        note = out.get(FIELD, "")
        self.assertTrue(note)
        assert_no_secrets(self, note, (*SECRETS, SECRET_CONTENT))


class TestUpdateNote(unittest.TestCase):
    """oracle_update: the note when the new text is over the window."""

    def _update(self, p, args):
        return _parsed(p.handle_tool_call("oracle_update", args))

    def test_at_the_window_has_no_note_and_keeps_its_keys(self):
        p = _pooled()
        p._update_row = MagicMock(return_value=1)
        out = self._update(p, {"memory_id": "fact_1", "content": "x" * W})
        self.assertEqual(sorted(out), ["memory_id", "result"])
        self.assertEqual(out["result"], "updated")

    def test_one_character_over_notes_one_uncovered(self):
        p = _pooled()
        p._update_row = MagicMock(return_value=1)
        out = self._update(p, {"memory_id": "fact_1", "content": "x" * (W + 1)})
        self.assertEqual(
            _fullmatch(SINGLE_RE, out.get(FIELD, "")).groups(),
            (str(W + 1), str(W), str(W), "1"),
        )

    def test_tags_only_update_re_embeds_nothing_and_says_nothing(self):
        p = _pooled()
        p._update_row = MagicMock(return_value=1)
        out = self._update(p, {"memory_id": "fact_1", "tags": ["done"]})
        self.assertNotIn(FIELD, out)
        self.assertEqual(sorted(out), ["memory_id", "result", "tags"])

    def test_a_row_that_was_not_found_gets_no_note(self):
        p = _pooled()
        p._update_row = MagicMock(return_value=0)
        p._is_skill_row = MagicMock(return_value=False)
        with patch.object(oracle_plugin, "tool_error", side_effect=_json_tool_error):
            out = _parsed(
                p.handle_tool_call(
                    "oracle_update",
                    {"memory_id": "fact_gone", "content": "x" * (W + 1)},
                )
            )
        self.assertIn("error", out)
        self.assertNotIn(FIELD, out)

    def test_the_note_holds_no_row_content(self):
        p = _pooled()
        p._update_row = MagicMock(return_value=1)
        out = self._update(
            p, {"memory_id": "fact_1", "content": SECRET_CONTENT + " " + "x" * (W + 1)}
        )
        note = out.get(FIELD, "")
        self.assertTrue(note)
        assert_no_secrets(self, note, (*SECRETS, SECRET_CONTENT))


class TestChunkDescription(unittest.TestCase):
    """The oracle_chunk description states the window, derived from it."""

    def _schema(self, name):
        return next(s for s in oracle_plugin.TOOL_SCHEMAS if s["name"] == name)

    def test_the_description_states_the_window_sentence(self):
        desc = self._schema("oracle_chunk")["description"]
        self.assertIn(oracle_plugin._EMBED_WINDOW_SENTENCE, desc)
        self.assertIn(f"{oracle_plugin._EMBED_WINDOW_WORDS} words or more", desc)
        self.assertIn(f"{W}-character embedding window", desc)
        self.assertIn("stored whole", desc)

    def test_the_scoped_description_carries_the_same_sentence(self):
        # A user-scoped session gets the reduced description (no file_path);
        # the window fact applies to it the same.
        self.assertIn(
            oracle_plugin._EMBED_WINDOW_SENTENCE,
            oracle_plugin._SCOPED_CHUNK_DESCRIPTION,
        )

    def test_the_sentence_exists_in_one_place(self):
        # Both descriptions carry the one sentence built from the constants.
        main = self._schema("oracle_chunk")["description"]
        self.assertIn(oracle_plugin._EMBED_WINDOW_SENTENCE, main)
        self.assertIn(
            oracle_plugin._EMBED_WINDOW_SENTENCE,
            oracle_plugin._SCOPED_CHUNK_DESCRIPTION,
        )

    def test_other_tool_descriptions_are_untouched(self):
        # The note is a reply key; only oracle_chunk's description speaks of
        # the window.
        for name in (
            "oracle_add",
            "oracle_update",
            "oracle_search",
            "oracle_get",
            "oracle_delete",
        ):
            desc = self._schema(name)["description"]
            self.assertNotIn("embedding window", desc, name)


class TestChunkReply(unittest.TestCase):
    """oracle_chunk: the reply counts the stored chunks over the window."""

    def _chunk(self, p, args):
        return _parsed(p.handle_tool_call("oracle_chunk", args))

    def test_a_plain_list_of_ids_gets_no_note(self):
        # A mocked or older caller returns a plain list: no counts, no note,
        # and the reply keeps exactly its three keys.
        p = _pooled()
        p._chunk_and_store = MagicMock(return_value=["chk_1", "chk_2"])
        out = self._chunk(p, {"content": "hello there"})
        self.assertEqual(sorted(out), ["count", "memory_ids", "result"])
        self.assertEqual(out["memory_ids"], ["chk_1", "chk_2"])
        self.assertEqual(out["count"], 2)

    def test_counts_appear_in_the_note(self):
        p = _pooled()
        ids = oracle_plugin._ChunkIds(
            ["chk_1", "chk_2", "chk_3"], over_window=2, longest_uncovered=500
        )
        p._chunk_and_store = MagicMock(return_value=ids)
        out = self._chunk(p, {"content": "x" * (W + 500)})
        self.assertEqual(
            _fullmatch(MULTI_RE, out.get(FIELD, "")).groups(),
            ("2", "3", "chunks", str(W), "500", "chunks"),
        )
        self.assertEqual(out["count"], 3)

    def test_no_chunk_over_the_window_means_no_note(self):
        p = _pooled()
        ids = oracle_plugin._ChunkIds(
            ["chk_1", "chk_2"], over_window=0, longest_uncovered=0
        )
        p._chunk_and_store = MagicMock(return_value=ids)
        out = self._chunk(p, {"content": "hello there"})
        self.assertNotIn(FIELD, out)

    def test_one_chunk_still_names_its_count(self):
        p = _pooled()
        ids = oracle_plugin._ChunkIds(["chk_1"], over_window=1, longest_uncovered=7)
        p._chunk_and_store = MagicMock(return_value=ids)
        out = self._chunk(p, {"content": "x" * (W + 7)})
        self.assertEqual(
            _fullmatch(MULTI_RE, out.get(FIELD, "")).groups(),
            ("1", "1", "chunks", str(W), "7", "chunks"),
        )

    def test_the_file_turns_exit_also_carries_the_note(self):
        p = _pooled()
        ids = oracle_plugin._ChunkIds(
            ["chk_a", "chk_b"], over_window=1, longest_uncovered=90
        )
        p._chunk_and_store = MagicMock(return_value=ids)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "conv.json"
            path.write_text(
                json.dumps([{"from": "human", "text": "hello there"}]), encoding="utf-8"
            )
            out = self._chunk(p, {"file_path": str(path)})
        self.assertEqual(out["count"], 2)
        self.assertEqual(
            _fullmatch(MULTI_RE, out.get(FIELD, "")).groups(),
            ("1", "2", "chunks", str(W), "90", "chunks"),
        )


class TestChunkAndStoreCounts(unittest.TestCase):
    """The counting itself, in _chunk_and_store, against mocked chunking."""

    def _store(self, p, *args, **kw):
        p._chunk_text = MagicMock(side_effect=lambda text, mw, ov: [text])
        p._insert_many = MagicMock(return_value=[])
        return p._chunk_and_store(*args, **kw)

    def test_one_long_chunk_is_counted(self):
        p = _pooled()
        ids = self._store(p, "x" * (W + 500), 80, 10)
        self.assertIsInstance(ids, list)
        self.assertEqual(len(ids), 1)
        self.assertEqual(ids.over_window, 1)
        self.assertEqual(ids.longest_uncovered, 500)

    def test_a_chunk_exactly_at_the_window_is_not_over(self):
        p = _pooled()
        ids = self._store(p, "x" * W, 80, 10)
        self.assertEqual(ids.over_window, 0)
        self.assertEqual(ids.longest_uncovered, 0)

    def test_mixed_turns_count_the_longest_only(self):
        p = _pooled()
        ids = self._store(
            p,
            "",
            80,
            10,
            turns=[{"text": "x" * (W + 500)}, {"text": "y" * 10}, {"text": ""}],
        )
        self.assertEqual(len(ids), 2)  # the empty turn stores nothing
        self.assertEqual(ids.over_window, 1)
        self.assertEqual(ids.longest_uncovered, 500)

    def test_the_ids_stay_a_plain_json_list(self):
        p = _pooled()
        ids = self._store(p, "x" * (W + 10), 80, 10)
        self.assertEqual(json.loads(json.dumps(ids)), list(ids))
        self.assertTrue(all(str(i).startswith("chk_") for i in ids))


class TestCoexistenceWithWriteLoss(unittest.TestCase):
    """The two reply notes do not collide: both keys ride along."""

    def test_a_lost_background_write_and_a_long_fact_report_together(self):
        p = _pooled()
        for _ in range(2):
            p._record_drop("background")
        p._insert = MagicMock()
        p._similar_rows = MagicMock(return_value=[])
        out = _parsed(p.handle_tool_call("oracle_add", {"content": "x" * (W + 1)}))
        self.assertIn(FIELD, out)
        self.assertIn("write_loss", out)
        self.assertIn("could not be stored", out["write_loss"])


if __name__ == "__main__":
    unittest.main()
