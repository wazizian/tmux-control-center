"""Exercise GPU parsing, private-format tolerance and conservative agent matching."""

import json
import sqlite3
import subprocess
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest

from tmux_control_center.agents import AgentCollector, Rollout, Thread, process_agents
from tmux_control_center.gpu import collect_gpus, parse_gpus
from tmux_control_center.models import Pane, Status
from tmux_control_center.tmux import Tmux


def event(kind: str, **payload: object) -> str:
    """Serialize an event type and payload to one terminated Codex JSONL record."""
    return json.dumps({"type": "event_msg", "payload": {"type": kind, **payload}}) + "\n"


def pane(**changes: object) -> Pane:
    """Return a representative Codex pane with optional field overrides."""
    return replace(
        Pane(
            "work",
            "@1",
            "1",
            "train",
            "%1",
            123,
            "node",
            "/project",
            "Training | project",
            True,
            False,
        ),
        **changes,
    )


def test_gpu_multiple_devices_and_unavailable_metrics() -> None:
    """Parse quoted names, GiB inputs, multiple devices and unavailable fields."""
    snapshots = parse_gpus(
        '0, "NVIDIA, Test", 75, 12288, 24576, GPU-0\n1, NVIDIA Second, [N/A], N/A, 81920, GPU-1\n'
    )
    assert snapshots[0].name == "NVIDIA, Test"
    assert snapshots[0].used_mib == 12288
    assert snapshots[0].utilization == 75
    assert snapshots[1].used_mib is None
    assert snapshots[1].utilization is None
    with pytest.raises(ValueError):
        parse_gpus("0, wrong columns")


@pytest.mark.parametrize(
    "failure", [FileNotFoundError(), subprocess.TimeoutExpired("nvidia-smi", 3)]
)
def test_gpu_failures_are_visible(monkeypatch: pytest.MonkeyPatch, failure: Exception) -> None:
    """Return an explicit error rather than zero metrics when NVIDIA queries fail."""
    monkeypatch.setattr(subprocess, "run", Mock(side_effect=failure))
    snapshots, error = collect_gpus()
    assert snapshots == []
    assert error


def test_rollout_incremental_lifecycle_and_partial_writes(tmp_path: Path) -> None:
    """Preserve state over partial appends and transition only on explicit lifecycle events."""
    path = tmp_path / "rollout.jsonl"
    path.write_text(event("task_started") + event("agent_message", message="Working now"))
    reader = Rollout()
    assert reader.read(path) == (Status.WORKING, "Working now")
    assert reader.read(path) == (Status.WORKING, "Working now")
    final = event("task_complete", last_agent_message="All done")
    with path.open("a") as stream:
        stream.write(final[:20])
    assert reader.read(path)[0] == Status.WORKING
    with path.open("a") as stream:
        stream.write(final[20:])
    assert reader.read(path) == (Status.IDLE, "All done")
    path.write_text(event("task_started"))
    assert reader.read(path) == (Status.WORKING, "")


def test_new_and_old_message_formats_exclude_reasoning(tmp_path: Path) -> None:
    """Decode public AgentMessage blocks while ignoring reasoning and malformed records."""
    path = tmp_path / "rollout.jsonl"
    path.write_text(
        "broken\n"
        + event(
            "item_completed",
            item={
                "type": "AgentMessage",
                "content": [{"type": "text", "text": "Public answer"}],
            },
        )
        + event("item_completed", item={"type": "Reasoning", "raw_content": "private"})
    )
    reader = Rollout()
    assert reader.read(path) == (Status.UNKNOWN, "Public answer")
    with path.open("a") as stream:
        stream.write(
            json.dumps(
                {
                    "type": "response_item",
                    "payload": {
                        "type": "message",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": "Legacy answer"}],
                    },
                }
            )
            + "\n"
        )
    assert reader.read(path)[1] == "Legacy answer"


def test_wait_and_resume_events() -> None:
    """Use explicit approval and subsequent task events to transition waiting state."""
    reader = Rollout()
    reader.apply(json.loads(event("request_user_input")))
    assert reader.status == Status.WAITING
    reader.apply(json.loads(event("task_started")))
    assert reader.status == Status.WORKING
    reader.apply(json.loads(event("turn_aborted")))
    assert reader.status == Status.IDLE


def test_title_matching_ambiguity_binding_and_dead_panes(tmp_path: Path) -> None:
    """Require a unique title/cwd match or explicit binding and override status for dead panes."""
    path = tmp_path / "rollout.jsonl"
    path.write_text(event("task_complete", last_agent_message="Done"))
    thread = Thread("thread-1", "Training", "/project", path)
    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = "screen text"
    collector = AgentCollector(adapter, tmp_path)
    assert collector.inspect(pane(), [thread], {}).status == Status.IDLE
    ambiguous = [thread, replace(thread, thread_id="thread-2")]
    assert collector.inspect(pane(), ambiguous, {}).status == Status.UNKNOWN
    assert collector.inspect(pane(thread_id="thread-1"), ambiguous, {}).message == "Done"
    assert collector.inspect(pane(dead=True), [thread], {}).status == Status.EXITED
    assert collector.inspect(pane(cwd="/different"), [thread], {}).source == "screen excerpt"


def test_database_prefers_display_name_and_supports_legacy_schema(tmp_path: Path) -> None:
    """Match newer Codex display names and still read older title-only databases."""
    path = tmp_path / "state_5.sqlite"
    with sqlite3.connect(path) as database:
        database.execute(
            "CREATE TABLE threads (id, title, cwd, rollout_path, archived, updated_at)"
        )
        database.execute(
            "INSERT INTO threads VALUES ('id', 'prompt', '/project', '/rollout', 0, 1)"
        )
    collector = AgentCollector(Mock(spec=Tmux), tmp_path)
    assert collector.threads()[0].title == "prompt"
    with sqlite3.connect(path) as database:
        database.execute("ALTER TABLE threads ADD COLUMN name")
        database.execute("UPDATE threads SET name = 'Training'")
    assert collector.threads()[0].title == "Training"


def test_process_tree_detects_agent_without_prompt_false_positives(tmp_path: Path) -> None:
    """Map a node-launched Codex to its shell ancestor, ignoring mentions in command arguments."""
    for pid, parent, args in (
        (123, 1, b"bash\0"),
        (124, 123, b"node\0/usr/bin/codex\0"),
        (125, 1, b"echo\0mention codex\0"),
    ):
        directory = tmp_path / str(pid)
        directory.mkdir()
        (directory / "cmdline").write_bytes(args)
        (directory / "stat").write_text(f"{pid} (process name) S {parent} 0")
    assert process_agents(tmp_path) == {123: "Codex", 124: "Codex"}


def test_grouping_retains_agents_and_excludes_monitors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Produce one row per tab and retain its additional agents for the detail view."""
    adapter = Mock(spec=Tmux)
    adapter.panes.return_value = [
        pane(command="codex"),
        pane(pane_id="%2", command="claude", active=False),
        pane(pane_id="%3", role="gpu", window_id="@2"),
        pane(pane_id="%4", role="main", window_id="@2", command="codex"),
        pane(pane_id="%5", role="dashboard", window_id="@2"),
    ]
    adapter.capture.return_value = "screen"
    monkeypatch.setattr("tmux_control_center.agents.process_agents", lambda: {})
    windows = AgentCollector(adapter, tmp_path).collect("work")
    assert len(windows) == 1
    assert len(windows[0].agents) == 2
    assert windows[0].primary.pane.pane_id == "%1"


def test_structured_agent_waiting_prompt_and_reasoning_filter(tmp_path: Path) -> None:
    """Recognize an active approval menu even when the last structured event says working."""
    path = tmp_path / "rollout.jsonl"
    path.write_text(event("task_started") + event("agent_message", message="Public"))
    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = "Would you like to run the following command?\n  1. Yes\n  2. No"
    snapshot = AgentCollector(adapter, tmp_path).inspect(
        pane(),
        [Thread("id", "Training", "/project", path)],
        {},
    )
    assert snapshot.status == Status.WAITING
    assert snapshot.message == "Public"
    reader = Rollout(message="Public")
    reader.apply(
        {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "channel": "analysis",
                "content": [{"type": "output_text", "text": "Private"}],
            },
        }
    )
    assert reader.message == "Public"


def test_large_rollout_preserves_turn_start_and_last_message(tmp_path: Path) -> None:
    """Read a long turn without losing lifecycle or assistant text older than the recent tail."""
    path = tmp_path / "large.jsonl"
    path.write_text(
        event("task_started")
        + event("agent_message", message="Still working")
        + event("unrecognized", padding="x" * 4_100_000)
    )
    reader = Rollout()
    assert reader.read(path) == (Status.WORKING, "Still working")
    assert reader.offset == path.stat().st_size


def test_gpu_subprocess_contract(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise the real subprocess path against a synthetic NVIDIA executable and query flags."""
    executable = tmp_path / "nvidia-smi"
    executable.write_text(
        "#!/bin/sh\n"
        'test "$1" = "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,uuid" || exit 2\n'
        'test "$2" = "--format=csv,noheader,nounits" || exit 3\n'
        "printf '0, NVIDIA A100, 88, 20480, 81920, GPU-test\\n'\n"
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    snapshots, error = collect_gpus()
    assert not error
    assert snapshots[0].utilization == 88
    assert snapshots[0].total_mib == 81920
