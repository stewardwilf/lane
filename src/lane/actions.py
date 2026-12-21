"""Open and bench, shared by the CLI and the dashboard.

Each takes a `log` callback for progress lines and raises ActionError with a
message fit to show the user.
"""

from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from lane import git_ops, pool
from lane.config import LaneConfig, lane_dir
from lane.resolve import ResolveError, resolve
from lane.runner import is_tmux_session_alive, spawn_subprocess, spawn_tmux, tmux_available
from lane.state import now_iso, read_state

Log = Callable[[str], None]


class ActionError(Exception):
    pass


@dataclass
class Opened:
    path: str
    branch: str
    wt_id: str | None = None  # None when the branch is open in a worktree lane doesn't manage
    reused: bool = False
    busy_pid: int | None = None  # a live Claude session already working there
    notes: list[str] = field(default_factory=list)


@dataclass
class Benched:
    wt_id: str
    path: str
    branch: str
    sha: str
    label: str
    env_file: Path


def open_target(root: Path, target: str, *, start_claude: bool = False, prompt: str | None = None,
                setup: bool = True, log: Log = lambda _: None) -> Opened:
    """Get a worktree on the branch for `target`, reusing the one that already has it."""
    for note in pool.reconcile(root):
        log(note)
    state = read_state(root)
    cfg = state.config
    try:
        t = resolve(root, cfg, target)
    except ResolveError as e:
        raise ActionError(str(e)) from e

    existing = git_ops.worktree_for_branch(t.branch, cwd=root)
    if existing:
        from lane.lease import holder_alive, read_lease
        lease = read_lease(existing)
        slot = pool.find_by_path(state, root, existing)
        return Opened(path=existing, branch=t.branch, wt_id=slot.id if slot else None, reused=True,
                      busy_pid=lease.pid if lease and holder_alive(lease) else None)

    try:
        slot = pool.claim_slot(root, task=t.label)
    except pool.PoolFull as e:
        raise ActionError(str(e)) from e

    wt_abs = root / slot.path
    log(f"{slot.id}: switching to {t.branch}")
    try:
        git_ops.fetch_quiet(cfg.remote, [cfg.base_branch], cwd=wt_abs)
        if t.exists:
            git_ops.fetch_quiet(cfg.remote, [t.branch], cwd=wt_abs)
        note = git_ops.switch_to_branch(t.branch, cfg.remote, f"{cfg.remote}/{cfg.base_branch}", wt_abs)
    except subprocess.CalledProcessError as e:
        pool.unclaim(root, slot.id)
        raise ActionError(f"Git setup failed: {(e.stderr or '').strip()}") from e

    result = Opened(path=str(wt_abs), branch=t.branch, wt_id=slot.id)
    if note:
        result.notes.append(note)
    pool.sync_claude_settings(root, wt_abs)
    pool.update_slot(root, slot.id, status="held", branch=t.branch, task=t.label, started_at=now_iso())

    if setup and cfg.setup_script:
        log(f"{slot.id}: running setup")
        if not pool.run_setup(root, wt_abs, cfg):
            result.notes.append("setup failed — the slot is open but may need an install")

    if start_claude or prompt:
        start_agent(root, slot.id, prompt or "")
    return result


def bench_target(root: Path, target: str, *, slot_id: str | None = None, setup: bool = True,
                 log: Log = lambda _: None) -> Benched:
    """Check out the pushed tip of `target` detached in a bench slot and set it up."""
    state = read_state(root)
    cfg = state.config
    try:
        t = resolve(root, cfg, target)
    except ResolveError as e:
        raise ActionError(str(e)) from e
    if not t.exists:
        raise ActionError(f"{target} has no branch on {cfg.remote} yet — push it first.")

    benches = [w for w in state.worktrees if w.role == "bench" and w.status != "creating"]
    if slot_id:
        slot = pool.find(state, slot_id)
        if slot is None or slot.role != "bench":
            raise ActionError(f"{slot_id} isn't a bench slot.")
    else:
        same = [w for w in benches if w.branch == t.branch]
        idle = [w for w in benches if w.status == "idle"]
        lru = sorted(benches, key=lambda w: w.started_at or "")
        slot = (same or idle or lru or [None])[0]
        if slot is None:
            log("no bench slots yet, adding one")
            slot = pool.find(read_state(root), pool.add_slot(root, role="bench"))

    wt_abs = root / slot.path
    if not git_ops.fetch_quiet(cfg.remote, [t.branch], cwd=wt_abs):
        raise ActionError(f"Couldn't fetch {cfg.remote}/{t.branch}.")
    try:
        git_ops.run_git(["checkout", "--quiet", "--force", "--detach", f"{cfg.remote}/{t.branch}"], cwd=wt_abs)
    except subprocess.CalledProcessError as e:
        raise ActionError(f"Checkout failed: {(e.stderr or '').strip()}") from e
    git_ops.run_git(["clean", "-fdq"], cwd=wt_abs, check=False)
    sha = git_ops.get_short_hash(cwd=wt_abs)
    log(f"{slot.id}: {t.label} @ {sha}")

    env_file = write_bench_env(root, cfg, slot.id)
    pool.sync_claude_settings(root, wt_abs)
    pool.update_slot(root, slot.id, status="bench", branch=t.branch, task=f"{t.label} @ {sha}", started_at=now_iso())

    if setup and cfg.setup_script:
        log(f"{slot.id}: running setup")
        if not pool.run_setup(root, wt_abs, cfg):
            log(f"{slot.id}: setup failed")
    return Benched(wt_id=slot.id, path=str(wt_abs), branch=t.branch, sha=sha, label=t.label, env_file=env_file)


def write_bench_env(root: Path, cfg: LaneConfig, wt_id: str) -> Path:
    n = int(wt_id.rsplit("-", 1)[-1])
    env = {"LANE_BENCH_SLOT": str(n), **{k: v.format(n=n) for k, v in cfg.bench_env.items()}}
    env_file = lane_dir(root) / "bench" / f"{wt_id}.env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("".join(f"export {k}={shlex.quote(v)}\n" for k, v in env.items()))
    return env_file


def tmux_session_name(root: Path, wt_id: str) -> str:
    return f"lane-{root.name}-{wt_id}"


def start_agent(root: Path, wt_id: str, prompt: str) -> int:
    """Start the agent in a slot (tmux when available) and mark it busy."""
    state = read_state(root)
    cfg = state.config
    wt = pool.find(state, wt_id)
    wt_abs = str(root / wt.path)
    log_file = os.path.join(str(root), cfg.logs_dir, f"{wt_id}.log")
    Path(log_file).parent.mkdir(parents=True, exist_ok=True)
    session = tmux_session_name(root, wt_id)
    if wt.tmux_session and is_tmux_session_alive(wt.tmux_session):
        subprocess.run(["tmux", "kill-session", "-t", wt.tmux_session], capture_output=True, check=False)
    pool.update_slot(root, wt_id, status="busy", tmux_session=session, log_path=log_file,
                     started_at=wt.started_at or now_iso())
    if cfg.use_tmux and tmux_available():
        pid = spawn_tmux(session_name=session, wt_id=wt_id, wt_path=wt_abs, log_path=log_file,
                         agent_cmd=list(cfg.agent_cmd), task=prompt, root=root)
    else:
        pid = spawn_subprocess(wt_id=wt_id, wt_path=wt_abs, log_path=log_file,
                               agent_cmd=list(cfg.agent_cmd), task=prompt, root=root)
    pool.update_slot(root, wt_id, pid=pid)
    return pid


def start_shell(root: Path, wt_id: str) -> str:
    """Make sure a slot has a tmux session; add a shell window to it. Returns the session name.

    Bench slots get their env file sourced so the ports are already set.
    """
    state = read_state(root)
    wt = pool.find(state, wt_id)
    wt_abs = str(root / wt.path)
    env_file = lane_dir(root) / "bench" / f"{wt_id}.env"
    shell = os.environ.get("SHELL", "/bin/zsh")
    cmd = f". {shlex.quote(str(env_file))}; exec {shell}" if wt.role == "bench" and env_file.exists() else f"exec {shell}"

    session = wt.tmux_session
    if session and is_tmux_session_alive(session):
        subprocess.run(["tmux", "new-window", "-t", session, "-c", wt_abs, cmd], capture_output=True, check=False)
        return session
    session = tmux_session_name(root, wt_id)
    subprocess.run(["tmux", "new-session", "-d", "-s", session, "-c", wt_abs, cmd], capture_output=True, check=False)
    pool.update_slot(root, wt_id, tmux_session=session)
    return session
