#!/usr/bin/env python3
"""Collect a read-only distributed inventory bundle.

The collector probes every configured host with ``host_probe.py``, summarizes
the existing queue/admission state, and writes one deterministic JSON bundle.
It never dispatches, reserves, cleans, moves or admits work.  Collection errors
are recorded, not hidden: the placement CLI refuses a bundle with errors.

The remote transport is strict host-key checking and batch mode.  No password,
passphrase or secret is read or printed by this collector.
"""
from __future__ import annotations

import argparse
import base64
import dataclasses
import hashlib
import json
import math
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import host_probe  # noqa: E402
from herdr.distributed_policy import (  # noqa: E402
    HostRoleConfig,
    DistributedPolicy,
    PolicyError,
    load_distributed_policy_bytes,
)
from herdr.host_inventory import (  # noqa: E402
    ActiveTask,
    HostInventory,
    Reservation,
    inventory_from_mapping,
)

BUNDLE_SCHEMA = "herdr-distributed-inventory-bundle-1"
COLLECTOR_VERSION = "1"
QUEUE_MAX_AGE_SECONDS = 300
QUEUE_SKEW_SECONDS = 30
TERMINAL_STATES = {
    "blocked",
    "cancelled",
    "cancelled_by_user",
    "canceled",
    "done",
    "failed",
    "skipped",
}


def _b64_paths(paths: list[str]) -> str:
    return base64.b64encode(
        json.dumps(paths, separators=(",", ":")).encode("utf-8")
    ).decode("ascii")


def _load_policy(path: Path) -> tuple[DistributedPolicy, str]:
    """Read, validate and hash the policy from one immutable byte buffer."""
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise PolicyError(f"policy_unreadable:{path}") from error
    return load_distributed_policy_bytes(raw), hashlib.sha256(raw).hexdigest()


def _parse_ssh_spec(spec: str) -> dict[str, Any]:
    try:
        host_id, rest = spec.split("=", 1)
        user, host, port, key = rest.split(":", 3)
        return {
            "local": False,
            "user": user,
            "host": host,
            "port": int(port),
            "key": key,
        }
    except ValueError as error:
        raise ValueError(f"invalid --ssh spec (expected ID=USER:HOST:PORT:KEY): {spec}") from error


def _targets(args: argparse.Namespace) -> dict[str, dict[str, Any]]:
    targets: dict[str, dict[str, Any]] = {}
    for host_id in args.local:
        if host_id in targets:
            raise ValueError(f"duplicate_target:{host_id}")
        targets[host_id] = {"local": True}
    for spec in args.ssh:
        parsed = _parse_ssh_spec(spec)
        host_id = spec.split("=", 1)[0]
        if host_id in targets:
            raise ValueError(f"duplicate_target:{host_id}")
        parsed["local"] = False
        targets[host_id] = parsed
    return targets


def _collect_local(
    probe_path: Path,
    probe_paths_b64: str,
    timeout: int = 60,
) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            [sys.executable, str(probe_path), "--probe-paths", probe_paths_b64],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "local_probe_timeout"}
    if completed.returncode != 0:
        return {"ok": False, "error": f"local_probe_exit_{completed.returncode}:{completed.stderr.strip()}"}
    try:
        return {"ok": True, "raw": json.loads(completed.stdout)}
    except json.JSONDecodeError as error:
        return {"ok": False, "error": f"local_probe_invalid_json:{error}"}


def _collect_ssh(
    probe_path: Path,
    probe_source: str,
    probe_paths_b64: str,
    target: dict[str, Any],
    known_hosts: Path,
    timeout: int = 90,
) -> dict[str, Any]:
    command = [
        "ssh",
        "-i",
        target["key"],
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        f"UserKnownHostsFile={known_hosts}",
        "-p",
        str(target["port"]),
        f"{target['user']}@{target['host']}",
        "python3",
        "-",
        "--probe-paths",
        probe_paths_b64,
    ]
    try:
        completed = subprocess.run(
            command,
            input=probe_source,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "remote_probe_timeout"}
    if completed.returncode != 0:
        return {
            "ok": False,
            "error": f"remote_probe_exit_{completed.returncode}:{completed.stderr.strip()}",
        }
    try:
        return {"ok": True, "raw": json.loads(completed.stdout)}
    except json.JSONDecodeError as error:
        return {"ok": False, "error": f"remote_probe_invalid_json:{error}"}


def _reservation_int(entry: dict[str, Any], key: str) -> int:
    if key not in entry or entry[key] is None:
        raise ValueError(f"{key}_missing")
    value = entry[key]
    if type(value) is not int or value < 0:
        raise ValueError(f"{key}_must_be_a_nonnegative_integer")
    return value


def _queue_observed_epoch(queue: dict[str, Any]) -> int | None:
    """Return the queue observation epoch, or None when it is unverifiable."""
    raw = queue.get("observed_at")
    if raw is None:
        raw = queue.get("observed_at_epoch")
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        if not math.isfinite(raw):
            return None
        return int(raw)
    if isinstance(raw, str):
        text = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            parsed = None
        if parsed is not None and parsed.tzinfo is not None:
            return int(parsed.timestamp())
        # Scheduler.snapshot() emits an epoch string such as "1767225600.0";
        # accept finite numeric strings in addition to tz-aware ISO timestamps.
        try:
            value = float(text)
        except ValueError:
            return None
        if not math.isfinite(value):
            return None
        return int(value)
    return None


def _build_demand(
    queue_path: Path | None,
    admission_path: Path | None,
    now_epoch: int,
    *,
    policy: DistributedPolicy | None = None,
) -> dict[str, Any]:
    demand: dict[str, Any] = {
        "source": {},
        "observed_at_epoch": now_epoch,
        "queue": None,
        "admission_registry": None,
        "active_tasks": [],
        "reservations": [],
        "active_tasks_known": False,
        "reservations_known": False,
        "unassigned_active_tasks": 0,
        "known_active_task_ids": [],
    }
    if queue_path is not None:
        try:
            queue = json.loads(queue_path.read_bytes())
        except (OSError, json.JSONDecodeError) as error:
            demand["source"]["queue_error"] = str(error)
        else:
            if not isinstance(queue, dict):
                demand["source"]["queue_error"] = "queue_root_must_be_object"
            else:
                tasks = queue.get("tasks")
                if not isinstance(tasks, list):
                    demand["source"]["queue_error"] = "queue_tasks_not_a_list"
                else:
                    active = []
                    for task in tasks:
                        if not isinstance(task, dict):
                            active.append({})
                            continue
                        # status is the task's actual queue state; scheduler_state
                        # is issue-level intake metadata and can be "cooldown"
                        # after a terminal task. Scheduler.snapshot() exposes the
                        # lifecycle value under "state"; use it only as a fallback
                        # when neither queue field is present.
                        state = str(
                            task.get("status")
                            or task.get("scheduler_state")
                            or task.get("state")
                            or ""
                        ).strip().lower()
                        if state not in TERMINAL_STATES:
                            active.append(task)
                    observed_at_epoch = _queue_observed_epoch(queue)
                    queue_fresh = (
                        observed_at_epoch is not None
                        and now_epoch - observed_at_epoch <= QUEUE_MAX_AGE_SECONDS
                        and observed_at_epoch - now_epoch <= QUEUE_SKEW_SECONDS
                    )
                    if queue_fresh:
                        demand["source"].pop("queue_observation_error", None)
                    else:
                        demand["source"]["queue_observation_error"] = (
                            "queue_observed_at_missing_or_invalid"
                            if observed_at_epoch is None
                            else "queue_observation_stale"
                        )
                    demand["queue"] = {
                        "path": str(queue_path),
                        "observed_at": queue.get("observed_at"),
                        "observed_at_epoch": observed_at_epoch,
                        "fresh": queue_fresh,
                        "task_count": len(tasks),
                        "active_count": len(active),
                    }
                    demand["known_active_task_ids"] = [
                        str(task["task_id"])
                        for task in active
                        if isinstance(task, dict) and task.get("task_id")
                    ]
                    if not queue_fresh:
                        # A stale or unverifiable queue must not authorize dispatch.
                        demand["active_tasks_known"] = False
                        demand["unassigned_active_tasks"] = len(active)
                    elif active:
                        # The queue is a scheduler input, not a resource ledger.
                        # Without per-host requirements, assuming zero active work
                        # would be an untrusted declaration.
                        demand["active_tasks_known"] = False
                        demand["unassigned_active_tasks"] = len(active)
                    else:
                        demand["active_tasks_known"] = True
                        demand["unassigned_active_tasks"] = 0
    demand["source"]["queue"] = str(queue_path) if queue_path is not None else None

    if admission_path is not None:
        try:
            admission = json.loads(admission_path.read_bytes())
        except (OSError, json.JSONDecodeError) as error:
            demand["source"]["admission_error"] = str(error)
        else:
            if not isinstance(admission, dict):
                demand["source"]["admission_error"] = "admission_root_must_be_object"
            else:
                entries = admission.get("entries")
                if not isinstance(entries, list):
                    demand["source"]["admission_error"] = "admission_entries_not_a_list"
                else:
                    reservations: list[Reservation] = []
                    valid = True
                    for entry in entries:
                        if not isinstance(entry, dict):
                            valid = False
                            break
                        try:
                            reservations.append(
                                Reservation(
                                    reservation_id=str(entry["reservation_id"]),
                                    host_id=str(entry["host_id"]),
                                    mount=entry.get("mount"),
                                    cpu_cores=_reservation_int(entry, "cpu_cores"),
                                    memory_bytes=_reservation_int(entry, "memory_bytes"),
                                    disk_bytes=_reservation_int(entry, "disk_bytes"),
                                    inodes=_reservation_int(entry, "inodes"),
                                    kind=str(entry.get("kind", "reservation")),
                                )
                            )
                        except (KeyError, TypeError, ValueError):
                            valid = False
                            break
                    if valid:
                        unknown_admission_hosts = set()
                        if policy is not None:
                            unknown_admission_hosts = {
                                item.host_id
                                for item in reservations
                                if item.host_id not in policy.hosts
                            }
                        demand["reservations"] = [
                            dataclasses.asdict(item) for item in reservations
                        ]
                        if unknown_admission_hosts:
                            demand["source"]["admission_error"] = (
                                "admission_host_unknown"
                            )
                            demand["reservations_known"] = False
                        else:
                            demand["reservations_known"] = True
                        demand["admission_registry"] = {
                            "path": str(admission_path),
                            "entry_count": len(entries),
                        }
                    else:
                        demand["source"]["admission_error"] = "admission_entries_invalid"
        demand["source"]["admission_registry"] = str(admission_path) if admission_path is not None else None
    else:
        demand["source"]["admission_registry"] = None
    return demand


def _host_mapping(
    host: HostRoleConfig,
    raw: dict[str, Any],
    demand: dict[str, Any],
    target_local: bool,
) -> dict[str, Any]:
    errors = [str(item) for item in raw.get("errors", [])]
    warnings = [str(item) for item in raw.get("warnings", [])]
    writable_errors = raw.get("writable_errors", {})
    if not isinstance(writable_errors, dict):
        writable_errors = {}
        warnings.append("writable_errors_malformed")
    for path, reason in sorted(writable_errors.items()):
        warnings.append(f"writable_probe_failed:{path}:{reason}")

    if raw.get("probe_ok") is not True or errors:
        health = "unhealthy"
        trust = "untrusted"
    elif writable_errors:
        health = "degraded"
        trust = "trusted"
    else:
        health = "healthy"
        trust = "trusted"

    if raw.get("hostname") != host.hostname:
        health = "unhealthy"
        trust = "untrusted"
        errors.append("hostname_mismatch")

    active_tasks = tuple(
        ActiveTask(
            task_id=str(item["task_id"]),
            host_id=host.host_id,
            cpu_cores=int(item.get("cpu_cores", 0)),
            memory_bytes=int(item.get("memory_bytes", 0)),
            disk_bytes=int(item.get("disk_bytes", 0)),
            inodes=int(item.get("inodes", 0)),
            mount=item.get("mount"),
        )
        for item in demand.get("active_tasks", [])
        if item.get("host_id") == host.host_id
    )
    reservations = tuple(
        Reservation(
            reservation_id=str(item["reservation_id"]),
            host_id=host.host_id,
            mount=item.get("mount"),
            cpu_cores=int(item.get("cpu_cores", 0)),
            memory_bytes=int(item.get("memory_bytes", 0)),
            disk_bytes=int(item.get("disk_bytes", 0)),
            inodes=int(item.get("inodes", 0)),
            kind=str(item.get("kind", "reservation")),
        )
        for item in demand.get("reservations", [])
        if item.get("host_id") == host.host_id
    )

    return {
        "schema_version": "herdr-distributed-inventory-1",
        "host_id": host.host_id,
        "hostname": host.hostname,
        "machine_id": str(raw.get("machine_id", "")),
        "collected_at": str(raw.get("collected_at", "")),
        "collected_at_epoch": int(raw.get("collected_at_epoch", 0)),
        "source": "local" if target_local else "ssh",
        "trust": trust,
        "health": health,
        "roles": list(host.roles),
        "allowed_task_kinds": list(host.allowed_task_kinds),
        "cpu": raw.get("cpu", {}),
        "memory": raw.get("memory", {}),
        "disks": raw.get("disks", []),
        "writable": raw.get("writable", []),
        "ipv4": list(raw.get("ipv4", [])),
        "network_known": bool(raw.get("network_known", False)),
        "active_tasks": [dataclasses.asdict(item) for item in active_tasks],
        "reservations": [dataclasses.asdict(item) for item in reservations],
        "active_tasks_known": bool(demand["active_tasks_known"]),
        "reservations_known": bool(demand["reservations_known"]),
        "unassigned_active_tasks": int(demand["unassigned_active_tasks"]),
        "measurement_id": str(raw.get("measurement_id", "")),
        "planning_reserve_bytes": int(host.planning_reserve_bytes),
        "errors": errors,
        "warnings": warnings,
    }


def _write_atomic(path: Path, payload: dict[str, Any], *, force: bool) -> None:
    if path.exists() and not force:
        raise FileExistsError(str(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode("utf-8")
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        os.fchmod(descriptor, 0o644)
        with os.fdopen(descriptor, "wb") as handle:
            descriptor = -1
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if descriptor != -1:
            os.close(descriptor)
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--queue", type=Path)
    parser.add_argument("--admission-registry", type=Path)
    parser.add_argument("--local", action="append", default=[], metavar="HOST_ID")
    parser.add_argument(
        "--ssh",
        action="append",
        default=[],
        metavar="ID=USER:HOST:PORT:KEY",
    )
    parser.add_argument(
        "--known-hosts",
        type=Path,
        default=Path.home() / ".ssh" / "known_hosts",
    )
    parser.add_argument("--now-epoch", type=int)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)

    policy_path = args.policy_file.resolve()
    self_path = Path(__file__).resolve()
    probe_path = self_path.parent / "host_probe.py"
    protected = {policy_path, self_path, probe_path}
    for source in (args.queue, args.admission_registry):
        if source is not None:
            protected.add(source.resolve())
    if args.output.resolve() in protected:
        print(
            json.dumps(
                {"error": f"output_refuses_to_overwrite:{args.output}"},
                sort_keys=True,
            )
        )
        return 2
    try:
        policy, policy_sha256 = _load_policy(policy_path)
    except PolicyError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True))
        return 2
    try:
        probe_source = probe_path.read_text(encoding="utf-8")
    except OSError as error:
        print(json.dumps({"error": f"probe_unreadable:{error}"}, sort_keys=True))
        return 2
    try:
        targets = _targets(args)
    except ValueError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True))
        return 2
    now_epoch = int(args.now_epoch if args.now_epoch is not None else time.time())
    demand = _build_demand(
        args.queue,
        args.admission_registry,
        now_epoch,
        policy=policy,
    )
    errors: list[dict[str, str]] = []
    hosts: list[HostInventory] = []
    for host_id in sorted(policy.hosts):
        host = policy.hosts[host_id]
        probe_paths_b64 = _b64_paths(sorted(set(host.writable_probe_paths)))
        target = targets.get(host_id)
        if target is None:
            errors.append({"host_id": host_id, "error": "missing_target"})
            continue
        if target["local"]:
            result = _collect_local(probe_path, probe_paths_b64)
        else:
            result = _collect_ssh(
                probe_path,
                probe_source,
                probe_paths_b64,
                target,
                args.known_hosts,
            )
        if not result.get("ok"):
            errors.append({"host_id": host_id, "error": str(result.get("error", "collection_failed"))})
            continue
        raw = result.get("raw")
        if not isinstance(raw, dict):
            errors.append({"host_id": host_id, "error": "probe_root_must_be_object"})
            continue
        if raw.get("hostname") != host.hostname:
            errors.append(
                {
                    "host_id": host_id,
                    "error": f"hostname_mismatch:{raw.get('hostname')}:{host.hostname}",
                }
            )
            continue
        try:
            inventory = inventory_from_mapping(
                _host_mapping(host, raw, demand, target["local"])
            )
        except Exception as error:  # noqa: BLE001 - collection errors are evidence, not crashes
            errors.append({"host_id": host_id, "error": f"inventory_invalid:{error}"})
            continue
        hosts.append(inventory)

    bundle = {
        "schema_version": BUNDLE_SCHEMA,
        "collector_version": COLLECTOR_VERSION,
        "collected_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_epoch)),
        "collected_at_epoch": now_epoch,
        "policy_file": str(policy_path),
        "policy_sha256": policy_sha256,
        "queue": str(args.queue) if args.queue else None,
        "admission_registry": str(args.admission_registry) if args.admission_registry else None,
        "targets": targets,
        "collection_errors": errors,
        "demand": demand,
        "hosts": [dataclasses.asdict(host) for host in hosts],
    }
    try:
        _write_atomic(args.output, bundle, force=args.force)
    except OSError as error:
        print(
            json.dumps(
                {"error": f"output_write_failed:{error}"},
                sort_keys=True,
            )
        )
        return 2
    trusted = sum(1 for host in hosts if host.trust == "trusted" and host.health == "healthy")
    print(
        json.dumps(
            {
                "bundle_written": str(args.output),
                "hosts": len(hosts),
                "trusted_healthy": trusted,
                "collection_errors": len(errors),
                "demand": {
                    "active_tasks_known": demand["active_tasks_known"],
                    "reservations_known": demand["reservations_known"],
                    "unassigned_active_tasks": demand["unassigned_active_tasks"],
                },
            },
            sort_keys=True,
        )
    )
    return 0 if not errors else 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))