"""Worker01 chain: existing Herdr admission -> deterministic executor -> result.

This driver does not create admission authority, model/auth/GitHub calls, queue
items or credentials.  It consumes an existing Herdr admission record, verifies
its binding/zero-call/window constraints, then invokes the Worker01 executor
(data-only fixture) and returns the bound result.  The real admission producer
remains the existing protected Herdr admission; this is the Worker01 executor
chain contract, not a replacement for the existing ordinary-worker path.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import worker01_composition as comp
import worker01_executor as ex


class ChainError(ValueError):
    pass


AD_REQUIRED = (
    "admission_performed",
    "admission_created_by_driver",
    "budget_authority",
    "source_admission",
    "task_id",
    "project_id",
    "worker_id",
    "fencing_token",
    "run_token",
    "evidence_store",
    "model_calls",
    "auth_calls",
    "github_calls",
    "admission_until",
)


def _read_json(path: str | os.PathLike[str], label: str) -> dict[str, Any]:
    try:
        data = json.loads(
            Path(path).read_bytes(),
            object_pairs_hook=comp._no_duplicates,
            parse_constant=comp._reject_constant,
        )
    except FileNotFoundError as error:
        raise ChainError(f"{label}_missing") from error
    except (OSError, ValueError) as error:
        raise ChainError(f"{label}_unreadable") from error
    if not isinstance(data, dict):
        raise ChainError(f"{label}_must_be_object")
    return data


def _require_admission(
    composition: comp.Worker01Host, admission: dict[str, Any], run_token: str
) -> None:
    missing = [key for key in AD_REQUIRED if key not in admission]
    if missing:
        raise ChainError("admission_schema_missing_required_fields")
    if admission["admission_performed"] is not True:
        raise ChainError("admission_not_performed")
    if admission["admission_created_by_driver"] is not False:
        raise ChainError("admission_created_by_driver_forbidden")
    if not isinstance(admission["budget_authority"], str) or not admission["budget_authority"]:
        raise ChainError("admission_budget_authority_required")
    if (
        not isinstance(admission["source_admission"], str)
        or not admission["source_admission"].startswith("existing/")
    ):
        raise ChainError("admission_source_must_be_existing")
    if admission["task_id"] != composition.task_id:
        raise ChainError("admission_task_mismatch")
    if admission["project_id"] != composition.project_id:
        raise ChainError("admission_project_mismatch")
    if admission["worker_id"] != composition.worker_id:
        raise ChainError("admission_worker_mismatch")
    if (type(admission["fencing_token"]) is not int
            or admission["fencing_token"] != composition.fencing_token):
        raise ChainError("admission_fencing_mismatch")
    if admission["run_token"] != run_token:
        raise ChainError("admission_run_token_mismatch")
    if admission["evidence_store"] != str(composition.evidence_store):
        raise ChainError("admission_evidence_store_mismatch")
    if admission["model_calls"] != 0:
        raise ChainError("admission_model_calls_nonzero_forbidden")
    if admission["auth_calls"] != 0:
        raise ChainError("admission_auth_calls_nonzero_forbidden")
    if admission["github_calls"] != 0:
        raise ChainError("admission_github_calls_nonzero_forbidden")
    until = admission["admission_until"]
    if not isinstance(until, str):
        raise ChainError("admission_until_required")
    try:
        expires = datetime.fromisoformat(until.replace("Z", "+00:00"))
    except ValueError as error:
        raise ChainError("admission_until_invalid") from error
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires <= datetime.now(timezone.utc):
        raise ChainError("admission_expired")


def _receipt(
    admission: dict[str, Any],
    result: dict[str, Any],
    *,
    status: str,
    duplicate_verified: bool,
) -> dict[str, Any]:
    return {
        "status": status,
        "admission_verified": True,
        "admission_performed": True,
        "admission_created_by_driver": False,
        "admission_source": admission["source_admission"],
        "admission_budget_authority": admission["budget_authority"],
        "admission_until": admission["admission_until"],
        "run_token": result["run_token"],
        "evidence_store": result["evidence_store"],
        "result": result,
        "duplicate_verified": duplicate_verified,
        "model_calls": 0,
        "auth_calls": 0,
        "github_calls": 0,
        "queue_written": False,
        "credentials_created": False,
        "public_model_calls": 0,
    }


def _read_existing_result(
    composition: comp.Worker01Host, run_token: str
) -> dict[str, Any]:
    path = composition.evidence_store / run_token / "result.json"
    if not path.is_file():
        raise ChainError("existing_result_missing")
    try:
        result = json.loads(path.read_bytes())
    except (OSError, ValueError) as error:
        raise ChainError("existing_result_unreadable") from error
    if not isinstance(result, dict):
        raise ChainError("existing_result_must_be_object")
    return result


def run_chain(
    composition_path: str | os.PathLike[str],
    fixture_path: str | os.PathLike[str],
    admission_path: str | os.PathLike[str],
    run_token: str = comp.RUN_TOKEN,
    *,
    sandbox: str = "local",
    image: str = "python:3.11-slim",
    recover: bool = False,
) -> dict[str, Any]:
    composition = comp.load_composition(composition_path)
    admission = _read_json(admission_path, "admission")
    _require_admission(composition, admission, run_token)

    try:
        if recover:
            _evidence, result, status = ex.recover(
                composition_path, fixture_path, run_token=run_token
            )
        else:
            _evidence, result, status = ex.execute(
                composition_path,
                fixture_path,
                run_token=run_token,
                sandbox=sandbox,
                image=image,
            )
    except ex.ExecutorError as error:
        if str(error) == "duplicate_execution" and not recover:
            result = _read_existing_result(composition, run_token)
            comp.verify_result(composition, result, run_token)
            _, fixture, case = ex.load_fixture(composition_path, fixture_path, run_token)
            evidence_path = composition.evidence_store / run_token / "evidence.json"
            try:
                evidence_bytes = evidence_path.read_bytes()
                evidence = json.loads(evidence_bytes, object_pairs_hook=comp._no_duplicates,
                                      parse_constant=comp._reject_constant)
            except (OSError, ValueError) as error:
                raise ChainError("existing_evidence_unreadable") from error
            if (not isinstance(evidence, dict)
                    or result.get("status") != "completed"
                    or not isinstance(evidence.get("baseline"), dict)
                    or not isinstance(evidence.get("pass"), dict)
                    or ex._sha256(evidence_bytes) != result["result_sha256"]
                    or evidence.get("schema_version") != "herdr-worker01-execution-evidence-1"
                    or evidence.get("run_token") != run_token
                    or evidence.get("case_sha256") != fixture["case_sha256"]
                    or evidence.get("baseline", {}).get("exit_code") != 1
                    or evidence.get("baseline", {}).get("stdout") != case["check"]["expected_baseline_stdout"]
                    or evidence.get("pass", {}).get("exit_code") != 0
                    or evidence.get("pass", {}).get("stdout") != case["check"]["expected_pass_stdout"]
                    or any(evidence.get(key) is not False for key in
                           ("authority_created", "queue_written", "credentials_created"))
                    or evidence.get("model_calls") != 0):
                raise ChainError("existing_evidence_mismatch")
            return _receipt(
                admission, result, status="completed_duplicate", duplicate_verified=True
            )
        raise

    if status == "completed":
        comp.verify_result(composition, result, run_token)
    elif status != "interrupted_recovery_required":
        raise ChainError("unexpected_executor_status")
    return _receipt(admission, result, status=status, duplicate_verified=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Worker01 chain: existing admission -> deterministic executor -> result"
    )
    parser.add_argument("--composition", required=True)
    parser.add_argument("--fixture", required=True)
    parser.add_argument("--admission-json", required=True)
    parser.add_argument("--run-token", default=comp.RUN_TOKEN)
    parser.add_argument("--sandbox", choices=("local", "podman"), default="local")
    parser.add_argument("--image", default="python:3.11-slim")
    parser.add_argument("--recover", action="store_true")
    args = parser.parse_args(argv)
    try:
        receipt = run_chain(
            args.composition,
            args.fixture,
            args.admission_json,
            run_token=args.run_token,
            sandbox=args.sandbox,
            image=args.image,
            recover=args.recover,
        )
    except (ChainError, ex.ExecutorError, comp.CompositionError) as error:
        print(json.dumps({"error": str(error)}, sort_keys=True))
        return 1
    print(json.dumps(receipt, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))