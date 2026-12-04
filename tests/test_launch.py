"""Command prefixes preserve agent identity and literal argument boundaries."""

from unittest.mock import Mock

import pytest

from tmux_control_center.cli import launch_command, main
from tmux_control_center.tmux import Tmux, TmuxError


@pytest.mark.parametrize(
    "command,prefix,expected,is_codex",
    [
        (
            "codex --model 'model name'",
            "nice -n 10",
            ["/bin/nice", "-n", "10", "codex", "--model", "model name"],
            True,
        ),
        (
            "claude 'literal $(echo no)'",
            "env LABEL='some value'",
            ["/bin/env", "LABEL=some value", "claude", "literal $(echo no)"],
            False,
        ),
        ("codex", "", ["/bin/codex"], True),
        ("env LABEL=value codex", "", ["/bin/env", "LABEL=value", "codex"], False),
    ],
)
def test_launch_command_preserves_arguments(
    monkeypatch: pytest.MonkeyPatch, command: str, prefix: str, expected: list[str], is_codex: bool
) -> None:
    """Check only the outer executable and retain identity from the unprefixed agent command."""
    lookup = Mock(side_effect=lambda executable: f"/bin/{executable}")
    monkeypatch.setattr("tmux_control_center.cli.shutil.which", lookup)
    assert launch_command(command, prefix) == (expected, is_codex)
    assert lookup.call_count == 1


def test_launch_command_rejects_invalid_input(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail clearly for an empty agent, missing wrapper or malformed quoting."""
    monkeypatch.setattr("tmux_control_center.cli.shutil.which", lambda executable: None)
    with pytest.raises(TmuxError, match="must include"):
        launch_command(" ", "env")
    with pytest.raises(TmuxError, match="missing-wrapper"):
        launch_command("codex", "missing-wrapper")
    with pytest.raises(ValueError, match="closing quotation"):
        launch_command("codex", "env LABEL='unterminated")


@pytest.mark.parametrize("agent,expected_install", [("codex", 1), ("claude", 0)])
def test_cli_prefix_keeps_codex_onboarding(
    monkeypatch: pytest.MonkeyPatch, agent: str, expected_install: int
) -> None:
    """Wrapping Codex keeps automatic skill installation; wrapping Claude does not enable it."""
    adapter = Mock(spec=Tmux)
    adapter.launch.return_value = "@1"
    adapter.panes.return_value = []
    installer = Mock()
    monkeypatch.setattr("tmux_control_center.cli.Tmux", Mock(return_value=adapter))
    monkeypatch.setattr("tmux_control_center.cli.install_skill", installer)
    monkeypatch.setattr("tmux_control_center.cli.shutil.which", lambda executable: "/bin/env")
    monkeypatch.setattr(
        "sys.argv",
        [
            "tcc",
            "launch",
            "--session",
            "test",
            "--agent-command",
            agent,
            "--agent-prefix",
            "env LABEL=wrapped",
        ],
    )
    main()
    adapter.launch.assert_called_once_with(
        "test", "control-center", ["/bin/env", "LABEL=wrapped", agent], 1
    )
    assert installer.call_count == expected_install
