"""#51: where the release tag stands relative to the local master is asked of
git, and a master that moved on after the release is no failure. No DB.

Every repository here is built in the temp dir.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import tests.conftest as conftest  # noqa: E402

TAG = "v0.0.51"
_IDENTITY = (
    "-c",
    "user.name=test",
    "-c",
    "user.email=test",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
    "-c",
    "protocol.file.allow=always",
)


def _git(repo, *args):
    # The caller's git configuration plays no part either.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    proc = subprocess.run(
        ["git", *_IDENTITY, "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _commit(repo, name):
    (Path(repo) / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)


def _released(td, *tag_args):
    """A repository on master with two commits; the second one is tagged."""
    repo = Path(td) / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/master")
    _commit(repo, "one")
    _commit(repo, "release")
    _git(repo, "tag", *tag_args, TAG)
    return repo


@unittest.skipIf(shutil.which("git") is None, "git is not installed")
class TestReleaseTagState(unittest.TestCase):
    def test_tag_on_master_right_after_the_release(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(conftest.release_tag_state(_released(td), TAG), "same")

    def test_master_moved_on_after_the_release(self):
        # The checkout of #51: loose ref files that differ, by design.
        with tempfile.TemporaryDirectory() as td:
            repo = _released(td)
            _commit(repo, "later-merge")
            tag_file, master_file = (
                repo / ".git/refs/tags" / TAG,
                repo / ".git/refs/heads/master",
            )
            self.assertNotEqual(tag_file.read_text(), master_file.read_text())
            self.assertEqual(conftest.release_tag_state(repo, TAG), "branch-ahead")

    def test_annotated_tag_is_peeled_to_its_commit(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _released(td, "-a", "-m", "release")
            self.assertEqual(conftest.release_tag_state(repo, TAG), "same")
            _commit(repo, "later-merge")
            self.assertEqual(conftest.release_tag_state(repo, TAG), "branch-ahead")

    def test_packed_refs_and_a_linked_worktree_resolve(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _released(td)
            _git(repo, "pack-refs", "--all")
            self.assertFalse((repo / ".git/refs/tags" / TAG).exists())
            self.assertEqual(conftest.release_tag_state(repo, TAG), "same")
            linked = Path(td) / "linked"
            _git(repo, "worktree", "add", "-q", "-b", "topic", str(linked))
            self.assertTrue((linked / ".git").is_file())
            _commit(linked, "topic-work")
            self.assertEqual(conftest.release_tag_state(linked, TAG), "same")

    def test_local_master_older_than_the_tag(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _released(td)
            _git(repo, "checkout", "-q", "--detach")
            _git(repo, "branch", "-f", "master", "HEAD~1")
            self.assertEqual(conftest.release_tag_state(repo, TAG), "branch-behind")

    def test_tag_off_masters_line_is_the_failure(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _released(td)
            _git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
            _commit(repo, "side-work")
            _git(repo, "tag", "-f", TAG)
            self.assertEqual(conftest.release_tag_state(repo, TAG), "diverged")

    def test_nothing_to_compare(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _released(td)
            self.assertEqual(
                conftest.release_tag_state(repo, "v0.0.52"), "unknown"
            )  # no such tag
            self.assertEqual(
                conftest.release_tag_state(repo, TAG, "main"), "unknown"
            )  # no such branch
            _git(repo, "checkout", "-q", "--detach")
            _git(repo, "branch", "-D", "master")  # a detached CI head
            self.assertEqual(conftest.release_tag_state(repo, TAG), "unknown")
            self.assertEqual(
                conftest.release_tag_state(Path(td) / "missing", TAG), "unknown"
            )

    def test_shallow_clone_cannot_tell_which_came_first(self):
        with tempfile.TemporaryDirectory() as td:
            repo = _released(td)
            _commit(repo, "later-merge")
            shallow = Path(td) / "shallow"
            _git(
                td,
                "clone",
                "-q",
                "--depth",
                "1",
                "--no-tags",
                "--branch",
                "master",
                repo.as_uri(),
                str(shallow),
            )
            _git(
                shallow,
                "fetch",
                "-q",
                "--depth",
                "1",
                "origin",
                f"refs/tags/{TAG}:refs/tags/{TAG}",
            )
            self.assertEqual(conftest.release_tag_state(shallow, TAG), "unknown")

    def test_git_location_variables_of_the_caller_are_ignored(self):
        # A git hook exports GIT_DIR; the answer is still about *repo_dir*.
        with tempfile.TemporaryDirectory() as td:
            repo = _released(td)
            other = Path(td) / "other"
            other.mkdir()
            _git(other, "init", "-q")
            with unittest.mock.patch.dict(os.environ, {"GIT_DIR": str(other / ".git")}):
                self.assertEqual(conftest.release_tag_state(repo, TAG), "same")


if __name__ == "__main__":
    unittest.main()
