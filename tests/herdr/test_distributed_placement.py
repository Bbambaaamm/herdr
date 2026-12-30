"""Contract tests for fail-closed dry-run placement and its in-memory ledger."""
from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from herdr.distributed_policy import load_distributed_policy
from herdr.host_inventory import HostInventory, inventory_from_mapping
from herdr.placement import (
    DryRunReservationLedger,
    PlacementDecision,
    PlacementRequest,
    PlacementStatus,
    select_host,
)

NOW = 2_000_000_000
GIB = 1024**3


def _timestamp(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _host_config(
    host_id: str,
    *,
    roles: tuple[str, ...],
    allowed_task_kinds: tuple[str, ...],
    planning_reserve_bytes: int = 0,
    data_cost_microusd_per_gib: int = 0,
    writable_probe_paths: tuple[str, ...] = ("/data",),
) -> dict:
    return {
        "hostname": f"{host_id}-01",
        "roles": list(roles),
        "allowed_task_kinds": list(allowed_task_kinds),
        "planning_reserve_bytes": planning_reserve_bytes,
        "writable_probe_paths": list(writable_probe_paths),
        "data_cost_microusd_per_gib": data_cost_microusd_per_gib,
    }


def _policy(
    hosts: dict[str, dict] | None = None,
    task_kinds: dict[str, dict] | None = None,
    *,
    memory_reserve_bytes: int = 0,
    cpu_reserve: int = 0,
    inode_reserve: int = 0,
    max_data_transfer_bytes: int = 0,
    allow_control_plane_execution: bool = False,
) -> dict:
    return {
        "schema_version": "herdr-distributed-policy-1",
        "control_plane_role": "control_plane",
        "hosts": hosts
        or {
            "worker": _host_config(
                "worker",
                roles=("execution",),
                allowed_task_kinds=("test",),
            )
        },
        "task_kinds": task_kinds
        or {
            "test": {
                "preferred_roles": ["execution"],
                "allowed_roles": ["execution"],
                "required_writable_paths": ["/data"],
                "requires_data_locality": False,
            }
        },
        "memory_reserve_bytes": memory_reserve_bytes,
        "cpu_reserve": cpu_reserve,
        "inode_reserve": inode_reserve,
        "max_data_transfer_bytes": max_data_transfer_bytes,
        "allow_control_plane_execution": allow_control_plane_execution,
    }


def _write_policy(tmp_path: Path, data: dict) -> Path:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    return path


def _inventory(
    host_id: str = "worker",
    *,
    hostname: str | None = None,
    roles: tuple[str, ...] = ("execution",),
    allowed_task_kinds: tuple[str, ...] = ("test",),
    logical_cores: int = 8,
    available_memory: int = 8 * GIB,
    available_disk: int = 80 * GIB,
    inodes_free: int = 900_000,
    planning_reserve_bytes: int = 0,
    writable: bool = True,
    writable_paths: tuple[str, ...] = ("/data",),
    active_tasks: tuple[dict, ...] = (),
    reservations: tuple[dict, ...] = (),
    trust: str = "trusted",
    health: str = "healthy",
    network_known: bool = True,
    active_tasks_known: bool = True,
    reservations_known: bool = True,
    unassigned_active_tasks: int = 0,
    disks: tuple[dict, ...] | None = None,
    now: int = NOW,
    collected_at_epoch: int | None = None,
) -> HostInventory:
    data = {
        "schema_version": "herdr-distributed-inventory-1",
        "host_id": host_id,
        "hostname": hostname or f"{host_id}-01",
        "machine_id": f"machine-{host_id}",
        "collected_at": _timestamp(now),
        "collected_at_epoch": collected_at_epoch if collected_at_epoch is not None else now,
        "source": "local",
        "trust": trust,
        "health": health,
        "roles": list(roles),
        "allowed_task_kinds": list(allowed_task_kinds),
        "cpu": {
            "logical_cores": logical_cores,
            "model": "test-cpu",
            "load1": 0.0,
            "load5": 0.0,
            "load15": 0.0,
        },
        "memory": {
            "total_bytes": max(available_memory, 16 * GIB),
            "available_bytes": available_memory,
            "free_bytes": available_memory // 2,
            "buffers_cache_bytes": available_memory // 4,
            "swap_total_bytes": 0,
            "swap_free_bytes": 0,
        },
        "disks": list(disks)
        if disks is not None
        else [
            {
                "mount": "/data",
                "source": "/dev/sda1",
                "fstype": "ext4",
                "total_bytes": 100 * GIB,
                "used_bytes": 10 * GIB,
                "available_bytes": available_disk,
                "inodes_total": 1_000_000,
                "inodes_used": 100_000,
                "inodes_free": inodes_free,
                "inode_known": True,
            }
        ],
        "writable": [
            {"path": path, "writable": writable} for path in writable_paths
        ],
        "ipv4": ["192.0.2.10"],
        "network_known": network_known,
        "active_tasks": list(active_tasks),
        "reservations": list(reservations),
        "active_tasks_known": active_tasks_known,
        "reservations_known": reservations_known,
        "unassigned_active_tasks": unassigned_active_tasks,
        "measurement_id": "b" * 64,
        "planning_reserve_bytes": planning_reserve_bytes,
        "errors": [],
        "warnings": [],
    }
    for index, disk in enumerate(data["disks"]):
        disk.setdefault("device", 9000 + index)
        disk.setdefault("fsid", 8000 + index)
    return inventory_from_mapping(data)


def _request(**overrides) -> PlacementRequest:
    values = {
        "task_id": "task-1",
        "task_kind": "test",
        "required_cpu": 1,
        "required_memory_bytes": 1 * GIB,
        "required_disk_bytes": 10 * GIB,
        "required_inodes": 1000,
    }
    values.update(overrides)
    return PlacementRequest(**values)


def _select(
    tmp_path: Path,
    hosts: list[HostInventory],
    request: PlacementRequest | None = None,
    *,
    policy_hosts: dict[str, dict] | None = None,
    data_costs: dict[str, int] | None = None,
    **policy_kwargs,
):
    if policy_hosts is None:
        policy_hosts = {
            host.host_id: _host_config(
                host.host_id,
                roles=tuple(host.roles),
                allowed_task_kinds=tuple(host.allowed_task_kinds),
                planning_reserve_bytes=host.planning_reserve_bytes,
                data_cost_microusd_per_gib=(data_costs or {}).get(host.host_id, 0),
            )
            for host in hosts
        }
    policy = load_distributed_policy(
        _write_policy(tmp_path, _policy(hosts=policy_hosts, **policy_kwargs))
    )
    return select_host(
        hosts,
        request or _request(),
        policy,
        now_epoch=NOW,
        max_age_seconds=300,
    )


def test_selects_preferred_role_before_more_headroom(tmp_path):
    preferred = _inventory("preferred", roles=("execution",))
    fallback = _inventory(
        "fallback",
        roles=("dev",),
        available_disk=1 * GIB,
        inodes_free=100_000,
    )
    policy = _policy(
        hosts={
            "preferred": _host_config(
                "preferred",
                roles=("execution",),
                allowed_task_kinds=("test",),
            ),
            "fallback": _host_config(
                "fallback",
                roles=("dev",),
                allowed_task_kinds=("test",),
            ),
        },
        task_kinds={
            "test": {
                "preferred_roles": ["execution", "dev"],
                "allowed_roles": ["execution", "dev"],
                "required_writable_paths": ["/data"],
                "requires_data_locality": False,
            }
        },
    )
    policy_path = _write_policy(tmp_path, policy)
    decision = select_host(
        [fallback, preferred],
        _request(),
        load_distributed_policy(policy_path),
        now_epoch=NOW,
        max_age_seconds=300,
    )
    assert decision.status is PlacementStatus.SELECTED
    assert decision.selected_host_id == "preferred"


def test_worker01_prefers_dev_tasks_and_worker02_prefers_storage_tasks(tmp_path):
    # Offline fixture for the Worker01=development / Worker02=storage split.
    # Both hosts are eligible for the dev task, but the preferred role order must
    # keep dev on Worker01 even when the storage host has more headroom.
    worker01 = _inventory(
        "worker01",
        roles=("dev", "execution"),
        allowed_task_kinds=("dev", "storage"),
        writable_paths=("/data", "/srv/herdr-data"),
        available_disk=60 * GIB,
    )
    worker02 = _inventory(
        "worker02",
        roles=("storage", "execution"),
        allowed_task_kinds=("dev", "storage"),
        writable_paths=("/data", "/srv/herdr-data"),
        available_disk=90 * GIB,
    )
    policy = _policy(
        hosts={
            "worker01": _host_config(
                "worker01",
                roles=("dev", "execution"),
                allowed_task_kinds=("dev", "storage"),
                writable_probe_paths=("/data", "/srv/herdr-data"),
            ),
            "worker02": _host_config(
                "worker02",
                roles=("storage", "execution"),
                allowed_task_kinds=("dev", "storage"),
                writable_probe_paths=("/data", "/srv/herdr-data"),
            ),
        },
        task_kinds={
            "dev": {
                "preferred_roles": ["dev", "execution"],
                "allowed_roles": ["dev", "execution"],
                "required_writable_paths": ["/data"],
                "requires_data_locality": False,
            },
            "storage": {
                "preferred_roles": ["storage"],
                "allowed_roles": ["storage"],
                "required_writable_paths": ["/srv/herdr-data"],
                "requires_data_locality": False,
            },
        },
    )
    policy_path = _write_policy(tmp_path, policy)
    for task_kind, expected in (("dev", "worker01"), ("storage", "worker02")):
        decision = select_host(
            [worker02, worker01],
            _request(task_kind=task_kind),
            load_distributed_policy(policy_path),
            now_epoch=NOW,
            max_age_seconds=300,
        )
        assert decision.status is PlacementStatus.SELECTED
        assert decision.selected_host_id == expected


def test_prefers_data_local_then_cost_then_headroom_then_host_id(tmp_path):
    hosts = [
        _inventory("z-cost", available_disk=50 * GIB),
        _inventory("a-local", available_disk=10 * GIB),
        _inventory("m-headroom", available_disk=90 * GIB),
    ]
    # No locality requirement: lowest transfer cost wins.
    decision = _select(
        tmp_path,
        hosts,
        _request(data_bytes_to_copy=1 * GIB),
        max_data_transfer_bytes=10 * GIB,
        data_costs={"z-cost": 0, "a-local": 0, "m-headroom": 100},
    )
    assert decision.status is PlacementStatus.SELECTED
    assert decision.selected_host_id == "z-cost"

    # Same cost: data locality outranks raw headroom.
    decision = _select(
        tmp_path,
        hosts,
        _request(
            data_bytes_to_copy=1 * GIB,
            data_local_host="a-local",
        ),
        max_data_transfer_bytes=10 * GIB,
    )
    assert decision.selected_host_id == "a-local"

    # Same locality/cost: more headroom wins.
    decision = _select(
        tmp_path,
        hosts,
        _request(
            data_bytes_to_copy=1 * GIB,
            data_local_host="m-headroom",
        ),
        max_data_transfer_bytes=10 * GIB,
    )
    assert decision.selected_host_id == "m-headroom"

    # Exact tie: host id is deterministic.
    tied = [_inventory("z-last"), _inventory("a-first")]
    decision = _select(tmp_path, tied)
    assert decision.selected_host_id == "a-first"


def test_blocks_stale_untrusted_degraded_and_incomplete_demand(tmp_path):
    cases = {
        "stale_inventory": _inventory(now=NOW - 301),
        "untrusted_inventory": _inventory(trust="untrusted"),
        "host_degraded": _inventory(health="degraded"),
        "network_unknown": _inventory(network_known=False),
        "demand_unknown": _inventory(active_tasks_known=False),
        "unassigned_active_demand": _inventory(unassigned_active_tasks=1),
    }
    for expected, host in cases.items():
        decision = _select(tmp_path, [host])
        assert decision.status is PlacementStatus.BLOCKED, expected
        assert decision.selected_host_id is None
        assert expected in decision.blocked_hosts[0].reasons


def test_blocks_missing_policy_host_task_kind_role_writable_and_control_plane(tmp_path):
    missing_policy = _inventory(host_id="other")
    decision = _select(
        tmp_path,
        [missing_policy],
        policy_hosts={
            "unrelated": _host_config(
                "unrelated",
                roles=("execution",),
                allowed_task_kinds=("test",),
            )
        },
    )
    assert decision.status is PlacementStatus.BLOCKED
    assert "host_policy_missing" in decision.blocked_hosts[0].reasons

    wrong_kind = _inventory(allowed_task_kinds=("other",))
    decision = _select(tmp_path, [wrong_kind])
    assert "task_kind_not_allowed" in decision.blocked_hosts[0].reasons

    wrong_role = _inventory(roles=("dev",))
    decision = _select(tmp_path, [wrong_role])
    assert "role_not_allowed" in decision.blocked_hosts[0].reasons

    not_writable = _inventory(writable=False)
    decision = _select(tmp_path, [not_writable])
    assert "writable_storage_unavailable:/data" in decision.blocked_hosts[0].reasons

    control = _inventory(
        "control",
        roles=("execution", "control_plane"),
        allowed_task_kinds=("test",),
    )
    decision = _select(tmp_path, [control])
    assert "control_plane_not_for_execution" in decision.blocked_hosts[0].reasons

    control_allowed = _inventory(
        "control",
        roles=("execution", "control_plane"),
        allowed_task_kinds=("test",),
    )
    decision = _select(
        tmp_path,
        [control_allowed],
        allow_control_plane_execution=True,
    )
    assert decision.status is PlacementStatus.SELECTED
    assert decision.selected_host_id == "control"


def test_blocks_insufficient_cpu_memory_disk_and_inodes(tmp_path):
    cpu = _inventory(logical_cores=1)
    decision = _select(tmp_path, [cpu], _request(required_cpu=2))
    assert "insufficient_cpu" in decision.blocked_hosts[0].reasons

    memory = _inventory(available_memory=512 * 1024**2)
    decision = _select(tmp_path, [memory], _request(required_memory_bytes=1 * GIB))
    assert "insufficient_memory" in decision.blocked_hosts[0].reasons

    disk = _inventory(available_disk=5 * GIB)
    decision = _select(tmp_path, [disk], _request(required_disk_bytes=10 * GIB))
    assert "insufficient_disk" in decision.blocked_hosts[0].reasons

    inodes = _inventory(inodes_free=500)
    decision = _select(tmp_path, [inodes], _request(required_inodes=1000))
    assert "insufficient_inodes" in decision.blocked_hosts[0].reasons


def test_global_reserves_and_per_host_disk_planning_reserve(tmp_path):
    memory = _inventory(available_memory=2 * GIB)
    decision = _select(
        tmp_path,
        [memory],
        _request(required_memory_bytes=1 * GIB),
        memory_reserve_bytes=1 * GIB + 1,
    )
    assert "insufficient_memory" in decision.blocked_hosts[0].reasons

    cpu = _inventory(logical_cores=2)
    decision = _select(
        tmp_path,
        [cpu],
        _request(required_cpu=1),
        cpu_reserve=2,
    )
    assert "insufficient_cpu" in decision.blocked_hosts[0].reasons

    reserved_disk = _inventory(planning_reserve_bytes=80 * GIB)
    decision = _select(tmp_path, [reserved_disk], _request(required_disk_bytes=1 * GIB))
    assert "insufficient_disk" in decision.blocked_hosts[0].reasons


def test_inode_reserve_is_subtracted_from_each_candidate(tmp_path):
    inodes = _inventory(inodes_free=6000)
    decision = _select(
        tmp_path,
        [inodes],
        _request(required_inodes=1001),
        inode_reserve=5000,
    )
    assert decision.status is PlacementStatus.BLOCKED
    assert "insufficient_inodes" in decision.blocked_hosts[0].reasons

    decision = _select(
        tmp_path,
        [inodes],
        _request(required_inodes=1001),
        inode_reserve=4000,
    )
    assert decision.status is PlacementStatus.SELECTED
    assert decision.candidates[0].inode_headroom == 6000 - 4000 - 1001


def test_disk_choice_prefers_largest_headroom_and_respects_data_mount(tmp_path):
    disks = (
        {
            "mount": "/data",
            "source": "/dev/sda1",
            "fstype": "ext4",
            "total_bytes": 20 * GIB,
            "used_bytes": 2 * GIB,
            "available_bytes": 10 * GIB,
            "inodes_total": 100_000,
            "inodes_used": 10_000,
            "inodes_free": 90_000,
            "inode_known": True,
        },
        {
            "mount": "/scratch",
            "source": "/dev/sda2",
            "fstype": "ext4",
            "total_bytes": 200 * GIB,
            "used_bytes": 20 * GIB,
            "available_bytes": 150 * GIB,
            "inodes_total": 1_000_000,
            "inodes_used": 100_000,
            "inodes_free": 900_000,
            "inode_known": True,
        },
    )
    host = _inventory(disks=disks, writable_paths=("/data", "/scratch"))
    approved = {"worker": _host_config(
        "worker", roles=("execution",), allowed_task_kinds=("test",),
        writable_probe_paths=("/data", "/scratch"),
    )}
    decision = _select(tmp_path, [host], policy_hosts=approved)
    assert decision.selected_disk == "/scratch"

    unprobed = _inventory(disks=disks)
    decision = _select(tmp_path, [unprobed], policy_hosts=approved)
    assert decision.selected_disk == "/data"

    decision = _select(tmp_path, [host], _request(data_mount="/data"), policy_hosts=approved)
    assert decision.selected_disk == "/data"

    decision = _select(tmp_path, [host], _request(data_mount="/missing"))
    assert decision.status is PlacementStatus.BLOCKED
    assert "data_mount_unavailable" in decision.blocked_hosts[0].reasons


def test_extra_inventory_path_cannot_authorize_a_disk(tmp_path):
    policy = load_distributed_policy(_write_policy(tmp_path, _policy()))
    host = _inventory(writable_paths=("/data", "/scratch"), available_disk=12 * GIB)
    primary = host.disks[0]
    scratch = replace(primary, mount="/scratch", device=42, fsid=43, available_bytes=60 * GIB)
    host = replace(host, disks=(primary, scratch), policy_sha256=policy.sha256)
    ledger = DryRunReservationLedger()
    assert select_host([host], _request(), policy, NOW, 60).selected_disk == "/data"
    for request in (_request(data_mount="/scratch"), _request(required_disk_bytes=13 * GIB)):
        decision = ledger.try_place([host], request, policy, NOW, 60)
        assert decision.status is PlacementStatus.BLOCKED
    assert ledger.reservations() == ()


def test_required_path_must_be_in_host_probe_policy(tmp_path):
    data = _policy()
    data["task_kinds"]["test"]["required_writable_paths"] = ["/data/work"]
    host = _inventory(writable_paths=("/data", "/data/work"))
    policy = load_distributed_policy(_write_policy(tmp_path, data))
    decision = select_host([host], _request(), policy, NOW, 60)
    assert decision.status is PlacementStatus.BLOCKED
    assert "writable_storage_not_configured:/data/work" in decision.blocked_hosts[0].reasons


@pytest.mark.parametrize("limit", ["quota_bytes", "quota_inodes", "memory_headroom"])
def test_fleet_quota_fallback_before_assignment_only(tmp_path, limit):
    from herdr.admission import ResourceUsage
    from herdr.fleet_admission import AdmissionInputs, FleetAdmission, FleetBlocked

    hosts = {
        name: _host_config(name, roles=("execution",), allowed_task_kinds=("test",))
        for name in ("first", "second")
    }
    policy = load_distributed_policy(_write_policy(tmp_path, _policy(hosts=hosts)))

    def sample(name, free):
        inv = _inventory(name, available_disk=free * GIB)
        return AdmissionInputs(replace(inv, policy_sha256=policy.sha256), ResourceUsage(),
                               free * GIB, 900_000, 8 * GIB)

    class Authority:
        def observe(self, holds):
            return self.inputs

        def authorize(self, assignment, sample):
            return True

    authority = Authority()
    fleet = FleetAdmission(policy, authority, 60)
    first, second = sample("first", 40), sample("second", 30)
    limited = replace(first, **{limit: 1})
    request = _request()
    attempt = dict(task_id=request.task_id, agent_id="agent", run_token="run", repo="a/b",
                   issue="53", fencing_token=1, lease_until=NOW + 90)
    for inputs in ((limited, second), (second, limited)):
        authority.inputs = inputs
        row, _ = fleet.bind(request, attempt, [], lambda: NOW)
        assert row["host_id"] == "second"
    # Even when the first host recovers, rechecking cannot move an existing hold.
    authority.inputs = (first, replace(second, **{limit: 1}))
    with pytest.raises(FleetBlocked, match="effective_quota_or_cgroup_exhausted"):
        fleet.recheck(request, row, [row], lambda: NOW)
    for other in (replace(second, **{limit: 1}),
                  replace(second, inventory=replace(second.inventory, trust="untrusted")),
                  replace(second, inventory=replace(second.inventory, roles=("storage",)))):
        authority.inputs = (limited, other)
        with pytest.raises(FleetBlocked, match="effective_quota_or_cgroup_exhausted"):
            fleet.bind(request, attempt, [], lambda: NOW)


def test_data_mount_must_be_a_writable_path(tmp_path):
    host = _inventory(
        writable_paths=("/scratch",),
    )
    decision = _select(
        tmp_path,
        [host],
        _request(data_mount="/data"),
        task_kinds={
            "test": {
                "preferred_roles": ["execution"],
                "allowed_roles": ["execution"],
                "required_writable_paths": ["/scratch"],
                "requires_data_locality": False,
            }
        },
    )
    assert decision.status is PlacementStatus.BLOCKED
    assert "writable_storage_unavailable:/data" in decision.blocked_hosts[0].reasons


def test_data_locality_transfer_limit_and_cost(tmp_path):
    host = _inventory("worker")
    decision = _select(
        tmp_path,
        [host],
        _request(
            data_bytes_to_copy=1 * GIB,
            data_local_host="other",
            requires_data_locality=True,
        ),
        max_data_transfer_bytes=10 * GIB,
    )
    assert "data_locality_required" in decision.blocked_hosts[0].reasons

    decision = _select(
        tmp_path,
        [host],
        _request(
            data_bytes_to_copy=11 * GIB,
            data_local_host=None,
        ),
        max_data_transfer_bytes=10 * GIB,
    )
    assert "data_transfer_limit_exceeded" in decision.blocked_hosts[0].reasons

    policy = _policy(
        max_data_transfer_bytes=10 * GIB,
    )
    # The task kind must allow the transfer; cost is charged per GiB.
    policy["hosts"]["worker"]["data_cost_microusd_per_gib"] = 123
    policy_path = _write_policy(tmp_path, policy)
    decision = select_host(
        [host],
        _request(data_bytes_to_copy=1 * GIB + 1),
        load_distributed_policy(policy_path),
        now_epoch=NOW,
        max_age_seconds=300,
    )
    assert decision.status is PlacementStatus.SELECTED
    assert decision.candidates[0].data_cost_microusd == 246

    local = _select(
        tmp_path,
        [host],
        _request(
            data_bytes_to_copy=999 * GIB,
            data_local_host="worker",
        ),
        max_data_transfer_bytes=0,
    )
    assert local.status is PlacementStatus.SELECTED
    assert local.candidates[0].data_local is True
    assert local.candidates[0].data_cost_microusd == 0


def test_empty_duplicate_and_unknown_task_kind_are_fail_closed(tmp_path):
    assert _select(tmp_path, []).status is PlacementStatus.BLOCKED
    assert _select(tmp_path, []).reasons == ("no_hosts",)

    duplicates = _select(tmp_path, [_inventory(), _inventory()])
    assert duplicates.status is PlacementStatus.BLOCKED
    assert duplicates.reasons == ("duplicate_host_ids",)

    unknown = _select(tmp_path, [_inventory()], _request(task_kind="missing"))
    assert unknown.status is PlacementStatus.BLOCKED
    assert unknown.reasons == ("unknown_task_kind",)


def test_dry_run_ledger_conserves_capacity_and_release_frees_it(tmp_path):
    host = _inventory(logical_cores=4, available_memory=4 * GIB)
    policy = load_distributed_policy(
        _write_policy(
            tmp_path,
            _policy(
                hosts={
                    "worker": _host_config(
                        "worker",
                        roles=("execution",),
                        allowed_task_kinds=("test",),
                    )
                }
            ),
        )
    )
    ledger = DryRunReservationLedger()
    first = ledger.try_place(
        [host],
        _request(task_id="first", required_cpu=3, required_memory_bytes=2 * GIB),
        policy,
        now_epoch=NOW,
        max_age_seconds=300,
    )
    assert first.status is PlacementStatus.SELECTED
    first_reservation = ledger.last_reservation()
    assert first_reservation is not None
    assert first_reservation.kind == "dry_run"
    assert first_reservation.cpu_cores == 3

    second = ledger.try_place(
        [host],
        _request(task_id="second", required_cpu=2, required_memory_bytes=2 * GIB),
        policy,
        now_epoch=NOW,
        max_age_seconds=300,
    )
    assert second.status is PlacementStatus.BLOCKED
    assert "insufficient_cpu" in second.blocked_hosts[0].reasons
    assert len(ledger.reservations()) == 1

    assert ledger.release(first_reservation.reservation_id) is True
    third = ledger.try_place(
        [host],
        _request(task_id="third", required_cpu=3, required_memory_bytes=2 * GIB),
        policy,
        now_epoch=NOW,
        max_age_seconds=300,
    )
    assert third.status is PlacementStatus.SELECTED
    assert len(ledger.reservations()) == 1


def test_dry_run_ledger_is_thread_safe_and_non_authoritative(tmp_path):
    host = _inventory(logical_cores=4, available_memory=4 * GIB)
    policy = load_distributed_policy(
        _write_policy(
            tmp_path,
            _policy(
                hosts={
                    "worker": _host_config(
                        "worker",
                        roles=("execution",),
                        allowed_task_kinds=("test",),
                    )
                }
            ),
        )
    )
    ledger = DryRunReservationLedger()
    start = threading.Barrier(8)
    results: list[PlacementDecision] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        start.wait()
        decision = ledger.try_place(
            [host],
            _request(
                task_id=f"task-{index}",
                required_cpu=2,
                required_memory_bytes=1 * GIB,
            ),
            policy,
            now_epoch=NOW,
            max_age_seconds=300,
        )
        with lock:
            results.append(decision)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sum(item.status is PlacementStatus.SELECTED for item in results) == 2
    assert len(ledger.reservations()) == 2
    assert all(item.dry_run is True for item in results if item.status is PlacementStatus.SELECTED)
    assert all(
        item.admission_required is True and item.recheck_before_reservation is True
        for item in results
    )


def test_placement_decision_invariants_reject_inconsistent_state(tmp_path):
    policy = load_distributed_policy(_write_policy(tmp_path, _policy()))
    base = select_host(
        [_inventory()],
        _request(),
        policy,
        now_epoch=NOW,
        max_age_seconds=300,
    )
    assert base.status is PlacementStatus.SELECTED
    assert base.reservation_plan is not None
    blocked = replace(
        base,
        status=PlacementStatus.BLOCKED,
        selected_host_id=None,
        selected_disk=None,
        reservation_plan=None,
        reasons=("no_eligible_host",),
    )
    with pytest.raises(ValueError, match="blocked_decision_must_not_select_a_host"):
        PlacementDecision(
            task_id="task-1",
            task_kind="test",
            status=PlacementStatus.BLOCKED,
            selected_host_id="worker",
            selected_disk="/data",
            reservation_plan=base.reservation_plan,
            candidates=base.candidates,
            blocked_hosts=(),
            reasons=("bad",),
            selection_reasons=(),
            measurement_id=None,
            measurement_age_seconds=None,
        )
    with pytest.raises(ValueError, match="blocked_decision_requires_reasons"):
        PlacementDecision(
            task_id="task-1",
            task_kind="test",
            status=PlacementStatus.BLOCKED,
            selected_host_id=None,
            selected_disk=None,
            reservation_plan=None,
            candidates=(),
            blocked_hosts=(),
            reasons=(),
            selection_reasons=(),
            measurement_id=None,
            measurement_age_seconds=None,
        )
    with pytest.raises(ValueError, match="selected_host_missing_from_candidates"):
        PlacementDecision(
            task_id="task-1",
            task_kind="test",
            status=PlacementStatus.SELECTED,
            selected_host_id="missing",
            selected_disk="/data",
            reservation_plan=base.reservation_plan,
            candidates=(),
            blocked_hosts=(),
            reasons=("selected",),
            selection_reasons=(),
            measurement_id=base.measurement_id,
            measurement_age_seconds=0,
        )
    with pytest.raises(ValueError, match="reservation_plan_host_mismatch"):
        PlacementDecision(
            task_id="task-1",
            task_kind="test",
            status=PlacementStatus.SELECTED,
            selected_host_id="worker",
            selected_disk="/data",
            reservation_plan=replace(base.reservation_plan, host_id="other"),
            candidates=base.candidates,
            blocked_hosts=(),
            reasons=("selected",),
            selection_reasons=(),
            measurement_id=base.measurement_id,
            measurement_age_seconds=0,
        )
    with pytest.raises(ValueError, match="placement_is_dry_run_only"):
        replace(base, dry_run=False)


def test_placement_request_rejects_invalid_values():
    with pytest.raises(ValueError, match="task_id_must_be_nonempty_string"):
        PlacementRequest(
            task_id="",
            task_kind="test",
            required_cpu=1,
            required_memory_bytes=1,
            required_disk_bytes=1,
            required_inodes=1,
        )
    with pytest.raises(ValueError, match="required_cpu_must_be_a_nonnegative_integer"):
        PlacementRequest(
            task_id="task",
            task_kind="test",
            required_cpu=-1,
            required_memory_bytes=1,
            required_disk_bytes=1,
            required_inodes=1,
        )
    with pytest.raises(ValueError, match="required_cpu_must_be_a_nonnegative_integer"):
        PlacementRequest(
            task_id="task",
            task_kind="test",
            required_cpu=True,
            required_memory_bytes=1,
            required_disk_bytes=1,
            required_inodes=1,
        )
    with pytest.raises(ValueError, match="data_mount_must_be_absolute_without_dotdot"):
        PlacementRequest(
            task_id="task",
            task_kind="test",
            required_cpu=1,
            required_memory_bytes=1,
            required_disk_bytes=1,
            required_inodes=1,
            data_mount="../data",
        )
    with pytest.raises(ValueError, match="data_local_host_must_be_null_or_nonempty"):
        PlacementRequest(
            task_id="task",
            task_kind="test",
            required_cpu=1,
            required_memory_bytes=1,
            required_disk_bytes=1,
            required_inodes=1,
            data_local_host="",
        )
    with pytest.raises(ValueError, match="data_local_host_must_be_null_or_nonempty_string"):
        PlacementRequest(
            task_id="task",
            task_kind="test",
            required_cpu=1,
            required_memory_bytes=1,
            required_disk_bytes=1,
            required_inodes=1,
            data_local_host=123,  # type: ignore[arg-type]
        )
    with pytest.raises(ValueError, match="data_mount_must_be_absolute_without_dotdot"):
        PlacementRequest(
            task_id="task",
            task_kind="test",
            required_cpu=1,
            required_memory_bytes=1,
            required_disk_bytes=1,
            required_inodes=1,
            data_mount=123,  # type: ignore[arg-type]
        )

def test_mount_alias_reservations_share_one_filesystem(tmp_path: Path) -> None:
    aliases = (
        {
            "mount": "/data",
            "source": "/dev/sda1",
            "fstype": "ext4",
            "total_bytes": 20 * GIB,
            "used_bytes": 10 * GIB,
            "available_bytes": 10 * GIB,
            "inodes_total": 100_000,
            "inodes_used": 10_000,
            "inodes_free": 90_000,
            "inode_known": True,
            "device": 42,
            "fsid": 42,
        },
        {
            "mount": "/scratch",
            "source": "/dev/sda1",
            "fstype": "ext4",
            "total_bytes": 20 * GIB,
            "used_bytes": 10 * GIB,
            "available_bytes": 10 * GIB,
            "inodes_total": 100_000,
            "inodes_used": 10_000,
            "inodes_free": 90_000,
            "inode_known": True,
            "device": 42,
            "fsid": 42,
        },
    )
    host = _inventory(
        "alias",
        disks=aliases,
        writable_paths=("/data", "/scratch"),
    )
    policy = load_distributed_policy(
        _write_policy(
            tmp_path,
            _policy(
                hosts={
                    "alias": _host_config(
                        "alias",
                        roles=("execution",),
                        allowed_task_kinds=("test",),
                        writable_probe_paths=("/data", "/scratch"),
                    )
                }
            ),
        )
    )
    ledger = DryRunReservationLedger()
    request = _request(required_disk_bytes=6 * GIB)
    first = ledger.try_place([host], request, policy, now_epoch=NOW, max_age_seconds=300)
    assert first.status is PlacementStatus.SELECTED
    assert first.selected_disk in {"/data", "/scratch"}
    second = ledger.try_place([host], request, policy, now_epoch=NOW, max_age_seconds=300)
    assert second.status is PlacementStatus.BLOCKED
    assert "insufficient_disk" in second.blocked_hosts[0].reasons


def test_placement_engine_rejects_direct_policy_hash_mismatch(tmp_path: Path) -> None:
    host = replace(
        _inventory(
            "policy-host",
            roles=("execution",),
            allowed_task_kinds=("test",),
        ),
        policy_sha256="0" * 64,
    )
    policy = load_distributed_policy(
        _write_policy(
            tmp_path,
            _policy(
                hosts={
                    "policy-host": _host_config(
                        "policy-host",
                        roles=("execution",),
                        allowed_task_kinds=("test",),
                    )
                }
            ),
        )
    )
    decision = select_host(
        [host],
        _request(),
        policy,
        now_epoch=NOW,
        max_age_seconds=300,
    )
    assert decision.status is PlacementStatus.BLOCKED
    assert "host_policy_hash_mismatch" in decision.blocked_hosts[0].reasons

    ledger = DryRunReservationLedger()
    ledger_decision = ledger.try_place(
        [host],
        _request(),
        policy,
        now_epoch=NOW,
        max_age_seconds=300,
    )
    assert ledger_decision.status is PlacementStatus.BLOCKED
    assert "host_policy_hash_mismatch" in ledger_decision.blocked_hosts[0].reasons


def test_placement_engine_enforces_configured_host_roles_without_policy_hash(tmp_path: Path) -> None:
    # The inventory is an unpinned snapshot (policy_sha256=None).  It must not
    # authorize execution/test work that the configured host policy rejects.
    host = _inventory("worker", roles=("execution",), allowed_task_kinds=("test",))
    decision = _select(
        tmp_path,
        [host],
        policy_hosts={
            "worker": _host_config(
                "worker",
                roles=("orchestration",),
                allowed_task_kinds=("control_plane",),
            )
        },
    )
    assert decision.status is PlacementStatus.BLOCKED
    reasons = decision.blocked_hosts[0].reasons
    assert "host_policy_role_mismatch" in reasons
    assert "host_policy_task_kind_mismatch" in reasons
    assert "task_kind_not_allowed" in reasons
    assert "role_not_allowed" in reasons


def test_nonlocal_copy_occupies_space_once_and_headroom_is_after_admission(tmp_path):
    policy = load_distributed_policy(_write_policy(
        tmp_path, _policy(max_data_transfer_bytes=2*GIB),
    ))
    host = _inventory(available_disk=12*GIB)
    req = _request(data_bytes_to_copy=2*GIB)
    ledger = DryRunReservationLedger()
    decision = ledger.try_place([host], req, policy, NOW, 300)
    assert decision.reservation_plan.disk_bytes == 12*GIB
    assert decision.candidates[0].disk_headroom_bytes == 0
    assert ledger.try_place(
        [host], _request(task_id="another", required_disk_bytes=1), policy, NOW, 300,
    ).status == PlacementStatus.BLOCKED
    assert select_host([_inventory(available_disk=12*GIB-1)], req, policy, NOW, 300).status == PlacementStatus.BLOCKED
    local = select_host([host], replace(req, data_local_host="worker"), policy, NOW, 300)
    assert local.reservation_plan.disk_bytes == 10*GIB
    assert local.candidates[0].disk_headroom_bytes == 2*GIB


def test_deny_duplicate_physical_machine_and_wrong_hostname(tmp_path):
    host = _inventory()
    other = replace(_inventory("second"), machine_id=host.machine_id)
    assert _select(tmp_path, [host, other]).reasons == ("duplicate_machine_ids",)
    mismatch = _select(tmp_path, [replace(host, hostname="unknown")])
    assert "host_policy_hostname_mismatch" in mismatch.blocked_hosts[0].reasons


@pytest.mark.parametrize("kind", [
    "backup", "large_artifact", "inactive_archive", "historical_log", "recovery_data",
])
def test_real_storage_policy_never_spills_onto_worker02_root(kind):
    policy = load_distributed_policy(Path(__file__).resolve().parents[2] / "deploy/herdr/distributed-policy.json")
    config = policy.hosts["worker02"]
    disk = _inventory().disks[0]
    root = replace(disk, mount="/")
    mount = "/srv/herdr-data"
    data = replace(disk, mount=mount, available_bytes=21*GIB, device=200, fsid=201)
    storage = _inventory(
        "worker02", hostname=config.hostname, roles=config.roles,
        allowed_task_kinds=config.allowed_task_kinds, planning_reserve_bytes=config.planning_reserve_bytes,
        writable_paths=config.writable_probe_paths,
    )

    def plan(*disks, requested=None):
        return select_host(
            [replace(storage, disks=disks)], _request(task_kind=kind, data_mount=requested),
            policy, NOW, 300,
        )

    for requested in (None, mount):
        decision = plan(root, data, requested=requested)
        assert decision.selected_disk == decision.reservation_plan.mount == mount
        assert decision.candidates[0].disk_headroom_bytes == GIB
    assert plan(root).status == PlacementStatus.BLOCKED
    assert plan(data).status == PlacementStatus.BLOCKED
    assert plan(root, data, requested="/").status == PlacementStatus.BLOCKED
    assert plan(root, replace(data, available_bytes=19*GIB)).status == PlacementStatus.BLOCKED
    assert plan(root, replace(root, mount=mount)).status == PlacementStatus.BLOCKED
    nested = replace(root, mount=mount+"/incoming-herdrsvc")
    assert plan(root, data, nested).status == PlacementStatus.BLOCKED
