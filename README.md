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

### Global launch prefix

Create the user-wide config once:

```sh
tcc config --init
```

Edit `~/.config/tcc/config.toml` (or `$XDG_CONFIG_HOME/tcc/config.toml`):

```toml
[launch]
agent_prefix = "nice -n 10"
```

That prefix is applied automatically to every main agent launched with `tcc`,
including Codex, Claude and custom commands. It does not wrap the GPU monitor or
dashboard. The generated template starts with an empty prefix; choose the command
you want. `tcc config` prints the path and `--init` never overwrites existing settings.

```sh
tcc launch --agent-command claude             # uses the global prefix
tcc launch --agent-prefix 'env MY_SETTING=1'  # replaces the configured prefix
tcc launch --agent-prefix ''                 # no prefix for this launch
tcc launch --config /path/to/config.toml     # alternative config file
```

Precedence: explicit `--agent-prefix` (including empty) → config → no prefix.
A missing default config is fine; a missing explicitly selected file, invalid TOML,
or unknown setting is reported. Settings affect new launches; existing panes are
not restarted or modified. The personal config is outside this repository.

### Custom agent commands and prefixes

```sh
uv run tcc launch --agent-command 'claude'
uv run tcc launch --agent-command 'codex' --agent-prefix 'nice -n 10'
uv run tcc launch --agent-command 'claude' --agent-prefix 'env MY_SETTING="some value"'
uv run tcc launch --agent-command 'codex --model my-model' --agent-prefix '/path/to/wrapper --option'
```

The prefix runs before the agent executable and its arguments in every main pane.
Quoted arguments are preserved. `--agent-command` also accepts a complete wrapped
command, but the separate `--agent-prefix` option retains Codex identification for
automatic skill onboarding. Claude and other agents are not automatically onboarded.
Wrappers that change PATH can resolve the agent themselves; only the outermost
executable is checked locally. If the wrapper requires interaction, finish it and
use `tcc onboard %ID` once Codex is ready.

Commands are argument lists, not shell programs: `$VAR`, `~`, pipes and redirects
are not expanded. Use an executable wrapper script for shell setup. Existing
windows are reused without restarting agents; choose a new `--name` to launch a
different command. The master skill tells the control-center agent to delegate
implementation to worker panes, even when the user says "fix" or "implement".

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

Agent identity and status use tmux's foreground command, pane title and current
visible screen; `/proc` is not required. `working` recognizes active terminal
indicators, `idle` recognizes the input composer, and `waiting` recognizes approval
menus or login prompts. These are conservative UI heuristics: changed or ambiguous
screens remain `unknown`; silence does not imply idle. Retained dead panes show
`exited`. Codex events supply public answers, not status. Status checks exclude
scrollback so old progress indicators do not keep a session marked working.

One row represents each window; extra agents are counted and available in Details.
Non-agent shell windows remain visible. Control-center windows, including their
main agent panes, are excluded.

### Claude Code support

Claude Code supports tmux command/title detection, visible working/idle/approval/
login status, terminal capture/live Details, pane navigation and the generic
message composer. Details and expanded rows retain the visible terminal excerpt
instead of just the last few footer lines, and hide empty composers and footer
chrome. There is no Claude transcript adapter, full-answer extraction or automatic
skill onboarding. Content outside the available terminal capture cannot be shown.

Claude UI fixtures cover status and excerpt rendering. The local Claude login
screen is checked read-only; a complete authenticated Claude task has not been
verified end to end.

## Scheduled shutdown and recovery

Schedule a **one-shot** save and graceful shutdown at an absolute time with a UTC
offset (the offset avoids daylight-saving ambiguity):

```sh
tcc save-at --at '2026-12-07T02:00:00+01:00' --output ~/tcc-recovery.txt
```

This targets Codex and Claude panes across all sessions on the selected tmux server,
including the control center's main agents. Add `--session NAME` to restrict the
scope, or put `--socket NAME` before `save-at` for another tmux server. Shells,
GPU/dashboard monitors and other programs are recorded but are not sent Ctrl-D.
GitHub Copilot CLI has no session-ID or shutdown/restore adapter in this version;
it is skipped by recovery and its Ctrl-D behavior has not been verified.
The worker runs in a separate `tcc-save` session, so closing the invoking terminal
does not cancel it. Only one save worker may run per server.

The file is created immediately, then refreshed at the deadline to include newly
opened panes. Before sending any keys, the worker checkpoints all targets. It
sends one Ctrl-D per agent per round, rechecking pane identity and foreground
command every time. The defaults are a two-second interval and a two-minute total
shutdown timeout (`--interval` and `--timeout` override these). Agents that do not
exit are recorded as `timeout`; there is no force-kill fallback.
A disposable real-CLI check found that Codex 0.174.0 exited its sign-in screen
after one Ctrl-D, while Claude 2.1.335 ignored three Ctrl-D attempts at its initial
theme selector. Authenticated idle/working sessions remain unverified; EOF is not
a universal exit command across all UI states. Unexpected pane
replacement, missing panes or uncertain foreground programs stop further keys to
that pane. No tmux polling approach can eliminate every foreground-change race;
avoid manually replacing agents while shutdown is running.

The UTF-8 `.txt` file contains readable JSON: session/tab/pane metadata, working
directories, original window layouts, before/after terminal captures (up to 2,000
lines each), verified UUIDs, quoted resume commands, attempt counts and outcomes.
It is written atomically with owner-only permissions and synced to disk after
each attempt. Existing files are never overwritten by a new schedule. A `partial`
result, `stopped_missing_id`, or an interrupted `stopping` state needs review.

Codex IDs come from an unambiguous local thread match or explicit binding. New
`codex resume UUID` / `claude --resume UUID` exit banners also supply IDs; stale
banners present before shutdown are ignored. Missing or conflicting IDs are never
replaced with the most recent session. If the agent does not print an exit banner,
you can bind a known ID **before scheduling**:

```sh
tcc recovery-bind %12 Claude 12345678-1234-1234-1234-123456789abc
```

Cancel a pending or running save (already exited agents stay exited):

```sh
tcc cancel-save ~/tcc-recovery.txt
```

After reboot, preview the commands, then explicitly restore into a new session:

```sh
tcc restore ~/tcc-recovery.txt
tcc restore ~/tcc-recovery.txt --session recovered --execute
tmux attach -t recovered
```

Restore groups agent panes by their original tabs, deduplicates shared session IDs
and uses the original layout when every pane in a tab is restorable; otherwise it
tiles the restored agents. Missing IDs are skipped; missing working directories or
invalid IDs abort validation before launch. An existing destination session is not
reused. The saved global launch prefix is applied; arbitrary per-agent launch flags,
remote environments, non-agent programs and the control-center UI are not recreated.
Run `tcc launch --session recovered` to add the control center again.

Keep the file on persistent storage, along with project files and the original
Codex/Claude session stores (normally `~/.codex` and `~/.claude`). The text file is a
recovery manifest, **not a backup of those stores**. A reboot before the scheduled
time stops the worker; it is not automatically rescheduled. Saving does not reboot
the server, and an interrupted schedule cannot guarantee that every agent exited.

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
