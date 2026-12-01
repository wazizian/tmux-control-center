"""Textual monitor panes with Rich rendering and nonblocking collectors."""

from collections.abc import Iterable

from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from textual import events, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import VerticalScroll
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import DataTable, Footer, Label, Static

from tmux_control_center.agents import AgentCollector
from tmux_control_center.gpu import collect_gpus
from tmux_control_center.models import GpuSnapshot, Status, WindowSnapshot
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
    """A compact standalone monitor for the top-left tmux pane."""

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


class DetailScreen(ModalScreen[None]):
    """Show full public messages and stable pane IDs for the selected window."""

    BINDINGS = [("escape", "dismiss", "Back"), ("q", "dismiss", "Back")]
    CSS = """
    DetailScreen { align: center middle; }
    #details { width: 95%; height: 95%; background: #142033; border: round cyan; padding: 1; }
    #details Static { margin-bottom: 1; }
    #panes { height: auto; max-height: 8; margin-bottom: 1; }
    """

    def __init__(self, window: WindowSnapshot, tmux: Tmux) -> None:
        """Keep the selected window and tmux adapter for pane navigation."""
        super().__init__()
        self.window = window
        self.tmux = tmux

    def compose(self) -> ComposeResult:
        """Yield a pane picker and untruncated messages in a scrollable view."""
        with VerticalScroll(id="details"):
            yield Label("Enter: jump to pane · Esc: back")
            yield DataTable(id="panes", cursor_type="row")
            for agent in self.window.agents:
                yield Static(
                    Text(f"{agent.pane.pane_id} · {agent.agent} · {agent.title}", style="bold cyan")
                )
                yield Static(Text(f"{agent.status} · {agent.source}"))
                yield Static(Text(agent.message or "No assistant message available."))

    def on_mount(self) -> None:
        """Populate and focus the per-pane navigation table."""
        table = self.query_one("#panes", DataTable)
        table.add_columns("Pane", "Agent", "Status", "Title")
        for agent in self.window.agents:
            table.add_row(
                agent.pane.pane_id,
                agent.agent,
                str(agent.status),
                Text(agent.title),
                key=agent.pane.pane_id,
            )
        table.focus()

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        """Focus the selected tmux pane; report a pane that disappeared."""
        try:
            self.tmux.focus(str(event.row_key.value))
        except TmuxError as error:
            self.notify(str(error), severity="error")


class DashboardApp(App[None]):
    """One live agent summary row per tmux window."""

    CSS = """
    Screen { background: #0b1220; }
    #status { height: 1; color: $text-muted; padding-left: 1; }
    DataTable { height: 1fr; }
    """
    BINDINGS = [
        Binding("q", "quit", "Close"),
        Binding("d", "details", "Details"),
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
        self.columns_ready = False
        self.polling = False

    def compose(self) -> ComposeResult:
        """Yield the agent table, collection status and keyboard footer."""
        yield DataTable(id="agents", cursor_type="row", zebra_stripes=True)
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
        polling = self.polling
        self.on_agent_update(AgentUpdate(list(self.windows.values())))
        self.polling = polling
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
            self.query_one("#status", Static).update(
                Text(f"Stale data · {message.error}", style="yellow")
            )
            return
        table = self.query_one("#agents", DataTable)
        selected = None
        if table.row_count:
            selected = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        self.windows = {window.primary.pane.window_id: window for window in message.windows}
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
                f"{len(self.windows)} tabs · {self.session or 'all sessions'} · Enter: jump · d: details"
            )
        )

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
