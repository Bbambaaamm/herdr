"""Contract tests for the collector/probe/planner deployment scripts."""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import os
from pathlib import Path

import pytest

from deploy.herdr import collect_host_inventory as collector
from deploy.herdr import host_probe
from deploy.herdr import plan_placement
from herdr.distributed_policy import load_distributed_policy
from herdr.host_inventory import inventory_from_mapping

NOW = 1_767_225_600  # 2026-01-01T00:00:00Z
GIB = 1024**3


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


def write_policy(tmp_path: Path | None = None, data: dict | None = None) -> Path:
    import tempfile

    if tmp_path is None:
        tmp_path = Path(tempfile.mkdtemp(prefix="herdr-dist-policy-"))
    path = tmp_path / "policy.json"
    path.write_text(json.dumps(data or _policy(), sort_keys=True), encoding="utf-8")
    return path


def _disk(**overrides):
    value = {
        "mount": "/data",
        "source": "/dev/sda1",
        "fstype": "ext4",
        "total_bytes": 100 * GIB,
        "used_bytes": 10 * GIB,
        "available_bytes": 80 * GIB,
        "inodes_total": 1_000_000,
        "inodes_used": 100_000,
        "inodes_free": 900_000,
        "inode_known": True,
        "device": 4242,
        "fsid": 4242,
    }
    value.update(overrides)
    return value


def _memory(**overrides):
    value = {
        "total_bytes": 16 * GIB,
        "available_bytes": 8 * GIB,
        "free_bytes": 4 * GIB,
        "buffers_cache_bytes": 1 * GIB,
        "swap_total_bytes": 0,
        "swap_free_bytes": 0,
    }
    value.update(overrides)
    return value


def _raw_probe(
    *,
    hostname: str = "worker-01",
    errors: list[str] | None = None,
    warnings: list[str] | None = None,
    writable: bool = True,
    writable_errors: dict[str, str] | None = None,
    probe_ok: bool | None = None,
    measurement_id: str | None = None,
) -> dict:
    payload = {
        "schema_version": "herdr-host-probe-1",
        "collected_at": "2026-01-01T00:00:00Z",
        "collected_at_epoch": NOW,
        "hostname": hostname,
        "machine_id": "machine-1",
        "cpu": {
            "logical_cores": 8,
            "model": "test-cpu",
            "load1": 0.1,
            "load5": 0.2,
            "load15": 0.3,
        },
        "memory": _memory(),
        "disks": [_disk()],
        "writable": [{"path": "/data", "writable": writable}],
        "writable_errors": writable_errors or {},
        "ipv4": ["192.0.2.10"],
        "network_known": True,
        "probe_ok": (not errors) if probe_ok is None else probe_ok,
        "errors": list(errors or []),
        "warnings": list(warnings or []),
        "elapsed_seconds": 0.1,
    }
    payload["measurement_id"] = measurement_id or host_probe.compute_measurement_id(
        payload
    )
    return payload


def _inventory_from_raw(raw: dict, *, host_id: str = "worker") -> dict:
    return dataclasses.asdict(
        inventory_from_mapping(
            {
                "schema_version": "herdr-distributed-inventory-1",
                "host_id": host_id,
                "hostname": raw["hostname"],
                "machine_id": raw["machine_id"],
                "collected_at": raw["collected_at"],
                "collected_at_epoch": raw["collected_at_epoch"],
                "source": "local",
                "trust": "trusted",
                "health": "healthy",
                "roles": ["execution"],
                "allowed_task_kinds": ["test"],
                "cpu": raw["cpu"],
                "memory": raw["memory"],
                "disks": raw["disks"],
                "writable": raw["writable"],
                "ipv4": raw["ipv4"],
                "network_known": raw["network_known"],
                "active_tasks": [],
                "reservations": [],
                "active_tasks_known": True,
                "reservations_known": True,
                "unassigned_active_tasks": 0,
                "measurement_id": raw["measurement_id"],
                "planning_reserve_bytes": 0,
                "errors": [],
                "warnings": [],
            }
        )
    )


def _bundle(
    policy_path: Path,
    hosts: list[object],
    *,
    now: int = NOW,
    errors: list[dict] | None = None,
    policy_sha256: str | None = None,
) -> dict:
    return {
        "schema_version": "herdr-distributed-inventory-bundle-1",
        "collector_version": "1",
        "collected_at": "2026-01-01T00:00:00Z",
        "collected_at_epoch": now,
        "policy_file": str(policy_path),
        "policy_sha256": policy_sha256
        or hashlib.sha256(policy_path.read_bytes()).hexdigest(),
        "queue": None,
        "admission_registry": None,
        "targets": {"worker": {"local": True}},
        "collection_errors": list(errors or []),
        "demand": {
            "active_tasks_known": True,
            "reservations_known": True,
            "unassigned_active_tasks": 0,
        },
        "hosts": hosts,
    }


def _write_json(path: Path, value) -> Path:
    path.write_text(json.dumps(value, sort_keys=True), encoding="utf-8")
    return path


def test_host_probe_parsers():
    df = """Filesystem     Type  Size  Used Avail Use% Mounted on
/dev/sda1       ext4  107374182400 10737418240 85899345920 11% /
/dev/sda2       ext4  214748364800 21474836480 161061273600 12% /scratch
"""
    rows = host_probe.parse_df(df)
    assert rows[0]["mount"] == "/"
    assert rows[0]["total_bytes"] == 100 * 1024**3
    assert rows[1]["mount"] == "/scratch"

    inodes = host_probe.parse_df_inodes(
        """Filesystem      Inodes  IUsed  IFree IUse% Mounted on
/dev/sda1      1000000  100000  900000   10% /
/dev/sda2     2000000  200000 1800000   10% /scratch
"""
    )
    assert inodes["/"]["inodes_free"] == 900_000
    assert inodes["/scratch"]["inodes_total"] == 2_000_000

    mem = host_probe.parse_meminfo(
        """MemTotal:       16000000 kB
MemAvailable:    8000000 kB
MemFree:         4000000 kB
Buffers:          500000 kB
Cached:           500000 kB
SwapTotal:              0 kB
SwapFree:              0 kB
"""
    )
    assert mem["MemTotal"] == 16_000_000 * 1024
    assert mem["SwapFree"] == 0

    assert host_probe.parse_loadavg("0.10 0.20 0.30 1/100 1234") == (
        0.10,
        0.20,
        0.30,
    )
    assert host_probe.parse_lscpu("CPU(s): 8\nModel name: Test CPU\n") == (
        8,
        "Test CPU",
    )
    assert host_probe.parse_proc_cpuinfo(
        "processor\t: 0\nmodel name\t: Test CPU\nprocessor\t: 1\n"
    ) == (2, "Test CPU")
    assert host_probe.parse_proc_cpuinfo(
        " processor : 0\n model name : Test CPU\n"
    ) == (1, "Test CPU")
    assert host_probe.parse_lscpu(" CPU(s): 4 \n Model name: Test CPU\n") == (
        4,
        "Test CPU",
    )
    assert host_probe.parse_ipv4(
        """inet 192.0.2.10/24 brd 192.0.2.255 scope global eth0
inet 192.0.2.11/24 brd 192.0.2.255 scope global eth0
"""
    ) == ["192.0.2.10", "192.0.2.11"]


def test_efi_inode_reporting_does_not_invalidate_root_or_hide_exhaustion():
    inodes = host_probe.parse_df_inodes(
        """Filesystem Inodes IUsed IFree IUse% Mounted on
/dev/sda1 4940208 1254773 3685435 26% /
/dev/sda2 0 0 0 - /boot/efi
efivarfs 0 0 0 - /sys/firmware/efi/efivars
/dev/sdb 30000 30000 0 100% /full
"""
    )
    assert set(inodes) == {"/", "/full"}
    assert inodes["/"]["inodes_free"] == 3685435
    assert inodes["/full"]["inodes_free"] == 0


def test_host_probe_writable_probe_cleans_up_temporary_file(tmp_path):
    ok, reason = host_probe.writable_probe(str(tmp_path))
    assert ok is True and reason is None
    assert list(tmp_path.glob(".herdr-probe-*")) == []
    ok, reason = host_probe.writable_probe(str(tmp_path / "missing"))
    assert ok is False and reason == "probe_path_not_a_directory"
    assert list(tmp_path.glob(".herdr-probe-*")) == []
    assert host_probe.writable_probe("relative/path") == (
        False,
        "unsafe_probe_path",
    )
    outside = tmp_path / "outside"
    outside.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(outside, target_is_directory=True)
    assert host_probe.writable_probe(str(alias)) == (
        False,
        "writable_probe_symlink_path",
    )
    (outside / "nested").mkdir()
    assert host_probe.writable_probe(str(alias / "nested")) == (
        False,
        "writable_probe_symlink_path",
    )


def test_host_probe_measurement_id_excludes_self():
    payload = {"a": 1, "b": {"c": 2}}
    first = host_probe.compute_measurement_id(payload)
    second = host_probe.compute_measurement_id(dict(payload, measurement_id="x"))
    assert first == second
    assert len(first) == 64


def test_build_demand_distinguishes_terminal_active_and_admission_state(tmp_path):
    queue = _write_json(
        tmp_path / "queue.json",
        {
            "observed_at": "2026-01-01T00:00:00Z",
            "tasks": [
                {"task_id": "done", "status": "done"},
                {"task_id": "running", "status": "running"},
                {"task_id": "blocked", "scheduler_state": "blocked"},
                {"task_id": "other", "status": "queued"},
            ],
        },
    )
    admission = _write_json(
        tmp_path / "admission.json",
        {
            "entries": [
                {
                    "reservation_id": "r1",
                    "host_id": "worker",
                    "mount": "/data",
                    "cpu_cores": 1,
                    "memory_bytes": 1024,
                    "disk_bytes": 0,
                    "inodes": 0,
                    "kind": "reservation",
                }
            ]
        },
    )
    demand = collector._build_demand(queue, admission, NOW)
    assert demand["queue"]["active_count"] == 2
    assert demand["active_tasks_known"] is False
    assert demand["unassigned_active_tasks"] == 2
    assert demand["known_active_task_ids"] == ["running", "other"]
    assert demand["reservations_known"] is True
    assert demand["reservations"][0]["reservation_id"] == "r1"


def test_build_demand_empty_queue_is_known_but_missing_sources_are_not(tmp_path):
    queue = _write_json(
        tmp_path / "queue.json",
        {"observed_at": NOW, "tasks": []},
    )
    demand = collector._build_demand(queue, None, NOW)
    assert demand["active_tasks_known"] is True
    assert demand["reservations_known"] is False
    assert demand["unassigned_active_tasks"] == 0


@pytest.mark.parametrize("rows", [[], [{"task_id": "a", "status": "blocked"}]])
def test_fresh_capped_dashboard_export_cannot_prove_zero_demand(tmp_path, rows):
    queue = _write_json(tmp_path / "queue.json", {"version": 3, "observed_at": NOW, "tasks": rows})
    registry = _write_json(tmp_path / "registry.json", {"observed_at": NOW, "entries": []})
    demand = collector._build_demand(queue, registry, NOW)
    assert demand["source"]["queue_error"] == "queue_projection_incomplete"
    assert not demand["active_tasks_known"]
    assert demand["reservations_known"]
    _write_json(queue, {"version": "v1.2.0", "observed_at": NOW, "tasks": []})
    assert collector._build_demand(queue, registry, NOW)["active_tasks_known"]


def test_build_demand_accepts_scheduler_epoch_string_observation(tmp_path):
    queue = _write_json(
        tmp_path / "queue.json",
        {
            "observed_at": str(float(NOW)),
            "tasks": [{"task_id": "running", "status": "running"}],
        },
    )
    demand = collector._build_demand(queue, None, NOW)
    assert demand["queue"]["fresh"] is True
    assert demand["queue"]["observed_at_epoch"] == NOW
    assert demand["unassigned_active_tasks"] == 1


def test_build_demand_prefers_task_status_over_scheduler_state(tmp_path):
    queue = _write_json(
        tmp_path / "queue.json",
        {
            "observed_at": NOW,
            "tasks": [
                {
                    "task_id": "done",
                    "status": "done",
                    "scheduler_state": "cooldown",
                },
                {
                    "task_id": "running",
                    "status": "running",
                    "scheduler_state": "cooldown",
                },
            ],
        },
    )
    demand = collector._build_demand(queue, None, NOW)
    assert demand["queue"]["active_count"] == 1
    assert demand["known_active_task_ids"] == ["running"]
    assert demand["active_tasks_known"] is False
    assert demand["unassigned_active_tasks"] == 1


def test_build_demand_recognizes_scheduler_state_fallback(tmp_path):
    queue = _write_json(
        tmp_path / "queue.json",
        {
            "observed_at": NOW,
            "tasks": [
                {"task_id": "done", "state": "done"},
                {"task_id": "running", "state": "running"},
            ],
        },
    )
    demand = collector._build_demand(queue, None, NOW)
    assert demand["queue"]["active_count"] == 1
    assert demand["known_active_task_ids"] == ["running"]
    assert demand["active_tasks_known"] is False
    assert demand["unassigned_active_tasks"] == 1


def test_build_demand_done_only_scheduler_export_is_known(tmp_path):
    queue = _write_json(
        tmp_path / "queue.json",
        {"observed_at": NOW, "tasks": [{"task_id": "done", "state": "done"}]},
    )
    demand = collector._build_demand(queue, None, NOW)
    assert demand["queue"]["active_count"] == 0
    assert demand["active_tasks_known"] is True
    assert demand["unassigned_active_tasks"] == 0


def test_build_demand_rejects_stale_or_missing_queue_observation(tmp_path):
    stale = _write_json(
        tmp_path / "stale.json",
        {
            "observed_at": NOW - 301,
            "tasks": [{"task_id": "running", "status": "running"}],
        },
    )
    demand = collector._build_demand(stale, None, NOW)
    assert demand["queue"]["fresh"] is False
    assert demand["source"]["queue_observation_error"] == "queue_observation_stale"
    assert demand["active_tasks_known"] is False
    assert demand["unassigned_active_tasks"] == 1

    missing = _write_json(tmp_path / "missing.json", {"tasks": []})
    demand = collector._build_demand(missing, None, NOW)
    assert demand["queue"]["fresh"] is False
    assert (
        demand["source"]["queue_observation_error"]
        == "queue_observed_at_missing_or_invalid"
    )
    assert demand["active_tasks_known"] is False
    assert demand["unassigned_active_tasks"] == 0


def test_collector_write_atomic_uses_unique_temp_files(tmp_path, monkeypatch):
    seen: list[str] = []
    real = collector.tempfile.mkstemp

    def spy(*args, **kwargs):
        descriptor, path = real(*args, **kwargs)
        seen.append(path)
        return descriptor, path

    monkeypatch.setattr(collector.tempfile, "mkstemp", spy)
    output = tmp_path / "bundle.json"
    collector._write_atomic(output, {"a": 1}, force=True)
    collector._write_atomic(output, {"b": 2}, force=True)
    assert len(seen) == 2
    assert seen[0] != seen[1]
    assert json.loads(output.read_text()) == {"b": 2}


def test_plan_write_atomic_uses_unique_temp_files(tmp_path, monkeypatch):
    seen: list[str] = []
    real = plan_placement.tempfile.mkstemp

    def spy(*args, **kwargs):
        descriptor, path = real(*args, **kwargs)
        seen.append(path)
        return descriptor, path

    monkeypatch.setattr(plan_placement.tempfile, "mkstemp", spy)
    output = tmp_path / "plan.json"
    plan_placement._write_atomic(output, {"a": 1})
    plan_placement._write_atomic(output, {"b": 2})
    assert len(seen) == 2
    assert seen[0] != seen[1]
    assert json.loads(output.read_text()) == {"b": 2}



def test_build_demand_rejects_nonobject_queue_and_admission_roots(tmp_path):
    queue = _write_json(tmp_path / "queue.json", [])
    admission = _write_json(tmp_path / "admission.json", [])
    demand = collector._build_demand(queue, admission, NOW)
    assert demand["source"]["queue_error"] == "queue_root_must_be_object"
    assert demand["source"]["admission_error"] == "admission_root_must_be_object"
    assert demand["active_tasks_known"] is False
    assert demand["reservations_known"] is False


def test_build_demand_records_invalid_admission_entries(tmp_path):
    admission = _write_json(
        tmp_path / "admission.json",
        {"entries": [{"reservation_id": "r1"}]},
    )
    demand = collector._build_demand(None, admission, NOW)
    assert demand["source"]["admission_error"] == "admission_entries_invalid"
    assert demand["reservations_known"] is False


def test_build_demand_marks_admission_for_unknown_host_unknown(tmp_path):
    policy = load_distributed_policy(write_policy(tmp_path))
    admission = _write_json(
        tmp_path / "admission.json",
        {
            "entries": [
                {
                    "reservation_id": "r1",
                    "host_id": "other",
                    "mount": "/data",
                    "cpu_cores": 1,
                    "memory_bytes": 1,
                    "disk_bytes": 1,
                    "inodes": 1,
                    "kind": "test",
                }
            ]
        },
    )
    demand = collector._build_demand(
        None,
        admission,
        NOW,
        policy=policy,
    )
    assert demand["source"]["admission_error"] == "admission_host_unknown"
    assert demand["reservations_known"] is False


def test_build_demand_rejects_noninteger_admission_values(tmp_path):
    admission = _write_json(
        tmp_path / "admission.json",
        {
            "entries": [
                {
                    "reservation_id": "r1",
                    "host_id": "worker",
                    "cpu_cores": 1.5,
                    "memory_bytes": 0,
                    "disk_bytes": 0,
                    "inodes": 0,
                }
            ]
        },
    )
    demand = collector._build_demand(
        None,
        admission,
        NOW,
        policy=load_distributed_policy(write_policy(tmp_path)),
    )
    assert demand["source"]["admission_error"] == "admission_entries_invalid"
    assert demand["reservations_known"] is False


def test_build_demand_rejects_missing_reservation_counters(tmp_path):
    admission = _write_json(
        tmp_path / "admission.json",
        {
            "entries": [
                {
                    "reservation_id": "r1",
                    "host_id": "worker",
                    "mount": "/data",
                }
            ]
        },
    )
    demand = collector._build_demand(
        None,
        admission,
        NOW,
        policy=load_distributed_policy(write_policy(tmp_path)),
    )
    assert demand["source"]["admission_error"] == "admission_entries_invalid"
    assert demand["reservations_known"] is False


def test_build_demand_accepts_explicit_zero_reservation_counters(tmp_path):
    admission = _write_json(
        tmp_path / "admission.json",
        {
            "entries": [
                {
                    "reservation_id": "r1",
                    "host_id": "worker",
                    "mount": "/data",
                    "cpu_cores": 0,
                    "memory_bytes": 0,
                    "disk_bytes": 0,
                    "inodes": 0,
                }
            ]
        },
    )
    demand = collector._build_demand(
        None,
        admission,
        NOW,
        policy=load_distributed_policy(write_policy(tmp_path)),
    )
    assert demand["source"].get("admission_error") is None
    assert demand["reservations_known"] is True


def test_host_probe_rejects_empty_probe_paths(capsys):
    encoded = base64.b64encode(b"[]").decode("ascii")
    assert host_probe.main(["--probe-paths", encoded]) == 2
    assert "probe_paths_must_be_nonempty" in capsys.readouterr().out


def test_host_mapping_marks_writable_probe_failures_degraded_not_trusted_loss(
    tmp_path,
):
    raw = _raw_probe(
        writable_errors={"/data": "read-only filesystem"},
        writable=False,
    )
    mapping = collector._host_mapping(
        load_distributed_policy(write_policy(tmp_path)).hosts["worker"],
        raw,
        collector._build_demand(None, None, NOW),
        True,
    )
    assert mapping["health"] == "degraded"
    assert mapping["trust"] == "trusted"
    assert any(item.startswith("writable_probe_failed:/data:") for item in mapping["warnings"])
    assert mapping["writable"] == [{"path": "/data", "writable": False}]


def test_host_mapping_rejects_probe_failure_and_hostname_mismatch(tmp_path):
    raw = _raw_probe(errors=["df_failed"])
    mapping = collector._host_mapping(
        load_distributed_policy(write_policy(tmp_path)).hosts["worker"],
        raw,
        collector._build_demand(None, None, NOW),
        True,
    )
    assert mapping["health"] == "unhealthy"
    assert mapping["trust"] == "untrusted"
    assert mapping["errors"]

    mismatch = dict(_raw_probe(), hostname="other-01")
    mapping = collector._host_mapping(
        load_distributed_policy(write_policy(tmp_path)).hosts["worker"],
        mismatch,
        collector._build_demand(None, None, NOW),
        True,
    )
    assert "hostname_mismatch" in mapping["errors"]
    assert mapping["health"] == "unhealthy"
    assert mapping["trust"] == "untrusted"


def test_collect_main_writes_bundle_and_refuses_to_overwrite_without_force(
    tmp_path, monkeypatch
):
    policy_path = write_policy()
    out = tmp_path / "bundle.json"
    raw = _raw_probe()
    monkeypatch.setattr(
        collector,
        "_collect_local",
        lambda probe_path, probe_paths_b64, timeout=60: {"ok": True, "raw": raw},
    )
    args = [
        "--policy-file",
        str(policy_path),
        "--output",
        str(out),
        "--local",
        "worker",
        "--now-epoch",
        str(NOW),
    ]
    assert collector.main(args) == 0
    bundle = json.loads(out.read_text())
    assert bundle["collection_errors"] == []
    assert bundle["policy_sha256"] == hashlib.sha256(policy_path.read_bytes()).hexdigest()
    assert bundle["hosts"][0]["host_id"] == "worker"
    assert bundle["hosts"][0]["trust"] == "trusted"
    assert bundle["hosts"][0]["health"] == "healthy"

    assert collector.main(args) == 2
    assert json.loads(out.read_text()) == bundle


def test_collect_then_plan_end_to_end_uses_collected_bundle(tmp_path, monkeypatch):
    policy_path = write_policy(tmp_path)
    bundle_path = tmp_path / "bundle.json"
    plan_path = tmp_path / "plan.json"
    queue_path = _write_json(
        tmp_path / "queue.json",
        {"observed_at": NOW, "tasks": []},
    )
    admission_path = _write_json(tmp_path / "admission.json", {"entries": []})
    monkeypatch.setattr(
        collector,
        "_collect_local",
        lambda probe_path, probe_paths_b64, timeout=60: {
            "ok": True,
            "raw": _raw_probe(),
        },
    )
    assert (
        collector.main(
            [
                "--policy-file",
                str(policy_path),
                "--output",
                str(bundle_path),
                "--local",
                "worker",
                "--queue",
                str(queue_path),
                "--admission-registry",
                str(admission_path),
                "--now-epoch",
                str(NOW),
            ]
        )
        == 0
    )
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(bundle_path),
                "--policy",
                str(policy_path),
                "--request",
                json.dumps(_request()),
                "--now-epoch",
                str(NOW),
                "--out",
                str(plan_path),
            ]
        )
        == 0
    )
    plan = json.loads(plan_path.read_text())
    assert plan["summary"]["selected"] == 1
    assert plan["summary"]["blocked"] == 0
    assert plan["summary"]["dry_run"] is True
    decision = plan["decisions"][0]
    assert decision["status"] == "selected"
    assert decision["selected_host_id"] == "worker"
    assert decision["reservation_id"]
    assert decision["dry_run"] is True


def test_planner_rejects_stale_queue_observation(tmp_path, monkeypatch):
    policy_path = write_policy(tmp_path)
    bundle_path = tmp_path / "bundle.json"
    queue_path = _write_json(
        tmp_path / "queue.json",
        {"observed_at": NOW, "tasks": []},
    )
    admission_path = _write_json(tmp_path / "admission.json", {"entries": []})
    monkeypatch.setattr(
        collector,
        "_collect_local",
        lambda probe_path, probe_paths_b64, timeout=60: {
            "ok": True,
            "raw": _raw_probe(),
        },
    )
    assert (
        collector.main(
            [
                "--policy-file",
                str(policy_path),
                "--output",
                str(bundle_path),
                "--local",
                "worker",
                "--queue",
                str(queue_path),
                "--admission-registry",
                str(admission_path),
                "--now-epoch",
                str(NOW),
            ]
        )
        == 0
    )
    bundle = json.loads(bundle_path.read_text())
    assert bundle["demand"]["queue"]["observed_at_epoch"] == NOW
    bundle["demand"]["queue"]["observed_at_epoch"] = NOW - 301
    bundle_path.write_text(json.dumps(bundle, sort_keys=True) + "\n", encoding="utf-8")
    policy = load_distributed_policy(policy_path)
    with pytest.raises(ValueError, match="bundle_queue_stale"):
        plan_placement._load_bundle(
            bundle_path.read_bytes(),
            bundle_path,
            policy,
            300,
            NOW,
            hashlib.sha256(policy_path.read_bytes()).hexdigest(),
        )


def test_collect_main_refuses_output_that_would_clobber_inputs(tmp_path, monkeypatch):
    policy_path = write_policy()
    queue = _write_json(tmp_path / "queue.json", {"tasks": []})
    monkeypatch.setattr(
        collector,
        "_collect_local",
        lambda probe_path, probe_paths_b64, timeout=60: {"ok": True, "raw": _raw_probe()},
    )
    assert (
        collector.main(
            [
                "--policy-file",
                str(policy_path),
                "--output",
                str(policy_path),
                "--local",
                "worker",
                "--now-epoch",
                str(NOW),
            ]
        )
        == 2
    )
    assert (
        collector.main(
            [
                "--policy-file",
                str(policy_path),
                "--output",
                str(queue),
                "--queue",
                str(queue),
                "--local",
                "worker",
                "--now-epoch",
                str(NOW),
            ]
        )
        == 2
    )
    assert json.loads(queue.read_text()) == {"tasks": []}
    probe_path = Path(collector.__file__).with_name("host_probe.py")
    probe_before = probe_path.read_bytes()
    assert (
        collector.main(
            [
                "--policy-file",
                str(policy_path),
                "--output",
                str(probe_path),
                "--local",
                "worker",
                "--now-epoch",
                str(NOW),
            ]
        )
        == 2
    )
    assert probe_path.read_bytes() == probe_before


def test_collect_main_reports_missing_target_and_duplicate_or_invalid_targets(
    tmp_path, monkeypatch, capsys
):
    policy_path = write_policy()
    out = tmp_path / "bundle.json"
    monkeypatch.setattr(
        collector,
        "_collect_local",
        lambda probe_path, probe_paths_b64, timeout=60: {"ok": True, "raw": _raw_probe()},
    )
    assert (
        collector.main(
            [
                "--policy-file",
                str(policy_path),
                "--output",
                str(out),
                "--now-epoch",
                str(NOW),
            ]
        )
        == 2
    )
    bundle = json.loads(out.read_text())
    assert bundle["collection_errors"] == [{"host_id": "worker", "error": "missing_target"}]

    assert (
        collector.main(
            [
                "--policy-file",
                str(policy_path),
                "--output",
                str(tmp_path / "duplicate.json"),
                "--local",
                "worker",
                "--ssh",
                "worker=user:host:22:/key",
                "--now-epoch",
                str(NOW),
            ]
        )
        == 2
    )
    assert "duplicate_target:worker" in capsys.readouterr().out
    assert not (tmp_path / "duplicate.json").exists()


def test_collect_main_reports_invalid_ssh_spec_cleanly(tmp_path, capsys):
    policy_path = write_policy()
    out = tmp_path / "bundle.json"
    assert (
        collector.main(
            [
                "--policy-file",
                str(policy_path),
                "--output",
                str(out),
                "--ssh",
                "not-a-spec",
                "--now-epoch",
                str(NOW),
            ]
        )
        == 2
    )
    assert "invalid --ssh spec" in capsys.readouterr().out
    assert not out.exists()


def test_plan_main_selects_from_bundle_and_writes_dry_run(tmp_path):
    policy_path = write_policy()
    raw = _raw_probe()
    inventory = _inventory_from_raw(raw)
    bundle_path = _write_json(
        tmp_path / "bundle.json",
        _bundle(policy_path, [inventory]),
    )
    out = tmp_path / "plan.json"
    request = json.dumps(
        {
            "task_id": "task-1",
            "task_kind": "test",
            "required_cpu": 1,
            "required_memory_bytes": 1024,
            "required_disk_bytes": 1024,
            "required_inodes": 1,
        }
    )
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(bundle_path),
                "--policy",
                str(policy_path),
                "--request",
                request,
                "--now-epoch",
                str(NOW),
                "--max-age-seconds",
                "300",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    plan = json.loads(out.read_text())
    assert plan["schema_version"] == "herdr-placement-dry-run-1"
    assert plan["summary"]["selected"] == 1
    assert plan["summary"]["blocked"] == 0
    assert plan["summary"]["dry_run"] is True
    assert plan["summary"]["admission_required"] is True
    decision = plan["decisions"][0]
    assert decision["status"] == "selected"
    assert decision["selected_host_id"] == "worker"
    assert decision["reservation_id"] is not None
    assert decision["dry_run"] is True
    assert decision["admission_required"] is True
    assert decision["recheck_before_reservation"] is True


def test_plan_main_does_not_reuse_previous_reservation_for_blocked_task(
    tmp_path, capsys
):
    policy_path = write_policy()
    inventory = _inventory_from_raw(_raw_probe())
    bundle_path = _write_json(
        tmp_path / "bundle.json",
        _bundle(policy_path, [inventory]),
    )
    tasks_path = _write_json(
        tmp_path / "tasks.json",
        [
            _request(),
            {
                **_request(),
                "task_id": "task-2",
                "required_cpu": 100,
            },
        ],
    )
    out = tmp_path / "plan.json"
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(bundle_path),
                "--policy",
                str(policy_path),
                "--tasks-file",
                str(tasks_path),
                "--now-epoch",
                str(NOW),
                "--out",
                str(out),
            ]
        )
        == 0
    )
    plan = json.loads(out.read_text())
    assert plan["summary"]["selected"] == 1
    assert plan["summary"]["blocked"] == 1
    assert plan["decisions"][0]["reservation_id"]
    assert plan["decisions"][1]["reservation_id"] is None


def test_plan_main_reports_unwritable_output_cleanly(tmp_path, capsys):
    policy_path = write_policy()
    inventory = _inventory_from_raw(_raw_probe())
    bundle_path = _write_json(
        tmp_path / "bundle.json",
        _bundle(policy_path, [inventory]),
    )
    out = tmp_path / "blocker" / "out.json"
    (tmp_path / "blocker").write_text("not a directory", encoding="utf-8")
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(bundle_path),
                "--policy",
                str(policy_path),
                "--request",
                json.dumps(_request()),
                "--now-epoch",
                str(NOW),
                "--out",
                str(out),
            ]
        )
        == 2
    )
    assert "output_write_failed" in capsys.readouterr().out


def test_plan_main_rejects_inventory_that_disagrees_with_policy(tmp_path, capsys):
    policy_path = write_policy(tmp_path)
    bundle_path = tmp_path / "bundle.json"
    out = tmp_path / "out.json"
    cases = [
        ("hostname", "evil.example", "bundle_hostname_mismatch"),
        ("roles", ("control_plane",), "bundle_host_policy_mismatch"),
        ("planning_reserve_bytes", 12345, "bundle_planning_reserve_mismatch"),
    ]
    for field, value, expected in cases:
        inventory_data = dict(_inventory_from_raw(_raw_probe()))
        inventory_data[field] = list(value) if field == "roles" else value
        bundle_path.write_text(
            json.dumps(_bundle(policy_path, [inventory_data])),
            encoding="utf-8",
        )
        assert (
            plan_placement.main(
                [
                    "--inventory",
                    str(bundle_path),
                    "--policy",
                    str(policy_path),
                    "--request",
                    json.dumps(_request()),
                    "--now-epoch",
                    str(NOW),
                    "--out",
                    str(out),
                ]
            )
            == 2
        )
        assert expected in capsys.readouterr().out
        assert not out.exists()


def test_plan_main_rejects_stale_future_or_malformed_bundles(tmp_path, capsys):
    policy_path = write_policy()
    inventory = _inventory_from_raw(_raw_probe())

    stale = _write_json(
        tmp_path / "stale.json",
        _bundle(policy_path, [inventory], now=NOW - 301),
    )
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(stale),
                "--policy",
                str(policy_path),
                "--request",
                json.dumps(_request()),
                "--now-epoch",
                str(NOW),
                "--max-age-seconds",
                "300",
            ]
        )
        == 2
    )
    # The exact error is printed as JSON and contains no stack trace.
    assert "bundle_stale" in capsys.readouterr().out

    future = _write_json(
        tmp_path / "future.json",
        _bundle(policy_path, [inventory], now=NOW + 31),
    )
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(future),
                "--policy",
                str(policy_path),
                "--request",
                json.dumps(_request()),
                "--now-epoch",
                str(NOW),
                "--max-age-seconds",
                "300",
            ]
        )
        == 2
    )
    assert "bundle_stale" in capsys.readouterr().out

    with_errors = _write_json(
        tmp_path / "errors.json",
        _bundle(policy_path, [inventory], errors=[{"host_id": "worker", "error": "x"}]),
    )
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(with_errors),
                "--policy",
                str(policy_path),
                "--request",
                json.dumps(_request()),
                "--now-epoch",
                str(NOW),
            ]
        )
        == 2
    )
    assert "bundle_has_collection_errors" in capsys.readouterr().out


def test_plan_main_rejects_policy_hash_mismatch_duplicate_or_nondict_hosts(tmp_path, capsys):
    policy_path = write_policy()
    inventory = _inventory_from_raw(_raw_probe())
    bundle_path = _write_json(
        tmp_path / "bundle.json",
        _bundle(
            policy_path,
            [inventory],
            policy_sha256="0" * 64,
        ),
    )
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(bundle_path),
                "--policy",
                str(policy_path),
                "--request",
                json.dumps(_request()),
                "--now-epoch",
                str(NOW),
            ]
        )
        == 2
    )
    assert "bundle_policy_sha256_mismatch" in capsys.readouterr().out

    bad_hosts = _write_json(
        tmp_path / "bad-hosts.json",
        _bundle(policy_path, ["not-an-object"]),
    )
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(bad_hosts),
                "--policy",
                str(policy_path),
                "--request",
                json.dumps(_request()),
                "--now-epoch",
                str(NOW),
            ]
        )
        == 2
    )
    assert "bundle_host_must_be_object" in capsys.readouterr().out

    duplicate = _write_json(
        tmp_path / "duplicate.json",
        _bundle(policy_path, [inventory, inventory]),
    )
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(duplicate),
                "--policy",
                str(policy_path),
                "--request",
                json.dumps(_request()),
                "--now-epoch",
                str(NOW),
            ]
        )
        == 2
    )
    assert "bundle_has_duplicate_host_ids" in capsys.readouterr().out


def test_plan_main_rejects_output_that_overwrites_inputs_and_existing_output(
    tmp_path,
):
    policy_path = write_policy()
    inventory = _inventory_from_raw(_raw_probe())
    bundle_path = _write_json(
        tmp_path / "bundle.json",
        _bundle(policy_path, [inventory]),
    )
    request = json.dumps(_request())
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(bundle_path),
                "--policy",
                str(policy_path),
                "--request",
                request,
                "--now-epoch",
                str(NOW),
                "--out",
                str(bundle_path),
            ]
        )
        == 2
    )
    assert (tmp_path / "bundle.json").exists()
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(bundle_path),
                "--policy",
                str(policy_path),
                "--request",
                request,
                "--now-epoch",
                str(NOW),
                "--out",
                str(policy_path),
            ]
        )
        == 2
    )
    assert policy_path.exists()

    out = _write_json(tmp_path / "existing.json", {"keep": True})
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(bundle_path),
                "--policy",
                str(policy_path),
                "--request",
                request,
                "--now-epoch",
                str(NOW),
                "--out",
                str(out),
            ]
        )
        == 2
    )
    assert json.loads(out.read_text()) == {"keep": True}
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(bundle_path),
                "--policy",
                str(policy_path),
                "--request",
                request,
                "--now-epoch",
                str(NOW),
                "--out",
                str(out),
                "--force",
            ]
        )
        == 0
    )
    assert json.loads(out.read_text())["schema_version"] == "herdr-placement-dry-run-1"


def test_plan_main_rejects_bad_tasks_and_missing_inputs(tmp_path, capsys):
    policy_path = write_policy()
    inventory = _inventory_from_raw(_raw_probe())
    bundle_path = _write_json(
        tmp_path / "bundle.json",
        _bundle(policy_path, [inventory]),
    )
    assert (
        plan_placement.main(
            [
                "--inventory",
                str(bundle_path),
                "--policy",
                str(policy_path),
                "--now-epoch",
                str(NOW),
            ]
        )
        == 2
    )
    assert "tasks_file_or_request_required" in capsys.readouterr().out

    assert (
        plan_placement.main(
            [
                "--inventory",
                str(bundle_path),
                "--policy",
                str(policy_path),
                "--request",
                "{not json",
                "--now-epoch",
                str(NOW),
            ]
        )
        == 2
    )
    assert "invalid_request_json" in capsys.readouterr().out

    assert (
        plan_placement.main(
            [
                "--inventory",
                str(tmp_path / "missing.json"),
                "--policy",
                str(policy_path),
                "--request",
                json.dumps(_request()),
                "--now-epoch",
                str(NOW),
            ]
        )
        == 2
    )
    assert "invalid_json" in capsys.readouterr().out


def _request() -> dict:
    return {
        "task_id": "task-1",
        "task_kind": "test",
        "required_cpu": 1,
        "required_memory_bytes": 1024,
        "required_disk_bytes": 1024,
        "required_inodes": 1,
    }

def test_collector_rejects_non_object_probe_without_crashing(tmp_path, monkeypatch):
    policy_path = write_policy(tmp_path)
    output = tmp_path / "bundle.json"
    monkeypatch.setattr(
        collector, "_collect_local",
        lambda *args, **kwargs: {"ok": True, "raw": []},
    )
    rc = collector.main([
        "--policy-file", str(policy_path), "--output", str(output),
        "--local", "worker", "--now-epoch", str(NOW),
    ])
    assert rc == 2
    bundle = json.loads(output.read_text())
    assert bundle["collection_errors"] == [
        {"host_id": "worker", "error": "probe_root_must_be_object"}
    ]


def test_planner_protects_tasks_file_even_with_force(tmp_path):
    policy_path = write_policy(tmp_path)
    inventory = _inventory_from_raw(_raw_probe())
    bundle_path = _write_json(tmp_path / "bundle.json", _bundle(policy_path, [inventory]))
    tasks_path = _write_json(tmp_path / "tasks.json", [_request()])
    original = tasks_path.read_bytes()
    rc = plan_placement.main([
        "--inventory", str(bundle_path), "--policy", str(policy_path),
        "--tasks-file", str(tasks_path), "--now-epoch", str(NOW),
        "--out", str(tasks_path), "--force",
    ])
    assert rc == 2
    assert tasks_path.read_bytes() == original


def _host_policy(hostname: str, paths: list[str]) -> dict:
    return {
        "hostname": hostname,
        "roles": ["execution"],
        "allowed_task_kinds": ["test"],
        "planning_reserve_bytes": 0,
        "writable_probe_paths": paths,
        "data_cost_microusd_per_gib": 0,
    }


def test_collect_host_probe_paths_are_scoped_per_host(tmp_path, monkeypatch):
    policy_data = _policy()
    policy_data["hosts"] = {
        "worker-a": _host_policy("worker-a-01", ["/data"]),
        "worker-b": _host_policy("worker-b-01", ["/scratch"]),
    }
    policy_path = write_policy(tmp_path, policy_data)
    seen: set[tuple[str, ...]] = set()

    def fake_collect(_probe_path, probe_paths_b64, timeout=60):
        paths = tuple(json.loads(base64.b64decode(probe_paths_b64)))
        seen.add(paths)
        if paths == ("/scratch",):
            raw = _raw_probe(hostname="worker-b-01")
            raw["writable"] = [{"path": "/scratch", "writable": True}]
            raw["disks"] = [_disk(mount="/scratch")]
            raw["measurement_id"] = host_probe.compute_measurement_id(raw)
        else:
            raw = _raw_probe(hostname="worker-a-01")
        return {"ok": True, "raw": raw}

    monkeypatch.setattr(collector, "_collect_local", fake_collect)
    output = tmp_path / "bundle.json"
    rc = collector.main([
        "--policy-file", str(policy_path), "--output", str(output),
        "--local", "worker-a", "--local", "worker-b", "--now-epoch", str(NOW),
    ])
    assert rc == 0
    assert seen == {("/data",), ("/scratch",)}
    bundle = json.loads(output.read_text())
    assert [host["host_id"] for host in bundle["hosts"]] == ["worker-a", "worker-b"]
    by_host = {host["host_id"]: host for host in bundle["hosts"]}
    assert [path["path"] for path in by_host["worker-a"]["writable"]] == ["/data"]
    assert [path["path"] for path in by_host["worker-b"]["writable"]] == ["/scratch"]


def test_collect_policy_sha256_comes_from_the_validated_bytes(tmp_path, monkeypatch):
    policy_path = write_policy(tmp_path)
    validated_bytes = policy_path.read_bytes()
    rotated_path = tmp_path / "policy_rotated.json"
    rotated_path.write_text(
        json.dumps({**_policy(), "inode_reserve": 5000}, sort_keys=True),
        encoding="utf-8",
    )
    rotated_bytes = rotated_path.read_bytes()
    assert rotated_bytes != validated_bytes

    policy_reads: list[Path] = []
    real_read_bytes = Path.read_bytes

    def read_bytes(path: Path):
        if path == policy_path.resolve():
            policy_reads.append(path)
            if len(policy_reads) == 1:
                return validated_bytes
            return rotated_bytes
        return real_read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(
        collector, "_collect_local",
        lambda *args, **kwargs: {"ok": True, "raw": _raw_probe(hostname="worker-01")},
    )
    output = tmp_path / "bundle.json"
    rc = collector.main([
        "--policy-file", str(policy_path), "--output", str(output),
        "--local", "worker", "--now-epoch", str(NOW),
    ])
    assert rc == 0
    assert len(policy_reads) == 1
    bundle = json.loads(output.read_text())
    assert bundle["policy_sha256"] == hashlib.sha256(validated_bytes).hexdigest()
    assert bundle["policy_sha256"] != hashlib.sha256(rotated_bytes).hexdigest()


def test_only_an_unclaimed_scheduler_pending_task_is_idle(tmp_path):
    pending = {
        "task_id": "t", "state": "pending", "attempt_state": "dispatching",
        "run_token": None, "agent_id": None, "ownership_reservation": None,
        "execution_agent": None, "execution_pane": None, "execution_marker": None,
        "economic_delivery_attempted": None, "pane_split_started": None,
        "idempotency_key": None, "observed_execution": "unavailable",
        "pre_delivery_agent_start_attempted": False, "pre_delivery_pane_creation_attempted": False,
        "attempts": 0, "fencing_token": 0,
    }

    def observe(task):
        path = _write_json(tmp_path / "queue.json", {"observed_at": NOW, "tasks": [task]})
        return collector._build_demand(path, None, NOW)["active_tasks_known"]

    assert observe(pending)
    assert observe({**pending, "agent_id": "agent-task-1", "fencing_token": 7})
    assert not observe({"task_id": "t", "state": "pending"})
    for field, value in (("run_token","x"), ("ownership_reservation","held"), ("attempts",1),
                         ("fencing_token",1), ("economic_delivery_attempted",True)):
        assert not observe({**pending, field: value})
    assert not observe({"state": "blocked", "task_id": "t", "run_token": "x"})
    for marker in ({"attempt_state": "delivery_uncertain"}, {"attempt_state": "terminal_unknown"},
                   {"delivery_terminal_unknown": {}}):
        assert not observe({"state": "blocked", "task_id": "t", "cleanup_complete": True, **marker})


def test_degraded_mode_isolates_only_attributed_peer_outage(tmp_path, monkeypatch):
    policy = _policy()
    policy["hosts"]["archive"] = _host_policy("archive-01", ["/data"])
    path = write_policy(tmp_path, policy)
    queue = _write_json(tmp_path / "queue.json", {"observed_at": NOW, "tasks": []})
    admission = _write_json(tmp_path / "admission.json", {"observed_at": NOW, "entries": []})
    bundle_path = tmp_path / "bundle.json"
    output = tmp_path / "plan.json"
    monkeypatch.setattr(collector, "_collect_local", lambda *a: {"ok": True, "raw": _raw_probe()})
    monkeypatch.setattr(collector, "_collect_ssh", lambda *a: {"ok": False, "error": "remote_probe_timeout"})
    args = [
        "--policy-file", str(path), "--output", str(bundle_path), "--local", "worker",
        "--ssh", "archive=user:host:22:/private-key-path", "--now-epoch", str(NOW),
        "--queue", str(queue), "--admission-registry", str(admission), "--force",
    ]
    assert collector.main(args) == 2
    assert collector.main([*args, "--allow-unavailable-peers"]) == 0
    assert "/private-key-path" not in bundle_path.read_text()
    bundle = json.loads(bundle_path.read_text())
    assert bundle["collection_errors"] == [{"host_id": "archive", "error": "remote_probe_timeout"}]
    tasks = _write_json(tmp_path / "tasks.json", [
        _request(), {**_request(), "task_id": "second", "data_local_host": "archive"},
    ])
    command = [
        "--inventory", str(bundle_path), "--policy", str(path), "--tasks-file", str(tasks),
        "--now-epoch", str(NOW), "--out", str(output), "--force",
    ]
    assert plan_placement.main(command) == 2
    command += ["--allow-unavailable-peers"]
    assert plan_placement.main(command) == 0
    result = json.loads(output.read_text())
    assert result["summary"]["unavailable_peers"] == ["archive"]
    assert result["decisions"][0]["selected_host_id"] == "worker"
    assert result["decisions"][1]["reasons"] == ["data_source_unavailable"]
    assert result["decisions"][1]["reservation_id"] is None

    for error in ("hostname_mismatch", "remote_probe_exit_255:auth", "missing_target"):
        altered = {**bundle, "collection_errors": [{"host_id": "archive", "error": error}]}
        _write_json(bundle_path, altered)
        assert plan_placement.main(command) == 2
    for name in ("active_tasks_known", "reservations_known"):
        _write_json(bundle_path, {**bundle, "demand": {**bundle["demand"], name: False}})
        assert plan_placement.main(command) == 2
    for stamp in (None, NOW - 301, NOW + 31):
        _write_json(admission, {"observed_at": stamp, "entries": []})
        assert collector.main([*args, "--allow-unavailable-peers"]) == 2
        assert plan_placement.main(command) == 2


def test_collector_rejects_changed_measurement(tmp_path, monkeypatch):
    raw = _raw_probe()
    raw["memory"]["available_bytes"] += 1
    monkeypatch.setattr(collector, "_collect_local", lambda *a: {"ok": True, "raw": raw})
    out = tmp_path / "out.json"
    args = ["--policy-file", str(write_policy(tmp_path)), "--local", "worker", "--output", str(out)]
    assert collector.main(args) == 2
    assert json.loads(out.read_text())["collection_errors"][0]["error"] == "probe_measurement_invalid"


def test_fleet_attempt_correlated_exactly_once_and_expiry_rechecked(tmp_path, monkeypatch):
    policy_path = write_policy(tmp_path)
    queue = tmp_path / "queue.json"
    admission = tmp_path / "registry.json"
    bundle = tmp_path / "bundle.json"
    out = tmp_path / "output.json"
    identity = {"task_id": "a", "agent_id": "agent-a", "run_token": "opaque", "fencing_token": 7}
    row = {
        **identity, "reservation_id": "r-a", "host_id": "worker", "mount": "/data", "repo": "a/b",
        "issue": "1", "lease_until": NOW + 8, "kind": "fleet", "cpu_cores": 5, "memory_bytes": 1024,
        "disk_bytes": 4 * GIB, "inodes": 101,
    }
    running = {**identity, "state": "running", "attempt_state": "accepted"}
    _write_json(queue, {"observed_at": NOW, "tasks": [running]})
    _write_json(admission, {"version": 1, "observed_at_epoch": NOW, "entries": [row]})
    monkeypatch.setattr(collector, "_collect_local", lambda *a: {"ok": True, "raw": _raw_probe()})
    assert collector.main(["--policy-file", str(policy_path), "--output", str(bundle),
                           "--local", "worker", "--queue", str(queue), "--admission-registry", str(admission),
                           "--now-epoch", str(NOW)]) == 0
    demand = json.loads(bundle.read_text())["demand"]
    assert demand["active_tasks_known"] and demand["reservations_known"]
    assert demand["active_tasks"] == [] and demand["unassigned_active_tasks"] == 0
    assert "opaque" not in bundle.read_text()
    tasks = _write_json(tmp_path / "tasks.json", [
        {**_request(), "task_id": "a"}, {**_request(), "task_id": "b", "required_cpu": 3},
        {**_request(), "task_id": "c", "required_cpu": 1},
    ])
    args = ["--inventory", str(bundle), "--policy", str(policy_path), "--tasks-file", str(tasks),
            "--out", str(out), "--force", "--now-epoch"]
    assert plan_placement.main([*args, str(NOW)]) == 0
    decisions = json.loads(out.read_text())["decisions"]
    assert decisions[0]["reasons"] == ["task_already_active"]
    assert decisions[1]["status"] == "selected"
    assert decisions[1]["candidates"][0]["cpu_headroom"] == 0
    assert decisions[2]["status"] == "blocked"
    assert plan_placement.main([*args, str(NOW+8)]) == 2
    _write_json(queue, {"version": 3, "observed_at": NOW, "tasks": [running]})
    capped = collector._build_demand(queue, admission, NOW)
    assert not capped["active_tasks_known"] and not capped["reservations_known"]
    _write_json(queue, {"observed_at": NOW, "tasks": [{**running, "state": "unknown"}]})
    assert not collector._build_demand(queue, admission, NOW)["reservations_known"]
    _write_json(queue, {"observed_at": NOW, "tasks": [running]})
    for altered in ({"run_token": "next"}, {"run_token": ""}, {"fencing_token": True},
                    {"agent_id": "wrong"}, {"task_id": "wrong"}, {"lease_until": NOW}):
        _write_json(admission, {"observed_at_epoch": NOW, "entries": [{**row, **altered}]})
        demand = collector._build_demand(queue, admission, NOW)
        assert not demand["active_tasks_known"] and not demand["reservations_known"]
    for stamp, records in ((NOW - 301, [row]), (NOW, [row, row]),
                           (NOW, [row, {**row, "reservation_id": "r2", "run_token": "old"}])):
        _write_json(admission, {"observed_at_epoch": stamp, "entries": records})
        demand = collector._build_demand(queue, admission, NOW)
        assert not demand["active_tasks_known"] and not demand["reservations_known"]


def test_external_parent_and_child_charge_once_across_replay(tmp_path, monkeypatch):
    from herdr.scheduler import AuditLog, ChildProposal, DynamicChildScheduler

    def scheduler():
        return DynamicChildScheduler(clock=lambda: NOW, audit_log=AuditLog(tmp_path / "graph.jsonl"))

    graph = scheduler()
    root = graph.register_external_parent_attempt(
        task_id="parent", run_token="opaque-parent", idempotency_key="key", agent_name="owner",
        pane_id="one", marker="m", repo="a/b", issue="1", role="writer",
        tools=("read_file",), permissions=(), policy_profile="test",
    )
    policy_path = write_policy(tmp_path)
    policy = load_distributed_policy(policy_path)
    queue, admission = tmp_path / "queue.json", tmp_path / "admission.json"
    bundle, output = tmp_path / "bundle.json", tmp_path / "plan.json"
    parent = {
        "task_id": root.id, "agent_id": root.agent_id, "run_token": root.run_token,
        "fencing_token": root.fencing_token, "host_id": "worker", "machine_id": "machine-1",
        "device": 4242, "fsid": 4242, "mount": "/data", "observed_at_epoch": NOW - 298,
        "cpu_cores": 2, "memory_bytes": GIB, "disk_bytes": GIB, "inodes": 100,
    }
    snapshot = {"version": 1, "observed_at_epoch": NOW, "entries": []}
    _write_json(queue, graph.snapshot())
    _write_json(admission, snapshot)
    assert not collector._build_demand(queue, admission, NOW, policy=policy)["active_tasks_known"]
    snapshot["external_parents"] = [parent]
    _write_json(admission, snapshot)
    assert collector._build_demand(queue, admission, NOW, policy=policy)["active_tasks_known"]

    proposal = ChildProposal("writer", ("read_file",), "reader", ("read_file",), child_task="read")
    child = graph.delegate_child(root.id, root.run_token, "first", proposal)
    pending = graph.delegate_child(root.id, root.run_token, "second", proposal)
    lease, = graph.dispatch(task_ids={child.id})
    running = graph.record_for(child.id)
    snapshot["entries"] = [{
        "reservation_id": "r-child", "repo": "a/b", "issue": "1", "task_id": child.id,
        "agent_id": lease.agent_id, "fencing_token": lease.fencing_token, "run_token": running.run_token,
        "lease_until": lease.lease_until, "kind": "fleet", "host_id": "worker", "mount": "/data",
        "cpu_cores": 5, "memory_bytes": GIB, "disk_bytes": GIB, "inodes": 1,
    }]
    _write_json(admission, snapshot)
    tasks = _write_json(tmp_path / "tasks.json", [
        {**_request(), "task_id": root.id}, {**_request(), "task_id": child.id},
        {**_request(), "task_id": pending.id}, {**_request(), "task_id": "overflow"},
    ])
    monkeypatch.setattr(collector, "_collect_local", lambda *a: {"ok": True, "raw": _raw_probe()})
    collect = ["--policy-file", str(policy_path), "--output", str(bundle), "--force",
               "--local", "worker", "--queue", str(queue), "--admission-registry", str(admission),
               "--now-epoch", str(NOW)]
    plan = ["--inventory", str(bundle), "--policy", str(policy_path), "--tasks-file", str(tasks),
            "--out", str(output), "--force", "--now-epoch"]
    restored = scheduler()
    restored.replay()
    for current in (graph, restored):
        _write_json(queue, current.snapshot())
        assert collector.main(collect) == 0
        payload = json.loads(bundle.read_text())
        assert len(payload["hosts"][0]["active_tasks"]) == len(payload["hosts"][0]["reservations"]) == 1
        assert root.run_token not in bundle.read_text() and running.run_token not in bundle.read_text()
        assert plan_placement.main([*plan, str(NOW)]) == 0
        decisions = json.loads(output.read_text())["decisions"]
        assert all(d["reasons"] == ["task_already_active"] for d in decisions[:2])
        assert decisions[2]["status"] == "selected" and decisions[2]["candidates"][0]["cpu_headroom"] == 0
        assert decisions[3]["status"] == "blocked"
        assert plan_placement.main([*plan, str(NOW + 3)]) == 2

    for change in ({"run_token": "late"}, {"fencing_token": True}, {"host_id": "other"},
                   {"cpu_cores": 0}, {"memory_bytes": None}, {"observed_at_epoch": NOW - 301}):
        _write_json(admission, {**snapshot, "external_parents": [{**parent, **change}]})
        assert not collector._build_demand(queue, admission, NOW, policy=policy)["active_tasks_known"]
    _write_json(admission, snapshot)
    for field, value in (("machine_id", "replaced"), ("fsid", 111)):
        _write_json(admission, {**snapshot, "external_parents": [{**parent, field: value}]})
        assert collector.main(collect) == 2
        invalid = json.loads(bundle.read_text())
        assert invalid["demand"]["active_tasks_known"] is False
        assert invalid["hosts"][0]["active_tasks_known"] is False
        assert invalid["demand"]["source"]["fleet_error"] == "bundle_external_parent_unverified"
        assert plan_placement.main([*plan, str(NOW)]) == 2
        _write_json(admission, snapshot)
        _write_json(bundle, payload)
        candidate = json.loads(bundle.read_text())
        candidate["demand"]["external_parent_bindings"][root.id][field] = value
        _write_json(bundle, candidate)
        assert plan_placement.main([*plan, str(NOW)]) == 2
        _write_json(bundle, payload)
    for change in ({"holder": "ordinary"}, {"lease_until": NOW}, {"fencing_token": 999}):
        altered = graph.snapshot()
        next(row for row in altered["agents"] if row["task_id"] == root.id).update(change)
        _write_json(queue, altered)
        assert not collector._build_demand(queue, admission, NOW, policy=policy)["active_tasks_known"]
