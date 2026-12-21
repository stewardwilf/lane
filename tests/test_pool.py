"""Slot lifecycle against real git repos: claims, releases, branch switching, gc."""

import json
import os
import subprocess

import pytest

from lane import git_ops, gc, pool
from lane.config import LaneConfig, find_root
from lane.resolve import resolve, ResolveError
from lane.state import PoolState, read_state, write_state


def git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repo with an origin, a main branch and a lane pool of one dev slot."""
    monkeypatch.setenv("GIT_AUTHOR_NAME", "t")
    monkeypatch.setenv("GIT_AUTHOR_EMAIL", "t@t")
    monkeypatch.setenv("GIT_COMMITTER_NAME", "t")
    monkeypatch.setenv("GIT_COMMITTER_EMAIL", "t@t")
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
    root = tmp_path / "repo"
    subprocess.run(["git", "clone", "-q", str(origin), str(root)], check=True, capture_output=True)
    git(root, "checkout", "-q", "-b", "main")
    (root / "README").write_text("hi\n")
    (root / ".gitignore").write_text(".lane/\nnode_modules/\n")
    git(root, "add", ".")
    git(root, "commit", "-qm", "init")
    git(root, "push", "-q", "-u", "origin", "main")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "dep.js").write_text("module.exports = 1\n")

    cfg = LaneConfig(base_branch="main", branch_prefix="me-", max_slots=2, use_tmux=False)
    (root / ".lane").mkdir()
    write_state(PoolState(config=cfg), root)
    monkeypatch.chdir(root)
    return root


def test_find_root_from_inside_a_slot(repo):
    wt_id = pool.add_slot(repo)
    slot_dir = repo / read_state(repo).worktrees[0].path
    assert find_root(slot_dir) == repo
    assert wt_id == "wt-01"


def test_new_slot_gets_ignored_files_from_main_checkout(repo):
    pool.add_slot(repo)
    slot_dir = repo / read_state(repo).worktrees[0].path
    if os.uname().sysname == "Darwin":
        assert (slot_dir / "node_modules" / "dep.js").exists()
    assert (slot_dir / "README").read_text() == "hi\n"
    assert git(slot_dir, "status", "--porcelain") == ""


def test_claim_grows_to_cap_then_refuses(repo):
    a = pool.claim_slot(repo, task="a")
    b = pool.claim_slot(repo, task="b")
    assert {a.id, b.id} == {"wt-01", "wt-02"}
    with pytest.raises(pool.PoolFull):
        pool.claim_slot(repo, task="c")


def test_switch_to_branch_never_drops_local_commits(repo):
    git(repo, "branch", "me-x", "origin/main")
    slot = pool.claim_slot(repo)
    slot_dir = repo / slot.path
    git_ops.switch_to_branch("me-x", "origin", "origin/main", slot_dir)
    (slot_dir / "work").write_text("1")
    git(slot_dir, "add", ".")
    git(slot_dir, "commit", "-qm", "local only")
    local = git(slot_dir, "rev-parse", "HEAD")

    git(slot_dir, "switch", "-q", "--detach")
    git_ops.switch_to_branch("me-x", "origin", "origin/main", slot_dir)
    assert git(slot_dir, "rev-parse", "HEAD") == local


def test_release_saves_work_and_resets(repo):
    slot = pool.claim_slot(repo, task="feature")
    slot_dir = repo / slot.path
    git_ops.switch_to_branch("me-feature", "origin", "origin/main", slot_dir)
    pool.update_slot(repo, slot.id, status="busy", branch="me-feature")
    (slot_dir / "new.txt").write_text("wip")

    assert pool.release_slot(repo, slot.id) is None
    wt = read_state(repo).worktrees[0]
    assert wt.status == "idle"
    assert git(slot_dir, "branch", "--show-current") == "lane/idle/wt-01"
    assert "lane autosave" in git(repo, "log", "-1", "--format=%s", "me-feature")
    assert not (slot_dir / "new.txt").exists()


def test_failed_release_marks_error_not_idle(repo, monkeypatch):
    slot = pool.claim_slot(repo, task="x")
    pool.update_slot(repo, slot.id, status="busy")

    def boom(*a, **k):
        raise subprocess.CalledProcessError(1, "git", stderr="fatal: nope")
    monkeypatch.setattr(git_ops, "checkout_new_branch", boom)

    assert pool.release_slot(repo, slot.id) == "fatal: nope"
    assert read_state(repo).worktrees[0].status == "error"


def test_settings_sync_skips_tracked_files(repo):
    (repo / ".claude").mkdir()
    (repo / ".claude" / "settings.json").write_text('{"tracked": true}')
    git(repo, "add", ".claude/settings.json")
    git(repo, "commit", "-qm", "settings")
    git(repo, "push", "-q")
    slot = pool.claim_slot(repo)
    slot_dir = repo / slot.path
    git_ops.switch_to_branch("me-y", "origin", "main", slot_dir)

    (repo / ".claude" / "settings.json").write_text('{"tracked": "changed locally"}')
    (repo / ".claude" / "settings.local.json").write_text('{"local": true}')
    pool.sync_claude_settings(repo, slot_dir)
    assert json.loads((slot_dir / ".claude" / "settings.json").read_text()) == {"tracked": True}
    assert (slot_dir / ".claude" / "settings.local.json").exists()


def test_reconcile_recreates_missing_slot_and_undoes_stale_claim(repo):
    pool.add_slot(repo)
    slot_dir = repo / read_state(repo).worktrees[0].path
    subprocess.run(["rm", "-rf", str(slot_dir)], check=True)
    pool.update_slot(repo, "wt-01", status="claiming", claimed_at="2000-01-01T00:00:00+00:00")

    notes = pool.reconcile(repo)
    assert any("recreated" in n for n in notes)
    assert slot_dir.exists()
    assert read_state(repo).worktrees[0].status == "idle"


def test_resolve_reuses_existing_ticket_branch(repo):
    cfg = read_state(repo).config
    git(repo, "branch", "me-ABC-12-extra", "main")
    assert resolve(repo, cfg, "abc-12").branch == "me-ABC-12-extra"
    t = resolve(repo, cfg, "ABC-99")
    assert (t.branch, t.exists) == ("me-ABC-99", False)
    git(repo, "branch", "me-ABC-12-other", "main")
    with pytest.raises(ResolveError):
        resolve(repo, cfg, "ABC-12")


def test_resolve_description_becomes_prefixed_slug(repo):
    t = resolve(repo, read_state(repo).config, "Fix the Thing!")
    assert t.branch == "me-fix-the-thing"


def test_gc_entry_safety():
    e = gc.Entry(path="/x", branch="b", pr_state="MERGED", pr_number=1, dirty=0, unpushed=0,
                 nested=False, slot_id=None, in_use=False)
    assert e.safe
    assert not gc.Entry(**{**e.__dict__, "dirty": 3}).safe
    assert not gc.Entry(**{**e.__dict__, "in_use": True}).safe
    assert not gc.Entry(**{**e.__dict__, "pr_state": "OPEN"}).safe


def test_archive_stashes_keeps_them_recoverable(repo):
    (repo / "README").write_text("changed\n")
    git(repo, "stash", "push", "-qm", "mine")
    assert gc.archive_stashes(repo) == 1
    assert git(repo, "stash", "list") == ""
    refs = git(repo, "for-each-ref", "--format=%(refname)", "refs/lane-stash/")
    assert refs
    git(repo, "stash", "apply", "-q", refs.splitlines()[0])
    assert (repo / "README").read_text() == "changed\n"


def test_failed_add_is_undone_and_name_reused(repo, monkeypatch):
    def boom(*a, **k):
        raise subprocess.CalledProcessError(128, "git", stderr="fatal: disk full")
    monkeypatch.setattr(pool, "create_slot_checkout", boom)
    with pytest.raises(RuntimeError, match="disk full"):
        pool.add_slot(repo)
    assert read_state(repo).worktrees == []
    monkeypatch.undo()
    assert pool.add_slot(repo) == "wt-01"


def test_add_skips_names_already_on_disk(repo):
    (repo / ".lane" / "worktrees" / "wt-01").mkdir(parents=True)
    assert pool.add_slot(repo) == "wt-02"


def test_reconcile_removes_orphaned_half_built_slot(repo):
    orphan = repo / ".lane" / "worktrees" / "wt-07"
    git(repo, "worktree", "add", "-q", "--no-checkout", "-B", "lane/idle/wt-07", str(orphan), "origin/main")
    notes = pool.reconcile(repo)
    assert any("wt-07" in n for n in notes)
    assert not orphan.exists()
    assert git(repo, "branch", "--list", "lane/idle/wt-07") == ""


def test_reconcile_drops_stale_creating_entry(repo):
    pool.add_slot(repo)
    pool.update_slot(repo, "wt-01", status="creating", claimed_at="2000-01-01T00:00:00+00:00")
    pool.reconcile(repo)
    assert read_state(repo).worktrees == []
