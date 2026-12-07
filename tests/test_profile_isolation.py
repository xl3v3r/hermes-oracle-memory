"""Profile isolation for a shared host id (#14, option B). No DB.

The default profile keeps the bare host id; a named Hermes profile gets
<host>-<profile>; an explicit HERMES_HOST_ID is used verbatim. Built-in memory
mirrors keep the bare tag on every profile. The relabel command moves the rows
a named profile stored under the bare id onto its own id."""
import ast
import os
import sys
import tempfile
import threading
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
HOST_IDS = ("_bare_host_id", "_active_profile_name", "_host_id_with_profile", "get_host_id")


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
    env = {k: v for k, v in os.environ.items()
           if k not in ("HERMES_HOST_ID", "HOSTNAME", "HERMES_HOME")}
    env.update(extra)
    return env


def _write_skill(d: Path, name: str = "dual", body: str = "A copy") -> Path:
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {body}\n---\n\n{body} body\n")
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
            with patch.dict(os.environ, _clean_env(HOSTNAME="TestBox.example.net"), clear=True), \
                    patch.dict(sys.modules, {"hermes_constants": None}), \
                    patch("pathlib.Path.home", return_value=Path(td)):
                self.assertEqual(oracle_plugin.get_host_id(), "testbox")
                self.assertEqual(ss.get_host_id(), "testbox")
                self.assertEqual(oracle_plugin._active_profile_name(), "")

    def test_named_profile_gets_a_suffixed_id(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            prof = root / "profiles" / "work"
            prof.mkdir(parents=True)
            with patch.dict(os.environ, _clean_env(HOSTNAME="TestBox", HERMES_HOME=str(prof)), clear=True), \
                    patch.dict(sys.modules, {"hermes_constants": None}), \
                    patch("pathlib.Path.home", return_value=root):
                self.assertEqual(oracle_plugin._active_profile_name(), "work")
                self.assertEqual(oracle_plugin._bare_host_id(), "testbox")
                self.assertEqual(oracle_plugin.get_host_id(), "testbox-work")
                self.assertEqual(ss.get_host_id(), "testbox-work")

    def test_explicit_host_id_is_verbatim_under_a_profile(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            prof = root / "profiles" / "work"
            prof.mkdir(parents=True)
            with patch.dict(os.environ, _clean_env(HOSTNAME="Other", HERMES_HOST_ID="Box-1",
                                                   HERMES_HOME=str(prof)), clear=True), \
                    patch.dict(sys.modules, {"hermes_constants": None}), \
                    patch("pathlib.Path.home", return_value=root):
                self.assertEqual(oracle_plugin.get_host_id(), "Box-1")
                self.assertEqual(ss.get_host_id(), "Box-1")

    def test_hermes_constants_names_the_profile(self):
        fake = MagicMock()
        fake.profile_name_for_home.return_value = "work"
        with tempfile.TemporaryDirectory() as td:
            prof = Path(td).resolve() / "profiles" / "work"
            with patch.dict(sys.modules, {"hermes_constants": fake}), \
                    patch.dict(os.environ, _clean_env(HOSTNAME="testbox"), clear=True):
                fake.get_hermes_home.return_value = prof
                self.assertEqual(oracle_plugin.get_host_id(), "testbox-work")
                self.assertEqual(ss.get_host_id(), "testbox-work")
        # "default" and an unidentifiable home both keep the bare id.
        for answer in ("default", None):
            fake.profile_name_for_home.return_value = answer
            with patch.dict(sys.modules, {"hermes_constants": fake}), \
                    patch.dict(os.environ, _clean_env(HOSTNAME="testbox"), clear=True):
                fake.get_hermes_home.return_value = Path(td)
                self.assertEqual(oracle_plugin.get_host_id(), "testbox")
                self.assertEqual(ss.get_host_id(), "testbox")

    def test_profile_suffix_is_sanitized(self):
        self.assertEqual(oracle_plugin._host_id_with_profile("h", "we!rd name"), "h-werdname")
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
                    if (body and isinstance(body[0], ast.Expr)
                            and isinstance(body[0].value, ast.Constant)
                            and isinstance(body[0].value.value, str)):
                        body = body[1:]  # drop the docstring
                    out[node.name] = ast.dump(ast.Module(body=body, type_ignores=[]))
            return out

        plugin, script = funcs(REPO / "__init__.py"), funcs(REPO / "scripts" / "sync_skills.py")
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
            a_real = _write_skill(home / ".hermes" / "skills" / "cat" / "dual", body="A copy")
            beta = home / ".hermes" / "profiles" / "beta"
            (beta / "skills" / "cat").mkdir(parents=True)
            _link_in_tmp(beta / "skills" / "cat" / "dual", a_real.parent)
            cur.fetchone.return_value = ("stale-hash", str(a_real), 3)  # A's row exists
            cur.rowcount = 0
            with patch("pathlib.Path.home", return_value=home), \
                    patch.dict(sys.modules, {"hermes_constants": None}), \
                    patch.dict(os.environ, _clean_env(HOSTNAME="testhost", HERMES_HOME=str(beta)), clear=True), \
                    patch.object(p, "_insert_many", return_value=[]) as ins:
                p.on_skill_lifecycle("edited", "dual")
                for t in list(p._sync_threads):
                    t.join(5)
            rows = ins.call_args[0][0]
            self.assertTrue(all(r["memory_id"].startswith("skill:testhost-beta:dual:c") for r in rows))
            self.assertTrue(all(r["metadata"]["host"] == "testhost-beta" for r in rows))
            self.assertTrue(all(r["conv_ref"] == "skill:testhost-beta:dual" for r in rows))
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
            with patch("pathlib.Path.home", return_value=home), \
                    patch.dict(sys.modules, {"hermes_constants": None}), \
                    patch.dict(os.environ, _clean_env(HOSTNAME="testhost"), clear=True), \
                    patch.object(p, "_insert_many", return_value=[]) as ins:
                p.on_skill_lifecycle("created", "dual")
                for t in list(p._sync_threads):
                    t.join(5)
            self.assertIsNotNone(ins.call_args)
            rows = ins.call_args[0][0]
            self.assertTrue(all(r["memory_id"].startswith("skill:testhost:dual:c") for r in rows))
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
        with patch("pathlib.Path.home", return_value=home), \
                patch.dict(sys.modules, {"hermes_constants": None}), \
                patch.dict(os.environ, env, clear=True):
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
            with patch("pathlib.Path.home", return_value=root), \
                    patch.dict(sys.modules, {"hermes_constants": None}), \
                    patch.dict(os.environ, _clean_env(HOSTNAME="testhost", HERMES_HOME=str(prof)), clear=True), \
                    patch.object(p, "_start_sync_thread", side_effect=lambda t: (t.run(), True)[1]), \
                    patch.object(p, "_skill_ingest_once", side_effect=lambda n, r, h: seen.append(h)):
                p.on_skill_lifecycle("edited", "sk")
        self.assertEqual(seen, ["testhost-work"])

    def test_coalesced_event_reruns_with_the_latest_host_id(self):
        # The pending tuple carries the scheduling session's host id: while a
        # writer is busy, a second event from another profile re-runs with the
        # second profile's id, not the first's.
        p, conn, cur = _provider()
        gate, entered = threading.Event(), threading.Event()
        calls = []

        def slow(name, roots, host_id):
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
            with patch("pathlib.Path.home", return_value=root), \
                    patch.dict(sys.modules, {"hermes_constants": None}), \
                    patch.dict(os.environ, _clean_env(HOSTNAME="testhost", HERMES_HOME=str(prof)), clear=True):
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
            with patch("pathlib.Path.home", return_value=root), \
                    patch.dict(sys.modules, {"hermes_constants": None}), \
                    patch.dict(os.environ, _clean_env(HOSTNAME="testhost", HERMES_HOME=str(prof)), clear=True):
                n = p._delete_memory_mirror("memory", "old entry")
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
            with patch.dict(sys.modules, {"hermes_constants": None}), \
                    patch.dict(os.environ, _clean_env(HOSTNAME="testhost", HERMES_HOME=str(prof)), clear=True), \
                    patch("pathlib.Path.home", return_value=root):
                plans = ss.build_relabel_plans(["work"])
                self.assertEqual(plans[0]["new_host"], oracle_plugin.get_host_id())
                self.assertEqual(plans[0]["new_host"], "testhost-work")
                self.assertEqual(plans[0]["old_host"], "testhost")
                self.assertEqual(plans[0]["roots"], [prof / "skills"])

    def test_explicit_host_id_is_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._root(td, names=("work",))
            with patch.dict(os.environ, _clean_env(HOSTNAME="testhost", HERMES_HOST_ID="Box-1"), clear=True):
                with self.assertRaises(RuntimeError):
                    ss.build_relabel_plans(["work"])

    def test_duplicate_names_are_refused(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._root(td, names=("work",))
            with patch.dict(sys.modules, {"hermes_constants": None}), \
                    patch.dict(os.environ, _clean_env(HOSTNAME="testhost", HERMES_HOME=str(root)), clear=True):
                with self.assertRaises(RuntimeError):
                    ss.build_relabel_plans(["work", "work"])

    def test_invalid_and_missing_profiles(self):
        with tempfile.TemporaryDirectory() as td:
            root = self._root(td, names=("work",))
            with patch.dict(sys.modules, {"hermes_constants": None}), \
                    patch.dict(os.environ, _clean_env(HOSTNAME="testhost", HERMES_HOME=str(root)), clear=True):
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
            with patch.dict(sys.modules, {"hermes_constants": None}), \
                    patch.dict(os.environ, _clean_env(HOSTNAME="testhost", HERMES_HOME=str(root)), clear=True):
                roots = ss.profile_own_roots("beta")
            self.assertEqual(roots, [beta / "skills"])  # lexical, not resolved to <real>
            self.assertTrue(roots[0].is_symlink())


class TestRelabelProfileRows(unittest.TestCase):
    def _plans(self, td):
        root = Path(td).resolve()
        work = root / "profiles" / "work" / "skills"
        dev = root / "profiles" / "dev" / "skills"
        work.mkdir(parents=True)
        dev.mkdir(parents=True)
        return [
            {"profile": "work", "old_host": "testhost", "new_host": "testhost-work", "roots": [work]},
            {"profile": "dev", "old_host": "testhost", "new_host": "testhost-dev", "roots": [dev]},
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
            ("skill:testhost:alpha:c0", "skill:testhost:alpha", str(work / "alpha" / "SKILL.md")),
            ("skill:testhost:alpha:c1", "skill:testhost:alpha", str(work / "alpha" / "SKILL.md")),
            ("skill:testhost:beta:c0", "skill:testhost:beta", str(shared / "beta" / "SKILL.md")),
            ("skill:testhost:gamma:c0", "skill:testhost:gamma", str(outside / "gamma" / "SKILL.md")),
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
            self.assertEqual(rep["left_by_reason"], {"shared_root": 1, "outside_roots": 1, "no_path": 1})
            self.assertEqual({e["reason"] for e in rep["left_examples"]},
                             {"shared_root", "outside_roots", "no_path"})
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
            self.assertEqual(set(by_old), {"skill:testhost:alpha:c0", "skill:testhost:alpha:c1"})
            self.assertEqual(by_old["skill:testhost:alpha:c0"]["new_id"], "skill:testhost-work:alpha:c0")
            self.assertEqual(by_old["skill:testhost:alpha:c1"]["new_id"], "skill:testhost-work:alpha:c1")
            self.assertEqual(by_old["skill:testhost:alpha:c0"]["new_ref"], "skill:testhost-work:alpha")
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
            conn, cur = self._conn([[("skill:testhost-work:alpha:c0",)], [], self._rows(root, home)],
                                   rowcount=1)
            with patch("pathlib.Path.home", return_value=home):
                rep = ss.relabel_profile_rows(conn, "T", plans, dry_run=False)
            self.assertEqual(rep["collisions"],
                             [{"memory_id": "skill:testhost:alpha:c0", "target": "skill:testhost-work:alpha:c0"}])
            self.assertEqual(rep["moved_rows"], 1)
            _, plan = cur.executemany.call_args[0]
            self.assertEqual([r["old_id"] for r in plan], ["skill:testhost:alpha:c1"])

    def test_ambiguous_row_is_reported(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            shared_dir = root / "both"
            shared_dir.mkdir(parents=True)
            plans = [
                {"profile": "work", "old_host": "testhost", "new_host": "testhost-work", "roots": [shared_dir]},
                {"profile": "dev", "old_host": "testhost", "new_host": "testhost-dev", "roots": [shared_dir]},
            ]
            conn, cur = self._conn([[], [], [("skill:testhost:x:c0", "skill:testhost:x",
                                              str(shared_dir / "x" / "SKILL.md"))]])
            rep = ss.relabel_profile_rows(conn, "T", plans, dry_run=True)
            self.assertEqual(rep["ambiguous"], [{"memory_id": "skill:testhost:x:c0",
                                                 "profiles": ["dev", "work"]}])
            self.assertEqual(rep["moved_rows"], 0)
            self.assertEqual(rep["left_rows"], 1)

    def test_invalid_host_in_plan_raises(self):
        conn, cur = self._conn([])
        with self.assertRaises(ValueError):
            ss.relabel_profile_rows(conn, "T", [{"profile": "w", "old_host": "a:b",
                                                 "new_host": "a-b", "roots": []}], dry_run=True)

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
            plans = [{"profile": "beta", "old_host": "testhost", "new_host": "testhost-beta",
                      "roots": [beta / "skills"]}]
            rows = [
                ("skill:testhost:a:c0", "skill:testhost:a", str(a_real / "a" / "SKILL.md")),
                ("skill:testhost:b:c0", "skill:testhost:b", str(beta / "skills" / "b" / "SKILL.md")),
            ]
            conn, cur = self._conn([[], rows])
            rep = ss.relabel_profile_rows(conn, "T", plans, dry_run=True)
            self.assertEqual(rep["moved_skills"], {"beta": ["b"]})
            self.assertEqual(rep["left_by_reason"], {"outside_roots": 1})


if __name__ == "__main__":
    unittest.main()