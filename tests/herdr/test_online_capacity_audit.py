"""Read-only diagnostics cannot grant deployment or retention authority."""
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace

SCRIPT = Path(__file__).resolve().parents[2] / "scripts/audit-herdr-online-capacity.py"
spec = importlib.util.spec_from_file_location("online_capacity", SCRIPT)
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def test_missing_denied_and_partial_are_not_reclaimable(tmp_path, monkeypatch):
    dev = tmp_path.stat().st_dev
    end = audit.time.monotonic() + 10
    assert audit.allocation(str(tmp_path / "missing"), dev, end) == {"state": "ABSENT"}
    assert audit.allocation(str(tmp_path), dev, 0) == {"state": "TIME_LIMIT"}
    assert audit.allocation(str(tmp_path), dev + 1, end) == {"state": "OUTSIDE_SCOPE"}

    def partial(args, **options):
        assert args[:5] == ["/usr/bin/du", "-x", "-s", "-B1", "--"]
        assert not options.get("shell") and options["timeout"] <= 20
        return SimpleNamespace(returncode=1, stdout=b"4096\tpartial\n")

    monkeypatch.setattr(audit.subprocess, "run", partial)
    assert audit.allocation(str(tmp_path), dev, end) == {"state": "INCOMPLETE"}


def test_cannot_redirect_to_another_tree(tmp_path):
    target = tmp_path / "data"
    target.mkdir()
    (target / "payload").write_bytes(b"x" * 16384)
    (tmp_path / "link").symlink_to(target, target_is_directory=True)
    dev = target.stat().st_dev
    end = audit.time.monotonic() + 10
    count = audit.allocation(str(target), dev, end)
    assert count["state"] == "OBSERVED" and count["allocated_bytes"] > 0
    assert audit.allocation(str(tmp_path / "link"), dev, end) == {"state": "OUTSIDE_SCOPE"}
    assert (target / "payload").stat().st_size == 16384


def test_open_deleted_counted_only_once_per_inode(tmp_path):
    root = tmp_path / "123" / "fd"
    root.mkdir(parents=True)
    path = tmp_path / "gone"
    with path.open("wb") as handle:
        handle.write(b"x" * 32768)
        handle.flush()
        info = os.fstat(handle.fileno())
        for n in ("2", "3"):
            (root / n).symlink_to(f"/proc/self/fd/{handle.fileno()}")
        path.unlink()
        result = audit.open_unlinked(info.st_dev, audit.time.monotonic() + 5, tmp_path)
        assert result["visible_inodes"] == 1 and result["visible_bytes"] == info.st_blocks * 512


def test_excess_free_space_never_grants_admission(monkeypatch):
    monkeypatch.setattr(audit, "filesystem", lambda path: {"device": 1, "available_bytes": 40 * audit.GIB})
    monkeypatch.setattr(audit, "allocation", lambda *args: {"state": "ABSENT"})
    monkeypatch.setattr(audit, "open_unlinked", lambda *args: {})
    data = audit.report()
    assert not any(data["gaps_bytes"].values())
    assert data["writer_quota"] == "UNKNOWN" and data["actual_operation"] == "NOT_RUN"
    assert data["cleanup_authorized"] is data["admission_authorized"] is False
