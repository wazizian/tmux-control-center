"""Agent identity and conservative lifecycle inference from tmux-visible terminal state."""

import re
from pathlib import Path

from tmux_control_center.models import Pane, Status


def terminal_agent(pane: Pane, screen: str) -> str:
    """Identify the foreground agent from tmux command/title and recognizable terminal UI."""
    command = Path(pane.command).name.lower()
    if command in {"codex", "claude", "aider", "gemini"}:
        return command.capitalize()
    # Ignore old agent output once an ordinary shell is back in the foreground.
    if command not in {"node", "bun", "env", "python", "python3"}:
        return "—"
    if re.search(r"\bClaude Code\b", pane.title, re.IGNORECASE) or re.search(
        r"(?m)^.*Claude Code v\d", screen
    ):
        return "Claude"
    if re.search(r"\bCodex\b", pane.title) or (
        re.search(r"(?m)^\s*›", screen) and "? for shortcuts" in screen
    ):
        return "Codex"
    return "—"


def terminal_status(pane: Pane, agent: str, screen: str) -> Status:
    """Infer status from current-screen UI markers; silence alone never implies idle."""
    if pane.dead:
        return Status.EXITED
    if agent == "—" or not screen.strip():
        return Status.UNKNOWN
    visible = "\n".join(screen.rstrip().splitlines()[-35:])
    if re.search(r"(?im)^\s*(?:Not logged in\s*·.*Run /login|[●•]\s*Login expired\b)", visible):
        return Status.WAITING
    if re.search(
        r"(?im)^\s*(?:[›❯>]\s*)?(?:would you like to run|would you like to make|"
        r"do you want to proceed|do you want to allow|allow .*\?)",
        visible,
    ) and re.search(r"(?im)^\s*(?:[›❯>]\s*)?1[.)]\s+(?:Yes|Allow)", visible):
        return Status.WAITING
    if re.search(r"(?im)^\s*(?:Enter to select|Enter to confirm|Enter to approve).*Esc", visible):
        return Status.WAITING
    # These are live UI indicators, not arbitrary occurrences of 'working' in messages.
    if re.search(
        r"(?im)^\s*(?:Working|Thinking|Running|[✢✳✶✻✽✺·*]\s*[^\n]+).*esc to (?:interrupt|cancel)",
        visible,
    ):
        return Status.WORKING
    if re.search(
        r"(?im)^\s*(?:[✢✳✶✻✽✺·*]\s*)?[^\n]*\(.*(?:esc to interrupt|↓\s*\d+\s*tokens).*(?:\)|…)",
        visible,
    ):
        return Status.WORKING
    prompt = "›" if agent == "Codex" else "❯" if agent == "Claude" else None
    if prompt and re.search(rf"(?m)^\s*{prompt}[^\n]*$", "\n".join(visible.splitlines()[-8:])):
        return Status.IDLE
    return Status.UNKNOWN


def clean_terminal(output: str) -> str:
    """Remove empty agent composers and Claude footer chrome, preserving visible task output."""
    lines: list[str] = []
    for line in output.splitlines():
        line = line.rstrip()
        stripped = line.strip()
        if stripped in {"› Ask Codex to do anything", "❯", "›"}:
            continue
        if stripped and set(stripped) <= {"─", "━"}:
            continue
        if stripped.startswith(("⏵⏵ ", "? for shortcuts", "shift+tab to cycle")):
            continue
        if line or (lines and lines[-1]):
            lines.append(line)
    return "\n".join(lines).strip("\n")
