"""Contract tests for the distributed policy and host inventory models."""
from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from herdr.distributed_policy import (
    DistributedPolicy,
    PolicyError,
    load_distributed_policy,
)
from herdr.host_inventory import (
    HostInventory,
    InventoryError,
    inventory_digest,
    inventory_from_mapping,
    load_inventory,
)

COLLECTED_AT = "2026-01-01T00:00:00Z"
COLLECTED_EPOCH = int(
    datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp()
)
MEASUREMENT_ID = "a" * 64


def _policy() -> dict:
    return {
        "schema_version": "herdr-distributed-policy-1",
        "control_plane_role": "control_plane",
        "hosts": {
            "worker": {
                "hostname": "worker-01",
                "roles": ["execution"],
                "allowed_task_kinds": ["test"],
                "planning_reserve_bytes": 0,
                "writable_probe_paths": ["/data"],
                "data_cost_microusd_per_gib": 0,
            }
        },
        "task_kinds": {
            "test": {
                "preferred_roles": ["execution"],
                "allowed_roles": ["execution"],
                "required_writable_paths": ["/data"],
                "requires_data_locality": False,
            }
        },
        "memory_reserve_bytes": 0,
        "cpu_reserve": 0,
        "inode_reserve": 0,
        "max_data_transfer_bytes": 0,
        "allow_control_plane_execution": False,
    }


def write_policy(tmp_path: Path, mutate=None) -> Path:
    data = _policy()
    if mutate is not None:
        mutate(data)
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    return path


def _cpu(**overrides):
    value = {
        "logical_cores": 8,
        "model": "test-cpu",
        "load1": 0.1,
        "load5": 0.2,
        "load15": 0.3,
    }
    value.update(overrides)
    return value


def _memory(**overrides):
    value = {
        "total_bytes": 16 * 1024**3,
        "available_bytes": 8 * 1024**3,
        "free_bytes": 4 * 1024**3,
        "buffers_cache_bytes": 1 * 1024**3,
        "swap_total_bytes": 0,
        "swap_free_bytes": 0,
    }
    value.update(overrides)
    return value


def _disk(**overrides):
    value = {
        "mount": "/data",
        "source": "/dev/sda1",
        "fstype": "ext4",
        "total_bytes": 100 * 1024**3,
        "used_bytes": 10 * 1024**3,
        "available_bytes": 80 * 1024**3,
        "inodes_total": 1_000_000,
        "inodes_used": 100_000,
        "inodes_free": 900_000,
        "inode_known": True,
    }
    value.update(overrides)
    return value


def _writable(path: str = "/data", writable: bool = True):
    return {"path": path, "writable": writable}


def _active_task(**overrides):
    value = {
        "task_id": "task-1",
        "host_id": "worker",
        "cpu_cores": 1,
        "memory_bytes": 1024,
        "disk_bytes": 0,
        "inodes": 0,
        "mount": None,
    }
    value.update(overrides)
    return value


def _reservation(**overrides):
    value = {
        "reservation_id": "reservation-1",
        "host_id": "worker",
        "mount": None,
        "cpu_cores": 0,
        "memory_bytes": 0,
        "disk_bytes": 0,
        "inodes": 0,
        "kind": "reservation",
    }
    value.update(overrides)
    return value


def _inventory(**overrides):
    if "disk" in overrides:
        overrides["disks"] = [overrides.pop("disk")]
    data = {
        "schema_version": "herdr-distributed-inventory-1",
        "host_id": "worker",
        "hostname": "worker-01",
        "machine_id": "machine-1",
        "collected_at": COLLECTED_AT,
        "collected_at_epoch": COLLECTED_EPOCH,
        "source": "local",
        "trust": "trusted",
        "health": "healthy",
        "roles": ["execution"],
        "allowed_task_kinds": ["test"],
        "cpu": _cpu(),
        "memory": _memory(),
        "disks": [_disk()],
        "writable": [_writable()],
        "ipv4": ["192.0.2.10"],
        "network_known": True,
        "active_tasks": [],
        "reservations": [],
        "active_tasks_known": True,
        "reservations_known": True,
        "unassigned_active_tasks": 0,
        "measurement_id": MEASUREMENT_ID,
        "planning_reserve_bytes": 0,
        "errors": [],
        "warnings": [],
    }
    data.update(overrides)
    return data


def _valid_inventory() -> HostInventory:
    return inventory_from_mapping(_inventory())


@pytest.mark.parametrize("field", ["disks", "writable", "active_tasks", "reservations"])
def test_inventory_rejects_nonlist_collections(field):
    with pytest.raises(InventoryError, match=f"{field}_must_be_a_list"):
        inventory_from_mapping(_inventory(**{field: {}}))


def test_inventory_rejects_duplicate_disk_mounts():
    with pytest.raises(InventoryError, match="disk_mounts_must_be_unique"):
        inventory_from_mapping(
            _inventory(disks=[_disk(), _disk(mount="/data")])
        )


def test_valid_policy_and_inventory_load(tmp_path):
    policy = load_distributed_policy(write_policy(tmp_path))
    assert policy.schema_version == "herdr-distributed-policy-1"
    assert set(policy.hosts) == {"worker"}
    assert policy.host("worker").allowed_task_kinds == ("test",)
    assert policy.task_kind("test").preferred_roles == ("execution",)
    inventory = _valid_inventory()
    assert inventory.is_selection_eligible()
    assert inventory.is_fresh(COLLECTED_EPOCH + 10, 60)


def test_policy_expected_hash_and_mismatch(tmp_path):
    path = write_policy(tmp_path)
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert load_distributed_policy(path, expected_sha256=digest).hosts
    with pytest.raises(PolicyError, match="policy_sha256_changed"):
        load_distributed_policy(path, expected_sha256="0" * 64)
    with pytest.raises(PolicyError, match="expected_sha256_must_be_lowercase_hex64"):
        load_distributed_policy(path, expected_sha256=digest.upper())


def test_policy_rejects_duplicate_json_keys_and_nonfinite_numbers(tmp_path):
    path = tmp_path / "duplicate.json"
    path.write_text(
        json.dumps(_policy())[:-1] + ',"schema_version":"herdr-distributed-policy-1"}',
        encoding="utf-8",
    )
    with pytest.raises(PolicyError, match="duplicate_json_field_denied"):
        load_distributed_policy(path)

    finite_path = tmp_path / "nan.json"
    raw = json.dumps(_policy()).replace(
        '"memory_reserve_bytes": 0', '"memory_reserve_bytes": NaN'
    )
    finite_path.write_text(raw, encoding="utf-8")
    with pytest.raises(PolicyError, match="nonfinite_json_constant_denied"):
        load_distributed_policy(finite_path)


def test_policy_rejects_bad_root_and_missing_files(tmp_path):
    bad_root = tmp_path / "array.json"
    bad_root.write_text("[]", encoding="utf-8")
    with pytest.raises(PolicyError, match="policy_root_must_be_object"):
        load_distributed_policy(bad_root)
    with pytest.raises(PolicyError, match="policy_unreadable"):
        load_distributed_policy(tmp_path / "missing.json")


def test_policy_rejects_extra_or_missing_keys(tmp_path):
    with pytest.raises(PolicyError, match="distributed_policy_schema_mismatch"):

        def mutate(data):
            data["unexpected"] = True

        load_distributed_policy(write_policy(tmp_path, mutate))

    with pytest.raises(PolicyError, match="distributed_policy_schema_mismatch"):

        def mutate(data):
            del data["cpu_reserve"]

        load_distributed_policy(write_policy(tmp_path, mutate))


def test_policy_rejects_unsafe_probe_and_writable_paths(tmp_path):
    with pytest.raises(PolicyError, match="unsafe_probe_path"):

        def mutate(data):
            data["hosts"]["worker"]["writable_probe_paths"] = ["/data/../etc"]

        load_distributed_policy(write_policy(tmp_path, mutate))

    with pytest.raises(PolicyError, match="unsafe_writable_path"):

        def mutate(data):
            data["task_kinds"]["test"]["required_writable_paths"] = ["relative/path"]

        load_distributed_policy(write_policy(tmp_path, mutate))


@pytest.mark.parametrize(
    "mutate,match",
    [
        (
            lambda data: data["hosts"]["worker"].update(planning_reserve_bytes=-1),
            "planning_reserve_bytes_must_be_an_integer_at_least_0",
        ),
        (
            lambda data: data["hosts"]["worker"].update(data_cost_microusd_per_gib=-1),
            "data_cost_microusd_per_gib_must_be_an_integer_at_least_0",
        ),
        (
            lambda data: data.update(cpu_reserve=True),
            "cpu_reserve_must_be_an_integer_at_least_0",
        ),
        (
            lambda data: data["task_kinds"]["test"].update(allowed_roles=[]),
            "requires_preferred_and_allowed_roles",
        ),
        (
            lambda data: data["task_kinds"]["test"].update(preferred_roles=[]),
            "requires_preferred_and_allowed_roles",
        ),
        (
            lambda data: data["task_kinds"]["test"].update(
                preferred_roles=["dev"], allowed_roles=["execution"]
            ),
            "preferred_role_not_allowed",
        ),
        (
            lambda data: data["hosts"]["worker"].update(roles=[]),
            "requires_roles_and_writable_paths",
        ),
        (
            lambda data: data["hosts"]["worker"].update(allowed_task_kinds=[]),
            "requires_roles_and_writable_paths",
        ),
        (
            lambda data: data["hosts"]["worker"].update(writable_probe_paths=[]),
            "requires_roles_and_writable_paths",
        ),
        (
            lambda data: data.update(control_plane_role=""),
            "control_plane_role_must_be_a_nonempty_string",
        ),
        (
            lambda data: data.update(allow_control_plane_execution="false"),
            "allow_control_plane_execution_must_be_boolean",
        ),
        (
            lambda data: data["hosts"]["worker"].update(data_cost_microusd_per_gib=True),
            "data_cost_microusd_per_gib_must_be_an_integer_at_least_0",
        ),
    ],
    ids=[
        "negative-planning-reserve",
        "negative-data-cost",
        "bool-as-int",
        "empty-allowed-roles",
        "empty-preferred-roles",
        "preferred-not-allowed",
        "empty-roles",
        "empty-task-kinds",
        "empty-probes",
        "empty-control-plane-role",
        "non-boolean-control-plane-flag",
        "bool-as-data-cost",
    ],
)
def test_policy_rejects_invalid_values(tmp_path, mutate, match):
    with pytest.raises(PolicyError, match=match):
        load_distributed_policy(write_policy(tmp_path, mutate))


def test_policy_rejects_empty_host_and_task_kind_maps(tmp_path):
    with pytest.raises(PolicyError, match="requires_hosts"):

        def mutate(data):
            data["hosts"] = {}

        load_distributed_policy(write_policy(tmp_path, mutate))

    with pytest.raises(PolicyError, match="requires_task_kinds"):

        def mutate(data):
            data["task_kinds"] = {}

        load_distributed_policy(write_policy(tmp_path, mutate))


def test_policy_rejects_duplicate_hostnames(tmp_path):
    with pytest.raises(PolicyError, match="duplicate_hostname_denied:worker-01"):

        def mutate(data):
            data["hosts"]["other"] = copy.deepcopy(data["hosts"]["worker"])

        load_distributed_policy(write_policy(tmp_path, mutate))


def test_inventory_freshness_and_eligibility_boundaries():
    inventory = _valid_inventory()
    assert inventory.is_fresh(COLLECTED_EPOCH + 120, 120)
    assert not inventory.is_fresh(COLLECTED_EPOCH + 121, 120)
    assert inventory.is_fresh(COLLECTED_EPOCH - 30, 120)
    assert not inventory.is_fresh(COLLECTED_EPOCH - 31, 120)
    assert not inventory.is_fresh(COLLECTED_EPOCH, -1)
    assert not inventory.is_fresh(COLLECTED_EPOCH, 120, skew_seconds=-1)
    assert not inventory.is_fresh(True, 120)
    assert inventory.is_selection_eligible()


def test_inventory_eligibility_requires_trust_health_and_complete_demand():
    inventory = _valid_inventory()
    assert inventory.is_selection_eligible()
    assert not replace(inventory, trust="untrusted").is_selection_eligible()
    assert not replace(inventory, health="degraded").is_selection_eligible()
    assert not replace(inventory, active_tasks_known=False).is_selection_eligible()
    assert not replace(inventory, reservations_known=False).is_selection_eligible()
    assert not replace(inventory, unassigned_active_tasks=1).is_selection_eligible()
    assert not replace(inventory, errors=("broken",)).is_selection_eligible()


def test_inventory_rejects_timestamp_and_epoch_mismatch():
    with pytest.raises(InventoryError, match="collected_at_epoch_mismatch"):
        inventory_from_mapping(_inventory(collected_at_epoch=COLLECTED_EPOCH + 10))
    with pytest.raises(InventoryError, match="must_include_a_timezone"):
        inventory_from_mapping(_inventory(collected_at="2026-01-01T00:00:00"))
    with pytest.raises(InventoryError, match="is_not_valid_iso8601"):
        inventory_from_mapping(_inventory(collected_at="not-a-time"))


def test_inventory_rejects_schema_identity_and_enum_denials():
    with pytest.raises(InventoryError, match="inventory_schema_version_denied"):
        inventory_from_mapping(_inventory(schema_version="other"))
    with pytest.raises(InventoryError, match="inventory_source_denied"):
        inventory_from_mapping(_inventory(source="console"))
    with pytest.raises(InventoryError, match="inventory_trust_denied"):
        inventory_from_mapping(_inventory(trust="maybe"))
    with pytest.raises(InventoryError, match="inventory_health_denied"):
        inventory_from_mapping(_inventory(health="maybe"))
    with pytest.raises(InventoryError, match="measurement_id_must_be_lowercase_hex64"):
        inventory_from_mapping(_inventory(measurement_id="not-a-sha"))


def test_inventory_rejects_empty_roles_missing_disks_and_duplicate_writable():
    with pytest.raises(InventoryError, match="inventory_roles_required"):
        inventory_from_mapping(_inventory(roles=[]))
    with pytest.raises(InventoryError, match="inventory_roles_required"):
        inventory_from_mapping(_inventory(allowed_task_kinds=[]))
    with pytest.raises(InventoryError, match="inventory_requires_at_least_one_disk"):
        inventory_from_mapping(_inventory(disks=[]))
    with pytest.raises(InventoryError, match="writable_paths_must_be_unique"):
        inventory_from_mapping(
            _inventory(writable=[_writable("/data"), _writable("/data", False)])
        )


def test_inventory_rejects_unstable_memory_and_disk_components():
    with pytest.raises(InventoryError, match="memory_available_exceeds_total"):
        inventory_from_mapping(
            _inventory(memory=_memory(available_bytes=17 * 1024**3))
        )
    with pytest.raises(InventoryError, match="memory_free_exceeds_total"):
        inventory_from_mapping(
            _inventory(memory=_memory(free_bytes=17 * 1024**3))
        )
    with pytest.raises(InventoryError, match="memory_buffers_cache_exceeds_total"):
        inventory_from_mapping(
            _inventory(memory=_memory(buffers_cache_bytes=17 * 1024**3))
        )
    with pytest.raises(InventoryError, match="memory_swap_free_exceeds_total"):
        inventory_from_mapping(
            _inventory(memory=_memory(swap_total_bytes=0, swap_free_bytes=1))
        )
    with pytest.raises(InventoryError, match="disk_components_exceed_total"):
        inventory_from_mapping(
            _inventory(disk=_disk(available_bytes=101 * 1024**3))
        )
    with pytest.raises(InventoryError, match="disk_inode_known_but_total_is_zero"):
        inventory_from_mapping(
            _inventory(disk=_disk(inode_known=True, inodes_total=0))
        )
    with pytest.raises(InventoryError, match="disk_inode_arithmetic_invalid"):
        inventory_from_mapping(
            _inventory(
                disk=_disk(
                    inodes_total=1000,
                    inodes_used=600,
                    inodes_free=500,
                )
            )
        )


def test_inventory_rejects_unsafe_paths_and_untethered_demand():
    with pytest.raises(InventoryError, match="must_be_absolute_without_dotdot"):
        inventory_from_mapping(_inventory(writable=[_writable("../etc")]))
    with pytest.raises(InventoryError, match="must_be_absolute_without_dotdot"):
        inventory_from_mapping(_inventory(disk=_disk(mount="/data/../etc")))
    with pytest.raises(InventoryError, match="active_task_disk_or_inodes_require_mount"):
        inventory_from_mapping(
            _inventory(active_tasks=[_active_task(disk_bytes=1, mount=None)])
        )
    with pytest.raises(InventoryError, match="reservation_disk_or_inodes_require_mount"):
        inventory_from_mapping(
            _inventory(reservations=[_reservation(disk_bytes=1, mount=None)])
        )


def test_inventory_rejects_cross_host_demand_and_negative_values():
    with pytest.raises(InventoryError, match="active_task_host_mismatch"):
        inventory_from_mapping(
            _inventory(active_tasks=[_active_task(host_id="other")])
        )
    with pytest.raises(InventoryError, match="reservation_host_mismatch"):
        inventory_from_mapping(
            _inventory(reservations=[_reservation(host_id="other")])
        )
    with pytest.raises(InventoryError, match="cpu_logical_cores_must_be_an_integer_at_least_1"):
        inventory_from_mapping(_inventory(cpu=_cpu(logical_cores=0)))
    with pytest.raises(InventoryError, match="memory_total_bytes_must_be_an_integer_at_least_1"):
        inventory_from_mapping(_inventory(memory=_memory(total_bytes=0)))
    with pytest.raises(InventoryError, match="disk_total_bytes_must_be_an_integer_at_least_1"):
        inventory_from_mapping(_inventory(disk=_disk(total_bytes=0)))


def test_inventory_allows_trusted_or_healthy_with_errors_only_when_not_both():
    # An untrusted observation may carry probe errors; a trusted or healthy
    # one may not.
    inventory_from_mapping(
        _inventory(trust="untrusted", health="degraded", errors=["probe failed"])
    )
    with pytest.raises(InventoryError, match="trusted_inventory_must_have_no_errors"):
        inventory_from_mapping(_inventory(errors=["probe failed"]))
    with pytest.raises(InventoryError, match="healthy_inventory_must_have_no_errors"):
        inventory_from_mapping(
            _inventory(trust="untrusted", health="healthy", errors=["probe failed"])
        )


def test_inventory_rejects_unknown_fields_bad_json_and_hashes(tmp_path):
    with pytest.raises(InventoryError, match="inventory_schema_mismatch"):
        inventory_from_mapping({**_inventory(), "unexpected": True})
    with pytest.raises(InventoryError, match="inventory_schema_mismatch"):
        inventory_from_mapping({key: value for key, value in _inventory().items() if key != "warnings"})

    path = tmp_path / "inventory.json"
    path.write_text(json.dumps(_inventory()), encoding="utf-8")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    assert load_inventory(path, expected_sha256=digest).host_id == "worker"
    with pytest.raises(InventoryError, match="inventory_sha256_changed"):
        load_inventory(path, expected_sha256="0" * 64)
    with pytest.raises(InventoryError, match="expected_sha256_must_be_lowercase_hex64"):
        load_inventory(path, expected_sha256=digest.upper())

    duplicate = tmp_path / "duplicate.json"
    duplicate.write_text(
        json.dumps(_inventory())[:-1] + ',"host_id":"worker"}',
        encoding="utf-8",
    )
    with pytest.raises(InventoryError, match="duplicate_json_field_denied"):
        load_inventory(duplicate)

    nonfinite = tmp_path / "nan.json"
    nonfinite.write_text(
        json.dumps(_inventory()).replace(
            '"free_bytes": 4294967296', '"free_bytes": NaN'
        ),
        encoding="utf-8",
    )
    with pytest.raises(InventoryError, match="nonfinite_json_constant_denied"):
        load_inventory(nonfinite)

    with pytest.raises(InventoryError, match="inventory_json_invalid"):
        path.write_text("{not json", encoding="utf-8")
        load_inventory(path)
    with pytest.raises(InventoryError, match="inventory_root_must_be_object"):
        path.write_text("[]", encoding="utf-8")
        load_inventory(path)


def test_inventory_digest_is_stable_rejects_nonfinite_and_changes_with_value():
    value = {"b": 2, "a": [1, 2]}
    assert inventory_digest(value) == inventory_digest({"a": [1, 2], "b": 2})
    assert inventory_digest(value) != inventory_digest({"a": [1, 2], "b": 3})
    with pytest.raises(ValueError):
        inventory_digest({"x": float("nan")})


def test_inventory_rejects_invalid_task_reservation_shapes():
    with pytest.raises(InventoryError, match="active_task_must_be_object"):
        inventory_from_mapping(_inventory(active_tasks=[[]]))
    with pytest.raises(InventoryError, match="reservation_must_be_object"):
        inventory_from_mapping(_inventory(reservations=[None]))
    with pytest.raises(InventoryError, match="writable_path_must_be_object"):
        inventory_from_mapping(_inventory(writable=["/data"]))
    with pytest.raises(InventoryError, match="ipv4_must_be_a_list"):
        inventory_from_mapping(_inventory(ipv4="192.0.2.10"))
    with pytest.raises(InventoryError, match="ipv4_contains_an_invalid_ipv4_address"):
        inventory_from_mapping(_inventory(ipv4=["not-an-address"]))
    with pytest.raises(InventoryError, match="ipv4_must_contain_ipv4_only"):
        inventory_from_mapping(_inventory(ipv4=["::1"]))

def test_reservation_mount_spelling_is_canonicalized_before_accounting():
    host = inventory_from_mapping(_inventory(
        reservations=[_reservation(mount="/data/", disk_bytes=4096, inodes=2)],
    ))
    assert host.reservations[0].mount == "/data"
    assert host.disk_occupied("/data") == 4096
    assert host.inodes_occupied("/data") == 2


def test_nonzero_demand_on_unknown_mount_is_rejected():
    with pytest.raises(InventoryError, match="active_task_disk_mount_unknown"):
        inventory_from_mapping(_inventory(
            active_tasks=[_active_task(mount="/unknown", disk_bytes=1)],
        ))
    with pytest.raises(InventoryError, match="reservation_disk_mount_unknown"):
        inventory_from_mapping(_inventory(
            reservations=[_reservation(mount="/unknown", inodes=1)],
        ))


def test_fleet_remaining_peak_uses_only_current_verified_consumption():
    from herdr.fleet_admission import AccountedAllocation, FleetAdmission, FleetBlocked
    from tests.herdr.test_fleet_admission import GIB, NOW, POLICY, Host, sample, _request

    operator = Host()
    admission = FleetAdmission(POLICY, operator, 60)
    base = sample("worker01", 20 * GIB)
    operator.inputs = (base,)
    attempt = dict(task_id="first", run_token="run-1", agent_id="agent-1", repo="a/b",
                   issue="53", fencing_token=3, lease_until=NOW + 90)
    request = _request(task_id="first", required_disk_bytes=8 * GIB, required_memory_bytes=4 * GIB)
    row, _ = admission.bind(request, attempt, [], lambda: NOW)
    stored = dict(row)
    other = _request(task_id="next", required_disk_bytes=8 * GIB, required_memory_bytes=5 * GIB)
    second = dict(attempt, task_id="next", run_token="run-2", agent_id="agent-2", fencing_token=4)
    host = base.inventory
    credit = AccountedAllocation(row["reservation_id"], "first", "run-1", 3, host.machine_id,
                                 row["device"], row["fsid"], host.measurement_id, NOW,
                                 disk_bytes=6 * GIB, memory_bytes=2 * GIB, inodes=800)

    def place(proofs):
        operator.inputs = (replace(base, accounted=proofs, quota_bytes=10*GIB, quota_inodes=1200),)
        return admission.bind(other, second, [row], lambda: NOW)[0]

    assert place((credit,))["disk_bytes"] == 8 * GIB
    # A fresh assignment recheck does not charge its own reservation twice.
    operator.inputs = (base,)
    assert admission.recheck(request, row, [row], lambda: NOW) == base.usage
    with pytest.raises(FleetBlocked):
        admission.recheck(replace(request, required_disk_bytes=1), row, [row], lambda: NOW)
    with pytest.raises(FleetBlocked):
        admission.recheck(request, row, [], lambda: NOW)
    operator.allowed = False
    with pytest.raises(FleetBlocked, match="authorization_missing"):
        admission.recheck(request, row, [row], lambda: NOW)
    operator.allowed = True
    for proofs in [(), (credit, credit), *((replace(credit, **change),) for change in (
        {"measurement_id": "old"}, {"machine_id": "other"}, {"device": 1}, {"fsid": 22},
        {"task_id": "other"}, {"run_token": "later"}, {"fencing_token": 4},
        {"reservation_id": "other"}, {"collected_at_epoch": NOW - 1}, {"disk_bytes": True},
        {"disk_bytes": 5 * GIB}, {"disk_bytes": 9 * GIB}, {"inodes": 799},
        {"memory_bytes": 0}, {"memory_bytes": -1},
    ))]:
        with pytest.raises(FleetBlocked):
            place(proofs)
    # No credit persists after restart or rollback. The durable peak is unchanged.
    assert row == stored
    operator.inputs = (base,)
    with pytest.raises(FleetBlocked):
        FleetAdmission(POLICY, operator, 60).bind(other, second, [row], lambda: NOW)
