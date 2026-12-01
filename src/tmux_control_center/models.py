"""Typed snapshots passed between collectors and terminal views."""

from dataclasses import dataclass
from enum import StrEnum


class Status(StrEnum):
    """Known lifecycle states; unknown is deliberately distinct from idle."""

    WORKING = "working"
    IDLE = "idle"
    WAITING = "waiting"
    EXITED = "exited"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Pane:
    """One tmux pane, including explicit control-center metadata."""

    session: str
    window_id: str
    window_index: str
    window_name: str
    pane_id: str
    pid: int
    command: str
    cwd: str
    title: str
    active: bool
    dead: bool
    role: str = ""
    thread_id: str = ""


@dataclass(frozen=True)
class AgentSnapshot:
    """Agent identity, lifecycle and message for a specific pane."""

    pane: Pane
    agent: str
    title: str
    status: Status
    message: str
    source: str
    thread_id: str = ""


@dataclass(frozen=True)
class WindowSnapshot:
    """A primary pane and all other agent panes within one tab."""

    primary: AgentSnapshot
    agents: tuple[AgentSnapshot, ...]


@dataclass(frozen=True)
class GpuSnapshot:
    """One NVIDIA GPU; unavailable metrics are None rather than zero."""

    index: str
    name: str
    utilization: float | None
    used_mib: float | None
    total_mib: float | None
