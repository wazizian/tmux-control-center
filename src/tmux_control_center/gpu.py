"""NVIDIA metrics collected through nvidia-smi's machine-readable CSV output."""

import csv
import io
import math
import subprocess

from tmux_control_center.models import GpuSnapshot


def metric(raw: str) -> float | None:
    """Parse a finite nonnegative NVIDIA metric, returning None for unavailable data."""
    try:
        number = float(raw.strip())
    except ValueError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def parse_gpus(output: str) -> list[GpuSnapshot]:
    """Convert six-column nvidia-smi CSV text into GPU records; reject malformed rows."""
    snapshots = []
    for fields in csv.reader(io.StringIO(output), skipinitialspace=True):
        if not fields:
            continue
        if len(fields) != 6:
            raise ValueError("Unexpected nvidia-smi CSV: expected six fields per GPU.")
        index, name, usage, used, total, _uuid = fields
        snapshots.append(
            GpuSnapshot(index.strip(), name.strip(), metric(usage), metric(used), metric(total))
        )
    return snapshots


def collect_gpus() -> tuple[list[GpuSnapshot], str]:
    """Query local NVIDIA GPUs; return snapshots and an error string (empty on success)."""
    try:
        completed = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,uuid",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=True,
        )
        snapshots = parse_gpus(completed.stdout)
        return snapshots, "" if snapshots else "No NVIDIA GPUs detected."
    except FileNotFoundError:
        return [], "nvidia-smi unavailable. Install the NVIDIA driver on the GPU host."
    except (OSError, subprocess.SubprocessError, ValueError) as error:
        detail = error.stderr if isinstance(error, subprocess.CalledProcessError) else str(error)
        return [], f"GPU query failed: {str(detail).strip()}"
