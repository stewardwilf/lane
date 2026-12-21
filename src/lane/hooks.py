"""Claude Code hook handlers, run as `lane hook <event>` with the event JSON on stdin.

- session-start / session-end: take and drop the worktree lease
- pre-tool-use (Bash): block `git stash`, and block git commands that change the
  checkout while another live session owns it
- worktree-create / worktree-remove (opt-in, `lane hooks install --pool-worktrees`):
  Claude Code's own worktrees (`--worktree`, subagent isolation) come from the lane
  pool. Without it they're plain git worktrees, exactly as Claude Code makes them.

Every handler fails open: a hook that crashes must never break the session.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path

from lane import git_ops, lease
from lane.config import main_checkout

STASH_RE = re.compile(r"(?:^|[;&|(]\s*|\s)git(?:\s+-[Cc]\s+\S+)*\s+stash\b(?!\s+(?:list|show)\b)")
MUTATING_RE = re.compile(
    r"(?:^|[;&|(]\s*|\s)(?:git(?:\s+-[Cc]\s+\S+)*\s+"
    r"(?:checkout|switch|reset|rebase|merge|pull|push|commit|cherry-pick|revert|am|restore|clean)\b"
    r"|gh\s+pr\s+checkout\b)"
)
GIT_C_RE = re.compile(r"\bgit\s+-C\s+(\S+)")
LEADING_CD_RE = re.compile(r"^\s*cd\s+(\S+)\s*&&")

STASH_REASON = (
    "git stash is blocked by lane: the stash list is shared by every worktree of this repo, so "
    "another agent can pop your changes (or you theirs). Commit the work instead, e.g. "
    "`git commit -am 'WIP' --no-verify`, and squash or amend later. If you need a clean tree to "
    "look at another branch, run `lane open <branch>` to get a separate worktree."
)


def main(event: str) -> int:
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    handler = HANDLERS.get(event)
    if handler is None:
        return 0
    try:
        return handler(payload)
    except Exception as e:  # noqa: BLE001 - never break the session over a lane bug
        if event == "worktree-create":
            print(f"lane: worktree-create failed: {e}", file=sys.stderr)
            return 1
        return 0


def _checkout_of(path: str | None) -> Path | None:
    if not path or not os.path.isdir(path):
        return None
    return git_ops.toplevel(path)


def session_start(p: dict) -> int:
    checkout = _checkout_of(p.get("cwd"))
    if checkout is None:
        return 0
    holder = lease.acquire(checkout, p.get("session_id", ""), lease.agent_pid())
    if holder:
        print(
            f"WARNING from lane: another Claude session (pid {holder.pid}, since {holder.started_at[:16]}) "
            f"is already working in {checkout}. Two sessions in one checkout switch branches under each "
            "other. Do not run git commands that change this checkout. Tell the user, and suggest "
            "`lane open <ticket|PR|branch>` for a separate worktree."
        )
    return 0


def session_end(p: dict) -> int:
    checkout = _checkout_of(p.get("cwd"))
    if checkout:
        lease.release(checkout, p.get("session_id", ""))
    return 0


def pre_tool_use(p: dict) -> int:
    if p.get("tool_name") != "Bash":
        return 0
    command = (p.get("tool_input") or {}).get("command") or ""
    if STASH_RE.search(command):
        return _deny(STASH_REASON)
    if not MUTATING_RE.search(command):
        return 0

    cwd = p.get("cwd") or os.getcwd()
    target = cwd
    if m := GIT_C_RE.search(command):
        target = os.path.join(cwd, os.path.expanduser(_unquote(m.group(1))))
    elif m := LEADING_CD_RE.match(command):
        target = os.path.join(cwd, os.path.expanduser(_unquote(m.group(1))))
    checkout = _checkout_of(target)
    if checkout is None:
        return 0

    session_id = p.get("session_id", "")
    holder = lease.acquire(checkout, session_id, lease.agent_pid())
    if holder:
        return _deny(
            f"lane: another Claude session (pid {holder.pid}, since {holder.started_at[:16]}) owns "
            f"{checkout}. Changing its branch or history from here is what makes agents clash. "
            "Stop and tell the user, or work in your own worktree: `lane open <ticket|PR|branch> -p` "
            "prints its path."
        )
    return 0


def worktree_create(p: dict) -> int:
    from lane import pool
    from lane.state import read_state

    cwd = p.get("cwd") or os.getcwd()
    root = main_checkout(cwd)
    if root is None:
        print("lane: not inside a git repository", file=sys.stderr)
        return 1
    name = p.get("name") or "worktree"

    if not (root / ".lane" / "state.json").exists():
        # No pool here: do what Claude Code would, but always under the main checkout
        # so a session inside a worktree never nests another one inside it.
        dest = root / ".claude" / "worktrees" / name
        start = "HEAD"
        if git_ops.local_branch_exists("refs/remotes/origin/HEAD", cwd=root):
            start = "origin/HEAD"
        git_ops.run_git(["worktree", "add", "-b", f"worktree-{name}", str(dest), start], cwd=root)
        print(dest)
        return 0

    cfg = read_state(root).config
    branch = pool.branch_prefix(cfg) + (name.upper() if re.fullmatch(r"[A-Za-z]+-\d+", name) else pool.slugify(name, 40))
    slot = pool.claim_slot(root, task=f"claude worktree: {name}")
    wt_abs = root / slot.path
    try:
        git_ops.fetch_quiet(cfg.remote, [cfg.base_branch], cwd=wt_abs)
        git_ops.switch_to_branch(branch, cfg.remote, f"{cfg.remote}/{cfg.base_branch}", wt_abs)
    except Exception:
        pool.unclaim(root, slot.id)
        raise
    pool.sync_claude_settings(root, wt_abs)
    pool.update_slot(root, slot.id, status="held", branch=branch, started_at=_now())
    print(wt_abs)
    return 0


def worktree_remove(p: dict) -> int:
    from lane import pool
    from lane.state import read_state

    path = p.get("worktree_path")
    if not path:
        return 0
    root = main_checkout(path) or main_checkout(p.get("cwd"))
    if root is None:
        return 0
    if (root / ".lane" / "state.json").exists():
        slot = pool.find_by_path(read_state(root), root, path)
        if slot:
            err = pool.release_slot(root, slot.id)
            if err:
                print(f"lane: couldn't release {slot.id}: {err}", file=sys.stderr)
            return 0
    r = git_ops.run_git(["worktree", "remove", path], cwd=root, check=False)
    if r.returncode != 0:
        print(f"lane: kept {path}: {r.stderr.strip()}", file=sys.stderr)
    return 0


def _deny(reason: str) -> int:
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": reason,
    }}))
    return 0


def _unquote(s: str) -> str:
    try:
        parts = shlex.split(s)
        return parts[0] if parts else s
    except ValueError:
        return s


def _now() -> str:
    from lane.state import now_iso
    return now_iso()


HANDLERS = {
    "session-start": session_start,
    "session-end": session_end,
    "pre-tool-use": pre_tool_use,
    "worktree-create": worktree_create,
    "worktree-remove": worktree_remove,
}


# ── install into ~/.claude/settings.json ─────────────────────────

HOOK_EVENTS = {
    "SessionStart": ("session-start", None, 15),
    "SessionEnd": ("session-end", None, 15),
    "PreToolUse": ("pre-tool-use", "Bash", 15),
}
POOL_WORKTREE_EVENTS = {
    "WorktreeCreate": ("worktree-create", None, 900),
    "WorktreeRemove": ("worktree-remove", None, 120),
}


def _hook_command(event_arg: str, lane_bin: str) -> str:
    if event_arg == "worktree-create":
        # This one must not fail open: Claude needs a path back.
        return f"{shlex.quote(lane_bin)} hook {event_arg}"
    # Fail open: an old or broken lane must never block the session (exit 2 would block a tool call).
    return f"sh -c '[ -x {lane_bin} ] || exit 0; {lane_bin} hook {event_arg} || exit 0'"


def install(settings_path: Path, lane_bin: str | None = None, pool_worktrees: bool = False) -> None:
    """Install lane's hooks, replacing any earlier lane hooks.

    Claude Code's own worktrees are left alone unless pool_worktrees is set.
    """
    lane_bin = lane_bin or shutil.which("lane") or "lane"
    settings = json.loads(settings_path.read_text()) if settings_path.exists() else {}
    hooks = _strip_lane_hooks(settings.setdefault("hooks", {}))
    events = {**HOOK_EVENTS, **(POOL_WORKTREE_EVENTS if pool_worktrees else {})}
    for event, (arg, matcher, timeout) in events.items():
        entry: dict = {"hooks": [{"type": "command", "command": _hook_command(arg, lane_bin), "timeout": timeout}]}
        if matcher:
            entry["matcher"] = matcher
        hooks.setdefault(event, []).append(entry)
    settings["hooks"] = hooks
    _write(settings_path, settings)


def uninstall(settings_path: Path) -> None:
    if not settings_path.exists():
        return
    settings = json.loads(settings_path.read_text())
    settings["hooks"] = _strip_lane_hooks(settings.get("hooks", {}))
    _write(settings_path, settings)


LANE_HOOK_RE = re.compile(r"lane'? hook (?:" + "|".join(HANDLERS) + r")\b")


def _strip_lane_hooks(hooks: dict) -> dict:
    out = {}
    for event, entries in hooks.items():
        kept = []
        for entry in entries:
            inner = [h for h in entry.get("hooks", []) if not LANE_HOOK_RE.search(h.get("command", ""))]
            if inner:
                kept.append({**entry, "hooks": inner})
        if kept:
            out[event] = kept
    return out


def _write(path: Path, settings: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".lane-tmp")
    tmp.write_text(json.dumps(settings, indent=2) + "\n")
    tmp.replace(path)
