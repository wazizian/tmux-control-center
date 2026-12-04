"""Global prefix configuration, validation and command-line precedence."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from tmux_control_center.cli import main
from tmux_control_center.config import config_path, init_config, load_prefix
from tmux_control_center.tmux import Tmux


def test_default_path_missing_config_and_non_destructive_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Honor XDG settings, default to no prefix, and never overwrite edited configuration."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert config_path() == tmp_path / "tcc" / "config.toml"
    assert load_prefix() == ""
    path = init_config()
    assert load_prefix() == ""
    custom = '[launch]\nagent_prefix = "nice -n 10"\n'
    path.write_text(custom)
    assert init_config() == path
    assert path.read_text() == custom
    assert load_prefix() == "nice -n 10"
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative-path")
    assert config_path() == Path.home() / ".config" / "tcc" / "config.toml"


@pytest.mark.parametrize(
    "config_text",
    [
        "[launch]\nagent_prefix = 123",
        "[launch]\nagent_prefix = false",
        '[launch]\nagent_prefex = "nice"',
        '[wrong]\nagent_prefix = "nice"',
        'launch = "invalid"',
        "[launch\n",
    ],
)
def test_invalid_configuration_is_reported(tmp_path: Path, config_text: str) -> None:
    """Reject malformed settings rather than silently launching without the requested prefix."""
    path = tmp_path / "config.toml"
    path.write_text(config_text)
    with pytest.raises(ValueError, match="config.toml"):
        load_prefix(path)


def test_missing_explicit_config_is_error(tmp_path: Path) -> None:
    """A typo in an explicit path must not silently fall back to defaults."""
    with pytest.raises(ValueError, match="does not exist"):
        load_prefix(tmp_path / "missing.toml")


@pytest.mark.parametrize("agent", ["codex", "claude"])
@pytest.mark.parametrize(
    "override,expected_prefix",
    [
        (None, ["/bin/nice", "-n", "10"]),
        ("env LABEL=override", ["/bin/env", "LABEL=override"]),
        ("", []),
    ],
)
def test_global_prefix_and_cli_override_for_all_agents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
    override: str | None,
    expected_prefix: list[str],
) -> None:
    """Use the global prefix for either agent and let explicit empty input disable it."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = init_config()
    path.write_text('[launch]\nagent_prefix = "nice -n 10"\n')
    adapter = Mock(spec=Tmux)
    adapter.launch.return_value = "@1"
    monkeypatch.setattr("tmux_control_center.cli.Tmux", Mock(return_value=adapter))
    monkeypatch.setattr(
        "tmux_control_center.cli.shutil.which", lambda executable: f"/bin/{executable}"
    )
    arguments = ["tcc", "launch", "--session", "test", "--no-onboard", "--agent-command", agent]
    if override is not None:
        arguments.extend(["--agent-prefix", override])
    monkeypatch.setattr("sys.argv", arguments)
    main()
    expected = [*expected_prefix, agent] if expected_prefix else [f"/bin/{agent}"]
    adapter.launch.assert_called_once_with("test", "control-center", expected, 1)
