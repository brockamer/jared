#!/usr/bin/env python3
"""Install one commit of jared as the copy that every session on this machine runs.

    python3 tools/install_release.py <commit>

Each release is a read-only folder, <root>/releases/<version>-<commit>/, and <root>/current is a
symlink to the one in use. Claude Code and Codex point at `current`, so moving that one link is
the whole release, and running this again with an older commit is the way back.

A commit is installed only if it is on main's own line of commits and CI passed on it. A folder
that is already there passed both checks when it was made, so going back needs no network.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import filecmp
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Iterator
from pathlib import Path

GITHUB_REPO = "brockamer/jared"
DEFAULT_ROOT = Path.home() / ".local/share/jared"
CLI = "skills/jared/scripts/jared"

# The one commit that may be installed without a CI run: it is what every session ran before CI
# existed, and the full test suite passed on it locally on 2026-12-24. Add no others.
COMMIT_BEFORE_CI = "39e1ef5d964406a95a7b3289948ffe47a424957f"


class Refused(Exception):
    """The release was not installed, and `current` has not moved."""


def _run(*cmd: str) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise Refused(f"`{' '.join(cmd)}` failed: {result.stderr.strip()}")
    return result.stdout.strip()


def _check_on_main(repo: Path, sha: str) -> None:
    _run("git", "-C", str(repo), "fetch", "--quiet", "origin", "main")
    main_line = _run("git", "-C", str(repo), "rev-list", "--first-parent", "origin/main")
    if sha not in main_line.split():
        raise Refused(f"{sha} is not on main's own line of commits")


def _check_ci(sha: str) -> None:
    if sha == COMMIT_BEFORE_CI:
        print(f"CI: skipped for {sha}, the one commit from before CI existed")
        return
    query = f"head_sha={sha}&event=push&branch=main"
    reply = _run("gh", "api", f"repos/{GITHUB_REPO}/actions/workflows/ci.yml/runs?{query}")
    runs = json.loads(reply)["workflow_runs"]
    if not runs:
        raise Refused(f"CI has no run on main for {sha}")
    newest = max(runs, key=lambda run: run["run_number"])
    if newest["conclusion"] != "success":
        state = newest["conclusion"] or newest["status"]
        raise Refused(f"CI did not pass on {sha}: {state} ({newest['html_url']})")
    print(f"CI: passed ({newest['html_url']})")


def _copy_commit(repo: Path, sha: str, target: Path) -> None:
    archive = subprocess.run(
        ["git", "-C", str(repo), "archive", "--format=tar", sha], capture_output=True
    )
    if archive.returncode != 0:
        raise Refused(f"git archive failed: {archive.stderr.decode().strip()}")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(target, filter="data")


def _check_it_starts(folder: Path) -> None:
    for manifest in ("plugin.json", "marketplace.json"):
        try:
            json.loads((folder / ".claude-plugin" / manifest).read_text())
        except (OSError, ValueError) as error:
            raise Refused(f"{manifest} is not readable: {error}") from error
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    result = subprocess.run(
        [str(folder / CLI), "--help"], capture_output=True, text=True, env=env, cwd=folder.parent
    )
    if result.returncode != 0:
        raise Refused(f"the jared CLI does not start: {result.stderr.strip()}")


def _set_writable(folder: Path, writable: bool) -> None:
    for path in [folder, *folder.rglob("*")]:
        if not path.is_symlink():
            mode = path.stat().st_mode
            path.chmod(mode | 0o200 if writable else mode & ~0o222)


def _same_files(left: Path, right: Path) -> bool:
    def files(folder: Path) -> set[Path]:
        return {p.relative_to(folder) for p in folder.rglob("*") if not p.is_dir()}

    names = files(left)
    return names == files(right) and all(
        filecmp.cmp(left / name, right / name, shallow=False) for name in names
    )


def _remove_scratch(releases: Path) -> None:
    """Remove half-made copies. Only a killed run leaves one, and the lock says none is live."""
    for leftover in releases.glob(".incoming-*"):
        _set_writable(leftover, True)
        shutil.rmtree(leftover)


def _point_current(root: Path, name: str) -> None:
    new_link = root / ".current-new"
    new_link.unlink(missing_ok=True)
    new_link.symlink_to(Path("releases") / name)
    os.replace(new_link, root / "current")


@contextlib.contextmanager
def _lock(root: Path) -> Iterator[None]:
    with (root / ".lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("another install is running") from None
        yield


def install(repo: Path, root: Path, commit: str) -> None:
    sha = _run("git", "-C", str(repo), "rev-parse", "--verify", f"{commit}^{{commit}}")
    manifest = _run("git", "-C", str(repo), "show", f"{sha}:.claude-plugin/plugin.json")
    name = f"{json.loads(manifest)['version']}-{sha[:12]}"

    releases = root / "releases"
    releases.mkdir(parents=True, exist_ok=True)
    current = root / "current"
    if current.exists() and not current.is_symlink():
        raise Refused(f"{current} is not a link")

    with _lock(root):
        _remove_scratch(releases)
        before = os.readlink(current) if current.is_symlink() else None
        target = releases / name
        installed = target.exists()
        if not installed:
            _check_on_main(repo, sha)
            _check_ci(sha)

        incoming = Path(tempfile.mkdtemp(prefix=".incoming-", dir=releases))
        try:
            incoming.chmod(0o755)
            _copy_commit(repo, sha, incoming)
            if installed and not _same_files(incoming, target):
                raise Refused(f"{target} no longer matches commit {sha}; someone changed it")
            _check_it_starts(target if installed else incoming)
            _set_writable(target if installed else incoming, False)
            if not installed:
                incoming.rename(target)
        finally:
            _remove_scratch(releases)

        _point_current(root, name)

    print(f"before: {before or '(nothing)'}")
    print(f"now:    releases/{name}")
    if before and before.startswith("releases/") and before != f"releases/{name}":
        undo = ["python3", str(Path(__file__).resolve()), before.rsplit("-", 1)[-1]]
        if root != DEFAULT_ROOT:
            undo += ["--root", str(root)]
        print(f"undo:   {shlex.join(undo)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install one commit of jared for every session.")
    parser.add_argument("commit", help="a commit on main; an older one goes back to it")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="default: %(default)s")
    args = parser.parse_args(argv)
    try:
        install(Path(__file__).resolve().parent.parent, args.root.absolute(), args.commit)
    except Refused as reason:
        print(f"install_release: refused, nothing changed: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
