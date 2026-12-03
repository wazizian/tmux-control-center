# tmux control center

Python 3.14, Textual and Rich dashboard in a native tmux window. One agent row per tmux window across the top, with NVIDIA utilization and VRAM
at the bottom left and interactive Codex at the bottom right.

## Install and launch

Requires Python 3.14, uv, tmux, Codex CLI, and NVIDIA drivers (`nvidia-smi`) on the
machine where tmux runs. No GPU Python bindings or root privileges are required.

```sh
uv sync
uv run tcc launch                 # inside the target tmux session
uv run tcc launch --session work  # target an existing session explicitly
uv run tcc launch --agents 2      # two main Codex panes in a new dashboard
```

The default window name is `control-center`. Launching again selects the existing
window without restarting agents. Choose `--name another-center` for another layout.
For Codex, launch installs the bundled `tcc` skill into `$CODEX_HOME/skills/tcc`
(default `~/.codex/skills/tcc`) and sends one setup message to each main pane once
an empty composer is visible. Main panes get the project's executable directory on
PATH; the message also includes an absolute command for existing sessions. Reusing
a dashboard does not resend a setup message already delivered to that pane.

Use `--no-onboard` to skip this behavior. Custom non-Codex agent commands are not
onboarded. If Codex needs login/trust confirmation, is busy, or has a draft, launch
leaves it alone and prints a retry command. After it is ready:

```sh
uv run tcc onboard %9
```

`uv run tcc install-skill` installs only the skill. An unrelated existing `tcc`
skill is preserved and reported rather than overwritten. Onboarding requests that
Codex read the skill and acknowledge readiness; it does not assign other agents work.

Normal tmux navigation, resizing and zoom work. Closing a monitor pane leaves agents
running. `--agent-command 'bash'` substitutes a shell for Codex.

## Monitor and interact

```sh
uv run tcc list --session work
uv run tcc capture %3 --lines 100
uv run tcc send %3 'Please review the latest changes' --enter
uv run tcc focus %3
uv run tcc bind %3 THREAD_UUID
uv run tcc gpu
uv run tcc dashboard --session work
```

`send` pastes literal text, and only submits when `--enter` is supplied. Use
`--file prompt.txt` for multiline text. All pane operations require stable `%IDs`.
The main Codex session can use these commands or the tmux CLI directly to interact
with other panes. Existing Codex permission settings still apply.

`capture` removes trailing terminal padding and collapses repeated blank lines,
while preserving indentation and visible text. Use `capture %3 --raw` to retain
the original spacing. `--lines` limits terminal lines before cleanup; capture is
a screen excerpt, not necessarily the agent's last response.

In the table: arrows select rows, Enter jumps to the primary agent, and **Tab**
expands the selected session beneath the list. The expanded view shows the full
latest answer in a scrollable area and focuses a message field. **Enter** or the
**Send** button sends to that pane without changing tmux focus. **Escape** collapses
the view. Tab toggles expansion when the list has focus; elsewhere Tab/Shift+Tab
move between the answer, composer and Send button. Space types a normal space in
the message field.

Replies refresh while you compose. Drafts survive refreshes and collapse/reopen
within the running dashboard. The expanded view stays pinned to its displayed pane,
even if another pane in that window becomes active. Failed sends keep the draft;
inspect the pane before retrying, since a failure can occur after text was pasted.
A disappearing session disables Send. Drafts are not saved across dashboard restarts.

`d` opens live details. Select an agent with the arrow keys to see its recent
terminal output (up to 120 lines), refreshed every second: visible progress,
commands/tool activity and any reasoning summaries that the agent displays in its
terminal. The **Latest answer** tab holds its full public response and refreshes
with the dashboard. Details does not extract private reasoning from logs.
Press `f` to pause/resume automatic scrolling; updates continue while paused.
Enter explicitly jumps to the agent; Escape closes Details and stops its captures.

`r` refreshes and `q` closes the monitor. Those letter shortcuts remain ordinary
text while typing a message.

## Data and status

NVIDIA metrics refresh every second; agent rows every two seconds. Each GPU shows
utilization and used/total VRAM in GiB. Missing metrics are `N/A`; query failures
are shown visibly, never as zero usage.

Codex titles and rollout paths come from its local read-only `state_*.sqlite` store.
Matching uses a unique exact pane title plus working directory. `tcc bind` sets an
explicit thread ID when matching is ambiguous (for example renamed conversations).
Codex's private on-disk format may change; unrecognized data falls back to a labeled
screen excerpt. Authentication files are never read. Only public assistant messages are displayed;
user prompts, reasoning and tool payloads in rollout records are ignored.

`working` and `idle` follow explicit turn events; silence does not imply idle.
`waiting` is recognized for recorded approval/input events or visible approval
prompts; unsupported or ambiguous states remain `unknown`. Closed processes with
retained tmux panes show `exited`. Other agents are detected by process name and use
screen excerpts; they do not claim precise lifecycle status. One row represents each
window; extra agents are counted and available in the detail view. Non-agent shell
windows remain visible. Control-center windows, including their main agent panes, are excluded.

### Claude Code support

Claude Code currently has basic terminal integration: process-name detection,
terminal capture/live Details, pane navigation, and the generic message composer.
There is no Claude-specific session/transcript adapter, reliable working/idle
tracking, full-answer extraction, or automatic skill onboarding. Its displayed
message is a labeled screen excerpt; status may remain `unknown`. Generic tmux
operations and mocked Claude detection are tested, but a real Claude Code session
has not been verified end to end.

## Development

```sh
uv sync --group dev
uv run ruff check .
uv run ruff format --check .
uv run flake8 src tests
uv run mypy
uv run pytest
```

Ruff handles formatting, standard lint, imports, naming conventions and builtin
shadowing. Flake8 runs only `VNE001`/`VNE002` from `flake8-variables-names` for short
or vague variable names. mypy runs in strict mode. Tests use synthetic Codex/GPU
records, Textual's headless driver and a separate tmux server. They do not send
messages to existing agent sessions. `.optmem/` is local and excluded from Git.

The tmux server can be selected with `tcc --socket NAME ...` for isolated use.
