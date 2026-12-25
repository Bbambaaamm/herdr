"""Policy model for read-only distributed inventory and dry-run placement.

Host roles live in an operator-reviewed policy, not in code.  The same policy
file supplies the collector's writable probes and the placement engine's task
kind preferences.  It contains no credentials and no host measurement claims.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA = "herdr-distributed-policy-1"
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class PolicyError(ValueError):
    """Raised when the distributed policy is invalid."""


def _reject_constant(value: str) -> None:
    raise PolicyError(f"nonfinite_json_constant_denied:{value}")


def _no_duplicates(pairs: Sequence[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise PolicyError(f"duplicate_json_field_denied:{key}")
        result[key] = value
    return result


def _load(path: str | os.PathLike[str], expected_sha256: str | None) -> tuple[bytes, dict[str, Any]]:
    try:
        raw = Path(path).read_bytes()
    except OSError as error:
        raise PolicyError(f"policy_unreadable:{path}") from error
    if expected_sha256 is not None:
        if not isinstance(expected_sha256, str) or _SHA256.fullmatch(expected_sha256) is None:
            raise PolicyError("expected_sha256_must_be_lowercase_hex64")
        if hashlib.sha256(raw).hexdigest() != expected_sha256:
            raise PolicyError("policy_sha256_changed")
    try:
        value = json.loads(raw, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PolicyError("policy_json_invalid") from error
    if not isinstance(value, dict):
        raise PolicyError("policy_root_must_be_object")
    return raw, value


def _exact(value: Any, keys: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PolicyError(f"{label}_must_be_object")
    if set(value) != keys:
        raise PolicyError(f"{label}_schema_mismatch:{sorted(set(value) ^ keys)}")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise PolicyError(f"{label}_must_be_a_nonempty_string")
    return value


def _int(value: Any, label: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise PolicyError(f"{label}_must_be_an_integer_at_least_{minimum}")
    return value


def _boolean(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise PolicyError(f"{label}_must_be_boolean")
    return value


def _string_tuple(value: Any, label: str) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise PolicyError(f"{label}_must_be_a_list_of_nonempty_strings")
    return tuple(value)


@dataclass(frozen=True)
class HostRoleConfig:
    host_id: str
    hostname: str
    roles: tuple[str, ...]
    allowed_task_kinds: tuple[str, ...]
    planning_reserve_bytes: int
    writable_probe_paths: tuple[str, ...]
    data_cost_microusd_per_gib: int = 0


@dataclass(frozen=True)
class TaskKindPolicy:
    preferred_roles: tuple[str, ...]
    allowed_roles: tuple[str, ...]
    required_writable_paths: tuple[str, ...] = ()
    requires_data_locality: bool = False
    # A missing required mount must not spill data onto its parent filesystem.
    required_mount: str | None = None


@dataclass(frozen=True)
class DistributedPolicy:
    schema_version: str
    hosts: Mapping[str, HostRoleConfig]
    task_kinds: Mapping[str, TaskKindPolicy]
    memory_reserve_bytes: int
    cpu_reserve: int
    inode_reserve: int
    max_data_transfer_bytes: int
    allow_control_plane_execution: bool
    control_plane_role: str
    sha256: str

    def host(self, host_id: str) -> HostRoleConfig | None:
        return self.hosts.get(host_id)

    def task_kind(self, task_kind: str) -> TaskKindPolicy | None:
        return self.task_kinds.get(task_kind)


def _host_config(host_id: str, value: Any) -> HostRoleConfig:
    data = _exact(
        value,
        {
            "hostname",
            "roles",
            "allowed_task_kinds",
            "planning_reserve_bytes",
            "writable_probe_paths",
            "data_cost_microusd_per_gib",
        },
        f"host:{host_id}",
    )
    roles = _string_tuple(data["roles"], f"host:{host_id}:roles")
    allowed = _string_tuple(data["allowed_task_kinds"], f"host:{host_id}:allowed_task_kinds")
    probes = _string_tuple(data["writable_probe_paths"], f"host:{host_id}:writable_probe_paths")
    if not roles or not allowed or not probes:
        raise PolicyError(f"host:{host_id}_requires_roles_and_writable_paths")
    for path in probes:
        if not path.startswith("/") or ".." in Path(path).parts:
            raise PolicyError(f"host:{host_id}_has_an_unsafe_probe_path")
    return HostRoleConfig(
        host_id=host_id,
        hostname=_text(data["hostname"], f"host:{host_id}:hostname"),
        roles=roles,
        allowed_task_kinds=allowed,
        planning_reserve_bytes=_int(
            data["planning_reserve_bytes"], f"host:{host_id}:planning_reserve_bytes"
        ),
        writable_probe_paths=probes,
        data_cost_microusd_per_gib=_int(
            data["data_cost_microusd_per_gib"], f"host:{host_id}:data_cost_microusd_per_gib"
        ),
    )


def _task_kind(name: str, value: Any) -> TaskKindPolicy:
    pinned = isinstance(value, dict) and "required_mount" in value
    data = _exact(
        value,
        {
            "preferred_roles",
            "allowed_roles",
            "required_writable_paths",
            "requires_data_locality",
        } | ({"required_mount"} if pinned else set()),
        f"task_kind:{name}",
    )
    preferred = _string_tuple(data["preferred_roles"], f"task_kind:{name}:preferred_roles")
    allowed = _string_tuple(data["allowed_roles"], f"task_kind:{name}:allowed_roles")
    if not preferred or not allowed:
        raise PolicyError(f"task_kind:{name}_requires_preferred_and_allowed_roles")
    if not set(preferred) <= set(allowed):
        raise PolicyError(f"task_kind:{name}_preferred_role_not_allowed")
    probes = _string_tuple(
        data["required_writable_paths"], f"task_kind:{name}:required_writable_paths"
    )
    for path in probes:
        if not path.startswith("/") or ".." in Path(path).parts:
            raise PolicyError(f"task_kind:{name}_has_an_unsafe_writable_path")
    mount = None
    if pinned:
        mount = _text(data["required_mount"], f"task_kind:{name}:required_mount")
        if (not mount.startswith("/") or mount.startswith("//") or "\x00" in mount
                or ".." in Path(mount).parts or str(Path(mount)) != mount
                or not probes or not all(Path(path).is_relative_to(mount) for path in probes)):
            raise PolicyError(f"task_kind:{name}_invalid_required_mount")
    return TaskKindPolicy(
        preferred_roles=preferred,
        allowed_roles=allowed,
        required_writable_paths=probes,
        required_mount=mount,
        requires_data_locality=_boolean(
            data["requires_data_locality"], f"task_kind:{name}:requires_data_locality"
        ),
    )


def load_distributed_policy(
    path: str | os.PathLike[str],
    expected_sha256: str | None = None,
) -> DistributedPolicy:
    """Load and validate the operator-reviewed distributed policy."""
    raw, _value = _load(path, expected_sha256)
    return load_distributed_policy_bytes(raw)


def load_distributed_policy_bytes(raw: bytes) -> DistributedPolicy:
    """Validate the exact policy bytes already read by a caller."""
    try:
        value = json.loads(raw, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise PolicyError("policy_json_invalid") from error
    if not isinstance(value, dict):
        raise PolicyError("policy_root_must_be_object")
    if set(value) != {
        "schema_version",
        "control_plane_role",
        "hosts",
        "task_kinds",
        "memory_reserve_bytes",
        "cpu_reserve",
        "inode_reserve",
        "max_data_transfer_bytes",
        "allow_control_plane_execution",
    }:
        raise PolicyError("distributed_policy_schema_mismatch")
    if value["schema_version"] != SCHEMA:
        raise PolicyError("distributed_policy_schema_version_denied")
    if not isinstance(value["hosts"], dict) or not value["hosts"]:
        raise PolicyError("distributed_policy_requires_hosts")
    hosts: dict[str, HostRoleConfig] = {}
    hostnames: set[str] = set()
    for host_id, host_value in value["hosts"].items():
        if not isinstance(host_id, str) or not host_id:
            raise PolicyError("host_id_must_be_a_nonempty_string")
        host = _host_config(host_id, host_value)
        if host.hostname in hostnames:
            raise PolicyError(f"duplicate_hostname_denied:{host.hostname}")
        hostnames.add(host.hostname)
        hosts[host_id] = host
    if not isinstance(value["task_kinds"], dict) or not value["task_kinds"]:
        raise PolicyError("distributed_policy_requires_task_kinds")
    task_kinds = {
        name: _task_kind(name, task_value)
        for name, task_value in value["task_kinds"].items()
        if isinstance(name, str) and name
    }
    if len(task_kinds) != len(value["task_kinds"]):
        raise PolicyError("task_kind_names_must_be_nonempty_strings")
    return DistributedPolicy(
        schema_version=SCHEMA,
        hosts=hosts,
        task_kinds=task_kinds,
        memory_reserve_bytes=_int(
            value["memory_reserve_bytes"], "memory_reserve_bytes"
        ),
        cpu_reserve=_int(value["cpu_reserve"], "cpu_reserve"),
        inode_reserve=_int(value["inode_reserve"], "inode_reserve"),
        max_data_transfer_bytes=_int(
            value["max_data_transfer_bytes"], "max_data_transfer_bytes"
        ),
        allow_control_plane_execution=_boolean(
            value["allow_control_plane_execution"], "allow_control_plane_execution"
        ),
        control_plane_role=_text(value["control_plane_role"], "control_plane_role"),
        sha256=hashlib.sha256(raw).hexdigest(),
    )
