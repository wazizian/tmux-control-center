"""Launch monitors and provide tmux controls for humans and coding agents."""

import argparse
import json
import shlex
import shutil
import sys
from dataclasses import asdict
from pathlib import Path

from tmux_control_center.agents import AgentCollector
from tmux_control_center.config import config_path, init_config, load_prefix
from tmux_control_center.onboarding import install_skill, onboard
from tmux_control_center.tmux import Tmux, TmuxError
from tmux_control_center.ui import DashboardApp, GpuApp


def parser() -> argparse.ArgumentParser:
    """Build the tcc command parser and return it without side effects."""
    cli = argparse.ArgumentParser(description="tmux GPU and coding-agent control center")
    cli.add_argument("--socket", help="tmux socket name (tmux -L)")
    commands = cli.add_subparsers(dest="command", required=True)
    launch = commands.add_parser("launch", help="Create or select the control-center window")
    launch.add_argument("--session", help="Existing tmux session; defaults to current session")
    launch.add_argument("--name", default="control-center")
    launch.add_argument(
        "--no-onboard", action="store_true", help="Skip the Codex skill setup message"
    )
    launch.add_argument("--agents", type=int, default=1, choices=range(1, 5))
    launch.add_argument(
        "--agent-command", default="codex", help="Agent executable and arguments for each main pane"
    )
    launch.add_argument(
        "--agent-prefix",
        default=None,
        metavar="COMMAND",
        help="Override the configured global prefix; use an empty string to disable it",
    )
    launch.add_argument(
        "--config", type=Path, help="Use this TOML config instead of the user-wide default"
    )
    config = commands.add_parser("config", help="Show the global config path or create a template")
    config.add_argument(
        "--init",
        action="store_true",
        help="Create a template without overwriting existing settings",
    )
    config.add_argument(
        "--config", type=Path, help="Use this path instead of the user-wide default"
    )
    for name in ("dashboard", "list"):
        command = commands.add_parser(
            name, help="Display agent tabs" if name == "dashboard" else "JSON snapshot of tabs"
        )
        command.add_argument("--session")
    commands.add_parser("gpu", help="Display local NVIDIA metrics")
    commands.add_parser("install-skill", help="Install the bundled tcc Codex skill")
    onboarding = commands.add_parser(
        "onboard", help="Load the tcc skill in an existing main Codex pane"
    )
    onboarding.add_argument("pane")
    capture = commands.add_parser("capture", help="Read a pane's terminal output")
    capture.add_argument("pane")
    capture.add_argument("--lines", type=int, default=80)
    capture.add_argument(
        "--raw", action="store_true", help="Preserve terminal padding and blank lines"
    )
    send = commands.add_parser("send", help="Paste literal text into a pane")
    send.add_argument("pane")
    send.add_argument("text", nargs="?")
    send.add_argument("--file", type=Path)
    send.add_argument("--enter", action="store_true", help="Submit after pasting")
    focus = commands.add_parser("focus", help="Jump to a pane")
    focus.add_argument("pane")
    bind = commands.add_parser("bind", help="Associate a pane with an explicit Codex thread ID")
    bind.add_argument("pane")
    bind.add_argument("thread_id")
    return cli


def launch_command(command: str, prefix: str = "") -> tuple[list[str], bool]:
    """Parse an agent and optional wrapper into literal argv; return argv and Codex identity."""
    agent_arguments = shlex.split(command)
    prefix_arguments = shlex.split(prefix)
    if not agent_arguments:
        raise TmuxError("--agent-command must include an executable.")
    is_codex = Path(agent_arguments[0]).name == "codex"
    arguments = [*prefix_arguments, *agent_arguments]
    executable = shutil.which(arguments[0])
    if executable is None:
        raise TmuxError(
            f"Launch executable {arguments[0]!r} not found. "
            "Use an installed executable; for environment assignments use 'env KEY=value'."
        )
    # Resolve only the outer command: wrappers such as env may provide their own PATH.
    arguments[0] = executable
    return arguments, is_codex


def main() -> None:
    """Dispatch CLI arguments to tmux or Textual; exit with a readable error on failure."""
    cli = parser()
    arguments = cli.parse_args()
    tmux = Tmux(arguments.socket)
    try:
        match arguments.command:
            case "config":
                selected = arguments.config or config_path()
                print(init_config(selected) if arguments.init else selected.expanduser())
            case "launch":
                configured_prefix = load_prefix(arguments.config)
                prefix = (
                    arguments.agent_prefix
                    if arguments.agent_prefix is not None
                    else configured_prefix
                )
                session = arguments.session or tmux.run("display-message", "-p", "#{session_name}")
                agent_command, is_codex = launch_command(arguments.agent_command, prefix)
                should_onboard = not arguments.no_onboard and is_codex
                skill_path = install_skill() if should_onboard else None
                window_id = tmux.launch(session, arguments.name, agent_command, arguments.agents)
                print(window_id)
                if skill_path:
                    for pane in tmux.panes(session):
                        if pane.window_id == window_id and pane.role == "main":
                            try:
                                onboard(tmux, pane.pane_id, skill_path)
                            except TmuxError as error:
                                print(
                                    f"tcc: dashboard ready; onboarding deferred: {error}",
                                    file=sys.stderr,
                                )
            case "install-skill":
                print(install_skill())
            case "onboard":
                delivered = onboard(tmux, arguments.pane, install_skill())
                print(
                    "Skill setup message sent."
                    if delivered
                    else "Skill setup already sent to this pane."
                )
            case "gpu":
                GpuApp().run()
            case "dashboard":
                session = arguments.session or tmux.run("display-message", "-p", "#{session_name}")
                DashboardApp(tmux, session).run()
            case "list":
                windows = AgentCollector(tmux).collect(arguments.session)
                print(
                    json.dumps([asdict(window) for window in windows], ensure_ascii=False, indent=2)
                )
            case "capture":
                if arguments.lines < 1:
                    cli.error("--lines must be positive")
                output = tmux.capture(arguments.pane, arguments.lines)
                if not arguments.raw:
                    cleaned: list[str] = []
                    for line in output.splitlines():
                        line = line.rstrip()
                        if line or (cleaned and cleaned[-1]):
                            cleaned.append(line)
                    output = "\n".join(cleaned).rstrip("\n")
                print(output)
            case "send":
                if (arguments.text is None) == (arguments.file is None):
                    cli.error("Provide either text or --file, exactly once")
                message = arguments.file.read_text() if arguments.file else arguments.text
                tmux.send(arguments.pane, message, arguments.enter)
            case "focus":
                tmux.focus(arguments.pane)
            case "bind":
                tmux.validate_pane(arguments.pane)
                threads = AgentCollector(tmux).threads()
                if not any(thread.thread_id == arguments.thread_id for thread in threads):
                    raise TmuxError("Thread ID was not found in the local Codex store.")
                tmux.run(
                    "set-option", "-p", "-t", arguments.pane, "@tcc_thread", arguments.thread_id
                )
    except (TmuxError, OSError, ValueError) as error:
        print(f"tcc: {error}", file=sys.stderr)
        raise SystemExit(1) from error
