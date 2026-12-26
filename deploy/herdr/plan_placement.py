#!/usr/bin/env python3
"""Dry-run capacity placement over a collected inventory bundle.

The planner is advisory.  It never dispatches, reserves in a real ledger, cleans,
moves or admits work.  Every decision carries ``admission_required: true`` and
``recheck_before_reservation: true``; a selected host still needs the existing
host-owned admission and reservation path.
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from herdr.distributed_policy import load_distributed_policy_bytes  # noqa: E402
from herdr.host_inventory import inventory_from_mapping  # noqa: E402
from herdr.placement import (  # noqa: E402
    DryRunReservationLedger,
    PlacementRequest,
    PlacementStatus,
    unavailable_peers,
)

BUNDLE_SCHEMA = "herdr-distributed-inventory-bundle-1"
DRY_RUN_SCHEMA = "herdr-placement-dry-run-1"
# Mirror of the collector's queue freshness window
# (collect_host_inventory.py); keep the two in sync.
QUEUE_MAX_AGE_SECONDS = 300
QUEUE_SKEW_SECONDS = 30


def _read_json_bytes(path: Path) -> bytes:
    try:
        return path.read_bytes()
    except OSError as error:
        raise ValueError(f"invalid_json:{path}:{error}") from error


def _load_json(raw: bytes, path: Path) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"invalid_json:{path}:{error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"json_root_must_be_object:{path}")
    return value


def _load_bundle(
    raw: bytes,
    path: Path,
    policy,
    max_age_seconds: int,
    now_epoch: int,
    expected_policy_sha256: str,
    *,
    allow_unavailable_peers: bool = False,
) -> tuple[dict, list]:
    bundle = _load_json(raw, path)
    if bundle.get("schema_version") != BUNDLE_SCHEMA:
        raise ValueError("bundle_schema_version_denied")
    collected_at = int(bundle.get("collected_at_epoch", 0))
    age = now_epoch - collected_at
    if age > max_age_seconds or age < -30:
        raise ValueError("bundle_stale")
    if bundle.get("policy_sha256") != expected_policy_sha256:
        raise ValueError("bundle_policy_sha256_mismatch")
    errors = bundle.get("collection_errors")
    if not isinstance(errors, list) or (errors and not allow_unavailable_peers):
        raise ValueError("bundle_has_collection_errors")
    hosts = bundle.get("hosts")
    if not isinstance(hosts, list) or not hosts:
        raise ValueError("bundle_has_no_hosts")
    for host in hosts:
        if not isinstance(host, dict):
            raise ValueError("bundle_host_must_be_object")
    host_ids = [str(host.get("host_id")) for host in hosts]
    if len(host_ids) != len(set(host_ids)):
        raise ValueError("bundle_has_duplicate_host_ids")
    missing = unavailable_peers(bundle, policy, now_epoch, max_age_seconds)
    if set(host_ids) != set(policy.hosts) - set(missing):
        raise ValueError("bundle_host_set_does_not_match_policy")
    bundle_policy_sha256 = str(bundle["policy_sha256"])
    clean_hosts: list[dict[str, object]] = []
    for host in hosts:
        host_policy_sha256 = host.get("policy_sha256")
        if host_policy_sha256 is not None and str(host_policy_sha256) != bundle_policy_sha256:
            raise ValueError("bundle_policy_sha256_mismatch")
        clean_hosts.append(
            {
                key: value
                for key, value in host.items()
                if key != "policy_sha256"
            }
        )
    inventories = [
        dataclasses.replace(
            inventory_from_mapping(host),
            policy_sha256=bundle_policy_sha256,
        )
        for host in clean_hosts
    ]
    for host in inventories:
        config = policy.hosts[host.host_id]
        if host.hostname != config.hostname:
            raise ValueError("bundle_hostname_mismatch")
        if set(host.roles) != set(config.roles) or set(
            host.allowed_task_kinds
        ) != set(config.allowed_task_kinds):
            raise ValueError("bundle_host_policy_mismatch")
        if host.planning_reserve_bytes != config.planning_reserve_bytes:
            raise ValueError("bundle_planning_reserve_mismatch")
    demand = bundle.get("demand")
    if not isinstance(demand, dict):
        raise ValueError("bundle_demand_invalid")
    task_ids = demand.get("known_active_task_ids", [])
    if not isinstance(task_ids, list) or any(not isinstance(item, str) for item in task_ids):
        raise ValueError("bundle_active_ids_invalid")
    registry = demand.get("admission_registry")
    if isinstance(registry, dict) and registry.get("observed_at_epoch") is not None:
        observed = registry["observed_at_epoch"]
        if type(observed) is not int or not -QUEUE_SKEW_SECONDS <= now_epoch - observed <= QUEUE_MAX_AGE_SECONDS:
            raise ValueError("bundle_admission_registry_stale")
    queue = demand.get("queue")
    if isinstance(queue, dict):
        observed = queue.get("observed_at_epoch")
        if observed is None:
            if demand.get("active_tasks_known") is True:
                raise ValueError("bundle_queue_observation_invalid")
        else:
            observed = int(observed)
            if (
                now_epoch - observed > QUEUE_MAX_AGE_SECONDS
                or observed - now_epoch > QUEUE_SKEW_SECONDS
            ):
                raise ValueError("bundle_queue_stale")
    return bundle, inventories


def _task_specs(args: argparse.Namespace) -> list[dict[str, Any]]:
    if args.request:
        try:
            return [json.loads(args.request)]
        except json.JSONDecodeError as error:
            raise ValueError(f"invalid_request_json:{error}") from error
    if not args.tasks_file:
        raise ValueError("tasks_file_or_request_required")
    try:
        raw = json.loads(args.tasks_file.read_bytes())
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"invalid_tasks_json:{error}") from error
    if not isinstance(raw, list) or not raw:
        raise ValueError("tasks_file_must_be_a_nonempty_list")
    specs: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise ValueError(f"task_{index}_must_be_object")
        spec = dict(item)
        spec.setdefault("task_id", f"dry-run-{index}")
        specs.append(spec)
    return specs


def _write_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = (json.dumps(payload, sort_keys=True, indent=2) + "\n").encode("utf-8")
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    try:
        os.fchmod(descriptor, 0o600)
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
    parser.add_argument("--inventory", type=Path, required=True)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--tasks-file", type=Path)
    parser.add_argument("--request", help="single JSON PlacementRequest object")
    parser.add_argument("--now-epoch", type=int)
    parser.add_argument("--max-age-seconds", type=int, default=300)
    parser.add_argument("--allow-unavailable-peers", action="store_true",
                        help="Plan independent work during validated worker transport outages")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args(argv)
    if args.out:
        output = args.out.resolve()
        protected = {args.inventory.resolve(), args.policy.resolve(), Path(__file__).resolve()}
        if args.tasks_file is not None:
            protected.add(args.tasks_file.resolve())
        if output in protected:
            print(
                json.dumps(
                    {"error": f"output_refuses_to_overwrite:{args.out}"},
                    sort_keys=True,
                )
            )
            return 2

    try:
        if args.max_age_seconds < 0:
            raise ValueError("max_age_seconds_must_be_nonnegative")
        policy_bytes = args.policy.read_bytes()
        policy = load_distributed_policy_bytes(policy_bytes)
        inventory_bytes = _read_json_bytes(args.inventory)
        now_epoch = int(args.now_epoch if args.now_epoch is not None else time.time())
        bundle, hosts = _load_bundle(
            inventory_bytes,
            args.inventory,
            policy,
            args.max_age_seconds,
            now_epoch,
            hashlib.sha256(policy_bytes).hexdigest(),
            allow_unavailable_peers=args.allow_unavailable_peers,
        )
        specs = _task_specs(args)
        requests = [PlacementRequest(**spec) for spec in specs]
    except (OSError, ValueError, KeyError, TypeError, OverflowError) as error:
        print(json.dumps({"error": str(error)}, sort_keys=True))
        return 2

    unavailable = sorted(set(policy.hosts) - {host.host_id for host in hosts})
    active_ids = set(bundle["demand"].get("known_active_task_ids", []))
    ledger = DryRunReservationLedger()
    decisions = []
    for request in requests:
        missing_input = request.data_local_host in unavailable
        already_active = request.task_id in active_ids
        decision = ledger.try_place(
            () if missing_input or already_active else hosts,
            request,
            policy,
            now_epoch,
            args.max_age_seconds,
        )
        if already_active:
            decision = dataclasses.replace(decision, reasons=("task_already_active",))
        elif missing_input:
            decision = dataclasses.replace(decision, reasons=("data_source_unavailable",))
        record = dataclasses.asdict(decision)
        reservation_id = None
        if decision.status is PlacementStatus.SELECTED:
            reservation = ledger.last_reservation()
            if reservation is not None:
                reservation_id = reservation.reservation_id
        record["reservation_id"] = reservation_id
        decisions.append(record)

    selected = sum(1 for item in decisions if item["status"] == PlacementStatus.SELECTED.value)
    blocked = len(decisions) - selected
    output = {
        "schema_version": DRY_RUN_SCHEMA,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now_epoch)),
        "generated_at_epoch": now_epoch,
        "inventory": str(args.inventory),
        "inventory_sha256": hashlib.sha256(inventory_bytes).hexdigest(),
        "policy": str(args.policy),
        "policy_sha256": hashlib.sha256(policy_bytes).hexdigest(),
        "max_age_seconds": args.max_age_seconds,
        "summary": {
            "requested": len(decisions),
            "selected": selected,
            "blocked": blocked,
            "unavailable_peers": unavailable,
            "dry_run": True,
            "admission_required": True,
            "recheck_before_reservation": True,
        },
        "decisions": decisions,
    }
    if args.out:
        if args.out.exists() and not args.force:
            print(json.dumps({"error": f"output_exists:{args.out}"}, sort_keys=True))
            return 2
        try:
            _write_atomic(args.out, output)
        except OSError as error:
            print(json.dumps({"error": f"output_write_failed:{error}"}, sort_keys=True))
            return 2
    print(json.dumps(output, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
