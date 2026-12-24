"""#20: the release feed (release-feed.yml), the address plugin.yaml names
for it, and the rules that keep a host that follows the feed from being
moved to a wrong commit (tests/check_release_feed.py).

The rules that need the history are run on repositories built in the temp
dir; the pipeline's `feed` job runs them on this one."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from tests import check_release_feed as feed  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
SHA = "0123456789abcdef0123456789abcdef01234567"
_GIT = (
    "git",
    "-c",
    "user.name=test",
    "-c",
    "user.email=test",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "tag.gpgsign=false",
    "-c",
    "init.defaultBranch=master",
)


def _manifest(version, url=feed.UPDATE_URL, requires=">=0.21.6"):
    return f"name: oracle\nversion: {version}\n" f'requires_hermes: "{requires}"\n' + (
        f'update_url: "{url}"\n' if url else ""
    )


def _feed(version, commit=None, min_hermes=">=0.21.6", notes=None):
    text = f'# a comment\nversion: "{version}"\n'
    if commit is not None:
        text += f'min_hermes: "{min_hermes}"\nartifacts:\n  git: "{commit}"\n'
    if notes:
        text += f'notes_url: "{notes}"\n'
    return text


def _tree(root, version, feed_text, *, manifest=None, changelog=None):
    root.mkdir(parents=True, exist_ok=True)
    (root / "VERSION").write_text(version + "\n", encoding="utf-8")
    (root / "plugin.yaml").write_text(manifest or _manifest(version), encoding="utf-8")
    (root / "CHANGELOG.md").write_text(
        changelog or f"## [{version}] - now\n\n## [1.1.501] - before\n",
        encoding="utf-8",
    )
    (root / feed.FEED).write_text(feed_text, encoding="utf-8")
    return root


class TestTheFeedOfThisTree(unittest.TestCase):
    def test_it_holds_every_rule_a_file_tree_can_show(self):
        self.assertEqual(feed.tree_problems(REPO), [])

    def test_the_manifest_names_the_feed_on_the_public_copy(self):
        manifest = (REPO / "plugin.yaml").read_text(encoding="utf-8")
        self.assertEqual(feed.manifest_value(manifest, "update_url"), feed.UPDATE_URL)
        self.assertTrue(
            feed.UPDATE_URL.startswith("https://raw.githubusercontent.com/")
        )
        self.assertTrue(feed.UPDATE_URL.endswith("/master/" + feed.FEED))

    def test_the_feed_is_not_package_data(self):
        """Hosts read it from the public copy's default branch, never from
        their own checkout: a copy in the wheel would only look like one."""
        pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
        self.assertNotIn(feed.FEED, pyproject)

    def test_the_pipeline_checks_it_with_the_history(self):
        gitlab = (REPO / ".gitlab-ci.yml").read_text(encoding="utf-8")
        self.assertIn("python tests/check_release_feed.py --git", gitlab)
        self.assertRegex(gitlab, r'feed:\n(?:.*\n){1,6}?\s+GIT_DEPTH: "0"')
        github = (REPO / ".github" / "workflows" / "tests.yml").read_text(
            encoding="utf-8"
        )
        self.assertIn("python tests/check_release_feed.py --git", github)
        self.assertIn("fetch-depth: 0", github)

    def test_the_guide_has_the_procedure(self):
        guide = (REPO / "INSTALL.md").read_text(encoding="utf-8")
        self.assertIn("### Following releases", guide)
        for words in (
            "release-feed.yml",
            "hermes plugins auto-update",
            "hermes plugins trust-update-url",
            "--ref",
        ):
            self.assertIn(words, guide)


class TestTheFormat(unittest.TestCase):
    def test_what_is_read(self):
        self.assertEqual(feed.parse_feed(_feed("1.1.501")), {"version": "1.1.501"})
        self.assertEqual(
            feed.parse_feed(
                _feed("1.1.502", SHA, notes="https://example.invalid/n.md")
            ),
            {
                "version": "1.1.502",
                "min_hermes": ">=0.21.6",
                "artifacts": {"git": SHA},
                "notes_url": "https://example.invalid/n.md",
            },
        )

    def test_what_is_refused(self):
        for text in (
            "version: 1.1.502\n",  # a number to a YAML reader
            "version: '1.1.502'\n",
            'version: "1.1.502" # trailing\n',
            'version: "1.1.502"\nversion: "1.1.503"\n',
            'released: "2026-12-24"\n',
            'artifacts: "x"\n',
            'version: "1"\n  git: "x"\n',
            "artifacts:\n  git:\n",
            'artifacts:\n  git: "a"\n  git: "b"\n',
            'artifacts:\n    git: "deep"\n',
            '- "a list"\n',
            'version: "a\\"b"\n',
        ):
            with self.subTest(text=text):
                with self.assertRaises(feed.FeedError):
                    feed.parse_feed(text)

    def test_a_yaml_reader_reads_the_same(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("no YAML reader in this interpreter")
        for text in (
            (REPO / feed.FEED).read_text(encoding="utf-8"),
            _feed("1.1.502", SHA, notes="https://example.invalid/n.md"),
        ):
            self.assertEqual(yaml.safe_load(text), feed.parse_feed(text))
            self.assertIsInstance(yaml.safe_load(text)["version"], str)


class TestTheRulesOfATree(unittest.TestCase):
    def _problems(self, version, feed_text, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            return feed.tree_problems(_tree(Path(tmp), version, feed_text, **kwargs))

    def test_before_the_first_roll_out(self):
        self.assertEqual(self._problems("1.1.502", _feed(feed.BEFORE_FEED)), [])

    def test_a_roll_out(self):
        self.assertEqual(self._problems("1.1.502", _feed("1.1.502", SHA)), [])
        # The branch of the next release: the feed still names the last one.
        self.assertEqual(
            self._problems(
                "1.1.503",
                _feed("1.1.502", SHA),
                changelog="## [1.1.503]\n## [1.1.502]\n",
            ),
            [],
        )

    def test_a_version_without_its_commit_is_an_update_no_host_can_take(self):
        problems = self._problems(
            "1.1.503", _feed("1.1.502"), changelog="## [1.1.503]\n## [1.1.502]\n"
        )
        self.assertEqual(len(problems), 1)
        self.assertIn("without artifacts.git", problems[0])

    def test_what_else_is_wrong(self):
        cases = {
            "above VERSION": (
                "1.1.502",
                _feed("1.1.503", SHA),
                {"changelog": "## [1.1.503]\n"},
            ),
            "no entry for 1.1.400": ("1.1.502", _feed("1.1.400", SHA), {}),
            "not 40 hex digits": ("1.1.502", _feed("1.1.502", SHA[:12]), {}),
            "not 40 hex digits ": ("1.1.502", _feed("1.1.502", SHA.upper()), {}),
            "names min_hermes": (
                "1.1.502",
                f'version: "1.1.502"\nartifacts:\n  git: "{SHA}"\n',
                {},
            ),
            "only git is used": (
                "1.1.502",
                _feed("1.1.502", SHA) + '  bundle: "x"\n',
                {},
            ),
            "not a release number": ("1.1.502", _feed("v1.1.502", SHA), {}),
            "notes_url is not an https address": (
                "1.1.502",
                _feed("1.1.502", SHA, notes="http://example.invalid"),
                {},
            ),
            "update_url is not": (
                "1.1.502",
                _feed("1.1.502", SHA),
                {"manifest": _manifest("1.1.502", "https://example.invalid/feed.yml")},
            ),
            "update_url is not ": (
                "1.1.502",
                _feed("1.1.502", SHA),
                {"manifest": _manifest("1.1.502", None)},
            ),
            'not `key: "value"`': ("1.1.502", "version: 1.1.502\n", {}),
        }
        for words, (version, text, kwargs) in cases.items():
            with self.subTest(words=words):
                problems = self._problems(version, text, **kwargs)
                self.assertTrue(
                    any(words.strip() in problem for problem in problems), problems
                )

    def test_a_tree_without_the_feed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = _tree(Path(tmp), "1.1.502", _feed("1.1.501"))
            (root / feed.FEED).unlink()
            self.assertEqual(feed.tree_problems(root), [f"{feed.FEED} is missing"])


@unittest.skipUnless(shutil.which("git"), "no git program")
class TestTheRulesOfTheHistory(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "repo"
        self.root.mkdir()
        self._git("init", "-q")

    def _git(self, *args):
        done = subprocess.run(
            [*_GIT, "-C", str(self.root), *args],
            capture_output=True,
            text=True,
            check=True,
        )
        return done.stdout.strip()

    def _commit(self, version, feed_text, **kwargs):
        _tree(self.root, version, feed_text, **kwargs)
        self._git("add", "-A")
        self._git("commit", "-q", "-m", f"tree {version}")
        return self._git("rev-parse", "HEAD")

    def _roll_out(self, version, commit, **kwargs):
        """The merge request of its own: only the feed changes."""
        (self.root / feed.FEED).write_text(
            _feed(version, commit, **kwargs), encoding="utf-8"
        )
        self._git("commit", "-q", "-am", f"feed: roll out {version}")

    def test_a_feed_without_a_commit_has_nothing_to_show(self):
        self._commit("1.1.502", _feed("1.1.501"))
        self.assertEqual(feed.git_problems(self.root), [])

    def test_a_roll_out_of_the_release_before_it(self):
        release = self._commit("1.1.502", _feed("1.1.501"))
        self._git("tag", "v1.1.502", release)
        self._roll_out("1.1.502", release)
        self.assertEqual(feed.tree_problems(self.root), [])
        self.assertEqual(feed.git_problems(self.root), [])

    def test_a_commit_that_is_not_in_the_history(self):
        self._commit("1.1.502", _feed("1.1.501"))
        self._roll_out("1.1.502", SHA)
        self.assertIn("is not in this repository", feed.git_problems(self.root)[0])
        release = self._git("rev-parse", "HEAD~1")
        self._git("checkout", "-q", "-b", "side", release)
        (self.root / "side.txt").write_text("x", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "a commit of another branch")
        side = self._git("rev-parse", "HEAD")
        self._git("checkout", "-q", "master")
        self._roll_out("1.1.502", side)
        self.assertTrue(
            any("not in the history of HEAD" in p for p in feed.git_problems(self.root))
        )

    def test_a_commit_of_another_release_than_the_feed_says(self):
        old = self._commit("1.1.502", _feed("1.1.501"))
        self._commit(
            "1.1.503",
            _feed("1.1.501"),
            changelog="## [1.1.503]\n## [1.1.502]\n## [1.1.501]\n",
        )
        self._roll_out("1.1.503", old)
        problems = feed.git_problems(self.root)
        self.assertTrue(
            any(
                "VERSION of" in p and "is 1.1.502, the feed says 1.1.503" in p
                for p in problems
            ),
            problems,
        )

    def test_a_tag_that_is_another_commit(self):
        release = self._commit("1.1.502", _feed("1.1.501"))
        (self.root / "later.txt").write_text("x", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-q", "-m", "after the release")
        self._git("tag", "v1.1.502", "HEAD")
        self._roll_out("1.1.502", release)
        self.assertTrue(
            any("tag v1.1.502 is" in p for p in feed.git_problems(self.root))
        )

    def test_a_release_whose_manifest_names_another_address_or_another_hermes(self):
        release = self._commit(
            "1.1.502",
            _feed("1.1.501"),
            manifest=_manifest(
                "1.1.502", "https://example.invalid/old.yml", ">=0.20.0"
            ),
        )
        (self.root / "plugin.yaml").write_text(_manifest("1.1.502"), encoding="utf-8")
        self._git("commit", "-q", "-am", "the manifest moves on")
        self._roll_out("1.1.502", release)
        problems = feed.git_problems(self.root)
        self.assertTrue(any("another update_url" in p for p in problems), problems)
        self.assertTrue(
            any("min_hermes is not the requires_hermes" in p for p in problems),
            problems,
        )

    def test_the_command(self):
        release = self._commit("1.1.502", _feed("1.1.501"))
        self._roll_out("1.1.502", release)
        tests = self.root / "tests"
        tests.mkdir()
        (tests / "check_release_feed.py").write_text(
            (REPO / "tests" / "check_release_feed.py").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        run = lambda *args: subprocess.run(  # noqa: E731
            [sys.executable, str(tests / "check_release_feed.py"), *args],
            capture_output=True,
            text=True,
        )
        ok = run("--git")
        self.assertEqual((ok.returncode, ok.stderr), (0, ""))
        self.assertEqual(ok.stdout.strip(), f"{feed.FEED}: 1.1.502 at {release[:12]}")
        self._roll_out("1.1.502", SHA)
        self.assertEqual(run().returncode, 0)
        bad = run("--git")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("PROBLEM:", bad.stderr)


if __name__ == "__main__":
    unittest.main()
