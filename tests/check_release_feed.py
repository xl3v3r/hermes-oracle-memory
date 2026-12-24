#!/usr/bin/env python3
"""The release feed (release-feed.yml) and what refers to it: the rules that
keep a host that follows the feed from being moved to a wrong commit, or
from being stuck.

    python tests/check_release_feed.py          the rules a file tree can show
    python tests/check_release_feed.py --git    and those that need the history

Hermes's plugin updater reads the feed from the address plugin.yaml names
(update_url). It moves an install to artifacts.git and to nothing else, and
it refuses every update of an install whose saved address differs from the
manifest's. So:

  1. The feed is in the small subset of YAML this file reads: top-level
     `key: "value"` lines and one `artifacts:` mapping, every value in double
     quotes. An unquoted 1.2 would be a number to a YAML reader, and Hermes
     takes only a string for `version`.
  2. `version` is a release this tree knows (an entry of CHANGELOG.md) and
     is not above VERSION.
  3. A feed without a commit names 1.1.501, the last release without a feed.
     Hermes compares such a feed's version with the installed one, and every
     install that reads a feed is newer than that: it is offered nothing. A
     higher version without a commit would be offered to them and then be
     refused at the update ("Update feed must select a commit").
  4. A feed with a commit carries `min_hermes`, and the commit is 40 hex
     digits in lower case.
  5. plugin.yaml names the feed's own address on the public copy.
  With --git, for a feed with a commit:
  6. the commit is in the history of the checked-out commit;
  7. its VERSION is the feed's version, and a tag v<version> that is known
     here is that commit;
  8. its plugin.yaml names the same update_url as this tree's (a host moved
     there keeps following) and its requires_hermes is the feed's min_hermes.

The unit suite runs without --git (tests/test_release_feed.py): a CI clone is
shallow. The `feed` job of the pipeline runs with it, on the full history.
"""

from __future__ import annotations

import re
import subprocess  # nosec B404 - fixed git reads of this checkout
import sys
from pathlib import Path

FEED = "release-feed.yml"
UPDATE_URL = (
    "https://raw.githubusercontent.com/xl3v3r/hermes-oracle-memory/master/" + FEED
)
# The last release whose manifest names no update_url: what a feed names
# until the first roll-out.
BEFORE_FEED = "1.1.501"
_TOP_KEYS = ("version", "min_hermes", "notes_url")
_VERSION_RE = re.compile(r"\d+(?:\.\d+){2,3}")
_COMMIT_RE = re.compile(r"[0-9a-f]{40}")


class FeedError(ValueError):
    """The feed is not in the subset this file reads."""


def parse_feed(text: str) -> dict:
    """The feed as a dict: its top-level values and `artifacts` as a dict.
    Raises FeedError for a line that is not a comment, a blank line,
    `key: "value"`, or `artifacts:` with `  key: "value"` lines below it."""
    out: dict = {}
    artifacts: dict | None = None
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        found = re.fullmatch(r'(  )?([a-z_][a-z0-9_]*):(?: "([^"\\]*)")?', line)
        if not found:
            raise FeedError(f'line {number}: not `key: "value"`')
        indent, key, value = found.groups()
        if indent:
            if artifacts is None:
                raise FeedError(f"line {number}: an indented line outside artifacts")
            if value is None or key in artifacts:
                raise FeedError(f"line {number}: artifacts.{key} needs one value")
            artifacts[key] = value
            continue
        if key in out:
            raise FeedError(f"line {number}: {key} is there twice")
        if key == "artifacts" and value is None:
            artifacts = out["artifacts"] = {}
            continue
        if key not in _TOP_KEYS or value is None:
            raise FeedError(f"line {number}: {key} is not a value of the feed")
        artifacts = None
        out[key] = value
    return out


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def manifest_value(text: str, key: str) -> str:
    """A top-level text value of a plugin.yaml."""
    found = re.search(rf"(?m)^{re.escape(key)}:[ \t]*(.+?)[ \t]*$", text)
    return found.group(1).strip().strip("\"'") if found else ""


def tree_problems(root: Path) -> list[str]:
    """What is wrong with the feed and the manifest of the tree at *root*,
    by rules 1 to 5; nothing when all hold."""
    problems: list[str] = []
    try:
        feed = parse_feed((root / FEED).read_text(encoding="utf-8"))
    except OSError:
        return [f"{FEED} is missing"]
    except FeedError as exc:
        return [f"{FEED}: {exc}"]
    tree_version = (root / "VERSION").read_text(encoding="utf-8").strip()
    version = feed.get("version", "")
    if not _VERSION_RE.fullmatch(version):
        return [f"{FEED}: version {version!r} is not a release number"]
    changelog = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    if f"## [{version}]" not in changelog:
        problems.append(f"{FEED}: CHANGELOG.md has no entry for {version}")
    if _numbers(version) > _numbers(tree_version):
        problems.append(f"{FEED}: version {version} is above VERSION {tree_version}")
    commit = feed.get("artifacts", {}).get("git")
    extra = sorted(set(feed.get("artifacts", {})) - {"git"})
    if extra:
        problems.append(f"{FEED}: artifacts holds {', '.join(extra)}; only git is used")
    if commit is None:
        if version != BEFORE_FEED:
            problems.append(
                f"{FEED}: version {version} without artifacts.git: hosts below it would be "
                f"offered an update that no host can take (only {BEFORE_FEED} may stand without a commit)"
            )
    else:
        if not _COMMIT_RE.fullmatch(commit):
            problems.append(f"{FEED}: artifacts.git is not 40 hex digits in lower case")
        if not feed.get("min_hermes"):
            problems.append(f"{FEED}: a feed with a commit names min_hermes")
        if "notes_url" in feed and not feed["notes_url"].startswith("https://"):
            problems.append(f"{FEED}: notes_url is not an https address")
    manifest = (root / "plugin.yaml").read_text(encoding="utf-8")
    if manifest_value(manifest, "update_url") != UPDATE_URL:
        problems.append(f"plugin.yaml: update_url is not {UPDATE_URL}")
    return problems


def _git(root: Path, *args: str) -> tuple[int, str]:
    done = subprocess.run(  # nosec B603 B607 - fixed arguments, this checkout
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=False
    )
    return done.returncode, done.stdout


def git_problems(root: Path) -> list[str]:
    """Rules 6 to 8, for a feed that names a commit; nothing for one that
    names none."""
    feed = parse_feed((root / FEED).read_text(encoding="utf-8"))
    commit = feed.get("artifacts", {}).get("git")
    if commit is None:
        return []
    version = feed["version"]
    if _git(root, "cat-file", "-e", f"{commit}^{{commit}}")[0] != 0:
        return [f"{FEED}: commit {commit} is not in this repository (a shallow clone?)"]
    problems: list[str] = []
    if _git(root, "merge-base", "--is-ancestor", commit, "HEAD")[0] != 0:
        problems.append(f"{FEED}: commit {commit} is not in the history of HEAD")
    code, text = _git(root, "show", f"{commit}:VERSION")
    if code != 0 or text.strip() != version:
        problems.append(
            f"{FEED}: VERSION of {commit[:12]} is {text.strip() or 'unreadable'}, the feed says {version}"
        )
    code, tagged = _git(
        root, "rev-parse", "--verify", "--quiet", f"v{version}^{{commit}}"
    )
    if code == 0 and tagged.strip() != commit:
        problems.append(
            f"{FEED}: tag v{version} is {tagged.strip()[:12]}, the feed names {commit[:12]}"
        )
    code, manifest = _git(root, "show", f"{commit}:plugin.yaml")
    if code != 0:
        return problems + [f"{FEED}: {commit[:12]} has no plugin.yaml"]
    here = (root / "plugin.yaml").read_text(encoding="utf-8")
    if manifest_value(manifest, "update_url") != manifest_value(here, "update_url"):
        problems.append(
            f"{FEED}: plugin.yaml of {commit[:12]} names another update_url than this tree: "
            "a host moved there stops following"
        )
    if manifest_value(manifest, "requires_hermes") != feed.get("min_hermes", ""):
        problems.append(
            f"{FEED}: min_hermes is not the requires_hermes of {commit[:12]} "
            f"({manifest_value(manifest, 'requires_hermes') or 'none'})"
        )
    return problems


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    root = Path(__file__).resolve().parent.parent
    problems = tree_problems(root)
    if "--git" in args and not problems:
        problems = git_problems(root)
    for problem in problems:
        print(f"PROBLEM: {problem}", file=sys.stderr)
    if problems:
        return 1
    feed = parse_feed((root / FEED).read_text(encoding="utf-8"))
    commit = feed.get("artifacts", {}).get("git")
    print(
        f"{FEED}: {feed['version']} at {commit[:12]}"
        if commit
        else f"{FEED}: {feed['version']}, no commit (moves no host)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
