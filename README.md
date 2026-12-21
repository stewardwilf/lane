# lane
<img width="1728" height="1004" alt="Screenshot 2026-05-21 at 15 21 26" src="https://github.com/user-attachments/assets/d638c63e-7f76-4b97-855e-839271b81124" />

A TUI dashboard for running parallel Claude Code sessions across isolated git worktrees.

Lane is a thin orchestration layer around Claude Code. It manages a fixed pool of pre-warmed git worktrees so you can run multiple Claude sessions in parallel on the same repo — each in an isolated checkout, all visible from one dashboard. You don't lose any Claude functionality: every session is a real interactive Claude session. The dashboard shows a live scrollable terminal view, detects when Claude needs input, presents options as an interactive selector, and lets you respond — all without leaving the view.

## Install

```bash
# uv (recommended)
uv tool install git+https://github.com/stewardwilf/lane.git

# or pipx
pipx install git+https://github.com/stewardwilf/lane.git

# or from source
git clone https://github.com/stewardwilf/lane
cd lane && uv sync && uv run lane --help
```

To update:
```bash
uv tool install --force git+https://github.com/stewardwilf/lane.git && lane hooks install
```

**Prerequisites:** git >= 2.20, python >= 3.11. tmux is installed automatically via Homebrew during `lane init` if missing.

## Quick start

```bash
cd ~/code/my-project

# 1. Initialise a pool of 4 worktrees
lane init --count 4 --base main

# 2. Open the dashboard
lane dashboard
```

From the dashboard:
1. Press **`n`** to dispatch a task (multi-line, Ctrl+Enter to submit)
2. The right pane shows a live scrollable view of Claude's terminal
3. When Claude needs input, the status flashes **INPUT** and an **interactive option selector** appears — arrow through and Enter to pick
4. Press **`1`**-**`9`** to quick-respond to numbered prompts
5. Press **`i`** to open the reply box — multi-line, Ctrl+Enter to send
6. Press **`a`** to attach for the full native Claude experience (Ctrl+D to return)
7. When Claude finishes, the worktree moves to **DONE** — press **`i`** to continue with a follow-up, or **`r`** to release

## CLI commands

| Command | Description |
|---|---|
| `lane init` | Create N worktrees in the current repo |
| `lane open <ticket\|#PR\|branch>` | Open a worktree for it, reusing the one that already has the branch |
| `lane bench [<PR\|branch>]` | Show a PR's pushed tip in a bench slot for media and test runs |
| `lane gc [--yes]` | Remove worktrees whose PR merged or closed (dry run by default) |
| `lane hooks install` | Install the Claude Code hooks (see below) |
| `lane config [key] [value]` | Show or change pool settings |
| `lane task <description>` | Dispatch a task to an idle worktree |
| `lane dashboard` | Open the TUI dashboard |
| `lane attach <wt-id>` | Attach to a Claude session (full interactive) |
| `lane continue <wt-id> [prompt]` | Continue a done worktree with a new prompt |
| `lane status [--watch]` | Show pool status |
| `lane stop <wt-id>` | Kill a running agent |
| `lane release <wt-id>` | Auto-commit changes, reset worktree to idle |
| `lane destroy` | Tear down the entire pool |

### Ticket pipeline

| Command | Description |
|---|---|
| `lane queue <BDLS-1234> ...` | Queue Linear tickets for the auto-ticket pipeline |
| `lane pipeline [--once]` | Run the scheduler: dispatch, monitor, digest, resume |
| `lane tickets [-f json]` | Show ticket pipeline status |
| `lane answer <id> "<text>"` | Answer a ticket parked on questions and requeue |
| `lane approve <id>` | Approve a ticket parked on the risk gate and requeue |
| `lane requeue <id>` | Send a needs-human/done ticket back to the queue |
| `lane logs-ticket <id> [-f]` | Tail a ticket's headless run log |

## One worktree per branch, one session per worktree

Running lots of agents in parallel goes wrong in three ways: worktrees pile up until the disk is full, two sessions end up in the same checkout and switch branches under each other, and the shared `git stash` list lets one agent pop another's changes. Lane handles all three.

**`lane open` is the easy way in**, though nothing stops you running `git worktree add` yourself. The hooks and `lane gc` cover those worktrees too. Give it a ticket, PR or branch:

```bash
lane open BDLS-1234          # reuses the branch already made for the ticket, or creates <prefix>BDLS-1234
lane open #12235             # the PR's head branch
cd "$(lane open BDLS-1234 -p)"
lane open BDLS-1234 --prompt "pick up the review comments"   # also starts Claude in tmux
```

If any worktree (lane's or not) already has that branch, you get its path back instead of a second copy. Otherwise lane takes an idle slot, switching branches without ever discarding commits. With no idle slot it adds one, up to `max_slots`. At the cap it refuses and points you at `lane gc`.

**Slots are cheap.** On macOS a new slot is an APFS copy-on-write clone of the main checkout, including `node_modules` and generated files, so it takes almost no disk until it diverges. Then `git` rewrites only the files that differ.

**Hooks (`lane hooks install`)** add these to `~/.claude/settings.json`:

| Hook | What it does |
|---|---|
| SessionStart / SessionEnd | Takes and drops a lease on the checkout. A second session in the same checkout is warned on start. |
| PreToolUse (Bash) | Blocks `git stash` (shared by every worktree; commit WIP instead). Blocks checkout, switch, reset, rebase, commit, push and friends when another live session holds the checkout's lease. |
| WorktreeCreate / WorktreeRemove | Opt-in with `lane hooks install --pool-worktrees`. Claude Code's `--worktree` and subagent worktrees then come from the lane pool. Without it they're ordinary worktrees, made exactly as Claude Code normally makes them. |

The lease lives in the checkout's own git dir, so it covers every worktree whether lane made it or not. Every hook fails open, so a lane bug never breaks a session.

**`lane gc`** checks every worktree's PR. Worktrees whose PR merged or closed, with no uncommitted or unpushed work and no live session, get removed (lane slots are released instead). Every deleted branch tip is kept under `refs/lane-backup/<date>/`. `--include-dirty` commits leftover work into that backup first. `--stashes` moves the stash list to `refs/lane-stash/` (apply one with `git stash apply refs/lane-stash/<stamp>/<n>`).

### Bench slots

Bench slots are kept clean and set up for PR media and test runs, and never used for coding:

```bash
lane bench add                # create one (or `lane init --bench 2`)
lane bench #12235             # fetch and check out the PR's pushed tip, run setup
                              # then prints: cd <slot> && source .lane/bench/<slot>.env
```

The checkout is detached, so a bench slot never takes the branch from the worktree you're coding in, and nothing gets committed from it. Each slot gets an env file built from `bench_env` (`{n}` is the slot number), so two can run Storybook or an app side by side:

```bash
lane config bench_env '{"STORYBOOK_PORT": "60{n}6", "EMPLOYER_APP_PORT": "40{n}2"}'
```

## Ticket pipeline

The pipeline turns a Linear ticket ID into a draft PR with no interactive session. Each queued ticket is dispatched to an idle worktree as a headless run (`claude -p "/auto-ticket <ID>" --dangerously-skip-permissions --output-format stream-json`). The repo must define an `/auto-ticket` skill that emits `::at-*::` status markers; lane parses those from the stream-json log to drive a state machine:

```
queued -> running -> awaiting-answers / awaiting-approval   (parked, worktree released)
                  -> pr-open                                 (done, worktree released)
                  -> needs-human                             (worktree kept for inspection)
```

Parked tickets resume when answered: via Slack thread reply, or `lane answer` / `lane approve`. Spec artifacts (`.claude/auto-ticket/<ID>/`) are saved to `.lane/specs/` on park and restored on resume, so a resumed ticket may land in a different worktree without re-speccing.

### Slack

Set these to get digests and question round-trips in Slack; without them everything prints to stdout and you answer via the CLI:

```bash
export LANE_SLACK_BOT_TOKEN=xoxb-...   # chat:write, im:write, im:history
export LANE_SLACK_CHANNEL=C0123456789  # digest channel
export LANE_SLACK_DM_USER=U0123456789  # who gets question/approval DMs
```

The scheduler posts a digest of all active tickets every 2 minutes (`LANE_DIGEST_SECONDS`), DMs parked questions and risk-gate approvals, polls the DM thread for your reply, and requeues the ticket automatically. A run with no output for 15 minutes (`LANE_STUCK_MINUTES`) triggers a stuck alert.

Other knobs: `LANE_TICKET_PROMPT` (default `/auto-ticket {ticket}`), `LANE_CLAUDE_BIN`, `LANE_POLL_SECONDS`.

## Dashboard

### Keybinds

| Key | Action |
|---|---|
| `Up` / `Down` | Select worktree |
| `1`-`9` / `y` | Quick-respond to Claude's numbered prompts |
| `n` | Dispatch a new task (multi-line input) |
| `o` | Open a ticket, PR or branch: reuses the worktree that has it, otherwise takes a slot and starts Claude. An optional prompt goes on the lines after the target |
| `b` | Bench: on a dev slot, checks its pushed branch out in a bench slot. On a bench slot, refreshes it. Otherwise asks for a PR. Opens a shell with the slot's ports loaded |
| `t` | Open a shell in the selected slot (new tmux window, or a new session) |
| `g` | Clean up: lists every worktree with its PR state, Enter removes the ones whose PR merged or closed |
| `w` / `d` | Add a slot / remove the selected slot |
| `i` | Open reply box (multi-line, Ctrl+Enter to send) |
| `a` | Attach to the slot's tmux session, Claude or shell (Ctrl+D to return) |
| `c` | Continue a done worktree with a follow-up prompt |
| `s` | Stop the selected agent |
| `r` | Release the selected worktree |
| `q` | Quit |

### Interactive prompt selector

When Claude presents numbered options (permission prompts, menu choices, etc.), an **interactive option list** appears above the reply box. Arrow up/down to navigate, Enter to select. The last option is always "Type a response..." which opens the reply box.

### Reply box

Press **`i`** to focus the multi-line reply box. Type your message, then **Ctrl+Enter** to send. Escape to cancel. What happens depends on the worktree status:

| Status | What happens on Ctrl+Enter |
|---|---|
| **BUSY** | Sends your message to the running Claude session |
| **DONE** | Starts a new Claude session with your message as a follow-up |
| **IDLE** | Dispatches as a new task |

### Notifications

When Claude needs input (permission prompts, option selects, etc.):
- The status column flashes red **INPUT**
- A macOS system notification is sent
- A terminal bell rings

### MCP servers

The bottom-left panel shows connected MCP servers with live status (refreshed every 10s):
- **●** connected
- **△** needs authentication

Sources: project `.mcp.json`, per-project Claude config, claude.ai integrations, installed plugins.

## How it works

### Worktree lifecycle

```
IDLE ──[n/i dispatch]──> BUSY ──[Claude exits]──> DONE ──[i/c continue]──> BUSY
                                                       ──[r release]────> IDLE
```

1. **`lane init`** creates N worktrees pinned to holding branches forked from your base. Once per project.
2. **`lane task`** (or `n` / `i` in dashboard) atomically claims an idle worktree, creates a `<prefix><slug>` branch (prefix defaults to your GitHub login plus `-`), launches interactive Claude in a tmux session.
3. The dashboard uses **`tmux capture-pane`** to show exactly what Claude's terminal looks like — proper formatting, scrollable history. Claude's prompts are parsed and recreated as interactive selectors in lane's own UI.
4. When Claude exits, the worktree moves to **DONE**. Branch and changes are preserved. Continue or release.
5. **`lane release`** auto-commits uncommitted work, fetches, resets to the holding branch at the latest base and removes untracked files. A release that fails marks the slot ERROR rather than handing it to the next task half-reset.

### Permissions

Lane copies your `.claude/settings.json` and `settings.local.json` into each worktree on init, dispatch and continue, skipping any file the branch tracks, so it never leaves a diff to be committed. Your permission allow-list carries over so Claude doesn't re-prompt for file reads, bash commands, etc.

### Terminal preview

The right pane uses `tmux capture-pane` to show exactly what Claude's terminal looks like, updated every 500ms with 500 lines of scrollback. All interaction goes through lane's UI (option selector, reply box, quick keys) — never directly into the terminal.

For full native access, press **`a`** to attach to the tmux session. **Ctrl+D** to return.

## Configuration

```
lane init [options]

--count, -n     Number of worktrees (default: 4)
--base, -b      Base branch to fork tasks from (default: main)
--holding       Holding branch prefix (default: lane/idle)
--remote        Git remote (default: origin)
--agent-cmd     Agent command (default: "claude")
--setup-script  Script path or shell command run in each slot after creation and on `lane open`
--branch-prefix Prefix for new branches (default: "<gh login>-")
--max-slots     Hard cap on dev slots (default: 8)
--bench         Bench slots to create (default: 0)
```

Change any of these later with `lane config <key> <value>`.

Bring your own agent:
```bash
lane init --agent-cmd "aider --message"
lane init --agent-cmd "claude -p"  # non-interactive print mode
```

## License

MIT
