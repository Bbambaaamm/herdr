"""Host-side composition of #283 placement with the existing admission registry.

No worker can provide AdmissionInputs. The protected caller supplies fresh
measurements and verifies the exact grant, sandbox, quotas, capabilities and
recovery evidence. A reservation by itself never launches a command.
"""
from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, replace
from typing import Protocol

from .admission import ResourceUsage
from .distributed_policy import DistributedPolicy
from .host_inventory import HostInventory, Reservation
from .placement import PlacementRequest, PlacementStatus, select_host


class FleetBlocked(RuntimeError):
    """This attempt cannot acquire or retire resources under current evidence."""


@dataclass(frozen=True)
class AdmissionInputs:
    inventory: HostInventory
    usage: ResourceUsage
    quota_bytes: int
    quota_inodes: int
    memory_headroom: int


class FleetAuthority(Protocol):
    """Trusted host hooks. No network or permissive default implementation."""

    def observe(self, holds: tuple[dict, ...]) -> tuple[AdmissionInputs, ...]:
        """Report fresh non-registry demand. Use only the supplied locked
        snapshot for reconciliation, never recursively open the registry.
        Bound each probe."""
        ...

    def authorize(self, assignment: dict, sample: AdmissionInputs) -> bool:
        """Check current fence, grant, task demand, policy, isolation and canary."""
        ...

    def exited_and_settled(self, assignment: dict, receipt: object) -> bool:
        """Validate terminal result, exit, cleanup, owner and budget settlement."""
        ...


@dataclass(frozen=True)
class FleetAdmission:
    policy: DistributedPolicy
    authority: FleetAuthority
    max_age_seconds: int

    def _candidate(self, request, held, now):
        samples = tuple(self.authority.observe(tuple(dict(e) for e in held)))
        if not all(isinstance(s, AdmissionInputs) for s in samples):
            raise FleetBlocked("invalid_host_evidence")
        if len({s.inventory.host_id for s in samples}) != len(samples):
            raise FleetBlocked("duplicate_host_identity")
        if len({s.inventory.machine_id for s in samples}) != len(samples):
            raise FleetBlocked("duplicate_machine_identity")
        usable = []
        for sample in samples:
            host = sample.inventory
            cfg = self.policy.host(host.host_id)
            if (cfg is None or host.hostname != cfg.hostname
                    or self.policy.control_plane_role in host.roles
                    or host.policy_sha256 != self.policy.sha256
                    or not host.is_selection_eligible()
                    or any(type(v) is not int or v < 0 for v in (
                        sample.quota_bytes, sample.quota_inodes, sample.memory_headroom))):
                continue
            # Observers supply non-registry load. Include every durable hold
            # from this locked registry exactly once, even after lease expiry.
            selected = [e for e in held if e["host_id"] == host.host_id]
            if any(e["machine_id"] != host.machine_id
                   or e["policy_sha256"] != self.policy.sha256
                   or host.filesystem_key(e["mount"]) != (e["device"], e["fsid"])
                   for e in selected):
                continue
            extra = tuple(Reservation(**{k: e[k] for k in Reservation.__dataclass_fields__})
                          for e in selected)
            # An exact observer copy is accounted once. A mismatch is unsafe.
            existing = {r.reservation_id: r for r in host.reservations}
            if (len(existing) != len(host.reservations)
                    or any(existing.get(r.reservation_id, r) != r for r in extra)):
                continue
            existing.update({r.reservation_id: r for r in extra})
            usable.append(replace(host, reservations=tuple(existing.values())))
        decision = select_host(usable, request, self.policy, int(now()),
                               self.max_age_seconds, skew_seconds=0)
        if decision.status is not PlacementStatus.SELECTED:
            reasons = [f"{h.host_id}={','.join(h.reasons)}" for h in decision.blocked_hosts]
            raise FleetBlocked("fleet_unavailable " + " ".join(reasons or decision.reasons))
        plan = decision.reservation_plan
        sample = next(s for s in samples if s.inventory.host_id == plan.host_id)
        host = next(h for h in usable if h.host_id == plan.host_id)
        fs = host.filesystem_key(plan.mount)
        if fs is None:
            raise FleetBlocked("filesystem_identity_unknown")
        if (sample.quota_bytes < plan.disk_bytes + host.disk_occupied(plan.mount)
                or sample.quota_inodes < plan.inodes + host.inodes_occupied(plan.mount)
                or min(sample.memory_headroom, host.memory.available_bytes)
                < plan.memory_bytes + host.memory_occupied() + self.policy.memory_reserve_bytes):
            raise FleetBlocked("effective_quota_or_cgroup_exhausted")
        return sample, {**asdict(plan), "machine_id": host.machine_id,
                        "device": fs[0], "fsid": fs[1], "policy_sha256": self.policy.sha256}

    def bind(self, request: PlacementRequest, attempt: dict, entries, now):
        if (not isinstance(request, PlacementRequest) or request.task_id != attempt["task_id"]
                or min(request.required_cpu, request.required_memory_bytes,
                       request.required_disk_bytes, request.required_inodes) <= 0):
            raise FleetBlocked("invalid_or_missing_task_demand")
        if (type(self.max_age_seconds) is not int or self.max_age_seconds <= 0
                or not math.isfinite(attempt["lease_until"]) or now() >= attempt["lease_until"]):
            raise FleetBlocked("invalid_freshness_or_lease")
        if any(e.get("kind") != "fleet" for e in entries):
            raise FleetBlocked("unattributed_legacy_demand")
        if any(e["task_id"] == request.task_id or e["agent_id"] == attempt["agent_id"]
               or e["run_token"] == attempt["run_token"] for e in entries):
            raise FleetBlocked("attempt_already_reserved")
        _, initial = self._candidate(request, entries, now)
        sample, confirmed = self._candidate(request, entries, now)
        if initial != confirmed:
            raise FleetBlocked("placement_changed")
        row = {**attempt, **confirmed, "kind": "fleet", "task_kind": request.task_kind,
               "measurement_id": sample.inventory.measurement_id,
               "measured_at_epoch": sample.inventory.collected_at_epoch,
               "request_sha256": hashlib.sha256(json.dumps(
                   asdict(request), sort_keys=True, separators=(",", ":")).encode()).hexdigest()}
        row["reservation_id"] = reservation_id(row)
        if self.authority.authorize(dict(row), sample) is not True:
            raise FleetBlocked("host_authorization_missing")
        if (now() >= row["lease_until"] or not sample.inventory.is_fresh(
                int(now()), self.max_age_seconds, skew_seconds=0)):
            raise FleetBlocked("expired_at_admission")
        return row, sample.usage


def reservation_id(row):
    raw = {k: v for k, v in row.items() if k != "reservation_id"}
    return hashlib.sha256(json.dumps(raw, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def validate_entry(row):
    """Fail closed on malformed persistent resource claims, including booleans."""
    strings = ("repo", "agent_id", "task_id", "run_token", "machine_id", "task_kind",
               "host_id", "policy_sha256", "measurement_id", "mount", "request_sha256")
    if (row.get("kind") != "fleet" or any(not isinstance(row.get(k), str)
                                         or not row[k] for k in strings)
            or not row["mount"].startswith("/") or ".." in row["mount"].split("/")
            or any(type(row.get(k)) is not int or row[k] < 1 for k in
                   ("fencing_token", "cpu_cores", "memory_bytes", "disk_bytes", "inodes"))
            or any(type(row.get(k)) is not int or row[k] < 0 for k in
                   ("measured_at_epoch", "device", "fsid"))
            or type(row.get("lease_until")) not in (int, float)
            or not math.isfinite(row["lease_until"])
            or row.get("reservation_id") != reservation_id(row)):
        raise FleetBlocked("invalid_fleet_reservation")
