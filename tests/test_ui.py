"""Headless keyboard and rendering tests for both monitor panes."""

from dataclasses import replace
from html import unescape
from threading import Event
from unittest.mock import Mock

import pytest
from textual.widgets import Button, DataTable, Input, Static

from tmux_control_center.agents import AgentCollector
from tmux_control_center.models import AgentSnapshot, GpuSnapshot, Pane, Status, WindowSnapshot
from tmux_control_center.tmux import Tmux, TmuxError
from tmux_control_center.ui import AgentUpdate, DashboardApp, DetailScreen, GpuApp, GpuUpdate


def window(window_id: str, pane_id: str, title: str) -> WindowSnapshot:
    """Construct a deterministic window row with a literal markup-like title."""
    pane = Pane("test", window_id, "1", "test", pane_id, 1, "codex", "/tmp", title, True, False)
    agent = AgentSnapshot(pane, "Codex", title, Status.IDLE, "[red]literal message", "Codex events")
    return WindowSnapshot(agent, (agent,))


async def test_table_keyboard_selection_refresh_and_details() -> None:
    """Keep row selection on refresh, open full details and focus the correct stable pane."""
    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = "Visible agent progress"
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


async def test_tab_expands_full_answer_and_sends_without_switching() -> None:
    """Show an untruncated answer inline, type shortcuts literally and submit to the pinned pane."""
    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = "Visible agent progress"
    collector = Mock(spec=AgentCollector)
    original = window("@1", "%1", "First")
    agent = replace(original.primary, message="Start\n" + "Full answer line\n" * 80 + "The end")
    collector.collect.return_value = [WindowSnapshot(agent, (agent,))]
    app = DashboardApp(adapter, "test", collector)
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        await pilot.press("tab")
        composer = app.query_one("#message", Input)
        assert app.focused is composer
        await pilot.press("tab")
        assert app.focused is app.query_one("#send", Button)
        await pilot.press("shift+tab")
        assert app.focused is composer
        assert app.query_one("#expanded-session").display
        assert "The end" in str(app.query_one("#answer", Static).content)
        await pilot.press("q", "space", "r", "space", "d")
        assert composer.value == "q r d"
        await pilot.press("enter")
        await pilot.pause()
        adapter.send.assert_called_once_with("%1", "q r d", submit=True)
        adapter.focus.assert_not_called()
        assert composer.value == ""
        assert "Sent to %1" in str(app.query_one("#send-status", Static).content)
        await pilot.press("escape")
        assert not app.query_one("#expanded-session").display
        assert app.focused is app.query_one("#agents", DataTable)


async def test_expansion_keeps_draft_and_target_across_refresh_and_selection() -> None:
    """Refresh replies without erasing drafts or retargeting to a newly active agent."""
    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = "Visible agent progress"
    collector = Mock(spec=AgentCollector)
    first = window("@1", "%1", "First")
    second = window("@2", "%2", "Second")
    collector.collect.return_value = [first, second]
    app = DashboardApp(adapter, "test", collector)
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        await pilot.press("tab")
        composer = app.query_one("#message", Input)
        composer.value = "Draft for first"
        updated = replace(first.primary, message="New complete reply")
        other = replace(first.primary, pane=replace(first.primary.pane, pane_id="%3"))
        refreshed = [WindowSnapshot(other, (updated, other)), second]
        collector.collect.return_value = refreshed
        app.post_message(AgentUpdate(refreshed))
        await pilot.pause()
        assert composer.value == "Draft for first"
        assert app.expanded_pane == "%1"
        assert "New complete reply" in str(app.query_one("#answer", Static).content)
        await pilot.press("escape", "down", "tab")
        composer.value = "Draft for second"
        await pilot.press("escape", "up", "tab")
        # Explicitly reopening uses the now-primary %3, rather than leaking %1's draft.
        assert app.expanded_pane == "%3"
        assert composer.value == ""
        assert app.drafts["%1"] == "Draft for first"
        assert app.drafts["%2"] == "Draft for second"
        await pilot.press("escape", "down", "tab")
        assert composer.value == "Draft for second"
        await pilot.click("#send")
        await pilot.pause()
        adapter.send.assert_called_once_with("%2", "Draft for second", submit=True)


async def test_failed_or_missing_target_keeps_draft() -> None:
    """Keep failed submissions and prevent sending when the selected session disappears."""
    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = "Visible agent progress"
    adapter.send.side_effect = TmuxError("Pane disappeared")
    collector = Mock(spec=AgentCollector)
    collector.collect.return_value = [window("@1", "%1", "First")]
    app = DashboardApp(adapter, "test", collector)
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        await pilot.press("tab")
        composer = app.query_one("#message", Input)
        composer.value = "Keep this draft"
        await pilot.press("enter")
        await pilot.pause()
        assert composer.value == "Keep this draft"
        assert "Send failed" in str(app.query_one("#send-status", Static).content)
        collector.collect.return_value = []
        app.post_message(AgentUpdate([]))
        await pilot.pause()
        assert app.query_one("#send", Button).disabled
        await pilot.press("enter")
        assert adapter.send.call_count == 1
        assert composer.value == "Keep this draft"


async def test_inflight_send_deduplicates_and_preserves_new_edits() -> None:
    """Capture the original target/text and avoid clearing edits made while delivery is pending."""
    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = "Visible agent progress"
    finished = Event()
    adapter.send.side_effect = lambda *args, **kwargs: finished.wait(3)
    collector = Mock(spec=AgentCollector)
    collector.collect.return_value = [window("@1", "%1", "First")]
    app = DashboardApp(adapter, "test", collector)
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        await pilot.press("tab")
        composer = app.query_one("#message", Input)
        composer.value = "First message"
        await pilot.press("enter", "enter")
        assert app.sending
        composer.value = "Next draft"
        finished.set()
        await pilot.pause()
        adapter.send.assert_called_once_with("%1", "First message", submit=True)
        assert composer.value == "Next draft"


async def test_stale_snapshot_disables_send_even_after_resize() -> None:
    """Do not turn a cached redraw into live data or enable sending to a stale target."""
    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = "Visible agent progress"
    collector = Mock(spec=AgentCollector)
    collector.collect.return_value = [window("@1", "%1", "First")]
    app = DashboardApp(adapter, "test", collector)
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        await pilot.press("tab")
        app.query_one("#message", Input).value = "Draft"
        collector.collect.side_effect = TmuxError("offline")
        app.post_message(AgentUpdate([], "offline"))
        await pilot.pause()
        await pilot.resize_terminal(80, 14)
        await pilot.press("enter")
        assert app.query_one("#send", Button).disabled
        assert app.query_one("#message", Input).value == "Draft"
        adapter.send.assert_not_called()


async def test_details_live_activity_answers_and_stop_on_close() -> None:
    """Refresh terminal steps and latest answers while open, then stop capturing on dismissal."""
    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = "Working…\n\nRunning pytest  \n  › Ask Codex to do anything   \n"
    collector = Mock(spec=AgentCollector)
    initial = window("@1", "%1", "First")
    collector.collect.return_value = [initial]
    app = DashboardApp(adapter, "test", collector)
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()
        detail = app.screen
        assert isinstance(detail, DetailScreen)
        assert "Running pytest" in str(detail.query_one("#activity", Static).content)
        assert "Ask Codex to do anything" not in str(detail.query_one("#activity", Static).content)
        adapter.capture.assert_called_with("%1", 120)
        updated = replace(initial.primary, message="New final answer")
        collector.collect.return_value = [WindowSnapshot(updated, (updated,))]
        app.post_message(AgentUpdate(collector.collect.return_value))
        adapter.capture.return_value = "All tests passed\nPreparing next step"
        await pilot.pause(1.2)
        assert "Preparing next step" in str(detail.query_one("#activity", Static).content)
        assert "Preparing next step" in unescape(app.export_screenshot()).replace("\xa0", " ")
        assert "New final answer" in str(detail.query_one("#latest-answer", Static).content)
        await pilot.press("f")
        assert not detail.following
        adapter.focus.assert_not_called()
        await pilot.press("escape")
        await pilot.pause()
        captures = adapter.capture.call_count
        await pilot.pause(1.2)
        assert adapter.capture.call_count == captures


async def test_details_agent_selection_rejects_old_capture_and_handles_errors() -> None:
    """Switch live targets without navigation; late captures cannot overwrite the new pane."""
    from tmux_control_center.ui import ActivityUpdate

    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = "Visible progress"
    collector = Mock(spec=AgentCollector)
    first = window("@1", "%1", "First").primary
    second = replace(first, pane=replace(first.pane, pane_id="%2"), message="Second answer")
    collector.collect.return_value = [WindowSnapshot(first, (first, second))]
    app = DashboardApp(adapter, "test", collector)
    async with app.run_test(size=(120, 30)) as pilot:
        await pilot.pause()
        await pilot.press("d", "down")
        await pilot.pause()
        detail = app.screen
        assert isinstance(detail, DetailScreen)
        assert detail.selected_pane == "%2"
        assert "Second answer" in str(detail.query_one("#latest-answer", Static).content)
        detail.post_message(ActivityUpdate("%1", "WRONG PANE"))
        await pilot.pause()
        assert "WRONG PANE" not in str(detail.query_one("#activity", Static).content)
        adapter.capture.side_effect = TmuxError("Pane closed")
        detail.refresh_activity()
        await pilot.pause()
        assert "Pane closed" in str(detail.query_one("#detail-status", Static).content)
        adapter.focus.assert_not_called()


async def test_claude_details_shows_answer_above_empty_composer() -> None:
    """Render Claude terminal content in Details and expanded rows without footer noise."""
    adapter = Mock(spec=Tmux)
    adapter.capture.return_value = (
        "● Claude response\n  useful detail\n"
        + "\n" * 25
        + "────\n❯ \xa0\n────\n⏵⏵ auto mode on (shift+tab to cycle)"
    )
    original = window("@1", "%1", "Claude Code")
    agent = replace(
        original.primary,
        agent="Claude",
        message="● Claude response\n  useful detail",
        source="screen excerpt",
    )
    collector = Mock(spec=AgentCollector)
    collector.collect.return_value = [WindowSnapshot(agent, (agent,))]
    app = DashboardApp(adapter, "test", collector)
    async with app.run_test(size=(100, 24)) as pilot:
        await pilot.pause()
        await pilot.press("d")
        await pilot.pause()
        assert isinstance(app.screen, DetailScreen)
        activity = str(app.screen.query_one("#activity", Static).content)
        assert "Claude response\n  useful detail" in activity
        assert "auto mode" not in activity
        answer = str(app.screen.query_one("#latest-answer", Static).content)
        assert "Terminal excerpt" in answer
        assert "Claude response" in answer
        await pilot.press("escape", "tab")
        await pilot.pause()
        assert "Claude response" in str(app.query_one("#answer", Static).content)
