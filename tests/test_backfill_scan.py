"""#69: which rows the start-up scan re-queues, and how often it runs.

The scan (_requeue_null_embeddings) claims rows left without an embedding by
three conditions:

- the skill-corpus prefix skill:<id>:, with the profile's own id
  (get_host_id(): <host>-<profile> for a named profile);
- the metadata.host tag, with the profile's own id;
- a memory mirror id (md_...) whose metadata.host tag is the bare host id
  (_bare_host_id()), the tag the mirror rows of the built-in memory tool
  carry on every profile (#14).

For the default profile and for an explicit HERMES_HOST_ID the two ids are
the same and the third condition adds nothing to the second. A named profile
gains its mirror rows and nothing else: it does not claim the skill rows of
the default profile. The scan runs once per process for each pair of pool
configuration and host id, so every profile a process serves gets its own.
Fully mocked; no database.
"""

import os
import re
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest  # noqa: E402,F401  (stubs agent.* / tools.*)
import __init__ as oracle_plugin  # noqa: E402
from scripts import sync_skills as ss  # noqa: E402

Provider = oracle_plugin.OracleMemoryProvider
IDENTITY_VARS = ("HERMES_HOST_ID", "HOSTNAME", "HERMES_HOME")
USER = "what is the schedule of the billing export"
MESSAGES = [
    {"role": "user", "content": "a message long enough to be kept as session notes"}
]
LIMIT = oracle_plugin._BACKFILL_STARTUP_LIMIT

HOST_TAG = "JSON_VALUE(JSON_QUERY(metadata, '$' RETURNING JSON), '$.host')"
SCAN_HEAD = "SELECT memory_id, content FROM HERMES_AGENT_MEMORY WHERE embedding IS NULL AND content IS NOT NULL AND "
SCAN_TAIL = " ORDER BY created_at DESC FETCH FIRST :n ROWS ONLY"
# The statement the scan sends, whitespace folded.
SCAN_SQL = (
    SCAN_HEAD
    + "(memory_id LIKE :skill_pfx ESCAPE '\\' "
    + f"OR {HOST_TAG} = :host "
    + f"OR (memory_id LIKE 'md\\_%' ESCAPE '\\' AND {HOST_TAG} = :bare_host))"
    + SCAN_TAIL
)
# The statement before #69: two conditions, both with the profile's own id.
OLD_SCAN_SQL = (
    SCAN_HEAD
    + f"(memory_id LIKE :skill_pfx ESCAPE '\\' OR {HOST_TAG} = :host)"
    + SCAN_TAIL
)


def _provider():
    p = Provider()
    p._table = "HERMES_AGENT_MEMORY"
    p._onnx_model = "BGE_BASE_EN_V1_5"
    p._session_id = "sess-1"
    p._agent_context = "primary"
    conn, cur = MagicMock(), MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    cur.rowcount = 1
    cur.fetchall.return_value = []
    p._pool = MagicMock()
    p._pool.acquire.return_value = conn
    return p, conn, cur


@contextmanager
def _identity(hostname="TestBox.example.net", profile=None, explicit=None):
    """The environment of one Hermes profile on a host called *hostname*:
    the default profile, or the named one; *explicit* sets HERMES_HOST_ID."""
    env = {k: v for k, v in os.environ.items() if k not in IDENTITY_VARS}
    env["HOSTNAME"] = hostname
    with tempfile.TemporaryDirectory() as td:
        root = Path(td).resolve()
        if profile:
            home = root / "profiles" / profile
            home.mkdir(parents=True)
            env["HERMES_HOME"] = str(home)
        if explicit:
            env["HERMES_HOST_ID"] = explicit
        with (
            patch.dict(os.environ, env, clear=True),
            patch.dict(sys.modules, {"hermes_constants": None}),
            patch("pathlib.Path.home", return_value=root),
        ):
            yield


def _scan(p, cur, **kwargs):
    """Run the scan; return the statement it sent, whitespace folded, and
    its binds."""
    p._requeue_null_embeddings(**kwargs)
    sql, binds = cur.execute.call_args[0]
    return " ".join(sql.split()), dict(binds)


def _scan_binds(p, cur, **kwargs):
    return _scan(p, cur, **kwargs)[1]


def _mirror_row(p, text="likes tea"):
    """The row a write of the built-in memory tool is mirrored to, as
    on_memory_write builds it under the current environment."""
    with patch.object(p, "_queue_memory_mirror") as queued:
        p.on_memory_write("add", "memory", text)
    return queued.call_args[0][0]["insert"]


def _skill_row(host):
    """The row a skill is stored as under *host*; no host is the host-less
    legacy corpus."""
    return ss.format_skill_payload(
        ss.SkillInfo(name="pdf", description="Reads PDF files"), "meta", host
    )[0]


def _capture_rows(p):
    """The three rows the provider writes on its own (#28), unembedded."""
    p._tuning = dict(
        oracle_plugin._read_tuning(use_module_values=True),
        capture=frozenset({"turn", "session", "skill_usage"}),
    )
    with patch.object(p, "_queue_background_insert") as queued:
        p.sync_turn(USER, "it runs nightly")
        p.on_session_end(MESSAGES)
        p._on_skill_lifecycle_impl(action="used", skill_name="pdf", session_id="sess-1")
    return [c.kwargs for c in queued.call_args_list]


def _like(pattern, text):
    """SQL's `text LIKE pattern ESCAPE '\\'`."""
    out, i = [], 0
    while i < len(pattern):
        ch = pattern[i]
        if ch == "\\":
            i += 1
            out.append(re.escape(pattern[i]))
        else:
            out.append(".*" if ch == "%" else "." if ch == "_" else re.escape(ch))
        i += 1
    return re.fullmatch("".join(out), text, re.S) is not None


def _claims(sql, binds, row):
    """Whether the scan statement *sql* with *binds* selects *row*, a row
    without an embedding. The host conditions are read out of the statement
    itself: alternatives joined by OR, each one condition or several joined
    by AND. A condition this reader does not know is an error, never a
    silent False."""
    where = re.fullmatch(re.escape(SCAN_HEAD) + r"\((.*)\)" + re.escape(SCAN_TAIL), sql)
    if where is None:
        raise AssertionError(f"not the scan statement: {sql}")
    host = (row.get("metadata") or {}).get("host")

    def holds(condition):
        like = re.fullmatch(
            r"memory_id LIKE (?::(\w+)|'([^']*)') ESCAPE '\\'", condition
        )
        if like:
            return _like(
                binds[like.group(1)] if like.group(1) else like.group(2),
                row["memory_id"],
            )
        tag = re.fullmatch(r"HOST_TAG = :(\w+)", condition)
        if tag:
            return (
                host is not None and host == binds[tag.group(1)]
            )  # NULL equals nothing
        raise AssertionError(f"unknown condition in the scan statement: {condition}")

    alternatives = where.group(1).replace(HOST_TAG, "HOST_TAG").split(" OR ")
    return any(
        all(holds(c) for c in alt.strip("()").split(" AND ")) for alt in alternatives
    )


class TestStatementAndBinds(unittest.TestCase):
    def test_the_statement_has_three_conditions(self):
        p, _, cur = _provider()
        for profile, explicit in ((None, None), ("work", None), ("work", "Box-1")):
            with self.subTest(profile=profile, explicit=explicit):
                with _identity(profile=profile, explicit=explicit):
                    sql, binds = _scan(p, cur, limit=7)
                self.assertEqual(sql, SCAN_SQL)
                self.assertEqual(sorted(binds), ["bare_host", "host", "n", "skill_pfx"])
                self.assertEqual(binds["n"], 7)

    def test_named_profile_binds_its_own_id_twice_and_the_bare_id_for_mirror_rows(self):
        p, _, cur = _provider()
        with _identity(profile="work"):
            binds = _scan_binds(p, cur)
            mirror = _mirror_row(p)
            self.assertEqual(oracle_plugin.get_host_id(), "testbox-work")
        self.assertEqual(
            binds,
            {
                "n": LIMIT,
                "skill_pfx": "skill:testbox-work:%",
                "host": "testbox-work",
                "bare_host": "testbox",
            },
        )
        # The bare id the scan asks for is the id the profile's mirror rows carry.
        self.assertEqual(binds["bare_host"], mirror["metadata"]["host"])

    def test_default_profile_binds_one_id_for_all_three(self):
        p, _, cur = _provider()
        with _identity():
            binds = _scan_binds(p, cur)
            mirror = _mirror_row(p)
        self.assertEqual(
            binds,
            {
                "n": LIMIT,
                "skill_pfx": "skill:testbox:%",
                "host": "testbox",
                "bare_host": "testbox",
            },
        )
        self.assertEqual(binds["bare_host"], mirror["metadata"]["host"])

    def test_explicit_host_id_is_bound_verbatim_for_all_three_under_a_named_profile(
        self,
    ):
        p, _, cur = _provider()
        with _identity(hostname="Other", profile="work", explicit="Box-1"):
            binds = _scan_binds(p, cur)
            mirror = _mirror_row(p)
        self.assertEqual(
            binds,
            {
                "n": LIMIT,
                "skill_pfx": "skill:Box-1:%",
                "host": "Box-1",
                "bare_host": "Box-1",
            },
        )
        self.assertEqual(binds["bare_host"], mirror["metadata"]["host"])

    def test_ids_handed_in_are_bound_as_given(self):
        # The start-up scan hands in both ids, resolved where it was
        # scheduled; neither is resolved again.
        p, _, cur = _provider()
        with (
            patch.object(oracle_plugin, "get_host_id") as profile_id,
            patch.object(oracle_plugin, "_bare_host_id") as bare_id,
        ):
            binds = _scan_binds(p, cur, host_id="hosta-work", bare_host_id="hosta")
        self.assertEqual(
            binds,
            {
                "n": LIMIT,
                "skill_pfx": "skill:hosta-work:%",
                "host": "hosta-work",
                "bare_host": "hosta",
            },
        )
        profile_id.assert_not_called()
        bare_id.assert_not_called()

    def test_an_id_not_handed_in_is_resolved_on_its_own(self):
        # One id says nothing about the other: a caller that names only the
        # profile's id does not get it as the bare id, and the other way round.
        p, _, cur = _provider()
        with (
            patch.object(oracle_plugin, "get_host_id", return_value="hostb-dev"),
            patch.object(oracle_plugin, "_bare_host_id", return_value="hostb"),
        ):
            only_profile = _scan_binds(p, cur, host_id="hosta-work")
            only_bare = _scan_binds(p, cur, bare_host_id="hosta")
        self.assertEqual(
            only_profile,
            {
                "n": LIMIT,
                "skill_pfx": "skill:hosta-work:%",
                "host": "hosta-work",
                "bare_host": "hostb",
            },
        )
        self.assertEqual(
            only_bare,
            {
                "n": LIMIT,
                "skill_pfx": "skill:hostb-dev:%",
                "host": "hostb-dev",
                "bare_host": "hosta",
            },
        )

    def test_wildcards_are_escaped_in_the_prefix_and_left_alone_in_the_tags(self):
        # The prefix is a LIKE pattern, the tags are equalities: an explicit
        # HERMES_HOST_ID is used verbatim, so only the pattern needs escaping.
        p, _, cur = _provider()
        binds = _scan_binds(p, cur, host_id="Box%1_a", bare_host_id="Box%1_a")
        self.assertEqual(
            binds,
            {
                "n": LIMIT,
                "skill_pfx": "skill:Box\\%1\\_a:%",
                "host": "Box%1_a",
                "bare_host": "Box%1_a",
            },
        )

    def test_the_mirror_condition_names_the_prefix_mirror_ids_are_built_with(self):
        # on_memory_write builds the id, _delete_memory_mirror finds mirrors
        # by the same prefix, and the scan's third condition uses it too.
        p, _, cur = _provider()
        with _identity(profile="work"):
            sql, _ = _scan(p, cur)
            mirror = _mirror_row(p)
        self.assertRegex(mirror["memory_id"], r"\Amd_[0-9a-f]{16}\Z")
        self.assertIn("memory_id LIKE 'md\\_%' ESCAPE '\\'", sql)
        self.assertTrue(_like("md\\_%", mirror["memory_id"]))
        self.assertFalse(
            _like("md\\_%", "mdx" + mirror["memory_id"][3:])
        )  # the underscore is literal
        p._delete_memory_mirror("memory", "likes tea", host="testbox")
        self.assertIn(
            "memory_id LIKE 'md\\_%' ESCAPE '\\'",
            " ".join(cur.execute.call_args[0][0].split()),
        )


class TestWhichRowsEachProfileClaims(unittest.TestCase):
    """The statement the scan sent, read against the rows the plugin stores.
    One machine, testbox, with the default profile and the named profiles
    work and dev; every row is without an embedding."""

    def _rows(self):
        p, _, _ = _provider()
        with _identity():
            mirror = _mirror_row(p)
            capture = _capture_rows(p)
        with _identity(profile="work"):
            mirror_of_work = _mirror_row(p, "prefers coffee")
        with _identity(hostname="OtherBox"):
            mirror_elsewhere = _mirror_row(p)
        rows = {
            "mirror row written under the default profile": mirror,
            "mirror row written under the profile work": mirror_of_work,
            "mirror row of another machine": mirror_elsewhere,
            "mirror row older than the tag": dict(mirror, metadata={"kind": "builtin"}),
            "skill row of the default profile": _skill_row("testbox"),
            "skill row of the profile work": _skill_row("testbox-work"),
            "skill row of the profile dev": _skill_row("testbox-dev"),
            "skill row of another machine": _skill_row("otherbox"),
            "skill row of the host-less legacy corpus": _skill_row(""),
            # Both tool rows are written before the host stamp of #133: a tool
            # row written since carries metadata.host and is claimed by its own
            # host (see tests/test_tool_fact_requeue.py).
            "fact stored by a tool before the host stamp": {
                "memory_id": "fact_0123456789abcdef",
                "metadata": {"kind": "tool"},
            },
            "row under a caller-chosen id that begins like a mirror id, before the host stamp": {
                "memory_id": "md_notes",
                "metadata": {"kind": "tool", "tags": ["notes"]},
            },
            "row outside the corpus tagged with the bare id": {
                "memory_id": "fact_aaaaaaaaaaaaaaaa",
                "metadata": {"host": "testbox"},
            },
            "row outside the corpus tagged with the id of work": {
                "memory_id": "fact_bbbbbbbbbbbbbbbb",
                "metadata": {"host": "testbox-work"},
            },
        }
        self.assertEqual(len(capture), 3)
        rows.update(
            {
                f"capture row {i} ({c['metadata']['kind']})": c
                for i, c in enumerate(capture)
            }
        )
        return rows

    def _claimed(
        self, rows, profile=None, explicit=None, hostname="TestBox.example.net"
    ):
        """(names claimed by the statement the scan sends, names claimed by
        the statement of before #69 with the binds it had)."""
        p, _, cur = _provider()
        with _identity(hostname=hostname, profile=profile, explicit=explicit):
            sql, binds = _scan(p, cur)
        old_binds = {
            "n": binds["n"],
            "skill_pfx": binds["skill_pfx"],
            "host": binds["host"],
        }
        return (
            {name for name, row in rows.items() if _claims(sql, binds, row)},
            {
                name
                for name, row in rows.items()
                if _claims(OLD_SCAN_SQL, old_binds, row)
            },
        )

    def test_the_rows_are_what_the_writers_store(self):
        rows = self._rows()
        self.assertEqual(
            rows["mirror row written under the profile work"]["metadata"]["host"],
            "testbox",
        )
        self.assertEqual(
            rows["mirror row of another machine"]["metadata"]["host"], "otherbox"
        )
        default_skill = rows["skill row of the default profile"]
        self.assertEqual(
            (default_skill["memory_id"], default_skill["metadata"]["host"]),
            ("skill:testbox:pdf:c0", "testbox"),
        )
        work_skill = rows["skill row of the profile work"]
        self.assertEqual(
            (work_skill["memory_id"], work_skill["metadata"]["host"]),
            ("skill:testbox-work:pdf:c0", "testbox-work"),
        )
        legacy = rows["skill row of the host-less legacy corpus"]
        self.assertEqual(
            (legacy["memory_id"], "host" in legacy["metadata"]), ("skill:pdf:c0", False)
        )

    def test_a_named_profile_claims_its_skill_rows_and_the_mirror_rows_under_the_bare_id(
        self,
    ):
        new, old = self._claimed(self._rows(), profile="work")
        self.assertEqual(
            new,
            {
                "mirror row written under the default profile",
                "mirror row written under the profile work",
                "skill row of the profile work",
                "row outside the corpus tagged with the id of work",
            },
        )
        # What #69 adds for a named profile: the mirror rows, and only them.
        self.assertEqual(
            new - old,
            {
                "mirror row written under the default profile",
                "mirror row written under the profile work",
            },
        )
        self.assertEqual(old - new, set())

    def test_a_named_profile_does_not_claim_the_default_profiles_skill_rows(self):
        # They carry the bare id as their tag, as mirror rows do, and their
        # id says whose they are.
        rows = self._rows()
        for profile in ("work", "dev"):
            new, _ = self._claimed(rows, profile=profile)
            self.assertNotIn("skill row of the default profile", new)
            self.assertNotIn("row outside the corpus tagged with the bare id", new)
            self.assertIn("mirror row written under the default profile", new)
        self.assertNotIn(
            "skill row of the profile work", self._claimed(rows, profile="dev")[0]
        )

    def test_the_default_profile_claims_what_it_claimed(self):
        new, old = self._claimed(self._rows())
        self.assertEqual(new, old)
        self.assertEqual(
            new,
            {
                "mirror row written under the default profile",
                "mirror row written under the profile work",
                "skill row of the default profile",
                "row outside the corpus tagged with the bare id",
            },
        )

    def test_an_explicit_host_id_claims_what_it_claimed(self):
        p, _, _ = _provider()
        with _identity(hostname="Other", profile="work", explicit="Box-1"):
            mirror = _mirror_row(p)
        rows = dict(
            self._rows(),
            **{
                "mirror row under the explicit id": mirror,
                "skill row under the explicit id": _skill_row("Box-1"),
                "skill row of the machine's own name": _skill_row("other"),
            },
        )
        new, old = self._claimed(
            rows, hostname="Other", profile="work", explicit="Box-1"
        )
        self.assertEqual(new, old)
        self.assertEqual(
            new, {"mirror row under the explicit id", "skill row under the explicit id"}
        )

    def test_no_profile_claims_less_than_before(self):
        rows = self._rows()
        for profile, explicit in (
            (None, None),
            ("work", None),
            ("dev", None),
            (None, "Box-1"),
            ("work", "testbox"),
        ):
            with self.subTest(profile=profile, explicit=explicit):
                new, old = self._claimed(rows, profile=profile, explicit=explicit)
                self.assertEqual(old - new, set())

    def test_rows_without_a_host_tag_are_claimed_by_no_profile(self):
        rows = self._rows()
        untagged = {
            name
            for name, row in rows.items()
            if "host" not in (row.get("metadata") or {})
        }
        self.assertEqual(
            len(untagged), 7
        )  # three capture rows, the old mirror, the legacy skill, two pre-stamp tool rows
        for profile, explicit in ((None, None), ("work", None), ("work", "Box-1")):
            with self.subTest(profile=profile, explicit=explicit):
                new, _ = self._claimed(rows, profile=profile, explicit=explicit)
                self.assertEqual(new & untagged, set())


class TestCaptureRowsMatchNoCondition(unittest.TestCase):
    """#28: the turn, session and skill-use rows are stored without an
    embedding on purpose. They carry no host tag, no skill-corpus id and no
    mirror id, so no condition of the scan can claim them, under any
    profile."""

    def test_no_capture_row_carries_a_host_tag_a_skill_corpus_id_or_a_mirror_id(self):
        for profile, explicit in ((None, None), ("work", None), ("work", "Box-1")):
            with self.subTest(profile=profile, explicit=explicit):
                p, _, cur = _provider()
                with _identity(profile=profile, explicit=explicit):
                    sql, binds = _scan(p, cur)
                    rows = _capture_rows(p)
                self.assertEqual(
                    sorted(r["metadata"]["kind"] for r in rows),
                    ["session_end", "skill_usage", "turn"],
                )
                # The pattern is the literal prefix and one trailing wildcard.
                prefix = binds["skill_pfx"][:-1]
                self.assertTrue(
                    prefix.startswith("skill:") and prefix.endswith(":"), prefix
                )
                self.assertNotIn("%", prefix)
                for row in rows:
                    self.assertFalse(row["embed"], row)
                    # metadata.host is absent: both tag conditions compare NULL.
                    self.assertNotIn("host", row["metadata"], row)
                    self.assertFalse(row["memory_id"].startswith("skill:"), row)
                    self.assertFalse(row["memory_id"].startswith("md_"), row)
                    self.assertFalse(_claims(sql, binds, row), row)

    def test_a_mirror_row_is_what_the_third_condition_is_for(self):
        # The contrast: the one row kind the provider writes with a host tag
        # outside the skill corpus. Its tag is the bare id the scan binds,
        # and it is embedded like any explicit write.
        p, _, cur = _provider()
        with _identity(profile="work"):
            sql, binds = _scan(p, cur)
            row = _mirror_row(p)
        self.assertTrue(row["memory_id"].startswith("md_"))
        self.assertEqual(
            row["metadata"], {"kind": "builtin", "host": binds["bare_host"]}
        )
        self.assertNotIn("embed", row)
        self.assertTrue(_claims(sql, binds, row))


def _scan_provider(fingerprint):
    """A started provider as _start_backfill_scan sees it, with the scan
    itself replaced by a recorder."""
    p = Provider()
    p._pool = MagicMock()
    p._onnx_model = "BGE_BASE_EN_V1_5"
    p._agent_context = "primary"
    p._pool_fingerprint = fingerprint
    return p


class TestOnceForEachPoolConfigurationAndHostId(unittest.TestCase):
    def setUp(self):
        self.fingerprint = "fp-scan-key-%d" % id(self)
        self.addCleanup(self._forget)

    def _forget(self):
        with oracle_plugin._BACKFILL_SCANNED_LOCK:
            for key in [
                k for k in oracle_plugin._BACKFILL_SCANNED if self.fingerprint in k[0]
            ]:
                oracle_plugin._BACKFILL_SCANNED.discard(key)

    def _start(self, scan, host_id, bare_host_id, fingerprint=None):
        """One provider's _start_backfill_scan under the given ids; returns
        once its scan thread, if one was started, has finished."""
        p = _scan_provider(fingerprint or self.fingerprint)
        with (
            patch.object(oracle_plugin, "get_host_id", return_value=host_id),
            patch.object(oracle_plugin, "_bare_host_id", return_value=bare_host_id),
            patch.object(p, "_requeue_null_embeddings", scan),
        ):
            p._start_backfill_scan()
            if p._backfill_scan_thread is not None:
                p._backfill_scan_thread.join(5)
                self.assertFalse(p._backfill_scan_thread.is_alive())
        return p

    def test_two_profiles_on_one_pool_configuration_each_get_a_scan(self):
        scan = MagicMock(return_value=0)
        first = self._start(scan, "testbox-work", "testbox")
        second = self._start(scan, "testbox-dev", "testbox")
        self.assertIsNotNone(first._backfill_scan_thread)
        self.assertIsNotNone(second._backfill_scan_thread)
        self.assertEqual(
            [c.kwargs for c in scan.call_args_list],
            [
                {"host_id": "testbox-work", "bare_host_id": "testbox"},
                {"host_id": "testbox-dev", "bare_host_id": "testbox"},
            ],
        )

    def test_a_named_profile_after_the_default_profile_gets_its_scan(self):
        scan = MagicMock(return_value=0)
        self._start(scan, "testbox", "testbox")
        self._start(scan, "testbox-work", "testbox")
        self.assertEqual(
            [c.kwargs for c in scan.call_args_list],
            [
                {"host_id": "testbox", "bare_host_id": "testbox"},
                {"host_id": "testbox-work", "bare_host_id": "testbox"},
            ],
        )

    def test_a_second_provider_of_the_same_profile_does_not_scan_again(self):
        scan = MagicMock(return_value=0)
        first = self._start(scan, "testbox-work", "testbox")
        second = self._start(scan, "testbox-work", "testbox")
        self.assertIsNotNone(first._backfill_scan_thread)
        self.assertIsNone(second._backfill_scan_thread)
        scan.assert_called_once_with(host_id="testbox-work", bare_host_id="testbox")

    def test_the_same_provider_does_not_scan_twice(self):
        scan = MagicMock(return_value=0)
        p = _scan_provider(self.fingerprint)
        with (
            patch.object(oracle_plugin, "get_host_id", return_value="testbox-work"),
            patch.object(oracle_plugin, "_bare_host_id", return_value="testbox"),
            patch.object(p, "_requeue_null_embeddings", scan),
        ):
            p._start_backfill_scan()
            thread = p._backfill_scan_thread
            self.assertIsNotNone(thread)
            thread.join(5)
            p._start_backfill_scan()
            self.assertIs(p._backfill_scan_thread, thread)
        self.assertEqual(scan.call_count, 1)

    def test_another_pool_configuration_is_another_scan_for_the_same_profile(self):
        scan = MagicMock(return_value=0)
        self._start(scan, "testbox-work", "testbox")
        self._start(
            scan,
            "testbox-work",
            "testbox",
            fingerprint=self.fingerprint + "-other-table",
        )
        self.assertEqual(scan.call_count, 2)

    def test_subagents_and_providers_without_a_model_never_scan(self):
        scan = MagicMock(return_value=0)
        for change in ({"_agent_context": "subagent"}, {"_onnx_model": ""}):
            p = _scan_provider(self.fingerprint)
            for name, value in change.items():
                setattr(p, name, value)
            with (
                patch.object(oracle_plugin, "get_host_id", return_value="testbox-work"),
                patch.object(oracle_plugin, "_bare_host_id", return_value="testbox"),
                patch.object(p, "_requeue_null_embeddings", scan),
            ):
                p._start_backfill_scan()
            self.assertIsNone(p._backfill_scan_thread)
        scan.assert_not_called()
        # Neither took the profile's turn: its first primary provider scans.
        self._start(scan, "testbox-work", "testbox")
        scan.assert_called_once_with(host_id="testbox-work", bare_host_id="testbox")

    def test_both_ids_are_resolved_where_the_scan_is_scheduled(self):
        # The scan thread may not see the profile of the session that
        # started it (#14, #41), so it is handed both ids and resolves none.
        resolved_on = []
        release = threading.Event()

        def profile_id():
            resolved_on.append(("profile", threading.current_thread()))
            return "testbox-work"

        def bare_id():
            resolved_on.append(("bare", threading.current_thread()))
            return "testbox"

        p, _, cur = _provider()
        p._pool_fingerprint = self.fingerprint
        run = p._requeue_null_embeddings

        def held(**kwargs):
            release.wait(5)
            return run(**kwargs)

        with (
            patch.object(oracle_plugin, "get_host_id", profile_id),
            patch.object(oracle_plugin, "_bare_host_id", bare_id),
            patch.object(p, "_requeue_null_embeddings", held),
        ):
            p._start_backfill_scan()
            scheduled = list(resolved_on)
            release.set()
            thread = p._backfill_scan_thread
            self.assertIsNotNone(thread)
            thread.join(5)
        here = threading.current_thread()
        self.assertEqual(sorted(scheduled), sorted([("profile", here), ("bare", here)]))
        self.assertEqual(resolved_on, scheduled)  # nothing resolved on the scan thread
        self.assertEqual(
            cur.execute.call_args[0][1],
            {
                "n": LIMIT,
                "skill_pfx": "skill:testbox-work:%",
                "host": "testbox-work",
                "bare_host": "testbox",
            },
        )

    def test_one_scan_for_each_profile_under_a_race(self):
        ids = {"work": ("testbox-work", "testbox"), "dev": ("testbox-dev", "testbox")}
        gate = threading.Barrier(8)
        scans, scans_lock = [], threading.Lock()
        providers = [
            (_scan_provider(self.fingerprint), name) for name in ("work", "dev") * 4
        ]

        def profile_id():
            return ids[threading.current_thread().name.split(":")[1]][0]

        def bare_id():
            return ids[threading.current_thread().name.split(":")[1]][1]

        def record(self_, **kwargs):
            with scans_lock:
                scans.append(kwargs)
            return 0

        def start(p):
            gate.wait(5)
            p._start_backfill_scan()

        with (
            patch.object(oracle_plugin, "get_host_id", profile_id),
            patch.object(oracle_plugin, "_bare_host_id", bare_id),
            patch.object(Provider, "_requeue_null_embeddings", record),
        ):
            threads = [
                threading.Thread(target=start, args=(p,), name=f"start:{name}")
                for p, name in providers
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(10)
            for p, _ in providers:
                if p._backfill_scan_thread is not None:
                    p._backfill_scan_thread.join(5)
        self.assertEqual(
            sorted(s["host_id"] for s in scans), ["testbox-dev", "testbox-work"]
        )
        self.assertEqual({s["bare_host_id"] for s in scans}, {"testbox"})
        self.assertEqual(
            sum(p._backfill_scan_thread is not None for p, _ in providers), 2
        )


class TestEveryProfileAProcessStartsGetsItsScan(unittest.TestCase):
    """The same through initialize(): providers of two profiles with one
    database configuration share one pool, and each profile's first provider
    runs the scan with that profile's ids."""

    def setUp(self):
        self.secrets = {
            "OCI_DB_USER": "ADMIN",
            "OCI_DB_PASSWORD": "first-secret",
            "OCI_DB_DSN": "dsn_scan_profiles_%d" % id(self),
        }
        get_secret = patch.object(
            oracle_plugin,
            "get_secret",
            side_effect=lambda k, d=None: self.secrets.get(k, d),
        )
        get_secret.start()
        self.addCleanup(get_secret.stop)
        oracle_plugin._reset_pool_registry()
        self.addCleanup(oracle_plugin._reset_pool_registry)
        self.addCleanup(self._clear)

    def _clear(self):
        with oracle_plugin._LIVE_PROVIDERS_LOCK:
            oracle_plugin._LIVE_PROVIDERS.clear()
        with oracle_plugin._BACKFILL_SCANNED_LOCK:
            for key in [
                k
                for k in oracle_plugin._BACKFILL_SCANNED
                if self.secrets["OCI_DB_DSN"] in k[0]
            ]:
                oracle_plugin._BACKFILL_SCANNED.discard(key)

    def test_two_profiles_one_pool_two_scans(self):
        raw = MagicMock(name="pool")
        raw.busy, raw.max = 0, 6
        started = []

        def start(profile):
            p = Provider()
            with _identity(profile=profile):
                p.initialize(f"session-{profile or 'default'}-{len(started)}")
            if p._backfill_scan_thread is not None:
                p._backfill_scan_thread.join(5)
            started.append(p)
            return p

        with (
            patch("oracledb.SessionPool", return_value=raw) as session_pool,
            patch.object(Provider, "_ensure_schema", autospec=True),
            patch.object(
                Provider, "_requeue_null_embeddings", autospec=True, return_value=0
            ) as scan,
        ):
            work, dev, default, work_again = (
                start("work"),
                start("dev"),
                start(None),
                start("work"),
            )
        self.assertTrue(
            all(p._initialized for p in started), [p._init_error for p in started]
        )
        self.assertEqual(session_pool.call_count, 1)  # one pool configuration, one pool
        self.assertEqual(len({p._pool_fingerprint for p in started}), 1)
        self.assertEqual(
            [(c.args[0], c.kwargs) for c in scan.call_args_list],
            [
                (work, {"host_id": "testbox-work", "bare_host_id": "testbox"}),
                (dev, {"host_id": "testbox-dev", "bare_host_id": "testbox"}),
                (default, {"host_id": "testbox", "bare_host_id": "testbox"}),
            ],
        )
        self.assertIsNone(work_again._backfill_scan_thread)


if __name__ == "__main__":
    unittest.main()
