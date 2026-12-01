"""Skill installation and once-only delivery to idle Codex panes."""

from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from tmux_control_center.models import Pane
from tmux_control_center.onboarding import install_skill, onboard, ready_for_onboarding
from tmux_control_center.tmux import Tmux, TmuxError


@pytest.mark.parametrize(
    "screen, expected",
    [
        ("› Ask Codex to do anything\n GPT-6 · project", True),
        ("›\n", True),
        ("› my unfinished request", False),
        ("Working (esc to interrupt)\n› Ask Codex to do anything", False),
        ("Would you like to run this command?\n1. Yes", False),
        ("shell $", False),
    ],
)
def test_ready_composer(screen: str, expected: bool) -> None:
    """Recognize the observed empty composer without submitting drafts or approval prompts."""
    assert ready_for_onboarding(screen) is expected


def test_skill_install_preserves_unmanaged_files(tmp_path: Path) -> None:
    """Install and refresh managed skill contents, but never overwrite an unrelated skill."""
    installed = install_skill(tmp_path)
    assert installed.exists()
    original = installed.read_text()
    assert install_skill(tmp_path).read_text() == original
    (installed.parent / ".tcc-managed").unlink()
    with pytest.raises(TmuxError, match="unmanaged"):
        install_skill(tmp_path)
    assert installed.read_text() == original


def test_onboarding_delivers_once_with_exact_socket(tmp_path: Path) -> None:
    """Send the skill path and server-specific command once, recording delivery afterward."""
    adapter = Mock(spec=Tmux)
    adapter.socket = "isolated-server"
    adapter.run.return_value = ""
    adapter.panes.return_value = [
        Pane(
            "work",
            "@1",
            "1",
            "control-center",
            "%9",
            12,
            "node",
            "/project",
            "Codex",
            True,
            False,
            "main",
        )
    ]
    adapter.capture.return_value = "› Ask Codex to do anything"
    assert onboard(adapter, "%9", tmp_path / "SKILL.md", wait=0)
    message = adapter.send.call_args.args[1]
    assert str(tmp_path / "SKILL.md") in message
    assert "--socket isolated-server" in message
    assert "pane %9" in message
    adapter.send.assert_called_once()
    adapter.run.return_value = "1"
    assert not onboard(adapter, "%9", tmp_path / "SKILL.md", wait=0)
    adapter.send.assert_called_once()


def test_onboarding_refuses_draft_and_non_main_pane(tmp_path: Path) -> None:
    """Leave existing input and worker panes untouched when automatic delivery is unsafe."""
    adapter = Mock(spec=Tmux)
    adapter.run.return_value = ""
    main = Pane(
        "work",
        "@1",
        "1",
        "control-center",
        "%9",
        12,
        "node",
        "/project",
        "Codex",
        True,
        False,
        "main",
    )
    adapter.panes.return_value = [main]
    adapter.capture.return_value = "› Draft in progress"
    with pytest.raises(TmuxError, match="empty Codex prompt"):
        onboard(adapter, "%9", tmp_path / "SKILL.md", wait=0)
    adapter.panes.return_value = [replace(main, role="")]
    with pytest.raises(TmuxError, match="main control-center pane"):
        onboard(adapter, "%9", tmp_path / "SKILL.md", wait=0)
    adapter.send.assert_not_called()
