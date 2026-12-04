"""User-wide TOML settings for main agent launches."""

import os
import tomllib
from pathlib import Path


def config_path() -> Path:
    """Return the user config path, honoring an absolute XDG_CONFIG_HOME when set."""
    configured = os.environ.get("XDG_CONFIG_HOME", "")
    root = (
        Path(configured)
        if configured and Path(configured).is_absolute()
        else Path.home() / ".config"
    )
    return root / "tcc" / "config.toml"


def load_prefix(path: Path | None = None) -> str:
    """Read the global agent prefix; a missing default config means no prefix."""
    selected = path.expanduser() if path is not None else config_path()
    try:
        with selected.open("rb") as stream:
            settings = tomllib.load(stream)
    except FileNotFoundError:
        if path is None:
            return ""
        raise ValueError(f"Config file does not exist: {selected}") from None
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"Invalid TOML in {selected}: {error}") from error
    if set(settings) - {"launch"}:
        raise ValueError(f"Unknown config section in {selected}; expected [launch].")
    launch = settings.get("launch", {})
    if not isinstance(launch, dict) or set(launch) - {"agent_prefix"}:
        raise ValueError(f"Invalid [launch] settings in {selected}; expected agent_prefix.")
    prefix = launch.get("agent_prefix", "")
    if not isinstance(prefix, str):
        raise ValueError(f"launch.agent_prefix must be a string in {selected}.")
    return prefix


def init_config(path: Path | None = None) -> Path:
    """Create a commented user config only when absent; return its path without overwriting."""
    selected = path.expanduser() if path is not None else config_path()
    selected.parent.mkdir(parents=True, exist_ok=True)
    try:
        with selected.open("x") as stream:
            stream.write(
                "# Applied to every main agent launched by tcc (Codex, Claude, or custom).\n"
                '# Example: agent_prefix = "nice -n 10"\n'
                "# Example: agent_prefix = 'env MY_SETTING=\"some value\"'\n"
                "# CLI --agent-prefix overrides this; --agent-prefix '' disables it once.\n"
                "[launch]\n"
                'agent_prefix = ""\n'
            )
    except FileExistsError:
        pass
    return selected
