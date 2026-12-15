import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "deploy" / "herdr"))

# pyright: ignore[reportMissingImports]
import worker01_composition as comp
# pyright: ignore[reportMissingImports]
import worker01_executor as ex

COMPOSITION = ROOT / "deploy" / "herdr" / "compositions" / "worker01-host-acceptance.json"


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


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


def _run_dir(composition_path: str) -> Path:
    return comp.load_composition(composition_path).evidence_store / comp.RUN_TOKEN


class Worker01ExecutorTests(unittest.TestCase):
    def _setup(self, tmp: Path, name: str = "fixture") -> tuple[str, Path]:
        composition_path = _composition(tmp)
        fixture = _fixture(tmp, composition_path, name)
        return composition_path, fixture

    def test_execute_local_binds_result_and_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            composition_path, fixture = self._setup(tmp)
            composition = comp.load_composition(composition_path)
            evidence, result, status = ex.execute(
                composition_path, fixture, run_token=comp.RUN_TOKEN
            )
            self.assertEqual(status, "completed")
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["attempt_id"], 0)
            self.assertEqual(result["attempts"], 0)
            self.assertEqual(result["run_token"], comp.RUN_TOKEN)
            self.assertEqual(result["evidence_store"], str(composition.evidence_store))
            comp.verify_result(composition, result, comp.RUN_TOKEN)

            run_dir = _run_dir(composition_path)
            evidence_path = run_dir / "evidence.json"
            result_path = run_dir / "result.json"
            self.assertTrue(evidence_path.is_file())
            self.assertTrue(result_path.is_file())
            disk_evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_evidence["run_token"], comp.RUN_TOKEN)
            self.assertEqual(disk_evidence["case_sha256"], json.loads(
                (fixture / "fixture.json").read_text(encoding="utf-8")
            )["case_sha256"])
            self.assertEqual(disk_evidence["baseline"]["exit_code"], 1)
            self.assertEqual(disk_evidence["baseline"]["stdout"], "FAIL\n")
            self.assertEqual(disk_evidence["pass"]["exit_code"], 0)
            self.assertEqual(disk_evidence["pass"]["stdout"], "PASS\n")
            self.assertEqual(
                result["result_sha256"],
                hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
            )
            self.assertFalse((composition.evidence_store / "queue").exists())
            self.assertFalse((composition.evidence_store / "credentials").exists())
            self.assertFalse((composition.evidence_store / "authority").exists())

    def test_duplicate_execution_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            composition_path, fixture = self._setup(tmp)
            ex.execute(composition_path, fixture, run_token=comp.RUN_TOKEN)
            run_dir = _run_dir(composition_path)
            before = {
                path.relative_to(run_dir): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in run_dir.rglob("*") if path.is_file()
            }
            with self.assertRaises(ex.ExecutorError) as context:
                ex.execute(composition_path, fixture, run_token=comp.RUN_TOKEN)
            self.assertEqual(str(context.exception), "duplicate_execution")
            after = {
                path.relative_to(run_dir): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in run_dir.rglob("*") if path.is_file()
            }
            self.assertEqual(before, after)

    def test_interruption_and_recovery_preserve_binding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            composition_path, fixture = self._setup(tmp)
            composition = comp.load_composition(composition_path)
            _, _, status = ex.execute(
                composition_path, fixture, run_token=comp.RUN_TOKEN,
                simulate_interruption=True,
            )
            self.assertEqual(status, "interrupted")
            run_dir = _run_dir(composition_path)
            interrupted_path = run_dir / "interrupted.json"
            self.assertTrue(interrupted_path.is_file())
            self.assertFalse((run_dir / "result.json").exists())
            interrupted = json.loads(interrupted_path.read_text(encoding="utf-8"))
            self.assertEqual(interrupted["attempt_id"], 1)
            self.assertEqual(interrupted["attempts"], 1)
            self.assertEqual(interrupted["run_token"], comp.RUN_TOKEN)
            with self.assertRaises(comp.CompositionError):
                comp.verify_result(composition, interrupted, comp.RUN_TOKEN)

            _, recovered, status = ex.recover(
                composition_path, fixture, run_token=comp.RUN_TOKEN
            )
            self.assertEqual(status, "interrupted_recovery_required")
            self.assertEqual(recovered["attempt_id"], 1)
            self.assertEqual(recovered["attempts"], 1)
            self.assertFalse(recovered["recovery"]["recovered"])
            self.assertEqual(
                recovered["recovery"]["original_task_id"], composition.task_id
            )
            self.assertEqual(recovered["run_token"], comp.RUN_TOKEN)
            with self.assertRaises(comp.CompositionError):
                comp.verify_result(composition, recovered, comp.RUN_TOKEN)
            self.assertTrue(interrupted_path.is_file())
            self.assertFalse((run_dir / "result.json").exists())
            self.assertFalse((run_dir / "evidence.json").exists())
            with self.assertRaises(ex.ExecutorError):
                ex.execute(composition_path, fixture, run_token=comp.RUN_TOKEN)

    def test_rejects_tampered_binding_or_authority(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            composition_path, fixture = self._setup(tmp)
            bad_binding = tmp / "bad-binding"
            shutil.copytree(fixture, bad_binding)
            receipt = json.loads((bad_binding / "fixture.json").read_text(encoding="utf-8"))
            receipt["result_binding"]["project_id"] = "wrong-project"
            _write_json(bad_binding / "fixture.json", receipt)
            with self.assertRaises(ex.ExecutorError) as context:
                ex.execute(composition_path, bad_binding, run_token=comp.RUN_TOKEN)
            self.assertEqual(str(context.exception), "fixture_result_binding_mismatch")

            bad_authority = tmp / "bad-authority"
            shutil.copytree(fixture, bad_authority)
            receipt = json.loads((bad_authority / "fixture.json").read_text(encoding="utf-8"))
            receipt["authority_created"] = True
            _write_json(bad_authority / "fixture.json", receipt)
            with self.assertRaises(ex.ExecutorError) as context:
                ex.execute(composition_path, bad_authority, run_token=comp.RUN_TOKEN)
            self.assertEqual(str(context.exception), "authority_created_must_be_false")

            with self.assertRaises(ex.ExecutorError) as context:
                ex.execute(composition_path, fixture, run_token="0" * 32)
            self.assertEqual(str(context.exception), "fixture_run_token_mismatch")

    def test_rejects_case_limit_and_sha_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            composition_path, fixture = self._setup(tmp)
            tampered = tmp / "tampered-case"
            shutil.copytree(fixture, tampered)
            case = json.loads((tampered / "case.json").read_text(encoding="utf-8"))
            case["limits"]["max_work_seconds"] = 901
            _write_json(tampered / "case.json", case)
            case_sha = hashlib.sha256((tampered / "case.json").read_bytes()).hexdigest()
            receipt = json.loads((tampered / "fixture.json").read_text(encoding="utf-8"))
            receipt["case_sha256"] = case_sha
            _write_json(tampered / "fixture.json", receipt)
            (tampered / "case.sha256").chmod(0o644)
            (tampered / "case.sha256").write_text(case_sha + "  case.json\n", encoding="utf-8")
            with self.assertRaises(ex.ExecutorError) as context:
                ex.execute(composition_path, tampered, run_token=comp.RUN_TOKEN)
            self.assertEqual(
                str(context.exception), "case_limits_must_match_zero_external_bound"
            )

    def test_real_execution_failure_keeps_attempt_unsettled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            composition_path, fixture = self._setup(tmp)
            with self.assertRaises(FileNotFoundError):
                ex.execute(composition_path, fixture, run_token=comp.RUN_TOKEN,
                           python="/missing-worker01-python")
            run_dir = _run_dir(composition_path)
            self.assertTrue((run_dir / "interrupted.json").is_file())
            self.assertFalse((run_dir / "result.json").exists())
            with self.assertRaises(ex.ExecutorError) as context:
                ex.execute(composition_path, fixture, run_token=comp.RUN_TOKEN)
            self.assertEqual(str(context.exception), "interrupted_execution_requires_recovery")

    def test_rejects_case_without_failing_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            composition_path, fixture = self._setup(tmp)
            case_path = fixture / "case.json"
            case = json.loads(case_path.read_text(encoding="utf-8"))
            case["check"]["expected_baseline_exit"] = 0
            _write_json(case_path, case)
            with self.assertRaises(ex.ExecutorError) as context:
                ex.execute(composition_path, fixture, run_token=comp.RUN_TOKEN)
            self.assertEqual(str(context.exception), "case_baseline_exit_must_be_one")

    def test_podman_command_is_network_none_and_model_free(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            _, fixture = self._setup(tmp)
            case = json.loads((fixture / "case.json").read_text(encoding="utf-8"))
            composition = comp.load_composition(str(COMPOSITION))
            command = ex.podman_command(
                composition, case, image="test-image", workdir=Path("/tmp/work"),
                evidence_dir=Path("/tmp/evidence"),
            )
            self.assertEqual(command[:4], ["podman", "run", "--rm", "--network=none"])
            self.assertIn("--memory", command)
            self.assertIn("--cpus", command)
            self.assertIn("--pids-limit", command)
            self.assertIn("/tmp/work:/work:rw", command)
            self.assertIn("/tmp/evidence:/evidence:rw", command)
            self.assertIn("test-image", command)
            self.assertIn("/work/check_arithmetic.py", command)
            flat = " ".join(command).lower()
            self.assertNotIn("model", flat)
            self.assertNotIn("auth", flat)
            self.assertNotIn("github", flat)


if __name__ == "__main__":
    unittest.main()