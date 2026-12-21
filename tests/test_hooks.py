"""Claude Code hooks: stash ban, worktree leases, settings install."""

import io
import json
import os
import subprocess

import pytest

from lane import hooks, lease


@pytest.fixture
def checkout(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    return tmp_path


def run(monkeypatch, capsys, event, payload):
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    code = hooks.main(event)
    return code, capsys.readouterr().out


@pytest.mark.parametrize("cmd", [
    "git stash", "git stash push -m x", "git stash pop", "cd foo && git stash",
    "git -C ../wt stash apply", "echo hi; git stash -u",
])
def test_stash_is_blocked(cmd):
    assert hooks.STASH_RE.search(cmd)


@pytest.mark.parametrize("cmd", ["git stash list", "git stash show -p", "git status", "git log --oneline"])
def test_read_only_git_is_allowed(cmd):
    assert not hooks.STASH_RE.search(cmd)


@pytest.mark.parametrize("cmd,mutating", [
    ("git checkout -b x", True), ("git switch main", True), ("git push", True),
    ("git commit -m 'x'", True), ("gh pr checkout 12", True), ("git -C ../a rebase main", True),
    ("git status", False), ("git diff HEAD", False), ("git log", False), ("git fetch origin", False),
])
def test_mutating_detection(cmd, mutating):
    assert bool(hooks.MUTATING_RE.search(cmd)) is mutating


def test_pre_tool_use_denies_stash(monkeypatch, capsys, checkout):
    code, out = run(monkeypatch, capsys, "pre-tool-use", {
        "tool_name": "Bash", "tool_input": {"command": "git stash"}, "cwd": str(checkout), "session_id": "a",
    })
    assert code == 0
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_second_session_is_blocked_from_changing_checkout(monkeypatch, capsys, checkout):
    monkeypatch.setattr(lease, "agent_pid", lambda: os.getpid())
    run(monkeypatch, capsys, "session-start", {"cwd": str(checkout), "session_id": "first"})

    _, out = run(monkeypatch, capsys, "session-start", {"cwd": str(checkout), "session_id": "second"})
    assert "another Claude session" in out

    _, out = run(monkeypatch, capsys, "pre-tool-use", {
        "tool_name": "Bash", "tool_input": {"command": "git checkout -b mine"}, "cwd": str(checkout), "session_id": "second",
    })
    assert json.loads(out)["hookSpecificOutput"]["permissionDecision"] == "deny"

    _, out = run(monkeypatch, capsys, "pre-tool-use", {
        "tool_name": "Bash", "tool_input": {"command": "git status"}, "cwd": str(checkout), "session_id": "second",
    })
    assert out == ""

    _, out = run(monkeypatch, capsys, "pre-tool-use", {
        "tool_name": "Bash", "tool_input": {"command": "git commit -m x"}, "cwd": str(checkout), "session_id": "first",
    })
    assert out == ""


def test_dead_holder_lease_is_taken_over(monkeypatch, capsys, checkout):
    lease.acquire(checkout, "ghost", pid=2**22 - 1)
    monkeypatch.setattr(lease, "agent_pid", lambda: os.getpid())
    _, out = run(monkeypatch, capsys, "session-start", {"cwd": str(checkout), "session_id": "new"})
    assert out == ""
    assert lease.read_lease(checkout).session_id == "new"


def test_session_end_releases_only_own_lease(monkeypatch, capsys, checkout):
    monkeypatch.setattr(lease, "agent_pid", lambda: os.getpid())
    run(monkeypatch, capsys, "session-start", {"cwd": str(checkout), "session_id": "a"})
    run(monkeypatch, capsys, "session-end", {"cwd": str(checkout), "session_id": "b"})
    assert lease.read_lease(checkout).session_id == "a"
    run(monkeypatch, capsys, "session-end", {"cwd": str(checkout), "session_id": "a"})
    assert lease.read_lease(checkout) is None


def test_hooks_outside_git_do_nothing(monkeypatch, capsys, tmp_path):
    code, out = run(monkeypatch, capsys, "session-start", {"cwd": str(tmp_path), "session_id": "a"})
    assert (code, out) == (0, "")


def test_install_is_idempotent_and_keeps_other_hooks(tmp_path):
    settings = tmp_path / "settings.json"
    other = {"type": "command", "command": "sh -c 'exec entire hooks claude-code session-end'"}
    settings.write_text(json.dumps({"model": "x", "hooks": {"SessionEnd": [{"matcher": "", "hooks": [other]}]}}))

    hooks.install(settings, lane_bin="/bin/lane", pool_worktrees=True)
    hooks.install(settings, lane_bin="/bin/lane", pool_worktrees=True)
    data = json.loads(settings.read_text())
    assert data["model"] == "x"
    assert len(data["hooks"]["WorktreeCreate"]) == 1
    session_end = [h["command"] for e in data["hooks"]["SessionEnd"] for h in e["hooks"]]
    assert other["command"] in session_end and len(session_end) == 2

    hooks.uninstall(settings)
    data = json.loads(settings.read_text())
    assert "WorktreeCreate" not in data["hooks"]
    assert data["hooks"]["SessionEnd"][0]["hooks"] == [other]


def test_install_leaves_claude_worktrees_alone_by_default(tmp_path):
    settings = tmp_path / "settings.json"
    hooks.install(settings, lane_bin="/bin/lane", pool_worktrees=True)
    hooks.install(settings, lane_bin="/bin/lane")
    data = json.loads(settings.read_text())
    assert "WorktreeCreate" not in data["hooks"] and "WorktreeRemove" not in data["hooks"]
    assert "PreToolUse" in data["hooks"] and "SessionStart" in data["hooks"]
