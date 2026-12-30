"""Read-only eligibility gate for new autonomous Herdr intake and dispatch.

This grants no execution, retry, budget, publication or deployment authority.
The separate physical-case capacity floor and margin remain unchanged.
"""
from __future__ import annotations

import math
import os

HERDR_REPOSITORY = "Bbambaaamm/herdr"
MIN_ROOT_FREE_BYTES = 10 * 1024**3
MEM_AVAILABLE_MIN_BYTES = 2 * 1024**3


def memory_headroom_blocker() -> str | None:
    """Return a blocker when MemAvailable or full-memory PSI indicates risk.

    Both observations are required. Missing or malformed files fail closed so
    the gate can never silently treat an uninspectable memory state as safe.
    """
    try:
        available: int | None = None
        with open("/proc/meminfo", encoding="ascii") as handle:
            for line in handle:
                key, separator, rest = line.partition(":")
                if not separator or key != "MemAvailable":
                    continue
                fields = rest.split()
                if (available is not None or len(fields) != 2
                        or not fields[0].isdecimal() or fields[1] != "kB"):
                    return "autonomy_memory_capacity_unavailable"
                available = int(fields[0]) * 1024
        full_avg10: float | None = None
        with open("/proc/pressure/memory", encoding="ascii") as handle:
            for line in handle:
                parts = line.split()
                if parts and parts[0] == "full":
                    for item in parts[1:]:
                        key, _, value = item.partition("=")
                        if key == "avg10":
                            if full_avg10 is not None:
                                return "autonomy_memory_pressure_unavailable"
                            full_avg10 = float(value)
    except (OSError, ValueError, IndexError):
        return "autonomy_memory_capacity_unavailable"
    if available is None:
        return "autonomy_memory_capacity_unavailable"
    if available < MEM_AVAILABLE_MIN_BYTES:
        return "autonomy_memory_headroom_insufficient"
    if full_avg10 is None or not math.isfinite(full_avg10) or full_avg10 < 0:
        return "autonomy_memory_pressure_unavailable"
    if full_avg10 > 0:
        return "autonomy_memory_pressure_full"
    return None


def disk_headroom_blocker(repo: object, consumer: object) -> str | None:
    """Use non-reserved available bytes on / and the memory headroom floor.

    Unknown capacity or memory observations fail closed.
    """
    if repo != HERDR_REPOSITORY and consumer != "herdr":
        return None
    try:
        disk = os.statvfs("/")
        fragment, available = disk.f_frsize, disk.f_bavail
        # Reject booleans, strings, floats/NaN and incomplete observations rather
        # than coercing them into an apparently sufficient capacity.
        if type(fragment) is not int or type(available) is not int or fragment <= 0 or available < 0:
            return "autonomy_disk_capacity_unavailable"
        free = available * fragment
    except (OSError, AttributeError, TypeError, ValueError, OverflowError):
        return "autonomy_disk_capacity_unavailable"
    if free < MIN_ROOT_FREE_BYTES:
        return "autonomy_disk_headroom_insufficient"
    return memory_headroom_blocker()
