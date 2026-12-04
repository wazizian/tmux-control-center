"""Tmux-derived agent status, with optional Codex metadata for public answers."""

import json
import os
import sqlite3
from collections import defaultdict
from contextlib import closing, suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tmux_control_center.models import AgentSnapshot, Pane, Status, WindowSnapshot
from tmux_control_center.terminal import clean_terminal, terminal_agent, terminal_status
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
        grouped: dict[str, list[AgentSnapshot]] = defaultdict(list)
        for pane in panes:
            if pane.window_id in control_windows:
                continue
            grouped[pane.window_id].append(self.inspect(pane, threads))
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

    def inspect(self, pane: Pane, threads: list[Thread]) -> AgentSnapshot:
        """Infer status from tmux only; enrich uniquely matched Codex panes with public messages."""
        screen = ""
        with suppress(TmuxError):
            screen = self.tmux.capture(pane.pane_id, 120, history=False)
        agent = terminal_agent(pane, screen)
        title = pane.title.rsplit(" | ", 1)[0].strip()
        for indicator in ("[ ! ] Action Required | ", "[ ! ] "):
            title = title.removeprefix(indicator)
        candidates = (
            [thread for thread in threads if thread.thread_id == pane.thread_id]
            if pane.thread_id
            else [thread for thread in threads if thread.title == title and thread.cwd == pane.cwd]
        )
        thread = candidates[0] if len(candidates) == 1 else None
        if thread and agent == "—" and pane.command in {"node", "codex"}:
            agent = "Codex"
        status = terminal_status(pane, agent, screen)
        if thread and agent == "Codex":
            try:
                reader = self.readers.setdefault(thread.path, Rollout())
                _, message = reader.read(thread.path)
                return AgentSnapshot(
                    pane, agent, thread.title, status, message, "Codex events", thread.thread_id
                )
            except OSError:
                pass
        return AgentSnapshot(
            pane,
            agent,
            title or pane.window_name,
            status,
            clean_terminal(screen),
            "screen excerpt",
        )
