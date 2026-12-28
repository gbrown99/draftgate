"""Numbers about the computer DraftGate runs on, for the admin page."""

import os
import platform
import socket
from datetime import UTC, datetime
from pathlib import Path

import psutil

from app.formatting import format_bytes


def _format_uptime(total_seconds: float) -> str:
    minutes = int(total_seconds // 60)
    days, remainder = divmod(minutes, 24 * 60)
    hours, minutes = divmod(remainder, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    parts.append(f"{minutes}m")
    return " ".join(parts)


def collect_server_statistics(database_path: Path) -> dict[str, object]:
    memory = psutil.virtual_memory()
    disk = psutil.disk_usage(database_path.anchor or os.sep)
    boot_time = datetime.fromtimestamp(psutil.boot_time(), tz=UTC)
    now = datetime.now(UTC)
    return {
        "hostname": socket.gethostname(),
        "operating_system": platform.platform(),
        "python_version": platform.python_version(),
        "cpu_count": psutil.cpu_count(logical=True) or 0,
        "cpu_percent": psutil.cpu_percent(interval=0.1),
        "memory_percent": memory.percent,
        "memory_used": format_bytes(memory.used),
        "memory_total": format_bytes(memory.total),
        "disk_percent": disk.percent,
        "disk_used": format_bytes(disk.used),
        "disk_total": format_bytes(disk.total),
        "boot_time": boot_time,
        "uptime": _format_uptime((now - boot_time).total_seconds()),
        "checked_at": now,
    }
