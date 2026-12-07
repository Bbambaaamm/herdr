"""Worker01 host composition, deterministic fixture and result binding tests."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy/herdr"))

import worker01_composition as w  # noqa: E402

COMPOSITION = ROOT / "deploy/herdr/compositions/worker01-host-acceptance.json"


def composition_bytes() -> bytes:
    return COMPOSITION.read_bytes()


def load() -> w.Worker01Host:
    return w.load_composition(COMPOSITION, hashlib.sha256(composition_bytes()).hexdigest())


def result(**overrides: object) -> dict[str, object]:
    host = load()
    value: dict[str, object] = {
        "task_id": host.task_id,
        "project_id": host.project_id,
        "worker_id": host.worker_id,
        "fencing_token": host.fencing_token,
        "run_token": w.RUN_TOKEN,
        "status": "completed",
        "evidence_store": str(host.evidence_store),
        "result_sha256": "a" * 64,
        "attempt_id": 0,
        "attempts": 0,
        "completed_at": "2026-12-06T12:00:00+00:00",
    }
    value.update(overrides)
    return value


class Worker01CompositionTest(unittest.TestCase):
    def test_composition_identity_and_zero_budget(self) -> None:
        host = load()
        self.assertEqual(host.hostname, "herdr-worker-01")
        self.assertEqual(host.user, "herdrsvc")
        self.assertEqual(host.worker_id, "worker01")
        self.assertEqual(host.project_id, "herdr-worker01-acceptance")
        self.assertEqual(host.task_id, "worker01-host-acceptance-20261206")
        self.assertEqual(host.fencing_token, 1)
        self.assertEqual(host.pilot["max_model_calls"], 0)
        self.assertEqual(host.pilot["max_cost_microusd"], 0)
        self.assertTrue(host.pilot["no_model_calls"])
        self.assertEqual(host.consumer_grants["providers"], {})
        self.assertEqual(host.consumer_grants["github"]["max_calls"], 0)
        self.assertEqual(host.sandbox["network"], "none")
        self.assertEqual(str(host.runtime["python"]), w.release_manifest(ROOT, COMPOSITION)["target"]["runtime_python"])

    def test_rejects_wrong_worker_project_task_and_fencing(self) -> None:
        mutations = [
            (lambda d: d["host"].update(hostname="wrong-worker"), "wrong_worker_hostname_denied"),
            (lambda d: d["host"].update(user="root"), "wrong_worker_user_denied"),
            (lambda d: d["host"].update(worker_id="other"), "wrong_worker_id_denied"),
            (lambda d: d["host"].update(project_id="other-project"), "wrong_project_denied"),
            (lambda d: d["host"].update(task_id="other-task"), "wrong_task_denied"),
            (lambda d: d["host"].update(fencing_token=0), "fencing_token_must_be_positive"),
            (lambda d: d["host"].update(receipt_prefix="staging"), "receipt_prefix_must_be_worker01"),
        ]
        for mutate, expected in mutations:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                data = json.loads(composition_bytes())
                mutate(data)
                path = Path(tmp) / "composition.json"
                path.write_text(json.dumps(data))
                with self.assertRaises(w.CompositionError, msg=expected):
                    w.load_composition(path)

    def test_rejects_wrong_model_budget_and_administration(self) -> None:
        mutations = [
            (lambda d: d["pilot"].update(model="paid-model"), "deterministic_fixture_model_required"),
            (lambda d: d["pilot"].update(max_model_calls=1), "deterministic_fixture_must_have_zero_budget"),
            (lambda d: d["pilot"].update(max_cost_microusd=1), "deterministic_fixture_must_have_zero_budget"),
            (lambda d: d["pilot"].update(no_model_calls=False), "deterministic_fixture_administration_required"),
            (lambda d: d["pilot"].update(administrator_window_seconds=1), "deterministic_fixture_administration_required"),
            (lambda d: d["pilot"].update(base_commit="0" * 40), "pilot_base_commit_mismatch"),
        ]
        for mutate, expected in mutations:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                data = json.loads(composition_bytes())
                mutate(data)
                path = Path(tmp) / "composition.json"
                path.write_text(json.dumps(data))
                with self.assertRaises(w.CompositionError, msg=expected):
                    w.load_composition(path)

    def test_rejects_unsafe_paths_sandbox_grants_and_bounds(self) -> None:
        mutations = [
            (lambda d: d["host"].update(registry_root="relative/path"), "must_be_absolute_without_dotdot"),
            (lambda d: d["host"].update(workspace="/tmp/../etc"), "must_be_absolute_without_dotdot"),
            (lambda d: d["host"]["sandbox"].update(network="bridge"), "sandbox_network_must_be_none"),
            (lambda d: d["host"]["sandbox"].update(mode="host-network"), "sandbox_mode_denied"),
            (lambda d: d["host"]["consumer_grants"].update(providers={"nous": {"max_cost_microusd": 0}}),
             "consumer_providers_must_be_empty"),
            (lambda d: d["host"]["consumer_grants"].update(local_fixture_requests=17),
             "consumer_local_fixture_requests_bound"),
            (lambda d: d["capacity"].update(disk_floor_bytes=-1), "must_be_nonnegative_integer"),
            (lambda d: d["lifetimes"].update(work_seconds=601), "approved_fixture_lifetimes_changed"),
            (lambda d: d["runtime"].update(root=d["runtime"]["home"]), "runtime_root_must_differ_from_home"),
            (lambda d: d["runtime"].update(code=d["runtime"]["root"]), "runtime_code_inside_runtime_root_denied"),
        ]
        for mutate, expected in mutations:
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as tmp:
                data = json.loads(composition_bytes())
                mutate(data)
                path = Path(tmp) / "composition.json"
                path.write_text(json.dumps(data))
                with self.assertRaises(w.CompositionError, msg=expected):
                    w.load_composition(path)

    def test_prepare_fixture_is_data_only_and_deterministic(self) -> None:
        host = load()
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "fixture"
            receipt = w.prepare_fixture(host, output)
            self.assertTrue(receipt["fixture_only"])
            self.assertFalse(receipt["authority_created"])
            self.assertFalse(receipt["queue_written"])
            self.assertFalse(receipt["credentials_created"])
            self.assertEqual(receipt["model_calls"], 0)
            self.assertEqual(receipt["run_token"], w.RUN_TOKEN)
            self.assertEqual(receipt["case_sha256"],
                             hashlib.sha256((output / "case.json").read_bytes()).hexdigest())
            self.assertTrue((output / "case.sha256").is_file())
            self.assertTrue((output / "run.token").is_file())
            case = json.loads((output / "case.json").read_bytes())
            self.assertEqual(case["schema_version"], "herdr-offline-clean-case-1")
            self.assertEqual(case["case_id"], "arithmetic-v1")
            self.assertEqual(case["source_main"], w.CLEAN_CASE_SOURCE_COMMIT)
            self.assertEqual(case["limits"]["max_external_model_calls"], 0)
            self.assertEqual(case["limits"]["max_external_auth_calls"], 0)
            self.assertEqual(case["limits"]["max_external_github_calls"], 0)
            self.assertEqual(case["limits"]["max_cost_microusd"], 0)
            self.assertEqual(case["edits"], {"arithmetic.py": "def add(left, right):\n    return left + right\n"})
            binding = receipt["result_binding"]
            self.assertEqual(binding["task_id"], host.task_id)
            self.assertEqual(binding["project_id"], host.project_id)
            self.assertEqual(binding["worker_id"], host.worker_id)
            self.assertEqual(binding["fencing_token"], host.fencing_token)
            self.assertEqual(binding["run_token"], w.RUN_TOKEN)
            self.assertEqual(binding["evidence_store"], str(host.evidence_store))
            with self.assertRaises(w.CompositionError):
                w.prepare_fixture(host, output)

    def test_result_binding_and_forged_identity_rejected(self) -> None:
        host = load()
        self.assertEqual(w.verify_result(host, result()), result())
        mutations = [
            ({"task_id": "other-task"}, "result_task_id_mismatch"),
            ({"project_id": "other-project"}, "result_project_id_mismatch"),
            ({"worker_id": "other-worker"}, "result_worker_id_mismatch"),
            ({"fencing_token": 0}, "result_fencing_token_mismatch"),
            ({"run_token": "0" * 32}, "result_run_token_mismatch"),
            ({"status": "failed"}, "result_not_terminal_success"),
            ({"evidence_store": "/tmp/other-store"}, "result_evidence_store_mismatch"),
            ({"result_sha256": "0"}, "result_sha256_must_be_hex64"),
            ({"completed_at": ""}, "result_completed_at_required"),
            ({"attempts": 1, "attempt_id": 1}, "recovered_attempt_requires_recovery_marker"),
            ({"attempts": 1, "attempt_id": 1,
              "recovery": {"interrupted": True, "recovered": False,
                           "original_task_id": host.task_id, "recovery_token": "a" * 32}},
             "recovery_marker_incomplete"),
            ({"attempts": 1, "attempt_id": 1,
              "recovery": {"interrupted": True, "recovered": True,
                           "original_task_id": "other-task", "recovery_token": "a" * 32}},
             "recovery_task_id_mismatch"),
            ({"attempts": 1, "attempt_id": 1,
              "recovery": {"interrupted": True, "recovered": True,
                           "original_task_id": host.task_id, "recovery_token": "not-hex"}},
             "recovery_token_must_be_32_hex"),
            ({"extra": True}, "result_schema_mismatch"),
        ]
        for overrides, expected in mutations:
            with self.subTest(expected=expected):
                with self.assertRaises(w.CompositionError, msg=expected):
                    w.verify_result(host, result(**overrides))

    def test_recovered_result_binds_original_task(self) -> None:
        host = load()
        recovered = result(
            attempt_id=1, attempts=1,
            recovery={
                "interrupted": True,
                "recovered": True,
                "original_task_id": host.task_id,
                "recovery_token": "b" * 32,
            },
        )
        self.assertEqual(w.verify_result(host, recovered), recovered)
        interrupted = result(attempt_id=1, attempts=1)
        bound = w.recover_result(host, interrupted)
        self.assertEqual(bound["task_id"], host.task_id)
        self.assertEqual(bound["project_id"], host.project_id)
        self.assertEqual(bound["worker_id"], host.worker_id)
        self.assertEqual(bound["fencing_token"], host.fencing_token)
        self.assertEqual(bound["run_token"], w.RUN_TOKEN)
        self.assertTrue(bound["recovery"]["interrupted"])
        self.assertFalse(bound["recovery"]["recovered"])
        with self.assertRaises(w.CompositionError):
            w.verify_result(host, bound)

    def test_release_manifest_has_exact_candidate_and_target(self) -> None:
        manifest = w.release_manifest(ROOT, COMPOSITION)
        self.assertEqual(manifest["schema_version"], "herdr-worker01-release-manifest-1")
        header = subprocess.check_output(
            ["git", "-C", str(ROOT), "cat-file", "-p", "HEAD"], text=True
        ).split("\n\n", 1)[0]
        parent = next(line[7:] for line in header.splitlines()
                      if line.startswith("parent "))
        self.assertEqual(manifest["base_commit"], parent)
        self.assertEqual(manifest["clean_case_source_commit"], w.CLEAN_CASE_SOURCE_COMMIT)
        self.assertEqual(manifest["candidate_commit"], subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip())
        paths = [row["path"] for row in manifest["files"]]
        self.assertIn("deploy/herdr/worker01_composition.py", paths)
        self.assertIn("deploy/herdr/compositions/worker01-host-acceptance.json", paths)
        self.assertEqual(len(paths), len(set(paths)))
        target = manifest["target"]
        self.assertEqual(target["hostname"], "herdr-worker-01")
        self.assertEqual(target["user"], "herdrsvc")
        self.assertEqual(target["runtime_root"], "/home/herdrsvc/execution/worker01-host-acceptance")
        self.assertEqual(target["runtime_code"],
                         "/home/herdrsvc/herdr-managed-proposal-7p8Xm5kU/code-3ce34338")
        self.assertEqual(target["runtime_sdk"],
                         "/home/herdrsvc/herdr-managed-proposal-7p8Xm5kU/sdk-3ce34338/hermes")
        self.assertEqual(manifest["public_model_calls"], 0)
        self.assertEqual(manifest["model_calls"], 0)
        self.assertFalse(manifest["queue_written"])
        self.assertFalse(manifest["credentials_created"])
        self.assertTrue(manifest["checks"])
        self.assertTrue(manifest["rollback"])


    def test_clean_case_is_accepted_by_existing_reader_and_isolated_oracle(self) -> None:
        from runpy import run_path
        reader = run_path(str(ROOT / "tests/physical/offline_pilot.py"))["read_clean_case"]
        case = w._clean_case()
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            case_path = directory / "case.json"
            case_path.write_bytes(json.dumps(case, sort_keys=True).encode())
            self.assertEqual(reader(case_path, hashlib.sha256(case_path.read_bytes()).hexdigest()), case)
            for name, body in case["files"].items():
                (directory / name).write_text(body)
            check = [sys.executable, "-I", "-B", str(directory / case["check"]["script"])]
            baseline = subprocess.run(check, cwd=directory, capture_output=True, timeout=20)
            self.assertEqual((baseline.returncode, baseline.stdout), (1, b"FAIL\n"))
            for name, body in case["edits"].items():
                (directory / name).write_text(body)
            fixed = subprocess.run(check, cwd=directory, capture_output=True, timeout=20)
            self.assertEqual((fixed.returncode, fixed.stdout), (0, b"PASS\n"))

    def test_nonzero_github_grant_and_unfinished_recovery(self) -> None:
        data = json.loads(composition_bytes())
        data["host"]["consumer_grants"]["github"]["max_calls"] = 1
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "composition.json"
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(w.CompositionError, "consumer_github_calls_must_be_zero"):
                w.load_composition(path)
        interrupted = result(status="interrupted", completed_at="", attempt_id=1, attempts=1)
        recovered = w.recover_result(load(), interrupted)
        self.assertEqual(recovered["status"], "interrupted_recovery_required")
        self.assertFalse(recovered["recovery"]["recovered"])

    def test_release_manifest_rejects_different_commit(self) -> None:
        with self.assertRaisesRegex(w.CompositionError, "candidate_checkout_mismatch"):
            w.release_manifest(ROOT, COMPOSITION, candidate_commit="0" * 40)


if __name__ == "__main__":
    unittest.main()