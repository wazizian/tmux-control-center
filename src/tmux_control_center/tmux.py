"""Small subprocess adapter for the tmux CLI, without shell interpolation."""

import os
import re
import shlex
import subprocess
import sys
import uuid
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from tmux_control_center.models import Pane


class TmuxError(RuntimeError):
    """An actionable tmux failure or invalid target."""


@dataclass(frozen=True)
class Tmux:
    """Address a tmux server, optionally through a separate socket name."""

    socket: str | None = None
    timeout: float = 4.0

    def run(self, *arguments: str, stdin: str | None = None) -> str:
        """Run tmux arguments with optional stdin; return stdout or raise TmuxError."""
        command = ["tmux"]
        if self.socket:
            command.extend(["-L", self.socket])
        try:
            completed = subprocess.run(
                [*command, *arguments],
                input=stdin,
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=True,
            )
        except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            detail = (
                error.stderr if isinstance(error, subprocess.CalledProcessError) else str(error)
            )
            raise TmuxError(str(detail).strip()) from error
        return completed.stdout.rstrip("\n")

    def panes(self, session: str | None = None) -> list[Pane]:
        """List panes in the selected session (or every session) as typed records."""
        fields = (
            "session_name",
            "window_id",
            "window_index",
            "window_name",
            "pane_id",
            "pane_pid",
            "pane_current_command",
            "pane_current_path",
            "pane_title",
            "pane_active",
            "pane_dead",
            "@tcc_role",
            "@tcc_thread",
        )
        output = self.run("list-panes", "-a", "-F", "\t".join(f"#{{{field}}}" for field in fields))
        panes = []
        for line in output.splitlines():
            parts = line.split("\t")
            if len(parts) != len(fields):
                continue
            if session is not None and parts[0] != session:
                continue
            panes.append(
                Pane(
                    session=parts[0],
                    window_id=parts[1],
                    window_index=parts[2],
                    window_name=parts[3],
                    pane_id=parts[4],
                    pid=int(parts[5] or "0"),
                    command=parts[6],
                    cwd=parts[7],
                    title=parts[8],
                    active=parts[9] == "1",
                    dead=parts[10] == "1",
                    role=parts[11],
                    thread_id=parts[12],
                )
            )
        return panes

    def validate_pane(self, pane_id: str) -> None:
        """Require an existing stable %pane ID; raise TmuxError for other targets."""
        if not re.fullmatch(r"%\d+", pane_id):
            raise TmuxError("Use a stable pane ID such as %3 (see tcc list).")
        if not any(pane.pane_id == pane_id for pane in self.panes()):
            raise TmuxError(f"Pane {pane_id} no longer exists.")

    def capture(self, pane_id: str, lines: int = 80, *, history: bool = True) -> str:
        """Capture trailing pane lines; history=False reads only the currently visible screen."""
        self.validate_pane(pane_id)
        start = f"-{lines}" if history else "0"
        output = self.run("capture-pane", "-p", "-J", "-t", pane_id, "-S", start)
        return "\n".join(output.splitlines()[-lines:])

    def send(self, pane_id: str, message: str, submit: bool = False) -> None:
        """Paste literal UTF-8 text into a pane, optionally pressing Enter afterward."""
        self.validate_pane(pane_id)
        # Bracketed paste preserves multiline prompts and avoids interpreting text as keys.
        buffer_name = f"tcc-{uuid.uuid4().hex}"
        self.run("load-buffer", "-b", buffer_name, "-", stdin=message)
        try:
            self.run("paste-buffer", "-p", "-d", "-b", buffer_name, "-t", pane_id)
        finally:
            with suppress(TmuxError):  # paste-buffer -d removed it on success.
                self.run("delete-buffer", "-b", buffer_name)
        if submit:
            self.run("send-keys", "-t", pane_id, "Enter")

    def focus(self, pane_id: str) -> None:
        """Select the pane's window and pane in its owning session."""
        self.validate_pane(pane_id)
        self.run("select-window", "-t", pane_id)
        self.run("select-pane", "-t", pane_id)

    def launch(self, session: str, name: str, agent_command: list[str], agents: int = 1) -> str:
        """Create or reuse the dashboard in session; return its stable window ID."""
        existing = [pane for pane in self.panes(session) if pane.window_name == name]
        if existing:
            if not any(pane.role == "gpu" for pane in existing):
                raise TmuxError(f"Window {name!r} exists but is not a control center.")
            self.run("select-window", "-t", existing[0].window_id)
            return existing[0].window_id
        command = [sys.executable, "-m", "tmux_control_center"]
        if self.socket:
            command.extend(["--socket", self.socket])
        agent_command = [
            "env",
            f"PATH={Path(sys.executable).parent}{os.pathsep}{os.environ.get('PATH', '')}",
            *agent_command,
        ]
        gpu_command = shlex.join([*command, "gpu"])
        table_command = shlex.join([*command, "dashboard", "--session", session])
        top = self.run(
            "new-window",
            "-d",
            "-P",
            "-F",
            "#{pane_id}",
            "-t",
            f"{session}:",
            "-n",
            name,
            table_command,
        )
        self.run("set-option", "-p", "-t", top, "@tcc_role", "dashboard")
        window_id = self.run("display-message", "-p", "-t", top, "#{window_id}")
        self.run("set-option", "-w", "-t", window_id, "automatic-rename", "off")
        self.run("set-option", "-w", "-t", window_id, "remain-on-exit", "on")
        bottom_left = self.run(
            "split-window",
            "-d",
            "-v",
            "-l",
            "50%",
            "-t",
            top,
            "-P",
            "-F",
            "#{pane_id}",
            gpu_command,
        )
        self.run("set-option", "-p", "-t", bottom_left, "@tcc_role", "gpu")
        bottom_right = self.run(
            "split-window",
            "-d",
            "-h",
            "-l",
            "70%",
            "-t",
            bottom_left,
            "-P",
            "-F",
            "#{pane_id}",
            shlex.join(agent_command),
        )
        self.run("set-option", "-p", "-t", bottom_right, "@tcc_role", "main")
        for index in range(1, agents):
            extra = self.run(
                "split-window",
                "-d",
                "-v",
                "-l",
                f"{100 // (agents - index + 1)}%",
                "-t",
                bottom_right,
                "-P",
                "-F",
                "#{pane_id}",
                shlex.join(agent_command),
            )
            self.run("set-option", "-p", "-t", extra, "@tcc_role", "main")
        self.focus(bottom_right)
        return window_id
