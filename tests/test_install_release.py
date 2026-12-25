"""tools/install_release.py: real git, a real folder tree, and a fake `gh` on PATH."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from tools import install_release as ir

REPO_ROOT = Path(__file__).resolve().parent.parent


def git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    done = subprocess.run(
        ["git", "-C", str(repo), *identity, *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def commit_release(repo: Path, version: str, cli: str = "print('usage: jared')") -> str:
    (repo / ".claude-plugin").mkdir(exist_ok=True)
    (repo / ".claude-plugin/plugin.json").write_text(json.dumps({"version": version}))
    (repo / ".claude-plugin/marketplace.json").write_text("{}")
    script = repo / ir.CLI
    script.parent.mkdir(parents=True, exist_ok=True)
    # The import matters: a start check that wrote bytecode would alter the release it checks.
    (script.parent / "sibling.py").write_text("")
    script.write_text(f"#!/usr/bin/env python3\nimport sibling\n{cli}\n")
    script.chmod(0o755)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", version)
    return git(repo, "rev-parse", "HEAD")


class World:
    """A clone with two releases on main, an install root, and what CI says about any commit."""

    def __init__(self, tmp: Path) -> None:
        self.repo, self.root = tmp / "repo", tmp / "share"
        self.gh_reply = tmp / "gh.json"
        self.gh_calls = tmp / "gh-calls"
        origin = tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        git(self.repo, "remote", "add", "origin", str(origin))
        self.old = commit_release(self.repo, "1.0.0")
        self.new = commit_release(self.repo, "1.1.0")
        self.push()
        self.ci("success")

    def push(self) -> None:
        git(self.repo, "push", "-q", "origin", "main")

    def ci(self, *conclusions: str | None) -> None:
        runs = [
            {"run_number": n, "conclusion": c, "status": "in_progress", "html_url": "u"}
            for n, c in enumerate(conclusions)
        ]
        self.gh_reply.write_text(json.dumps({"workflow_runs": runs}))

    def install(self, commit: str) -> None:
        ir.install(self.repo, self.root, commit)

    def current(self) -> str | None:
        link = self.root / "current"
        return os.readlink(link) if link.is_symlink() else None

    def folders(self) -> list[str]:
        return sorted(p.name for p in (self.root / "releases").iterdir())


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> World:
    made = World(tmp_path)
    fake = tmp_path / "bin/gh"
    fake.parent.mkdir()
    fake.write_text(f'#!/bin/sh\necho "$@" >> "{made.gh_calls}"\ncat "{made.gh_reply}"\n')
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    return made


def name(version: str, sha: str) -> str:
    return f"{version}-{sha[:12]}"


def test_there_and_back(world: World, capsys: pytest.CaptureFixture[str]) -> None:
    git(world.repo, "update-ref", "-d", "refs/remotes/origin/main")  # the script must fetch
    world.install(world.old)
    assert world.current() == f"releases/{name('1.0.0', world.old)}"
    world.install(world.new)
    assert world.current() == f"releases/{name('1.1.0', world.new)}"
    assert f"install_release.py {world.old[:12]} --root {world.root}" in capsys.readouterr().out

    # Going back needs neither CI nor the network.
    world.gh_calls.unlink()
    world.ci("failure")
    git(world.repo, "remote", "set-url", "origin", "/nowhere")
    world.install(world.old[:12])
    assert world.current() == f"releases/{name('1.0.0', world.old)}"
    assert not world.gh_calls.exists()
    assert len(world.folders()) == 2


def test_the_release_is_read_only_and_runs(world: World) -> None:
    world.install(world.new)
    release = world.root / "current"
    paths = [release.resolve(), *release.resolve().rglob("*")]
    assert not [p for p in paths if p.stat().st_mode & 0o222]
    assert "usage" in subprocess.check_output([release / ir.CLI], text=True)


@pytest.mark.parametrize("conclusions", [(), ("failure",), (None,), ("success", "failure")])
def test_refuses_without_a_passing_run(world: World, conclusions: tuple[str | None, ...]) -> None:
    world.ci(*conclusions)
    with pytest.raises(ir.Refused, match="CI"):
        world.install(world.new)
    assert world.current() is None and world.folders() == []


def test_asks_ci_about_exactly_this_commit_on_main(world: World) -> None:
    world.install(world.new)
    asked = world.gh_calls.read_text()
    assert f"head_sha={world.new}&event=push&branch=main" in asked


def test_only_the_named_commit_skips_ci(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    assert ir.COMMIT_BEFORE_CI == "39e1ef5d964406a95a7b3289948ffe47a424957f"
    monkeypatch.setattr(ir, "COMMIT_BEFORE_CI", world.old)
    world.ci()
    world.install(world.old)
    assert not world.gh_calls.exists()
    with pytest.raises(ir.Refused, match="CI has no run"):
        world.install(world.new)
    assert world.current() == f"releases/{name('1.0.0', world.old)}"


def test_refuses_a_commit_that_only_reached_main_through_a_merge(world: World) -> None:
    git(world.repo, "checkout", "-qb", "feature")
    side = commit_release(world.repo, "1.2.0")
    git(world.repo, "checkout", "-q", "main")
    git(world.repo, "merge", "-q", "--no-ff", "-m", "merge", "feature")
    world.push()
    with pytest.raises(ir.Refused, match="main's own line"):
        world.install(side)
    world.install("main")


def test_a_cli_that_does_not_start_never_becomes_current(world: World) -> None:
    world.install(world.new)
    broken = commit_release(world.repo, "1.2.0", cli="raise SystemExit(3)")
    world.push()
    with pytest.raises(ir.Refused, match="does not start"):
        world.install(broken)
    assert world.current() == f"releases/{name('1.1.0', world.new)}"
    assert world.folders() == [name("1.1.0", world.new)]


def test_refuses_an_installed_folder_that_was_edited(world: World) -> None:
    world.install(world.old)
    world.install(world.new)
    script = world.root / "releases" / name("1.0.0", world.old) / ir.CLI
    script.chmod(0o755)
    world.install(world.old)
    assert not script.stat().st_mode & 0o222  # unchanged, so only made read-only again
    world.install(world.new)
    script.chmod(0o755)
    script.write_text(script.read_text() + "# edited\n")
    with pytest.raises(ir.Refused, match="someone changed it"):
        world.install(world.old)
    assert world.current() == f"releases/{name('1.1.0', world.new)}"


@pytest.mark.parametrize("killed_in", ["_point_current", "_check_it_starts", "os.replace"])
def test_a_killed_run_leaves_current_alone_and_the_next_run_recovers(
    world: World, killed_in: str
) -> None:
    world.install(world.old)
    code = (
        "import os, signal, sys\n"
        "from pathlib import Path\n"
        "from tools import install_release as ir\n"
        f"ir.{killed_in} = lambda *a: os.kill(os.getpid(), signal.SIGKILL)\n"
        "ir.install(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])"
    )
    killed = subprocess.run(
        [sys.executable, "-c", code, str(world.repo), str(world.root), world.new], cwd=REPO_ROOT
    )
    assert killed.returncode == -signal.SIGKILL
    assert world.current() == f"releases/{name('1.0.0', world.old)}"
    assert len(world.folders()) == 2  # the old release, and the whole or half-made new one

    world.install(world.new)
    assert world.current() == f"releases/{name('1.1.0', world.new)}"
    assert world.folders() == [name("1.0.0", world.old), name("1.1.0", world.new)]


def test_refuses_while_another_install_runs(world: World) -> None:
    world.install(world.old)
    with ir._lock(world.root), pytest.raises(ir.Refused, match="another install"):
        world.install(world.new)


def test_refuses_a_current_that_is_a_real_folder(world: World) -> None:
    (world.root / "current").mkdir(parents=True)
    with pytest.raises(ir.Refused, match="is not a link"):
        world.install(world.new)
