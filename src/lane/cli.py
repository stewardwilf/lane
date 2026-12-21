"""CLI commands — the full lane surface."""

from __future__ import annotations

import os
import secrets
import subprocess
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from lane import __version__
from lane.config import LaneConfig, find_root, lane_dir, LANE_DIR
from lane.state import PoolState, Worktree, read_state, write_state, with_state_lock, now_iso
from lane import git_ops, pool
from lane.runner import tmux_available, spawn_tmux, spawn_subprocess, kill_agent
from lane.recovery import check_stale_workers

app = typer.Typer(
    name="lane",
    help="A worktree pool manager for parallel AI coding agents.",
    no_args_is_help=True,
    add_completion=False,
)
console = Console()

# ── init ────────────────────────────────────────────────────────

@app.command()
def init(
    count: int = typer.Option(4, "--count", "-n", help="Number of worktrees to create."),
    base: str = typer.Option("main", "--base", "-b", help="Base branch to fork tasks from."),
    holding: str = typer.Option("lane/idle", "--holding", help="Holding branch for idle worktrees."),
    remote: str = typer.Option("origin", "--remote", help="Git remote name."),
    agent_cmd: str = typer.Option("claude", "--agent-cmd", help="Agent command (space-separated)."),
    setup_script: str = typer.Option(None, "--setup-script", help="Script path or shell command run in each slot after creation and on `lane open`."),
    branch_prefix: str = typer.Option(None, "--branch-prefix", help="Prefix for new branches (default: '<gh login>-')."),
    max_slots: int = typer.Option(8, "--max-slots", help="Hard cap on dev slots."),
    bench: int = typer.Option(0, "--bench", help="Bench slots to create for screenshots and test runs."),
):
    """Initialise a lane pool in the current git repo."""
    root = find_root()
    ld = lane_dir(root)

    if (ld / "state.json").exists():
        console.print("[yellow]Pool already initialised.[/yellow] Run [bold]lane destroy[/bold] first to reinitialise.")
        raise typer.Exit(1)

    _ensure_tmux()

    console.print(f"Fetching from {remote}...")
    git_ops.fetch(remote, cwd=root)

    # Clean up any stale worktree refs and holding branches from a previous init
    git_ops.run_git(["worktree", "prune"], cwd=root, check=False)
    stale = git_ops.run_git(["branch", "--list", f"{holding}/*"], cwd=root, check=False)
    for line in stale.stdout.strip().splitlines():
        branch = line.strip().lstrip("+ *")
        if branch:
            git_ops.run_git(["branch", "-D", branch], cwd=root, check=False)

    remote_base = f"{remote}/{base}"
    if not git_ops.local_branch_exists(remote_base, cwd=root):
        console.print(f"[red]Branch {remote_base} not found.[/red]")
        raise typer.Exit(1)

    gitignore = root / ".gitignore"
    ignore_entry = LANE_DIR + "/"
    if gitignore.exists():
        content = gitignore.read_text()
        if ignore_entry not in content:
            console.print(f"Adding [bold]{ignore_entry}[/bold] to .gitignore")
            with open(gitignore, "a") as f:
                f.write(f"\n{ignore_entry}\n")
    else:
        gitignore.write_text(f"{ignore_entry}\n")

    ld.mkdir(parents=True, exist_ok=True)
    (ld / "logs").mkdir(exist_ok=True)
    (ld / "worktrees").mkdir(exist_ok=True)

    cfg = LaneConfig(
        base_branch=base,
        holding_branch=holding,
        remote=remote,
        pool_dir=os.path.join(LANE_DIR, "worktrees"),
        logs_dir=os.path.join(LANE_DIR, "logs"),
        agent_cmd=agent_cmd.split(),
        use_tmux=tmux_available(),
        setup_script=setup_script,
        branch_prefix=branch_prefix,
        max_slots=max_slots,
    )
    write_state(PoolState(version=1, config=cfg, worktrees=[]), root)

    for i in range(count + bench):
        role = "dev" if i < count else "bench"
        console.print(f"  Creating {role} slot...")
        wt_id = pool.add_slot(root, role=role)
        console.print(f"  [green]✓[/green] {wt_id}")

    console.print(f"\n[green]Pool initialised with {count} dev and {bench} bench slots.[/green]")
    console.print(f"  Base:    {base}")
    console.print(f"  Holding: {holding}")
    console.print(f"  Agent:   {' '.join(cfg.agent_cmd)}")
    if not cfg.use_tmux:
        console.print("  [yellow]tmux not found — attach/detach will be unavailable.[/yellow]")


# ── task ────────────────────────────────────────────────────────

@app.command()
def task(
    description: str = typer.Argument(..., help="Task description for the agent."),
    task_id: str = typer.Option(None, "--id", help="Custom task ID (default: random hex)."),
    branch_prefix: str = typer.Option(None, "--branch-prefix", help="Branch name prefix (default: the pool's, usually '<gh login>-')."),
    background: bool = typer.Option(False, "--background", "--bg", help="Dispatch and return immediately."),
):
    """Dispatch a task to an idle worktree."""
    root = find_root()

    if task_id is None:
        task_id = "t-" + secrets.token_hex(4)
    prefix = branch_prefix if branch_prefix is not None else pool.branch_prefix(read_state(root).config)
    branch_name = f"{prefix}{_slugify(description)}"

    _step("Claiming a slot and creating the branch")
    wt_id, err = _dispatch(root, branch_name, description, task_id, description)
    if err:
        console.print(f"[red]  {err}[/red]")
        raise typer.Exit(75 if "No idle" in err else 1)
    _done(f"Agent running in [bold]{wt_id}[/bold] on [dim]{branch_name}[/dim]")

    if background:
        console.print(f"\n  [dim]Task ID[/dim]  {task_id}")
        console.print(f"  [dim]Attach[/dim]   lane attach {wt_id}")
        console.print(f"  [dim]Logs[/dim]     lane logs {wt_id} -f")
        return

    console.print()
    state = read_state(root)
    wt = _find_worktree(state, wt_id)
    _stream_log(root, wt_id, wt.log_path, description, branch_name, task_id)


# ── status ──────────────────────────────────────────────────────

@app.command()
def status(
    watch: bool = typer.Option(False, "--watch", "-w", help="Continuously refresh."),
    fmt: str = typer.Option("table", "--format", "-f", help="Output format: table or json."),
):
    """Show pool status."""
    import json as json_mod
    import time

    root = find_root()

    for note in pool.reconcile(root):
        console.print(f"[yellow]{note}[/yellow]")

    while True:
        state = read_state(root)
        if check_stale_workers(state, root):
            state = read_state(root)

        if fmt == "json":
            console.print_json(json_mod.dumps(state.to_dict()))
        else:
            _print_status_table(state)

        if not watch:
            break
        time.sleep(2)


# ── dashboard ───────────────────────────────────────────────────

@app.command()
def dashboard():
    """Open the TUI dashboard."""
    from lane.tui.app import LaneDashboard
    root = find_root()
    dash = LaneDashboard(root=root)
    dash.run()


# ── logs ────────────────────────────────────────────────────────

@app.command()
def logs(
    wt_id: str = typer.Argument(..., help="Worktree ID (e.g. wt-01)."),
    follow: bool = typer.Option(False, "--follow", "-f", help="Follow log output."),
):
    """Tail logs for a worktree."""
    root = find_root()
    state = read_state(root)
    wt = _find_worktree(state, wt_id)

    if not wt.log_path:
        console.print(f"[yellow]No log file for {wt_id}.[/yellow]")
        raise typer.Exit(1)

    log_file = Path(wt.log_path)
    if not log_file.exists():
        console.print(f"[yellow]Log file not found: {log_file}[/yellow]")
        raise typer.Exit(1)

    args = ["tail"]
    if follow:
        args.append("-f")
    args.extend(["-n", "100", str(log_file)])

    try:
        subprocess.run(args)
    except KeyboardInterrupt:
        pass


# ── attach ──────────────────────────────────────────────────────

@app.command()
def attach(
    wt_id: str = typer.Argument(..., help="Worktree ID to attach to."),
):
    """Attach to a worktree's tmux session."""
    root = find_root()
    state = read_state(root)
    wt = _find_worktree(state, wt_id)

    if not wt.tmux_session:
        console.print(f"[yellow]No tmux session for {wt_id}.[/yellow]")
        raise typer.Exit(1)

    os.execvp("tmux", ["tmux", "attach-session", "-t", wt.tmux_session])


# ── stop ────────────────────────────────────────────────────────

@app.command()
def stop(
    wt_id: str = typer.Argument(..., help="Worktree ID to stop."),
):
    """Kill the agent process in a worktree (wrapper auto-releases)."""
    root = find_root()
    state = read_state(root)
    wt = _find_worktree(state, wt_id)

    if wt.status not in ("busy", "error"):
        console.print(f"[yellow]{wt_id} is {wt.status}, not running.[/yellow]")
        raise typer.Exit(1)

    console.print(f"Stopping agent in [bold]{wt_id}[/bold]...")
    kill_agent(wt.pid, wt.tmux_session)
    console.print("[green]Stopped.[/green]")


# ── release ─────────────────────────────────────────────────────

@app.command()
def release(
    wt_id: str = typer.Argument(..., help="Worktree ID to release."),
):
    """Manually release a worktree back to idle."""
    root = find_root()
    err = pool.release_slot(root, wt_id)
    if err:
        console.print(f"[red]Couldn't release {wt_id}:[/red] {err}\nIt's marked ERROR so nothing else gets dispatched to it.")
        raise typer.Exit(1)
    console.print(f"[green]Released {wt_id}.[/green]")


# ── mark-done (internal) ────────────────────────────────────────

@app.command(name="mark-done", hidden=True)
def mark_done(
    wt_id: str = typer.Argument(..., help="Worktree ID."),
):
    """Internal: called by wrapper.sh when agent exits. Keeps worktree claimed."""
    root = find_root()
    with with_state_lock(root) as state:
        wt = _find_worktree_safe(state, wt_id)
        if wt and wt.status == "busy":
            wt.status = "done"
            wt.pid = None
            wt.tmux_session = None


# ── continue ────────────────────────────────────────────────────

@app.command(name="continue")
def continue_task(
    wt_id: str = typer.Argument(..., help="Worktree ID to continue working in."),
    prompt: str = typer.Argument(None, help="Optional follow-up prompt for Claude."),
):
    """Start a new Claude session in a worktree that's done but not released."""
    root = find_root()
    wt_id, err = _continue_worktree(root, wt_id, prompt)
    if err:
        console.print(f"[red]{err}[/red]")
        raise typer.Exit(1)
    console.print(f"[green]Continued {wt_id}[/green] — use `lane attach {wt_id}` to interact.")


# ── destroy ─────────────────────────────────────────────────────

@app.command()
def destroy(
    force: bool = typer.Option(False, "--force", help="Force destroy even with busy worktrees."),
):
    """Remove all worktrees and lane state."""
    root = find_root()
    state = read_state(root)

    busy = [w for w in state.worktrees if w.status in ("busy", "done")]
    if busy and not force:
        console.print(f"[red]{len(busy)} worktree(s) are in use.[/red] Use --force to destroy anyway.")
        raise typer.Exit(1)

    for wt in state.worktrees:
        if wt.status == "busy" and wt.pid:
            kill_agent(wt.pid, wt.tmux_session)

    for wt in state.worktrees:
        wt_abs = str(root / wt.path)
        console.print(f"  Removing worktree [bold]{wt.id}[/bold]...")
        git_ops.remove_worktree(wt_abs, cwd=root, force=True)

    # Prune stale worktree refs and delete holding branches
    git_ops.run_git(["worktree", "prune"], cwd=root, check=False)
    for wt in state.worktrees:
        branch = f"{state.config.holding_branch}/{wt.id}"
        git_ops.run_git(["branch", "-D", branch], cwd=root, check=False)

    import shutil
    ld = lane_dir(root)
    if ld.exists():
        shutil.rmtree(ld)

    console.print("[green]Pool destroyed.[/green]")


# ── add ─────────────────────────────────────────────────────────

@app.command(name="add")
def add_wt():
    """Add a new worktree to the pool."""
    root = find_root()
    wt_id, err = add_worktree_headless(root)
    if err:
        console.print(f"[red]{err}[/red]")
        raise typer.Exit(1)
    console.print(f"[green]Added {wt_id}.[/green]")


# ── remove ──────────────────────────────────────────────────────

@app.command(name="remove")
def remove_wt(
    wt_id: str = typer.Argument(..., help="Worktree ID to remove (must be idle)."),
):
    """Remove a worktree from the pool."""
    root = find_root()
    err = remove_worktree_headless(root, wt_id)
    if err:
        console.print(f"[red]{err}[/red]")
        raise typer.Exit(1)
    console.print(f"[green]Removed {wt_id}.[/green]")


# ── open ────────────────────────────────────────────────────────

@app.command(name="open")
def open_cmd(
    target: str = typer.Argument(..., help="Ticket (BDLS-1234), PR (#123 or a PR URL), branch, or a short description."),
    claude: bool = typer.Option(False, "--claude", "-c", help="Start Claude in the slot (tmux) once it's ready."),
    prompt: str = typer.Option(None, "--prompt", help="First prompt for Claude (implies --claude)."),
    print_path: bool = typer.Option(False, "--print-path", "-p", help="Print only the path, for `cd $(lane open X -p)`."),
    no_setup: bool = typer.Option(False, "--no-setup", help="Skip the setup script."),
):
    """Open a worktree for a ticket, PR or branch — reusing the one that already has it.

    This is the front door for all work: a branch is only ever checked out once, so
    two agents can't end up on it. With no idle slot, lane adds one up to max_slots.
    """
    from lane.resolve import resolve, ResolveError

    root = find_root()
    out = Console(stderr=True) if print_path else console
    for note in pool.reconcile(root):
        out.print(f"[yellow]{note}[/yellow]")
    cfg = read_state(root).config

    try:
        t = resolve(root, cfg, target)
    except ResolveError as e:
        out.print(f"[red]{e}[/red]")
        raise typer.Exit(1)

    existing = git_ops.worktree_for_branch(t.branch, cwd=root)
    if existing:
        from lane.lease import read_lease, holder_alive
        lease = read_lease(existing)
        busy = f" — a Claude session (pid {lease.pid}) is working in it" if lease and holder_alive(lease) else ""
        out.print(f"[cyan]{t.branch}[/cyan] is already open at [bold]{existing}[/bold]{busy}")
        if print_path:
            print(existing)
        return

    try:
        slot = pool.claim_slot(root, task=t.label)
    except pool.PoolFull as e:
        out.print(f"[red]{e}[/red]")
        raise typer.Exit(75)

    wt_abs = root / slot.path
    out.print(f"  [dim]>[/dim] {slot.id}: switching to [cyan]{t.branch}[/cyan]")
    try:
        git_ops.fetch_quiet(cfg.remote, [cfg.base_branch], cwd=wt_abs)
        if t.exists:
            git_ops.fetch_quiet(cfg.remote, [t.branch], cwd=wt_abs)
        note = git_ops.switch_to_branch(t.branch, cfg.remote, f"{cfg.remote}/{cfg.base_branch}", wt_abs)
    except subprocess.CalledProcessError as e:
        pool.unclaim(root, slot.id)
        out.print(f"[red]Git setup failed:[/red] {(e.stderr or '').strip()}")
        raise typer.Exit(1)
    if note:
        out.print(f"  [dim]{note}[/dim]")

    pool.sync_claude_settings(root, wt_abs)
    pool.update_slot(root, slot.id, status="held", branch=t.branch, task=t.label, started_at=now_iso())

    if not no_setup and cfg.setup_script:
        out.print("  [dim]>[/dim] running setup")
        if not pool.run_setup(root, wt_abs, cfg):
            out.print("  [yellow]setup failed — the slot is open but may need `yarn install` or similar[/yellow]")

    if claude or prompt:
        log_file = os.path.join(str(root), cfg.logs_dir, f"{slot.id}.log")
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        tmux_session = f"lane-{root.name}-{slot.id}"
        pool.update_slot(root, slot.id, status="busy", tmux_session=tmux_session, log_path=log_file)
        pid = _spawn(cfg, tmux_session, slot.id, str(wt_abs), log_file, list(cfg.agent_cmd), prompt or "", root)
        pool.update_slot(root, slot.id, pid=pid)
        out.print(f"  [green]✓[/green] Claude running — [bold]lane attach {slot.id}[/bold]")

    if print_path:
        print(wt_abs)
    else:
        console.print(f"\n  [green]✓[/green] {slot.id} ready\n  cd {wt_abs}\n  [dim]lane release {slot.id} when the PR is done[/dim]")


# ── bench ───────────────────────────────────────────────────────

@app.command()
def bench(
    target: str = typer.Argument(None, help="PR, ticket or branch to show. Omit to list bench slots; 'add' to add one."),
    slot_id: str = typer.Option(None, "--slot", "-s", help="Bench slot to use (default: one already on it, else idle, else least recently used)."),
    no_setup: bool = typer.Option(False, "--no-setup", help="Skip the setup script."),
    print_path: bool = typer.Option(False, "--print-path", "-p", help="Print only the path."),
):
    """Bench slots: clean, ready checkouts for PR media and test runs.

    A bench slot checks out the pushed tip of a branch *detached*, so it never takes
    the branch from the worktree you're coding in, and nothing commits from it.
    Each slot gets its own env file (ports, DB name) from `bench_env`, so two can run at once.
    """
    from lane.resolve import resolve, ResolveError

    root = find_root()
    out = Console(stderr=True) if print_path else console
    state = read_state(root)
    cfg = state.config
    benches = [w for w in state.worktrees if w.role == "bench"]

    if target is None:
        if not benches:
            console.print("No bench slots. Add one with [bold]lane bench add[/bold].")
            return
        for w in benches:
            console.print(f"  {w.id}  {_status_styled(w.status)}  {w.task or '—'}  [dim]{root / w.path}[/dim]")
        return
    if target == "add":
        wt_id = pool.add_slot(root, role="bench")
        console.print(f"[green]Added {wt_id}.[/green]")
        return

    try:
        t = resolve(root, cfg, target)
    except ResolveError as e:
        out.print(f"[red]{e}[/red]")
        raise typer.Exit(1)
    if not t.exists:
        out.print(f"[red]{target} has no branch on {cfg.remote} yet — push it first.[/red]")
        raise typer.Exit(1)

    if slot_id:
        slot = _find_worktree(state, slot_id)
    else:
        same = [w for w in benches if w.branch == t.branch]
        idle = [w for w in benches if w.status == "idle"]
        lru = sorted(benches, key=lambda w: w.started_at or "")
        slot = (same or idle or lru or [None])[0]
        if slot is None:
            wt_id = pool.add_slot(root, role="bench")
            slot = _find_worktree(read_state(root), wt_id)
    if slot.role != "bench":
        out.print(f"[red]{slot.id} is a dev slot.[/red]")
        raise typer.Exit(1)

    wt_abs = root / slot.path
    if not git_ops.fetch_quiet(cfg.remote, [t.branch], cwd=wt_abs):
        out.print(f"[red]Couldn't fetch {cfg.remote}/{t.branch}.[/red]")
        raise typer.Exit(1)
    git_ops.run_git(["checkout", "--quiet", "--force", "--detach", f"{cfg.remote}/{t.branch}"], cwd=wt_abs)
    git_ops.run_git(["clean", "-fdq"], cwd=wt_abs, check=False)
    sha = git_ops.get_short_hash(cwd=wt_abs)
    out.print(f"  [dim]>[/dim] {slot.id}: {t.label} @ {sha}")

    n = int(slot.id.rsplit("-", 1)[-1])
    env = {"LANE_BENCH_SLOT": str(n), **{k: v.format(n=n) for k, v in cfg.bench_env.items()}}
    env_file = lane_dir(root) / "bench" / f"{slot.id}.env"
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("".join(f"export {k}={v}\n" for k, v in env.items()))

    pool.sync_claude_settings(root, wt_abs)
    pool.update_slot(root, slot.id, status="bench", branch=t.branch, task=f"{t.label} @ {sha}", started_at=now_iso())

    if not no_setup and cfg.setup_script:
        out.print("  [dim]>[/dim] running setup")
        if not pool.run_setup(root, wt_abs, cfg):
            out.print("  [yellow]setup failed[/yellow]")

    if print_path:
        print(wt_abs)
    else:
        console.print(f"\n  [green]✓[/green] {slot.id} on {t.branch} @ {sha}\n  cd {wt_abs} && source {env_file}")


# ── gc ──────────────────────────────────────────────────────────

@app.command()
def gc(
    yes: bool = typer.Option(False, "--yes", "-y", help="Actually remove. Without it, gc only reports."),
    include_dirty: bool = typer.Option(False, "--include-dirty", help="Also remove finished worktrees with uncommitted or unpushed work (kept under refs/lane-backup/ first)."),
    stashes: bool = typer.Option(False, "--stashes", help="Archive the shared stash list to refs/lane-stash/ and clear it."),
):
    """Remove worktrees whose PR has merged or closed, and report the rest.

    Worktrees another live session is using are never touched. Every removed branch
    tip is kept under refs/lane-backup/<date>/ so nothing is lost.
    """
    from lane import gc as gcm

    root = find_root()
    has_pool = (lane_dir(root) / "state.json").exists()
    if has_pool:
        for note in pool.reconcile(root):
            console.print(f"[yellow]{note}[/yellow]")
    git_ops.run_git(["worktree", "prune"], cwd=root, check=False)

    console.print("Checking PR state for every worktree...")
    entries = gcm.survey(root)
    state = read_state(root) if has_pool else None

    table = Table(show_header=True, header_style="dim", box=None, pad_edge=False)
    for col in ("Worktree", "Branch", "PR", "Changes", "Unpushed", "Plan"):
        table.add_column(col, no_wrap=True)

    plan = []
    keep_paths = set()
    for e in entries:
        slot = _find_worktree_safe(state, e.slot_id) if state and e.slot_id else None
        if e.in_use:
            why = "keep: a live session is using it"
        elif slot and slot.status in ("busy", "claiming"):
            why = "keep: lane agent running"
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
            why = "keep: unsaved work (--include-dirty)"
        if why.startswith("keep"):
            keep_paths.add(os.path.realpath(e.path))
        else:
            plan.append(e)
        pr = f"{e.pr_state.lower()} #{e.pr_number}" if e.pr_state else "—"
        name = os.path.relpath(e.path, root.parent) + (" [dim](nested)[/dim]" if e.nested else "")
        table.add_row(name, e.branch or "(detached)", pr, str(e.dirty or ""), str(e.unpushed or ""), why)
    (console if console.is_terminal else Console(width=220)).print(table)

    # Removing a worktree deletes everything under it, including any nested worktree we're keeping.
    plan = [e for e in plan if not any(k.startswith(os.path.realpath(e.path) + os.sep) for k in keep_paths)]
    plan.sort(key=lambda e: len(e.path), reverse=True)

    stash_count = len(git_ops.run_git(["stash", "list"], cwd=root, check=False).stdout.splitlines())
    console.print(f"\n{len(plan)} to clean up, {len(entries) - len(plan)} kept, {stash_count} stashes.")
    if not yes:
        console.print("[dim]Dry run. Re-run with --yes to do it (add --stashes to archive the stash list).[/dim]")
        return

    before = gcm.free_bytes(root)
    for e in plan:
        result = gcm.remove(root, e, include_dirty)
        console.print(f"  {os.path.relpath(e.path, root.parent)}: {result}")
    git_ops.run_git(["worktree", "prune"], cwd=root, check=False)
    if stashes:
        n = gcm.archive_stashes(root)
        console.print(f"  archived {n} stashes under refs/lane-stash/ (list in .lane/stash-archive-*.txt)")
    freed = (gcm.free_bytes(root) - before) / 1e9
    console.print(f"\n[green]Done.[/green] Freed about {freed:.1f} GB.")


# ── hooks ───────────────────────────────────────────────────────

@app.command(hidden=True)
def hook(event: str = typer.Argument(..., help="session-start, session-end, pre-tool-use, worktree-create, worktree-remove")):
    """Internal: Claude Code hook entry point (event JSON on stdin)."""
    from lane import hooks
    raise typer.Exit(hooks.main(event))


@app.command()
def hooks(
    action: str = typer.Argument("install", help="install or uninstall"),
    settings: Path = typer.Option(Path.home() / ".claude" / "settings.json", "--settings", help="Claude settings file."),
    pool_worktrees: bool = typer.Option(False, "--pool-worktrees", help="Also make Claude Code's own worktrees (--worktree, subagents) come from the lane pool."),
):
    """Install lane's Claude Code hooks: one session per worktree and no git stash.

    Worktrees you or Claude create outside lane keep working as normal; only add
    --pool-worktrees if you want Claude Code's own worktrees drawn from the pool.
    """
    from lane import hooks as hk
    if action == "uninstall":
        hk.uninstall(settings)
        console.print(f"[green]Removed lane hooks from {settings}.[/green]")
        return
    hk.install(settings, pool_worktrees=pool_worktrees)
    console.print(f"[green]Installed lane hooks in {settings}.[/green]")
    console.print("  SessionStart/End  take and drop a lease on the worktree")
    console.print("  PreToolUse(Bash)  block git stash, and branch/history changes in a worktree another session owns")
    if pool_worktrees:
        console.print("  WorktreeCreate    Claude's --worktree and subagent worktrees come from the lane pool")
    else:
        console.print("  [dim]Claude Code's own worktrees are untouched (add --pool-worktrees to pool them)[/dim]")


# ── config ──────────────────────────────────────────────────────

@app.command(name="config")
def config_cmd(
    key: str = typer.Argument(None, help="Setting to show or change."),
    value: str = typer.Argument(None, help="New value (JSON for lists and dicts)."),
):
    """Show or change pool settings, e.g. `lane config setup_script "yarn install"`."""
    import json as json_mod
    root = find_root()
    if key is None:
        console.print_json(json_mod.dumps(read_state(root).config.to_dict()))
        return
    if key not in LaneConfig.__dataclass_fields__:
        console.print(f"[red]Unknown setting {key}.[/red] Known: {', '.join(LaneConfig.__dataclass_fields__)}")
        raise typer.Exit(1)
    with with_state_lock(root) as state:
        if value is None:
            console.print(repr(getattr(state.config, key)))
            return
        current = getattr(state.config, key)
        if isinstance(current, (bool, int, list, dict)) or current is None and value in ("null", "none"):
            try:
                parsed = json_mod.loads(value)
            except ValueError:
                parsed = value
        else:
            parsed = value
        setattr(state.config, key, parsed)
    console.print(f"[green]{key}[/green] = {parsed!r}")


# ── ticket pipeline ─────────────────────────────────────────────

@app.command()
def queue(
    ticket_ids: list[str] = typer.Argument(..., help="Linear ticket IDs (e.g. BDLS-1234 BDLS-5678)."),
):
    """Queue tickets for the auto-ticket pipeline. Run `lane pipeline` to process them."""
    from lane.tickets import Ticket, with_tickets_lock

    root = find_root()
    read_state(root)

    added, skipped = [], []
    with with_tickets_lock(root) as store:
        for ticket_id in ticket_ids:
            tid = ticket_id.upper()
            if store.find(tid):
                skipped.append(tid)
                continue
            store.tickets.append(Ticket(id=tid))
            added.append(tid)

    for tid in added:
        console.print(f"  [green]✓[/green] queued [bold]{tid}[/bold]")
    for tid in skipped:
        console.print(f"  [yellow]-[/yellow] {tid} already tracked (use `lane requeue {tid}` to rerun)")
    if added:
        console.print("\nRun [bold]lane pipeline[/bold] to start processing.")


@app.command(name="tickets")
def tickets_status(
    fmt: str = typer.Option("table", "--format", "-f", help="Output format: table or json."),
):
    """Show ticket pipeline status."""
    import json as json_mod
    from lane import tickets as tk

    root = find_root()
    store = tk.read_tickets(root)

    if fmt == "json":
        console.print_json(json_mod.dumps(store.to_dict()))
        return

    if not store.tickets:
        console.print("No tickets queued. Use [bold]lane queue BDLS-XXXX[/bold].")
        return

    table = Table(show_header=True, header_style="dim", box=None, pad_edge=False)
    table.add_column("Ticket", style="bold", width=12)
    table.add_column("State", width=18)
    table.add_column("Phase", width=8)
    table.add_column("WT", width=6)
    table.add_column("Detail", min_width=30)

    for t in store.tickets:
        detail = t.pr_url or t.error or t.note or ("; ".join(t.questions) if t.questions else "—")
        table.add_row(t.id, _ticket_state_styled(t.state), t.phase or "—", t.wt_id or "—", detail)

    console.print()
    console.print(table)
    console.print()


@app.command()
def pipeline(
    once: bool = typer.Option(False, "--once", help="Run one scheduler tick and exit."),
):
    """Run the pipeline scheduler: dispatch queued tickets, monitor runs, post digests."""
    from lane import pipeline as pl
    from lane import slack_notify

    root = find_root()
    read_state(root)

    if not slack_notify.enabled():
        console.print("[yellow]Slack not configured[/yellow] (LANE_SLACK_BOT_TOKEN) — notifications print to stdout; answer with `lane answer` / `lane approve`.")

    console.print("[bold]lane pipeline[/bold] running — ctrl+c to stop (agents keep running).")
    try:
        pl.run_loop(root, once=once)
    except KeyboardInterrupt:
        console.print("\nScheduler stopped. Running agents continue; restart with [bold]lane pipeline[/bold].")


@app.command()
def answer(
    ticket_id: str = typer.Argument(..., help="Ticket ID."),
    text: str = typer.Argument(..., help="Answers to the parked questions."),
):
    """Answer a ticket parked on questions and requeue it."""
    from lane import pipeline as pl

    root = find_root()
    err = pl.answer_ticket(root, ticket_id, text)
    if err:
        console.print(f"[red]{err}[/red]")
        raise typer.Exit(1)
    console.print(f"[green]{ticket_id.upper()} requeued with answers.[/green]")


@app.command()
def approve(
    ticket_id: str = typer.Argument(..., help="Ticket ID."),
):
    """Approve a ticket parked on the risk gate and requeue it."""
    from lane import pipeline as pl

    root = find_root()
    err = pl.approve_ticket(root, ticket_id)
    if err:
        console.print(f"[red]{err}[/red]")
        raise typer.Exit(1)
    console.print(f"[green]{ticket_id.upper()} approved and requeued.[/green]")


@app.command()
def requeue(
    ticket_id: str = typer.Argument(..., help="Ticket ID to send back to the queue."),
):
    """Requeue a needs-human, done, or failed ticket for another run."""
    from lane import tickets as tk

    root = find_root()
    with tk.with_tickets_lock(root) as store:
        t = store.find(ticket_id)
        if t is None:
            console.print(f"[red]Ticket {ticket_id} not found.[/red]")
            raise typer.Exit(1)
        if t.state == tk.RUNNING:
            console.print(f"[red]{t.id} is running — `lane stop {t.wt_id}` first.[/red]")
            raise typer.Exit(1)
        held_wt = t.wt_id
        t.state = tk.QUEUED
        t.error = None
        t.stuck_notified = False
        t.wt_id = None
        t.touch()
    if held_wt:
        _do_release(root, held_wt)
    console.print(f"[green]{ticket_id.upper()} requeued.[/green]")


@app.command(name="logs-ticket")
def logs_ticket(
    ticket_id: str = typer.Argument(..., help="Ticket ID."),
    follow: bool = typer.Option(False, "--follow", "-f", help="Follow log output."),
):
    """Tail the headless run log for a ticket."""
    from lane import tickets as tk

    root = find_root()
    t = tk.read_tickets(root).find(ticket_id)
    if t is None or not t.log_path or not Path(t.log_path).exists():
        console.print(f"[yellow]No log for {ticket_id}.[/yellow]")
        raise typer.Exit(1)

    args = ["tail"]
    if follow:
        args.append("-f")
    args.extend(["-n", "100", t.log_path])
    try:
        subprocess.run(args)
    except KeyboardInterrupt:
        pass


def _ticket_state_styled(state: str) -> str:
    return {
        "queued": "[dim]QUEUED[/dim]",
        "running": "[blue]RUNNING[/blue]",
        "awaiting-answers": "[yellow]NEEDS ANSWERS[/yellow]",
        "awaiting-approval": "[yellow]NEEDS APPROVAL[/yellow]",
        "pr-open": "[green]PR OPEN[/green]",
        "needs-human": "[red]NEEDS HUMAN[/red]",
        "done": "[green]DONE[/green]",
    }.get(state, state)


# ── version ─────────────────────────────────────────────────────

@app.command()
def version():
    """Print lane version."""
    console.print(f"lane {__version__}")


# ── helpers ─────────────────────────────────────────────────────

def _ensure_tmux() -> None:
    if tmux_available():
        return

    import shutil
    if shutil.which("brew"):
        console.print("[yellow]tmux not found.[/yellow] tmux is required for attach/detach.")
        if typer.confirm("Install tmux via Homebrew?", default=True):
            console.print("Installing tmux...")
            subprocess.run(["brew", "install", "tmux"], check=True)
            if tmux_available():
                console.print("[green]tmux installed.[/green]")
                return

    if not tmux_available():
        console.print("[yellow]tmux not found — attach/detach will be unavailable.[/yellow]")
        console.print("Install it manually: [bold]brew install tmux[/bold] (macOS) or [bold]apt install tmux[/bold] (Linux)")


def _continue_worktree(root: Path, wt_id: str, prompt: str | None = None) -> tuple[str, str | None]:
    """Spawn a new Claude session in an existing done/error worktree. Returns (wt_id, error)."""
    state = read_state(root)
    wt = _find_worktree_safe(state, wt_id)
    if not wt:
        return (wt_id, f"Worktree {wt_id} not found")
    if wt.status == "busy":
        return (wt_id, f"{wt_id} already has a running agent — attach instead")
    if wt.status in ("idle", "claiming", "missing"):
        return (wt_id, f"{wt_id} is {wt.status} — use `lane task` or `lane open` instead")

    # Sync Claude settings before spawning
    _sync_claude_settings(root, [wt])

    wt_abs = str(root / wt.path)
    log_file = os.path.join(str(root), state.config.logs_dir, f"{wt_id}.log")
    Path(log_file).parent.mkdir(parents=True, exist_ok=True)
    tmux_session = f"lane-{root.name}-{wt_id}"

    agent_cmd = list(state.config.agent_cmd)
    task_prompt = prompt or ""

    with with_state_lock(root) as locked:
        w = _find_worktree_safe(locked, wt_id)
        if w:
            w.status = "busy"
            w.tmux_session = tmux_session
            w.log_path = log_file
            w.started_at = now_iso()

    if state.config.use_tmux and tmux_available():
        pid = spawn_tmux(
            session_name=tmux_session, wt_id=wt_id, wt_path=wt_abs,
            log_path=log_file, agent_cmd=agent_cmd,
            task=task_prompt, root=root,
        )
    else:
        pid = spawn_subprocess(
            wt_id=wt_id, wt_path=wt_abs, log_path=log_file,
            agent_cmd=agent_cmd, task=task_prompt, root=root,
        )

    with with_state_lock(root) as locked:
        w = _find_worktree_safe(locked, wt_id)
        if w:
            w.pid = pid

    return (wt_id, None)


def _sync_claude_settings(root: Path, worktrees: list[Worktree]) -> None:
    for wt in worktrees:
        pool.sync_claude_settings(root, root / wt.path)


def _find_worktree(state: PoolState, wt_id: str) -> Worktree:
    for wt in state.worktrees:
        if wt.id == wt_id:
            return wt
    console.print(f"[red]Worktree {wt_id} not found.[/red]")
    raise typer.Exit(1)


def _find_worktree_safe(state: PoolState, wt_id: str) -> Worktree | None:
    """Find a worktree without raising — for use outside CLI context."""
    for wt in state.worktrees:
        if wt.id == wt_id:
            return wt
    return None


def _do_release(root: Path, wt_id: str, quiet: bool = False) -> None:
    """Perform the full release cycle for a worktree."""
    pool.release_slot(root, wt_id)


def _step(msg: str) -> None:
    console.print(f"  [dim]>[/dim] {msg}...")


def _done(msg: str) -> None:
    console.print(f"  [green]✓[/green] {msg}")


def _stream_log(root: Path, wt_id: str, log_file: str, task_desc: str, branch: str, task_id: str) -> None:
    """Stream agent log output live until the task finishes or user hits Ctrl+C."""
    import time
    from rich.rule import Rule
    from lane.runner import is_tmux_session_alive

    log_path = Path(log_file)
    seen = 0

    console.print(Rule(f"[bold]{wt_id}[/bold] · {task_desc}", style="dim"))
    console.print(f"  [dim]branch[/dim]  {branch}")
    console.print(f"  [dim]task[/dim]    {task_id}")
    console.print(f"  [dim]ctrl+c[/dim]  detach (agent keeps running)")
    console.print()

    tmux_session = f"lane-{root.name}-{wt_id}"

    try:
        while True:
            # Check if still running via tmux session
            alive = is_tmux_session_alive(tmux_session)

            if log_path.exists():
                with open(log_path, "r") as f:
                    f.seek(seen)
                    new = f.read()
                    if new:
                        seen += len(new)
                        for line in new.splitlines():
                            _print_log_line(line)

            if not alive:
                console.print()
                console.print(Rule("[yellow]Claude exited[/yellow]", style="yellow"))
                console.print(f"  [dim]Branch[/dim]    [bold]{branch}[/bold] [dim]has the changes.[/dim]")
                console.print(f"  [dim]Continue:[/dim] lane continue {wt_id} [dim]\"follow-up prompt\"[/dim]")
                console.print(f"  [dim]Release:[/dim]  lane release {wt_id}")
                break

            time.sleep(0.3)

    except KeyboardInterrupt:
        console.print()
        console.print(Rule("[yellow]detached[/yellow]", style="yellow"))
        console.print(f"  Agent is still running in [bold]{wt_id}[/bold].")
        console.print(f"  [dim]Reattach:[/dim]  lane logs {wt_id} -f")
        console.print(f"  [dim]Attach:[/dim]    lane attach {wt_id}")
        console.print(f"  [dim]Stop:[/dim]      lane stop {wt_id}")


def _print_log_line(line: str) -> None:
    stripped = line.strip()
    if not stripped:
        return

    if stripped.startswith("[lane]"):
        console.print(f"  [dim]{stripped}[/dim]")
        return

    if any(stripped.startswith(p) for p in ("PASS", "✓", "ok ")):
        console.print(f"  [green]{stripped}[/green]")
    elif any(stripped.startswith(p) for p in ("FAIL", "ERROR", "✗", "error:", "Error:")):
        console.print(f"  [red]{stripped}[/red]")
    elif stripped.startswith("$") or stripped.startswith("> "):
        console.print(f"  [yellow]{stripped}[/yellow]")
    elif any(stripped.startswith(p) for p in ("warning:", "Warning:", "WARN")):
        console.print(f"  [yellow]{stripped}[/yellow]")
    else:
        console.print(f"  {stripped}")


def _print_status_table(state: PoolState) -> None:
    busy = sum(1 for w in state.worktrees if w.status == "busy")
    idle = sum(1 for w in state.worktrees if w.status == "idle")
    error = sum(1 for w in state.worktrees if w.status == "error")
    total = len(state.worktrees)

    held = sum(1 for w in state.worktrees if w.status == "held")
    bench = sum(1 for w in state.worktrees if w.role == "bench")
    console.print(f"\n[bold]lane[/bold] — pool={total}  [blue]busy={busy}[/blue]  [cyan]held={held}[/cyan]  [green]idle={idle}[/green]  [magenta]bench={bench}[/magenta]  [red]errors={error}[/red]\n")

    table = Table(show_header=True, header_style="dim", box=None, pad_edge=False)
    table.add_column("ID", style="dim", width=8)
    table.add_column("Status", width=10)
    table.add_column("Task", min_width=30)
    table.add_column("Branch", style="dim", min_width=20)
    table.add_column("Elapsed", justify="right", width=10)

    for wt in state.worktrees:
        status_str = _status_styled(wt.status)
        task_str = wt.task or "—"
        branch_str = wt.branch or "—"
        elapsed = _elapsed(wt.started_at) if wt.started_at else "—"
        table.add_row(wt.id, status_str, task_str, branch_str, elapsed)

    console.print(table)
    console.print()


def _status_styled(status: str) -> str:
    return {
        "idle": "[green]IDLE[/green]",
        "busy": "[blue]BUSY[/blue]",
        "done": "[yellow]DONE[/yellow]",
        "claiming": "[dim]CLAIM[/dim]",
        "held": "[cyan]HELD[/cyan]",
        "bench": "[magenta]BENCH[/magenta]",
        "missing": "[red]MISSING[/red]",
        "error": "[red]ERROR[/red]",
    }.get(status, status)


def _elapsed(started_at: str | None) -> str:
    if not started_at:
        return "—"
    from datetime import datetime, timezone
    try:
        start = datetime.fromisoformat(started_at)
        delta = datetime.now(timezone.utc) - start
        total_seconds = int(delta.total_seconds())
        hours, remainder = divmod(total_seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours:02d}:{minutes:02d}:{seconds:02d}"
    except Exception:
        return "—"


_slugify = pool.slugify


def add_worktree_headless(root: Path) -> tuple[str, str | None]:
    """Add a new worktree to the pool. Returns (wt_id, error_msg)."""
    try:
        return (pool.add_slot(root), None)
    except Exception as e:
        return ("", str(e))


def remove_worktree_headless(root: Path, wt_id: str) -> str | None:
    """Remove a worktree from the pool. Returns error_msg or None."""
    try:
        state = read_state(root)
        wt = _find_worktree_safe(state, wt_id)
        if not wt:
            return f"Worktree {wt_id} not found"
        if wt.status not in ("idle", "done", "missing", "bench"):
            return f"{wt_id} is {wt.status} — release it first"

        wt_abs = str(root / wt.path)
        git_ops.remove_worktree(wt_abs, cwd=root, force=True)
        git_ops.run_git(["worktree", "prune"], cwd=root, check=False)
        git_ops.run_git(["branch", "-D", pool.holding_branch(state.config, wt_id)], cwd=root, check=False)

        with with_state_lock(root) as locked:
            locked.worktrees = [w for w in locked.worktrees if w.id != wt_id]

        return None
    except Exception as e:
        return str(e)


def dispatch_pr_headless(root: Path, pr_number: int, pr_branch: str, prompt: str) -> tuple[str, str | None]:
    """Dispatch a PR review task — checks out the PR branch instead of creating a new one."""
    try:
        return _dispatch(root, pr_branch, f"PR #{pr_number}", f"pr-{pr_number}", prompt)
    except Exception as e:
        return ("", str(e))


def dispatch_task_headless(root: Path, description: str) -> tuple[str, str | None]:
    """Dispatch a task without any console output. Returns (wt_id, error_msg)."""
    try:
        task_id = "t-" + secrets.token_hex(4)
        branch = pool.branch_prefix(read_state(root).config) + _slugify(description)
        return _dispatch(root, branch, description, task_id, description)
    except Exception as e:
        return ("", str(e))


def _dispatch(root: Path, branch: str, description: str, task_id: str, prompt: str) -> tuple[str, str | None]:
    """Claim a slot, put it on `branch` and start the agent in it. Returns (wt_id, error_msg).

    A branch that's already checked out somewhere is never opened a second time:
    two agents on one branch is exactly the clash this avoids.
    """
    existing = git_ops.worktree_for_branch(branch, cwd=root)
    if existing:
        return ("", f"{branch} is already checked out at {existing}")

    try:
        slot = pool.claim_slot(root, task=description)
    except pool.PoolFull as e:
        return ("", str(e))

    state = read_state(root)
    cfg = state.config
    wt_abs = root / slot.path
    pool.sync_claude_settings(root, wt_abs)

    try:
        git_ops.fetch_quiet(cfg.remote, [cfg.base_branch], cwd=wt_abs)
        git_ops.fetch_quiet(cfg.remote, [branch], cwd=wt_abs)
        git_ops.switch_to_branch(branch, cfg.remote, f"{cfg.remote}/{cfg.base_branch}", wt_abs)
    except Exception as e:
        pool.unclaim(root, slot.id)
        return (slot.id, f"Git setup failed: {getattr(e, 'stderr', '') or e}")

    log_file = os.path.join(str(root), cfg.logs_dir, f"{slot.id}.log")
    Path(log_file).parent.mkdir(parents=True, exist_ok=True)
    Path(log_file).write_text("")
    tmux_session = f"lane-{root.name}-{slot.id}"

    pool.update_slot(root, slot.id, status="busy", branch=branch, task=description, task_id=task_id,
                     log_path=log_file, tmux_session=tmux_session, started_at=now_iso())

    pid = _spawn(cfg, tmux_session, slot.id, str(wt_abs), log_file, list(cfg.agent_cmd), prompt, root)
    pool.update_slot(root, slot.id, pid=pid)
    return (slot.id, None)


def _spawn(cfg: LaneConfig, tmux_session: str, wt_id: str, wt_abs: str, log_file: str,
           agent_cmd: list[str], prompt: str, root: Path) -> int:
    if cfg.use_tmux and tmux_available():
        return spawn_tmux(session_name=tmux_session, wt_id=wt_id, wt_path=wt_abs, log_path=log_file,
                          agent_cmd=agent_cmd, task=prompt, root=root)
    return spawn_subprocess(wt_id=wt_id, wt_path=wt_abs, log_path=log_file,
                            agent_cmd=agent_cmd, task=prompt, root=root)
