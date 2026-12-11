"""#133: a tool-written fact whose embedding failed is re-queued by its host.

oracle_add, oracle_chunk and oracle_update store a row with an embedding. When
the embedding fails on a transient error, or the model is in its cooldown, the
row is stored with a NULL embedding and handed to the in-process backfill
worker (_queue_embed_backfill). The worker lets such a row go after
_BACKFILL_MAX_ATTEMPTS failed attempts, or when shutdown begins, and says so in
the log.

The startup scan (_requeue_null_embeddings) claims a row without an embedding
under one of three conditions, and all three are tied to a host id: the
skill-corpus prefix skill:<host>:, the metadata.host tag, or a mirror id (md_)
tagged with the bare host id (#41 and PR #54 scoped the scan to end a lock
cycle between hosts; #69 and PR #93 added the third condition). Before this
change a fact written by a tool carried {"kind": "tool"} and its tags, under an
id of fact_<hex> or the caller's own, and no host: none of the three conditions
held, and once the writing process had given up on the row or ended, nothing
embedded it again.

The fix (design A) stamps the writing host's id -- get_host_id(), the same
source the scan's host condition reads -- into the metadata of every row
oracle_add and oracle_chunk store, and into the two oracle_update statements
that store new text without an embedding. The scan is untouched: condition 2
now holds for those rows, so the host that wrote one claims it at its next
start. A row written before the stamp, or by a tool that writes the table
itself, still carries no host and is claimed by no start; that is the owner's
choice, and design D is the log and documentation wording that says so instead
of promising a re-queue that never comes.

These tests cover: what each write path stores, that the host is get_host_id()
and nothing else, the update path (both NULL-embedding routes, the embedding
route with and without tags, and a tags-only update), what happens when the
statement that carries the stamp fails, the wording of every line that reports a
row left without an embedding, the claim by the same host's next start, the
non-claim by another host and by a host-less legacy row, and that the new key
changes nothing for the readers and filters of metadata. Fully mocked; no
database, no real HOME, no network.
"""

import json
import os
import sys
import time
import unittest
from collections.abc import Mapping
from typing import Any
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402

# The readers of tests/test_backfill_scan.py: the statement the scan sends, the
# question "does this statement select this row?", and one host's environment.
# Reused rather than copied, so a change to the scan moves both tests together
# instead of letting one of them drift.
from tests.test_backfill_scan import SCAN_SQL, _claims, _identity  # noqa: E402

TABLE = "HERMES_AGENT_MEMORY"
TEXT = "The export runs nightly at 02:00 and owns the billing table"
# The error the README names for this path (ORA-04036 on the embedding of an
# oracle_add or oracle_update): transient, so the write ladder stores the row
# with a NULL embedding instead of failing the call.
TRANSIENT = "ORA-04036: PGA memory used by the instance exceeds PGA_AGGREGATE_LIMIT"
# get_host_id() under _identity(): the default profile of host TestBox.
HOST = "testbox"
# ... and under _identity(profile="work"), where the bare id stays "testbox".
WORK_HOST = "testbox-work"
# What every line that reports a row left without an embedding now says.
FATE = oracle_plugin._NULL_EMBEDDING_FATE
# The bound the sentence and the two documents state. Read from the constant
# the scan is given, never written out: a sentence that quotes a number the
# code no longer uses is the half-truth design D is about.
LIMIT = oracle_plugin._BACKFILL_STARTUP_LIMIT
# The driver's refusal of the statement that carries the host stamp. The text
# is a stand-in on purpose: the provider branches on no error code, and the
# live suite measured that the shape this was first written for -- a metadata
# column holding an array or a scalar -- is not refused at all on the database
# the CI smoke job runs. So this stands for any failure of that statement.
STAMP_REFUSED = "the statement that carries the host stamp failed"
# A refusal that is not about the metadata at all: it fails the retry too.
ROW_REFUSED = "ORA-00060: deadlock detected while waiting for resource"
# The promises master made, in the code and in the two documents. None may
# survive: each stated a re-queue that does not happen for every row it covered.
OLD_PROMISES = (
    "the next startup re-queues them",
    "until the next startup",
    "re-queued at the next startup",
    "the next startup re-queues it",
    "picked up again by the startup re-queue scan",
    "re-queued by the next startup scan",
)


class _NoWait:
    """Stands in for _write_stop: records the waits the worker asks for and
    never sleeps, so a bounded ladder runs in microseconds."""

    def __init__(self, stopping=False):
        self.stopping = stopping
        self.waits: list[float | None] = []

    def is_set(self):
        return self.stopping

    def wait(self, t=None):
        self.waits.append(t)
        return self.stopping

    def set(self):
        self.stopping = True


class _Table:
    """One table holding rows without an embedding, and the answers its
    statements get. *rows* are dicts with memory_id, content and metadata.

    The scan's SELECT is answered from them through _claims, so a row comes
    back exactly when the statement the scan sent can select it: a test that
    runs the real scan over the real row shape learns what the next start
    finds, rather than asserting what someone expects it to find."""

    def __init__(self, rows=()):
        self.rows = list(rows)
        self.statements: list[tuple[str, Any]] = []

    def add(self, row):
        self.rows.append(row)

    def execute(self, sql, binds=None, **kwargs):
        # The scan sends a dict of named binds; an INSERT sends one positional
        # tuple. Both are recorded as they arrive; only the scan's is read back.
        self.statements.append((" ".join(str(sql).split()), binds))

    def executemany(self, sql, binds_list=None, **kwargs):
        # A batch add and oracle_chunk insert through executemany; the list of
        # bind tuples is never a Mapping, so fetchall answers it with nothing.
        self.statements.append((" ".join(str(sql).split()), binds_list))

    def fetchall(self):
        sql, binds = self.statements[-1]
        if not isinstance(binds, Mapping):
            return []
        return [
            (r["memory_id"], r["content"])
            for r in self.rows
            if _claims(sql, dict(binds), r)
        ]


def _provider(table=None, **attrs):
    """A provider on a mocked pool whose one table is *table*."""
    p = oracle_plugin.OracleMemoryProvider()
    p._table = TABLE
    p._onnx_model = "BGE_BASE_EN_V1_5"
    p._session_id = "sess-1"
    p._agent_context = "primary"
    p._tuning = dict(oracle_plugin._read_tuning(use_module_values=True))
    table = table if table is not None else _Table()
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = 1
    cur.fetchall.return_value = []
    cur.execute.side_effect = table.execute
    cur.executemany.side_effect = table.executemany
    cur.fetchall.side_effect = table.fetchall
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    # No background worker: a row these tests queue stays in _embed_pending,
    # where the test reads it, and the ladder is run by the test itself. A real
    # worker thread would outlive the test and log its retries into another
    # test's assertNoLogs window.
    p._ensure_embed_worker = MagicMock(return_value=None)
    for name, value in attrs.items():
        setattr(p, name, value)
    return p, table, cur


def _metadata_of(binds):
    """The metadata a write bound, read back out of its own binds: the one
    bind that is a JSON object."""
    for b in binds:
        if isinstance(b, str) and b.startswith("{"):
            return json.loads(b)
    raise AssertionError(f"no metadata bind in {binds!r}")


def _stored_fact(cur):
    """The row the last INSERT wrote, read back out of its own binds: the id,
    the text and the metadata the writer chose for it."""
    for call in reversed(cur.execute.call_args_list):
        if not str(call[0][0]).upper().startswith("INSERT"):
            continue
        binds = call[0][1]
        return {
            "memory_id": binds[0],
            "content": binds[4],
            "metadata": _metadata_of(binds),
            "embedding": None,
        }
    raise AssertionError("the write made no INSERT")


def _stored_batch(cur):
    """Every row the last array INSERT wrote: (memory_id, metadata) pairs."""
    for call in reversed(cur.executemany.call_args_list):
        sql, binds_list = call[0][0], call[0][1]
        if not str(sql).upper().lstrip().startswith("INSERT"):
            continue
        return [(b[0], _metadata_of(b)) for b in binds_list]
    raise AssertionError("the write made no array INSERT")


def _add_fact(p, cur, args, tool="oracle_add"):
    """One tool call through the tool surface. The provider's worker is already
    stubbed out by _provider, so the row is queued and the test runs the ladder
    itself."""
    return json.loads(p.handle_tool_call(tool, args))


def _refuse_every_embedding(cur):
    """The database refuses every in-database embedding, so each write ladder
    reaches its NULL-embedding fallback and each backfill attempt fails."""

    def execute(sql, *args, **kwargs):
        if "VECTOR_EMBEDDING" in str(sql):
            raise RuntimeError(TRANSIENT)
        return None

    cur.execute.side_effect = execute


def _refuse(cur, marker, error):
    """The driver refuses every statement whose text carries *marker* and
    answers the rest as it did, so a test can fail one statement of a ladder
    without taking the others with it."""
    previous = cur.execute.side_effect

    def execute(sql, *args, **kwargs):
        if marker in str(sql):
            raise RuntimeError(error)
        return previous(sql, *args, **kwargs) if previous is not None else None

    cur.execute.side_effect = execute


def _refuse_the_stamp(cur, error=STAMP_REFUSED):
    """Only the statement that carries the host stamp fails; the one without
    it goes through -- whatever the server's reason was."""
    _refuse(cur, "$.host", error)


def _refuse_every_content_update(cur, error=ROW_REFUSED):
    """Every statement that stores the new content without an embedding fails,
    stamped or not: a failure the stamp is not to blame for."""
    _refuse(cur, "embedding = NULL", error)


def _updates(cur):
    """The UPDATE statements a call sent, whitespace folded, with their binds."""
    return [
        (" ".join(str(c[0][0]).split()), c[0][1] if len(c[0]) > 1 else {})
        for c in cur.execute.call_args_list
        if "UPDATE" in str(c[0][0]).upper()
    ]


class TestEveryWritePathStampsTheHost(unittest.TestCase):
    """Design A: the id the scan's host condition reads, in the metadata of
    every row oracle_add and oracle_chunk store."""

    def test_oracle_add_during_a_cooldown_stores_the_writing_host(self):
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        with _identity():
            reply = _add_fact(p, cur, {"content": TEXT, "tags": ["ops"]})
        mid = reply["memory_id"]
        self.assertRegex(mid, r"\Afact_[0-9a-f]{16}\Z")
        inserts = [
            c
            for c in cur.execute.call_args_list
            if str(c[0][0]).upper().startswith("INSERT")
        ]
        self.assertEqual(len(inserts), 1)
        sql, binds = inserts[0][0]
        self.assertNotIn("VECTOR_EMBEDDING", sql)  # stored without an embedding
        self.assertEqual(binds[0], mid)
        self.assertEqual(binds[4], TEXT)
        self.assertEqual(
            _metadata_of(binds), {"kind": "tool", "host": HOST, "tags": ["ops"]}
        )
        self.assertEqual(list(p._embed_pending), [(mid, TEXT)])  # queued, and only here

    def test_a_caller_chosen_id_is_stored_the_same_way(self):
        # All three field rows behind #133 carried an id the caller chose.
        p, _, cur = _provider()
        cur.rowcount = 0  # no row under that id yet: the upsert inserts it
        p._onnx_failed_at = time.monotonic()
        with _identity():
            reply = _add_fact(
                p, cur, {"content": TEXT, "memory_id": "handoff:billing:state"}
            )
        row = _stored_fact(cur)
        self.assertEqual(reply["memory_id"], "handoff:billing:state")
        self.assertEqual(row["memory_id"], "handoff:billing:state")
        self.assertEqual(row["metadata"], {"kind": "tool", "host": HOST})

    def test_an_upsert_insert_without_metadata_stamps_the_host_too(self):
        # _upsert_fact's own default, for a caller that hands in no metadata.
        p, _, cur = _provider()
        cur.rowcount = 0
        p._onnx_failed_at = time.monotonic()
        with _identity():
            p._upsert_fact("handoff:billing:state", TEXT)
        self.assertEqual(_stored_fact(cur)["metadata"], {"kind": "tool", "host": HOST})

    def test_a_transient_embedding_error_stores_the_row_with_a_null_embedding_and_the_host(
        self,
    ):
        p, _, cur = _provider()
        _refuse_every_embedding(cur)
        with _identity():
            _add_fact(p, cur, {"content": TEXT})
        row = _stored_fact(cur)
        self.assertEqual(row["metadata"], {"kind": "tool", "host": HOST})
        self.assertIsNone(row["embedding"])
        self.assertEqual(list(p._embed_pending), [(row["memory_id"], TEXT)])

    def test_a_batch_add_stamps_every_row(self):
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        with _identity():
            reply = _add_fact(
                p,
                cur,
                {"facts": ["one fact", "two facts", "three facts"], "tags": ["ops"]},
            )
        stored = _stored_batch(cur)
        self.assertEqual([mid for mid, _ in stored], reply["memory_ids"])
        self.assertEqual(len(stored), 3)
        for _, meta in stored:
            self.assertEqual(meta, {"kind": "tool", "host": HOST, "tags": ["ops"]})

    def test_oracle_chunk_stamps_every_chunk(self):
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        with _identity():
            reply = _add_fact(
                p,
                cur,
                {"content": " ".join(f"w{i}" for i in range(200)), "max_words": 20},
                tool="oracle_chunk",
            )
        stored = _stored_batch(cur)
        self.assertGreater(len(stored), 1)  # really chunked
        self.assertEqual(len(stored), reply["count"])
        for _, meta in stored:
            self.assertEqual(meta["kind"], "chunk")
            self.assertEqual(meta["host"], HOST)

    def test_the_host_is_the_profile_id_the_scan_asks_for(self):
        # #14: a named profile's id is <host>-<profile>, and the scan binds the
        # same id. One environment, read by the writer and by the scan.
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        with _identity(profile="work"):
            _add_fact(p, cur, {"content": TEXT})
            self.assertEqual(oracle_plugin.get_host_id(), WORK_HOST)
            written = _stored_fact(cur)["metadata"]["host"]
            p._requeue_null_embeddings()
        self.assertEqual(written, WORK_HOST)
        self.assertEqual(dict(cur.execute.call_args[0][1])["host"], written)

    def test_the_stamp_does_not_depend_on_the_embedding_failing(self):
        # The metadata is built before the write ladder runs, so a row that
        # embeds at once carries the same key: one row shape, not two.
        p, _, cur = _provider()
        with _identity():
            _add_fact(p, cur, {"content": TEXT})
        insert = next(
            c
            for c in cur.execute.call_args_list
            if str(c[0][0]).upper().startswith("INSERT")
        )
        self.assertIn("VECTOR_EMBEDDING", insert[0][0])  # it did embed
        self.assertEqual(_metadata_of(insert[0][1]), {"kind": "tool", "host": HOST})
        self.assertEqual(list(p._embed_pending), [])


class TestTheUpdatePathStampsOnlyWhenItStoresNoEmbedding(unittest.TestCase):
    """oracle_update with new content. The two statements that store a NULL
    embedding hand the row to the backfill, so they must make it claimable;
    the statement that does embed the new content leaves the metadata alone,
    and a tags-only update stores no text and is untouched."""

    def _update(self, p, cur, args):
        with _identity():
            return json.loads(p.handle_tool_call("oracle_update", args))

    def test_a_cooldown_update_stamps_the_host_and_queues_the_row(self):
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        self._update(p, cur, {"memory_id": "handoff:billing:state", "content": TEXT})
        sql, binds = _updates(cur)[-1]
        self.assertIn("embedding = NULL", sql)
        self.assertIn("SET '$.host' = :host", sql)
        self.assertEqual(binds["host"], HOST)
        self.assertEqual(list(p._embed_pending), [("handoff:billing:state", TEXT)])

    def test_a_transient_error_update_stamps_the_host_and_queues_the_row(self):
        p, _, cur = _provider()
        _refuse_every_embedding(cur)
        self._update(p, cur, {"memory_id": "handoff:billing:state", "content": TEXT})
        sql, binds = _updates(cur)[-1]
        self.assertIn("embedding = NULL", sql)
        self.assertIn("SET '$.host' = :host", sql)
        self.assertEqual(binds["host"], HOST)
        self.assertEqual(list(p._embed_pending), [("handoff:billing:state", TEXT)])

    def test_an_update_that_embeds_touches_no_metadata(self):
        p, _, cur = _provider()
        self._update(p, cur, {"memory_id": "handoff:billing:state", "content": TEXT})
        sql, binds = _updates(cur)[-1]
        self.assertIn("VECTOR_EMBEDDING", sql)
        self.assertNotIn("metadata", sql)
        self.assertNotIn("host", binds)
        self.assertEqual(list(p._embed_pending), [])

    def test_an_update_that_embeds_with_tags_replaces_the_tags_and_nothing_else(self):
        # Without tags the embedding statement assigns no metadata at all, so
        # a stamp smuggled onto that clause would not show there. With tags it
        # does: the one operation on that column is the caller's own.
        p, _, cur = _provider()
        self._update(
            p,
            cur,
            {"memory_id": "handoff:billing:state", "content": TEXT, "tags": ["ops"]},
        )
        sql, binds = _updates(cur)[-1]
        self.assertIn("VECTOR_EMBEDDING", sql)
        self.assertIn(
            "metadata = JSON_TRANSFORM(COALESCE(metadata, JSON('{}')), SET '$.tags' = JSON(:tags))",
            sql,
        )
        self.assertNotIn("$.host", sql)
        self.assertNotIn("host", binds)
        self.assertEqual(json.loads(binds["tags"]), ["ops"])
        self.assertEqual(list(p._embed_pending), [])

    def test_a_tags_only_update_changes_nothing(self):
        p, _, cur = _provider()
        self._update(p, cur, {"memory_id": "handoff:billing:state", "tags": ["ops"]})
        sql, binds = _updates(cur)[-1]
        self.assertIn("SET '$.tags' = JSON(:tags)", sql)
        self.assertNotIn("$.host", sql)
        self.assertNotIn("host", binds)
        self.assertNotIn("embedding", sql)

    def test_a_caller_chosen_id_an_existing_row_carries_takes_the_update_rule(self):
        # What the README now says in so many words: oracle_add under an id a
        # row already answers to updates that row, so the stamp follows the
        # update rule and not the insert one. Here the new text embeds, so
        # nothing is stamped -- and nothing is inserted either.
        p, _, cur = _provider()  # cur.rowcount = 1: the row is there
        with _identity():
            reply = _add_fact(
                p, cur, {"content": TEXT, "memory_id": "handoff:billing:state"}
            )
        self.assertTrue(reply["upserted"])
        self.assertEqual(
            [
                c
                for c in cur.execute.call_args_list
                if str(c[0][0]).upper().startswith("INSERT")
            ],
            [],
        )
        sql, binds = _updates(cur)[-1]
        self.assertIn("VECTOR_EMBEDDING", sql)
        self.assertNotIn("$.host", sql)
        self.assertNotIn("host", binds)

    def test_tags_and_the_host_stamp_share_one_assignment_of_the_column(self):
        # Two SET clauses for one column would not be a statement; the two
        # operations go inside one JSON_TRANSFORM.
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        self._update(
            p,
            cur,
            {"memory_id": "handoff:billing:state", "content": TEXT, "tags": ["ops"]},
        )
        sql, binds = _updates(cur)[-1]
        self.assertEqual(sql.count("metadata ="), 1)
        self.assertIn(
            "metadata = JSON_TRANSFORM(COALESCE(metadata, JSON('{}')), "
            "SET '$.tags' = JSON(:tags), SET '$.host' = :host)",
            sql,
        )
        self.assertEqual(binds["host"], HOST)
        self.assertEqual(json.loads(binds["tags"]), ["ops"])


class TestTheStampNeverCostsTheContentUpdate(unittest.TestCase):
    """The stamp rides on a JSON_TRANSFORM, and a server may refuse that
    statement where it would have taken the one without it. Then the new
    content would not land. The content matters more than the claim: both
    NULL-embedding routes answer a failure by running the statement this
    change replaced (the caller's tags, no host), so the text is stored and
    the row stays host-less exactly as it was before the stamp existed.

    No error code is named here, and none is assumed: the driver is made to
    fail that one statement. Which failures a real server has there is
    measured by tests/test_provider_live.py -- on the database the CI smoke
    job runs, a metadata column that is not a JSON object, the shape this
    retry was first written for, is not refused at all."""

    def _update(self, p, cur, args):
        with _identity():
            return json.loads(p.handle_tool_call("oracle_update", args))

    def _refused(self, cur):
        """The retry, after checking that the statement before it was the
        stamped one the driver refused."""
        sent = _updates(cur)
        self.assertIn("SET '$.host' = :host", sent[-2][0])
        self.assertIn("embedding = NULL", sent[-2][0])
        return sent[-1]

    def test_a_cooldown_update_stores_the_content_when_the_stamp_is_refused(self):
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        _refuse_the_stamp(cur)
        reply = self._update(
            p, cur, {"memory_id": "handoff:billing:state", "content": TEXT}
        )
        sql, binds = self._refused(cur)
        self.assertEqual(reply["result"], "updated")
        self.assertIn("embedding = NULL", sql)
        self.assertNotIn("$.host", sql)
        self.assertNotIn("host", binds)
        self.assertEqual(binds["c"], TEXT)
        self.assertEqual(list(p._embed_pending), [("handoff:billing:state", TEXT)])

    def test_a_transient_error_update_stores_the_content_when_the_stamp_is_refused(
        self,
    ):
        # The branch that already wrapped its fallback must not turn a refused
        # stamp into "fallback update failed" and lose the content with it.
        p, _, cur = _provider()
        _refuse_every_embedding(cur)
        _refuse_the_stamp(cur)
        reply = self._update(
            p, cur, {"memory_id": "handoff:billing:state", "content": TEXT}
        )
        sql, binds = self._refused(cur)
        self.assertEqual(reply["result"], "updated")
        self.assertIn("embedding = NULL", sql)
        self.assertNotIn("$.host", sql)
        self.assertNotIn("host", binds)
        self.assertEqual(binds["c"], TEXT)
        self.assertEqual(list(p._embed_pending), [("handoff:billing:state", TEXT)])

    def test_the_retry_is_the_statement_the_stamp_replaced(self):
        # Not "no metadata at all": the caller's tags are the caller's, and a
        # refused stamp gives back exactly the statement master sent.
        for cooldown in (True, False):
            with self.subTest(cooldown=cooldown):
                p, _, cur = _provider()
                if cooldown:
                    p._onnx_failed_at = time.monotonic()
                else:
                    _refuse_every_embedding(cur)
                _refuse_the_stamp(cur)
                self._update(
                    p,
                    cur,
                    {
                        "memory_id": "handoff:billing:state",
                        "content": TEXT,
                        "tags": ["ops"],
                    },
                )
                sql, binds = self._refused(cur)
                self.assertIn(
                    "metadata = JSON_TRANSFORM(COALESCE(metadata, JSON('{}')), "
                    "SET '$.tags' = JSON(:tags))",
                    sql,
                )
                self.assertNotIn("$.host", sql)
                self.assertEqual(json.loads(binds["tags"]), ["ops"])

    def test_a_refusal_the_stamp_is_not_to_blame_for_still_reaches_the_caller(self):
        # One retry, not a loop: when the row cannot take the new content at
        # all, both routes fail the call as they did before, and no row is
        # queued for an embedding it never got.
        for cooldown in (True, False):
            with self.subTest(cooldown=cooldown):
                p, _, cur = _provider()
                if cooldown:
                    p._onnx_failed_at = time.monotonic()
                else:
                    _refuse_every_embedding(cur)
                _refuse_every_content_update(cur)
                with self.assertLogs(oracle_plugin.logger, "ERROR"), _identity():
                    reply = p.handle_tool_call(
                        "oracle_update",
                        {"memory_id": "handoff:billing:state", "content": TEXT},
                    )
                self.assertTrue(reply.startswith("error:"), reply)
                self.assertIn(ROW_REFUSED, reply)
                self.assertEqual(len(_updates(cur)), 2 if cooldown else 3)
                self.assertEqual(list(p._embed_pending), [])

    def test_a_stamp_that_is_not_refused_is_sent_once(self):
        # The retry costs a statement only when the first one failed.
        p, _, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        self._update(p, cur, {"memory_id": "handoff:billing:state", "content": TEXT})
        sent = _updates(cur)
        self.assertEqual(len(sent), 1, sent)
        self.assertIn("SET '$.host' = :host", sent[0][0])

    def test_the_warning_names_the_failure_and_not_a_cause_it_cannot_know(self):
        # Every failure of the stamped statement reaches this line, and the
        # code learns only that it failed: a deadlock on the row, a lock
        # timeout, a server that refuses the SET. Naming one of them would be
        # a guess -- the live suite measured that the cause this was first
        # written for, a metadata column that is not a JSON object, raises
        # nothing at all. So the line states what failed and hands the
        # database's own error on. It is also the only record that this row,
        # which the caller is told was updated, now carries no host -- so it
        # carries the fate of a host-less row with it, once, whichever route
        # stored it.
        for cooldown in (True, False):
            with self.subTest(cooldown=cooldown):
                p, _, cur = _provider()
                if cooldown:
                    p._onnx_failed_at = time.monotonic()
                else:
                    _refuse_every_embedding(cur)
                _refuse_the_stamp(
                    cur, error=ROW_REFUSED
                )  # a deadlock, not the metadata
                with self.assertLogs(oracle_plugin.logger, "WARNING") as logs:
                    reply = self._update(
                        p, cur, {"memory_id": "handoff:billing:state", "content": TEXT}
                    )
                self.assertEqual(reply["result"], "updated")
                name = oracle_plugin.logger.name
                self.assertEqual(
                    [line for line in logs.output if "oracle_update:" in line],
                    [
                        f"WARNING:{name}:oracle_update: the stamped statement failed ({ROW_REFUSED}); "
                        f"storing the new content without the host stamp -- {FATE}"
                    ],
                    logs.output,
                )
                # Said once, and said nowhere else.
                self.assertEqual(
                    len([line for line in logs.output if FATE in line]), 1, logs.output
                )


class TestTheWorkerSaysWhatBecomesOfTheRow(unittest.TestCase):
    """Design D: the two endings the issue names, and the wording each one
    logs. The sentence must hold for every row the queue can hold."""

    def _run(self, *, stopping, attempts=3):
        p, _, _ = _provider()
        mid = "fact_0123456789abcdef"
        p._embed_pending.append((mid, TEXT))
        p._onnx_failed_at = None  # the cooldown has ended: it is trying for real
        p._write_stop = _NoWait(stopping)
        with (
            patch.object(oracle_plugin, "_BACKFILL_MAX_ATTEMPTS", attempts),
            patch.object(p, "_embed_many_tagged", side_effect=RuntimeError(TRANSIENT)),
            self.assertLogs(oracle_plugin.logger, "INFO") as logs,
        ):
            p._embed_worker_loop()
        return p, mid, logs

    def test_the_sentence_names_the_host_condition_the_bound_and_the_repair(self):
        self.assertEqual(
            FATE,
            "a row whose metadata names this host is re-queued by this host's next start, "
            f"which takes the newest {LIMIT} such rows of this host once per process; "
            "a row that names no host is left for scripts/reembed_embeddings.py --mode nulls",
        )
        # Built from the constant the scan is given, not written out beside it.
        self.assertIn(str(oracle_plugin._BACKFILL_STARTUP_LIMIT), FATE)

    def test_the_row_is_dropped_after_the_last_attempt(self):
        p, mid, logs = self._run(stopping=False)
        self.assertEqual(list(p._embed_pending), [])
        self.assertNotIn(mid, p._embed_attempts)
        self.assertTrue(
            any("3 attempts" in m and FATE in m for m in logs.output), logs.output
        )

    def test_the_row_is_left_when_shutdown_begins(self):
        p, mid, logs = self._run(stopping=True)
        self.assertEqual(list(p._embed_pending), [])
        self.assertNotIn(mid, p._embed_attempts)
        self.assertTrue(
            any("after shutdown" in m and FATE in m for m in logs.output), logs.output
        )

    def test_the_two_endings_word_it_the_same_way(self):
        _, _, gave_up = self._run(stopping=False)
        _, _, shut_down = self._run(stopping=True)
        said = [r.getMessage() for r in gave_up.records if FATE in r.getMessage()]
        self.assertEqual(len(said), 1)
        self.assertEqual(
            said[0],
            "embed backfill: 1 row(s) left with NULL embeddings after 3 attempts; "
            + FATE,
        )
        self.assertTrue(
            any(FATE in r.getMessage() for r in shut_down.records), shut_down.output
        )

    def test_a_cooldown_at_shutdown_says_the_same(self):
        p, _, _ = _provider()
        p._onnx_failed_at = time.monotonic()
        p._embed_pending.append(("fact_0123456789abcdef", TEXT))
        p._write_stop = _NoWait(stopping=True)
        with (
            patch.object(p, "_embed_many_tagged") as emb,
            self.assertLogs(oracle_plugin.logger, "INFO") as logs,
        ):
            p._embed_worker_loop()
        emb.assert_not_called()
        self.assertEqual(list(p._embed_pending), [])
        self.assertTrue(
            any("ONNX cooldown at shutdown" in m and FATE in m for m in logs.output),
            logs.output,
        )

    def test_a_row_that_never_matched_its_stored_text_says_the_same(self):
        p, _, cur = _provider()
        p._embed_pending.append(("fact_0123456789abcdef", TEXT))
        p._write_stop = _NoWait(stopping=False)
        cur.rowcount = 0  # the backfill UPDATE guard matched nothing
        with (
            patch.object(oracle_plugin, "_BACKFILL_MAX_ATTEMPTS", 1),
            patch.object(p, "_embed_many_tagged", return_value=[([0.1], "M")]),
            patch.object(
                p, "_backfill_reread", return_value={"fact_0123456789abcdef": TEXT}
            ),
            self.assertLogs(oracle_plugin.logger, "INFO") as logs,
        ):
            p._embed_worker_loop()
        self.assertTrue(
            any(
                "never matched its stored text" in m and FATE in m for m in logs.output
            ),
            logs.output,
        )

    def test_rows_not_re_checked_at_shutdown_say_the_same(self):
        p, _, cur = _provider()
        p._embed_pending.append(("fact_0123456789abcdef", TEXT))
        p._write_stop = _NoWait(stopping=True)
        cur.rowcount = 0
        with (
            patch.object(p, "_embed_many_tagged", return_value=[([0.1], "M")]),
            self.assertLogs(oracle_plugin.logger, "INFO") as logs,
        ):
            p._embed_worker_loop()
        self.assertTrue(
            any(
                "not re-checked during shutdown" in m and FATE in m for m in logs.output
            ),
            logs.output,
        )

    def test_no_file_still_promises_a_re_queue_that_does_not_happen(self):
        # The six places in the code and the statements in the two documents.
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        for name in ("__init__.py", "README.md", "INSTALL.md"):
            with open(os.path.join(root, name), encoding="utf-8") as fh:
                body = fh.read()
            for promise in OLD_PROMISES:
                with self.subTest(file=name, promise=promise):
                    self.assertNotIn(promise, body)

    def test_the_documents_say_what_happens_to_each_kind_of_row(self):
        # The four statements design D rewrites, each pinned by the clause that
        # carries its meaning: a weakening is a failing test, not a silent
        # half-truth.
        statements = {
            "README.md": (
                # the overview paragraph
                "the next start of the host its metadata names re-queues it",
                f"the scan takes the newest {LIMIT} such rows per host",
                # exactly which call stamps, and which does not: oracle_add
                # under a caller-chosen id updates an existing row, and an
                # update is governed by the update rule, not the insert one.
                "`oracle_add` and `oracle_chunk` stamp the writing host's id on every row they "
                "insert",
                "an update stamps it only when it stores the new text without an embedding "
                "(`oracle_update`, and an `oracle_add` whose caller-chosen id an existing row "
                "already carries, which updates that row)",
                "A row that names no host — written by a release before this one, or by a tool "
                "that writes the table itself — is re-queued by no start; "
                "`scripts/reembed_embeddings.py --mode nulls` fills it.",
                # the ORA-04036 bullet
                "Both writes stamp the row with this host's id, so if the background backfill "
                "never finishes it, this host's next start re-queues it.",
            ),
            "INSTALL.md": (
                # the feature list
                "A row the backfill cannot finish keeps its NULL embedding and is re-queued by "
                "the next start of the host its metadata names",
                f"one start takes the newest {LIMIT} such rows of that host",
                "A row that names no host (written by a release before this one, or by a tool "
                "that writes the table itself) is re-queued by no start and is filled by "
                "`scripts/reembed_embeddings.py --mode nulls`.",
                # the re-embedding script section
                "a row that backfill never finished is re-queued by the next start of the host "
                "whose id the row carries",
                f"which takes the newest {LIMIT} such rows of that host",
                "`--mode nulls` is therefore for the rows no start can claim",
                # ... including the rows that bound leaves behind
                "and the rows past that bound",
            ),
        }
        root = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        for name, phrases in statements.items():
            with open(os.path.join(root, name), encoding="utf-8") as fh:
                body = fh.read()
            for phrase in phrases:
                with self.subTest(file=name, phrase=phrase[:40]):
                    self.assertIn(phrase, body)


class TestTheNextStartOfTheSameHostClaimsIt(unittest.TestCase):
    """The four reds of the reproduction, now green. Each test writes a tool
    fact the way oracle_add does, lets the backfill end without an embedding,
    and then starts a new provider -- a new process, with an empty
    _BACKFILL_SCANNED -- and runs its startup scan over the row the table still
    holds. The scan is the real one, and the table answers it through _claims,
    so what comes back is what a restart finds."""

    def _story(self, *, stopping, scan_as=None):
        p, table, cur = _provider()
        p._onnx_failed_at = time.monotonic()
        with _identity():
            mid = _add_fact(p, cur, {"content": TEXT})["memory_id"]
        row = _stored_fact(cur)
        self.assertEqual(row["metadata"], {"kind": "tool", "host": HOST})
        table.add(row)  # committed, and still without an embedding
        p._onnx_failed_at = None
        p._write_stop = _NoWait(stopping)
        with (
            patch.object(oracle_plugin, "_BACKFILL_MAX_ATTEMPTS", 3),
            patch.object(p, "_embed_many_tagged", side_effect=RuntimeError(TRANSIENT)),
            self.assertLogs(oracle_plugin.logger, "INFO") as logs,
        ):
            p._embed_worker_loop()
        said = [m for m in logs.output if FATE in m]
        self.assertEqual(len(said), 1, logs.output)  # it was told what happens
        self.assertEqual(list(p._embed_pending), [])  # and it let the row go
        nxt, _, _ = _provider(table)  # a new process: nothing scanned yet
        if scan_as is None:
            with _identity():  # the same host, starting again
                nxt._requeue_null_embeddings()
        else:
            nxt._requeue_null_embeddings(host_id=scan_as, bare_host_id=scan_as)
        return mid, TEXT, said[0], nxt

    def test_a_tool_fact_the_worker_gave_up_on_is_claimed_by_the_next_start(self):
        mid, text, said, nxt = self._story(stopping=False)
        self.assertIn("3 attempts", said)
        self.assertEqual(list(nxt._embed_pending), [(mid, text)])

    def test_a_tool_fact_left_at_shutdown_is_claimed_by_the_next_start(self):
        mid, text, said, nxt = self._story(stopping=True)
        self.assertIn("after shutdown", said)
        self.assertEqual(list(nxt._embed_pending), [(mid, text)])

    def test_the_provider_does_not_promise_a_re_queue_it_will_not_make(self):
        # Design-neutral: the log must not state a recovery that does not
        # happen. Either the next start really re-queues the row, or the line
        # stops promising it. A names this host, so the row comes back.
        for stopping in (False, True):
            with self.subTest(shutdown=stopping):
                mid, text, said, nxt = self._story(stopping=stopping)
                reclaimed = (mid, text) in list(nxt._embed_pending)
                self.assertTrue(
                    reclaimed or "re-queued" not in said,
                    "the log states a re-queue the next start does not make: %r"
                    % (said,),
                )

    def test_another_hosts_next_start_does_not_claim_it(self):
        # The scan stays scoped to one host (#41): the row is this host's to
        # repair, and no other process spends an embedding on it.
        _, _, _, nxt = self._story(stopping=False, scan_as="otherbox")
        self.assertEqual(list(nxt._embed_pending), [])

    def test_a_row_written_before_the_stamp_is_claimed_by_no_start(self):
        # The owner's choice: rows already written without a host stay
        # unclaimed, and the wording of design D points at the repair script.
        legacy = {
            "memory_id": "fact_0123456789abcdef",
            "content": TEXT,
            "metadata": {"kind": "tool"},
        }
        for scan_as in (HOST, WORK_HOST, "otherbox"):
            with self.subTest(host=scan_as):
                nxt, _, _ = _provider(_Table([legacy]))
                nxt._requeue_null_embeddings(host_id=scan_as, bare_host_id=scan_as)
                self.assertEqual(list(nxt._embed_pending), [])

    def test_an_updated_row_that_was_written_before_the_stamp_becomes_claimable(self):
        # oracle_update's NULL-embedding route stamps the host, so a host-less
        # row that is updated is claimed by the next start of the host that
        # updated it.
        legacy = {
            "memory_id": "handoff:billing:state",
            "content": "old text",
            "metadata": {"kind": "tool"},
        }
        table = _Table([legacy])
        p, _, cur = _provider(table)
        p._onnx_failed_at = time.monotonic()
        with _identity():
            p.handle_tool_call(
                "oracle_update", {"memory_id": legacy["memory_id"], "content": TEXT}
            )
        sql, binds = _updates(cur)[-1]
        self.assertIn("SET '$.host' = :host", sql)
        # The row as the statement leaves it.
        legacy["metadata"] = {**legacy["metadata"], "host": binds["host"]}
        legacy["content"] = TEXT
        nxt, _, _ = _provider(table)
        with _identity():
            nxt._requeue_null_embeddings()
        self.assertEqual(list(nxt._embed_pending), [(legacy["memory_id"], TEXT)])


class TestTheNewKeyChangesNothingElse(unittest.TestCase):
    """What reads or filters metadata, and the bounds the fix must not move."""

    def test_the_scan_statement_and_its_binds_are_the_pinned_ones(self):
        p, _, cur = _provider()
        p._requeue_null_embeddings(host_id="testbox", bare_host_id="testbox")
        sql, binds = " ".join(cur.execute.call_args[0][0].split()), dict(
            cur.execute.call_args[0][1]
        )
        self.assertEqual(sql, SCAN_SQL)
        self.assertEqual(sorted(binds), ["bare_host", "host", "n", "skill_pfx"])

    def test_the_scan_limit_and_the_worker_ladder_are_unchanged(self):
        self.assertEqual(oracle_plugin._BACKFILL_STARTUP_LIMIT, 500)
        self.assertEqual(oracle_plugin._BACKFILL_MAX_ATTEMPTS, 8)
        self.assertEqual(oracle_plugin._BACKFILL_BASE_DELAY_SECS, 2.0)
        self.assertEqual(oracle_plugin._BACKFILL_MAX_DELAY_SECS, 300.0)

    def test_no_reply_of_a_tool_carries_the_host(self):
        # The key is for the scan, not for the caller: no reply gains a field.
        p, _, cur = _provider()
        with _identity():
            add = _add_fact(p, cur, {"content": TEXT, "tags": ["ops"]})
            chunk = _add_fact(p, cur, {"content": TEXT}, tool="oracle_chunk")
            batch = _add_fact(p, cur, {"facts": ["one fact", "two facts"]})
            upd = _add_fact(
                p,
                cur,
                {"memory_id": "handoff:billing:state", "content": TEXT},
                tool="oracle_update",
            )
        for reply in (add, chunk, batch, upd):
            self.assertNotIn("host", json.dumps(reply))

    def test_the_rows_oracle_get_returns_carry_kind_and_tags_only(self):
        p, _, cur = _provider()
        cur.fetchall.side_effect = None
        cur.fetchall.return_value = [
            (
                "fact_0123456789abcdef",
                "sess-1",
                "agent-1",
                "fact",
                "memory",
                TEXT,
                {"kind": "tool", "host": HOST, "tags": ["ops"]},
                None,
                None,
            )
        ]
        out = json.loads(
            p.handle_tool_call("oracle_get", {"memory_id": "fact_0123456789abcdef"})
        )
        self.assertEqual(out["results"][0]["tags"], ["ops"])
        self.assertEqual(out["results"][0]["kind"], "tool")
        self.assertNotIn("host", out["results"][0])

    def test_the_duplicate_guard_still_reads_the_text_target_and_tags(self):
        # _stored_copy never looked at metadata beyond the tags the row
        # reports, so a new key cannot make a copy look different.
        p, _, _ = _provider()
        p._agent_id = "agent-1"
        row = {
            "memory_id": "fact_0123456789abcdef",
            "role": "fact",
            "content": TEXT,
            "target": "memory",
            "tags": ["ops"],
            "session_id": "sess-1",
            "agent_id": "agent-1",
        }
        self.assertIsNotNone(p._stored_copy([row], TEXT, "memory", ["ops"]))

    def test_the_standing_instruction_filter_still_reads_only_the_kind(self):
        self.assertIn("'$.kind'", oracle_plugin._STANDING_KIND_SQL)
        self.assertNotIn("$.host", oracle_plugin._STANDING_KIND_SQL)

    def test_the_tag_filter_reads_only_the_tags(self):
        sql, _ = oracle_plugin._tag_filter_sql(["ops"], "all")
        self.assertIn("$.tags", sql)
        self.assertNotIn("$.host", sql)

    def test_health_reads_no_metadata(self):
        p, table, _ = _provider()
        p.health()
        self.assertFalse(
            [s for s, _ in table.statements if "metadata" in s.lower()],
            table.statements,
        )

    def test_a_mirror_delete_no_longer_reaches_another_hosts_md_row(self):
        # The one reader whose answer the key changes, pinned on purpose. The
        # mirror delete matches a row with no host as well (NVL), for rows
        # mirrored before the tag existed. A fact an oracle_add stored under a
        # caller-chosen md_ id used to fall into that net on every host; now it
        # names its writer, so only that host's delete can reach it. The
        # narrowing never touches a real mirror row, which carries the bare id.
        p, _, cur = _provider()
        p._agent_id = "agent-1"
        p._delete_memory_mirror("memory", TEXT, host="testbox")
        sql = " ".join(cur.execute.call_args[0][0].split())
        binds = dict(cur.execute.call_args[0][1])
        md_row = {
            "memory_id": "md_0123456789abcdef",
            "metadata": {"kind": "builtin", "host": "testbox"},
        }
        tool_row = {
            "memory_id": "md_notes",
            "metadata": {"kind": "tool", "host": WORK_HOST},
        }
        self.assertIn(
            "NVL(JSON_VALUE(JSON_QUERY(metadata, '$' RETURNING JSON), '$.host'), :host) = :host",
            sql,
        )
        self.assertEqual(binds["host"], "testbox")
        # The real mirror row still matches; the stamped tool row does not.
        self.assertEqual(md_row["metadata"]["host"], binds["host"])
        self.assertNotEqual(tool_row["metadata"]["host"], binds["host"])


if __name__ == "__main__":
    unittest.main()
