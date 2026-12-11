"""#138: oracle_update does not report tags it did not apply.

The tags of an update are written with
JSON_TRANSFORM(COALESCE(metadata, JSON('{}')), SET '$.tags' = JSON(:tags)).
SET writes a key into an object. Handed a document that is not one -- an
array, a scalar or a JSON null, which only something writing the table itself
leaves behind -- the server applies nothing, raises nothing, and still reports
the row as changed. The provider saw a successful update and answered
"updated" with the caller's tags beside it, which is the one thing that had
not happened. The host key PR #135 added to the same transform does not land
there either.

The direction built here is the first of the issue's two: the tags are not
reported as applied. The row is read back inside the statement's own
transaction and the shape its metadata holds is named in the reply instead.
The second direction -- replacing a document something else wrote with an
object holding the new tags -- is not built: that is the owner's call, not
this change's.

The shape is read from the document, not asked for with a JSON function: the
live run of #138 measured that JSON_TYPE is not a SQL function on the
database the CI smoke job runs (ORA-00904), and the column already reaches
this provider as a value it can read. The one thing the value cannot say is
whether a None is a JSON null or an empty column, and plain SQL says that in
the second selected column.

What the tests below pin: the shapes of the report, a tags-only update and a
content-plus-tags update answered the same way and for the same reason, an
object row (and an empty column, which COALESCE makes an object) left
behaving exactly as before, both of the conventions a driver may return a
JSON column in, the content of a refused claim still stored and still queued
for its embedding, an update without tags untouched, and a server that cannot
answer the question leaving the caller where it found it.

Fully mocked: no database, no real Hermes home, no network.
"""

import decimal
import json
import os
import sys
import time
import unittest
from datetime import date, datetime
from typing import Any
from unittest.mock import MagicMock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402

# One host's environment, so get_host_id() on the stamping route reads a
# temporary home and never this machine's.
from tests.test_backfill_scan import _identity  # noqa: E402

TABLE = "HERMES_AGENT_MEMORY"
MID = "handoff:billing:state"
TEXT = "The export runs nightly at 02:00 and owns the billing table"
# The statement that reads the row's metadata back.
SHAPE_SQL = "SELECT metadata, CASE WHEN metadata IS NULL THEN 1 ELSE 0 END"
# Documents JSON_TRANSFORM's SET cannot write into, as a driver that decodes
# a JSON column hands them back, with the name the reply gives each.
NOT_OBJECTS = (
    (["ops", "relay"], "ARRAY"),
    ("relay-7", "STRING"),
    (17, "NUMBER"),
    (1.5, "NUMBER"),
    # What the thin driver hands back for a JSON number, as the live run of
    # #138 measured: neither an int nor a float.
    (decimal.Decimal("17"), "NUMBER"),
    (True, "BOOLEAN"),
    (None, "NULL"),  # a JSON null, not an empty column
)
# The same documents as a driver that does not decode hands them back.
AS_TEXT = (
    ('["ops", "relay"]', "ARRAY"),
    ('"relay-7"', "STRING"),
    ("17", "NUMBER"),
    ("null", "NULL"),
)


def _provider(stored=None, empty=False, rowcount=1, refuse_shape_read=False):
    """A provider on a mocked pool whose one row holds *stored* where its
    metadata belongs -- the value a driver hands back for that column.

    empty=True is a SQL NULL column, which holds no document at all: the
    COALESCE in the update turns it into the empty object the tags land in.

    Returns (provider, sent, cursor), where *sent* is every statement the call
    made, whitespace folded, with its binds, and a ("COMMIT", None) entry
    where the connection was committed.
    """
    p = oracle_plugin.OracleMemoryProvider()
    p._table = TABLE
    p._onnx_model = "BGE_BASE_EN_V1_5"
    p._session_id = "sess-1"
    p._agent_context = "primary"
    # No background worker: a row a test queues stays in _embed_pending, where
    # the test reads it, instead of being embedded by a thread that outlives it.
    p._ensure_embed_worker = MagicMock(return_value=None)
    sent: list[tuple[str, Any]] = []
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = rowcount

    def execute(sql, binds=None, **kwargs):
        text = " ".join(str(sql).split())
        sent.append((text, binds))
        if SHAPE_SQL in text:
            # A real cursor reports the rowcount of its last statement, so
            # after this SELECT it no longer reports the UPDATE's. A provider
            # that read the row before the rowcount would lose the row it
            # just updated.
            cur.rowcount = 0
            if refuse_shape_read:
                raise RuntimeError('ORA-00904: "JSON_TYPE": invalid identifier')

    def fetchall():
        if sent and SHAPE_SQL in sent[-1][0]:
            return [(stored, 1 if empty else 0)]
        return []

    cur.execute.side_effect = execute
    cur.fetchall.side_effect = fetchall
    conn.commit.side_effect = lambda: sent.append(("COMMIT", None))
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    return p, sent, cur


def _update(p, **args):
    """One oracle_update through the tool surface, under one host's identity."""
    with _identity():
        return p.handle_tool_call("oracle_update", args)


def _statements(sent, fragment):
    return [(sql, binds) for sql, binds in sent if fragment in sql]


def _updates(sent):
    return [(sql, binds) for sql, binds in sent if sql.upper().startswith("UPDATE")]


class TestTagsAreNotReportedOnADocumentThatCannotTakeThem(unittest.TestCase):
    """The reply of a row whose metadata is not an object."""

    def test_a_tags_only_update_names_the_shape_instead_of_updating(self):
        for document, shape in NOT_OBJECTS:
            with self.subTest(metadata=document):
                p, sent, _ = _provider(stored=document)
                reply = _update(p, memory_id=MID, tags=["ops"])
                self.assertNotIn('"result": "updated"', reply)
                self.assertNotIn('"tags"', reply)
                self.assertIn("tags not applied", reply)
                self.assertIn(f"JSON {shape}", reply)
                self.assertIn(MID, reply)
                # Nothing to say about content: this call carried none.
                self.assertIn("Nothing was changed.", reply)
                self.assertEqual(len(_statements(sent, SHAPE_SQL)), 1)

    def test_a_content_and_tags_update_names_the_same_shape(self):
        for document, shape in NOT_OBJECTS:
            with self.subTest(metadata=document):
                p, sent, _ = _provider(stored=document)
                reply = _update(p, memory_id=MID, content=TEXT, tags=["ops"])
                self.assertNotIn('"result": "updated"', reply)
                self.assertIn("tags not applied", reply)
                self.assertIn(f"JSON {shape}", reply)
                # The content of this call is stored by the time the shape is
                # known, and is not taken back to make the reply tidy.
                self.assertIn("The new content was stored.", reply)
                stored = _updates(sent)[-1]
                self.assertIn("VECTOR_EMBEDDING", stored[0])
                self.assertEqual(stored[1]["c"], TEXT)

    def test_a_driver_that_returns_the_document_as_text_is_read_the_same_way(self):
        for document, shape in AS_TEXT:
            with self.subTest(metadata=document):
                p, _, _ = _provider(stored=document)
                reply = _update(p, memory_id=MID, tags=["ops"])
                self.assertIn("tags not applied", reply)
                self.assertIn(f"JSON {shape}", reply)

    def test_the_two_calls_refuse_for_the_same_reason_in_the_same_words(self):
        # The issue asks for one answer, not two: the sentence that says why
        # is the same, and only the sentence about the content differs.
        p_tags, _, _ = _provider(stored=["ops"])
        p_both, _, _ = _provider(stored=["ops"])
        tags_only = _update(p_tags, memory_id=MID, tags=["ops"])
        both = _update(p_both, memory_id=MID, content=TEXT, tags=["ops"])
        reason = oracle_plugin._metadata_shape_refusal(
            MID, "ARRAY", content_stored=False
        )
        reason = reason.split("Nothing was changed.")[0]
        self.assertIn(reason, tags_only)
        self.assertIn(reason, both)
        self.assertNotEqual(tags_only, both)

    def test_the_reply_claims_no_host_either(self):
        # The same transform carries metadata.host on the routes that store
        # the content without an embedding (PR #135). It is applied as little
        # as the tags are, so the reply says so and claims neither.
        p, sent, _ = _provider(stored=["ops"])
        p._onnx_failed_at = time.monotonic()  # the cooldown route, which stamps
        reply = _update(p, memory_id=MID, content=TEXT, tags=["ops"])
        stamped = _updates(sent)[-1]
        self.assertIn("SET '$.host' = :host", stamped[0])
        self.assertIn("tags not applied", reply)
        self.assertIn("neither the tags nor the host key", reply)
        self.assertNotIn('"result": "updated"', reply)
        # The row still holds the new content, so it is still handed to the
        # backfill: a refused claim is not a refused write.
        self.assertEqual(stamped[1]["c"], TEXT)
        self.assertEqual(list(p._embed_pending), [(MID, TEXT)])


class TestAnObjectRowIsUnchangedByThisCheck(unittest.TestCase):
    """The control: everything the tags do land in."""

    def test_an_object_row_is_updated_and_reports_its_tags(self):
        for document in ({"kind": "tool"}, '{"kind": "tool"}'):
            with self.subTest(metadata=document):
                p, sent, _ = _provider(stored=document)
                reply = json.loads(_update(p, memory_id=MID, tags=["ops"]))
                self.assertEqual(reply["result"], "updated")
                self.assertEqual(reply["tags"], ["ops"])
                self.assertEqual(len(_statements(sent, SHAPE_SQL)), 1)

    def test_an_object_row_with_new_content_is_updated(self):
        p, _, _ = _provider(stored={"kind": "tool"})
        reply = json.loads(_update(p, memory_id=MID, content=TEXT, tags=["ops"]))
        self.assertEqual(reply["result"], "updated")
        self.assertEqual(reply["tags"], ["ops"])

    def test_an_empty_column_is_the_empty_object_the_tags_land_in(self):
        # A column holding no document at all answers None like a JSON null
        # does, and is told apart from one by the second column of the read.
        # COALESCE makes it an object, so the tags are applied and reported.
        p, _, _ = _provider(stored=None, empty=True)
        reply = json.loads(_update(p, memory_id=MID, tags=["ops"]))
        self.assertEqual(reply["result"], "updated")
        self.assertEqual(reply["tags"], ["ops"])

    def test_an_update_without_tags_asks_nothing_and_is_unchanged(self):
        # Nothing is claimed about the metadata of such a call, so there is
        # nothing to check and no statement to spend on it.
        p, sent, _ = _provider(stored=["ops"])
        reply = json.loads(_update(p, memory_id=MID, content=TEXT))
        self.assertEqual(reply["result"], "updated")
        self.assertEqual(_statements(sent, SHAPE_SQL), [])

    def test_a_row_that_is_not_there_is_still_not_found(self):
        p, sent, cur = _provider(stored=["ops"], rowcount=0)
        cur.fetchone.return_value = (0,)  # not a skill-corpus row either
        self.assertIn("Memory not found", _update(p, memory_id=MID, tags=["ops"]))
        self.assertEqual(_statements(sent, SHAPE_SQL), [])


class TestHowTheQuestionIsAsked(unittest.TestCase):
    def test_the_row_is_read_after_the_update_inside_its_transaction(self):
        # What is reported is what the statement left in the column, not what
        # stood there before it, and the read sees the uncommitted row.
        p, sent, _ = _provider(stored=["ops"])
        _update(p, memory_id=MID, tags=["ops"])
        kinds = [
            sql.split()[0].upper() if sql != "COMMIT" else "COMMIT" for sql, _ in sent
        ]
        self.assertEqual(kinds, ["UPDATE", "SELECT", "COMMIT"])

    def test_the_read_is_bound_to_the_same_row_as_the_update(self):
        p, sent, _ = _provider(stored=["ops"])
        _update(p, memory_id=MID, tags=["ops"])
        asked_sql, asked_binds = _statements(sent, SHAPE_SQL)[0]
        self.assertIn(f"FROM {TABLE}", asked_sql)
        self.assertIn("memory_id = :id", asked_sql)
        self.assertIn("NVL(role, 'fact') <> 'skill'", asked_sql)
        self.assertEqual(asked_binds, {"id": MID})
        self.assertNotIn("tags", asked_binds)

    def test_the_read_asks_for_no_json_function(self):
        # The live run of #138 measured ORA-00904 for JSON_TYPE on the
        # database the CI smoke job runs. Nothing here depends on a JSON
        # function being there: the document is read and named in Python.
        p, sent, _ = _provider(stored=["ops"])
        _update(p, memory_id=MID, tags=["ops"])
        asked_sql, _ = _statements(sent, SHAPE_SQL)[0]
        self.assertNotIn("JSON_TYPE", asked_sql.upper())
        self.assertNotIn("IS JSON", asked_sql.upper())
        self.assertIn("CASE WHEN metadata IS NULL THEN 1 ELSE 0 END", asked_sql)

    def test_the_rowcount_of_the_update_is_read_before_the_row(self):
        # The read is a statement of its own, and a cursor reports the
        # rowcount of its last one. Reading first would turn every updated row
        # into a row that was not found.
        p, sent, _ = _provider(stored={"kind": "tool"})
        reply = json.loads(_update(p, memory_id=MID, tags=["ops"]))
        self.assertEqual(reply["result"], "updated")
        self.assertEqual(len(_statements(sent, SHAPE_SQL)), 1)

    def test_a_server_that_cannot_answer_leaves_the_reply_as_it_was(self):
        # The check is advisory: a server that refuses the read must not turn
        # a stored update into an error.
        p, sent, _ = _provider(stored=["ops"], refuse_shape_read=True)
        reply = json.loads(_update(p, memory_id=MID, content=TEXT, tags=["ops"]))
        self.assertEqual(reply["result"], "updated")
        self.assertEqual(reply["tags"], ["ops"])
        self.assertEqual(len(_statements(sent, SHAPE_SQL)), 1)

    def test_a_value_the_provider_cannot_name_claims_nothing_and_refuses_nothing(self):
        # Neither a document it can name nor a reason to refuse: the reply is
        # the one the rowcount earns, as it was before this change.
        p, _, _ = _provider(stored=object())
        reply = json.loads(_update(p, memory_id=MID, tags=["ops"]))
        self.assertEqual(reply["result"], "updated")

    def test_the_upsert_of_oracle_add_asks_the_question_too(self):
        # #140 extended this file's fix to oracle_add's upsert: the tag write
        # is the same JSON_TRANSFORM transform, so the shape is read back
        # inside the statement's transaction and named in the reply when the
        # document cannot take the tags. The content stays stored; only the
        # claim about the tags changes.
        p, sent, _ = _provider(stored=["ops"])
        p._similar_rows = MagicMock(return_value=[])
        with _identity():
            reply = json.loads(
                p.handle_tool_call(
                    "oracle_add", {"memory_id": MID, "content": TEXT, "tags": ["ops"]}
                )
            )
        self.assertTrue(reply["upserted"])
        self.assertEqual(len(_statements(sent, SHAPE_SQL)), 1)
        self.assertIn("ARRAY", json.dumps(reply))


class TestTheShapeNames(unittest.TestCase):
    """_metadata_shape_name on its own: what each value is called."""

    def test_every_json_type_has_a_name(self):
        name = oracle_plugin._metadata_shape_name
        self.assertEqual(name({"a": 1}), "OBJECT")
        self.assertEqual(name([1, 2]), "ARRAY")
        self.assertEqual(name("text"), "STRING")
        self.assertEqual(name(7), "NUMBER")
        self.assertEqual(name(7.5), "NUMBER")
        self.assertEqual(name(True), "BOOLEAN")  # before NUMBER: True is an int
        self.assertEqual(name(False), "BOOLEAN")
        self.assertEqual(name(None), "NULL")

    def test_a_number_the_driver_decoded_is_a_number(self):
        # The live run of #138 measured it: a JSON number comes back from the
        # thin driver as a Decimal, which is neither an int nor a float, and
        # a row holding one was reported as updated until this was named.
        self.assertEqual(
            oracle_plugin._metadata_shape_name(decimal.Decimal("17")), "NUMBER"
        )
        self.assertEqual(
            oracle_plugin._metadata_shape_name(decimal.Decimal("1.5")), "NUMBER"
        )

    def test_the_date_types_of_a_json_document_have_names_too(self):
        # datetime before date: a datetime is a date.
        self.assertEqual(
            oracle_plugin._metadata_shape_name(datetime(2026, 12, 11, 2, 0)),
            "TIMESTAMP",
        )
        self.assertEqual(oracle_plugin._metadata_shape_name(date(2026, 12, 11)), "DATE")

    def test_text_and_lobs_are_decoded_first(self):
        name = oracle_plugin._metadata_shape_name
        lob = MagicMock()
        lob.read.return_value = '{"kind": "tool"}'
        self.assertEqual(name(lob), "OBJECT")
        self.assertEqual(name(b'["ops"]'), "ARRAY")
        self.assertEqual(name('{"kind": "tool"}'), "OBJECT")

    def test_a_value_it_cannot_name_is_not_named(self):
        self.assertEqual(oracle_plugin._metadata_shape_name(object()), "")


if __name__ == "__main__":
    unittest.main()
