# pyright: reportMissingImports=false
import hashlib
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "herdr"))
# pyright: ignore[reportMissingImports]
import worker01_chain as chain
# pyright: ignore[reportMissingImports]
import worker01_composition as comp
# pyright: ignore[reportMissingImports]
import worker01_executor as ex

COMPOSITION = ROOT / "deploy" / "herdr" / "compositions" / "worker01-host-acceptance.json"


def _write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _composition(tmp: Path) -> str:
    raw = json.loads(COMPOSITION.read_text(encoding="utf-8"))
    raw["host"]["evidence_store"] = str(tmp / "evidence-store")
    path = tmp / "composition.json"
    _write_json(path, raw)
    return str(path)


def _fixture(tmp: Path, composition_path: str, name: str = "fixture") -> Path:
    host = comp.load_composition(composition_path)
    output = tmp / name
    comp.prepare_fixture(host, str(output))
    return output


def _admission(host: comp.Worker01Host, run_token: str = comp.RUN_TOKEN) -> dict:
    return {
        "admission_performed": True,
        "admission_created_by_driver": False,
        "budget_authority": "existing-herdr-admission",
        "source_admission": "existing/herdr/protected",
        "task_id": host.task_id,
        "project_id": host.project_id,
        "worker_id": host.worker_id,
        "fencing_token": host.fencing_token,
        "run_token": run_token,
        "evidence_store": str(host.evidence_store),
        "model_calls": 0,
        "auth_calls": 0,
        "github_calls": 0,
        "admission_until": (
            datetime.now(timezone.utc) + timedelta(hours=1)
        ).isoformat(),
    }


def _setup(tmp: Path):
    composition_path = _composition(tmp)
    fixture = _fixture(tmp, composition_path)
    host = comp.load_composition(composition_path)
    admission_path = tmp / "admission.json"
    _write_json(admission_path, _admission(host))
    return composition_path, fixture, admission_path, host


class Worker01ChainTests(unittest.TestCase):
    def test_chain_happy_path_and_existing_admission_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            composition_path, fixture, admission_path, host = _setup(tmp)
            admission_before = _sha(admission_path)
            receipt = chain.run_chain(
                composition_path,
                fixture,
                admission_path,
                run_token=comp.RUN_TOKEN,
            )
            self.assertEqual(receipt["status"], "completed")
            self.assertTrue(receipt["admission_verified"])
            self.assertFalse(receipt["admission_created_by_driver"])
            self.assertFalse(receipt["duplicate_verified"])
            self.assertEqual(receipt["model_calls"], 0)
            self.assertEqual(receipt["auth_calls"], 0)
            self.assertEqual(receipt["github_calls"], 0)
            self.assertFalse(receipt["queue_written"])
            self.assertFalse(receipt["credentials_created"])
            self.assertEqual(receipt["result"]["status"], "completed")
            self.assertEqual(receipt["result"]["attempt_id"], 0)
            comp.verify_result(host, receipt["result"], comp.RUN_TOKEN)
            self.assertEqual(_sha(admission_path), admission_before)
            run_dir = host.evidence_store / comp.RUN_TOKEN
            self.assertTrue((run_dir / "evidence.json").is_file())
            self.assertTrue((run_dir / "result.json").is_file())

    def test_chain_duplicate_verifies_without_reexecution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            composition_path, fixture, admission_path, host = _setup(tmp)
            first = chain.run_chain(
                composition_path, fixture, admission_path, run_token=comp.RUN_TOKEN
            )
            run_dir = host.evidence_store / comp.RUN_TOKEN
            before = {
                path: _sha(path)
                for path in run_dir.rglob("*")
                if path.is_file()
            }
            second = chain.run_chain(
                composition_path, fixture, admission_path, run_token=comp.RUN_TOKEN
            )
            self.assertEqual(second["status"], "completed_duplicate")
            self.assertTrue(second["duplicate_verified"])
            comp.verify_result(host, second["result"], comp.RUN_TOKEN)
            after = {
                path: _sha(path)
                for path in run_dir.rglob("*")
                if path.is_file()
            }
            self.assertEqual(before, after)

    def test_chain_interruption_and_recovery_preserve_binding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            composition_path, fixture, admission_path, host = _setup(tmp)
            _evidence, _interrupted, status = ex.execute(
                composition_path,
                fixture,
                run_token=comp.RUN_TOKEN,
                simulate_interruption=True,
            )
            self.assertEqual(status, "interrupted")
            run_dir = host.evidence_store / comp.RUN_TOKEN
            self.assertTrue((run_dir / "interrupted.json").is_file())
            self.assertFalse((run_dir / "result.json").exists())
            receipt = chain.run_chain(
                composition_path,
                fixture,
                admission_path,
                run_token=comp.RUN_TOKEN,
                recover=True,
            )
            self.assertEqual(receipt["status"], "interrupted_recovery_required")
            result = receipt["result"]
            self.assertEqual(result["attempt_id"], 1)
            self.assertEqual(result["attempts"], 1)
            self.assertFalse(result["recovery"]["recovered"])
            self.assertEqual(result["recovery"]["original_task_id"], host.task_id)
            self.assertEqual(result["run_token"], comp.RUN_TOKEN)
            self.assertFalse((run_dir / "result.json").exists())

    def test_duplicate_requires_intact_evidence(self) -> None:
        for mode in ("missing", "corrupt", "wrong_case"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                composition_path, fixture, admission_path, host = _setup(tmp)
                chain.run_chain(composition_path, fixture, admission_path)
                path = host.evidence_store / comp.RUN_TOKEN / "evidence.json"
                if mode == "missing":
                    path.unlink()
                elif mode == "corrupt":
                    path.write_text("invalid", encoding="utf-8")
                else:
                    evidence = json.loads(path.read_text(encoding="utf-8"))
                    evidence["case_sha256"] = "0" * 64
                    _write_json(path, evidence)
                with self.assertRaises(chain.ChainError):
                    chain.run_chain(composition_path, fixture, admission_path)

    def test_chain_missing_admission_rejected_before_execution(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            composition_path, fixture, _admission_path, host = _setup(tmp)
            with self.assertRaises(chain.ChainError) as context:
                chain.run_chain(
                    composition_path,
                    fixture,
                    tmp / "missing-admission.json",
                    run_token=comp.RUN_TOKEN,
                )
            self.assertEqual(str(context.exception), "admission_missing")
            self.assertFalse(
                (host.evidence_store / comp.RUN_TOKEN / "result.json").exists()
            )

    def test_chain_invalid_admissions_rejected_before_execution(self) -> None:
        invalid_cases = {
            "wrong_run": {"run_token": "11111111111111111111111111111111"},
            "wrong_project": {"project_id": "wrong-project"},
            "wrong_task": {"task_id": "wrong-task"},
            "wrong_worker": {"worker_id": "wrong-worker"},
            "wrong_fencing": {"fencing_token": 2},
            "fractional_fencing": {"fencing_token": 1.9},
            "wrong_evidence": {"evidence_store": "/tmp/wrong-evidence"},
            "not_performed": {"admission_performed": False},
            "created_by_driver": {"admission_created_by_driver": True},
            "model_calls": {"model_calls": 1},
            "auth_calls": {"auth_calls": 1},
            "github_calls": {"github_calls": 1},
            "expired": {
                "admission_until": (
                    datetime.now(timezone.utc) - timedelta(hours=1)
                ).isoformat()
            },
        }
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            composition_path, fixture, admission_path, host = _setup(tmp)
            base = _admission(host)
            for name, override in invalid_cases.items():
                with self.subTest(invalid=name):
                    data = dict(base)
                    data.update(override)
                    _write_json(admission_path, data)
                    with self.assertRaises(chain.ChainError):
                        chain.run_chain(
                            composition_path,
                            fixture,
                            admission_path,
                            run_token=comp.RUN_TOKEN,
                        )
                    self.assertFalse(
                        (host.evidence_store / comp.RUN_TOKEN / "result.json").exists()
                    )

    def test_chain_does_not_create_admission_queue_or_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            composition_path, fixture, admission_path, host = _setup(tmp)
            admission_before = _sha(admission_path)
            receipt = chain.run_chain(
                composition_path, fixture, admission_path, run_token=comp.RUN_TOKEN
            )
            self.assertEqual(receipt["status"], "completed")
            self.assertEqual(_sha(admission_path), admission_before)
            self.assertFalse((host.evidence_store / "queue").exists())
            self.assertFalse((host.evidence_store / "credentials").exists())
            self.assertFalse((host.evidence_store / "authority").exists())
            run_dir = host.evidence_store / comp.RUN_TOKEN
            self.assertEqual(
                sorted(path.name for path in run_dir.iterdir()),
                ["evidence.json", "result.json"],
            )


if __name__ == "__main__":
    unittest.main()