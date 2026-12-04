"""Textual monitor panes with Rich rendering and nonblocking collectors."""

from collections.abc import Iterable

from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Footer, Input, Label, Static, TabbedContent, TabPane

from tmux_control_center.agents import AgentCollector
from tmux_control_center.gpu import collect_gpus
from tmux_control_center.models import AgentSnapshot, GpuSnapshot, Status, WindowSnapshot
from tmux_control_center.terminal import clean_terminal
from tmux_control_center.tmux import Tmux, TmuxError


def gpu_render(snapshots: Iterable[GpuSnapshot], error: str) -> Panel:
    """Build a compact Rich GPU panel from snapshots and any current query error."""
    content = Table.grid(expand=True, padding=(0, 1))
    content.add_column()
    for gpu in snapshots:
        usage = "N/A" if gpu.utilization is None else f"{gpu.utilization:.0f}%"
        used = "N/A" if gpu.used_mib is None else f"{gpu.used_mib / 1024:.1f}"
        total = "N/A" if gpu.total_mib is None else f"{gpu.total_mib / 1024:.1f}"
        content.add_row(Text(f"GPU {gpu.index} · {gpu.name}", style="bold cyan"))
        content.add_row(Text(f"Usage {usage}   VRAM {used} / {total} GiB"))
        if gpu.utilization is not None:
            filled = round(min(100, gpu.utilization) / 5)
            content.add_row(Text("━" * filled + "─" * (20 - filled), style="green"))
        content.add_row("")
    if error:
        content.add_row(Text(error, style="yellow"))
    return Panel(content, title="Local NVIDIA GPUs", border_style="cyan")


class GpuUpdate(Message):
    """Carry immutable GPU collector output to the UI thread."""

    def __init__(self, snapshots: list[GpuSnapshot], error: str) -> None:
        """Store snapshots/error for a UI update; return no value."""
        super().__init__()
        self.snapshots = snapshots
        self.error = error


class GpuApp(App[None]):
    """A compact standalone monitor for the bottom-left tmux pane."""

    CSS = "Screen { background: #0b1220; } #gpus { padding: 0; }"
    BINDINGS = [Binding("q", "quit", "Close"), Binding("r", "refresh", "Refresh")]

    def compose(self) -> ComposeResult:
        """Yield the GPU panel and keyboard footer."""
        with VerticalScroll():
            yield Static("Reading NVIDIA GPUs…", id="gpus")
        yield Footer()

    def on_mount(self) -> None:
        """Start the first collection and a one-second refresh timer."""
        self.polling = False
        self.action_refresh()
        self.set_interval(1, self.action_refresh)

    def action_refresh(self) -> None:
        """Schedule a GPU poll only if the previous poll has completed."""
        if not self.polling:
            self.polling = True
            self.poll()

    @work(thread=True, exit_on_error=False)
    def poll(self) -> None:
        """Collect NVIDIA metrics in a worker and post them to the UI."""
        snapshots, error = collect_gpus()
        self.post_message(GpuUpdate(snapshots, error))

    def on_gpu_update(self, message: GpuUpdate) -> None:
        """Render a completed GPU poll and permit the next poll."""
        self.polling = False
        self.query_one("#gpus", Static).update(gpu_render(message.snapshots, message.error))


class AgentUpdate(Message):
    """Carry an agent snapshot or a collection failure into the UI thread."""

    def __init__(self, windows: list[WindowSnapshot], error: str = "") -> None:
        """Store window snapshots and optional error; return no value."""
        super().__init__()
        self.windows = windows
        self.error = error


class ActivityUpdate(Message):
    """Carry a public terminal snapshot from the capture worker to Details."""

    def __init__(self, pane_id: str, output: str, error: str = "") -> None:
        """Store the captured pane ID, visible output and optional failure."""
        super().__init__()
        self.pane_id = pane_id
        self.output = output
        self.error = error


class DetailScreen(ModalScreen[None]):
    """Live terminal activity and the latest full public answer for a selected agent."""

    BINDINGS = [
        ("escape", "dismiss", "Back"),
        ("q", "dismiss", "Back"),
        ("f", "toggle_follow", "Follow / pause"),
    ]
    CSS = """
    DetailScreen { align: center middle; }
    #details { width: 98%; height: 98%; background: #142033; border: round cyan; }
    #detail-help { height: 1; padding-left: 1; }
    #panes { height: auto; max-height: 5; }
    #detail-status { height: 1; padding-left: 1; color: $text-muted; }
    #detail-tabs { height: 1fr; }
    #detail-tabs ContentSwitcher { height: 1fr; }
    #detail-tabs TabPane { padding: 0; }
    #activity-scroll, #latest-scroll { height: 1fr; padding: 0 1; }
    #activity, #latest-answer { height: auto; }
    """

    def __init__(self, window: WindowSnapshot, tmux: Tmux) -> None:
        """Keep the selected window/server and pin activity to its initial primary pane."""
        super().__init__()
        self.window = window
        self.tmux = tmux
        self.selected_pane = window.primary.pane.pane_id
        self.following = True
        self.polling = False
        self.available = True

    def compose(self) -> ComposeResult:
        """Yield a pane picker and separate live activity/full-answer views."""
        with Vertical(id="details"):
            yield Label("↑/↓: agent · Enter: jump · f: follow/pause · Esc: back", id="detail-help")
            yield DataTable(id="panes", cursor_type="row")
            yield Static("Reading live terminal…", id="detail-status")
            with TabbedContent(id="detail-tabs"):
                with (
                    TabPane("Live activity", id="activity-tab"),
                    VerticalScroll(id="activity-scroll"),
                ):
                    yield Static("Reading live terminal…", id="activity", markup=False)
                with TabPane("Latest answer", id="answer-tab"), VerticalScroll(id="latest-scroll"):
                    yield Static(id="latest-answer", markup=False)

    def on_mount(self) -> None:
        """Populate the pane picker and start one-second captures while Details is open."""
        table = self.query_one("#panes", DataTable)
        table.add_columns("Pane", "Agent", "Status", "Title")
        self.update_window(self.window)
        table.focus()
        self.refresh_activity()
        self.set_interval(1, self.refresh_activity)

    def update_window(self, window: WindowSnapshot | None) -> None:
        """Refresh public answers and statuses, preserving the selected stable pane ID."""
        self.available = window is not None and any(
            agent.pane.pane_id == self.selected_pane for agent in window.agents
        )
        if window is None:
            self.query_one("#detail-status", Static).update("Session no longer available.")
            return
        self.window = window
        table = self.query_one("#panes", DataTable)
        table.clear()
        for index, agent in enumerate(window.agents):
            table.add_row(
                agent.pane.pane_id,
                agent.agent,
                str(agent.status),
                Text(agent.title),
                key=agent.pane.pane_id,
            )
            if agent.pane.pane_id == self.selected_pane:
                table.move_cursor(row=index)
                self.query_one("#latest-answer", Static).update(
                    Text(
                        (
                            "Terminal excerpt (visible output):\n\n"
                            if agent.source == "screen excerpt"
                            else ""
                        )
                        + (agent.message or "No assistant message available.")
                    )
                )
        if not self.available:
            self.query_one("#detail-status", Static).update(
                "Selected pane disappeared; select another agent."
            )

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        """Switch the viewed agent without switching tmux focus or displaying a stale capture."""
        pane_id = str(event.row_key.value)
        if pane_id == self.selected_pane:
            return
        # Ignore highlight messages from rebuilding the table around the pinned selection.
        table = self.query_one("#panes", DataTable)
        if (
            not table.row_count
            or str(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value) != pane_id
        ):
            return
        self.selected_pane = pane_id
        self.available = True
        self.query_one("#activity", Static).update("Reading live terminal…")
        agent = next((agent for agent in self.window.agents if agent.pane.pane_id == pane_id), None)
        if agent:
            self.query_one("#latest-answer", Static).update(
                Text(
                    (
                        "Terminal excerpt (visible output):\n\n"
                        if agent.source == "screen excerpt"
                        else ""
                    )
                    + (agent.message or "No assistant message available.")
                )
            )
        self.refresh_activity()

    def refresh_activity(self) -> None:
        """Schedule at most one capture; inactive/closed details do not poll."""
        if self.is_current and self.available and not self.polling:
            self.polling = True
            self.capture_activity(self.selected_pane)

    @work(thread=True, exit_on_error=False)
    def capture_activity(self, pane_id: str) -> None:
        """Capture recent visible terminal lines in a worker, without reading private reasoning."""
        try:
            output = self.tmux.capture(pane_id, 120)
            self.post_message(ActivityUpdate(pane_id, output))
        except (TmuxError, OSError) as error:
            self.post_message(ActivityUpdate(pane_id, "", str(error)))

    def on_activity_update(self, message: ActivityUpdate) -> None:
        """Render only the selected pane's capture, keeping errors visible and supporting follow mode."""
        self.polling = False
        if message.pane_id != self.selected_pane:
            self.refresh_activity()
            return
        if message.error:
            self.query_one("#detail-status", Static).update(
                Text(f"Activity unavailable: {message.error}", style="yellow")
            )
            return
        rendered = Text(clean_terminal(message.output) or "No terminal output yet.")
        activity = self.query_one("#activity", Static)
        changed = activity.content != rendered
        if changed:
            activity.update(rendered)
        mode = "following" if self.following else "scroll freely"
        self.query_one("#detail-status", Static).update(
            Text(f"{self.selected_pane} · live terminal · refresh 1s · {mode}")
        )
        if changed and self.following:
            self.call_after_refresh(
                self.query_one("#activity-scroll", VerticalScroll).scroll_end, animate=False
            )

    def action_toggle_follow(self) -> None:
        """Toggle automatic scrolling while continuing to collect fresh terminal output."""
        self.following = not self.following
        mode = "following" if self.following else "scroll freely"
        self.query_one("#detail-status", Static).update(
            f"{self.selected_pane} · live terminal · {mode}"
        )
        if self.following:
            self.query_one("#activity-scroll", VerticalScroll).scroll_end(animate=False)

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """Focus the selected tmux pane on explicit Enter, reporting panes that disappeared."""
        event.stop()
        try:
            self.tmux.focus(str(event.row_key.value))
        except TmuxError as error:
            self.notify(str(error), severity="error")


class SendFinished(Message):
    """Report delivery without conflating it with the remote agent finishing its task."""

    def __init__(self, pane_id: str, text: str, error: str = "") -> None:
        """Store the immutable send target, submitted text and optional failure."""
        super().__init__()
        self.pane_id = pane_id
        self.text = text
        self.error = error


class DashboardApp(App[None]):
    """One live agent summary row per tmux window."""

    CSS = """
    Screen { background: #0b1220; }
    #status { height: 1; color: $text-muted; padding-left: 1; }
    DataTable { height: 1fr; }
    #agents.expanded { height: 30%; min-height: 3; }
    #expanded-session { display: none; height: 1fr; min-height: 7; border-top: solid cyan; }
    #expanded-title { height: 1; padding-left: 1; color: cyan; }
    #answer-scroll { height: 1fr; padding: 0 1; }
    #answer { height: auto; }
    #composer { height: 3; }
    #message { width: 1fr; }
    #send { min-width: 8; width: 8; }
    #send-status { height: 1; padding-left: 1; }
    """
    BINDINGS = [
        Binding("q", "quit", "Close"),
        Binding("d", "details", "Details"),
        Binding("tab", "expand_or_focus", "Expand / next", priority=True),
        Binding("escape", "collapse_session", "Collapse", show=False),
        Binding("r", "refresh", "Refresh"),
    ]

    def __init__(
        self, tmux: Tmux, session: str | None = None, collector: AgentCollector | None = None
    ) -> None:
        """Accept a tmux server/session and optional collector for deterministic UI tests."""
        super().__init__()
        self.tmux = tmux
        self.session = session
        self.collector = collector or AgentCollector(tmux)
        self.windows: dict[str, WindowSnapshot] = {}
        self.expanded_window: str | None = None
        self.expanded_pane: str | None = None
        self.drafts: dict[str, str] = {}
        self.sending = False
        self.stale = False
        self.columns_ready = False
        self.polling = False

    def compose(self) -> ComposeResult:
        """Yield the agent table, collection status and keyboard footer."""
        yield DataTable(id="agents", cursor_type="row", zebra_stripes=True)
        with Vertical(id="expanded-session"):
            yield Static(id="expanded-title")
            with VerticalScroll(id="answer-scroll"):
                yield Static(id="answer", markup=False)
            with Horizontal(id="composer"):
                yield Input(placeholder="Message this session · Enter to send", id="message")
                yield Button("Send", id="send", variant="primary")
            yield Static("Enter: send · Esc: collapse", id="send-status")
        yield Static("Discovering tmux windows…", id="status")
        yield Footer()

    def on_mount(self) -> None:
        """Create stable columns and start polling every two seconds."""
        table = self.query_one("#agents", DataTable)
        if not table.columns:
            self.configure_columns()
        self.columns_ready = True
        table.focus()
        self.action_refresh()
        self.set_interval(2, self.action_refresh)

    def configure_columns(self) -> None:
        """Fit all five columns into the current terminal width, keeping message space."""
        table = self.query_one("#agents", DataTable)
        available = max(30, self.size.width - 10)
        widths = [max(7, int(available * fraction)) for fraction in (0.14, 0.10, 0.22, 0.10)]
        widths.append(max(10, available - sum(widths)))
        for name, width in zip(
            ("Tab", "Agent", "Session title", "Status", "Last message"), widths, strict=True
        ):
            table.add_column(name, key=name, width=width)

    def on_resize(self, event: events.Resize) -> None:
        """Rebuild column widths on terminal resize and retain the selected row."""
        if not self.columns_ready:
            return
        table = self.query_one("#agents", DataTable)
        cursor_row = table.cursor_row
        table.clear(columns=True)
        self.configure_columns()
        # A resize re-renders the latest snapshot without changing worker state.
        polling, stale = self.polling, self.stale
        self.on_agent_update(AgentUpdate(list(self.windows.values())))
        self.polling, self.stale = polling, stale
        self.refresh_expansion()
        table.move_cursor(row=cursor_row)

    def action_refresh(self) -> None:
        """Start collection unless a previous subprocess poll is still running."""
        if not self.polling:
            self.polling = True
            self.poll()

    @work(thread=True, exit_on_error=False)
    def poll(self) -> None:
        """Collect rows in a background worker and post results or an actionable error."""
        try:
            self.post_message(AgentUpdate(self.collector.collect(self.session)))
        except (TmuxError, OSError, ValueError) as error:
            self.post_message(AgentUpdate([], str(error)))

    def on_agent_update(self, message: AgentUpdate) -> None:
        """Replace table contents while preserving selection by stable window ID."""
        self.polling = False
        if message.error:
            self.stale = True
            self.refresh_expansion()
            self.query_one("#status", Static).update(
                Text(f"Stale data · {message.error}", style="yellow")
            )
            return
        self.stale = False
        table = self.query_one("#agents", DataTable)
        selected = None
        if table.row_count:
            selected = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        self.windows = {window.primary.pane.window_id: window for window in message.windows}
        if isinstance(self.screen, DetailScreen):
            self.screen.update_window(self.windows.get(self.screen.window.primary.pane.window_id))
        table.clear()
        colors = {
            Status.WORKING: "green",
            Status.IDLE: "cyan",
            Status.WAITING: "yellow",
            Status.EXITED: "red",
            Status.UNKNOWN: "dim",
        }
        for index, (window_id, window) in enumerate(self.windows.items()):
            agent = window.primary
            extra = f" +{len(window.agents) - 1}" if len(window.agents) > 1 else ""
            excerpt = " ".join(agent.message.split())
            if agent.source == "screen excerpt":
                excerpt = f"[screen] {excerpt}"
            table.add_row(
                Text(f"{agent.pane.window_index}: {agent.pane.window_name}"),
                agent.agent + extra,
                Text(agent.title),
                Text(str(agent.status), style=colors[agent.status]),
                Text(excerpt),
                key=window_id,
            )
            if window_id == selected:
                table.move_cursor(row=index)
        self.query_one("#status", Static).update(
            Text(
                f"{len(self.windows)} tabs · {self.session or 'all sessions'} · Enter: jump · Tab: expand"
            )
        )

        self.refresh_expansion()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """Focus the primary agent of the selected tab without closing the dashboard."""
        window = self.windows.get(str(event.row_key.value))
        if window:
            try:
                self.tmux.focus(window.primary.pane.pane_id)
            except TmuxError as error:
                self.notify(str(error), severity="error")

    def action_details(self) -> None:
        """Open all agent panes and full messages for the selected tab."""
        table = self.query_one("#agents", DataTable)
        if table.row_count:
            key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
            window = self.windows.get(str(key))
            if window:
                self.push_screen(DetailScreen(window, self.tmux))

    def expanded_agent(self) -> AgentSnapshot | None:
        """Find the pinned pane in the latest snapshot; never silently switch send targets."""
        window = self.windows.get(self.expanded_window or "")
        if window:
            return next(
                (agent for agent in window.agents if agent.pane.pane_id == self.expanded_pane), None
            )
        return None

    def action_expand_or_focus(self) -> None:
        """Expand when Tab is pressed in the list; otherwise retain normal focus navigation."""
        if isinstance(self.focused, DataTable) and self.focused.id == "agents":
            self.action_expand_session()
        else:
            self.screen.focus_next()

    def action_expand_session(self) -> None:
        """Toggle the selected session's inline answer and composer; restore its saved draft."""
        table = self.query_one("#agents", DataTable)
        if self.focused is not table or not table.row_count:
            return
        key = str(table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value)
        if key == self.expanded_window:
            self.action_collapse_session()
            return
        self.action_collapse_session()
        window = self.windows.get(key)
        if window is None:
            return
        self.expanded_window = key
        self.expanded_pane = window.primary.pane.pane_id
        table.add_class("expanded")
        self.query_one("#expanded-session").display = True
        composer = self.query_one("#message", Input)
        composer.value = self.drafts.get(self.expanded_pane, "")
        self.query_one("#send-status", Static).update("Enter: send · Esc: collapse")
        self.refresh_expansion()
        self.query_one("#answer-scroll", VerticalScroll).scroll_home(animate=False)
        composer.focus()

    def action_collapse_session(self) -> None:
        """Hide the expanded session, preserving its draft and returning focus to the list."""
        if self.expanded_pane is None:
            return
        self.drafts[self.expanded_pane] = self.query_one("#message", Input).value
        self.expanded_window = self.expanded_pane = None
        self.query_one("#expanded-session").display = False
        table = self.query_one("#agents", DataTable)
        table.remove_class("expanded")
        table.focus()

    def refresh_expansion(self) -> None:
        """Update the full answer and availability without changing drafts or input focus."""
        if self.expanded_pane is None:
            return
        agent = self.expanded_agent()
        if agent is None:
            title = f"{self.expanded_pane} · Session no longer available · draft retained"
        else:
            title = f"{agent.title} · {agent.pane.pane_id} · {agent.status} · {agent.source}"
            answer = self.query_one("#answer", Static)
            latest = Text(
                (
                    "Terminal excerpt (visible output):\n\n"
                    if agent.source == "screen excerpt"
                    else ""
                )
                + (agent.message or "No assistant message available.")
            )
            if answer.content != latest:
                answer.update(latest)
        if self.stale:
            title += " · connection stale"
        self.query_one("#expanded-title", Static).update(Text(title))
        self.query_one("#send", Button).disabled = (
            self.sending or self.stale or agent is None or agent.pane.dead
        )

    def on_input_submitted(self, event: Input.Submitted) -> None:
        """Submit the composer text to its pinned pane, retaining whitespace in the message."""
        if event.input.id == "message":
            event.stop()
            self.submit_message()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        """Handle the explicit Send button without navigating away from the dashboard."""
        if event.button.id == "send":
            event.stop()
            self.submit_message()

    def submit_message(self) -> None:
        """Validate the latest target and start one background send, rejecting duplicate submissions."""
        composer = self.query_one("#message", Input)
        agent = self.expanded_agent()
        if self.sending or not composer.value.strip():
            return
        if self.stale or agent is None or agent.pane.dead:
            self.query_one("#send-status", Static).update("Session unavailable; draft kept.")
            return
        self.sending = True
        self.query_one("#send-status", Static).update(f"Sending to {agent.pane.pane_id}…")
        self.refresh_expansion()
        self.deliver_message(agent.pane.pane_id, composer.value)

    @work(thread=True, exit_on_error=False)
    def deliver_message(self, pane_id: str, text: str) -> None:
        """Send captured text to a stable pane ID in a worker and report success or failure."""
        try:
            self.tmux.send(pane_id, text, submit=True)
        except (TmuxError, OSError) as error:
            self.post_message(SendFinished(pane_id, text, str(error)))
        else:
            self.post_message(SendFinished(pane_id, text))

    def on_send_finished(self, message: SendFinished) -> None:
        """Clear only the successfully delivered draft; preserve new edits and failures."""
        self.sending = False
        if not message.error and self.drafts.get(message.pane_id) == message.text:
            self.drafts.pop(message.pane_id)
        if self.expanded_pane == message.pane_id:
            composer = self.query_one("#message", Input)
            if message.error:
                status = f"Send failed: {message.error}. Draft kept; check pane before retry."
            else:
                status = f"Sent to {message.pane_id} · waiting for the agent's response"
                if composer.value == message.text:
                    composer.value = ""
            self.query_one("#send-status", Static).update(Text(status))
        elif message.error:
            self.notify(f"Send to {message.pane_id} failed: {message.error}", severity="error")
        self.refresh_expansion()
