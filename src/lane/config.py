"""Default configuration and loading."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


LANE_DIR = ".lane"
STATE_FILE = "state.json"
LOCK_FILE = "state.lock"
LOGS_DIR = "logs"
WORKTREES_DIR = "worktrees"


@dataclass
class LaneConfig:
    base_branch: str = "main"
    holding_branch: str = "lane/idle"
    remote: str = "origin"
    pool_dir: str = os.path.join(LANE_DIR, WORKTREES_DIR)
    logs_dir: str = os.path.join(LANE_DIR, LOGS_DIR)
    agent_cmd: list[str] = field(default_factory=lambda: ["claude"])
    use_tmux: bool = True
    push_on_release: bool = False
    setup_script: str | None = None
    # Prepended to new branch names, e.g. "stewardwilf-". None means "<gh login>-".
    branch_prefix: str | None = None
    # Hard cap on dev slots. At the cap, lane refuses to add more and points at `lane gc`.
    max_slots: int = 8
    # Extra env written for each bench slot; "{n}" is the slot number.
    bench_env: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "base_branch": self.base_branch,
            "holding_branch": self.holding_branch,
            "remote": self.remote,
            "pool_dir": self.pool_dir,
            "logs_dir": self.logs_dir,
            "agent_cmd": self.agent_cmd,
            "use_tmux": self.use_tmux,
            "push_on_release": self.push_on_release,
            "setup_script": self.setup_script,
            "branch_prefix": self.branch_prefix,
            "max_slots": self.max_slots,
            "bench_env": self.bench_env,
        }

    @classmethod
    def from_dict(cls, d: dict) -> LaneConfig:
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


def find_root(start: Path | str | None = None) -> Path:
    """Find the main checkout of the repo, even when called from inside a worktree.

    `.lane/` lives in the main checkout, so a worktree's own top level is the wrong
    answer: git's common dir is shared by every worktree and sits in the main one.
    """
    root = main_checkout(start)
    if root is None:
        raise SystemExit("fatal: not a git repository (or any parent)")
    return root


def main_checkout(start: Path | str | None = None) -> Path | None:
    import subprocess
    r = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=start or Path.cwd(), capture_output=True, text=True, check=False,
    )
    if r.returncode != 0 or not r.stdout.strip():
        return None
    common = Path(r.stdout.strip())
    return common.parent if common.name == ".git" else common


def lane_dir(root: Path | None = None) -> Path:
    if root is None:
        root = find_root()
    return root / LANE_DIR


def state_path(root: Path | None = None) -> Path:
    return lane_dir(root) / STATE_FILE


def lock_path(root: Path | None = None) -> Path:
    return lane_dir(root) / LOCK_FILE
