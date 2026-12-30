# Personal Agent

A local web IDE with a team of Claude agents for the repositories you delegate to it.
Built on the [Claude Agent SDK](https://code.claude.com/docs/en/agent-sdk/overview). By default it
runs on your Claude subscription login (Pro or Max), so it costs nothing beyond your plan.

- **Orchestrator** chats with you, answers questions, makes small edits, and starts tasks.
- **Tasks** run a fixed pipeline in an isolated git worktree, branched from the repo's default branch
  (origin's, after a fetch): implementer, then reviewer, then a fix and re-review only while blocking or
  should-fix findings remain (`max_review_rounds`, default 2). The worktree shares the main checkout's
  `node_modules`. A task that passes review is committed, pushed to its own branch and opened as a PR;
  you merge it. Only projects you opt in (`auto_merge`) have clean PRs merged for you once CI passes.
  `base_branch` sets the branch a project's tasks start from and target (default: the repo's default branch).
  Both can be set per request in the chat: "branch from release-2" or "don't auto-merge this".
- **Reviewer** checks any uncommitted changes on request and pins its findings to diff lines.
- **Researcher** answers questions from the web and library docs.

Intended for personal use on your own machine. Anthropic does not allow offering claude.ai
login to other people's products; if you build something for others, use an API key.

## Requirements

- Python 3.11+, Node 20+, git
- [Claude Code](https://code.claude.com) installed and logged in (`claude`, then `/login`)
- Optional: the GitHub CLI (`gh`) for opening pull requests

## Setup

```sh
python -m pip install --user uv
python -m uv sync
cp config.example.yaml config.yaml   # list the repos agents may touch
cd frontend && npm install && npm run build && cd ..
```

## Run

```sh
python -m uv run personal-agent      # http://127.0.0.1:8000
```

The command runs a small supervisor, so the app can restart itself from the browser.

### Desktop shortcut (Windows)

```sh
python -m uv run python -m personal_agent.launcher --install-shortcut
```

This adds a "Personal Agent" shortcut to your Desktop and Start menu. It starts the server in
the background (no terminal; output goes to `data/logs/server.log`) if it isn't already running,
then opens the app maximized in its own window (pywebview on Edge WebView2, which Windows 11
includes). Right-click its taskbar button and choose "Pin to taskbar" to keep it there with its
own icon. Opening it again while the window is open brings that window to the front. Closing the
window leaves the server running so agents keep working; once no window is open and no agent work
is running, it stops itself after `idle_shutdown_minutes` (default 5, `0` keeps it running, and it
always stays up while remote access is on). While agents are working it also keeps Windows from
going to sleep on its own (`keep_awake`); closing the lid still sleeps, which pauses everything
until you wake the computer. To stop the server right away:
`python -m uv run python -m personal_agent.launcher --stop`. To open the app in a browser tab
instead, add `--tab`. The server listens on port 8765 (`port` in `config.yaml`).

Rerun `--install-shortcut` after moving the project: the shortcut and the window share an
AppUserModelID (`LiamGelfand.PersonalAgent`), which is how the taskbar pins the window as this app.
For UI development with hot reload, also run `cd frontend && npm run dev` and open
http://127.0.0.1:5173.

## Using it

- **Project and workspace** (top bar): pick a repo, then its main checkout or one of its task
  worktrees. Files, Search, Changes, and the editor follow the selected workspace.
- **Chats** are general and independent of the project open on the left: each runs in the workspace
  folder and can work on any of your projects, which the agent works out from your message. A chat
  is titled after its first reply, and retitled with the project name once it works in a project
  (unless you renamed it). History lists past chats with search.
- **Modes**: **Chat** mode reads and discusses only (no file edits, no shell, no tasks).
  **Agent** mode can edit files, run commands, and start tasks.
- **@mentions**: type `@`, pick a project, then a file, to attach its contents.
- **Files**: the **+** button in the composer (or paste, or drop) attaches images (up to 5), PDFs
  and text or code files (up to 10), 24 MB in all per message. Claude reads PDFs and text as documents.
- **While it works**: messages you send are queued and run when the current turn ends; Stop drops
  the queue. Each chat can run on its own model (the picker above the chat lists the current
  Claude models, with earlier ones under *More models*), and shows how full its
  context window is and what it has cost. **Compact** (the archive button) has the agent continue
  from a summary of the chat instead of its whole history, freeing up the context window.
- **Undo**: every Agent-mode turn that edited files can be undone from the transcript.
- **Quick open and search**: `Ctrl+P` jumps to a file; `Ctrl+Shift+F` searches the repo.
- **Changes**: side-by-side diffs, stage, unstage, discard, commit, and "Request review". In an
  unstaged diff the right side is the file itself: revert a hunk with its arrow (or edit it) and save
  with Ctrl+S. Right-click a line and choose **Comment for the agent** (Ctrl+Alt+M) to collect
  comments; **Send** hands them to the task (as a follow-up) or, in a main checkout, to the open chat.
  The top of the panel switches or creates branches and fetches, pulls (fast-forward only) and
  pushes the current branch; **History** lists recent commits with their changed files.
- **Tasks**: follow a task's log, open its worktree, stop it, merge it into your checkout,
  open a pull request, or discard it. Under a finished task's log, ask it for more: it continues
  in the same worktree, is reviewed again, and pushes to the same PR (the orchestrator can do this
  too, with `follow_up_task`). At most `max_parallel_tasks` tasks (default 2; 0 for no limit) work
  at once; the rest wait in a queue. New tasks also wait while the 5-hour plan limit is at least
  `pause_tasks_at` full (default 85%), so they don't start only to stop at the limit midway. Before anything is pushed, the added lines are scanned for credentials
  (private keys, GitHub/AWS/Anthropic/OpenAI/Slack/Google/Stripe keys); a hit stops the push.
- **Long chats compact themselves**: once a chat's context passes `compact_chats_above` tokens
  (default 100,000), the next message first replaces the session with a summary. Every model call
  reads the whole context again, so a long chat otherwise costs more on every turn.
- **Live task cards**: a running task's card shows its phase, the step it is on and the steps
  before it (file reads, edits, commands, its notes, the reviewer's checks), live; expand it for
  every step.
- **Usage**: each task shows the tokens it used, its API-equivalent cost and its estimated share
  of a 5-hour limit (token kinds, turns, agent time and models on hover), counting up live while
  it runs, and each run's log line says the same. The plan meter in the top bar opens a breakdown for the last 5 hours, day or
  week: the plan limits over time, the token mix (cache writes cost about 20 times a read),
  what used the most, usage by kind and by model, and notes on what drove it. The limit share is
  estimated from how far the limit has risen per dollar of usage; Claude used elsewhere on the
  same plan makes it run high.
- **Best of N**: for a change where the approach is unclear, ask for 2 or 3 attempts (the
  orchestrator's `start_task` takes `attempts`). Each runs as its own task; once all have finished,
  a read-only judge compares their diffs and reviews, and only the chosen one gets a PR.
- **Pull requests**: every `pr_sync_minutes` (default 5) the server checks task PRs on GitHub. A PR
  merged there retires its task and removes the worktree; the task card shows CI and review state,
  and **Fix CI** / **Address review** hand failing checks or review comments back to the task.
- **Approvals**: commits, pushes, package installs, and similar commands pause the agent until
  you allow or deny them. **Always allow** stops asking for that kind of action; the shield button
  in the top bar lists what you allowed and takes it back.
- **Terminal**: ``Ctrl+` `` or the terminal button in the top bar opens a docked shell under the
  editor, with tabs for up to 8 terminals and a draggable height. A new terminal starts in the
  project selected in the top bar (in its task worktree if one is selected).
  Terminals keep running while the dock is hidden. The shell is PowerShell on Windows (`pwsh` if
  installed) and `$SHELL` or `/bin/bash` elsewhere; set `terminal.shell` to change it. See
  [Terminal security](#terminal-security).

## Configuration

See `config.example.yaml` for every option: the workspace and repos, models per role, billing,
remote access, and notifications. Set `workspace` to the folder holding your projects: every
folder in it becomes a project the agents can read and change, with no per-repo access levels. The app watches the folder (OS notifications, no polling), so
folders you add, remove or rename show up without a restart; repos listed in `config.yaml` stay.

### Agents' settings, MCP servers and schedules

- `agents.user_settings: true` also loads your user-level Claude Code settings (`~/.claude`) into
  every agent. Off by default, because your personal hooks and permissions then apply to them too.
- `agents.mcp_servers` gives Agent-mode chats extra MCP servers. Each server's tools ask for approval
  (**Always allow** trusts one server).
- `schedules` start tasks at cron times, e.g. a weekly dependency update. They run while the server
  runs; a run missed while it was stopped happens once at the next start (within 7 days). The Tasks
  panel lists them with their next time and **Run now**.

### Billing

`billing: subscription` (the default) removes `ANTHROPIC_API_KEY` and `ANTHROPIC_AUTH_TOKEN`
from the server's environment at startup, so agent runs always use your claude.ai plan login.
The top bar shows which account is in use. Set `billing: api` to use an API key instead.

### Guard

A guard runs before every tool call. In Agent mode, agents can read and edit files, run Bash, and
start tasks in every project. Chat mode is read-only everywhere. Files outside the workspace and
the listed repos are blocked.

Always blocked: force-push (including `+refspec`), pushing to main/master, `git reset --hard`,
`git clean -f`, `gh repo delete`, the PowerShell tool, and this app's private data (`data/`: the
remote access token, database, checkpoints, browser profile; logs stay readable).

Always needs approval, even with `auto_approve`: merging a PR; editing `config.yaml`, `.env` or
`guards.py`; and outside a task worktree, commands that throw away uncommitted work (`git checkout --`,
`git restore`, `git stash drop`, `git branch -D`, ...), which Undo can't bring back.

Needs approval unless `auto_approve` is on or you chose **Always allow** for that kind: `git commit`,
`git push`, `gh pr/issue create|edit|comment`, package installs, `curl | sh`, `docker`, and edits to
this app's own code (`src/personal_agent/`, `agents/`).
Bash in writable workspaces can still reach anything your user account can, so this is a
guardrail, not a sandbox. Only delegate repos you are comfortable with an agent changing.

### Terminal security

The terminal is a real shell running as your user, so no guard applies to it. The server decides
where it starts, from `config.yaml` repos, task worktrees, or the workspace folder; it never takes a
path from the browser. It is refused:

- to web pages this server didn't serve (the same Origin and loopback-Host checks as the live-events
  socket, which also block DNS rebinding) and, with remote access on, to devices that haven't signed in;
- to every device other than this computer, signed-in phones included, unless you set
  `terminal: { allow_remote: true }` (it only applies while remote access is on). Then anyone
  with the access token gets a shell on this computer.

Closing a terminal, or stopping or restarting the server, kills its shell and the programs it started.

### Phone access

1. Install [Tailscale](https://tailscale.com) on your computer and phone.
2. In `config.yaml`, set `remote: { enabled: true }` and restart.
3. Open the phone icon in the top bar for the address and the access token (stored in
   `data/remote_token`). Every device must sign in with it.
4. On iPhone, open the address in Safari, then Share > Add to Home Screen.

For push notifications (approval needed, task ready or failed), set `notifications.ntfy_topic`
to a long random name and subscribe to it in the [ntfy](https://ntfy.sh) app. Only short status
text is sent, never code.

### Letting agents improve this app

Agents can work on this project when it is in the workspace (or listed under `repos`).
Edits to its `config.yaml`, `.env`, and `src/personal_agent/guards.py` always need your
approval, so an agent cannot widen its own access unnoticed. When its source changes, a banner
offers to rebuild the UI and restart the server.

## Layout

```
agents/*.md                 specialist prompts (also usable by plain Claude Code: copy to ~/.claude/agents/)
src/personal_agent/
  server.py                 the FastAPI app: request checks, startup/shutdown, error handling
  services.py               the shared long-lived parts (config, store, bus, managers) routes use
  security.py               same-origin, loopback-host, proxy and sign-in checks
  routes/                   HTTP and WebSocket routes, one module per area
  procs.py                  running git / gh / claude with a deadline
  chat.py                   conversations: orchestrator turns, modes, @mentions, start_task tool
  tasks.py                  task pipeline in git worktrees, merge, pull requests
  review.py                 structured reviewer run
  runner.py                 one agent query -> UI events (shared by everything above)
  guards.py                 PreToolUse allow / deny / ask guard
  checkpoints.py            per-turn file snapshots for undo
  bus.py                    event fan-out to browsers, pending approvals
  workspace.py, gitops.py   file access, search, and git operations per workspace
  admin.py, watcher.py      self-update (rebuild / restart) and live file-change events
  remote.py, notify.py      remote sign-in and ntfy notifications
  terminal.py               integrated terminal: shells in a pseudo-terminal (ConPTY on Windows)
  store.py                  SQLite (data/agent.db)
frontend/                   React + Monaco IDE
tests/                      pytest
```

All local state (database, checkpoints, worktrees, access token) lives in `data/`, which is
gitignored along with `config.yaml` and `.env`.

## Tests

```sh
python -m uv run ruff check src tests
python -m uv run pytest
cd frontend && npm run typecheck && npm run lint && npm test   # seconds; `npm run build` takes minutes
```

CI (`.github/workflows/ci.yml`) runs the same on every pull request: the backend on Windows and
Linux, the frontend checks plus a production build. A third job loads the built UI in headless Chrome
(`tests/test_ui.py`, using `uicheck.py`): it opens a chat, visits every sidebar panel, and fails on any
uncaught error, console error or missing area. Locally it runs too when the UI is built and Edge or
Chrome is installed, and skips otherwise.

The tests run without a `config.yaml` (they use an empty one); set `PERSONAL_AGENT_CONFIG` to
point the app at a config file somewhere else.
