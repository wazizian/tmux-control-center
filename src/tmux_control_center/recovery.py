"""Scheduled, bounded agent shutdown and explicit restoration from a private text manifest."""

import json
import math
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from contextlib import suppress
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from tmux_control_center.agents import AgentCollector
from tmux_control_center.config import load_prefix
from tmux_control_center.models import Pane
from tmux_control_center.terminal import terminal_agent
from tmux_control_center.tmux import Tmux, TmuxError


def scheduled_time(value: str) -> datetime:
    """Parse an absolute ISO timestamp with UTC offset, rejecting ambiguous or past times."""
    result = datetime.fromisoformat(value)
    if result.tzinfo is None or result.utcoffset() is None:
        raise ValueError("Use an ISO time with UTC offset, e.g. 2026-12-07T02:00:00+01:00.")
    if result.timestamp() <= time.time():
        raise ValueError("Scheduled time must be in the future.")
    return result


def session_id(value: str) -> str:
    """Return a canonical UUID, refusing names and shell-like session identifiers."""
    return str(UUID(value))


def banner_ids(screen: str, agent: str) -> set[str]:
    """Extract UUIDs only from agent-specific resume commands in visible exit output."""
    command = r"codex\s+resume" if agent == "Codex" else r"claude\s+(?:--resume|-r)"
    return {
        session_id(match)
        for match in re.findall(
            command + r"\s+([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\b", screen
        )
    }


def save(path: Path, document: dict[str, Any]) -> None:
    """Atomically checkpoint UTF-8 JSON text with owner-only permissions and fsync."""
    for record in document.get("records", []):
        identifier = record.get("session_id")
        agent = record.get("agent")
        record["resume_command"] = ""
        if identifier and agent in {"Codex", "Claude"}:
            arguments = (
                ["codex", "resume", identifier]
                if agent == "Codex"
                else ["claude", "--resume", identifier]
            )
            record["resume_command"] = f"cd {shlex.quote(record['pane']['cwd'])} && " + shlex.join(
                [*document.get("prefix", []), *arguments]
            )
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as stream:
            json.dump(document, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def inventory(tmux: Tmux, session: str | None) -> list[dict[str, Any]]:
    """Snapshot every pane, including main agents, without reading /proc or issuing keys."""
    collector = AgentCollector(tmux)
    threads = collector.threads()
    records: list[dict[str, Any]] = []
    for pane in tmux.panes(session):
        if pane.session == "tcc-save":
            continue
        screen = tmux.capture(pane.pane_id, 2000)
        snapshot = collector.inspect(pane, threads)
        identifier = snapshot.thread_id
        binding = tmux.run("show-options", "-pqv", "-t", pane.pane_id, "@tcc_recovery_id")
        bound_agent = tmux.run("show-options", "-pqv", "-t", pane.pane_id, "@tcc_recovery_agent")
        if binding and bound_agent == snapshot.agent:
            identifier = session_id(binding)
        if identifier:
            identifier = session_id(identifier)
        records.append(
            {
                "pane": asdict(pane),
                "agent": snapshot.agent,
                "session_id": identifier,
                "state": "pending"
                if snapshot.agent in {"Codex", "Claude"} and not pane.dead
                else "skipped",
                "before": screen,
                "after": "",
                "attempts": 0,
                "layout": tmux.run("display-message", "-p", "-t", pane.pane_id, "#{window_layout}"),
            }
        )
    return records


def schedule(
    tmux: Tmux, at: datetime, output: Path, session: str | None, timeout: float, interval: float
) -> str:
    """Reserve a new recovery file and start a detached one-shot tmux worker; return its name."""
    if (
        not all(math.isfinite(value) for value in (timeout, interval))
        or not 1 <= interval <= timeout <= 3600
    ):
        raise ValueError("Require 1 <= interval <= timeout <= 3600 seconds.")
    if at.timestamp() <= time.time():
        raise ValueError("Scheduled time must be in the future.")
    if tmux.run("list-sessions", "-F", "#{session_name}").splitlines().count("tcc-save"):
        raise ValueError("A tcc-save worker already exists; cancel it before scheduling another.")
    output = output.expanduser().absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    records = inventory(tmux, session)
    prefix = shlex.split(load_prefix())
    document = {
        "version": 1,
        "state": "scheduled",
        "at": at.isoformat(),
        "session": session,
        "timeout": timeout,
        "interval": interval,
        "prefix": prefix,
        "records": records,
        "notice": "Requires original agent session stores and project files after reboot.",
    }
    descriptor = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(descriptor)
    save(output, document)
    command = [sys.executable, "-m", "tmux_control_center"]
    if tmux.socket:
        command.extend(["--socket", tmux.socket])
    command.extend(["_save-worker", str(output)])
    worker_pane = ""
    try:
        worker_pane = tmux.run(
            "new-session", "-d", "-P", "-F", "#{pane_id}", "-s", "tcc-save", "sleep 86400"
        )
        tmux.run("set-option", "-t", "tcc-save", "@tcc_save_path", str(output))
        tmux.run("set-option", "-t", "tcc-save", "@tcc_cancel", "0")
        tmux.run("set-option", "-p", "-t", worker_pane, "remain-on-exit", "off")
        tmux.run("respawn-pane", "-k", "-t", worker_pane, shlex.join(command))
    except TmuxError as error:
        document.update(state="failed", error=str(error))
        save(output, document)
        if worker_pane:
            with suppress(TmuxError):
                tmux.run("kill-pane", "-t", worker_pane)
        raise
    return "tcc-save"


def still_agent(tmux: Tmux, original: dict[str, Any], agent: str) -> Pane | None:
    """Recheck stable pane identity and foreground agent immediately before an EOF attempt."""
    current = next((pane for pane in tmux.panes() if pane.pane_id == original["pane_id"]), None)
    if current is None:
        raise TmuxError("Pane disappeared before exit output could be saved.")
    if current.dead:
        return None
    if current.pid != original["pid"]:
        raise TmuxError("Pane was respawned; refusing to send EOF to a replacement process.")
    screen = tmux.capture(current.pane_id, 120, history=False)
    identity = terminal_agent(current, screen)
    # Codex's session title is not necessarily branded; preserve previously matched node identity.
    if identity == "—" and agent == "Codex" and current.command == original["command"] == "node":
        identity = "Codex"
    if identity == agent:
        return current
    if current.command in {"bash", "zsh", "fish", "sh", "dash", "ksh"}:
        return None
    raise TmuxError("Foreground program changed or agent identity became uncertain; no more EOFs.")


def shutdown(tmux: Tmux, path: Path, document: dict[str, Any]) -> None:
    """Checkpoint all targets first, then send bounded EOFs with per-pane checks and outcomes."""
    document["records"] = inventory(tmux, document["session"])
    document["state"] = "stopping"
    save(path, document)
    pending = [record for record in document["records"] if record["state"] == "pending"]
    previous: dict[str, str] = {}
    deadline = time.monotonic() + document["timeout"]
    try:
        for record in pending[:]:
            target = record["pane"]["pane_id"]
            # Keep directly launched agents' panes alive long enough to capture exit banners.
            try:
                previous[target] = tmux.run("show-options", "-pqv", "-t", target, "remain-on-exit")
                tmux.run("set-option", "-p", "-t", target, "remain-on-exit", "on")
            except TmuxError as error:
                record.update(state="unavailable", error=str(error))
                pending.remove(record)
                save(path, document)
        while pending:
            for record in pending[:]:
                target = record["pane"]["pane_id"]
                try:
                    if cancelled(tmux):
                        record["state"] = "cancelled"
                        pending.remove(record)
                        save(path, document)
                        continue
                    current = still_agent(tmux, record["pane"], record["agent"])
                    record["after"] = tmux.capture(target, 2000)
                    fresh_ids = (
                        (
                            banner_ids(record["after"], record["agent"])
                            - banner_ids(record["before"], record["agent"])
                        )
                        if current is None
                        else set()
                    )
                    if len(fresh_ids) > 1:
                        record["error"] = "Multiple new resume IDs; inspect manually."
                        record["session_id"] = ""
                    elif len(fresh_ids) == 1 and "error" not in record:
                        found = fresh_ids.pop()
                        if record["session_id"] and record["session_id"] != found:
                            record["error"] = (
                                "Exit session ID conflicts with saved binding; inspect manually."
                            )
                            record["session_id"] = ""
                        else:
                            record["session_id"] = found
                    if current is None:
                        record["state"] = (
                            "stopped" if record["session_id"] else "stopped_missing_id"
                        )
                    elif time.monotonic() >= deadline:
                        record["state"] = "timeout"
                    else:
                        # Recheck command/dead state on the tmux server as well, narrowing the race
                        # between inspection and delivery. Never batch EOFs into a pane.
                        condition = (
                            "#{&&:#{==:#{pane_current_command},"
                            + current.command
                            + "},#{==:#{pane_dead},0}}"
                        )
                        tmux.run(
                            "if-shell", "-F", "-t", target, condition, f"send-keys -t {target} C-d"
                        )
                        record["attempts"] += 1
                except TmuxError as error:
                    record.update(state="unavailable", error=str(error))
                if record["state"] != "pending":
                    pending.remove(record)
                save(path, document)
            if pending:
                time.sleep(document["interval"])
        document["state"] = (
            "complete"
            if all(record["state"] in {"stopped", "skipped"} for record in document["records"])
            else "partial"
        )
    finally:
        for target, value in previous.items():
            try:
                if value:
                    tmux.run("set-option", "-p", "-t", target, "remain-on-exit", value)
                else:
                    tmux.run("set-option", "-pu", "-t", target, "remain-on-exit")
            except TmuxError:
                pass
        save(path, document)


def cancelled(tmux: Tmux) -> bool:
    """Read the worker's cancellation flag; no arbitrary process signalling is needed."""
    return tmux.run("show-options", "-qv", "-t", "tcc-save", "@tcc_cancel") == "1"


def cancel_schedule(tmux: Tmux, path: Path) -> None:
    """Request cancellation only from the worker associated with the supplied recovery file."""
    expected = str(path.expanduser().absolute())
    actual = tmux.run("show-options", "-qv", "-t", "tcc-save", "@tcc_save_path")
    if actual != expected:
        raise ValueError("No active save worker matches that file.")
    tmux.run("set-option", "-t", "tcc-save", "@tcc_cancel", "1")


def worker(tmux: Tmux, path: Path) -> None:
    """Wait for the recorded wall-clock deadline, then save/stop; interrupted runs retain checkpoints."""
    document = json.loads(path.read_text())
    try:
        deadline = datetime.fromisoformat(document["at"]).timestamp()
        while (remaining := deadline - time.time()) > 0:
            if cancelled(tmux):
                document["state"] = "cancelled"
                save(path, document)
                return
            time.sleep(min(remaining, 1))
        if cancelled(tmux):
            document["state"] = "cancelled"
            save(path, document)
            return
        shutdown(tmux, path, document)
    except (Exception, KeyboardInterrupt) as error:
        document.update(state="failed", error=str(error))
        save(path, document)
        raise


def restore(tmux: Tmux, path: Path, session: str, execute: bool) -> list[str]:
    """Validate and preview resume commands, optionally creating a new tmux session and windows."""
    document = json.loads(path.read_text())
    if (
        not isinstance(document, dict)
        or document.get("version") != 1
        or not isinstance(document.get("records"), list)
    ):
        raise ValueError("Unsupported recovery file.")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", session):
        raise ValueError("Restore session name must contain only letters, digits, '_' or '-'.")
    prefix = document.get("prefix", [])
    if not isinstance(prefix, list) or not all(isinstance(item, str) for item in prefix):
        raise ValueError("Invalid launch prefix in recovery file.")
    plans: list[tuple[dict[str, Any], list[str]]] = []
    seen: set[tuple[str, str]] = set()
    for record in document["records"]:
        if not isinstance(record, dict) or not isinstance(record.get("pane"), dict):
            raise ValueError("Invalid pane record in recovery file.")
        if not all(
            isinstance(record["pane"].get(key), str)
            for key in ("cwd", "session", "window_id", "window_name")
        ):
            raise ValueError("Invalid pane metadata in recovery file.")
        agent = record.get("agent")
        identifier = record.get("session_id")
        if not isinstance(agent, str) or not isinstance(record.get("layout", ""), str):
            raise ValueError("Invalid agent or layout in recovery file.")
        if agent not in {"Codex", "Claude"} or not identifier:
            continue
        if not isinstance(identifier, str):
            raise ValueError("Session ID must be a UUID string.")
        identifier = session_id(identifier)
        if (agent, identifier) in seen:
            continue
        seen.add((agent, identifier))
        pane = record["pane"]
        if not isinstance(pane["cwd"], str) or not Path(pane["cwd"]).is_dir():
            raise ValueError(f"Missing working directory: {pane['cwd']}")
        command = (
            [*prefix, "codex", "resume", identifier]
            if agent == "Codex"
            else [*prefix, "claude", "--resume", identifier]
        )
        plans.append((record, command))
    preview = [
        f"cd {shlex.quote(record['pane']['cwd'])} && {shlex.join(command)}"
        for record, command in plans
    ]
    if not execute:
        return preview
    if not plans:
        raise ValueError("No unambiguous session IDs to restore.")
    for _, command in plans:
        if shutil.which(command[0]) is None:
            raise ValueError(f"Restore executable not found: {command[0]}")
    windows: dict[tuple[str, str], str] = {}
    for record, command in plans:
        pane = record["pane"]
        key = (pane["session"], pane["window_id"])
        if not windows:
            window = tmux.run(
                "new-session",
                "-d",
                "-P",
                "-F",
                "#{window_id}",
                "-s",
                session,
                "-n",
                pane["window_name"],
                "-c",
                pane["cwd"],
                shlex.join(command),
            )
            windows[key] = window
        elif key not in windows:
            windows[key] = tmux.run(
                "new-window",
                "-d",
                "-P",
                "-F",
                "#{window_id}",
                "-t",
                session + ":",
                "-n",
                pane["window_name"],
                "-c",
                pane["cwd"],
                shlex.join(command),
            )
        else:
            tmux.run(
                "split-window", "-d", "-t", windows[key], "-c", pane["cwd"], shlex.join(command)
            )
            tmux.run("select-layout", "-t", windows[key], "tiled")
    for key, window in windows.items():
        originals = [
            record
            for record in document["records"]
            if (record["pane"]["session"], record["pane"]["window_id"]) == key
        ]
        restored = [
            record
            for record, _ in plans
            if (record["pane"]["session"], record["pane"]["window_id"]) == key
        ]
        if len(originals) == len(restored) and originals[0].get("layout"):
            try:
                tmux.run("select-layout", "-t", window, originals[0]["layout"])
            except TmuxError:
                tmux.run("select-layout", "-t", window, "tiled")
    return preview
