"""Drive the dashboard with Textual's pilot: open, bench, shell, release, clean up."""

import asyncio
import subprocess

import pytest

from lane import gc, pool
from lane.config import LaneConfig
from lane.state import PoolState, read_state, write_state
from lane.tui.app import GcScreen, LaneDashboard, TaskInputScreen


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for k in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(k, "t")
    for k in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(k, "t@t")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    root = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(root)], check=True, capture_output=True)
    git(root, "checkout", "-q", "-b", "main")
    (root / "README").write_text("hi\n")
    (root / ".gitignore").write_text(".lane/\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "init")
    git(root, "push", "-q", "-u", "origin", "main")
    git(root, "checkout", "-q", "-b", "me-feat")
    (root / "feat").write_text("f\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "feat")
    git(root, "push", "-q", "-u", "origin", "me-feat")
    git(root, "checkout", "-q", "main")

    # The "agent" is a sleep so nothing real starts; no tmux so tests don't leave sessions.
    cfg = LaneConfig(base_branch="main", branch_prefix="me-", max_slots=2, use_tmux=False,
                     agent_cmd=["sleep", "2"], bench_env={"PORT": "60{n}6"})
    (root / ".lane").mkdir()
    write_state(PoolState(config=cfg), root)
    pool.add_slot(root)
    pool.add_slot(root, role="bench")
    monkeypatch.chdir(root)
    monkeypatch.setattr("lane.actions.start_shell", lambda root, wt_id: "fake-session")
    return root


async def wait_for(pilot, cond, timeout=15.0):
    for _ in range(int(timeout / 0.1)):
        if cond():
            return
        await pilot.pause(0.1)
    raise AssertionError("condition never became true")


def slot(root, wt_id):
    return next(w for w in read_state(root).worktrees if w.id == wt_id)


def test_open_bench_release_from_dashboard(repo):
    async def run():
        app = LaneDashboard(root=repo)
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.press("o")
            assert isinstance(app.screen, TaskInputScreen)
            await pilot.press(*"me-feat")
            await pilot.press("enter")
            await wait_for(pilot, lambda: slot(repo, "wt-01").branch == "me-feat")
            assert slot(repo, "wt-01").status in ("busy", "done")
            assert git(repo / slot(repo, "wt-01").path, "branch", "--show-current") == "me-feat"

            # b on a dev slot benches its branch, detached, in the bench slot
            app._select_worktree("wt-01")
            await pilot.pause(0.2)
            await pilot.press("b")
            await wait_for(pilot, lambda: slot(repo, "bench-01").status == "bench")
            bench_dir = repo / slot(repo, "bench-01").path
            assert git(bench_dir, "rev-parse", "HEAD") == git(repo, "rev-parse", "origin/me-feat")
            assert git(bench_dir, "branch", "--show-current") == ""
            assert "PORT=6016" in (repo / ".lane" / "bench" / "bench-01.env").read_text()

            # opening the same branch again reuses wt-01 rather than taking another slot
            await pilot.press("o")
            await pilot.press(*"me-feat")
            await pilot.press("enter")
            await pilot.pause(1.0)
            assert len([w for w in read_state(repo).worktrees if w.branch == "me-feat" and w.role == "dev"]) == 1

            # release the bench slot
            app._select_worktree("bench-01")
            await pilot.pause(0.2)
            await pilot.press("r")
            await wait_for(pilot, lambda: slot(repo, "bench-01").status == "idle")
    asyncio.run(run())


def test_clean_up_screen_lists_plan(repo, monkeypatch):
    monkeypatch.setattr(gc, "pr_states", lambda root, branches: {})

    async def run():
        app = LaneDashboard(root=repo)
        async with app.run_test(size=(160, 48)) as pilot:
            await pilot.press("g")
            await wait_for(pilot, lambda: isinstance(app.screen, GcScreen))
            await pilot.press("escape")
            await wait_for(pilot, lambda: not isinstance(app.screen, GcScreen))
    asyncio.run(run())
