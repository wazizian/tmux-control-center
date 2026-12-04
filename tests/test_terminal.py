"""Status and excerpts depend only on tmux metadata and visible terminal UI."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from tmux_control_center.agents import AgentCollector, Thread
from tmux_control_center.models import Pane, Status
from tmux_control_center.terminal import clean_terminal, terminal_agent, terminal_status
from tmux_control_center.tmux import Tmux, TmuxError


def agent_pane(command: str = "claude") -> Pane:
    """Return a foreground agent pane without consulting any process table."""
    return Pane("test", "@1", "1", "work", "%1", 0, command, "/tmp", "Work", True, False)


@pytest.mark.parametrize(
    ("agent", "screen", "expected"),
    [
        ("Claude", "● Done\n❯ \n⏵⏵ auto mode on (shift+tab to cycle)", Status.IDLE),
        ("Claude", "✻ Working… (4s · ↓ 200 tokens · esc to interrupt)\n❯", Status.WORKING),
        ("Claude", "Not logged in · Run /login\n────\n❯\n────", Status.WAITING),
        ("Claude", "● Login expired · Please run /login\n❯", Status.WAITING),
        ("Claude", "Do you want to proceed?\n❯ 1. Yes\n  2. No", Status.WAITING),
        ("Codex", "Working (41s • esc to interrupt)\n› Ask Codex to do anything", Status.WORKING),
        ("Codex", "Answer\n› Ask Codex to do anything\n? for shortcuts", Status.IDLE),
        ("Codex", "Would you like to run this?\n› 1. Yes\n2. No", Status.WAITING),
        ("Claude", "The word working in an answer is not a lifecycle marker.", Status.UNKNOWN),
        ("Claude", "", Status.UNKNOWN),
        ("—", "❯", Status.UNKNOWN),
    ],
)
def test_visible_status(agent: str, screen: str, expected: Status) -> None:
    """Recognize UI markers without guessing from silence or ordinary prose."""
    assert terminal_status(agent_pane(), agent, screen) == expected
    assert terminal_status(replace(agent_pane(), dead=True), agent, screen) == Status.EXITED


@pytest.mark.parametrize(
    ("command", "title", "screen", "expected"),
    [
        ("claude", "Work", "", "Claude"),
        ("node", "✳ Claude Code", "", "Claude"),
        ("node", "Work", "Claude Code v2.1.322\n❯", "Claude"),
        ("node", "Work", "› Ask Codex to do anything\n? for shortcuts", "Codex"),
        ("bash", "Claude Code", "Claude Code v2.1.322\n❯", "—"),
        ("node", "Work", "unknown application", "—"),
    ],
)
def test_agent_identity(command: str, title: str, screen: str, expected: str) -> None:
    """Detect native/wrapped agents and ignore stale agent screens after returning to a shell."""
    assert terminal_agent(replace(agent_pane(command), title=title), screen) == expected


def test_claude_excerpt_preserves_answer_above_footer(tmp_path: Path) -> None:
    """Keep the visible response even with a large empty composer below it."""
    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = (
        "Claude Code v2.1.322\n● Useful answer\n  second line\n"
        + "\n" * 25
        + "────\n❯ \xa0\n────\n⏵⏵ auto mode on (shift+tab to cycle)"
    )
    snapshot = AgentCollector(adapter, tmp_path).inspect(agent_pane(), [])
    assert snapshot.agent == "Claude"
    assert snapshot.status == Status.IDLE
    assert "● Useful answer\n  second line" in snapshot.message
    assert "auto mode" not in snapshot.message
    assert "❯" not in snapshot.message
    adapter.capture.assert_called_once_with("%1", 120, history=False)


def test_terminal_status_overrides_old_rollout_and_capture_failure(tmp_path: Path) -> None:
    """A stale completed turn cannot mask visible work or a failed terminal capture."""
    path = tmp_path / "rollout.jsonl"
    path.write_text(
        '{"type":"event_msg","payload":{"type":"task_complete",'
        '"last_agent_message":"Previous answer"}}\n'
    )
    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = "Working (41s • esc to interrupt)\n›"
    collector = AgentCollector(adapter, tmp_path)
    threads = [Thread("id", "Work", "/tmp", path)]
    snapshot = collector.inspect(agent_pane("codex"), threads)
    assert snapshot.status == Status.WORKING
    assert snapshot.message == "Previous answer"
    adapter.capture.side_effect = TmuxError("pane unavailable")
    assert collector.inspect(agent_pane("codex"), threads).status == Status.UNKNOWN


def test_cleanup_preserves_typed_prompts_and_indentation() -> None:
    """Remove empty composers, keeping actual requests and formatted output intact."""
    assert clean_terminal("❯ explain this\n  answer\n› Ask Codex to do anything\n") == (
        "❯ explain this\n  answer"
    )
