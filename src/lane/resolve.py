"""Turn what the user typed (ticket, PR, branch or a description) into a branch name."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from lane import git_ops
from lane.config import LaneConfig
from lane.pool import branch_prefix, slugify

TICKET_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*-\d+$")
PR_RE = re.compile(r"^(?:#|pr[:-]?\s*)(\d+)$", re.I)
PR_URL_RE = re.compile(r"/pull/(\d+)")


class ResolveError(Exception):
    pass


@dataclass
class Target:
    branch: str
    label: str
    pr: int | None = None
    exists: bool = True  # False: the branch will be created from the base


def resolve(root: Path, cfg: LaneConfig, raw: str) -> Target:
    raw = raw.strip()
    pr = _pr_number(raw)
    if pr is not None:
        return _from_pr(root, pr)

    if _branch_known(root, cfg, raw):
        return Target(branch=raw, label=raw)

    prefix = branch_prefix(cfg)
    if TICKET_RE.match(raw):
        return _from_ticket(root, cfg, raw.upper(), prefix)

    return Target(branch=prefix + slugify(raw, 40), label=raw, exists=False)


def _pr_number(raw: str) -> int | None:
    if m := PR_RE.match(raw):
        return int(m.group(1))
    if m := PR_URL_RE.search(raw):
        return int(m.group(1))
    if raw.isdigit():
        return int(raw)
    return None


def _from_pr(root: Path, number: int) -> Target:
    r = subprocess.run(
        ["gh", "pr", "view", str(number), "--json", "headRefName,title"],
        cwd=root, capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise ResolveError(f"Couldn't read PR #{number}: {r.stderr.strip()}")
    data = json.loads(r.stdout)
    return Target(branch=data["headRefName"], label=f"PR #{number} {data['title']}", pr=number)


def _branch_known(root: Path, cfg: LaneConfig, name: str) -> bool:
    return (
        git_ops.local_branch_exists(f"refs/heads/{name}", cwd=root)
        or git_ops.local_branch_exists(f"refs/remotes/{cfg.remote}/{name}", cwd=root)
    )


def _from_ticket(root: Path, cfg: LaneConfig, ticket: str, prefix: str) -> Target:
    """Reuse the branch already made for this ticket; only invent one if none exists."""
    exact = prefix + ticket
    if _branch_known(root, cfg, exact):
        return Target(branch=exact, label=ticket)

    pattern = re.compile(rf"(^|[-_/]){re.escape(ticket)}($|[-_/])", re.I)
    in_worktrees = [w["branch"] for w in git_ops.list_worktrees(root) if w["branch"] and pattern.search(w["branch"])]
    if len(in_worktrees) == 1:
        return Target(branch=in_worktrees[0], label=ticket)

    r = git_ops.run_git(["for-each-ref", "--format=%(refname:short)", "refs/heads", f"refs/remotes/{cfg.remote}"],
                        cwd=root, check=False)
    names = {n.removeprefix(f"{cfg.remote}/") for n in r.stdout.split() if n != f"{cfg.remote}/HEAD"}
    matches = sorted(n for n in names if pattern.search(n))
    candidates = in_worktrees or matches
    if len(candidates) == 1:
        return Target(branch=candidates[0], label=ticket)
    if len(candidates) > 1:
        raise ResolveError(
            f"{ticket} matches several branches, pass the one you want:\n  " + "\n  ".join(candidates)
        )
    return Target(branch=exact, label=ticket, exists=False)
