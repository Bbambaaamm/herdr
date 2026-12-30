"""Typed, trustworthy host inventory for dry-run placement.

The inventory is a point-in-time observation.  It never dispatches, reserves,
cleans or admits work.  A host is eligible for a placement only when its
measurement is trusted, fresh, complete and its demand is known.

The schema is deliberately strict: unknown fields, duplicate JSON keys,
non-finite numbers and negative counters are rejected instead of being
silently coerced.  A worker's self-declared role or capacity is not an
authority by itself; the collector must obtain it from an authorized read-only
probe and the role configuration must be explicitly reviewed.
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import math
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA = "herdr-distributed-inventory-1"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SOURCES = frozenset({"local", "ssh"})
_TRUSTS = frozenset({"trusted", "untrusted"})
_HEALTH = frozenset({"healthy", "degraded", "unhealthy", "unknown"})
_TS_KEYS = ("collected_at",)


class InventoryError(ValueError):
    """Raised when an inventory or one of its components is invalid."""


def _reject_constant(value: str) -> None:
    raise InventoryError(f"nonfinite_json_constant_denied:{value}")


def _no_duplicates(pairs: Sequence[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise InventoryError(f"duplicate_json_field_denied:{key}")
        result[key] = value
    return result


def _load_bytes(path: str | os.PathLike[str], expected_sha256: str | None) -> tuple[bytes, dict[str, Any]]:
    try:
        raw = Path(path).read_bytes()
    except OSError as error:
        raise InventoryError(f"inventory_unreadable:{path}") from error
    if expected_sha256 is not None:
        if not isinstance(expected_sha256, str) or _SHA256.fullmatch(expected_sha256) is None:
            raise InventoryError("expected_sha256_must_be_lowercase_hex64")
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise InventoryError("inventory_sha256_changed")
    try:
        value = json.loads(raw, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise InventoryError("inventory_json_invalid") from error
    if not isinstance(value, dict):
        raise InventoryError("inventory_root_must_be_object")
    return raw, value


def _exact(value: Any, keys: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise InventoryError(f"{label}_must_be_object")
    if set(value) != keys:
        raise InventoryError(f"{label}_schema_mismatch:{sorted(set(value) ^ keys)}")
    return value


def _text(value: Any, label: str, *, min_length: int = 1) -> str:
    if not isinstance(value, str) or len(value) < min_length:
        raise InventoryError(f"{label}_must_be_a_nonempty_string")
    return value


def _int(value: Any, label: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise InventoryError(f"{label}_must_be_an_integer_at_least_{minimum}")
    return value


def _number(value: Any, label: str, *, minimum: float = 0.0) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InventoryError(f"{label}_must_be_a_number")
    number = float(value)
    if not math.isfinite(number) or number < minimum:
        raise InventoryError(f"{label}_must_be_finite_and_at_least_{minimum}")
    return number


def _boolean(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise InventoryError(f"{label}_must_be_boolean")
    return value


def _string_tuple(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise InventoryError(f"{label}_must_be_a_list_of_nonempty_strings")
    return tuple(value)


def _timestamp(value: Any, label: str) -> datetime:
    if not isinstance(value, str):
        raise InventoryError(f"{label}_must_be_an_iso8601_string")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as error:
        raise InventoryError(f"{label}_is_not_valid_iso8601") from error
    if parsed.tzinfo is None:
        raise InventoryError(f"{label}_must_include_a_timezone")
    return parsed.astimezone(timezone.utc)


def _mount(value: Any, label: str) -> str:
    result = _text(value, label)
    if not result.startswith("/") or ".." in Path(result).parts:
        raise InventoryError(f"{label}_must_be_absolute_without_dotdot")
    return os.path.normpath(result)


def _ipv4(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise InventoryError(f"{label}_must_be_a_list")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise InventoryError(f"{label}_items_must_be_strings")
        try:
            address = ipaddress.ip_address(item)
        except ValueError as error:
            raise InventoryError(f"{label}_contains_an_invalid_ipv4_address") from error
        if address.version != 4:
            raise InventoryError(f"{label}_must_contain_ipv4_only")
        result.append(str(address))
    return tuple(result)


def _cpu(value: Any) -> "Cpu":
    data = _exact(
        value,
        {"logical_cores", "model", "load1", "load5", "load15"},
        "cpu",
    )
    return Cpu(
        logical_cores=_int(data["logical_cores"], "cpu_logical_cores", minimum=1),
        model=_text(data["model"], "cpu_model"),
        load1=_number(data["load1"], "cpu_load1"),
        load5=_number(data["load5"], "cpu_load5"),
        load15=_number(data["load15"], "cpu_load15"),
    )


def _memory(value: Any) -> "Memory":
    data = _exact(
        value,
        {
            "total_bytes",
            "available_bytes",
            "free_bytes",
            "buffers_cache_bytes",
            "swap_total_bytes",
            "swap_free_bytes",
        },
        "memory",
    )
    total_bytes = _int(data["total_bytes"], "memory_total_bytes", minimum=1)
    available_bytes = _int(data["available_bytes"], "memory_available_bytes")
    free_bytes = _int(data["free_bytes"], "memory_free_bytes")
    buffers_cache_bytes = _int(
        data["buffers_cache_bytes"], "memory_buffers_cache_bytes"
    )
    swap_total_bytes = _int(data["swap_total_bytes"], "memory_swap_total_bytes")
    swap_free_bytes = _int(data["swap_free_bytes"], "memory_swap_free_bytes")
    if available_bytes > total_bytes:
        raise InventoryError("memory_available_exceeds_total")
    if free_bytes > total_bytes:
        raise InventoryError("memory_free_exceeds_total")
    if buffers_cache_bytes > total_bytes:
        raise InventoryError("memory_buffers_cache_exceeds_total")
    if swap_free_bytes > swap_total_bytes:
        raise InventoryError("memory_swap_free_exceeds_total")
    return Memory(
        total_bytes=total_bytes,
        available_bytes=available_bytes,
        free_bytes=free_bytes,
        buffers_cache_bytes=buffers_cache_bytes,
        swap_total_bytes=swap_total_bytes,
        swap_free_bytes=swap_free_bytes,
    )


def _disk(value: Any) -> "Disk":
    if not isinstance(value, dict):
        raise InventoryError("disk is not an object")
    if "device" not in value or "fsid" not in value:
        value = {**value, "device": value.get("device"), "fsid": value.get("fsid")}
    data = _exact(
        value,
        {
            "mount",
            "source",
            "fstype",
            "total_bytes",
            "used_bytes",
            "available_bytes",
            "inodes_total",
            "inodes_used",
            "inodes_free",
            "inode_known",
            "device",
            "fsid",
        },
        "disk",
    )
    inode_known = _boolean(data["inode_known"], "disk_inode_known")
    inodes_total = _int(data["inodes_total"], "disk_inodes_total")
    inodes_used = _int(data["inodes_used"], "disk_inodes_used")
    inodes_free = _int(data["inodes_free"], "disk_inodes_free")
    if inode_known and inodes_total == 0:
        raise InventoryError("disk_inode_known_but_total_is_zero")
    if inodes_used + inodes_free > inodes_total:
        raise InventoryError("disk_inode_arithmetic_invalid")
    total_bytes = _int(data["total_bytes"], "disk_total_bytes", minimum=1)
    used_bytes = _int(data["used_bytes"], "disk_used_bytes")
    available_bytes = _int(data["available_bytes"], "disk_available_bytes")
    if used_bytes > total_bytes or available_bytes > total_bytes:
        raise InventoryError("disk_components_exceed_total")
    device = (
        _int(data["device"], "disk_device", minimum=0)
        if data["device"] is not None
        else None
    )
    fsid = (
        _int(data["fsid"], "disk_fsid", minimum=0)
        if data["fsid"] is not None
        else None
    )
    return Disk(
        mount=_mount(data["mount"], "disk_mount"),
        source=_text(data["source"], "disk_source"),
        fstype=_text(data["fstype"], "disk_fstype"),
        total_bytes=total_bytes,
        used_bytes=used_bytes,
        available_bytes=available_bytes,
        inodes_total=inodes_total,
        inodes_used=inodes_used,
        inodes_free=inodes_free,
        inode_known=inode_known,
        device=device,
        fsid=fsid,
    )


def _writable(value: Any) -> "WritablePath":
    data = _exact(value, {"path", "writable"}, "writable_path")
    return WritablePath(path=_mount(data["path"], "writable_path"), writable=_boolean(data["writable"], "writable_path_writable"))


def _active_task(value: Any) -> "ActiveTask":
    data = _exact(
        value,
        {
            "task_id",
            "host_id",
            "cpu_cores",
            "memory_bytes",
            "disk_bytes",
            "inodes",
            "mount",
        },
        "active_task",
    )
    mount = data["mount"]
    if mount is not None:
        mount = _mount(mount, "active_task_mount")
    disk_bytes = _int(data["disk_bytes"], "active_task_disk_bytes")
    inodes = _int(data["inodes"], "active_task_inodes")
    if (disk_bytes or inodes) and mount is None:
        raise InventoryError("active_task_disk_or_inodes_require_mount")
    return ActiveTask(
        task_id=_text(data["task_id"], "active_task_id"),
        host_id=_text(data["host_id"], "active_task_host_id"),
        cpu_cores=_int(data["cpu_cores"], "active_task_cpu_cores"),
        memory_bytes=_int(data["memory_bytes"], "active_task_memory_bytes"),
        disk_bytes=disk_bytes,
        inodes=inodes,
        mount=mount,
    )


def _reservation(value: Any) -> "Reservation":
    data = _exact(
        value,
        {
            "reservation_id",
            "host_id",
            "mount",
            "cpu_cores",
            "memory_bytes",
            "disk_bytes",
            "inodes",
            "kind",
        },
        "reservation",
    )
    mount = data["mount"]
    if mount is not None:
        mount = _mount(mount, "reservation_mount")
    disk_bytes = _int(data["disk_bytes"], "reservation_disk_bytes")
    inodes = _int(data["inodes"], "reservation_inodes")
    if (disk_bytes or inodes) and mount is None:
        raise InventoryError("reservation_disk_or_inodes_require_mount")
    return Reservation(
        reservation_id=_text(data["reservation_id"], "reservation_id"),
        host_id=_text(data["host_id"], "reservation_host_id"),
        mount=mount,
        cpu_cores=_int(data["cpu_cores"], "reservation_cpu_cores"),
        memory_bytes=_int(data["memory_bytes"], "reservation_memory_bytes"),
        disk_bytes=disk_bytes,
        inodes=inodes,
        kind=_text(data["kind"], "reservation_kind"),
    )


@dataclass(frozen=True)
class Cpu:
    logical_cores: int
    model: str
    load1: float
    load5: float
    load15: float


@dataclass(frozen=True)
class Memory:
    total_bytes: int
    available_bytes: int
    free_bytes: int
    buffers_cache_bytes: int
    swap_total_bytes: int
    swap_free_bytes: int


@dataclass(frozen=True)
class Disk:
    mount: str
    source: str
    fstype: str
    total_bytes: int
    used_bytes: int
    available_bytes: int
    inodes_total: int
    inodes_used: int
    inodes_free: int
    inode_known: bool
    device: int | None = None
    fsid: int | None = None


@dataclass(frozen=True)
class WritablePath:
    path: str
    writable: bool


@dataclass(frozen=True)
class ActiveTask:
    task_id: str
    host_id: str
    cpu_cores: int = 0
    memory_bytes: int = 0
    disk_bytes: int = 0
    inodes: int = 0
    mount: str | None = None


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    host_id: str
    mount: str | None
    cpu_cores: int = 0
    memory_bytes: int = 0
    disk_bytes: int = 0
    inodes: int = 0
    kind: str = "reservation"


@dataclass(frozen=True)
class HostInventory:
    schema_version: str
    host_id: str
    hostname: str
    machine_id: str
    collected_at: str
    collected_at_epoch: int
    source: str
    trust: str
    health: str
    roles: tuple[str, ...]
    allowed_task_kinds: tuple[str, ...]
    cpu: Cpu
    memory: Memory
    disks: tuple[Disk, ...]
    writable: tuple[WritablePath, ...]
    ipv4: tuple[str, ...]
    network_known: bool
    active_tasks: tuple[ActiveTask, ...]
    reservations: tuple[Reservation, ...]
    active_tasks_known: bool
    reservations_known: bool
    unassigned_active_tasks: int
    measurement_id: str
    planning_reserve_bytes: int
    errors: tuple[str, ...]
    warnings: tuple[str, ...] = ()
    policy_sha256: str | None = None

    def is_fresh(
        self,
        now_epoch: int,
        max_age_seconds: int,
        *,
        skew_seconds: int = 30,
    ) -> bool:
        if type(max_age_seconds) is not int or max_age_seconds < 0:
            return False
        if type(skew_seconds) is not int or skew_seconds < 0:
            return False
        if type(now_epoch) is not int:
            return False
        age = now_epoch - self.collected_at_epoch
        return -skew_seconds <= age <= max_age_seconds

    def is_selection_eligible(self) -> bool:
        """Return whether this observation is complete enough to place work.

        Freshness is deliberately separate: the caller supplies the reference
        time and the freshness window.  Trust, health, demand completeness and
        unassigned demand are properties of the observation itself.
        """
        return (
            self.trust == "trusted"
            and self.health == "healthy"
            and self.active_tasks_known
            and self.reservations_known
            and self.unassigned_active_tasks == 0
            and not self.errors
        )

    def is_writable(self, path: str) -> bool:
        return any(item.path == path and item.writable for item in self.writable)

    def disk(self, mount: str) -> Disk | None:
        return next((item for item in self.disks if item.mount == mount), None)

    def cpu_occupied(self) -> int:
        return (
            sum(task.cpu_cores for task in self.active_tasks)
            + sum(reservation.cpu_cores for reservation in self.reservations)
        )

    def memory_occupied(self) -> int:
        return (
            sum(task.memory_bytes for task in self.active_tasks)
            + sum(reservation.memory_bytes for reservation in self.reservations)
        )

    def filesystem_key(self, mount: str) -> tuple[int, int] | None:
        disk = self.disk(mount)
        if disk is None or disk.device is None or disk.fsid is None:
            return None
        return (disk.device, disk.fsid)

    def _occupied_by_filesystem(self, mount: str, attribute: str) -> int:
        key = self.filesystem_key(mount)
        if key is None:
            return sum(
                getattr(item, attribute)
                for item in self.active_tasks + self.reservations
                if item.mount == mount
            )
        return sum(
            getattr(item, attribute)
            for item in self.active_tasks + self.reservations
            if item.mount is not None and self.filesystem_key(item.mount) == key
        )

    def disk_occupied(self, mount: str) -> int:
        return self._occupied_by_filesystem(mount, "disk_bytes")

    def inodes_occupied(self, mount: str) -> int:
        return self._occupied_by_filesystem(mount, "inodes")

    def cpu_available(self) -> int:
        return self.cpu.logical_cores - self.cpu_occupied()

    def memory_available_bytes(self) -> int:
        return self.memory.available_bytes - self.memory_occupied()

    def disk_headroom(self, mount: str) -> int | None:
        disk = self.disk(mount)
        if disk is None:
            return None
        return disk.available_bytes - self.disk_occupied(mount) - self.planning_reserve_bytes

    def inode_available(self, mount: str) -> int | None:
        disk = self.disk(mount)
        if disk is None or not disk.inode_known:
            return None
        return disk.inodes_free - self.inodes_occupied(mount)


def inventory_from_mapping(value: Mapping[str, Any]) -> HostInventory:
    """Validate and convert an inventory mapping without touching the network."""
    data = _exact(
        value,
        {
            "schema_version",
            "host_id",
            "hostname",
            "machine_id",
            "collected_at",
            "collected_at_epoch",
            "source",
            "trust",
            "health",
            "roles",
            "allowed_task_kinds",
            "cpu",
            "memory",
            "disks",
            "writable",
            "ipv4",
            "network_known",
            "active_tasks",
            "reservations",
            "active_tasks_known",
            "reservations_known",
            "unassigned_active_tasks",
            "measurement_id",
            "planning_reserve_bytes",
            "errors",
            "warnings",
        },
        "inventory",
    )
    if data["schema_version"] != SCHEMA:
        raise InventoryError("inventory_schema_version_denied")
    host_id = _text(data["host_id"], "host_id")
    hostname = _text(data["hostname"], "hostname")
    machine_id = _text(data["machine_id"], "machine_id")
    collected_at = _timestamp(data["collected_at"], "collected_at")
    collected_at_epoch = _int(data["collected_at_epoch"], "collected_at_epoch")
    if abs(collected_at_epoch - int(collected_at.timestamp())) > 5:
        raise InventoryError("collected_at_epoch_mismatch")
    source = _text(data["source"], "source")
    if source not in _SOURCES:
        raise InventoryError("inventory_source_denied")
    trust = _text(data["trust"], "trust")
    if trust not in _TRUSTS:
        raise InventoryError("inventory_trust_denied")
    health = _text(data["health"], "health")
    if health not in _HEALTH:
        raise InventoryError("inventory_health_denied")
    roles = _string_tuple(data["roles"], "roles")
    allowed_task_kinds = _string_tuple(data["allowed_task_kinds"], "allowed_task_kinds")
    if not roles or not allowed_task_kinds:
        raise InventoryError("inventory_roles_required")
    if not isinstance(data["disks"], (list, tuple)):
        raise InventoryError("disks_must_be_a_list")
    if not isinstance(data["writable"], (list, tuple)):
        raise InventoryError("writable_must_be_a_list")
    if not isinstance(data["active_tasks"], (list, tuple)):
        raise InventoryError("active_tasks_must_be_a_list")
    if not isinstance(data["reservations"], (list, tuple)):
        raise InventoryError("reservations_must_be_a_list")
    cpu = _cpu(data["cpu"])
    memory = _memory(data["memory"])
    disks = tuple(_disk(item) for item in data["disks"])
    if not disks:
        raise InventoryError("inventory_requires_at_least_one_disk")
    disk_mounts = [disk.mount for disk in disks]
    if len(disk_mounts) != len(set(disk_mounts)):
        raise InventoryError("disk_mounts_must_be_unique")
    writable = tuple(_writable(item) for item in data["writable"])
    writable_paths = [item.path for item in writable]
    if len(writable_paths) != len(set(writable_paths)):
        raise InventoryError("writable_paths_must_be_unique")
    ipv4 = _ipv4(data["ipv4"], "ipv4")
    active_tasks = tuple(_active_task(item) for item in data["active_tasks"])
    reservations = tuple(_reservation(item) for item in data["reservations"])
    for task in active_tasks:
        if task.host_id != host_id:
            raise InventoryError("active_task_host_mismatch")
        if (task.disk_bytes or task.inodes) and task.mount not in disk_mounts:
            raise InventoryError("active_task_disk_mount_unknown")
    for reservation in reservations:
        if reservation.host_id != host_id:
            raise InventoryError("reservation_host_mismatch")
        if (reservation.disk_bytes or reservation.inodes) and reservation.mount not in disk_mounts:
            raise InventoryError("reservation_disk_mount_unknown")
    network_known = _boolean(data["network_known"], "network_known")
    active_tasks_known = _boolean(data["active_tasks_known"], "active_tasks_known")
    reservations_known = _boolean(data["reservations_known"], "reservations_known")
    unassigned = _int(data["unassigned_active_tasks"], "unassigned_active_tasks")
    measurement_id = _text(data["measurement_id"], "measurement_id")
    if _SHA256.fullmatch(measurement_id) is None:
        raise InventoryError("measurement_id_must_be_lowercase_hex64")
    planning_reserve = _int(data["planning_reserve_bytes"], "planning_reserve_bytes")
    errors = _string_tuple(data["errors"], "errors")
    warnings = _string_tuple(data.get("warnings", []), "warnings")
    if trust == "trusted" and errors:
        raise InventoryError("trusted_inventory_must_have_no_errors")
    if health == "healthy" and errors:
        raise InventoryError("healthy_inventory_must_have_no_errors")
    return HostInventory(
        schema_version=SCHEMA,
        host_id=host_id,
        hostname=hostname,
        machine_id=machine_id,
        collected_at=collected_at.isoformat().replace("+00:00", "Z"),
        collected_at_epoch=collected_at_epoch,
        source=source,
        trust=trust,
        health=health,
        roles=roles,
        allowed_task_kinds=allowed_task_kinds,
        cpu=cpu,
        memory=memory,
        disks=disks,
        writable=writable,
        ipv4=ipv4,
        network_known=network_known,
        active_tasks=active_tasks,
        reservations=reservations,
        active_tasks_known=active_tasks_known,
        reservations_known=reservations_known,
        unassigned_active_tasks=unassigned,
        measurement_id=measurement_id,
        planning_reserve_bytes=planning_reserve,
        errors=errors,
        warnings=warnings,
    )


def load_inventory(
    path: str | os.PathLike[str],
    expected_sha256: str | None = None,
) -> HostInventory:
    """Load and validate one host inventory file."""
    _raw, value = _load_bytes(path, expected_sha256)
    return inventory_from_mapping(value)


def inventory_digest(value: Mapping[str, Any]) -> str:
    """Stable SHA-256 over canonical JSON, used to bind evidence to inputs."""
    canonical = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()