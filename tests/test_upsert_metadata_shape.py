"""#140: oracle_add's upsert does not report tags it did not apply.

The upsert writes tags with the same JSON_TRANSFORM transform oracle_update
uses (#138/#139). Handed a metadata document that is not an object -- an
array, a scalar, a JSON null, which only something writing the table itself
leaves behind -- the server applies nothing, raises nothing, and still reports
the row as changed. The provider saw a successful update and answered "Fact
updated (upsert)." with the caller's tags beside it, which is the one thing
that had not happened.

The direction built here mirrors #138's: the shape the row's metadata holds is
read back inside the statement's transaction and named in the reply instead of
the tags being reported as applied. The content of the call is stored by then
and stays stored. The second direction -- replacing the document -- is not
built: that is the owner's call.

What the tests pin: every non-object shape names itself in the reply and claims
no tags, an object row (and an empty column) behaves exactly as before, an
upsert without tags asks nothing, and a row that is not there takes the insert
path with no shape question. Fully mocked: no database, no network.
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
from tests.test_backfill_scan import _identity  # noqa: E402
from tests.test_update_metadata_shape import (  # noqa: E402
    AS_TEXT,
    MID,
    NOT_OBJECTS,
    SHAPE_SQL,
    TEXT,
    _provider,
    _statements,
)


def _add(p, **args):
    """One oracle_add through the tool surface, under one host's identity."""
    with _identity():
        return p.handle_tool_call("oracle_add", args)


class TestUpsertTagsAreNotReportedOnADocumentThatCannotTakeThem(unittest.TestCase):
    def test_an_upsert_onto_a_non_object_names_the_shape(self):
        for document, shape in NOT_OBJECTS:
            with self.subTest(metadata=document):
                p, sent, _ = _provider(stored=document)
                reply = json.loads(_add(p, facts=[TEXT], memory_id=MID, tags=["ops"]))
                self.assertIn("tags not applied", reply["result"])
                self.assertIn(f"JSON {shape}", reply["result"])
                self.assertNotIn("tags", reply)
                self.assertTrue(reply["upserted"])
                self.assertEqual(len(_statements(sent, SHAPE_SQL)), 1)

    def test_a_driver_that_returns_the_document_as_text_is_read_the_same_way(self):
        for document, shape in AS_TEXT:
            with self.subTest(metadata=document):
                p, _, _ = _provider(stored=document)
                reply = json.loads(_add(p, facts=[TEXT], memory_id=MID, tags=["ops"]))
                self.assertIn("tags not applied", reply["result"])
                self.assertIn(f"JSON {shape}", reply["result"])


class TestAnObjectRowIsUnchangedByThisCheck(unittest.TestCase):
    def test_an_object_row_is_updated_and_reports_its_tags(self):
        for document in ({"kind": "tool"}, '{"kind": "tool"}'):
            with self.subTest(metadata=document):
                p, sent, _ = _provider(stored=document)
                reply = json.loads(_add(p, facts=[TEXT], memory_id=MID, tags=["ops"]))
                self.assertEqual(reply["result"], "Fact updated (upsert).")
                self.assertEqual(reply["tags"], ["ops"])
                self.assertEqual(len(_statements(sent, SHAPE_SQL)), 1)

    def test_an_empty_column_is_the_empty_object_the_tags_land_in(self):
        p, _, _ = _provider(stored=None, empty=True)
        reply = json.loads(_add(p, facts=[TEXT], memory_id=MID, tags=["ops"]))
        self.assertEqual(reply["result"], "Fact updated (upsert).")
        self.assertEqual(reply["tags"], ["ops"])

    def test_an_upsert_without_tags_asks_nothing(self):
        p, sent, _ = _provider(stored=["ops"])
        reply = json.loads(_add(p, facts=[TEXT], memory_id=MID))
        self.assertEqual(reply["result"], "Fact updated (upsert).")
        self.assertNotIn("tags", reply)
        self.assertEqual(_statements(sent, SHAPE_SQL), [])

    def test_a_row_that_is_not_there_takes_the_insert_path(self):
        p, sent, _ = _provider(stored=["ops"], rowcount=0)
        reply = json.loads(_add(p, facts=[TEXT], memory_id=MID, tags=["ops"]))
        self.assertEqual(reply["result"], "Fact stored.")
        self.assertFalse(reply["upserted"])
        self.assertEqual(reply["tags"], ["ops"])
        self.assertEqual(_statements(sent, SHAPE_SQL), [])


if __name__ == "__main__":
    unittest.main()
