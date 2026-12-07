"""Bounded EOF delivery, durable checkpoints and conservative recovery validation."""

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from tmux_control_center.models import Pane
from tmux_control_center.recovery import (
    banner_ids,
    cancel_schedule,
    restore,
    save,
    schedule,
    scheduled_time,
    shutdown,
    still_agent,
)
from tmux_control_center.tmux import Tmux, TmuxError


def record(tmp_path: Path) -> dict:
    """Build a restorable Claude pane with a verified UUID."""
    pane = Pane(
        "work", "@1", "1", "one", "%1", 123, "claude", str(tmp_path), "Claude Code", True, False
    )
    return {
        "pane": asdict(pane),
        "agent": "Claude",
        "session_id": "12345678-1234-1234-1234-123456789abc",
        "state": "pending",
        "before": "Claude Code",
        "after": "",
        "attempts": 0,
        "layout": "",
    }


def document(tmp_path: Path) -> dict:
    """Provide scheduling settings and a single target record."""
    return {
        "version": 1,
        "session": None,
        "records": [record(tmp_path)],
        "prefix": [],
        "timeout": 2,
        "interval": 1,
        "state": "scheduled",
    }


def test_time_requires_future_explicit_offset() -> None:
    """Reject past and timezone-ambiguous deadlines, including DST-ambiguous local times."""
    for value in ("2020-01-01T10:00+01:00", "2099-01-01T10:00", "02:00", "bad"):
        with pytest.raises(ValueError):
            scheduled_time(value)
    assert scheduled_time("2099-01-01T02:00+01:00").utcoffset() == timedelta(hours=1)


def test_banner_ids_require_agent_resume_uuid() -> None:
    """Ignore UUIDs in prose, other agents, and unsupported resume names."""
    identifier = "12345678-1234-1234-1234-123456789abc"
    assert banner_ids(f"Resume with:\nclaude --resume {identifier}", "Claude") == {identifier}
    assert not banner_ids(f"codex resume {identifier}\nclaude --resume latest", "Claude")
    assert not banner_ids(f"Task ID: {identifier}", "Codex")


def test_checkpoint_is_private_readable_and_contains_resume_command(tmp_path: Path) -> None:
    """Persist metadata and quoted recovery commands without leaving temporary files."""
    path = tmp_path / "save.txt"
    save(path, document(tmp_path))
    assert path.stat().st_mode & 0o777 == 0o600
    stored = json.loads(path.read_text())
    assert "claude --resume" in stored["records"][0]["resume_command"]
    assert len(list(tmp_path.iterdir())) == 1


def test_shutdown_rechecks_after_each_eof_and_saves_before_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two EOFs may be needed; checkpoint precedes both and no EOF reaches the returned shell."""
    payload = document(tmp_path)
    path = tmp_path / "save.txt"
    adapter = Mock(spec=Tmux)
    adapter.run.return_value = ""
    adapter.capture.return_value = "Claude Code"
    pane = Pane(**payload["records"][0]["pane"])
    adapter.panes.side_effect = [[pane], [pane], [replace(pane, command="bash")]]
    monkeypatch.setattr("tmux_control_center.recovery.inventory", lambda *_: payload["records"])
    monkeypatch.setattr("tmux_control_center.recovery.time.sleep", lambda _: None)

    def run(*args: str) -> str:
        if args[0] == "if-shell":
            saved = json.loads(path.read_text())
            assert saved["state"] == "stopping"
            assert saved["records"][0]["session_id"]
        return ""

    adapter.run.side_effect = run
    shutdown(adapter, path, payload)
    assert payload["state"] == "complete"
    assert payload["records"][0]["attempts"] == 2
    assert len([call for call in adapter.run.call_args_list if call.args[0] == "if-shell"]) == 2


@pytest.mark.parametrize("mode", ["timeout", "missing", "new_id", "conflict", "cancelled", "gone"])
def test_shutdown_edge_outcomes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """Record incomplete outcomes explicitly and never substitute a stale resume banner."""
    payload = document(tmp_path)
    target = payload["records"][0]
    adapter = Mock(spec=Tmux)
    adapter.run.return_value = ""
    pane = Pane(**target["pane"])
    adapter.panes.return_value = [replace(pane, command="bash")]
    adapter.capture.return_value = ""
    other = "aaaaaaaa-1234-1234-1234-123456789abc"
    if mode == "timeout":
        adapter.panes.return_value = [pane]
        monkeypatch.setattr("tmux_control_center.recovery.time.monotonic", Mock(side_effect=[0, 3]))
    elif mode == "missing":
        target["session_id"] = ""
        target["before"] = f"claude --resume {other}"
        adapter.capture.return_value = target["before"]
    elif mode in {"new_id", "conflict"}:
        if mode == "new_id":
            target["session_id"] = ""
        adapter.capture.return_value = f"claude --resume {other}"
    elif mode == "cancelled":
        adapter.run.side_effect = lambda *args: "1" if args[-1] == "@tcc_cancel" else ""
    elif mode == "gone":
        adapter.panes.return_value = []
    monkeypatch.setattr("tmux_control_center.recovery.inventory", lambda *_: payload["records"])
    shutdown(adapter, tmp_path / "save.txt", payload)
    expected = {
        "timeout": "timeout",
        "missing": "stopped_missing_id",
        "new_id": "stopped",
        "conflict": "stopped_missing_id",
        "cancelled": "cancelled",
        "gone": "unavailable",
    }
    assert target["state"] == expected[mode]
    assert target["attempts"] == 0
    assert payload["state"] == ("complete" if mode == "new_id" else "partial")


def test_replacement_and_uncertain_foreground_are_not_sent_eof(tmp_path: Path) -> None:
    """A reused pane or foreground tool must not be mistaken for the original agent."""
    original = record(tmp_path)["pane"]
    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = ""
    for pane in (replace(Pane(**original), pid=456), replace(Pane(**original), command="vim")):
        adapter.panes.return_value = [pane]
        with pytest.raises(TmuxError):
            still_agent(adapter, original, "Claude")


def test_restore_preview_quotes_cwd_deduplicates_and_requires_execute(tmp_path: Path) -> None:
    """Preview is side-effect-free and shared IDs restore only once."""
    folder = tmp_path / "spaces ' ; dollar$"
    folder.mkdir()
    payload = document(folder)
    payload["records"] *= 2
    path = tmp_path / "save.txt"
    save(path, payload)
    adapter = Mock(spec=Tmux)
    commands = restore(adapter, path, "recovered", False)
    assert len(commands) == 1
    assert "claude --resume" in commands[0]
    adapter.run.assert_not_called()
    adapter.run.return_value = "@2"
    restore(adapter, path, "recovered", True)
    assert adapter.run.call_args_list[0].args[0] == "new-session"


def test_restore_rejects_bad_uuid_before_starting_any_agent(tmp_path: Path) -> None:
    """Validate the entire restore plan before making tmux changes."""
    payload = document(tmp_path)
    payload["records"].append(record(tmp_path))
    payload["records"][-1]["session_id"] = "bad; command"
    path = tmp_path / "save.txt"
    save(path, payload)
    adapter = Mock(spec=Tmux)
    with pytest.raises(ValueError):
        restore(adapter, path, "recovered", True)
    adapter.run.assert_not_called()


def test_schedule_refuses_overwrite_duplicate_and_invalid_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scheduling cannot replace a recovery file or silently create concurrent workers."""
    adapter = Mock(spec=Tmux)
    adapter.run.return_value = "work"
    monkeypatch.setattr("tmux_control_center.recovery.inventory", lambda *_: [])
    monkeypatch.setattr("tmux_control_center.recovery.load_prefix", lambda: "")
    at = datetime.now(UTC) + timedelta(hours=1)
    path = tmp_path / "save.txt"
    path.write_text("precious")
    with pytest.raises(FileExistsError):
        schedule(adapter, at, path, None, 2, 1)
    assert path.read_text() == "precious"
    for timeout in (float("nan"), float("inf"), -1):
        with pytest.raises(ValueError):
            schedule(adapter, at, path, None, timeout, 1)
    adapter.run.return_value = "work\ntcc-save"
    with pytest.raises(ValueError, match="already exists"):
        schedule(adapter, at, path, None, 2, 1)


def test_cancel_checks_worker_file(tmp_path: Path) -> None:
    """Cancellation cannot affect a worker belonging to a different recovery file."""
    adapter = Mock(spec=Tmux)
    adapter.run.return_value = "/different.txt"
    with pytest.raises(ValueError):
        cancel_schedule(adapter, tmp_path / "save.txt")
    assert adapter.run.call_count == 1


def test_failed_checkpoint_prevents_any_shutdown_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Disk-full or permission errors before checkpointing must not stop an agent."""
    payload = document(tmp_path)
    adapter = Mock(spec=Tmux)
    monkeypatch.setattr("tmux_control_center.recovery.inventory", lambda *_: payload["records"])
    monkeypatch.setattr("tmux_control_center.recovery.save", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        shutdown(adapter, tmp_path / "save.txt", payload)
    adapter.run.assert_not_called()


@pytest.mark.parametrize(
    "value", [[], {}, {"version": 1, "records": [None]}, {"version": 1, "records": [{"pane": {}}]}]
)
def test_malformed_restore_has_readable_error(tmp_path: Path, value: object) -> None:
    """Reject corrupt recovery records before executing tmux commands."""
    path = tmp_path / "broken.txt"
    path.write_text(json.dumps(value))
    adapter = Mock(spec=Tmux)
    with pytest.raises(ValueError):
        restore(adapter, path, "recovered", True)
    adapter.run.assert_not_called()


def test_disappearing_pane_does_not_prevent_other_agents_stopping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Treat per-pane setup failure independently while completing other targets."""
    payload = document(tmp_path)
    second = record(tmp_path)
    second["pane"]["pane_id"] = "%2"
    payload["records"].append(second)
    adapter = Mock(spec=Tmux)

    def run(*args: str) -> str:
        if args[:4] == ("show-options", "-pqv", "-t", "%1"):
            raise TmuxError("pane disappeared")
        return ""

    adapter.run.side_effect = run
    adapter.capture.return_value = ""
    adapter.panes.return_value = [replace(Pane(**second["pane"]), command="bash")]
    monkeypatch.setattr("tmux_control_center.recovery.inventory", lambda *_: payload["records"])
    shutdown(adapter, tmp_path / "save.txt", payload)
    assert payload["records"][0]["state"] == "unavailable"
    assert second["state"] == "stopped"
    assert payload["state"] == "partial"
