"""Integration tests use only a uniquely named disposable tmux server."""

import json
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

from tmux_control_center.tmux import Tmux, TmuxError


@pytest.fixture
def tmux() -> Iterator[Tmux]:
    """Create an isolated tmux server and guarantee teardown after each test."""
    if not shutil.which("tmux"):
        pytest.skip("tmux is not installed")
    adapter = Tmux(f"tcc-test-{uuid.uuid4().hex}")
    adapter.run(
        "-f", "/dev/null", "new-session", "-d", "-s", "test", "-x", "180", "-y", "50", "cat"
    )
    try:
        yield adapter
    finally:
        adapter.run("kill-server")


def test_layout_launch_reuse_and_live_monitors(tmux: Tmux) -> None:
    """Verify geometry, live monitor processes, extra agents and idempotent launch."""
    window_id = tmux.launch("test", "control-center", ["cat"], agents=2)
    panes = [pane for pane in tmux.panes("test") if pane.window_id == window_id]
    assert len(panes) == 4
    assert sorted(pane.role for pane in panes) == ["dashboard", "gpu", "main", "main"]
    gpu = next(pane for pane in panes if pane.role == "gpu")
    dashboard = next(pane for pane in panes if pane.role == "dashboard")
    gpu_geometry = tmux.run(
        "display-message", "-p", "-t", gpu.pane_id, "#{pane_left},#{pane_top},#{pane_width}"
    )
    top_geometry = tmux.run(
        "display-message",
        "-p",
        "-t",
        dashboard.pane_id,
        "#{pane_left},#{pane_top},#{pane_width},#{window_width}",
    )
    gpu_left, gpu_top, gpu_width = map(int, gpu_geometry.split(","))
    assert gpu_left == 0 and gpu_top > 0 and gpu_width < 180
    left, top, width, window_width = map(int, top_geometry.split(","))
    assert left == 0 and top == 0 and width == window_width
    for main in (pane for pane in panes if pane.role == "main"):
        main_left, main_top = map(
            int,
            tmux.run("display-message", "-p", "-t", main.pane_id, "#{pane_left},#{pane_top}").split(
                ","
            ),
        )
        assert main_left > gpu_left and main_top >= gpu_top
    assert tmux.launch("test", "control-center", ["cat"]) == window_id
    assert len(tmux.panes("test")) == 5
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        gpu_screen = tmux.capture(gpu.pane_id)
        table_screen = tmux.capture(dashboard.pane_id)
        if "NVIDIA" in gpu_screen and "Session title" in table_screen:
            break
        time.sleep(0.1)
    assert "NVIDIA" in gpu_screen
    assert "Session title" in table_screen
    assert not any(pane.dead for pane in tmux.panes("test"))
    # Closing a monitor must leave all main panes alive.
    tmux.run("kill-pane", "-t", gpu.pane_id)
    assert len([pane for pane in tmux.panes("test") if pane.role == "main"]) == 2


def test_literal_send_capture_focus_and_invalid_target(tmux: Tmux) -> None:
    """Paste metacharacters literally into cat and focus by stable ID; reject broad targets."""
    target = tmux.panes("test")[0].pane_id
    message = "literal $(echo BAD) `echo BAD` ; Enter — unicode"
    tmux.send(target, message, submit=True)
    deadline = time.monotonic() + 2
    while message not in tmux.capture(target) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert message in tmux.capture(target)
    tmux.focus(target)
    assert tmux.run("display-message", "-p", "-t", target, "#{pane_active}") == "1"
    with pytest.raises(TmuxError, match="stable pane ID"):
        tmux.send("test:", "text")
    with pytest.raises(TmuxError, match="no longer exists"):
        tmux.focus("%999999")


def test_refuses_to_reuse_unrelated_window(tmux: Tmux) -> None:
    """Do not change a user's existing non-dashboard window with the requested name."""
    original = tmux.panes("test")[0]
    tmux.run("rename-window", "-t", original.window_id, "control-center")
    with pytest.raises(TmuxError, match="not a control center"):
        tmux.launch("test", "control-center", ["cat"])
    assert len(tmux.panes("test")) == 1


def test_dead_pane_and_capture_line_limit(tmux: Tmux) -> None:
    """Retain exited panes with an absent PID and bound capture output to the requested lines."""
    target = tmux.panes("test")[0].pane_id
    assert len(tmux.capture(target, 3).splitlines()) <= 3
    tmux.run("set-option", "-w", "-t", target, "remain-on-exit", "on")
    tmux.run("respawn-pane", "-k", "-t", target, "true")
    deadline = time.monotonic() + 2
    while not tmux.panes("test")[0].dead and time.monotonic() < deadline:
        time.sleep(0.05)
    assert tmux.panes("test")[0].dead


def test_cli_json_snapshot_and_text_delivery(tmux: Tmux) -> None:
    """Exercise the installed module's public list/send/capture CLI on the isolated server."""
    command = [sys.executable, "-m", "tmux_control_center", "--socket", str(tmux.socket)]
    listing = subprocess.run(
        [*command, "list", "--session", "test"],
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    )
    windows = json.loads(listing.stdout)
    assert len(windows) == 1
    target = windows[0]["primary"]["pane"]["pane_id"]
    subprocess.run(
        [*command, "send", target, "CLI literal delivery", "--enter"], check=True, timeout=5
    )
    captured = subprocess.run(
        [*command, "capture", target], capture_output=True, text=True, check=True, timeout=5
    )
    assert "CLI literal delivery" in captured.stdout
    rejected = subprocess.run([*command, "send", target], capture_output=True, text=True, timeout=5)
    assert rejected.returncode == 2
    assert "either text or --file" in rejected.stderr


async def test_expanded_dashboard_sends_to_real_pane_without_switching(tmux: Tmux) -> None:
    """Deliver composer text through real tmux while another window remains selected."""
    from textual.widgets import Input

    from tmux_control_center.ui import DashboardApp

    target = tmux.panes("test")[0].pane_id
    other = tmux.run("new-window", "-t", "test:", "-P", "-F", "#{pane_id}", "cat")
    tmux.focus(other)
    selected = tmux.run("display-message", "-p", "-t", "test:", "#{window_id}")
    app = DashboardApp(tmux, "test")
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        await pilot.press("tab")
        assert app.expanded_pane == target
        app.query_one("#message", Input).value = "Message from the expanded dashboard"
        await pilot.press("enter")
        await pilot.pause()
        assert "Message from the expanded dashboard" in tmux.capture(target)
        assert tmux.run("display-message", "-p", "-t", "test:", "#{window_id}") == selected


@pytest.mark.parametrize("prefix_mode", ["cli", "global"])
def test_cli_launch_executes_prefix_and_preserves_agent_arguments(
    tmux: Tmux, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, prefix_mode: str
) -> None:
    """Launch through a real wrapper in isolated tmux; verify environment and unexpanded arguments."""
    record = tmp_path / "observed.json"
    wrapper = tmp_path / "prefix wrapper.py"
    wrapper.write_text(
        "import os, sys\n"
        "os.environ['TCC_WRAPPER_CHECK'] = sys.argv[1]\n"
        "os.execvp(sys.argv[2], sys.argv[2:])\n"
    )
    agent = tmp_path / "agent.py"
    agent.write_text(
        "import json, os, pathlib, sys, time\n"
        "pathlib.Path(sys.argv[1]).write_text(json.dumps([os.environ['TCC_WRAPPER_CHECK'], sys.argv[2:]]))\n"
        "time.sleep(30)\n"
    )
    literal = "literal $(echo no) ; spaces"
    prefix = shlex.join([sys.executable, str(wrapper), "prefix value"])
    prefix_options = ["--agent-prefix", prefix]
    if prefix_mode == "global":
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
        config = tmp_path / "tcc" / "config.toml"
        config.parent.mkdir()
        config.write_text("[launch]\nagent_prefix = " + json.dumps(prefix) + "\n")
        prefix_options = []
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "tmux_control_center",
            "--socket",
            str(tmux.socket),
            "launch",
            "--session",
            "test",
            "--no-onboard",
            *prefix_options,
            "--agent-command",
            shlex.join([sys.executable, str(agent), str(record), literal]),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    assert completed.stdout.strip().startswith("@")
    deadline = time.monotonic() + 3
    while not record.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert json.loads(record.read_text()) == ["prefix value", [literal]]
