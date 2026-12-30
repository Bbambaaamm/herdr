"""Capacity-aware dry-run placement over an existing host inventory.

This module selects a host for a *proposed* task.  It does not dispatch, reserve
in an authoritative ledger, clean, move or admit anything.  The returned plan
is a recommendation plus the reservations a future host-owned admission would
need to create.  The existing scheduler, budget authority and host admission
remain the only execution authority.

Selection is deterministic and fail-closed:
  * stale, untrusted, degraded or incomplete-demand hosts are ineligible;
  * control-plane hosts are not execution targets unless explicitly allowed;
  * CPU, memory, every required writable path, disk bytes and inodes are checked
    after active tasks and reservations, including a per-host planning reserve
    and the policy-wide inode reserve;
  * data locality and transfer cost are considered;
  * ties are broken by preference rank, locality, cost, headroom and host id.

The optional in-memory :class:`DryRunReservationLedger` exists only to exercise
concurrent dry runs.  It is not a queue, budget or admission authority and is
never a substitute for the host-owned reservation path.
"""
from __future__ import annotations

import math
import threading
import uuid
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Any, Sequence

from .distributed_policy import DistributedPolicy, HostRoleConfig, TaskKindPolicy
from .host_inventory import ActiveTask, HostInventory, Reservation


class PlacementStatus(StrEnum):
    SELECTED = "selected"
    BLOCKED = "blocked"


_GIB = 1024 ** 3


def check_external_parents(
    demand: dict[str, Any], hosts: list[dict[str, Any]], task_ids: list[str],
    now_epoch: int, max_age_seconds: int,
) -> None:
    """An active external parent is a measured load, never a fleet slot."""
    bindings = demand.get("external_parent_bindings", {})
    by_host = {host["host_id"]: host for host in hosts}
    seen = set()
    for row in demand["active_tasks"]:
        if (not isinstance(row, dict) or not isinstance(row.get("host_id"), str)
                or row["host_id"] not in by_host or row.get("task_id") not in task_ids
                or row["task_id"] in seen or not isinstance(bindings, dict)
                or not isinstance(bindings.get(row["task_id"]), dict)
                or any(type(row.get(k)) is not int or row[k] <= 0 for k in
                       ("cpu_cores", "memory_bytes", "disk_bytes", "inodes"))):
            raise ValueError("bundle_external_parent_invalid")
        seen.add(row["task_id"])
        host = by_host[row["host_id"]]
        binding = bindings[row["task_id"]]
        stamp = binding.get("observed_at_epoch")
        disks = [disk for disk in host.get("disks", []) if disk.get("mount") == row.get("mount")]
        if (type(stamp) is not int or not -30 <= now_epoch - stamp <= min(300, max_age_seconds)
                or host.get("health") != "healthy" or host.get("trust") != "trusted"
                or binding.get("machine_id") != host.get("machine_id") or len(disks) != 1
                or any(type(binding.get(k)) is not int or binding[k] != disks[0].get(k)
                       for k in ("device", "fsid"))):
            raise ValueError("bundle_external_parent_unverified")
    if not isinstance(bindings, dict) or set(bindings) != seen:
        raise ValueError("bundle_external_parent_invalid")


def unavailable_peers(
    bundle: dict[str, Any], policy: DistributedPolicy, now_epoch: int, max_age_seconds: int,
) -> tuple[str, ...]:
    """Validate an opt-in, partial observation for independent planning only.

    Only attributed worker transport failures are isolatable. A missing
    controller, unknown demand or mismatched peer identity is a global error.
    Both producer and consumer check the evidence against their own clocks.
    """
    missing = set()
    for item in bundle["collection_errors"]:
        if not isinstance(item, dict) or item.get("error") not in (
            "remote_probe_timeout", "remote_probe_unreachable",
        ):
            raise ValueError("bundle_has_collection_errors")
        peer = item.get("host_id")
        if (not isinstance(peer, str) or peer not in policy.hosts or peer in missing
                or policy.control_plane_role in policy.hosts[peer].roles):
            raise ValueError("bundle_invalid_unavailable_peer")
        missing.add(peer)
    fleet = any(
        isinstance(entry, dict) and entry.get("kind") == "fleet"
        for host in bundle["hosts"] for entry in host.get("reservations", ())
    )
    demand = bundle.get("demand")
    external = (isinstance(demand, dict) and (
        demand.get("active_tasks") or demand.get("external_parent_bindings")
    )) or any(host.get("active_tasks") for host in bundle["hosts"])
    if not missing and not fleet and not external:
        return ()
    present = {host["host_id"] for host in bundle["hosts"]}
    if not present or present != set(policy.hosts) - missing:
        raise ValueError("bundle_host_set_does_not_match_policy")
    if (not isinstance(demand, dict) or demand.get("active_tasks_known") is not True
            or demand.get("reservations_known") is not True
            or demand.get("unassigned_active_tasks") != 0
            or not isinstance(demand.get("active_tasks"), list)):
        raise ValueError("bundle_unknown_peer_demand")
    for key in ("queue", "admission_registry"):
        source = demand.get(key)
        observed = source.get("observed_at_epoch") if isinstance(source, dict) else None
        if type(observed) is not int or not -30 <= now_epoch - observed <= min(300, max_age_seconds):
            raise ValueError(f"bundle_{key}_observation_invalid")
    entries = demand.get("reservations")
    if (not isinstance(entries, list) or demand["admission_registry"].get("entry_count") != len(entries)
            or any(not isinstance(entry, dict) or entry.get("host_id") not in policy.hosts
                   for entry in entries)):
        raise ValueError("bundle_unknown_peer_demand")
    task_ids = demand.get("known_active_task_ids")
    expiry = demand.get("earliest_fleet_expiry")
    if (not isinstance(task_ids, list)
            or any(not isinstance(item, str) or not item for item in task_ids)
            or len(set(task_ids)) != len(task_ids)
            or len(task_ids) != demand["queue"].get("active_count")
            or len(task_ids) != len(demand["active_tasks"]) + sum(row.get("kind") == "fleet" for row in entries)
            or (task_ids and (type(expiry) not in (float, int)
                              or not math.isfinite(expiry) or expiry <= now_epoch))):
        raise ValueError("bundle_unverified_peer_attempts")
    check_external_parents(demand, bundle["hosts"], task_ids, now_epoch, max_age_seconds)
    for host in bundle["hosts"]:
        expected = [entry for entry in entries if entry["host_id"] == host["host_id"]]
        measured = [entry for entry in demand["active_tasks"] if entry["host_id"] == host["host_id"]]
        if (list(host["reservations"]) != expected or list(host["active_tasks"]) != measured
                or host["active_tasks_known"] is not True or host["reservations_known"] is not True
                or host["unassigned_active_tasks"] != 0):
            raise ValueError("bundle_inconsistent_peer_demand")
    return tuple(sorted(missing))


@dataclass(frozen=True)
class PlacementRequest:
    """Workspace/output peak excludes the extra nonlocal input copy.

    required_inodes includes all files for this task, including its inputs.
    """

    task_id: str
    task_kind: str
    required_cpu: int
    required_memory_bytes: int
    required_disk_bytes: int
    required_inodes: int
    data_bytes_to_copy: int = 0
    data_local_host: str | None = None
    data_mount: str | None = None
    requires_data_locality: bool = False

    def __post_init__(self) -> None:
        if not self.task_id or not isinstance(self.task_id, str):
            raise ValueError("task_id_must_be_nonempty_string")
        if not self.task_kind or not isinstance(self.task_kind, str):
            raise ValueError("task_kind_must_be_nonempty_string")
        for name in (
            "required_cpu",
            "required_memory_bytes",
            "required_disk_bytes",
            "required_inodes",
            "data_bytes_to_copy",
        ):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise ValueError(f"{name}_must_be_a_nonnegative_integer")
        if self.data_local_host is not None and (
            not isinstance(self.data_local_host, str)
            or not self.data_local_host
        ):
            raise ValueError("data_local_host_must_be_null_or_nonempty_string")
        if self.data_mount is not None:
            if (
                not isinstance(self.data_mount, str)
                or not self.data_mount.startswith("/")
                or ".." in self.data_mount.split("/")
            ):
                raise ValueError("data_mount_must_be_absolute_without_dotdot")
        if not isinstance(self.requires_data_locality, bool):
            raise ValueError("requires_data_locality_must_be_boolean")

    def disk_peak_bytes(self, host_id: str) -> int:
        return self.required_disk_bytes + (
            0 if self.data_local_host == host_id else self.data_bytes_to_copy
        )


@dataclass(frozen=True)
class ReservationPlan:
    host_id: str
    mount: str | None
    cpu_cores: int
    memory_bytes: int
    disk_bytes: int
    inodes: int


@dataclass(frozen=True)
class HostCandidate:
    host_id: str
    preference_rank: int
    data_local: bool
    data_cost_microusd: int
    selected_disk: str
    disk_headroom_bytes: int
    inode_headroom: int | None
    cpu_headroom: int
    memory_headroom_bytes: int
    selection_reasons: tuple[str, ...]


@dataclass(frozen=True)
class BlockedHost:
    host_id: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class PlacementDecision:
    task_id: str
    task_kind: str
    status: PlacementStatus
    selected_host_id: str | None
    selected_disk: str | None
    reservation_plan: ReservationPlan | None
    candidates: tuple[HostCandidate, ...]
    blocked_hosts: tuple[BlockedHost, ...]
    reasons: tuple[str, ...]
    selection_reasons: tuple[str, ...]
    measurement_id: str | None
    measurement_age_seconds: int | None
    dry_run: bool = True
    admission_required: bool = True
    recheck_before_reservation: bool = True

    def __post_init__(self) -> None:
        if self.dry_run is not True:
            raise ValueError("placement_is_dry_run_only")
        if self.admission_required is not True:
            raise ValueError("admission_is_always_required")
        if self.status is PlacementStatus.SELECTED:
            if (
                self.selected_host_id is None
                or self.selected_disk is None
                or self.reservation_plan is None
                or self.measurement_id is None
            ):
                raise ValueError("selected_decision_is_incomplete")
            if not any(item.host_id == self.selected_host_id for item in self.candidates):
                raise ValueError("selected_host_missing_from_candidates")
            if self.reservation_plan.host_id != self.selected_host_id:
                raise ValueError("reservation_plan_host_mismatch")
            if self.reservation_plan.mount != self.selected_disk:
                raise ValueError("reservation_plan_mount_mismatch")
        elif self.status is PlacementStatus.BLOCKED:
            if self.selected_host_id is not None or self.selected_disk is not None:
                raise ValueError("blocked_decision_must_not_select_a_host")
            if not self.reasons:
                raise ValueError("blocked_decision_requires_reasons")
        else:
            raise ValueError("unknown_placement_status")


def _preference_rank(host: HostInventory, preferred: tuple[str, ...]) -> int:
    ranks = [preferred.index(role) for role in host.roles if role in preferred]
    return min(ranks) if ranks else len(preferred)


def _mount_for_path(host: HostInventory, path: str) -> str | None:
    return max(
        (disk.mount for disk in host.disks
         if path == disk.mount or path.startswith(disk.mount.rstrip("/") + "/")),
        key=len,
        default=None,
    )


def _disk_choice(
    host: HostInventory,
    request: PlacementRequest,
    policy: DistributedPolicy,
    task_kind: TaskKindPolicy,
) -> tuple[str | None, int | None, int | None, str | None]:
    """Return (mount, disk_headroom, inode_headroom, blocked_reason)."""
    required_disk = request.disk_peak_bytes(host.host_id)
    mount = task_kind.required_mount or request.data_mount
    if mount is not None:
        disk = host.disk(mount)
        if disk is None:
            return None, None, None, "data_mount_unavailable"
        if task_kind.required_mount:
            # A policy pin cannot be overridden by the request, an unmounted
            # parent directory, a bind alias of /, or a nested mount.
            config = policy.host(host.host_id)
            if (request.data_mount not in (None, mount) or config is None
                    or not task_kind.required_writable_paths
                    or any(path not in config.writable_probe_paths
                           or _mount_for_path(host, path) != mount
                           for path in task_kind.required_writable_paths)
                    or (mount != "/" and (host.filesystem_key("/") is None
                        or host.filesystem_key(mount) == host.filesystem_key("/")))):
                return None, None, None, "required_mount_mismatch"
        headroom = host.disk_headroom(disk.mount)
        if headroom is None:
            return None, None, None, "data_mount_unavailable"
        if headroom < required_disk:
            return None, None, None, "insufficient_disk"
        inode_headroom = host.inode_available(disk.mount)
        if inode_headroom is None:
            return None, None, None, "inodes_unknown"
        # The policy reserve is held back from every host's inode pool so a
        # dry run cannot recommend a filesystem whose unreserved inodes are
        # already promised to other work or to the operator.
        inode_headroom -= policy.inode_reserve
        if inode_headroom < request.required_inodes:
            return None, None, None, "insufficient_inodes"
        return disk.mount, headroom, inode_headroom, None

    # An inventory may cover more paths than this host's approved policy.
    # Only count filesystems reached through an approved positive probe.
    config = policy.host(host.host_id)
    writable_mounts = {
        _mount_for_path(host, path.path)
        for path in host.writable
        if path.writable and config is not None and path.path in config.writable_probe_paths
    }
    eligible_disks = tuple(disk for disk in host.disks if disk.mount in writable_mounts)
    if not eligible_disks:
        return None, None, None, "no_writable_disk"
    best: tuple[tuple[int, str], str, int, int] | None = None
    for disk in eligible_disks:
        headroom = host.disk_headroom(disk.mount)
        if headroom is None:
            continue
        if headroom < required_disk:
            continue
        inode_headroom = host.inode_available(disk.mount)
        if inode_headroom is None:
            continue
        inode_headroom -= policy.inode_reserve
        if inode_headroom < request.required_inodes:
            continue
        candidate = ((headroom, disk.mount), disk.mount, headroom, inode_headroom)
        if best is None or candidate[0] > best[0]:
            best = candidate
    if best is not None:
        return best[1], best[2], best[3], None

    if all(
        (headroom := host.disk_headroom(disk.mount)) is None
        or headroom < required_disk
        for disk in eligible_disks
    ):
        return None, None, None, "insufficient_disk"
    return None, None, None, "insufficient_inodes"


def _host_blockers(
    host: HostInventory,
    request: PlacementRequest,
    policy: DistributedPolicy,
    task_kind: TaskKindPolicy,
    now_epoch: int,
    max_age_seconds: int,
    *,
    skew_seconds: int,
) -> tuple[str, ...]:
    reasons: list[str] = []
    if not host.is_fresh(now_epoch, max_age_seconds, skew_seconds=skew_seconds):
        reasons.append("stale_inventory")
    if host.trust != "trusted":
        reasons.append("untrusted_inventory")
    if host.health != "healthy":
        reasons.append("host_degraded")
    if not host.network_known:
        reasons.append("network_unknown")
    if not host.active_tasks_known or not host.reservations_known:
        reasons.append("demand_unknown")
    if host.unassigned_active_tasks > 0:
        reasons.append("unassigned_active_demand")
    if host.policy_sha256 is not None and host.policy_sha256 != policy.sha256:
        reasons.append("host_policy_hash_mismatch")
    if any(disk.device is None or disk.fsid is None for disk in host.disks) or any(
        item.mount is not None and host.filesystem_key(item.mount) is None
        for item in host.active_tasks + host.reservations
    ):
        reasons.append("filesystem_identity_unknown")
    host_config = policy.host(host.host_id)
    if host_config is None:
        reasons.append("host_policy_missing")
        if request.task_kind not in host.allowed_task_kinds:
            reasons.append("task_kind_not_allowed")
        if not set(task_kind.allowed_roles) & set(host.roles):
            reasons.append("role_not_allowed")
        if (
            not policy.allow_control_plane_execution
            and policy.control_plane_role in host.roles
        ):
            reasons.append("control_plane_not_for_execution")
    else:
        # The inventory is a separate snapshot.  When it does not carry a
        # binding policy hash, the engine still must not let inventory roles,
        # allowed task kinds, or planning reserve authorize work that the
        # configured host policy does not allow.
        if host.hostname != host_config.hostname:
            reasons.append("host_policy_hostname_mismatch")
        if set(host.roles) != set(host_config.roles):
            reasons.append("host_policy_role_mismatch")
        if set(host.allowed_task_kinds) != set(host_config.allowed_task_kinds):
            reasons.append("host_policy_task_kind_mismatch")
        if host.planning_reserve_bytes != host_config.planning_reserve_bytes:
            reasons.append("host_policy_planning_reserve_mismatch")
        if request.task_kind not in host_config.allowed_task_kinds:
            reasons.append("task_kind_not_allowed")
        if not set(task_kind.allowed_roles) & set(host_config.roles):
            reasons.append("role_not_allowed")
        if (
            not policy.allow_control_plane_execution
            and policy.control_plane_role in host_config.roles
        ):
            reasons.append("control_plane_not_for_execution")
    required_paths = task_kind.required_writable_paths
    if request.data_mount is not None and task_kind.required_mount is None:
        required_paths += (request.data_mount,)
    for path in dict.fromkeys(required_paths):
        if not host.is_writable(path):
            reasons.append(f"writable_storage_unavailable:{path}")
        elif host_config is not None and path not in host_config.writable_probe_paths:
            reasons.append(f"writable_storage_not_configured:{path}")
    if host.cpu_available() - policy.cpu_reserve < request.required_cpu:
        reasons.append("insufficient_cpu")
    if host.memory_available_bytes() - policy.memory_reserve_bytes < request.required_memory_bytes:
        reasons.append("insufficient_memory")
    return tuple(reasons)


def _data_plan(
    host: HostInventory,
    request: PlacementRequest,
    policy: DistributedPolicy,
    task_kind: TaskKindPolicy,
) -> tuple[bool, int, str | None]:
    data_local = request.data_local_host == host.host_id
    locality_required = request.requires_data_locality or task_kind.requires_data_locality
    if locality_required and not data_local:
        return False, 0, "data_locality_required"
    if data_local:
        return True, 0, None
    if request.data_bytes_to_copy > policy.max_data_transfer_bytes:
        return False, 0, "data_transfer_limit_exceeded"
    host_config = policy.host(host.host_id)
    assert host_config is not None
    gib = (request.data_bytes_to_copy + _GIB - 1) // _GIB
    # The first value is "this host holds the data locally", not merely
    # "this host is admissible"; callers use it for locality tie-breaking.
    return False, gib * host_config.data_cost_microusd_per_gib, None


def select_host(
    hosts: Sequence[HostInventory],
    request: PlacementRequest,
    policy: DistributedPolicy,
    now_epoch: int,
    max_age_seconds: int,
    *,
    skew_seconds: int = 30,
) -> PlacementDecision:
    """Select one host for a proposed task without changing any state."""
    hosts = tuple(hosts)
    if not hosts:
        return PlacementDecision(
            task_id=request.task_id,
            task_kind=request.task_kind,
            status=PlacementStatus.BLOCKED,
            selected_host_id=None,
            selected_disk=None,
            reservation_plan=None,
            candidates=(),
            blocked_hosts=(),
            reasons=("no_hosts",),
            selection_reasons=(),
            measurement_id=None,
            measurement_age_seconds=None,
        )
    duplicate_id = len({host.host_id for host in hosts}) != len(hosts)
    if duplicate_id or len({host.machine_id for host in hosts}) != len(hosts):
        return PlacementDecision(
            task_id=request.task_id,
            task_kind=request.task_kind,
            status=PlacementStatus.BLOCKED,
            selected_host_id=None,
            selected_disk=None,
            reservation_plan=None,
            candidates=(),
            blocked_hosts=(),
            reasons=("duplicate_host_ids" if duplicate_id else "duplicate_machine_ids",),
            selection_reasons=(),
            measurement_id=None,
            measurement_age_seconds=None,
        )
    task_kind = policy.task_kind(request.task_kind)
    if task_kind is None:
        return PlacementDecision(
            task_id=request.task_id,
            task_kind=request.task_kind,
            status=PlacementStatus.BLOCKED,
            selected_host_id=None,
            selected_disk=None,
            reservation_plan=None,
            candidates=(),
            blocked_hosts=(),
            reasons=("unknown_task_kind",),
            selection_reasons=(),
            measurement_id=None,
            measurement_age_seconds=None,
        )

    candidates: list[HostCandidate] = []
    blocked: list[BlockedHost] = []
    for host in hosts:
        blockers = list(_host_blockers(
            host, request, policy, task_kind, now_epoch, max_age_seconds,
            skew_seconds=skew_seconds,
        ))
        mount, disk_headroom, inode_headroom, disk_reason = _disk_choice(
            host, request, policy, task_kind
        )
        if disk_reason is not None:
            blockers.append(disk_reason)
        if blockers:
            blocked.append(BlockedHost(host.host_id, tuple(blockers)))
            continue
        assert mount is not None and disk_headroom is not None and inode_headroom is not None
        disk_headroom -= request.disk_peak_bytes(host.host_id)
        inode_headroom -= request.required_inodes
        data_local, data_cost, data_reason = _data_plan(
            host, request, policy, task_kind
        )
        if data_reason is not None:
            blocked.append(BlockedHost(host.host_id, (data_reason,)))
            continue
        preference_rank = _preference_rank(host, task_kind.preferred_roles)
        reasons = [
            f"preferred_role:{task_kind.preferred_roles[preference_rank]}"
            if preference_rank < len(task_kind.preferred_roles)
            else "fallback_role",
            f"data_local:{str(data_local).lower()}",
            f"disk_headroom_bytes:{disk_headroom}",
            f"inode_headroom:{inode_headroom}",
            f"cpu_headroom:{host.cpu_available() - policy.cpu_reserve - request.required_cpu}",
            f"memory_headroom_bytes:"
            f"{host.memory_available_bytes() - policy.memory_reserve_bytes - request.required_memory_bytes}",
        ]
        candidates.append(
            HostCandidate(
                host_id=host.host_id,
                preference_rank=preference_rank,
                data_local=data_local,
                data_cost_microusd=data_cost,
                selected_disk=mount,
                disk_headroom_bytes=disk_headroom,
                inode_headroom=inode_headroom,
                cpu_headroom=host.cpu_available() - policy.cpu_reserve - request.required_cpu,
                memory_headroom_bytes=(
                    host.memory_available_bytes()
                    - policy.memory_reserve_bytes
                    - request.required_memory_bytes
                ),
                selection_reasons=tuple(reasons),
            )
        )

    if not candidates:
        return PlacementDecision(
            task_id=request.task_id,
            task_kind=request.task_kind,
            status=PlacementStatus.BLOCKED,
            selected_host_id=None,
            selected_disk=None,
            reservation_plan=None,
            candidates=(),
            blocked_hosts=tuple(blocked),
            reasons=("no_eligible_host",),
            selection_reasons=(),
            measurement_id=None,
            measurement_age_seconds=None,
        )

    candidates.sort(
        key=lambda item: (
            item.preference_rank,
            0 if item.data_local else 1,
            item.data_cost_microusd,
            -item.disk_headroom_bytes,
            item.host_id,
        )
    )
    selected = candidates[0]
    selected_host = next(host for host in hosts if host.host_id == selected.host_id)
    assert selected_host is not None
    return PlacementDecision(
        task_id=request.task_id,
        task_kind=request.task_kind,
        status=PlacementStatus.SELECTED,
        selected_host_id=selected.host_id,
        selected_disk=selected.selected_disk,
        reservation_plan=ReservationPlan(
            host_id=selected.host_id,
            mount=selected.selected_disk,
            cpu_cores=request.required_cpu,
            memory_bytes=request.required_memory_bytes,
            disk_bytes=request.disk_peak_bytes(selected.host_id),
            inodes=request.required_inodes,
        ),
        candidates=tuple(candidates),
        blocked_hosts=tuple(blocked),
        reasons=("selected",),
        selection_reasons=selected.selection_reasons,
        measurement_id=selected_host.measurement_id,
        measurement_age_seconds=now_epoch - selected_host.collected_at_epoch,
    )


class DryRunReservationLedger:
    """In-memory, non-authoritative reservations for concurrent dry runs.

    The lock makes check-and-append atomic so two concurrent dry runs cannot
    both consume the same capacity.  Nothing is written to disk, the scheduler,
    the budget authority or a queue.  A caller that needs a real reservation
    must still use the existing host-owned admission path.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._reservations: list[Reservation] = []

    def try_place(
        self,
        hosts: Sequence[HostInventory],
        request: PlacementRequest,
        policy: DistributedPolicy,
        now_epoch: int,
        max_age_seconds: int,
        *,
        skew_seconds: int = 30,
    ) -> PlacementDecision:
        with self._lock:
            updated = tuple(
                replace(
                    host,
                    reservations=host.reservations
                    + tuple(
                        reservation
                        for reservation in self._reservations
                        if reservation.host_id == host.host_id
                    ),
                )
                for host in hosts
            )
            decision = select_host(
                updated,
                request,
                policy,
                now_epoch,
                max_age_seconds,
                skew_seconds=skew_seconds,
            )
            if decision.status is not PlacementStatus.SELECTED or decision.reservation_plan is None:
                return decision
            plan = decision.reservation_plan
            self._reservations.append(
                Reservation(
                    reservation_id=f"dry-run-{uuid.uuid4().hex}",
                    host_id=plan.host_id,
                    mount=plan.mount,
                    cpu_cores=plan.cpu_cores,
                    memory_bytes=plan.memory_bytes,
                    disk_bytes=plan.disk_bytes,
                    inodes=plan.inodes,
                    kind="dry_run",
                )
            )
            return decision

    def reservations(self) -> tuple[Reservation, ...]:
        with self._lock:
            return tuple(self._reservations)

    def release(self, reservation_id: str) -> bool:
        with self._lock:
            before = len(self._reservations)
            self._reservations = [
                item for item in self._reservations if item.reservation_id != reservation_id
            ]
            return len(self._reservations) != before

    def last_reservation(self) -> Reservation | None:
        with self._lock:
            return self._reservations[-1] if self._reservations else None
