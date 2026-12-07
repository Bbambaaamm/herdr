"""Worker01 deterministic execution/evidence adapter for the prepared fixture.

This is deliberately narrower than the existing ordinary-worker/protected
admission chain.  It consumes a data-only fixture prepared by
``worker01_composition.py``, runs the clean case locally or in an optional
Podman ``--network=none`` sandbox, writes durable evidence/result to the
configured EvidenceStore, and binds the result to the original task, project,
worker, fencing token and run token.

It does not create a second registry, scheduler, orchestrator, TaskGraph or
ledger, does not perform Herdr admission, and makes no model, authentication or
GitHub calls.  A completed deterministic result is not a live agent task, a
protected publication or final task DONE.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import worker01_composition as comp

CASE_SCHEMA = "herdr-offline-clean-case-1"
CASE_ID = "arithmetic-v1"
CONSUMER = "github:Bbambaaamm/herdr"
EXPECTED_FILES = {"arithmetic.py", "check_arithmetic.py"}
EXPECTED_EDITS = {"arithmetic.py"}
LIMITS = {
    "max_external_model_calls": 0,
    "max_external_auth_calls": 0,
    "max_external_github_calls": 0,
    "max_cost_microusd": 0,
    "max_local_fixture_requests": 16,
    "max_work_seconds": 900,
    "max_envelope_seconds": 1800,
    "max_managed_children": 1,
}


class ExecutorError(ValueError):
    """Raised when a Worker01 fixture cannot be executed safely."""


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_bytes(), object_pairs_hook=comp._no_duplicates,
                           parse_constant=comp._reject_constant)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ExecutorError(f"{label}_unreadable") from error
    if not isinstance(value, dict):
        raise ExecutorError(f"{label}_must_be_object")
    return value


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode()


def _write(path: Path, body: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_bytes(body)
    os.chmod(temporary, mode)
    os.replace(temporary, path)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise ExecutorError(reason)


def _validate_case(case: dict[str, Any]) -> None:
    required = {
        "schema_version", "case_id", "consumer", "source_main", "files",
        "edits", "check", "limits",
    }
    if set(case) != required:
        raise ExecutorError("case_schema_mismatch")
    if case["schema_version"] != CASE_SCHEMA or case["case_id"] != CASE_ID:
        raise ExecutorError("case_identity_mismatch")
    if case["consumer"] != CONSUMER or case["source_main"] != comp.CLEAN_CASE_SOURCE_COMMIT:
        raise ExecutorError("case_source_mismatch")
    if set(case["files"]) != EXPECTED_FILES or set(case["edits"]) != EXPECTED_EDITS:
        raise ExecutorError("case_files_mismatch")
    check = case["check"]
    if set(check) != {
        "id", "script", "expected_baseline_exit", "expected_baseline_stdout",
        "expected_pass_stdout",
    }:
        raise ExecutorError("case_check_schema_mismatch")
    if check["id"] != "arithmetic" or check["script"] != "check_arithmetic.py":
        raise ExecutorError("case_check_mismatch")
    if type(check["expected_baseline_exit"]) is not int or check["expected_baseline_exit"] != 1:
        raise ExecutorError("case_baseline_exit_must_be_one")
    baseline = check["expected_baseline_stdout"]
    passed = check["expected_pass_stdout"]
    if (type(baseline) is not str or type(passed) is not str
            or not 0 < len(baseline) <= 1024 or not 0 < len(passed) <= 1024
            or baseline == passed):
        raise ExecutorError("case_check_output_invalid")
    if case["limits"] != LIMITS:
        raise ExecutorError("case_limits_must_match_zero_external_bound")


def load_fixture(
    composition_path: str | os.PathLike[str],
    fixture_path: str | os.PathLike[str],
    run_token: str = comp.RUN_TOKEN,
) -> tuple[comp.Worker01Host, dict[str, Any], dict[str, Any]]:
    """Load and bind a data-only fixture to its Worker01 composition/case."""
    composition = comp.load_composition(composition_path)
    fixture_path = Path(fixture_path)
    if fixture_path.is_dir():
        fixture_path = fixture_path / "fixture.json"
    fixture = _read_json(fixture_path, "fixture")
    if fixture.get("fixture_only") is not True:
        raise ExecutorError("fixture_only_required")
    for key in ("authority_created", "queue_written", "credentials_created"):
        if fixture.get(key) is not False:
            raise ExecutorError(f"{key}_must_be_false")
    if fixture.get("model_calls") != 0:
        raise ExecutorError("fixture_model_calls_must_be_zero")
    if fixture.get("run_token") != run_token:
        raise ExecutorError("fixture_run_token_mismatch")
    binding = fixture.get("result_binding")
    if not isinstance(binding, dict):
        raise ExecutorError("fixture_result_binding_missing")
    expected_binding = {
        "task_id": composition.task_id,
        "project_id": composition.project_id,
        "worker_id": composition.worker_id,
        "fencing_token": composition.fencing_token,
        "run_token": run_token,
        "evidence_store": str(composition.evidence_store),
    }
    if binding != expected_binding:
        raise ExecutorError("fixture_result_binding_mismatch")
    case_path = fixture_path.parent / "case.json"
    case = _read_json(case_path, "case")
    _validate_case(case)
    case_bytes = case_path.read_bytes()
    case_sha = _sha256(case_bytes)
    if fixture.get("case_sha256") != case_sha:
        raise ExecutorError("fixture_case_sha256_mismatch")
    manifest_path = fixture_path.parent / "case.sha256"
    if manifest_path.exists():
        expected = manifest_path.read_text(encoding="utf-8").split()[0]
        if expected != case_sha:
            raise ExecutorError("case_manifest_sha256_mismatch")
    return composition, fixture, case


def _base_result(composition: comp.Worker01Host, run_token: str,
                 result_sha256: str, attempt_id: int, attempts: int,
                 status: str, completed_at: str,
                 recovery: dict[str, Any] | None = None) -> dict[str, Any]:
    result = {
        "task_id": composition.task_id,
        "project_id": composition.project_id,
        "worker_id": composition.worker_id,
        "fencing_token": composition.fencing_token,
        "run_token": run_token,
        "status": status,
        "evidence_store": str(composition.evidence_store),
        "result_sha256": result_sha256,
        "attempt_id": attempt_id,
        "attempts": attempts,
        "completed_at": completed_at,
    }
    if recovery is not None:
        result["recovery"] = recovery
    return result


def podman_command(
    composition: comp.Worker01Host, case: dict[str, Any], *,
    image: str, workdir: Path, evidence_dir: Path,
) -> list[str]:
    memory_mb = composition.sandbox["memory_limit_bytes"] // (1024 * 1024)
    return [
        "podman", "run", "--rm", "--network=none",
        "--memory", f"{memory_mb}m",
        "--cpus", str(composition.sandbox["cpu_limit"]),
        "--pids-limit", str(composition.sandbox["pids_limit"]),
        "-v", f"{workdir}:/work:rw",
        "-v", f"{evidence_dir}:/evidence:rw",
        "-w", "/work",
        image, "python3", "-B", "/work/" + case["check"]["script"],
    ]


def _observed(case: dict[str, Any], *, edited: bool, sandbox: str, image: str,
              python: str, workdir: Path, evidence_dir: Path,
              composition: comp.Worker01Host) -> tuple[dict[str, Any], subprocess.CompletedProcess[str]]:
    if edited:
        if "arithmetic.py" not in case["edits"]:
            raise ExecutorError("case_edit_missing")
        (workdir / "arithmetic.py").write_text(case["edits"]["arithmetic.py"], encoding="utf-8")
    script = workdir / case["check"]["script"]
    if not script.exists():
        raise ExecutorError("case_check_script_missing")
    if sandbox == "local":
        command = [python, "-B", str(script)]
        container_python = python
    elif sandbox == "podman":
        command = podman_command(
            composition, case, image=image, workdir=workdir, evidence_dir=evidence_dir
        )
        container_python = "python3"
    else:
        raise ExecutorError("sandbox_mode_denied")
    completed = subprocess.run(
        command, cwd=workdir, capture_output=True, text=True,
        timeout=case["limits"]["max_work_seconds"], check=False,
    )
    observed = {
        "edited": edited,
        "exit_code": completed.returncode,
        "stdout": completed.stdout,
        "stderr": completed.stderr[-4096:],
        "command": command if sandbox == "local" else command[:1] + ["<podman-sandbox>"],
    }
    return observed, completed


def _run_case(composition: comp.Worker01Host, fixture: dict[str, Any],
              case: dict[str, Any], *, sandbox: str, image: str, python: str,
              run_dir: Path) -> tuple[dict[str, Any], dict[str, Any], str]:
    run_token = fixture["run_token"]
    with tempfile.TemporaryDirectory(prefix="worker01-case-") as temp:
        workdir = Path(temp)
        for name, body in case["files"].items():
            (workdir / name).write_text(body, encoding="utf-8")
        baseline, baseline_process = _observed(
            case, edited=False, sandbox=sandbox, image=image, python=python,
            workdir=workdir, evidence_dir=run_dir, composition=composition,
        )
        expected_exit = case["check"]["expected_baseline_exit"]
        expected_stdout = case["check"]["expected_baseline_stdout"]
        if baseline_process.returncode != expected_exit or baseline_process.stdout != expected_stdout:
            raise ExecutorError("case_baseline_check_failed")
        passed, passed_process = _observed(
            case, edited=True, sandbox=sandbox, image=image, python=python,
            workdir=workdir, evidence_dir=run_dir, composition=composition,
        )
        expected_exit = 0
        expected_stdout = case["check"]["expected_pass_stdout"]
        if passed_process.returncode != 0 or passed_process.stdout != expected_stdout:
            raise ExecutorError("case_pass_check_failed")
    evidence = {
        "schema_version": "herdr-worker01-execution-evidence-1",
        "run_token": run_token,
        "case_sha256": fixture["case_sha256"],
        "sandbox": sandbox,
        "image": image if sandbox == "podman" else None,
        "baseline": baseline,
        "pass": passed,
        "authority_created": False,
        "queue_written": False,
        "credentials_created": False,
        "model_calls": 0,
    }
    evidence_bytes = _canonical(evidence) + b"\n"
    _write(run_dir / "evidence.json", evidence_bytes, 0o600)
    result = _base_result(
        composition, run_token, _sha256(evidence_bytes), attempt_id=0, attempts=0,
        status="completed",
        completed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    )
    comp.verify_result(composition, result, run_token)
    _write(run_dir / "result.json", _canonical(result) + b"\n", 0o600)
    return evidence, result, "completed"


def execute(
    composition_path: str | os.PathLike[str],
    fixture_path: str | os.PathLike[str],
    *,
    run_token: str = comp.RUN_TOKEN,
    sandbox: str = "local",
    image: str = "python:3.11-slim",
    python: str | None = None,
    simulate_interruption: bool = False,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Execute the data-only fixture and write evidence/result.

    ``local`` is the deterministic test mode.  ``podman`` uses the existing
    Podman binary with ``--network=none`` and the supplied image; the caller is
    responsible for a trusted local image.  This adapter still does not perform
    Herdr admission or create authority, queue state or credentials.
    """
    if sandbox not in {"local", "podman"}:
        raise ExecutorError("sandbox_mode_denied")
    composition, fixture, case = load_fixture(
        composition_path, fixture_path, run_token
    )
    run_token = fixture["run_token"]
    evidence_store = composition.evidence_store
    run_dir = evidence_store / run_token
    result_path = run_dir / "result.json"
    interrupted_path = run_dir / "interrupted.json"
    if result_path.exists():
        raise ExecutorError("duplicate_execution")
    if interrupted_path.exists():
        interrupted = _read_json(interrupted_path, "interrupted")
        _require_result_binding(composition, interrupted, run_token)
        raise ExecutorError("interrupted_execution_requires_recovery")
    evidence_store.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(evidence_store, 0o700)
    run_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(run_dir, 0o700)
    if simulate_interruption:
        interrupted = _base_result(
            composition, run_token, _sha256(b"worker01-interrupted"),
            attempt_id=1, attempts=1, status="interrupted",
            completed_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        )
        _write(interrupted_path, _canonical(interrupted) + b"\n")
        return {"simulated": True}, {"status": "interrupted"}, "interrupted"
    # Record the attempt before any subprocess starts. A crash or timeout leaves
    # a durable, nonterminal record; it cannot be retried as a fresh attempt.
    started = _base_result(
        composition, run_token, _sha256(b"worker01-attempt-started"),
        attempt_id=1, attempts=1, status="interrupted",
        completed_at="",
    )
    _write(interrupted_path, _canonical(started) + b"\n")
    python = python or sys.executable
    evidence, result, status = _run_case(
        composition, fixture, case, sandbox=sandbox, image=image, python=python,
        run_dir=run_dir,
    )
    interrupted_path.unlink()
    return evidence, result, status


def recover(
    composition_path: str | os.PathLike[str],
    fixture_path: str | os.PathLike[str],
    *,
    run_token: str = comp.RUN_TOKEN,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Recover an explicit interrupted attempt without inventing a pass."""
    composition, fixture, _case = load_fixture(
        composition_path, fixture_path, run_token
    )
    run_token = fixture["run_token"]
    run_dir = composition.evidence_store / run_token
    result_path = run_dir / "result.json"
    interrupted_path = run_dir / "interrupted.json"
    if result_path.exists():
        raise ExecutorError("duplicate_execution")
    if not interrupted_path.exists():
        raise ExecutorError("interrupted_record_missing")
    interrupted = _read_json(interrupted_path, "interrupted")
    _require_result_binding(composition, interrupted, run_token)
    if interrupted["attempt_id"] <= 0 or interrupted["attempts"] < interrupted["attempt_id"]:
        raise ExecutorError("interrupted_attempt_identity_invalid")
    recovered = comp.recover_result(composition, interrupted, run_token)
    # No arithmetic evidence was produced by the interrupted attempt. Preserve
    # the original record and return a nonterminal reconciliation result.
    return {"status": "unsettled"}, recovered, "interrupted_recovery_required"


def _require_result_binding(composition: comp.Worker01Host,
                            result: dict[str, Any], run_token: str) -> None:
    if not isinstance(result, dict):
        raise ExecutorError("result_must_be_object")
    required = {
        "task_id", "project_id", "worker_id", "fencing_token", "run_token",
        "status", "evidence_store", "result_sha256", "attempt_id", "attempts",
        "completed_at",
    }
    if not required <= set(result):
        raise ExecutorError("result_binding_schema_mismatch")
    if result["task_id"] != composition.task_id:
        raise ExecutorError("result_task_id_mismatch")
    if result["project_id"] != composition.project_id:
        raise ExecutorError("result_project_id_mismatch")
    if result["worker_id"] != composition.worker_id:
        raise ExecutorError("result_worker_id_mismatch")
    if result["fencing_token"] != composition.fencing_token:
        raise ExecutorError("result_fencing_token_mismatch")
    if result["run_token"] != run_token:
        raise ExecutorError("result_run_token_mismatch")
    if result["evidence_store"] != str(composition.evidence_store):
        raise ExecutorError("result_evidence_store_mismatch")
    if type(result["attempt_id"]) is not int or type(result["attempts"]) is not int:
        raise ExecutorError("result_attempt_identity_invalid")


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Execute a data-only Worker01 fixture and write bound evidence."
    )
    parser.add_argument("--composition", required=True)
    parser.add_argument("--fixture", required=True)
    parser.add_argument("--sandbox", choices=("local", "podman"), default="local")
    parser.add_argument("--image", default="python:3.11-slim")
    parser.add_argument("--python", default=None)
    parser.add_argument("--simulate-interruption", action="store_true")
    parser.add_argument("--recover", action="store_true")
    parser.add_argument("--run-token", default=comp.RUN_TOKEN)
    args = parser.parse_args(argv)
    try:
        composition = comp.load_composition(args.composition)
        if args.recover:
            evidence, result, status = recover(
                args.composition, args.fixture, run_token=args.run_token
            )
        else:
            evidence, result, status = execute(
                args.composition, args.fixture, run_token=args.run_token,
                sandbox=args.sandbox, image=args.image, python=args.python,
                simulate_interruption=args.simulate_interruption,
            )
        print(json.dumps({
            "status": status,
            "run_token": args.run_token,
            "evidence_store": str(composition.evidence_store),
            "result": {key: result[key] for key in (
                "task_id", "project_id", "worker_id", "fencing_token",
                "run_token", "status", "attempt_id", "attempts",
            )},
            "evidence_status": evidence.get("status"),
        }, sort_keys=True))
        return 0 if status == "completed" else 3
    except (comp.CompositionError, ExecutorError) as error:
        print(json.dumps({"error": str(error)}, sort_keys=True))
        return 2


if __name__ == "__main__":
    raise SystemExit(_main())