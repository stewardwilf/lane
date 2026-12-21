"""Worktree leases — one live agent session per checkout.

The lease lives in the worktree's own git dir (.git for the main checkout,
.git/worktrees/<name> otherwise), so it covers every checkout of the repo whether
lane created it or not, and disappears with the worktree.
"""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import dataclass, asdict
from pathlib import Path

from lane import git_ops
from lane.state import now_iso

LEASE_FILE = "lane-lease.json"


@dataclass
class Lease:
    session_id: str
    pid: int
    cwd: str
    started_at: str


def lease_path(checkout: Path | str) -> Path | None:
    gd = git_ops.git_dir(checkout)
    return gd / LEASE_FILE if gd else None


def read_lease(checkout: Path | str) -> Lease | None:
    p = lease_path(checkout)
    if not p or not p.exists():
        return None
    try:
        return Lease(**json.loads(p.read_text()))
    except (ValueError, TypeError):
        return None


def holder_alive(lease: Lease) -> bool:
    if lease.pid <= 0:
        return False
    try:
        os.kill(lease.pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def other_holder(checkout: Path | str, session_id: str) -> Lease | None:
    """The lease if a different, still-running session holds it."""
    lease = read_lease(checkout)
    if lease and lease.session_id != session_id and holder_alive(lease):
        return lease
    return None


def acquire(checkout: Path | str, session_id: str, pid: int) -> Lease | None:
    """Take the lease unless another live session has it. Returns that other lease, or None on success."""
    holder = other_holder(checkout, session_id)
    if holder:
        return holder
    p = lease_path(checkout)
    if p:
        lease = Lease(session_id=session_id, pid=pid, cwd=str(checkout), started_at=now_iso())
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(lease)))
        tmp.replace(p)
    return None


def release(checkout: Path | str, session_id: str) -> None:
    lease = read_lease(checkout)
    p = lease_path(checkout)
    if lease and p and lease.session_id == session_id:
        p.unlink(missing_ok=True)


def agent_pid() -> int:
    """PID of the agent process that ran this hook.

    Hooks run under a shell spawned by the agent, so walk up the parents until a
    process whose name looks like the agent; fall back to the direct parent.
    """
    pid = os.getppid()
    for _ in range(6):
        r = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)], capture_output=True, text=True)
        parts = r.stdout.strip().split(None, 1)
        if len(parts) != 2:
            break
        ppid, comm = parts
        if "claude" in os.path.basename(comm).lower():
            return pid
        pid = int(ppid)
        if pid <= 1:
            break
    return os.getppid()
