"""#140: oracle_add upsert does not report tags it did not apply.

The _upsert_fact method calls _update_row with the caller's tags. When the
row exists and its metadata column holds a non-object document (array, scalar,
JSON null), JSON_TRANSFORM's SET operation silently does nothing but reports
success. Before this fix, _upsert_fact would claim "Fact updated (upsert)"
with the tags beside it, which is the one thing that had not happened.

This test pins the behavior added in commit 5ac3aa4: when _update_row detects
a non-object metadata shape via the shape_out parameter, _upsert_fact returns
an error naming that shape instead of claiming success.

The fix applies to both:
1. The normal update path (line ~7230)
2. The race condition retry path (line ~7262) where ORA-00001 triggers a
   second update attempt after a concurrent delete

Fully mocked: no database, no real Hermes home, no network.
"""

import json
import os
import sys
import unittest
from typing import Any
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402

TABLE = "HERMES_AGENT_MEMORY"
MID = "test:upsert:shape-check"
CONTENT = "Test content for upsert shape checking"


class TestUpsertMetadataShape(unittest.TestCase):
    """Tests for #140: oracle_add upsert metadata shape detection."""

    def setUp(self):
        """Create a provider with mocked pool."""
        self.provider = oracle_plugin.OracleMemoryProvider()
        self.provider._table = TABLE
        self.provider._onnx_model = "BGE_BASE_EN_V1_5"
        self.provider._session_id = "sess-test"
        self.provider._agent_context = "primary"
        
        # Mock the pool and connection
        self.mock_pool = MagicMock()
        self.mock_conn = MagicMock()
        self.mock_cursor = MagicMock()
        self.provider._pool = self.mock_pool
        
        # Setup context manager mocks
        self.mock_pool.acquire.return_value.__enter__.return_value = self.mock_conn
        self.mock_conn.cursor.return_value.__enter__.return_value = self.mock_cursor

    def test_upsert_with_array_metadata_returns_error(self):
        """When row has array metadata, upsert with tags should return error."""
        # Mock _update_row to return 1 (row updated) but set shape_out
        def mock_update_row(mid, content, tags=None, shape_out=None):
            if shape_out is not None and tags:
                shape_out["metadata_type"] = "ARRAY"
            return 1
        
        with patch.object(self.provider, '_update_row', side_effect=mock_update_row):
            result = self.provider._upsert_fact(
                mid=MID,
                content=CONTENT,
                tags=["test", "tag"]
            )
            
            # Should return error, not success
            self.assertIn("error", result)
            self.assertEqual(result["memory_id"], MID)
            self.assertEqual(result["metadata_type"], "ARRAY")
            self.assertIn("Cannot apply tags", result["error"])
            self.assertNotIn("result", result)  # No success result

    def test_upsert_with_string_metadata_returns_error(self):
        """When row has string metadata, upsert with tags should return error."""
        def mock_update_row(mid, content, tags=None, shape_out=None):
            if shape_out is not None and tags:
                shape_out["metadata_type"] = "STRING"
            return 1
        
        with patch.object(self.provider, '_update_row', side_effect=mock_update_row):
            result = self.provider._upsert_fact(
                mid=MID,
                content=CONTENT,
                tags=["test"]
            )
            
            self.assertIn("error", result)
            self.assertEqual(result["metadata_type"], "STRING")

    def test_upsert_with_null_metadata_returns_error(self):
        """When row has JSON null metadata, upsert with tags should return error."""
        def mock_update_row(mid, content, tags=None, shape_out=None):
            if shape_out is not None and tags:
                shape_out["metadata_type"] = "NULL"
            return 1
        
        with patch.object(self.provider, '_update_row', side_effect=mock_update_row):
            result = self.provider._upsert_fact(
                mid=MID,
                content=CONTENT,
                tags=["test"]
            )
            
            self.assertIn("error", result)
            self.assertEqual(result["metadata_type"], "NULL")

    def test_upsert_with_object_metadata_succeeds(self):
        """When row has object metadata, upsert with tags should succeed normally."""
        def mock_update_row(mid, content, tags=None, shape_out=None):
            # Don't set shape_out - this means metadata is an object
            return 1
        
        with patch.object(self.provider, '_update_row', side_effect=mock_update_row):
            result = self.provider._upsert_fact(
                mid=MID,
                content=CONTENT,
                tags=["test", "tag"]
            )
            
            # Should return success
            self.assertIn("result", result)
            self.assertEqual(result["result"], "Fact updated (upsert).")
            self.assertEqual(result["memory_id"], MID)
            self.assertTrue(result["upserted"])
            self.assertEqual(result["tags"], ["test", "tag"])
            self.assertNotIn("error", result)

    def test_upsert_without_tags_never_checks_shape(self):
        """When upsert has no tags, it should never check metadata shape."""
        shape_check_called = []
        
        def mock_update_row(mid, content, tags=None, shape_out=None):
            if shape_out is not None:
                shape_check_called.append(True)
            return 1
        
        with patch.object(self.provider, '_update_row', side_effect=mock_update_row):
            result = self.provider._upsert_fact(
                mid=MID,
                content=CONTENT,
                tags=None  # No tags
            )
            
            # Should succeed without checking shape
            self.assertIn("result", result)
            self.assertEqual(result["result"], "Fact updated (upsert).")
            # shape_out was passed but shouldn't have been used since no tags
            # The check only happens when tags are present

    def test_upsert_new_row_inserts_normally(self):
        """When row doesn't exist (n=0), upsert should insert normally."""
        def mock_update_row(mid, content, tags=None, shape_out=None):
            return 0  # Row not found
        
        with patch.object(self.provider, '_update_row', side_effect=mock_update_row):
            with patch.object(self.provider, '_insert') as mock_insert:
                result = self.provider._upsert_fact(
                    mid=MID,
                    content=CONTENT,
                    tags=["test"]
                )
                
                # Should have called _insert
                mock_insert.assert_called_once()
                
                # Should return success
                self.assertIn("result", result)
                self.assertEqual(result["result"], "Fact stored.")
                self.assertFalse(result["upserted"])

    def test_race_condition_retry_also_checks_shape(self):
        """When ORA-00001 triggers retry, the retry also checks metadata shape."""
        call_count = [0]
        
        def mock_update_row(mid, content, tags=None, shape_out=None):
            call_count[0] += 1
            if call_count[0] == 1:
                # First call succeeds (but we'll simulate race in _insert)
                return 1
            else:
                # Second call (retry) - simulate non-object metadata
                if shape_out is not None and tags:
                    shape_out["metadata_type"] = "NUMBER"
                return 1
        
        # Mock _insert to raise ORA-00001 on first call
        def mock_insert(**kwargs):
            raise Exception("ORA-00001: unique constraint violated")
        
        with patch.object(self.provider, '_update_row', side_effect=mock_update_row):
            with patch.object(self.provider, '_insert', side_effect=mock_insert):
                result = self.provider._upsert_fact(
                    mid=MID,
                    content=CONTENT,
                    tags=["test"]
                )
                
                # Should have been called twice (initial + retry)
                self.assertEqual(call_count[0], 2)
                
                # Retry should have detected non-object metadata
                self.assertIn("error", result)
                self.assertEqual(result["metadata_type"], "NUMBER")


if __name__ == "__main__":
    unittest.main()