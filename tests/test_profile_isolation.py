"""Profile isolation for a shared host id (#14, option B). No DB.

The default profile keeps the bare host id; a named Hermes profile gets
<host>-<profile>; an explicit HERMES_HOST_ID is used verbatim. Built-in memory
mirrors keep the bare tag on every profile. The relabel command moves the rows
a named profile stored under the bare id onto its own id."""

import ast
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

root_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if root_dir not in sys.path:
    sys.path.insert(0, root_dir)

import tests.conftest  # noqa: F401
import __init__ as oracle_plugin
from scripts import sync_skills as ss

REPO = Path(root_dir)
HOST_IDS = (
    "_bare_host_id",
    "_active_profile_name",
    "_host_id_with_profile",
    "get_host_id",
)


def _provider():
    p = oracle_plugin.OracleMemoryProvider()
    p._pool = MagicMock()
    conn = MagicMock()
    cur = MagicMock()
    p._pool.acquire.return_value = conn
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cur
    return p, conn, cur


def _clean_env(**extra):
    """The process environment without the identity settings, plus *extra*."""
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("HERMES_HOST_ID", "HOSTNAME", "HERMES_HOME")
    }
    env.update(extra)
    return env


def _write_skill(d: Path, name: str = "dual", body: str = "A copy") -> Path:
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {body}\n---\n\n{body} body\n"
    )
    return d / "SKILL.md"


def _link_in_tmp(link: Path, target: Path) -> None:
    """The only way these tests create a symlink: link and target must both lie
    in the temp dir (never the installed plugin; see
    test_suite_never_writes_outside_checkout)."""
    tmp = Path(tempfile.gettempdir()).resolve()
    for p in (link.parent, target):
        Path(p).resolve().relative_to(tmp)  # raises outside the temp dir
    os.symlink(target, link)


class TestHostIdDerivation(unittest.TestCase):
    def test_default_profile_keeps_the_bare_id(self):
        with tempfile.TemporaryDirectory() as td:
            with (
                patch.dict(
                    os.environ, _clean_env(HOSTNAME="TestBox.example.net"), clear=True
                ),
                patch.dict(sys.modules, {"hermes_constants": None}),
                patch("pathlib.Path.home", return_value=Path(td)),
            ):
                self.assertEqual(oracle_plugin.get_host_id(), "testbox")
                self.assertEqual(ss.get_host_id(), "testbox")
                self.assertEqual(oracle_plugin._active_profile_name(), "")

    def test_named_profile_gets_a_suffixed_id(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            prof = root / "profiles" / "work"
            prof.mkdir(parents=True)
            with (
                patch.dict(
                    os.environ,
                    _clean_env(HOSTNAME="TestBox", HERMES_HOME=str(prof)),
                    clear=True,
                ),
                patch.dict(sys.modules, {"hermes_constants": None}),
                patch("pathlib.Path.home", return_value=root),
            ):
                self.assertEqual(oracle_plugin._active_profile_name(), "work")
                self.assertEqual(oracle_plugin._bare_host_id(), "testbox")
                self.assertEqual(oracle_plugin.get_host_id(), "testbox-work")
                self.assertEqual(ss.get_host_id(), "testbox-work")

    def test_explicit_host_id_is_verbatim_under_a_profile(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            prof = root / "profiles" / "work"
            prof.mkdir(parents=True)
            with (
                patch.dict(
                    os.environ,
                    _clean_env(
                        HOSTNAME="Other", HERMES_HOST_ID="Box-1", HERMES_HOME=str(prof)
                    ),
                    clear=True,
                ),
                patch.dict(sys.modules, {"hermes_constants": None}),
                patch("pathlib.Path.home", return_value=root),
            ):
                self.assertEqual(oracle_plugin.get_host_id(), "Box-1")
                self.assertEqual(ss.get_host_id(), "Box-1")

    def test_hermes_constants_names_the_profile(self):
        fake = MagicMock()
        fake.profile_name_for_home.return_value = "work"
        with tempfile.TemporaryDirectory() as td:
            prof = Path(td).resolve() / "profiles" / "work"
            with (
                patch.dict(sys.modules, {"hermes_constants": fake}),
                patch.dict(os.environ, _clean_env(HOSTNAME="testbox"), clear=True),
            ):
                fake.get_hermes_home.return_value = prof
                self.assertEqual(oracle_plugin.get_host_id(), "testbox-work")
                self.assertEqual(ss.get_host_id(), "testbox-work")
        # "default" and an unidentifiable home both keep the bare id.
        for answer in ("default", None):
            fake.profile_name_for_home.return_value = answer
            with (
                patch.dict(sys.modules, {"hermes_constants": fake}),
                patch.dict(os.environ, _clean_env(HOSTNAME="testbox"), clear=True),
            ):
                fake.get_hermes_home.return_value = Path(td)
                self.assertEqual(oracle_plugin.get_host_id(), "testbox")
                self.assertEqual(ss.get_host_id(), "testbox")

    def test_profile_suffix_is_sanitized(self):
        self.assertEqual(
            oracle_plugin._host_id_with_profile("h", "we!rd name"), "h-werdname"
        )
        self.assertEqual(oracle_plugin._host_id_with_profile("h", ""), "h")
        self.assertEqual(ss._host_id_with_profile("h", "w-1_x.y"), "h-w-1_x.y")
        # The suffix can never break the corpus id grammar.
        self.assertTrue(ss.own_skill_rows_binds("h-work", "s"))

    def test_plugin_and_script_definitions_are_identical(self):
        """The four identity functions differ only in their docstring (the
        cross-reference to the other copy); everything else must match."""

        def funcs(path):
            tree = ast.parse(Path(path).read_text(encoding="utf-8"))
            out = {}
            for node in tree.body:
                if isinstance(node, ast.FunctionDef) and node.name in HOST_IDS:
                    body = list(node.body)
                    if (
                        body
                        and isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str)
                    ):
                        body = body[1:]  # drop the docstring
                    out[node.name] = ast.dump(ast.Module(body=body, type_ignores=[]))
            return out

        plugin, script = funcs(REPO / "__init__.py"), funcs(
            REPO / "scripts" / "sync_skills.py"
        )
        self.assertEqual(sorted(plugin), sorted(HOST_IDS))
        self.assertEqual(script, plugin)


class TestIsolatedLifecycle(unittest.TestCase):
    """The decision brief's reproducible cases: with per-profile ids one
    profile can no longer rewrite, archive or prune another profile's rows."""

    def test_case1_symlinked_skill_dir_ingests_under_the_own_id(self):
        # A (default profile) holds the real skill dir; B (named profile) links
        # to it inside its own skills dir. B's ingest writes B's rows under
        # B's id and deletes only B's prefix — never the shared bare-id row.
        p, conn, cur = _provider()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / "home"
            a_real = _write_skill(
                home / ".hermes" / "skills" / "cat" / "dual", body="A copy"
            )
            beta = home / ".hermes" / "profiles" / "beta"
            (beta / "skills" / "cat").mkdir(parents=True)
            _link_in_tmp(beta / "skills" / "cat" / "dual", a_real.parent)
            cur.fetchone.return_value = ("stale-hash", str(a_real), 3)  # A's row exists
            cur.rowcount = 0
            with (
                patch("pathlib.Path.home", return_value=home),
                patch.dict(sys.modules, {"hermes_constants": None}),
                patch.dict(
                    os.environ,
                    _clean_env(HOSTNAME="testhost", HERMES_HOME=str(beta)),
                    clear=True,
                ),
                patch.object(p, "_insert_many", return_value=[]) as ins,
            ):
                p.on_skill_lifecycle("edited", "dual")
                for t in list(p._sync_threads):
                    t.join(5)
            rows = ins.call_args[0][0]
            self.assertTrue(
                all(
                    r["memory_id"].startswith("skill:testhost-beta:dual:c")
                    for r in rows
                )
            )
            self.assertTrue(all(r["metadata"]["host"] == "testhost-beta" for r in rows))
            self.assertTrue(
                all(r["conv_ref"] == "skill:testhost-beta:dual" for r in rows)
            )
            # The delete that precedes the insert is scoped to B's prefix.
            deletes = [c for c in cur.execute.call_args_list if "DELETE" in c[0][0]]
            self.assertEqual(len(deletes), 1)
            self.assertEqual(deletes[0][0][1], {"pfx": "skill:testhost-beta:dual:c%"})

    def test_case1_default_profile_still_writes_the_bare_id(self):
        p, conn, cur = _provider()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            home = root / "home"
            _write_skill(home / ".hermes" / "skills" / "cat" / "dual")
            cur.fetchone.return_value = None
            with (
                patch("pathlib.Path.home", return_value=home),
                patch.dict(sys.modules, {"hermes_constants": None}),
                patch.dict(os.environ, _clean_env(HOSTNAME="testhost"), clear=True),
                patch.object(p, "_insert_many", return_value=[]) as ins,
            ):
                p.on_skill_lifecycle("created", "dual")
                for t in list(p._sync_threads):
                    t.join(5)
            self.assertIsNotNone(ins.call_args)
            rows = ins.call_args[0][0]
            self.assertTrue(
                all(r["memory_id"].startswith("skill:testhost:dual:c") for r in rows)
            )
            self.assertTrue(all(r["metadata"]["host"] == "testhost" for r in rows))

    def _archive_binds(self, p, cur, td, hermes_home=None):
        """Run one archive as the named profile 'beta' and return the SELECT
        and DELETE binds it used."""
        home = Path(td).resolve() / "home"
        beta = home / ".hermes" / "profiles" / "beta"
        beta.mkdir(parents=True)
        cur.fetchall.return_value = []  # no candidate under B's own prefix
        cur.rowcount = 0
        env = _clean_env(HOSTNAME="testhost")
        if hermes_home:
            env["HERMES_HOME"] = str(hermes_home)
        with (
            patch("pathlib.Path.home", return_value=home),
            patch.dict(sys.modules, {"hermes_constants": None}),
            patch.dict(os.environ, env, clear=True),
        ):
            p.on_skill_lifecycle("archived", "dual")
            for t in list(p._sync_threads):
                t.join(5)
        selects = [c for c in cur.execute.call_args_list if "SELECT" in c[0][0]]
        deletes = [c for c in cur.execute.call_args_list if "DELETE" in c[0][0]]
        return selects, deletes

    def test_cases234_archive_only_queries_the_own_prefix(self):
        # Cases 2 (legacy row), 3 (no rewrite) and 4 (two links to one outside
        # dir) all hinge on the archive finding rows by the acting profile's
        # own id. Under the bare id shared by two profiles, B's archive could
        # reach A's row; under B's own id the query cannot see it at all.
        p, conn, cur = _provider()
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve() / "home"
            beta = home / ".hermes" / "profiles" / "beta"
            selects, deletes = self._archive_binds(p, cur, td, hermes_home=beta)
            self.assertEqual(len(selects), 1)
            binds = selects[0][0][1]
            self.assertEqual(binds["own"], "skill:testhost-beta:%")
            self.assertEqual(binds["c0"], "skill:testhost-beta:dual:c0")
            self.assertNotIn("skill:testhost:", binds["own"])
            # No candidate under B's prefix: the fallback delete still runs,
            # but only over B's own rows — never over the bare-id corpus.
            self.assertEqual(len(deletes), 1)
            self.assertEqual(deletes[0][0][1], {"pfx": "skill:testhost-beta:dual:c%"})

    def test_writer_runs_with_the_scheduling_profiles_host_id(self):
        p, conn, cur = _provider()
        seen = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            prof = root / "profiles" / "work"
            prof.mkdir(parents=True)
            with (
                patch("pathlib.Path.home", return_value=root),
                patch.dict(sys.modules, {"hermes_constants": None}),
                patch.dict(
                    os.environ,
                    _clean_env(HOSTNAME="testhost", HERMES_HOME=str(prof)),
                    clear=True,
                ),
                patch.object(
                    p, "_start_sync_thread", side_effect=lambda t: (t.run(), True)[1]
                ),
                patch.object(
                    p,
                    "_skill_ingest_once",
                    side_effect=lambda n, r, h, s=(): seen.append(h),
                ),
            ):
                p.on_skill_lifecycle("edited", "sk")
        self.assertEqual(seen, ["testhost-work"])

    def test_coalesced_event_reruns_with_the_latest_host_id(self):
        # The pending tuple carries the scheduling session's host id: while a
        # writer is busy, a second event from another profile re-runs with the
        # second profile's id, not the first's.
        p, conn, cur = _provider()
        gate, entered = threading.Event(), threading.Event()
        calls = []

        def slow(name, roots, host_id, sessions=()):
            calls.append(host_id)
            entered.set()
            if len(calls) == 1:
                gate.wait(5)

        with patch.object(p, "_skill_ingest_once", side_effect=slow):
            p._schedule_skill_lifecycle("sk", "ingest", [], "host-a")
            self.assertTrue(entered.wait(5))
            p._schedule_skill_lifecycle("sk", "ingest", [], "host-b")  # coalesced
            gate.set()
            for t in list(p._sync_threads):
                t.join(5)
        self.assertEqual(calls, ["host-a", "host-b"])
        self.assertNotIn(p._lifecycle_key("sk"), oracle_plugin._LIFECYCLE_IN_FLIGHT)
        self.assertNotIn(p._lifecycle_key("sk"), oracle_plugin._LIFECYCLE_PENDING)


class TestMirrorKeepsBareHostId(unittest.TestCase):
    def test_add_tags_the_bare_id_under_a_named_profile(self):
        p, conn, cur = _provider()
        p._insert = MagicMock()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            prof = root / "profiles" / "work"
            prof.mkdir(parents=True)
            with (
                patch("pathlib.Path.home", return_value=root),
                patch.dict(sys.modules, {"hermes_constants": None}),
                patch.dict(
                    os.environ,
                    _clean_env(HOSTNAME="testhost", HERMES_HOME=str(prof)),
                    clear=True,
                ),
            ):
                p.on_memory_write("add", "memory", "likes tea", {"tool_name": "memory"})
        # Written by the background writer (#64), outside the profile's
        # environment: the host id is the one read when the hook was called.
        p._write_queue.join()
        p._write_stop.set()
        kw = p._insert.call_args.kwargs
        self.assertEqual(kw["metadata"]["kind"], "builtin")
        self.assertEqual(kw["metadata"]["host"], "testhost")  # bare, not testhost-work

    def test_delete_mirror_binds_the_bare_id_under_a_named_profile(self):
        p, conn, cur = _provider()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            prof = root / "profiles" / "work"
            prof.mkdir(parents=True)
            with (
                patch("pathlib.Path.home", return_value=root),
                patch.dict(sys.modules, {"hermes_constants": None}),
                patch.dict(
                    os.environ,
                    _clean_env(HOSTNAME="testhost", HERMES_HOME=str(prof)),
                    clear=True,
                ),
            ):
                _n = p._delete_memory_mirror("memory", "old entry")
        sql, binds = cur.execute.call_args[0]
        self.assertIn("md\\_%", sql)
        self.assertEqual(binds["host"], "testhost")


class TestRelabelPlans(unittest.TestCase):
    def _root(self, td, names=("work", "dev")):
        root = Path(td).resolve()
        for n in names:
            (root / "profiles" / n / "skills").mkdir(parents=True)
        return root

    def test_plans_match_get_host_id_under_the_profile_context(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._root(td, names=("work",))
            prof = root / "profiles" / "work"
            with (
                patch.dict(sys.modules, {"hermes_constants": None}),
                patch.dict(
                    os.environ,
                    _clean_env(HOSTNAME="testhost", HERMES_HOME=str(prof)),
                    clear=True,
                ),
                patch("pathlib.Path.home", return_value=root),
            ):
                plans = ss.build_relabel_plans(["work"])
                self.assertEqual(plans[0]["new_host"], oracle_plugin.get_host_id())
                self.assertEqual(plans[0]["new_host"], "testhost-work")
                self.assertEqual(plans[0]["old_host"], "testhost")
                self.assertEqual(plans[0]["roots"], [prof / "skills"])

    def test_explicit_host_id_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            _root = self._root(td, names=("work",))
            with patch.dict(
                os.environ,
                _clean_env(HOSTNAME="testhost", HERMES_HOST_ID="Box-1"),
                clear=True,
            ):
                with self.assertRaises(RuntimeError):
                    ss.build_relabel_plans(["work"])

    def test_duplicate_names_are_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._root(td, names=("work",))
            with (
                patch.dict(sys.modules, {"hermes_constants": None}),
                patch.dict(
                    os.environ,
                    _clean_env(HOSTNAME="testhost", HERMES_HOME=str(root)),
                    clear=True,
                ),
            ):
                with self.assertRaises(RuntimeError):
                    ss.build_relabel_plans(["work", "work"])

    def test_invalid_and_missing_profiles(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._root(td, names=("work",))
            with (
                patch.dict(sys.modules, {"hermes_constants": None}),
                patch.dict(
                    os.environ,
                    _clean_env(HOSTNAME="testhost", HERMES_HOME=str(root)),
                    clear=True,
                ),
            ):
                with self.assertRaises(ValueError):
                    ss.profile_own_roots("Work")  # uppercase is not a Hermes profile id
                with self.assertRaises(ValueError):
                    ss.profile_own_roots("")
                with self.assertRaises(FileNotFoundError):
                    ss.profile_own_roots("ghost")

    def test_symlinked_skills_dir_stays_lexical(self):
        # A profile whose skills dir links elsewhere keeps the lexical root:
        # resolving would claim the other profile's rows (case 1).
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            real = root / "elsewhere" / "skills"
            real.mkdir(parents=True)
            beta = root / "profiles" / "beta"
            beta.mkdir(parents=True)
            _link_in_tmp(beta / "skills", real)
            with (
                patch.dict(sys.modules, {"hermes_constants": None}),
                patch.dict(
                    os.environ,
                    _clean_env(HOSTNAME="testhost", HERMES_HOME=str(root)),
                    clear=True,
                ),
            ):
                roots = ss.profile_own_roots("beta")
            self.assertEqual(
                roots, [beta / "skills"]
            )  # lexical, not resolved to <real>
            self.assertTrue(roots[0].is_symlink())


class TestRelabelProfileRows(unittest.TestCase):
    def _plans(self, td):
        root = Path(td).resolve()
        work = root / "profiles" / "work" / "skills"
        dev = root / "profiles" / "dev" / "skills"
        work.mkdir(parents=True)
        dev.mkdir(parents=True)
        return [
            {
                "profile": "work",
                "old_host": "testhost",
                "new_host": "testhost-work",
                "roots": [work],
            },
            {
                "profile": "dev",
                "old_host": "testhost",
                "new_host": "testhost-dev",
                "roots": [dev],
            },
        ], root

    def _conn(self, fetchall_results, rowcount=None):
        conn = MagicMock()
        cur = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        cur.fetchall.side_effect = list(fetchall_results)
        cur.rowcount = rowcount
        return conn, cur

    def _rows(self, root, home=None):
        work = root / "profiles" / "work" / "skills"
        shared = (home if home is not None else root) / ".agents" / "skills"
        outside = Path("/outside/tree")
        return [
            (
                "skill:testhost:alpha:c0",
                "skill:testhost:alpha",
                str(work / "alpha" / "SKILL.md"),
            ),
            (
                "skill:testhost:alpha:c1",
                "skill:testhost:alpha",
                str(work / "alpha" / "SKILL.md"),
            ),
            (
                "skill:testhost:beta:c0",
                "skill:testhost:beta",
                str(shared / "beta" / "SKILL.md"),
            ),
            (
                "skill:testhost:gamma:c0",
                "skill:testhost:gamma",
                str(outside / "gamma" / "SKILL.md"),
            ),
            ("skill:testhost:delta:c0", "skill:testhost:delta", None),
        ]

    def test_dry_run_moves_only_rows_under_a_profile_root(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve() / "home"
            home.mkdir()
            plans, root = self._plans(td)
            # fetchall order: taken ids per plan, then the rows of the old host.
            conn, cur = self._conn([[], [], self._rows(root, home)])
            with patch("pathlib.Path.home", return_value=home):
                rep = ss.relabel_profile_rows(conn, "T", plans, dry_run=True)
            self.assertEqual(rep["moved_rows"], 2)
            self.assertEqual(rep["moved_skills"], {"work": ["alpha"]})
            self.assertEqual(rep["left_rows"], 3)
            self.assertEqual(
                rep["left_by_reason"],
                {"shared_root": 1, "outside_roots": 1, "no_path": 1},
            )
            self.assertEqual(
                {e["reason"] for e in rep["left_examples"]},
                {"shared_root", "outside_roots", "no_path"},
            )
            cur.executemany.assert_not_called()
            conn.commit.assert_not_called()

    def test_apply_updates_ids_refs_and_host(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve() / "home"
            home.mkdir()
            plans, root = self._plans(td)
            conn, cur = self._conn([[], [], self._rows(root, home)], rowcount=2)
            with patch("pathlib.Path.home", return_value=home):
                rep = ss.relabel_profile_rows(conn, "T", plans, dry_run=False)
            self.assertEqual(rep["moved_rows"], 2)
            sql, plan = cur.executemany.call_args[0]
            self.assertIn("SET '$.host' = :host", sql)
            self.assertIn("WHERE memory_id = :old_id AND role = 'skill'", sql)
            by_old = {r["old_id"]: r for r in plan}
            self.assertEqual(
                set(by_old), {"skill:testhost:alpha:c0", "skill:testhost:alpha:c1"}
            )
            self.assertEqual(
                by_old["skill:testhost:alpha:c0"]["new_id"],
                "skill:testhost-work:alpha:c0",
            )
            self.assertEqual(
                by_old["skill:testhost:alpha:c1"]["new_id"],
                "skill:testhost-work:alpha:c1",
            )
            self.assertEqual(
                by_old["skill:testhost:alpha:c0"]["new_ref"],
                "skill:testhost-work:alpha",
            )
            self.assertEqual(by_old["skill:testhost:alpha:c0"]["host"], "testhost-work")
            conn.commit.assert_called_once()

    def test_rowcount_mismatch_rolls_back(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve() / "home"
            home.mkdir()
            plans, root = self._plans(td)
            conn, cur = self._conn([[], [], self._rows(root, home)], rowcount=1)
            with patch("pathlib.Path.home", return_value=home):
                with self.assertRaises(RuntimeError):
                    ss.relabel_profile_rows(conn, "T", plans, dry_run=False)
            conn.rollback.assert_called_once()
            conn.commit.assert_not_called()

    def test_collision_is_reported_and_left_alone(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td).resolve() / "home"
            home.mkdir()
            plans, root = self._plans(td)
            # The profile already synced after the upgrade: c0 exists under the
            # target id, so only c1 can move.
            conn, cur = self._conn(
                [[("skill:testhost-work:alpha:c0",)], [], self._rows(root, home)],
                rowcount=1,
            )
            with patch("pathlib.Path.home", return_value=home):
                rep = ss.relabel_profile_rows(conn, "T", plans, dry_run=False)
            self.assertEqual(
                rep["collisions"],
                [
                    {
                        "memory_id": "skill:testhost:alpha:c0",
                        "target": "skill:testhost-work:alpha:c0",
                    }
                ],
            )
            self.assertEqual(rep["moved_rows"], 1)
            _, plan = cur.executemany.call_args[0]
            self.assertEqual([r["old_id"] for r in plan], ["skill:testhost:alpha:c1"])

    def test_ambiguous_row_is_reported(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            shared_dir = root / "both"
            shared_dir.mkdir(parents=True)
            plans = [
                {
                    "profile": "work",
                    "old_host": "testhost",
                    "new_host": "testhost-work",
                    "roots": [shared_dir],
                },
                {
                    "profile": "dev",
                    "old_host": "testhost",
                    "new_host": "testhost-dev",
                    "roots": [shared_dir],
                },
            ]
            conn, cur = self._conn(
                [
                    [],
                    [],
                    [
                        (
                            "skill:testhost:x:c0",
                            "skill:testhost:x",
                            str(shared_dir / "x" / "SKILL.md"),
                        )
                    ],
                ]
            )
            rep = ss.relabel_profile_rows(conn, "T", plans, dry_run=True)
            self.assertEqual(
                rep["ambiguous"],
                [{"memory_id": "skill:testhost:x:c0", "profiles": ["dev", "work"]}],
            )
            self.assertEqual(rep["moved_rows"], 0)
            self.assertEqual(rep["left_rows"], 1)

    def test_invalid_host_in_plan_raises(self):
        conn, cur = self._conn([])
        with self.assertRaises(ValueError):
            ss.relabel_profile_rows(
                conn,
                "T",
                [{"profile": "w", "old_host": "a:b", "new_host": "a-b", "roots": []}],
                dry_run=True,
            )

    def test_symlinked_skills_dir_claims_only_in_root_link_paths(self):
        # Case 1 shape: B's skills dir links to A's real dir. A row stored
        # under A's real path stays under the bare id; a row stored under B's
        # in-root link path (what B's lifecycle ingest writes) moves to B.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            a_real = root / "home" / ".hermes" / "skills"
            a_real.mkdir(parents=True)
            beta = root / "home" / ".hermes" / "profiles" / "beta"
            beta.mkdir(parents=True)
            _link_in_tmp(beta / "skills", a_real)
            plans = [
                {
                    "profile": "beta",
                    "old_host": "testhost",
                    "new_host": "testhost-beta",
                    "roots": [beta / "skills"],
                }
            ]
            rows = [
                (
                    "skill:testhost:a:c0",
                    "skill:testhost:a",
                    str(a_real / "a" / "SKILL.md"),
                ),
                (
                    "skill:testhost:b:c0",
                    "skill:testhost:b",
                    str(beta / "skills" / "b" / "SKILL.md"),
                ),
            ]
            conn, cur = self._conn([[], rows])
            rep = ss.relabel_profile_rows(conn, "T", plans, dry_run=True)
            self.assertEqual(rep["moved_skills"], {"beta": ["b"]})
            self.assertEqual(rep["left_by_reason"], {"outside_roots": 1})


class _FakeTable:
    """The skill rows of a memory table, held in memory, answering the
    statements the relabel sends: the two prefix SELECTs, the UPDATE of a
    move and the DELETE of a superseded row. A write changes the rows only
    when its own conditions hold, and rollback() restores the last commit,
    so a test reads which rows are left instead of counting calls.

    *rows* is a sequence of (memory_id, stored path, total_chunks)."""

    def __init__(self, rows):
        self.rows = {
            mid: {
                "conv_ref": mid.rsplit(":c", 1)[0],
                "path": path,
                "total": total,
                "host": mid.split(":")[1],
            }
            for mid, path, total in rows
        }
        self._committed = {k: dict(v) for k, v in self.rows.items()}
        self.statements = []  # (sql, binds) in the order sent
        self.commits = 0
        self.rollbacks = 0
        self.before_write = (
            {}
        )  # "UPDATE" / "DELETE" -> callable run just before that statement
        self.rowcount = None
        self._result = []

    # -- what a test reads -------------------------------------------------
    def ids(self):
        return sorted(self.rows)

    def writes(self):
        return [
            sql
            for sql, _ in self.statements
            if not sql.lstrip().upper().startswith("SELECT")
        ]

    def sent(self, word):
        return [
            (sql, binds)
            for sql, binds in self.statements
            if sql.lstrip().upper().startswith(word)
        ]

    # -- the connection the relabel is given --------------------------------
    def conn(self):
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = self
        conn.commit.side_effect = self._commit
        conn.rollback.side_effect = self._rollback
        return conn

    def _commit(self):
        self.commits += 1
        self._committed = {k: dict(v) for k, v in self.rows.items()}

    def _rollback(self):
        self.rollbacks += 1
        self.rows = {k: dict(v) for k, v in self._committed.items()}

    @staticmethod
    def _prefix(like):
        assert like.endswith("%"), like
        return like[:-1].replace("\\_", "_").replace("\\%", "%").replace("\\\\", "\\")

    @staticmethod
    def _check_binds(sql, binds):
        """What the driver does with named binds: a value whose name is not a
        placeholder of the statement is refused (DPY-4008), and so is a
        placeholder without a value (DPY-4010)."""
        named = set(
            re.findall(r"(?<![:\w]):([A-Za-z_]\w*)", re.sub(r"'[^']*'", "''", sql))
        )
        if set(binds) != named:
            raise ValueError(
                f"binds {sorted(binds)} do not match the placeholders {sorted(named)}"
            )

    def execute(self, sql, binds=None):
        self._check_binds(sql, binds or {})
        self.statements.append((sql, binds))
        head = sql.lstrip().upper()
        assert head.startswith(
            "SELECT"
        ), f"single-row write the fake does not know: {sql}"
        assert "role = 'skill'" in sql and "memory_id LIKE :pfx ESCAPE" in sql, sql
        hits = [
            (mid, r)
            for mid, r in sorted(self.rows.items())
            if mid.startswith(self._prefix(binds["pfx"]))
        ]
        if "conv_ref" in sql:
            self._result = [(mid, r["conv_ref"], r["path"]) for mid, r in hits]
        elif "total_chunks" in sql:
            self._result = [
                (mid, None if r["total"] is None else str(r["total"]))
                for mid, r in hits
            ]
        else:
            self._result = [(mid,) for mid, r in hits]

    def fetchall(self):
        out, self._result = self._result, []
        return out

    def executemany(self, sql, binds):
        head = sql.lstrip().upper()
        kind = (
            "UPDATE"
            if head.startswith("UPDATE")
            else "DELETE" if head.startswith("DELETE") else None
        )
        assert kind, sql
        for b in binds:
            self._check_binds(sql, b)
        hook = self.before_write.get(kind)
        if hook:
            hook()
        self.statements.append((sql, list(binds)))
        n = 0
        for b in binds:
            row = self.rows.get(b["old_id"])
            if row is None:
                continue
            if kind == "UPDATE":
                del self.rows[b["old_id"]]
                self.rows[b["new_id"]] = dict(
                    row, conv_ref=b["new_ref"], host=b["host"]
                )
            else:
                # The conditions of the DELETE (pinned as text in
                # test_delete_statement_and_binds): the stored path is still
                # the one that was judged, and the target copy is still there.
                if row["path"] != b["path"] or b["target"] not in self.rows:
                    continue
                del self.rows[b["old_id"]]
            n += 1
        self.rowcount = n


class TestDropSuperseded(unittest.TestCase):
    """#68: --drop-superseded removes the bare-id copy of a skill that the
    named profile already stores whole under its own id. The skill is the
    unit; without the flag the relabel does what it did, plus a hint."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name).resolve()
        self.work = self.root / "profiles" / "work" / "skills"
        self.work2 = self.root / "profiles" / "work2" / "skills"
        self.default = self.root / "skills"
        home = self.root / "home"
        home.mkdir()
        p = patch("pathlib.Path.home", return_value=home)
        p.start()
        self.addCleanup(p.stop)

    def plan(self, profile="work"):
        return {
            "profile": profile,
            "old_host": "testhost",
            "new_host": f"testhost-{profile}",
            "roots": [self.root / "profiles" / profile / "skills"],
        }

    @staticmethod
    def copy(host, name, where, chunks, total="full"):
        """Rows of one stored copy: *chunks* indexes; total_chunks is the
        number of rows ("full"), or the given value on every row."""
        chunks = list(chunks)
        n = len(chunks) if total == "full" else total
        return [
            (f"skill:{host}:{name}:c{i}", str(where / name / "SKILL.md"), n)
            for i in chunks
        ]

    def run_relabel(self, table, profiles=("work",), **kw):
        return ss.relabel_profile_rows(
            table.conn(), "T", [self.plan(p) for p in profiles], **kw
        )

    # -- without the flag ----------------------------------------------------

    def test_collision_without_the_flag_changes_nothing_but_the_hint(self):
        # The issue's "How to see it".
        t = _FakeTable(
            self.copy("testhost-work", "dual", self.work, [0])
            + self.copy("testhost", "dual", self.work, [0])
        )
        before = t.ids()
        rep = self.run_relabel(t, dry_run=False)
        hint = rep.pop("hint")
        self.assertEqual(
            rep,
            {
                "dry_run": False,
                "moved_rows": 0,
                "moved_skills": {},
                "collisions": [
                    {
                        "memory_id": "skill:testhost:dual:c0",
                        "target": "skill:testhost-work:dual:c0",
                    }
                ],
                "ambiguous": [],
                "left_rows": 1,
                "left_by_reason": {},
                "left_examples": [],
            },
        )
        self.assertIn("--drop-superseded", hint)
        self.assertIn("--apply", hint)
        self.assertIn("collision", hint.lower())
        self.assertEqual(t.ids(), before)
        self.assertEqual(t.writes(), [])
        self.assertEqual((t.commits, t.rollbacks), (0, 0))
        # The statements are the ones the relabel sent before the flag existed.
        self.assertFalse(any("total_chunks" in sql for sql, _ in t.statements))

    def test_no_collision_no_hint_and_the_report_keeps_its_shape(self):
        t = _FakeTable(self.copy("testhost", "alpha", self.work, [0, 1]))
        rep = self.run_relabel(t, dry_run=False)
        self.assertEqual(
            sorted(rep),
            [
                "ambiguous",
                "collisions",
                "dry_run",
                "left_by_reason",
                "left_examples",
                "left_rows",
                "moved_rows",
                "moved_skills",
            ],
        )
        self.assertEqual(
            t.ids(), ["skill:testhost-work:alpha:c0", "skill:testhost-work:alpha:c1"]
        )

    def test_without_the_flag_a_partly_taken_skill_still_moves_its_free_chunks(self):
        # Today's row-by-row rule, kept as it is without the flag.
        t = _FakeTable(
            self.copy("testhost-work", "alpha", self.work, [0], total=3)
            + self.copy("testhost", "alpha", self.work, [0, 1])
        )
        rep = self.run_relabel(t, dry_run=False)
        self.assertEqual(rep["moved_rows"], 1)
        self.assertEqual(
            [c["memory_id"] for c in rep["collisions"]], ["skill:testhost:alpha:c0"]
        )
        self.assertIn("skill:testhost:alpha:c0", t.ids())
        self.assertIn("skill:testhost-work:alpha:c1", t.ids())

    # -- with the flag ---------------------------------------------------------

    def _mixed_table(self):
        return _FakeTable(
            # alpha: stored by the profile under both ids -> the bare-id copy goes
            self.copy("testhost-work", "alpha", self.work, [0, 1])
            + self.copy("testhost", "alpha", self.work, [0, 1])
            # beta: only under the bare id -> moves, as before
            + self.copy("testhost", "beta", self.work, [0])
            # gamma: the default profile's own skill of a name the profile also has
            + self.copy("testhost-work", "gamma", self.work, [0])
            + self.copy("testhost", "gamma", self.default, [0])
            # delta: a sibling profile whose name starts with this one's
            + self.copy("testhost-work2", "delta", self.work2, [0])
            + self.copy("testhost", "delta", self.work2, [0])
            # another host's copy and a host-less legacy row of the same name
            + self.copy("otherhost", "alpha", self.work, [0, 1])
            + [("skill:alpha:c0", str(self.work / "alpha" / "SKILL.md"), 1)]
        )

    def test_flag_deletes_the_superseded_skill_and_nothing_else(self):
        t = self._mixed_table()
        before = set(t.ids())
        rep = self.run_relabel(t, dry_run=False, drop_superseded=True)
        gone = {
            "skill:testhost:alpha:c0",
            "skill:testhost:alpha:c1",
            "skill:testhost:beta:c0",
        }
        self.assertEqual(
            set(t.ids()), (before - gone) | {"skill:testhost-work:beta:c0"}
        )
        self.assertEqual(
            rep["dropped"], ["skill:testhost:alpha:c0", "skill:testhost:alpha:c1"]
        )
        self.assertEqual(rep["dropped_rows"], 2)
        self.assertEqual(rep["dropped_skills"], {"work": ["alpha"]})
        self.assertEqual(rep["not_dropped"], [])
        self.assertTrue(rep["drop_superseded"])
        self.assertEqual(rep["moved_rows"], 1)
        self.assertEqual(rep["moved_skills"], {"work": ["beta"]})
        self.assertEqual(rep["collisions"], [])
        self.assertEqual(
            rep["left_rows"], 2
        )  # gamma (default profile) and delta (sibling)
        self.assertEqual(rep["left_by_reason"], {"outside_roots": 2})
        self.assertEqual((t.commits, t.rollbacks), (1, 0))
        self.assertEqual(len(t.sent("UPDATE")), 1)
        self.assertEqual(len(t.sent("DELETE")), 1)

    def test_dry_run_with_the_flag_sends_no_write_statement(self):
        t = self._mixed_table()
        before = t.ids()
        for kw in ({}, {"dry_run": True}):
            rep = self.run_relabel(t, drop_superseded=True, **kw)
            self.assertTrue(rep["dry_run"])
            self.assertEqual(
                rep["dropped"], ["skill:testhost:alpha:c0", "skill:testhost:alpha:c1"]
            )
            self.assertEqual(rep["dropped_rows"], 2)
            self.assertEqual(rep["moved_rows"], 1)
            self.assertIn("--apply", rep["hint"])
        self.assertEqual(t.ids(), before)
        self.assertEqual(t.writes(), [])
        self.assertTrue(
            all(sql.lstrip().upper().startswith("SELECT") for sql, _ in t.statements)
        )
        self.assertEqual((t.commits, t.rollbacks), (0, 0))

    def test_delete_statement_and_binds(self):
        t = _FakeTable(
            self.copy("testhost-work", "alpha", self.work, [0, 1])
            + self.copy("testhost", "alpha", self.work, [0, 1, 2])
        )
        self.run_relabel(t, dry_run=False, drop_superseded=True)
        ((sql, binds),) = t.sent("DELETE")
        flat = " ".join(sql.split())
        self.assertEqual(
            flat,
            "DELETE FROM T b WHERE b.memory_id = :old_id AND b.role = 'skill' "
            "AND json_value(b.metadata, '$.path') = :path "
            "AND EXISTS (SELECT 1 FROM T t WHERE t.memory_id = :target AND t.role = 'skill')",
        )
        path = str(self.work / "alpha" / "SKILL.md")
        self.assertEqual(
            binds,
            [
                {
                    "old_id": f"skill:testhost:alpha:c{i}",
                    "path": path,
                    "target": "skill:testhost-work:alpha:c0",
                }
                for i in (0, 1, 2)
            ],
        )

    def test_binds_of_the_update_are_its_placeholders(self):
        # A bind the statement does not name is refused by the driver: with
        # one, --apply failed on every database before it wrote a row.
        t = _FakeTable(self.copy("testhost", "alpha", self.work, [0, 1]))
        self.run_relabel(t, dry_run=False)
        ((sql, binds),) = t.sent("UPDATE")
        self.assertEqual(
            [sorted(b) for b in binds], [["host", "new_id", "new_ref", "old_id"]] * 2
        )
        for name in ("host", "new_id", "new_ref", "old_id"):
            self.assertIn(f":{name}", sql)

    def test_only_drops_and_no_move_is_still_written(self):
        t = _FakeTable(
            self.copy("testhost-work", "alpha", self.work, [0])
            + self.copy("testhost", "alpha", self.work, [0])
        )
        rep = self.run_relabel(t, dry_run=False, drop_superseded=True)
        self.assertEqual(t.ids(), ["skill:testhost-work:alpha:c0"])
        self.assertEqual(
            (rep["moved_rows"], rep["dropped_rows"], rep["left_rows"]), (0, 1, 0)
        )
        self.assertEqual(t.sent("UPDATE"), [])
        self.assertEqual(t.commits, 1)

    def test_default_profiles_copy_of_the_same_name_survives(self):
        # The bare-id row is stored from the default profile's skills dir; the
        # named profile has a skill of that name under its own id.
        t = _FakeTable(
            self.copy("testhost-work", "dual", self.work, [0, 1])
            + self.copy("testhost", "dual", self.default, [0, 1])
        )
        before = t.ids()
        rep = self.run_relabel(t, dry_run=False, drop_superseded=True)
        self.assertEqual(t.ids(), before)
        self.assertEqual(t.writes(), [])
        self.assertEqual(rep["dropped"], [])
        self.assertEqual(rep["left_by_reason"], {"outside_roots": 2})

    def test_row_from_another_profiles_dir_survives(self):
        # 'dev' stored the bare-id row; the relabel runs for 'work' only, and
        # 'work' has a skill of that name.
        dev = self.root / "profiles" / "dev" / "skills"
        t = _FakeTable(
            self.copy("testhost-work", "dual", self.work, [0])
            + self.copy("testhost", "dual", dev, [0])
        )
        before = t.ids()
        rep = self.run_relabel(t, dry_run=False, drop_superseded=True)
        self.assertEqual(t.ids(), before)
        self.assertEqual(rep["dropped"], [])

    def test_sibling_profile_with_a_prefix_name_is_untouched(self):
        rows = (
            self.copy("testhost-work", "alpha", self.work, [0])
            + self.copy("testhost", "alpha", self.work, [0])
            + self.copy("testhost-work2", "beta", self.work2, [0])
            + self.copy("testhost", "beta", self.work2, [0])
            # 'work2' has gamma under its own id; 'work' only under the bare id
            + self.copy("testhost-work2", "gamma", self.work2, [0])
            + self.copy("testhost", "gamma", self.work, [0])
        )
        t = _FakeTable(rows)
        rep = self.run_relabel(
            t, profiles=("work",), dry_run=False, drop_superseded=True
        )
        self.assertEqual(rep["dropped"], ["skill:testhost:alpha:c0"])
        # work2's target is not work's: gamma moves, it does not collide.
        self.assertEqual(rep["moved_skills"], {"work": ["gamma"]})
        self.assertEqual(
            t.ids(),
            sorted(
                [
                    "skill:testhost-work:alpha:c0",
                    "skill:testhost-work:gamma:c0",
                    "skill:testhost-work2:beta:c0",
                    "skill:testhost:beta:c0",
                    "skill:testhost-work2:gamma:c0",
                ]
            ),
        )
        # And the other way round: a run for 'work2' leaves 'work' rows alone.
        t = _FakeTable(rows)
        rep = self.run_relabel(
            t, profiles=("work2",), dry_run=False, drop_superseded=True
        )
        self.assertEqual(rep["dropped"], ["skill:testhost:beta:c0"])
        self.assertEqual(rep["moved_rows"], 0)
        self.assertIn("skill:testhost:alpha:c0", t.ids())
        self.assertIn("skill:testhost:gamma:c0", t.ids())

    def test_two_profiles_in_one_run(self):
        dev = self.root / "profiles" / "dev" / "skills"
        t = _FakeTable(
            self.copy("testhost-work", "alpha", self.work, [0])
            + self.copy("testhost", "alpha", self.work, [0])
            + self.copy("testhost-dev", "beta", dev, [0, 1])
            + self.copy("testhost", "beta", dev, [0])
            # 'dev' has gamma whole; the bare-id gamma is stored from work's dir and work has none
            + self.copy("testhost-dev", "gamma", dev, [0])
            + self.copy("testhost", "gamma", self.work, [0])
        )
        rep = self.run_relabel(
            t, profiles=("work", "dev"), dry_run=False, drop_superseded=True
        )
        self.assertEqual(rep["dropped_skills"], {"dev": ["beta"], "work": ["alpha"]})
        self.assertEqual(
            sorted(rep["dropped"]),
            ["skill:testhost:alpha:c0", "skill:testhost:beta:c0"],
        )
        self.assertEqual(rep["moved_skills"], {"work": ["gamma"]})
        self.assertEqual(
            t.ids(),
            sorted(
                [
                    "skill:testhost-work:alpha:c0",
                    "skill:testhost-dev:beta:c0",
                    "skill:testhost-dev:beta:c1",
                    "skill:testhost-dev:gamma:c0",
                    "skill:testhost-work:gamma:c0",
                ]
            ),
        )

    # -- the skill is the unit -------------------------------------------------

    def _unit(self, target, bare):
        t = _FakeTable(target + bare)
        before = t.ids()
        rep = self.run_relabel(t, dry_run=False, drop_superseded=True)
        return t, before, rep

    def test_whole_target_with_fewer_chunks_supersedes_every_bare_chunk(self):
        bare = self.copy("testhost", "alpha", self.work, [0, 1, 2, 3])
        t, before, rep = self._unit(
            self.copy("testhost-work", "alpha", self.work, [0, 1]), bare
        )
        self.assertEqual(rep["dropped"], [r[0] for r in bare])
        self.assertEqual(
            rep["moved_rows"], 0
        )  # c2 and c3 are not moved onto the newer copy
        self.assertEqual(
            t.ids(), ["skill:testhost-work:alpha:c0", "skill:testhost-work:alpha:c1"]
        )

    def test_whole_target_with_more_chunks_supersedes_the_bare_copy(self):
        bare = self.copy("testhost", "alpha", self.work, [0, 1])
        t, before, rep = self._unit(
            self.copy("testhost-work", "alpha", self.work, [0, 1, 2, 3]), bare
        )
        self.assertEqual(rep["dropped"], [r[0] for r in bare])
        self.assertEqual(len(t.ids()), 4)

    def test_whole_one_row_document_supersedes_the_bare_copy(self):
        # A document with no body is one row that declares one chunk: whole,
        # unlike a meta row, which declares none.
        bare = self.copy("testhost", "alpha", self.work, [0, 1, 2])
        t, before, rep = self._unit(
            self.copy("testhost-work", "alpha", self.work, [0], total=1), bare
        )
        self.assertEqual(rep["dropped"], [r[0] for r in bare])
        self.assertEqual(t.ids(), ["skill:testhost-work:alpha:c0"])

    def test_bare_chunks_past_the_target_are_superseded_too(self):
        # No bare row shares an index with the target: without the flag both
        # would move onto the target's id as chunks of another version.
        bare = self.copy("testhost", "alpha", self.work, [2, 3], total=4)
        t, before, rep = self._unit(
            self.copy("testhost-work", "alpha", self.work, [0, 1]), bare
        )
        self.assertEqual(rep["dropped"], [r[0] for r in bare])
        self.assertEqual(rep["moved_rows"], 0)

    def test_incomplete_target_keeps_the_whole_bare_skill(self):
        # The target says 3 chunks and holds 2.
        for target in (
            self.copy("testhost-work", "alpha", self.work, [0, 1], total=3),
            self.copy("testhost-work", "alpha", self.work, [0, 2], total=3),
            self.copy(
                "testhost-work", "alpha", self.work, [1, 2], total=3
            ),  # no meta row
            self.copy(
                "testhost-work", "alpha", self.work, [0, 1], total=None
            ),  # two rows, no count
            self.copy("testhost-work", "alpha", self.work, [0, 1], total="x"),
            self.copy("testhost-work", "alpha", self.work, [0], total=2)
            + self.copy(
                "testhost-work", "alpha", self.work, [1], total=3
            ),  # rows disagree
            # c0 and c1 of a two-chunk copy plus a c2 that an earlier relabel
            # without the flag moved there from a three-chunk bare-id copy
            self.copy("testhost-work", "alpha", self.work, [0, 1], total=2)
            + self.copy("testhost-work", "alpha", self.work, [2], total=3),
            self.copy(
                "testhost-work", "alpha", self.work, [3], total=None
            ),  # one row, not the meta row
        ):
            with self.subTest(target=[(r[0], r[2]) for r in target]):
                bare = self.copy("testhost", "alpha", self.work, [0, 1, 2])
                t, before, rep = self._unit(target, bare)
                self.assertEqual(t.ids(), before)  # nothing deleted, nothing moved
                self.assertEqual(t.writes(), [])
                self.assertEqual(rep["dropped"], [])
                self.assertEqual(
                    rep["moved_rows"], 0
                )  # not even the chunk whose target id is free
                self.assertEqual(
                    rep["not_dropped"],
                    [
                        {
                            "profile": "work",
                            "skill": "alpha",
                            "reason": "target_incomplete",
                            "rows": 3,
                        }
                    ],
                )
                self.assertEqual(rep["left_rows"], 3)
                taken = {r[0].replace("testhost-work", "testhost") for r in target}
                self.assertEqual(
                    {c["memory_id"] for c in rep["collisions"]},
                    taken & {r[0] for r in bare},
                )
                self.assertIn("target_incomplete", rep["hint"])

    def test_meta_only_target_does_not_supersede_a_document(self):
        # The profile's own copy is one meta row (a sync in the default mode);
        # the bare-id copy holds the document's chunks.
        bare = self.copy("testhost", "alpha", self.work, [0, 1, 2])
        t, before, rep = self._unit(
            self.copy("testhost-work", "alpha", self.work, [0], total=None), bare
        )
        self.assertEqual(t.ids(), before)
        self.assertEqual(rep["dropped"], [])
        self.assertEqual(rep["moved_rows"], 0)
        self.assertEqual(
            rep["not_dropped"],
            [
                {
                    "profile": "work",
                    "skill": "alpha",
                    "reason": "target_meta_only",
                    "rows": 3,
                }
            ],
        )
        self.assertIn("--mode full", rep["hint"])

    def test_meta_only_target_supersedes_a_meta_only_bare_copy(self):
        for bare_total in (
            None,
            1,
            4,
        ):  # one row either way: no chunk of a document to lose
            with self.subTest(bare_total=bare_total):
                bare = self.copy("testhost", "alpha", self.work, [0], total=bare_total)
                t, before, rep = self._unit(
                    self.copy("testhost-work", "alpha", self.work, [0], total=None),
                    bare,
                )
                self.assertEqual(rep["dropped"], ["skill:testhost:alpha:c0"])
                self.assertEqual(t.ids(), ["skill:testhost-work:alpha:c0"])

    def test_skill_with_bare_rows_from_two_places_is_left_whole(self):
        # c1 of the bare-id skill is not stored from this profile's skills dir:
        # deleting c0 alone would leave half a skill behind.
        bare = self.copy("testhost", "alpha", self.work, [0], total=2) + self.copy(
            "testhost", "alpha", self.default, [1], total=2
        )
        t, before, rep = self._unit(
            self.copy("testhost-work", "alpha", self.work, [0, 1]), bare
        )
        self.assertEqual(t.ids(), before)
        self.assertEqual(t.writes(), [])
        self.assertEqual(
            rep["not_dropped"],
            [{"profile": "work", "skill": "alpha", "reason": "mixed_paths", "rows": 1}],
        )
        self.assertIn("mixed_paths", rep["hint"])

    def test_row_claimed_by_two_profiles_keeps_its_skill(self):
        both = self.root / "both"
        plans = [
            dict(self.plan("work"), roots=[both]),
            dict(self.plan("dev"), roots=[both]),
        ]
        t = _FakeTable(
            self.copy("testhost-work", "alpha", both, [0])
            + self.copy("testhost", "alpha", both, [0])
        )
        before = t.ids()
        rep = ss.relabel_profile_rows(
            t.conn(), "T", plans, dry_run=False, drop_superseded=True
        )
        self.assertEqual(t.ids(), before)
        self.assertEqual(rep["dropped"], [])
        self.assertEqual(len(rep["ambiguous"]), 1)

    # -- one transaction, counted ------------------------------------------------

    def test_delete_count_mismatch_rolls_back_the_moves_too(self):
        t = self._mixed_table()
        before = t.ids()

        def another_writer_replaces_a_row():
            # Between the SELECT and the DELETE the default profile replaced
            # alpha:c1 with its own copy: the stored path is no longer the
            # one that was judged, so the row must stay.
            t.rows["skill:testhost:alpha:c1"]["path"] = str(
                self.default / "alpha" / "SKILL.md"
            )

        t.before_write["DELETE"] = another_writer_replaces_a_row
        with self.assertRaises(RuntimeError) as cm:
            self.run_relabel(t, dry_run=False, drop_superseded=True)
        self.assertIn("deleted 1 rows, planned 2", str(cm.exception))
        self.assertIn("rolled back", str(cm.exception))
        self.assertEqual((t.commits, t.rollbacks), (0, 1))
        self.assertEqual(t.ids(), before)  # the move of beta is undone with it
        self.assertEqual(len(t.sent("UPDATE")), 1)

    def test_delete_count_mismatch_when_the_target_went_away(self):
        t = _FakeTable(
            self.copy("testhost-work", "alpha", self.work, [0])
            + self.copy("testhost", "alpha", self.work, [0])
        )
        t.before_write["DELETE"] = lambda: t.rows.pop("skill:testhost-work:alpha:c0")
        with self.assertRaises(RuntimeError) as cm:
            self.run_relabel(t, dry_run=False, drop_superseded=True)
        self.assertIn("deleted 0 rows, planned 1", str(cm.exception))
        self.assertIn("skill:testhost:alpha:c0", t.ids())
        self.assertEqual((t.commits, t.rollbacks), (0, 1))

    def test_update_count_mismatch_sends_no_delete(self):
        t = self._mixed_table()
        t.before_write["UPDATE"] = lambda: t.rows.pop("skill:testhost:beta:c0")
        with self.assertRaises(RuntimeError) as cm:
            self.run_relabel(t, dry_run=False, drop_superseded=True)
        self.assertIn("updated 0 rows, planned 1", str(cm.exception))
        self.assertEqual(t.sent("DELETE"), [])
        self.assertEqual((t.commits, t.rollbacks), (0, 1))
        self.assertIn("skill:testhost:alpha:c0", t.ids())

    def test_count_error_is_a_runtime_error_of_its_own(self):
        self.assertTrue(issubclass(ss.RelabelCountError, RuntimeError))


class TestRelabelCommandLine(unittest.TestCase):
    """#68: main() with --relabel-profile, against a mocked provider."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.addCleanup(self._td.cleanup)
        self.root = Path(self._td.name).resolve()
        self.work = self.root / "profiles" / "work" / "skills"
        self.work.mkdir(parents=True)

    def rows(self):
        path = str(self.work / "alpha" / "SKILL.md")
        other = str(self.work / "beta" / "SKILL.md")
        return [
            ("skill:testhost-work:alpha:c0", path, 2),
            ("skill:testhost-work:alpha:c1", path, 2),
            ("skill:testhost:alpha:c0", path, 2),
            ("skill:testhost:alpha:c1", path, 2),
            ("skill:testhost:beta:c0", other, 1),
        ]

    def run_main(self, argv, table=None, env=None):
        """main() with *argv*; returns (exit code, stdout, stderr, provider,
        table). The exit code is 0 when main() returns."""
        table = table if table is not None else _FakeTable(self.rows())
        provider = MagicMock()
        provider.is_available.return_value = True
        provider._table = "T"
        provider._pool.acquire.return_value.__enter__.return_value = table.conn()
        plugin = types.SimpleNamespace(
            OracleMemoryProvider=MagicMock(return_value=provider)
        )
        common = ss._load_common()
        out, err = io.StringIO(), io.StringIO()
        code = 0
        environ = _clean_env(HOSTNAME="testhost", HERMES_HOME=str(self.root))
        environ.pop("HERMES_ORACLE_TABLE", None)
        environ.update(env or {})
        with (
            patch.object(sys, "argv", ["sync_skills.py", *argv]),
            patch.object(common, "load_env") as load_env,
            patch.object(common, "load_plugin", return_value=plugin) as load_plugin,
            patch.object(ss.logging, "basicConfig"),
            patch.dict(sys.modules, {"hermes_constants": None}),
            patch.dict(os.environ, environ, clear=True),
            patch("pathlib.Path.home", return_value=self.root / "home"),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            try:
                ss.main()
            except SystemExit as e:
                code = e.code
        self.loaded = (load_env, load_plugin)
        return code, out.getvalue(), err.getvalue(), provider, table

    def test_dry_run_without_apply(self):
        code, out, err, provider, table = self.run_main(["--relabel-profile", "work"])
        self.assertEqual(code, 0)
        rep = json.loads(out)  # stdout is one JSON document
        self.assertTrue(rep["dry_run"])
        self.assertEqual(rep["moved_rows"], 1)
        self.assertEqual(rep["moved_skills"], {"work": ["beta"]})
        self.assertEqual(len(rep["collisions"]), 2)
        self.assertEqual(table.writes(), [])  # no UPDATE, no DELETE
        self.assertEqual((table.commits, table.rollbacks), (0, 0))
        self.assertEqual(len(table.ids()), 5)
        provider.shutdown.assert_called_once()
        provider.initialize.assert_called_once_with("skill-sync")

    def test_apply_writes_the_moves(self):
        code, out, err, provider, table = self.run_main(
            ["--relabel-profile", "work", "--apply"]
        )
        self.assertEqual(code, 0)
        rep = json.loads(out)
        self.assertFalse(rep["dry_run"])
        self.assertEqual(rep["moved_rows"], 1)
        self.assertIn("skill:testhost-work:beta:c0", table.ids())
        self.assertNotIn("skill:testhost:beta:c0", table.ids())
        self.assertIn(
            "skill:testhost:alpha:c0", table.ids()
        )  # the collision stays without the flag
        self.assertEqual(len(table.sent("UPDATE")), 1)
        self.assertEqual(table.sent("DELETE"), [])
        self.assertEqual(table.commits, 1)
        provider.shutdown.assert_called_once()

    def test_dry_run_flag_wins_over_apply(self):
        code, out, err, provider, table = self.run_main(
            ["--relabel-profile", "work", "--apply", "--dry-run"]
        )
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out)["dry_run"])
        self.assertEqual(table.writes(), [])
        self.assertNotIn("Dry run: discovered", out)

    def test_report_shape_and_hint_line(self):
        code, out, err, provider, table = self.run_main(["--relabel-profile", "work"])
        rep = json.loads(out)
        self.assertEqual(
            sorted(rep),
            [
                "ambiguous",
                "collisions",
                "dry_run",
                "hint",
                "left_by_reason",
                "left_examples",
                "left_rows",
                "moved_rows",
                "moved_skills",
            ],
        )
        self.assertEqual(
            rep["collisions"][0],
            {
                "memory_id": "skill:testhost:alpha:c0",
                "target": "skill:testhost-work:alpha:c0",
            },
        )
        self.assertIn("--drop-superseded", rep["hint"])
        # The same hint as one line of text, on stderr: stdout stays JSON.
        lines = [line for line in err.splitlines() if line.startswith("Hint: ")]
        self.assertEqual(lines, ["Hint: " + rep["hint"]])

    def test_no_collision_no_hint_line(self):
        table = _FakeTable([r for r in self.rows() if "testhost-work" not in r[0]])
        code, out, err, provider, table = self.run_main(
            ["--relabel-profile", "work"], table=table
        )
        self.assertEqual(code, 0)
        self.assertNotIn("hint", json.loads(out))
        self.assertNotIn("Hint:", err)

    def test_drop_superseded_dry_run_then_apply(self):
        code, out, err, provider, table = self.run_main(
            ["--relabel-profile", "work", "--drop-superseded"]
        )
        self.assertEqual(code, 0)
        rep = json.loads(out)
        self.assertEqual(
            sorted(rep),
            [
                "ambiguous",
                "collisions",
                "drop_superseded",
                "dropped",
                "dropped_rows",
                "dropped_skills",
                "dry_run",
                "hint",
                "left_by_reason",
                "left_examples",
                "left_rows",
                "moved_rows",
                "moved_skills",
                "not_dropped",
            ],
        )
        self.assertTrue(rep["dry_run"])
        self.assertEqual(
            rep["dropped"], ["skill:testhost:alpha:c0", "skill:testhost:alpha:c1"]
        )
        self.assertEqual(table.writes(), [])
        self.assertEqual(len(table.ids()), 5)
        self.assertIn("Hint: ", err)

        code, out, err, provider, table = self.run_main(
            ["--relabel-profile", "work", "--drop-superseded", "--apply"]
        )
        self.assertEqual(code, 0)
        rep = json.loads(out)
        self.assertFalse(rep["dry_run"])
        self.assertEqual(
            rep["dropped"], ["skill:testhost:alpha:c0", "skill:testhost:alpha:c1"]
        )
        self.assertEqual(
            table.ids(),
            [
                "skill:testhost-work:alpha:c0",
                "skill:testhost-work:alpha:c1",
                "skill:testhost-work:beta:c0",
            ],
        )
        self.assertEqual(table.commits, 1)
        self.assertNotIn("hint", rep)
        self.assertNotIn("Hint:", err)

    def test_unknown_profile_exits_1(self):
        code, out, err, provider, table = self.run_main(
            ["--relabel-profile", "ghost", "--apply"]
        )
        self.assertEqual(code, 1)
        self.assertIn("Error: no such profile", err)
        self.assertEqual(out, "")
        self.assertEqual(table.statements, [])
        provider._pool.acquire.assert_not_called()
        provider.shutdown.assert_called_once()

    def test_invalid_profile_name_exits_1(self):
        for name, message in (
            ("Work", "Error: invalid profile name"),
            ("a/b", "Error: invalid profile name"),
            ("../work", "Error: invalid profile name"),
            ("", "Error: profile name '' yields an empty host suffix"),
        ):
            with self.subTest(name=name):
                code, out, err, provider, table = self.run_main(
                    ["--relabel-profile", name, "--apply"]
                )
                self.assertEqual(code, 1)
                self.assertIn(message, err)
                self.assertEqual(out, "")
                self.assertEqual(table.statements, [])

    def test_duplicate_profile_exits_1(self):
        code, out, err, provider, table = self.run_main(
            ["--relabel-profile", "work", "--relabel-profile", "work", "--apply"]
        )
        self.assertEqual(code, 1)
        self.assertIn("Error: duplicate --relabel-profile", err)
        self.assertEqual(table.statements, [])

    def test_explicit_host_id_exits_1(self):
        code, out, err, provider, table = self.run_main(
            ["--relabel-profile", "work", "--drop-superseded", "--apply"],
            env={"HERMES_HOST_ID": "Box-1"},
        )
        self.assertEqual(code, 1)
        self.assertIn("Error: HERMES_HOST_ID is set", err)
        self.assertEqual(table.statements, [])
        provider._pool.acquire.assert_not_called()

    def test_drop_superseded_without_relabel_profile_is_refused(self):
        for argv in (
            ["--drop-superseded"],
            ["--drop-superseded", "--apply"],
            ["--drop-superseded", "--migrate-host-identity"],
            ["--drop-superseded", "--prune"],
        ):
            with self.subTest(argv=argv):
                code, out, err, provider, table = self.run_main(argv)
                self.assertEqual(code, 2)  # a usage error, as argparse reports them
                self.assertIn(
                    "--drop-superseded is valid only together with --relabel-profile",
                    err,
                )
                # Refused before anything is loaded or connected.
                load_env, load_plugin = self.loaded
                load_env.assert_not_called()
                load_plugin.assert_not_called()
                provider.initialize.assert_not_called()
                self.assertEqual(table.statements, [])

    def test_count_mismatch_exits_1_and_names_the_counts(self):
        table = _FakeTable(self.rows())

        def replaced():
            table.rows["skill:testhost:alpha:c1"]["path"] = str(
                self.root / "skills" / "alpha" / "SKILL.md"
            )

        table.before_write["DELETE"] = replaced
        before = table.ids()
        code, out, err, provider, table = self.run_main(
            ["--relabel-profile", "work", "--drop-superseded", "--apply"], table=table
        )
        self.assertEqual(code, 1)
        self.assertIn("Error: ", err)
        self.assertIn("deleted 1 rows, planned 2", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(out, "")
        self.assertEqual(table.ids(), before)
        self.assertEqual((table.commits, table.rollbacks), (0, 1))
        provider.shutdown.assert_called_once()

    def test_unavailable_provider_exits_1(self):
        _table = _FakeTable(self.rows())
        provider = MagicMock()
        provider.is_available.return_value = False
        provider.unavailable_reason.return_value = "no settings"
        plugin = types.SimpleNamespace(
            OracleMemoryProvider=MagicMock(return_value=provider)
        )
        common = ss._load_common()
        err = io.StringIO()
        with (
            patch.object(
                sys,
                "argv",
                ["sync_skills.py", "--relabel-profile", "work", "--dry-run"],
            ),
            patch.object(common, "load_env"),
            patch.object(common, "load_plugin", return_value=plugin),
            patch.object(ss.logging, "basicConfig"),
            patch.dict(
                os.environ,
                _clean_env(HOSTNAME="testhost", HERMES_HOME=str(self.root)),
                clear=True,
            ),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(err),
        ):
            with self.assertRaises(SystemExit) as cm:
                ss.main()
        self.assertEqual(cm.exception.code, 1)
        self.assertIn(
            "Error: Oracle memory provider unavailable: no settings", err.getvalue()
        )
        provider._pool.acquire.assert_not_called()


if __name__ == "__main__":
    unittest.main()
