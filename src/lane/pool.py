"""Slot lifecycle — the one place that claims, creates, sets up, releases and reconciles slots."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from lane import git_ops
from lane.config import LaneConfig
from lane.state import PoolState, Worktree, read_state, with_state_lock, now_iso

# A claim older than this never finished (lane crashed mid-dispatch) and is safe to undo.
STALE_CLAIM_SECONDS = 600


class PoolFull(Exception):
    """No idle slot and the pool is at max_slots."""


# ── naming ──────────────────────────────────────────────────────

def branch_prefix(cfg: LaneConfig) -> str:
    """Prefix for new branches. Defaults to "<github login>-", the convention most teams'
    review tooling expects (no slashes)."""
    if cfg.branch_prefix is not None:
        return cfg.branch_prefix
    try:
        r = subprocess.run(["gh", "api", "user", "--jq", ".login"], capture_output=True, text=True, timeout=10)
        login = r.stdout.strip()
        if r.returncode == 0 and login:
            return f"{login}-"
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "lane-"


def slugify(text: str, max_len: int = 30) -> str:
    slug = text.lower().strip()
    slug = re.sub(r"[^a-z0-9\s-]", "", slug)
    slug = re.sub(r"[\s-]+", "-", slug)
    slug = slug.strip("-")[:max_len].rstrip("-")
    return slug or "task"


def holding_branch(cfg: LaneConfig, wt_id: str) -> str:
    return f"{cfg.holding_branch}/{wt_id}"


# ── claim ───────────────────────────────────────────────────────

def claim_slot(root: Path, task: str | None = None, role: str = "dev", grow: bool = True) -> Worktree:
    """Atomically claim an idle slot of `role`, adding one if the pool is under its cap.

    The slot comes back in status "claiming"; callers move it on with `update_slot`.
    Raises PoolFull when there's nothing to claim.
    """
    with with_state_lock(root) as state:
        for wt in state.worktrees:
            if wt.status == "idle" and wt.role == role:
                wt.status = "claiming"
                wt.task = task
                wt.claimed_at = now_iso()
                return Worktree.from_dict(wt.to_dict())
        dev_count = sum(1 for w in state.worktrees if w.role == "dev")
        if not grow or (role == "dev" and dev_count >= state.config.max_slots):
            raise PoolFull(
                f"No idle {role} slots and the pool is at its cap of {state.config.max_slots}. "
                "Run `lane gc` to free merged ones, or `lane release <id>`."
            )
    wt_id = add_slot(root, role=role)
    with with_state_lock(root) as state:
        wt = find(state, wt_id)
        wt.status = "claiming"
        wt.task = task
        wt.claimed_at = now_iso()
        return Worktree.from_dict(wt.to_dict())


def update_slot(root: Path, wt_id: str, **fields) -> None:
    with with_state_lock(root) as state:
        wt = find(state, wt_id)
        if wt:
            for k, v in fields.items():
                setattr(wt, k, v)


def unclaim(root: Path, wt_id: str) -> None:
    """Undo a claim that failed before anything ran in the slot."""
    with with_state_lock(root) as state:
        wt = find(state, wt_id)
        if wt and wt.status == "claiming":
            wt.status = "idle"
            wt.task = None
            wt.claimed_at = None
            wt.branch = holding_branch(state.config, wt.id)


def find(state: PoolState, wt_id: str) -> Worktree | None:
    return next((w for w in state.worktrees if w.id == wt_id), None)


def find_by_path(state: PoolState, root: Path, path: str | Path) -> Worktree | None:
    target = os.path.realpath(path)
    for wt in state.worktrees:
        if os.path.realpath(root / wt.path) == target:
            return wt
    return None


# ── create ──────────────────────────────────────────────────────

def add_slot(root: Path, role: str = "dev") -> str:
    """Create a new slot and register it as idle. Returns its id.

    The id is reserved in state (status "creating") before anything touches git, so
    two adds running at once never pick the same name, and a failed add is undone.
    """
    with with_state_lock(root) as state:
        cfg = state.config
        prefix = "bench" if role == "bench" else "wt"
        taken = {w.id for w in state.worktrees}
        taken |= {p.name for p in (root / cfg.pool_dir).glob(f"{prefix}-*")}
        n = 1
        while f"{prefix}-{n:02d}" in taken:
            n += 1
        wt_id = f"{prefix}-{n:02d}"
        wt_rel = os.path.join(cfg.pool_dir, wt_id)
        state.worktrees.append(Worktree(
            id=wt_id, path=wt_rel, status="creating", role=role,
            branch=holding_branch(cfg, wt_id), claimed_at=now_iso(),
        ))

    try:
        git_ops.fetch_quiet(cfg.remote, [cfg.base_branch], cwd=root)
        create_slot_checkout(root, root / wt_rel, holding_branch(cfg, wt_id), f"{cfg.remote}/{cfg.base_branch}", cfg)
    except Exception as e:
        discard_slot_checkout(root, root / wt_rel, holding_branch(cfg, wt_id))
        with with_state_lock(root) as locked:
            locked.worktrees = [w for w in locked.worktrees if w.id != wt_id]
        detail = getattr(e, "stderr", None) or str(e)
        raise RuntimeError(f"Couldn't create {wt_id}: {detail.strip()}") from e

    update_slot(root, wt_id, status="idle", claimed_at=None, last_released_at=now_iso())
    sync_claude_settings(root, root / wt_rel)
    run_setup(root, root / wt_rel, cfg)
    return wt_id


def discard_slot_checkout(root: Path, path: Path, branch: str) -> None:
    """Remove a slot's checkout and holding branch, whatever state it was left in."""
    git_ops.run_git(["worktree", "remove", "--force", str(path)], cwd=root, check=False)
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
    git_ops.run_git(["worktree", "prune"], cwd=root, check=False)
    git_ops.run_git(["branch", "-D", branch], cwd=root, check=False)


def create_slot_checkout(root: Path, dest: Path, branch: str, start: str, cfg: LaneConfig) -> None:
    """Create a worktree at dest. On macOS the files are APFS clones of the main checkout,
    so a new slot (node_modules, generated files and all) costs almost no disk until it diverges."""
    if sys.platform != "darwin":
        git_ops.create_worktree(str(dest), branch, start, cwd=root)
        return

    git_ops.run_git(["worktree", "add", "--no-checkout", "-B", branch, str(dest), start], cwd=root)
    exclude = {".git", ".lane", cfg.pool_dir.rstrip("/"), ".claude/worktrees"}
    try:
        clone_tree(root, dest, exclude)
    except OSError:
        pass  # A partial clone is fine: the reset below writes whatever is missing.
    # Index the target commit, let git notice which cloned files already match it,
    # then rewrite only the ones that don't and drop untracked strays (ignored files stay).
    git_ops.run_git(["reset", "--quiet", "--mixed", "HEAD"], cwd=dest)
    git_ops.run_git(["update-index", "--refresh", "-q"], cwd=dest, check=False)
    git_ops.run_git(["reset", "--quiet", "--hard", "HEAD"], cwd=dest)
    git_ops.run_git(["clean", "-fdq"], cwd=dest, check=False)


def clone_tree(src: Path, dst: Path, exclude: set[str], rel: str = "") -> None:
    """Copy-on-write clone src into dst, skipping excluded relative paths and any nested
    checkout (a `.git` file or dir), which would otherwise impersonate that worktree."""
    for entry in os.scandir(src):
        rel_path = f"{rel}/{entry.name}" if rel else entry.name
        if rel_path in exclude:
            continue
        target = dst / entry.name
        if target.exists() or target.is_symlink():
            continue
        if entry.is_dir(follow_symlinks=False):
            if rel and (Path(entry.path) / ".git").exists():
                continue
            if any(e.startswith(rel_path + "/") for e in exclude):
                target.mkdir(exist_ok=True)
                clone_tree(Path(entry.path), target, exclude, rel_path)
                continue
        subprocess.run(["cp", "-c", "-R", "-p", entry.path, str(target)], check=False, capture_output=True)


def run_setup(root: Path, wt_abs: Path, cfg: LaneConfig) -> bool:
    """Run the configured setup (install, generate...) in a slot. A path to a script runs
    that script; anything else runs as a shell command."""
    if not cfg.setup_script:
        return True
    script = cfg.setup_script
    candidate = Path(script).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    cmd = ["bash", str(candidate)] if candidate.is_file() else ["bash", "-c", script]
    return subprocess.run(cmd, cwd=wt_abs, check=False).returncode == 0


def sync_claude_settings(root: Path, wt_abs: Path) -> None:
    """Copy local Claude settings into a slot so permissions carry over.

    Only files the slot's branch doesn't track: overwriting a tracked settings.json
    leaves a diff that ends up committed to the task branch.
    """
    src_dir = root / ".claude"
    if not src_dir.exists() or not wt_abs.exists():
        return
    for name in ["settings.json", "settings.local.json"]:
        src = src_dir / name
        rel = f".claude/{name}"
        if src.exists() and not git_ops.is_tracked(rel, cwd=wt_abs):
            (wt_abs / ".claude").mkdir(exist_ok=True)
            shutil.copy2(src, wt_abs / rel)


# ── release ─────────────────────────────────────────────────────

def release_slot(root: Path, wt_id: str) -> str | None:
    """Save any work, then put the slot back on its holding branch at the latest base.

    Returns an error message, in which case the slot is marked "error" (never "idle"),
    so a half-reset slot is never handed to the next task with someone else's changes.
    """
    state = read_state(root)
    wt = find(state, wt_id)
    if wt is None:
        return f"{wt_id} not found"
    if wt.status == "idle":
        return None
    cfg = state.config
    wt_abs = root / wt.path

    # A shell session (bench or a held slot) goes with the slot; a running agent is stopped first by the caller.
    if wt.tmux_session and wt.status != "busy":
        subprocess.run(["tmux", "kill-session", "-t", wt.tmux_session], capture_output=True, check=False)

    err = None
    try:
        if wt.role == "dev" and git_ops.has_uncommitted_changes(cwd=wt_abs):
            current = git_ops.run_git(["branch", "--show-current"], cwd=wt_abs).stdout.strip()
            if current and not current.startswith(cfg.holding_branch + "/"):
                git_ops.add_all(cwd=wt_abs)
                git_ops.commit(f"WIP: {wt.task or 'unknown task'} [lane autosave]", cwd=wt_abs, no_verify=True)
        if cfg.push_on_release and wt.branch and wt.role == "dev":
            git_ops.run_git(["push", "-u", cfg.remote, wt.branch], cwd=wt_abs, check=False)
        git_ops.fetch_quiet(cfg.remote, [cfg.base_branch], cwd=wt_abs)
        git_ops.run_git(["reset", "--quiet", "--hard"], cwd=wt_abs)
        git_ops.checkout_new_branch(holding_branch(cfg, wt_id), f"{cfg.remote}/{cfg.base_branch}", cwd=wt_abs)
        git_ops.run_git(["clean", "-fdq"], cwd=wt_abs, check=False)
    except subprocess.CalledProcessError as e:
        err = (e.stderr or str(e)).strip()

    with with_state_lock(root) as locked:
        w = find(locked, wt_id)
        if w is None:
            return err
        if err:
            w.status = "error"
            w.task = f"release failed: {err.splitlines()[-1] if err else ''}"
            return err
        w.status = "idle"
        w.branch = holding_branch(cfg, wt_id)
        w.task = w.task_id = w.pid = w.tmux_session = w.log_path = w.started_at = w.claimed_at = None
        w.last_released_at = now_iso()
    return None


# ── reconcile ───────────────────────────────────────────────────

def reconcile(root: Path) -> list[str]:
    """Bring state.json back in line with what git actually has. Returns notes.

    - a slot whose directory git no longer knows about is recreated
    - a claim that never finished is undone
    - a slot's recorded branch follows whatever its checkout is really on
    """
    notes: list[str] = []
    state = read_state(root)
    now = datetime.now(timezone.utc)

    # An add that died part way (lane killed, laptop slept) leaves a "creating" entry
    # or, from older versions, a directory in the pool that state doesn't know about.
    stale = [w for w in state.worktrees if w.status == "creating" and w.claimed_at
             and (now - datetime.fromisoformat(w.claimed_at)).total_seconds() > STALE_CLAIM_SECONDS]
    known = {w.id for w in state.worktrees}
    pool_root = root / state.config.pool_dir
    orphans = [p for p in pool_root.iterdir() if p.is_dir() and p.name not in known] if pool_root.exists() else []
    for w in stale:
        discard_slot_checkout(root, root / w.path, holding_branch(state.config, w.id))
        notes.append(f"{w.id}: removed a slot whose creation never finished")
    for p in orphans:
        discard_slot_checkout(root, p, holding_branch(state.config, p.name))
        notes.append(f"{p.name}: removed a half-built slot lane wasn't tracking")
    if stale:
        with with_state_lock(root) as locked:
            gone = {w.id for w in stale}
            locked.worktrees = [w for w in locked.worktrees if w.id not in gone]
        state = read_state(root)

    live = {os.path.realpath(w["path"]): w for w in git_ops.list_worktrees(root) if not w["prunable"]}
    missing = [w.id for w in state.worktrees
               if w.status != "creating" and os.path.realpath(root / w.path) not in live]
    if missing:
        git_ops.run_git(["worktree", "prune"], cwd=root, check=False)
        git_ops.fetch_quiet(state.config.remote, [state.config.base_branch], cwd=root)
    for wt_id in missing:
        wt = find(state, wt_id)
        try:
            create_slot_checkout(root, root / wt.path, holding_branch(state.config, wt_id),
                                 f"{state.config.remote}/{state.config.base_branch}", state.config)
            notes.append(f"{wt_id}: directory was gone, recreated it")
            update_slot(root, wt_id, status="idle", branch=holding_branch(state.config, wt_id),
                        task=None, task_id=None, pid=None, tmux_session=None, started_at=None)
        except subprocess.CalledProcessError as e:
            notes.append(f"{wt_id}: directory is gone and recreating it failed: {(e.stderr or '').strip()}")
            update_slot(root, wt_id, status="missing")
        live = {os.path.realpath(w["path"]): w for w in git_ops.list_worktrees(root)}

    with with_state_lock(root) as locked:
        for wt in locked.worktrees:
            info = live.get(os.path.realpath(root / wt.path))
            if wt.status == "claiming" and wt.claimed_at:
                age = (now - datetime.fromisoformat(wt.claimed_at)).total_seconds()
                if age > STALE_CLAIM_SECONDS:
                    wt.status = "idle"
                    wt.claimed_at = None
                    notes.append(f"{wt.id}: undid a claim that never finished")
            if info and wt.role == "dev" and info["branch"] and info["branch"] != wt.branch:
                wt.branch = info["branch"]
    return notes
