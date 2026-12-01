"""Read-only Codex metadata and conservative screen fallbacks for other agents."""

import json
import os
import re
import sqlite3
from collections import defaultdict
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tmux_control_center.models import AgentSnapshot, Pane, Status, WindowSnapshot
from tmux_control_center.tmux import Tmux, TmuxError


@dataclass(frozen=True)
class Thread:
    """A Codex conversation's stable ID, title, working directory and rollout file."""

    thread_id: str
    title: str
    cwd: str
    path: Path


@dataclass
class Rollout:
    """Incremental JSONL reader state, retaining partial writes until the next poll."""

    offset: int = 0
    inode: int = 0
    status: Status = Status.UNKNOWN
    message: str = ""

    def read(self, path: Path) -> tuple[Status, str]:
        """Read new complete records from path; return current status and assistant text."""
        stat = path.stat()
        if stat.st_ino != self.inode or stat.st_size < self.offset:
            self.offset, self.status, self.message = 0, Status.UNKNOWN, ""
            self.inode = stat.st_ino
        with path.open("rb") as stream:
            stream.seek(self.offset)
            # Read a finite snapshot, including old messages in long-running turns.
            while stream.tell() < stat.st_size:
                start = stream.tell()
                line = stream.readline()
                if not line.endswith(b"\n"):
                    self.offset = start
                    break
                self.offset = stream.tell()
                try:
                    record = json.loads(line)
                except ValueError, UnicodeDecodeError:
                    continue
                if isinstance(record, dict):
                    self.apply(record)
        return self.status, self.message

    def apply(self, record: dict[str, Any]) -> None:
        """Apply one legacy or current Codex record to status and the latest public message."""
        payload = record.get("payload", {})
        if not isinstance(payload, dict):
            return
        kind = payload.get("type")
        if record.get("type") == "event_msg":
            if kind in {"task_started", "turn_started"}:
                self.status = Status.WORKING
            elif kind in {"task_complete", "turn_complete", "turn_aborted", "task_failed"}:
                self.status = Status.IDLE
                if isinstance(payload.get("last_agent_message"), str):
                    self.message = payload["last_agent_message"]
            elif kind in {
                "exec_approval_request",
                "apply_patch_approval_request",
                "request_user_input",
            }:
                self.status = Status.WAITING
            elif kind == "agent_message" and isinstance(payload.get("message"), str):
                self.message = payload["message"]
            elif kind == "item_completed":
                item = payload.get("item", {})
                if isinstance(item, dict) and item.get("type") in {"AgentMessage", "agentMessage"}:
                    self.message = message_text(item.get("content", item.get("text", "")))
        elif (
            record.get("type") == "response_item"
            and kind == "message"
            and payload.get("role") == "assistant"
            and payload.get("channel") != "analysis"
        ):
            self.message = message_text(payload.get("content", []))


def message_text(content: Any) -> str:
    """Extract public text from string or typed content blocks; ignore tool/reasoning blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block["text"]
            for block in content
            if isinstance(block, dict)
            and isinstance(block.get("text"), str)
            and block.get("type") in {"text", "output_text", "Text"}
        )
    return ""


def process_agents(proc_root: Path = Path("/proc")) -> dict[int, str]:
    """Map process ancestors to their running agent, reading Linux proc without executing ps."""
    parents: dict[int, int] = {}
    detected: dict[int, str] = {}
    for directory in proc_root.glob("[0-9]*"):
        try:
            arguments = (directory / "cmdline").read_bytes().split(b"\0")
            stat_tail = (directory / "stat").read_text().rsplit(")", 1)[1].split()
            pid = int(directory.name)
            parents[pid] = int(stat_tail[1])
            # Only executable/script names, never arbitrary prompt arguments.
            names = {Path(arg.decode(errors="replace")).name for arg in arguments[:2]}
            for agent in ("codex", "claude", "aider", "gemini"):
                if names & {agent, f"{agent}.js"} and not any(
                    arg in {b"app-server", b"exec"} for arg in arguments[1:3]
                ):
                    detected[pid] = agent.capitalize()
        except OSError, ValueError, IndexError:
            continue
    mapped: dict[int, str] = {}
    for pid, agent in detected.items():
        seen: set[int] = set()
        while pid > 1 and pid not in seen:
            seen.add(pid)
            mapped[pid] = agent
            pid = parents.get(pid, 0)
    return mapped


class AgentCollector:
    """Collect window snapshots with cached incremental Codex readers."""

    def __init__(self, tmux: Tmux, codex_home: Path | None = None) -> None:
        """Keep the tmux adapter and optional Codex data directory; initialize reader caches."""
        self.tmux = tmux
        self.codex_home = codex_home or Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
        self.readers: dict[Path, Rollout] = {}

    def threads(self) -> list[Thread]:
        """Read recent Codex threads from SQLite in read-only mode, tolerating absent schemas."""
        databases = sorted(
            self.codex_home.glob("state_*.sqlite"),
            key=lambda path: int(path.stem.split("_")[-1]),
            reverse=True,
        )
        if not databases:
            return []
        try:
            with closing(
                sqlite3.connect(f"{databases[0].resolve().as_uri()}?mode=ro", uri=True, timeout=0.2)
            ) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
                title_column = "COALESCE(NULLIF(name, ''), title)" if "name" in columns else "title"
                rows = db.execute(
                    f"SELECT id, {title_column}, cwd, rollout_path FROM threads "
                    "WHERE archived = 0 ORDER BY updated_at DESC LIMIT 1000"
                ).fetchall()
            return [
                Thread(thread_id, title, cwd, Path(path)) for thread_id, title, cwd, path in rows
            ]
        except sqlite3.Error, OSError:
            return []

    def collect(self, session: str | None) -> list[WindowSnapshot]:
        """Return one row per window, retaining individual pane records for drill-down."""
        panes = self.tmux.panes(session)
        control_windows = {
            pane.window_id for pane in panes if pane.role in {"gpu", "dashboard", "main"}
        }
        threads = self.threads()
        processes = process_agents()
        grouped: dict[str, list[AgentSnapshot]] = defaultdict(list)
        for pane in panes:
            if pane.window_id in control_windows:
                continue
            grouped[pane.window_id].append(self.inspect(pane, threads, processes))
        windows = []
        for snapshots in grouped.values():
            agents = [snapshot for snapshot in snapshots if snapshot.agent != "—"]
            candidates = agents or snapshots
            primary = next(
                (snapshot for snapshot in candidates if snapshot.pane.active), candidates[0]
            )
            windows.append(WindowSnapshot(primary, tuple(candidates)))
        live_paths = {thread.path for thread in threads}
        self.readers = {path: reader for path, reader in self.readers.items() if path in live_paths}
        return sorted(
            windows,
            key=lambda window: (
                window.primary.pane.session,
                int(window.primary.pane.window_index),
            ),
        )

    def inspect(
        self, pane: Pane, threads: list[Thread], processes: dict[int, str]
    ) -> AgentSnapshot:
        """Match one pane conservatively and return structured metadata or a labeled screen excerpt."""
        agent = processes.get(pane.pid, "—")
        title = pane.title.rsplit(" | ", 1)[0].strip()
        screen = ""
        with suppress(TmuxError):
            screen = self.tmux.capture(pane.pane_id, 30)
        visible = "\n".join(screen.rstrip().splitlines()[-20:])
        waiting = bool(
            re.search(
                r"(?im)^\s*(?:[›❯>]\s*)?(?:would you like to run|would you like to make|do you want to proceed)",
                visible,
            )
            and re.search(r"(?im)^\s*(?:[›❯>]\s*)?1[.)]\s+Yes", visible)
        )
        candidates = (
            [thread for thread in threads if thread.thread_id == pane.thread_id]
            if pane.thread_id
            else [thread for thread in threads if thread.title == title and thread.cwd == pane.cwd]
        )
        thread = candidates[0] if len(candidates) == 1 else None
        # An exact unique title+cwd is a useful fallback when /proc is inaccessible.
        if thread and (agent == "Codex" or pane.command in {"node", "codex"} or pane.thread_id):
            agent = "Codex"
            try:
                reader = self.readers.setdefault(thread.path, Rollout())
                status, message = reader.read(thread.path)
                if pane.dead:
                    status = Status.EXITED
                elif pane.command in {"bash", "zsh", "fish", "sh"} and pane.pid not in processes:
                    status = Status.UNKNOWN
                source = "Codex events"
                if waiting and not pane.dead:
                    status, source = Status.WAITING, "Codex events + screen prompt"
                return AgentSnapshot(
                    pane, agent, thread.title, status, message, source, thread.thread_id
                )
            except OSError:
                pass
        if agent == "—" and pane.command in {"codex", "claude", "aider", "gemini"}:
            agent = pane.command.capitalize()
        status = Status.EXITED if pane.dead else Status.UNKNOWN
        if waiting and not pane.dead:
            status = Status.WAITING
        lines = [line.strip() for line in screen.splitlines() if line.strip()]
        return AgentSnapshot(
            pane, agent, title or pane.window_name, status, "\n".join(lines[-4:]), "screen excerpt"
        )
