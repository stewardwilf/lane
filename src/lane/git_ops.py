"""Thin wrappers around git subprocess calls."""

from __future__ import annotations

import subprocess
from pathlib import Path


def run_git(args: list[str], cwd: Path | str | None = None, check: bool = True) -> subprocess.CompletedProcess:
    cmd = ["git"] + args
    return subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=check,
    )


def fetch(remote: str, cwd: Path | None = None) -> None:
    r = run_git(["fetch", remote], cwd=cwd, check=False)
    if r.returncode != 0:
        stderr = r.stderr.strip()
        raise SystemExit(f"fatal: git fetch {remote} failed\n{stderr}\n\nDoes the remote '{remote}' exist? Check with: git remote -v")


def branch_exists_on_remote(remote: str, branch: str, cwd: Path | None = None) -> bool:
    r = run_git(["ls-remote", "--heads", remote, branch], cwd=cwd, check=False)
    return bool(r.stdout.strip())


def local_branch_exists(branch: str, cwd: Path | None = None) -> bool:
    r = run_git(["rev-parse", "--verify", branch], cwd=cwd, check=False)
    return r.returncode == 0


def create_worktree(worktree_path: str, branch: str, start_point: str, cwd: Path | None = None) -> None:
    """Create a worktree. Each worktree gets its own unique branch since git
    doesn't allow multiple worktrees on the same branch."""
    run_git(["worktree", "add", "-B", branch, worktree_path, start_point], cwd=cwd)


def remove_worktree(worktree_path: str, cwd: Path | None = None, force: bool = False) -> None:
    args = ["worktree", "remove", worktree_path]
    if force:
        args.append("--force")
    run_git(args, cwd=cwd, check=False)


def checkout_new_branch(branch: str, start_point: str, cwd: Path | None = None) -> None:
    run_git(["checkout", "-B", branch, start_point], cwd=cwd)


def checkout_branch(branch: str, cwd: Path | None = None) -> None:
    run_git(["checkout", branch], cwd=cwd)


def hard_reset(ref: str, cwd: Path | None = None) -> None:
    run_git(["reset", "--hard", ref], cwd=cwd)


def has_uncommitted_changes(cwd: Path | None = None) -> bool:
    r = run_git(["status", "--porcelain"], cwd=cwd)
    return bool(r.stdout.strip())


def add_all(cwd: Path | None = None) -> None:
    run_git(["add", "-A"], cwd=cwd)


def commit(message: str, cwd: Path | None = None, no_verify: bool = False) -> None:
    run_git(["commit", "-m", message] + (["--no-verify"] if no_verify else []), cwd=cwd)


def push(remote: str, branch: str, cwd: Path | None = None) -> None:
    run_git(["push", "-u", remote, branch], cwd=cwd)


def get_short_hash(ref: str = "HEAD", cwd: Path | None = None) -> str:
    r = run_git(["rev-parse", "--short", ref], cwd=cwd)
    return r.stdout.strip()


def clean_worktree(cwd: Path | None = None) -> None:
    """Remove untracked files and directories."""
    run_git(["clean", "-fdx"], cwd=cwd, check=False)


def fetch_quiet(remote: str, refs: list[str] | None = None, cwd: Path | str | None = None) -> bool:
    """Best-effort fetch. Returns False instead of exiting when the remote is unreachable."""
    return run_git(["fetch", "--quiet", remote, *(refs or [])], cwd=cwd, check=False).returncode == 0


def list_worktrees(cwd: Path | str | None = None) -> list[dict]:
    """Every worktree git knows about, main checkout first.

    Each entry has path, head, branch (None when detached) and prunable.
    """
    r = run_git(["worktree", "list", "--porcelain"], cwd=cwd, check=False)
    entries: list[dict] = []
    cur: dict | None = None
    for line in r.stdout.splitlines():
        if line.startswith("worktree "):
            cur = {"path": line[len("worktree "):], "head": "", "branch": None, "prunable": False}
            entries.append(cur)
        elif cur is None:
            continue
        elif line.startswith("HEAD "):
            cur["head"] = line[5:]
        elif line.startswith("branch "):
            cur["branch"] = line[len("branch "):].removeprefix("refs/heads/")
        elif line.startswith("prunable"):
            cur["prunable"] = True
    return entries


def worktree_for_branch(branch: str, cwd: Path | str | None = None) -> str | None:
    for wt in list_worktrees(cwd):
        if wt["branch"] == branch:
            return wt["path"]
    return None


def is_tracked(path: str, cwd: Path | str | None = None) -> bool:
    return run_git(["ls-files", "--error-unmatch", path], cwd=cwd, check=False).returncode == 0


def git_dir(cwd: Path | str) -> Path | None:
    """The per-worktree git dir (.git for the main checkout, .git/worktrees/<name> otherwise)."""
    r = run_git(["rev-parse", "--path-format=absolute", "--git-dir"], cwd=cwd, check=False)
    return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None


def toplevel(cwd: Path | str) -> Path | None:
    r = run_git(["rev-parse", "--show-toplevel"], cwd=cwd, check=False)
    return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None


def unpushed_count(cwd: Path | str) -> int:
    """Commits on HEAD that no remote-tracking ref contains."""
    r = run_git(["rev-list", "--count", "HEAD", "--not", "--remotes"], cwd=cwd, check=False)
    try:
        return int(r.stdout.strip())
    except ValueError:
        return 0


def switch_to_branch(branch: str, remote: str, base_ref: str, cwd: Path | str) -> str:
    """Put a worktree on `branch` without ever discarding commits.

    - local branch exists: switch to it, then fast-forward to the remote if possible
    - only the remote has it: create a tracking branch
    - neither: create it from base_ref

    Returns a short note for the user ("" when nothing worth saying).
    """
    if local_branch_exists(f"refs/heads/{branch}", cwd=cwd):
        run_git(["switch", branch], cwd=cwd)
        if local_branch_exists(f"refs/remotes/{remote}/{branch}", cwd=cwd):
            ff = run_git(["merge", "--ff-only", "--quiet", f"{remote}/{branch}"], cwd=cwd, check=False)
            if ff.returncode != 0:
                return f"local {branch} has diverged from {remote}/{branch}; left as is"
        return ""
    if local_branch_exists(f"refs/remotes/{remote}/{branch}", cwd=cwd):
        run_git(["switch", "-c", branch, "--track", f"{remote}/{branch}"], cwd=cwd)
        return ""
    run_git(["switch", "-c", branch, "--no-track", base_ref], cwd=cwd)
    return f"new branch from {base_ref}"
