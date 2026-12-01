"""Headless keyboard and rendering tests for both monitor panes."""

from html import unescape
from unittest.mock import Mock

import pytest
from textual.widgets import DataTable, Static

from tmux_control_center.agents import AgentCollector
from tmux_control_center.models import AgentSnapshot, GpuSnapshot, Pane, Status, WindowSnapshot
from tmux_control_center.tmux import Tmux
from tmux_control_center.ui import AgentUpdate, DashboardApp, DetailScreen, GpuApp, GpuUpdate


def window(window_id: str, pane_id: str, title: str) -> WindowSnapshot:
    """Construct a deterministic window row with a literal markup-like title."""
    pane = Pane("test", window_id, "1", "test", pane_id, 1, "codex", "/tmp", title, True, False)
    agent = AgentSnapshot(pane, "Codex", title, Status.IDLE, "[red]literal message", "Codex events")
    return WindowSnapshot(agent, (agent,))


async def test_table_keyboard_selection_refresh_and_details() -> None:
    """Keep row selection on refresh, open full details and focus the correct stable pane."""
    adapter = Mock(spec=Tmux)
    collector = Mock(spec=AgentCollector)
    windows = [window("@1", "%1", "First"), window("@2", "%2", "[red]Second")]
    collector.collect.return_value = windows
    app = DashboardApp(adapter, "test", collector)
    async with app.run_test(size=(150, 22)) as pilot:
        await pilot.pause()
        table = app.query_one("#agents", DataTable)
        assert table.row_count == 2
        await pilot.press("down")
        app.post_message(AgentUpdate(windows))
        await pilot.pause()
        assert table.cursor_row == 1
        await pilot.press("enter")
        adapter.focus.assert_called_with("%2")
        await pilot.press("d")
        assert isinstance(app.screen, DetailScreen)
        await pilot.press("enter")
        adapter.focus.assert_called_with("%2")
        await pilot.press("escape")
        assert not isinstance(app.screen, DetailScreen)
        app.post_message(AgentUpdate([], "server unavailable"))
        await pilot.pause()
        assert table.row_count == 2
        assert "Stale data" in str(app.query_one("#status", Static).content)


async def test_gpu_panel_handles_metrics_and_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """Render successful metrics and a visible error without crashing at small pane sizes."""
    monkeypatch.setattr("tmux_control_center.ui.collect_gpus", lambda: ([], "No NVIDIA GPUs"))
    app = GpuApp()
    async with app.run_test(size=(42, 18)) as pilot:
        await pilot.pause()
        app.post_message(GpuUpdate([GpuSnapshot("0", "NVIDIA A100", 75, 20480, 81920)], ""))
        await pilot.pause()
        screenshot = unescape(app.export_screenshot()).replace("\xa0", " ")
        assert "NVIDIA A100" in screenshot
        assert "20.0" in screenshot
        app.post_message(GpuUpdate([], "Driver failed"))
        await pilot.pause()
        assert "Driver failed" in unescape(app.export_screenshot()).replace("\xa0", " ")


async def test_narrow_table_and_resize_keep_message_visible() -> None:
    """Keep all columns within an 80-column pane and preserve selection after resizing."""
    collector = Mock(spec=AgentCollector)
    collector.collect.return_value = [window("@1", "%1", "First"), window("@2", "%2", "Second")]
    app = DashboardApp(Mock(spec=Tmux), "test", collector)
    async with app.run_test(size=(80, 12)) as pilot:
        await pilot.pause()
        table = app.query_one("#agents", DataTable)
        assert sum(column.width + 2 for column in table.columns.values()) <= 80
        await pilot.press("down")
        await pilot.resize_terminal(120, 20)
        await pilot.pause()
        assert table.cursor_row == 1
        assert sum(column.width + 2 for column in table.columns.values()) <= 120
