"""Find and remove worktrees whose PR has merged or closed.

Nothing is ever lost: before a branch or a dirty worktree goes, its tip is kept
under refs/lane-backup/, and stashes are kept under refs/lane-stash/.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from lane import git_ops, lease
from lane.state import PoolState, read_state
from lane.pool import find_by_path, release_slot

PR_RANK = {"OPEN": 3, "MERGED": 2, "CLOSED": 1}


@dataclass
class Entry:
    path: str
    branch: str | None
    pr_state: str | None  # OPEN, MERGED, CLOSED or None (no PR)
    pr_number: int | None
    dirty: int
    unpushed: int
    nested: bool
    slot_id: str | None
    in_use: bool

    @property
    def finished(self) -> bool:
        return self.pr_state in ("MERGED", "CLOSED")

    @property
    def safe(self) -> bool:
        return self.finished and not self.in_use and self.dirty == 0 and self.unpushed == 0


def pr_states(root: Path, branches: list[str]) -> dict[str, tuple[str, int]]:
    """Map branch -> (state, number), preferring an open PR over merged over closed."""
    out: dict[str, tuple[str, int]] = {}

    def take(items: list[dict]) -> None:
        for pr in items:
            b, st = pr["headRefName"], pr["state"]
            if b not in out or PR_RANK.get(st, 0) > PR_RANK.get(out[b][0], 0):
                out[b] = (st, pr["number"])

    r = subprocess.run(
        ["gh", "pr", "list", "--state", "all", "--limit", "1000", "--json", "headRefName,state,number"],
        cwd=root, capture_output=True, text=True,
    )
    if r.returncode == 0:
        take(json.loads(r.stdout))
    for b in branches:
        if b in out:
            continue
        r = subprocess.run(
            ["gh", "pr", "list", "--state", "all", "--head", b, "--json", "headRefName,state,number"],
            cwd=root, capture_output=True, text=True,
        )
        if r.returncode == 0:
            take(json.loads(r.stdout))
    return out


def survey(root: Path) -> list[Entry]:
    worktrees = git_ops.list_worktrees(root)
    state = read_state(root) if (root / ".lane" / "state.json").exists() else None
    main = os.path.realpath(worktrees[0]["path"]) if worktrees else ""
    others = [w for w in worktrees if os.path.realpath(w["path"]) != main and not w["prunable"]]
    prs = pr_states(root, [w["branch"] for w in others if w["branch"]])

    paths = [os.path.realpath(w["path"]) for w in worktrees]
    entries = []
    for w in others:
        real = os.path.realpath(w["path"])
        st, num = prs.get(w["branch"] or "", (None, None))
        status = git_ops.run_git(["status", "--porcelain"], cwd=w["path"], check=False).stdout
        slot = find_by_path(state, root, w["path"]) if state else None
        entries.append(Entry(
            path=w["path"],
            branch=w["branch"],
            pr_state=st,
            pr_number=num,
            dirty=len([ln for ln in status.splitlines() if ln.strip()]),
            unpushed=git_ops.unpushed_count(w["path"]) if w["branch"] else 0,
            nested=any(real.startswith(p + os.sep) for p in paths if p != main and p != real),
            slot_id=slot.id if slot else None,
            in_use=lease.other_holder(w["path"], session_id="lane-gc") is not None,
        ))
    return entries


def backup_ref(root: Path, name: str, sha: str) -> str:
    stamp = datetime.now().strftime("%Y%m%d")
    ref = f"refs/lane-backup/{stamp}/{name}"
    git_ops.run_git(["update-ref", ref, sha], cwd=root, check=False)
    return ref


def remove(root: Path, e: Entry, include_dirty: bool) -> str:
    """Remove (or, for a lane slot, release) one finished worktree. Returns what happened."""
    if e.slot_id:
        err = release_slot(root, e.slot_id)
        return f"released slot {e.slot_id}" + (f" (failed: {err})" if err else "")

    note = ""
    if e.dirty or e.unpushed:
        if not include_dirty:
            return "skipped: has uncommitted or unpushed work"
        git_ops.run_git(["add", "-A"], cwd=e.path, check=False)
        git_ops.run_git(["commit", "--no-verify", "-qm", "lane gc backup"], cwd=e.path, check=False)
        sha = git_ops.run_git(["rev-parse", "HEAD"], cwd=e.path).stdout.strip()
        note = f", work kept at {backup_ref(root, (e.branch or Path(e.path).name), sha)}"

    r = git_ops.run_git(["worktree", "remove", "--force", e.path], cwd=root, check=False)
    if r.returncode != 0:
        return f"failed: {r.stderr.strip()}"
    if e.branch:
        sha = git_ops.run_git(["rev-parse", e.branch], cwd=root, check=False).stdout.strip()
        if sha:
            backup_ref(root, e.branch, sha)
        git_ops.run_git(["branch", "-D", e.branch], cwd=root, check=False)
    return "removed" + note


def archive_stashes(root: Path) -> int:
    """Move every stash to refs/lane-stash/ and clear the shared stash list.

    The stash list is shared by every worktree, which is how one agent ends up
    popping another's changes. Each one stays recoverable with
    `git stash apply refs/lane-stash/<date>/<n>`.
    """
    r = git_ops.run_git(["stash", "list", "--format=%H %gs"], cwd=root, check=False)
    lines = [ln for ln in r.stdout.splitlines() if ln.strip()]
    if not lines:
        return 0
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    index = root / ".lane" / f"stash-archive-{stamp}.txt"
    index.parent.mkdir(exist_ok=True)
    with open(index, "w") as f:
        for n, ln in enumerate(lines):
            sha, _, msg = ln.partition(" ")
            ref = f"refs/lane-stash/{stamp}/{n}"
            git_ops.run_git(["update-ref", ref, sha], cwd=root)
            f.write(f"{ref}\t{msg}\n")
    git_ops.run_git(["stash", "clear"], cwd=root)
    return len(lines)


def free_bytes(root: Path) -> int:
    return shutil.disk_usage(root).free


def plan(root: Path, entries: list[Entry], state: PoolState | None, include_dirty: bool = False
         ) -> tuple[list[tuple[str, str, str, str]], list[Entry]]:
    """Decide what to clean up. Returns display rows (name, branch, pr, plan) and the
    entries to remove, deepest first.

    Only finished PRs go. Never a worktree a live session is using, a running lane
    agent or a bench slot; unsaved work only with include_dirty (it's backed up first).
    """
    by_id = {w.id: w for w in state.worktrees} if state else {}
    rows, todo, keep = [], [], set()
    for e in entries:
        slot = by_id.get(e.slot_id) if e.slot_id else None
        if e.in_use:
            why = "keep: session using it"
        elif slot and slot.status in ("busy", "claiming", "creating"):
            why = "keep: agent running"
        elif slot and slot.role == "bench":
            why = "keep: bench slot"
        elif slot and not e.finished:
            why = "keep: lane slot"
        elif not e.finished:
            why = "keep: PR open" if e.pr_state == "OPEN" else "keep: no PR"
        elif e.safe:
            why = "release" if e.slot_id else "remove"
        elif include_dirty:
            why = "release" if e.slot_id else "back up + remove"
        else:
            why = "keep: unsaved work"
        if why.startswith("keep"):
            keep.add(os.path.realpath(e.path))
        else:
            todo.append(e)
        pr = f"{e.pr_state.lower()} #{e.pr_number}" if e.pr_state else "no PR"
        name = os.path.relpath(e.path, root.parent) + (" (nested)" if e.nested else "")
        rows.append((name, e.branch or "(detached)", pr, why))
    # Removing a worktree deletes everything under it, including a nested one we're keeping.
    todo = [e for e in todo if not any(k.startswith(os.path.realpath(e.path) + os.sep) for k in keep)]
    todo.sort(key=lambda e: len(e.path), reverse=True)
    return rows, todo
