"""Install the bundled skill and introduce it to an idle main Codex pane."""

import os
import re
import shlex
import sys
import time
from pathlib import Path

from tmux_control_center.tmux import Tmux, TmuxError


def install_skill(codex_home: Path | None = None) -> Path:
    """Install the bundled skill in the Codex home; preserve unrelated existing skills."""
    root = codex_home or Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
    destination = root / "skills" / "tcc"
    source = Path(__file__).parent / "skills" / "tcc" / "SKILL.md"
    marker = destination / ".tcc-managed"
    if destination.exists() and not marker.exists():
        raise TmuxError(f"An unmanaged skill exists at {destination}; leaving it unchanged.")
    destination.mkdir(parents=True, exist_ok=True)
    if not marker.exists():
        marker.write_text("Managed by tmux-control-center.\n")
    target = destination / "SKILL.md"
    content = source.read_text()
    if not target.exists() or target.read_text() != content:
        target.write_text(content)
    return target.resolve()


def ready_for_onboarding(screen: str) -> bool:
    """Return whether Codex shows a recognized empty composer without a running turn."""
    if "esc to interrupt" in screen.lower():
        return False
    prompts = re.findall(r"(?m)^\s*›\s*([^\n]*)", screen)
    if not prompts:
        return False
    # Unknown text may be a user's draft: leave it alone and allow a later retry.
    return prompts[-1].strip() in {"", "Ask Codex to do anything"}


def onboard(tmux: Tmux, pane_id: str, skill_path: Path, wait: float = 15) -> bool:
    """Send one skill-loading message to a ready main Codex pane; return False on prior delivery."""
    tmux.validate_pane(pane_id)
    if tmux.run("show-options", "-p", "-v", "-q", "-t", pane_id, "@tcc_skill_sent"):
        return False
    deadline = time.monotonic() + wait
    while True:
        pane = next((pane for pane in tmux.panes() if pane.pane_id == pane_id), None)
        if pane is None or pane.dead or pane.role != "main":
            raise TmuxError("Skill onboarding requires a live main control-center pane.")
        if pane.command in {"codex", "node"} and ready_for_onboarding(tmux.capture(pane_id)):
            break
        if time.monotonic() >= deadline:
            raise TmuxError(
                f"Pane {pane_id} is not at an empty Codex prompt. "
                f"When ready, retry with tcc onboard {pane_id}."
            )
        time.sleep(0.25)
    command = [sys.executable, "-m", "tmux_control_center"]
    if tmux.socket:
        command.extend(["--socket", tmux.socket])
    message = (
        f"Use the $tcc skill: read {skill_path} now. "
        f"You are the main control-center agent in pane {pane_id}, tmux session {pane.session!r}. "
        f"The exact command available here is: {shlex.join(command)} . "
        "Use that command in place of tcc in the skill examples. "
        "Your master role is coordination: delegate implementation requests to dedicated worker panes; "
        "do not code or edit project source yourself. "
        "Load the skill, then briefly acknowledge readiness. "
        "Do not send tasks to other panes merely because of this setup message."
    )
    tmux.send(pane_id, message, submit=True)
    tmux.run("set-option", "-p", "-t", pane_id, "@tcc_skill_sent", "1")
    return True
