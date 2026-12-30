"""Read-only source eligibility; all capacity observations are synthetic."""
import io
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from herdr import autonomy_gate as gate


def _files(monkeypatch, meminfo, pressure="full avg10=0.00 total=0\nsome avg10=0.00 total=0\n"):
    files = {"/proc/meminfo": meminfo, "/proc/pressure/memory": pressure}

    def fake_open(path, *args, **kwargs):
        try:
            return io.StringIO(files[path])
        except KeyError:
            raise OSError(path)

    monkeypatch.setattr("builtins.open", fake_open)


@pytest.mark.parametrize("available,expected", [
    (0, "autonomy_disk_headroom_insufficient"),
    (10737418239, "autonomy_disk_headroom_insufficient"),
    (10737418240, None),
    (10737418241, None),
])
def test_available_byte_boundary_is_ten_gib_not_the_physical_case_floor(monkeypatch, available, expected):
    monkeypatch.setattr(gate, "memory_headroom_blocker", lambda: None, raising=False)
    observe = Mock(return_value=SimpleNamespace(f_frsize=1, f_bavail=available))
    monkeypatch.setattr(gate.os, "statvfs", observe, raising=False)
    assert gate.MIN_ROOT_FREE_BYTES == 10737418240
    assert gate.disk_headroom_blocker("Bbambaaamm/herdr", "herdr") == expected
    observe.assert_called_once_with("/")


@pytest.mark.parametrize("repo,consumer", [
    ("Bbambaaamm/herdr", "other"), ("other/repository", "herdr"), (None, "herdr"),
])
def test_either_herdr_identity_keeps_the_gate_in_scope(monkeypatch, repo, consumer):
    monkeypatch.setattr(gate.os, "statvfs", lambda _: SimpleNamespace(f_frsize=4096, f_bavail=1), raising=False)
    assert gate.disk_headroom_blocker(repo, consumer) == "autonomy_disk_headroom_insufficient"


def test_other_consumers_do_not_observe_capacity(monkeypatch):
    observe = Mock(side_effect=AssertionError("unrelated consumer must be unchanged"))
    monkeypatch.setattr(gate.os, "statvfs", observe, raising=False)
    assert gate.disk_headroom_blocker("other/repository", "other") is None
    assert gate.disk_headroom_blocker(None, None) is None
    observe.assert_not_called()


@pytest.mark.parametrize("fragment,available", [
    (0, 100000000000), (-1, -100000000000), (4096, -1),
    (True, 10737418240), (1, True), (1.0, 10737418240),
    (1, 10737418240.0), (1, float("nan")), (float("inf"), 1),
    ("4096", 100000000000), (1, "10737418240"), (None, 1), (1, None),
])
def test_invalid_observations_never_become_sufficient_capacity(monkeypatch, fragment, available):
    monkeypatch.setattr(gate.os, "statvfs", lambda _: SimpleNamespace(f_frsize=fragment, f_bavail=available), raising=False)
    assert gate.disk_headroom_blocker("Bbambaaamm/herdr", "herdr") == "autonomy_disk_capacity_unavailable"


@pytest.mark.parametrize("error", [OSError, PermissionError, ValueError, TypeError, OverflowError, AttributeError])
def test_unavailable_uninspectable_and_malformed_observations_fail_closed(monkeypatch, error):
    def observe(_):
        raise error("synthetic observation failure")
    monkeypatch.setattr(gate.os, "statvfs", observe, raising=False)
    assert gate.disk_headroom_blocker("Bbambaaamm/herdr", "herdr") == "autonomy_disk_capacity_unavailable"


def test_missing_statvfs_and_missing_fields_fail_closed(monkeypatch):
    monkeypatch.delattr(gate.os, "statvfs", raising=False)
    assert gate.disk_headroom_blocker("Bbambaaamm/herdr", "herdr") == "autonomy_disk_capacity_unavailable"
    monkeypatch.setattr(gate.os, "statvfs", lambda _: SimpleNamespace(f_frsize=4096), raising=False)
    assert gate.disk_headroom_blocker("Bbambaaamm/herdr", "herdr") == "autonomy_disk_capacity_unavailable"


def test_non_reserved_available_blocks_are_used(monkeypatch):
    # Reserved/free blocks cannot substitute for bytes available to the worker.
    monkeypatch.setattr(gate.os, "statvfs", lambda _: SimpleNamespace(
        f_frsize=4096, f_bavail=1, f_bfree=10**12, f_bsize=10**12), raising=False)
    assert gate.disk_headroom_blocker("Bbambaaamm/herdr", "herdr") == "autonomy_disk_headroom_insufficient"


def test_memory_headroom_allows_exact_two_gib(monkeypatch):
    _files(monkeypatch, "MemTotal: 7931944 kB\nMemAvailable: 2097152 kB\n")
    assert gate.memory_headroom_blocker() is None


def test_memory_headroom_blocks_below_two_gib(monkeypatch):
    _files(monkeypatch, "MemTotal: 7931944 kB\nMemAvailable: 2097151 kB\n")
    assert gate.memory_headroom_blocker() == "autonomy_memory_headroom_insufficient"


def test_full_memory_pressure_blocks_even_with_free_memory(monkeypatch):
    _files(monkeypatch, "MemAvailable: 4000000 kB\n", "full avg10=0.05 total=0\n")
    assert gate.memory_headroom_blocker() == "autonomy_memory_pressure_full"


@pytest.mark.parametrize("meminfo", [
    "", "MemAvailable: nope kB\n", "MemTotal: 7931944 kB\n",
    "MemAvailable: 4000000\n", "MemAvailable: 4000000 B\n",
    "MemAvailable: 16 kB\nMemAvailable: 4000000 kB\n",
])
def test_unavailable_or_malformed_memory_fails_closed(monkeypatch, meminfo):
    _files(monkeypatch, meminfo)
    assert gate.memory_headroom_blocker() == "autonomy_memory_capacity_unavailable"


def test_duplicate_pressure_cannot_clear_a_blocker(monkeypatch):
    _files(monkeypatch, "MemAvailable: 4000000 kB\n", "full avg10=1.00 avg10=0.00\n")
    assert gate.memory_headroom_blocker() == "autonomy_memory_pressure_unavailable"


def test_missing_pressure_file_fails_closed(monkeypatch):
    files = {"/proc/meminfo": "MemAvailable: 4000000 kB\n"}
    def fake_open(path, *args, **kwargs):
        try:
            return io.StringIO(files[path])
        except KeyError:
            raise OSError(path)
    monkeypatch.setattr("builtins.open", fake_open)
    assert gate.memory_headroom_blocker() == "autonomy_memory_capacity_unavailable"


def test_composite_gate_checks_disk_then_memory_and_scopes_identity(monkeypatch):
    monkeypatch.setattr(gate.os, "statvfs", lambda _: SimpleNamespace(f_frsize=4096, f_bavail=10**10), raising=False)
    _files(monkeypatch, "MemTotal: 7931944 kB\nMemAvailable: 1024 kB\n")
    assert gate.disk_headroom_blocker("Bbambaaamm/herdr", "herdr") == "autonomy_memory_headroom_insufficient"
    monkeypatch.setattr(gate, "memory_headroom_blocker", Mock(side_effect=AssertionError("identity must return first")), raising=False)
    assert gate.disk_headroom_blocker("other/repository", "other") is None
