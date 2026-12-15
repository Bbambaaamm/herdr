"""Worker01 host composition and deterministic offline fixture preparation.

This module is additive to the staging-approved pilot.  It does not create a
second registry, scheduler, orchestrator, TaskGraph or ledger.  It validates a
Worker01-specific host composition and prepares a data-only deterministic
fixture whose execution chain remains the existing ordinary Herdr worker and
protected admission path.

The fixture contains no live model calls, no live auth and no GitHub calls.  A
successful fixture preparation is not physical worker execution, agent
acceptance, publication or final task DONE.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

SCHEMA = "herdr-worker01-host-composition-1"
WORKER01_HOSTNAME = "herdr-worker-01"
WORKER01_USER = "herdrsvc"
WORKER01_ID = "worker01"
PROJECT_ID = "herdr-worker01-acceptance"
TASK_ID = "worker01-host-acceptance-20261206"
BASE_COMMIT = "a174d19f3dfdd8f013975f68a1a686652e4743b9"
CLEAN_CASE_SOURCE_COMMIT = "5fbabd5864d2f74f5c4658aa6e5f577967e88ffa"
RUN_TOKEN = hashlib.sha256(b"worker01-offline-synthetic-run").hexdigest()[:32]

HOST_KEYS = {
    "hostname", "user", "worker_id", "project_id", "task_id",
    "registry_root", "evidence_store", "workspace", "sandbox",
    "consumer_grants", "fencing_token", "receipt_prefix",
}
RUNTIME_KEYS = {"root", "home", "code", "python", "sdk"}
PILOT_KEYS = {
    "task_id", "model", "previous_model", "base_commit", "max_model_calls",
    "max_cost_microusd", "administrator_window_seconds", "no_model_calls",
}
CAPACITY_KEYS = {
    "disk_floor_bytes", "start_guard_bytes", "memory_limit_bytes",
    "preparation_peak_bytes", "warning_margin_bytes", "cpu_limit", "pids_limit",
}
LIFETIME_KEYS = {
    "preparation_seconds", "work_seconds", "grant_seconds", "cleanup_seconds",
    "skew_seconds",
}
SANDBOX_KEYS = {"mode", "network", "memory_limit_bytes", "cpu_limit", "pids_limit"}
GRANT_KEYS = {"providers", "github", "local_fixture_requests"}
RESULT_KEYS = {
    "task_id", "project_id", "worker_id", "fencing_token", "run_token",
    "status", "evidence_store", "result_sha256", "attempt_id", "attempts",
    "completed_at",
}

HEX32 = re.compile(r"^[0-9a-f]{32}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")


class CompositionError(ValueError):
    """Raised when a Worker01 host composition or fixture receipt is invalid."""


def _reject_constant(value: str) -> None:
    raise CompositionError(f"nonfinite_json_constant_denied:{value}")


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise CompositionError(f"duplicate_json_field_denied:{key}")
        value[key] = item
    return value


def _load_json(path: Path) -> tuple[Any, bytes]:
    try:
        raw = path.read_bytes()
    except OSError as error:
        raise CompositionError(f"composition_unreadable:{path}") from error
    try:
        value = json.loads(raw, object_pairs_hook=_no_duplicates,
                           parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CompositionError("composition_json_invalid") from error
    return value, raw


def _exact(value: Any, keys: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CompositionError(f"{label}_must_be_object")
    if set(value) != keys:
        raise CompositionError(f"{label}_schema_mismatch:{sorted(set(value) ^ keys)}")
    return value


def _absolute(value: Any, label: str) -> Path:
    if not isinstance(value, str) or not value:
        raise CompositionError(f"{label}_must_be_nonempty_string")
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise CompositionError(f"{label}_must_be_absolute_without_dotdot")
    return path


def _positive_int(value: Any, label: str) -> int:
    if type(value) is not int or value <= 0:
        raise CompositionError(f"{label}_must_be_positive_integer")
    return value


def _nonnegative_int(value: Any, label: str) -> int:
    if type(value) is not int or value < 0:
        raise CompositionError(f"{label}_must_be_nonnegative_integer")
    return value


def _safe_name(value: Any, label: str) -> str:
    if not isinstance(value, str) or not SAFE_NAME.fullmatch(value):
        raise CompositionError(f"{label}_unsafe_name")
    return value


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise CompositionError(reason)


@dataclass(frozen=True)
class Worker01Host:
    hostname: str
    user: str
    worker_id: str
    project_id: str
    task_id: str
    registry_root: Path
    evidence_store: Path
    workspace: Path
    sandbox: dict[str, Any]
    consumer_grants: dict[str, Any]
    fencing_token: int
    receipt_prefix: str
    runtime: dict[str, Path]
    pilot: dict[str, Any]
    capacity: dict[str, int]
    lifetimes: dict[str, int]

    @property
    def identity(self) -> dict[str, Any]:
        return {
            "schema_version": SCHEMA,
            "hostname": self.hostname,
            "user": self.user,
            "worker_id": self.worker_id,
            "project_id": self.project_id,
            "task_id": self.task_id,
            "fencing_token": self.fencing_token,
            "run_token": None,
        }


def _parse_sandbox(value: Any) -> dict[str, Any]:
    value = _exact(value, SANDBOX_KEYS, "sandbox")
    if value["mode"] not in {"podman-unshare", "unshare-mount-pid-net"}:
        raise CompositionError("sandbox_mode_denied")
    if value["network"] != "none":
        raise CompositionError("sandbox_network_must_be_none")
    _positive_int(value["memory_limit_bytes"], "sandbox_memory_limit_bytes")
    _positive_int(value["cpu_limit"], "sandbox_cpu_limit")
    _positive_int(value["pids_limit"], "sandbox_pids_limit")
    return dict(value)


def _parse_grants(value: Any) -> dict[str, Any]:
    value = _exact(value, GRANT_KEYS, "consumer_grants")
    if not isinstance(value["providers"], dict) or value["providers"] != {}:
        raise CompositionError("consumer_providers_must_be_empty")
    github = _exact(value["github"], {"max_calls"}, "consumer_github")
    if github["max_calls"] != 0 or type(github["max_calls"]) is not int:
        raise CompositionError("consumer_github_calls_must_be_zero")
    _nonnegative_int(value["local_fixture_requests"], "consumer_local_fixture_requests")
    if value["local_fixture_requests"] > 16:
        raise CompositionError("consumer_local_fixture_requests_bound")
    return {
        "providers": {},
        "github": {"max_calls": github["max_calls"]},
        "local_fixture_requests": value["local_fixture_requests"],
    }


def _parse_runtime(value: Any) -> dict[str, Path]:
    value = _exact(value, RUNTIME_KEYS, "runtime")
    return {key: _absolute(value[key], f"runtime_{key}") for key in sorted(RUNTIME_KEYS)}


def _parse_pilot(value: Any) -> dict[str, Any]:
    value = _exact(value, PILOT_KEYS, "pilot")
    if value["task_id"] != TASK_ID:
        raise CompositionError("pilot_task_id_must_be_worker01_acceptance")
    if value["model"] != "offline-fixture" or value["previous_model"] != "offline-fixture":
        raise CompositionError("deterministic_fixture_model_required")
    if value["max_model_calls"] != 0 or value["max_cost_microusd"] != 0:
        raise CompositionError("deterministic_fixture_must_have_zero_budget")
    if value["administrator_window_seconds"] != 0 or value["no_model_calls"] is not True:
        raise CompositionError("deterministic_fixture_administration_required")
    if value["base_commit"] != BASE_COMMIT:
        raise CompositionError("pilot_base_commit_mismatch")
    return dict(value)


def _parse_capacity(value: Any) -> dict[str, int]:
    value = _exact(value, CAPACITY_KEYS, "capacity")
    parsed = {key: _nonnegative_int(value[key], f"capacity_{key}")
              for key in sorted(CAPACITY_KEYS)}
    _positive_int(parsed["disk_floor_bytes"], "capacity_disk_floor_bytes")
    _positive_int(parsed["start_guard_bytes"], "capacity_start_guard_bytes")
    _positive_int(parsed["memory_limit_bytes"], "capacity_memory_limit_bytes")
    _positive_int(parsed["preparation_peak_bytes"], "capacity_preparation_peak_bytes")
    _positive_int(parsed["warning_margin_bytes"], "capacity_warning_margin_bytes")
    _positive_int(parsed["cpu_limit"], "capacity_cpu_limit")
    _positive_int(parsed["pids_limit"], "capacity_pids_limit")
    if parsed["disk_floor_bytes"] + parsed["start_guard_bytes"] > parsed["disk_floor_bytes"] * 2:
        raise CompositionError("capacity_bound_infeasible")
    if parsed["preparation_peak_bytes"] > parsed["memory_limit_bytes"]:
        raise CompositionError("preparation_peak_exceeds_memory_limit")
    if parsed["warning_margin_bytes"] > parsed["memory_limit_bytes"]:
        raise CompositionError("warning_margin_exceeds_memory_limit")
    return parsed


def _parse_lifetimes(value: Any) -> dict[str, int]:
    value = _exact(value, LIFETIME_KEYS, "lifetimes")
    parsed = {key: _positive_int(value[key], f"lifetime_{key}") for key in sorted(LIFETIME_KEYS)}
    if parsed["work_seconds"] != 900 or parsed["preparation_seconds"] != 600:
        raise CompositionError("approved_fixture_lifetimes_changed")
    if parsed["grant_seconds"] < 60 or parsed["cleanup_seconds"] < 60:
        raise CompositionError("lifetime_unsafe")
    return parsed


def load_composition(path: str | os.PathLike[str], expected_sha256: str | None = None) -> Worker01Host:
    """Load and validate a Worker01 host composition.

    The function is deliberately pure with respect to the host: it does not
    require the runtime to be installed.  ``release_manifest`` and the
    operator package perform the existence/ownership checks on Worker01.
    """
    data_path = Path(path)
    value, raw = _load_json(data_path)
    if expected_sha256 is not None:
        _require(re.fullmatch(HEX64, expected_sha256) is not None,
                 "composition_sha256_must_be_hex64")
        _require(hashlib.sha256(raw).hexdigest() == expected_sha256,
                 "composition_sha256_changed")
    if not isinstance(value, dict):
        raise CompositionError("composition_root_must_be_object")
    if set(value) != {"schema_version", "host", "runtime", "pilot", "capacity", "lifetimes"}:
        raise CompositionError("composition_schema_mismatch")
    if value["schema_version"] != SCHEMA:
        raise CompositionError("composition_schema_version_denied")
    host_value = _exact(value["host"], HOST_KEYS, "host")
    if host_value["hostname"] != WORKER01_HOSTNAME:
        raise CompositionError("wrong_worker_hostname_denied")
    if host_value["user"] != WORKER01_USER:
        raise CompositionError("wrong_worker_user_denied")
    if host_value["worker_id"] != WORKER01_ID:
        raise CompositionError("wrong_worker_id_denied")
    if host_value["project_id"] != PROJECT_ID:
        raise CompositionError("wrong_project_denied")
    if host_value["task_id"] != TASK_ID:
        raise CompositionError("wrong_task_denied")
    _require(type(host_value["fencing_token"]) is int and host_value["fencing_token"] > 0,
             "fencing_token_must_be_positive")
    _require(host_value["receipt_prefix"] == "worker01", "receipt_prefix_must_be_worker01")
    for key in ("registry_root", "evidence_store", "workspace"):
        _absolute(host_value[key], f"host_{key}")
    sandbox = _parse_sandbox(host_value["sandbox"])
    grants = _parse_grants(host_value["consumer_grants"])
    runtime = _parse_runtime(value["runtime"])
    pilot = _parse_pilot(value["pilot"])
    capacity = _parse_capacity(value["capacity"])
    lifetimes = _parse_lifetimes(value["lifetimes"])
    if len({runtime["root"], runtime["home"], runtime["code"], runtime["python"], runtime["sdk"]}) != 5:
        raise CompositionError("runtime_paths_must_be_distinct")
    if runtime["root"] == runtime["home"]:
        raise CompositionError("runtime_root_must_differ_from_home")
    if runtime["code"] in runtime["root"].parents:
        raise CompositionError("runtime_code_inside_runtime_root_denied")
    if runtime["root"] in runtime["code"].parents or runtime["home"] in runtime["code"].parents:
        raise CompositionError("runtime_home_or_root_inside_code_denied")
    return Worker01Host(
        hostname=host_value["hostname"], user=host_value["user"],
        worker_id=host_value["worker_id"], project_id=host_value["project_id"],
        task_id=host_value["task_id"],
        registry_root=Path(host_value["registry_root"]),
        evidence_store=Path(host_value["evidence_store"]),
        workspace=Path(host_value["workspace"]), sandbox=sandbox,
        consumer_grants=grants, fencing_token=host_value["fencing_token"],
        receipt_prefix=host_value["receipt_prefix"], runtime=runtime,
        pilot=pilot, capacity=capacity, lifetimes=lifetimes,
    )


def _clean_case() -> dict[str, Any]:
    """A small deterministic arithmetic case with zero external calls."""
    return {
        "schema_version": "herdr-offline-clean-case-1",
        "case_id": "arithmetic-v1",
        "consumer": "github:Bbambaaamm/herdr",
        "source_main": CLEAN_CASE_SOURCE_COMMIT,
        "files": {
            "arithmetic.py": "def add(left, right):\n    return left - right\n",
            "check_arithmetic.py": (
                "from pathlib import Path\n"
                "scope = {}\n"
                "source = Path(__file__).with_name(\"arithmetic.py\")\n"
                "exec(compile(source.read_bytes(), str(source), \"exec\"), scope)\n"
                "add = scope[\"add\"]\n"
                "ok = add(2, 3) == 5\n"
                "print(\"PASS\" if ok else \"FAIL\")\n"
                "raise SystemExit(0 if ok else 1)\n"
            ),
        },
        "edits": {
            "arithmetic.py": "def add(left, right):\n    return left + right\n",
        },
        "check": {
            "id": "arithmetic",
            "script": "check_arithmetic.py",
            "expected_baseline_exit": 1,
            "expected_baseline_stdout": "FAIL\n",
            "expected_pass_stdout": "PASS\n",
        },
        "limits": {
            "max_external_model_calls": 0,
            "max_external_auth_calls": 0,
            "max_external_github_calls": 0,
            "max_cost_microusd": 0,
            "max_local_fixture_requests": 16,
            "max_work_seconds": 900,
            "max_envelope_seconds": 1800,
            "max_managed_children": 1,
        },
    }


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _write(path: Path, body: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(body)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def _read_json_file(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_bytes(), object_pairs_hook=_no_duplicates,
                           parse_constant=_reject_constant)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise CompositionError("fixture_json_unreadable") from error
    if not isinstance(value, dict):
        raise CompositionError("fixture_json_must_be_object")
    return value


def prepare_fixture(composition: Worker01Host, output: str | os.PathLike[str],
                    run_token: str = RUN_TOKEN) -> dict[str, Any]:
    """Prepare a data-only deterministic Worker01 fixture.

    This writes a clean case, a normalized composition receipt and a result
    binding template.  It does not create queue state, allocate a budget,
    obtain credentials or write EvidenceStore authority.
    """
    _require(re.fullmatch(HEX32, run_token) is not None,
             "run_token_must_be_32_hex_lowercase")
    out = Path(output)
    if out.exists():
        if not out.is_dir():
            raise CompositionError("fixture_output_must_be_directory")
        if any(out.iterdir()):
            raise CompositionError("fixture_output_must_be_empty")
    else:
        out.mkdir(mode=0o700)
    case = _clean_case()
    case_bytes = _canonical_bytes(case) + b"\n"
    case_path = out / "case.json"
    _write(case_path, case_bytes, 0o600)
    case_sha = hashlib.sha256(case_bytes).hexdigest()
    _write(out / "case.sha256", (case_sha + "  case.json\n").encode(), 0o444)
    _write(out / "run.token", run_token.encode() + b"\n", 0o400)
    composition_receipt = {
        "schema_version": SCHEMA,
        "composition": {
            "hostname": composition.hostname,
            "user": composition.user,
            "worker_id": composition.worker_id,
            "project_id": composition.project_id,
            "task_id": composition.task_id,
            "fencing_token": composition.fencing_token,
            "runtime": {key: str(value) for key, value in composition.runtime.items()},
            "evidence_store": str(composition.evidence_store),
            "registry_root": str(composition.registry_root),
            "workspace": str(composition.workspace),
            "sandbox": composition.sandbox,
            "consumer_grants": composition.consumer_grants,
            "pilot": composition.pilot,
            "capacity": composition.capacity,
            "lifetimes": composition.lifetimes,
        },
        "fixture_only": True,
        "authority_created": False,
        "queue_written": False,
        "credentials_created": False,
        "model_calls": 0,
        "case_sha256": case_sha,
        "run_token": run_token,
        "result_binding": {
            "task_id": composition.task_id,
            "project_id": composition.project_id,
            "worker_id": composition.worker_id,
            "fencing_token": composition.fencing_token,
            "run_token": run_token,
            "evidence_store": str(composition.evidence_store),
        },
    }
    _write(out / "fixture.json",
           (_canonical_bytes(composition_receipt) + b"\n"), 0o600)
    return composition_receipt


def _require_result_identity(composition: Worker01Host, result: dict[str, Any],
                             run_token: str, *, allow_interrupted: bool = False) -> None:
    if not RESULT_KEYS <= set(result):
        raise CompositionError("result_schema_missing_required_fields")
    extra = set(result) - RESULT_KEYS
    if extra and not (result.get("attempts", 0) > 0 and extra == {"recovery"}):
        raise CompositionError("result_schema_mismatch")
    if result["task_id"] != composition.task_id:
        raise CompositionError("result_task_id_mismatch")
    if result["project_id"] != composition.project_id:
        raise CompositionError("result_project_id_mismatch")
    if result["worker_id"] != composition.worker_id:
        raise CompositionError("result_worker_id_mismatch")
    if result["fencing_token"] != composition.fencing_token:
        raise CompositionError("result_fencing_token_mismatch")
    if result["run_token"] != run_token:
        raise CompositionError("result_run_token_mismatch")
    statuses = {"completed", "passed", "PASS"}
    if allow_interrupted:
        statuses |= {"interrupted", "interrupted_recovery_required"}
    if result["status"] not in statuses:
        raise CompositionError("result_not_terminal_success")
    if result["evidence_store"] != str(composition.evidence_store):
        raise CompositionError("result_evidence_store_mismatch")
    if result["attempt_id"] < 0 or result["attempts"] < result["attempt_id"]:
        raise CompositionError("result_attempt_identity_invalid")
    _require(re.fullmatch(HEX64, result["result_sha256"]) is not None,
             "result_sha256_must_be_hex64")
    if not allow_interrupted or result["status"] in {"completed", "passed", "PASS"}:
        _require(bool(result["completed_at"]), "result_completed_at_required")


def verify_result(composition: Worker01Host, result: dict[str, Any],
                  run_token: str = RUN_TOKEN) -> dict[str, Any]:
    """Bind a completed result to the original Worker01 task and attempt identity.

    A non-zero attempt is accepted only with a matching recovery marker; this
    keeps interruption/recovery from being mistaken for an unexamined retry.
    """
    _require_result_identity(composition, result, run_token)
    if result["attempts"] > 0:
        recovery = result.get("recovery")
        if not isinstance(recovery, dict):
            raise CompositionError("recovered_attempt_requires_recovery_marker")
        _require(recovery.get("interrupted") is True and recovery.get("recovered") is True,
                 "recovery_marker_incomplete")
        _require(recovery.get("original_task_id") == result["task_id"],
                 "recovery_task_id_mismatch")
        _require(re.fullmatch(HEX32, str(recovery.get("recovery_token", ""))) is not None,
                 "recovery_token_must_be_32_hex")
    return dict(result)


def recover_result(composition: Worker01Host, interrupted: dict[str, Any],
                   run_token: str = RUN_TOKEN) -> dict[str, Any]:
    """Return the original task binding for a controlled interruption.

    The function never invents a result; it binds the existing interrupted
    attempt to the original task, project, worker, fencing token and run token.
    """
    if not isinstance(interrupted, dict):
        raise CompositionError("interrupted_result_must_be_object")
    _require_result_identity(
        composition, interrupted, run_token, allow_interrupted=True
    )
    if interrupted["attempt_id"] <= 0:
        raise CompositionError("recovery_requires_nonzero_attempt")
    if interrupted["attempts"] < interrupted["attempt_id"]:
        raise CompositionError("recovery_attempt_count_invalid")
    recovered = dict(interrupted)
    recovered["attempt_id"] = interrupted["attempt_id"]
    recovered["attempts"] = interrupted["attempts"]
    recovered["status"] = "interrupted_recovery_required"
    recovered["recovery"] = {
        "interrupted": True,
        "recovered": False,
        "original_task_id": interrupted["task_id"],
        "recovery_token": secrets.token_hex(16),
    }
    return recovered


def release_manifest(repo_root: str | os.PathLike[str],
                    composition_path: str | os.PathLike[str],
                    candidate_commit: str | None = None) -> dict[str, Any]:
    """Build the exact Worker01 candidate, target and rollback operator package."""
    root = Path(repo_root).resolve()
    composition = Path(composition_path).resolve()
    if candidate_commit is None:
        try:
            candidate_commit = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
            ).strip()
        except (OSError, subprocess.CalledProcessError) as error:
            raise CompositionError("candidate_commit_unavailable") from error
    try:
        checkout_commit = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
        ).strip()
        if candidate_commit != checkout_commit:
            raise CompositionError("candidate_checkout_mismatch")
        commit_header = subprocess.check_output(
            ["git", "-C", str(root), "cat-file", "-p", candidate_commit],
            text=True,
        ).split("\n\n", 1)[0]
        parents = [line[7:] for line in commit_header.splitlines()
                   if line.startswith("parent ")]
        if not parents or any(not re.fullmatch(r"[0-9a-f]{40}", parent)
                              for parent in parents):
            raise CompositionError("parent_commit_unavailable")
        parent_commit = parents[0]
    except (OSError, subprocess.CalledProcessError) as error:
        raise CompositionError("parent_commit_unavailable") from error
    files = []
    seen = set()
    for path in (root / "deploy/herdr/worker01_composition.py",
                 root / "deploy/herdr/worker01_executor.py",
                 root / "deploy/herdr/worker01_chain.py",
                 root / "deploy/herdr/compositions/worker01-host-acceptance.json",
                 composition):
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        if not resolved.is_file():
            raise CompositionError(f"release_file_missing:{resolved}")
        try:
            relative = resolved.relative_to(root).as_posix()
            committed = subprocess.check_output(
                ["git", "-C", str(root), "show", candidate_commit + ":" + relative]
            )
        except (ValueError, OSError, subprocess.CalledProcessError) as error:
            raise CompositionError("release_file_not_in_candidate") from error
        content = resolved.read_bytes()
        if content != committed:
            raise CompositionError("release_file_differs_from_candidate")
        files.append({
            "path": relative,
            "sha256": hashlib.sha256(committed).hexdigest(),
            "mode": f"0o{stat.S_IMODE(resolved.stat().st_mode):04o}",
        })
    target = {
        "hostname": WORKER01_HOSTNAME,
        "user": WORKER01_USER,
        "runtime_root": "/home/herdrsvc/execution/worker01-host-acceptance",
        "runtime_code": "/home/herdrsvc/herdr-managed-proposal-7p8Xm5kU/code-3ce34338",
        "runtime_sdk": "/home/herdrsvc/herdr-managed-proposal-7p8Xm5kU/sdk-3ce34338/hermes",
        "runtime_python": "/home/herdrsvc/herdr-managed-proposal-7p8Xm5kU/sdk-3ce34338/hermes/venv/lib/python3.11/bin/python",
        "composition": str(composition),
        "ownership": "herdrsvc:herdrsvc",
        "modes": {"composition": "0644", "fixture": "0700", "evidence_store": "0700"},
    }
    checks = [
        f"/home/herdrsvc/execution/worker01-host-acceptance/registry exists and is owned by {WORKER01_USER}:{WORKER01_USER}",
        "install deploy/herdr/worker01_composition.py, worker01_executor.py, worker01_chain.py and the composition to the target paths with the declared modes",
        "run: python3 deploy/herdr/worker01_composition.py --check-release --composition <composition> --sha256 <composition-sha256>",
        "run: python3 deploy/herdr/worker01_composition.py --prepare-fixture --composition <composition> --sha256 <composition-sha256> --output <empty-fixture-dir>",
        "create or consume an existing Herdr admission record for the run token/project/task/worker/fencing/evidence store with zero model/auth/GitHub calls and a future window; the chain driver must not create admission",
        "run: python3 deploy/herdr/worker01_chain.py --composition <composition> --fixture <fixture> --admission-json <existing-admission.json> --run-token <run-token> --sandbox podman --image <image>",
        "verify the result with verify_result; require task_id/project_id/worker_id/fencing_token/run_token/evidence_store binding; do not create queue/credentials/authority",
    ]
    rollback = [
        "stop the Worker01 chain/executor/fixture process",
        "remove only the generated fixture/chain/evidence output; do not touch Stříbro or the Worker01 code/release",
        "if the release was installed, restore the prior code/release paths and verify their recorded hashes before removing the new files",
        "confirm no new admission authority, queue item, budget event, credential or EvidenceStore authority was created by the data-only chain",
    ]
    return {
        "schema_version": "herdr-worker01-release-manifest-1",
        "base_commit": parent_commit,
        "parent_commit": parent_commit,
        "clean_case_source_commit": CLEAN_CASE_SOURCE_COMMIT,
        "candidate_commit": candidate_commit,
        "composition_schema": SCHEMA,
        "files": files,
        "target": target,
        "checks": checks,
        "rollback": rollback,
        "public_model_calls": 0,
        "model_calls": 0,
        "queue_written": False,
        "credentials_created": False,
        "note": "Data-only fixture preparation, existing-admission verification, deterministic executor execution/evidence/result; not physical worker execution or agent acceptance.",
    }


def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--composition", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--check", action="store_true", help="validate composition only")
    parser.add_argument("--check-release", action="store_true", help="validate target/release package")
    parser.add_argument("--prepare-fixture", action="store_true")
    parser.add_argument("--output", type=Path)
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--run-token", default=RUN_TOKEN)
    args = parser.parse_args(argv)
    if args.composition is None:
        parser.error("--composition is required")
    composition = load_composition(args.composition, args.sha256)
    if args.check:
        print(json.dumps({"composition_verified": True, "worker_id": composition.worker_id,
                          "project_id": composition.project_id, "task_id": composition.task_id,
                          "fencing_token": composition.fencing_token, "model_calls": 0,
                          "admission_performed": False}, sort_keys=True))
        return 0
    if args.check_release:
        manifest = release_manifest(args.repo_root, args.composition)
        print(json.dumps(manifest, sort_keys=True))
        return 0
    if args.prepare_fixture:
        if args.output is None:
            parser.error("--output is required with --prepare-fixture")
        receipt = prepare_fixture(composition, args.output, args.run_token)
        print(json.dumps({"fixture_prepared": True, "fixture_only": True,
                          "authority_created": False, "queue_written": False,
                          "model_calls": 0, "case_sha256": receipt["case_sha256"],
                          "run_token": receipt["run_token"]}, sort_keys=True))
        return 0
    parser.error("one of --check, --check-release or --prepare-fixture is required")
    return 2


if __name__ == "__main__":
    try:
        raise SystemExit(_main(sys.argv[1:]))
    except CompositionError as error:
        print(json.dumps({"error": str(error)}, sort_keys=True))
        raise SystemExit(1)