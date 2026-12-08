"""Host-owned capacity attestor: independent measurement and fail-closed negatives."""
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import threading
import time

import pytest

from herdr import capacity_attestor as attestor
from herdr import operation_readiness as readiness
from herdr.evidence import canonical, digest
from herdr.operational_incidents import Scope


NOW = 1794820000
SERVER = "quantlab-staging-01"
SCOPE = Scope("herdr", "Bbambaaamm/herdr")
FLOOR = attestor.DEFAULT_FLOOR
GUARD = attestor.DEFAULT_START_GUARD
DEVICE = 2049
INODE = 2


def report(available, at=NOW - 1, **overrides):
    return canonical({
        **readiness.capacity(available, floor=FLOOR, start_guard=GUARD),
        "checked_at_epoch": at + 0.25, "model_calls": 0, "cleanup_performed": False,
        **overrides,
    })


def receipt(raw, at=NOW - 1, **overrides):
    return canonical({
        "schema_version": attestor.RECEIPT_SCHEMA, "method": "host-fstatvfs-exact",
        "filesystem": attestor.MEASURE_PATH, "server": SERVER,
        "consumer": SCOPE.consumer, "project": SCOPE.project,
        "event_at": at, "source_sha256": hashlib.sha256(raw).hexdigest(),
        "available_bytes": json.loads(raw)["available_bytes"],
        "required_bytes": json.loads(raw)["required_bytes"],
        **overrides,
    })


def measurement(available, *, path=attestor.MEASURE_PATH, device=DEVICE, inode=INODE, mount=None):
    return attestor.FilesystemMeasurement(
        path=path, device=device, inode=inode, mount=mount if mount is not None else path,
        fragment_size=4096, block_size=4096, available_bytes=available)


@pytest.fixture
def feed(monkeypatch, tmp_path):
    state = {"report": None, "receipt": None, "reads": 0}
    # The reserved receipt path lives in a root-owned directory; point it at a
    # writable fixture path so the host lock can be created by the test process.
    monkeypatch.setattr(attestor, "RECEIPT_PATH", str(tmp_path / "receipt.json"))

    def read_capacity_report():
        state["reads"] += 1
        return state["report"]

    def read_protected(path, *, owner=0, limit=1048576):
        assert (path, owner, limit) == (attestor.RECEIPT_PATH, 0, attestor.MAX_RECEIPT_BYTES)
        if state["receipt"] is None:
            raise FileNotFoundError
        return state["receipt"]

    monkeypatch.setattr(attestor.readiness, "read_capacity_report", read_capacity_report)
    monkeypatch.setattr(attestor.readiness, "read_protected", read_protected)
    return state


@pytest.fixture
def measured(monkeypatch):
    state = {"available": 1, "device": DEVICE, "inode": INODE,
             "mount": attestor.MEASURE_PATH, "path": attestor.MEASURE_PATH}

    def measure(path=attestor.MEASURE_PATH):
        return measurement(state["available"], path=state["path"], device=state["device"],
                           inode=state["inode"], mount=state["mount"])

    monkeypatch.setattr(attestor, "measure_filesystem", measure)
    monkeypatch.setattr(attestor, "host_identity",
                        lambda: attestor.HostIdentity(SERVER, 0))
    return state


@pytest.fixture
def policy():
    return attestor.AttestorPolicy(SERVER, SCOPE, expected_device=DEVICE, expected_inode=INODE)


def install(state, available, *, at=NOW - 1, with_receipt=True):
    raw = report(available, at=at)
    state["report"] = raw
    state["receipt"] = receipt(raw, at=at) if with_receipt else None
    return raw


def test_attestation_binds_independent_measurement_and_receipt(feed, measured, policy):
    raw = install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    result = attestor.verify(policy, now=NOW)
    assert result.schema_version == attestor.SCHEMA
    assert result.trust == "HOST_OWNED"
    assert result.available_bytes == 10 ** 11
    assert result.required_bytes == FLOOR + GUARD
    assert result.ready is True
    assert (result.device, result.inode, result.mount) == (DEVICE, INODE, "/")
    assert result.publisher_uid == attestor.PUBLISHER_UID
    assert result.report_sha256 == hashlib.sha256(raw).hexdigest()
    assert result.receipt_sha256 == digest(json.loads(feed["receipt"]))
    assert result.report_bytes == raw and result.receipt_bytes == feed["receipt"]
    assert result.evidence_sha256 == (result.report_sha256, result.receipt_sha256)
    assert attestor.attestation_digest(result) == digest(result.to_dict())
    assert feed["reads"] >= 2


def test_without_receipt_trust_stays_publisher_observed(feed, measured, policy):
    install(feed, 10 ** 11, with_receipt=False)
    measured["available"] = 10 ** 11
    result = attestor.verify(policy, now=NOW)
    assert result.trust == "PUBLISHER_OBSERVED"
    assert result.receipt_bytes is None and result.receipt_sha256 is None
    assert result.evidence_sha256 == (result.report_sha256,)


def test_report_readiness_flag_is_not_trusted(feed, measured, policy):
    """The report's own ready flag is ignored; readiness is recomputed."""
    below = readiness.capacity(FLOOR - 1, floor=FLOOR, start_guard=GUARD)
    raw = canonical({key: value for key, value in below.items() if key != "ready"}
                    | {"ready": True, "checked_at_epoch": NOW - 0.75,
                       "model_calls": 0, "cleanup_performed": False})
    feed["report"] = raw
    feed["receipt"] = receipt(raw)
    measured["available"] = FLOOR - 1
    result = attestor.verify(policy, now=NOW)
    assert result.ready is False
    assert result.available_bytes == FLOOR - 1


def test_forged_measurement_blocked(feed, measured, policy):
    install(feed, 10 ** 12)
    measured["available"] = 10 ** 9
    with pytest.raises(attestor.AttestationError, match="disagrees with independent host"):
        attestor.verify(policy, now=NOW)


def test_filesystem_device_mismatch_blocked(feed, measured, policy):
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    measured["device"] = 4096
    with pytest.raises(attestor.AttestationError, match="device mismatch"):
        attestor.verify(policy, now=NOW)


def test_filesystem_inode_mismatch_blocked(feed, measured, policy):
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    measured["inode"] = 99
    with pytest.raises(attestor.AttestationError, match="inode mismatch"):
        attestor.verify(policy, now=NOW)


def test_filesystem_mount_mismatch_blocked(feed, measured, policy):
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    with pytest.raises(attestor.AttestationError, match="mount mismatch"):
        attestor.verify(replace(policy, expected_mount="/mnt/other"), now=NOW)


def test_partial_inode_pin_enforced_without_device(feed, measured, policy):
    """Partial filesystem pins must not be silently skipped."""
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    partial = replace(policy, expected_device=None, expected_inode=3)
    with pytest.raises(attestor.AttestationError, match="inode mismatch"):
        attestor.verify(partial, now=NOW)


def test_partial_mount_pin_enforced_without_device(feed, measured, policy):
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    partial = replace(policy, expected_device=None, expected_mount="/mnt/other")
    with pytest.raises(attestor.AttestationError, match="mount mismatch"):
        attestor.verify(partial, now=NOW)


def test_namespace_mount_mismatch_blocked(feed, measured, policy):
    """A namespace-local mount point must not satisfy the host-root pin."""
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    measured["mount"] = "/var/lib/herdr-capacity-watch"
    with pytest.raises(attestor.AttestationError, match="unpinned"):
        attestor.verify(attestor.AttestorPolicy(SERVER, SCOPE), now=NOW)


def test_unpinned_non_root_measurement_denied(feed, measured, tmp_path):
    policy = attestor.AttestorPolicy(SERVER, SCOPE, measure_path=str(tmp_path))
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    measured["path"] = str(tmp_path)
    measured["mount"] = str(tmp_path)
    with pytest.raises(attestor.AttestationError, match="unpinned"):
        attestor.verify(policy, now=NOW)


def test_host_identity_mismatch_blocked(feed, measured, policy, monkeypatch):
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    monkeypatch.setattr(attestor, "host_identity",
                        lambda: attestor.HostIdentity("other-host", 0))
    with pytest.raises(attestor.AttestationError, match="host identity mismatch"):
        attestor.verify(policy, now=NOW)


def test_non_host_execution_blocked(feed, measured, policy, monkeypatch):
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    monkeypatch.setattr(attestor, "host_identity",
                        lambda: attestor.HostIdentity(SERVER, 1001))
    with pytest.raises(attestor.AttestationError, match="host-owned execution"):
        attestor.verify(policy, now=NOW)


def test_replay_stale_report_blocked(feed, measured, policy):
    install(feed, 10 ** 11, at=NOW - attestor.MAX_AGE_SECONDS - 100, with_receipt=False)
    measured["available"] = 10 ** 11
    with pytest.raises(attestor.AttestationError, match="report stale"):
        attestor.verify(policy, now=NOW)


def test_expired_receipt_blocked(feed, measured, policy):
    install(feed, 10 ** 11, at=NOW - attestor.MAX_AGE_SECONDS - 100)
    measured["available"] = 10 ** 11
    with pytest.raises(attestor.AttestationError, match="receipt expired"):
        attestor.verify(policy, now=NOW)


def test_freshness_capped_at_canonical_attestation_age(feed, measured, policy):
    """Host-owned evidence is never usable beyond the canonical 30s window."""
    install(feed, 10 ** 11, at=NOW - attestor.MAX_ATTESTATION_AGE)
    measured["available"] = 10 ** 11
    assert attestor.verify(policy, now=NOW).trust == "HOST_OWNED"
    install(feed, 10 ** 11, at=NOW - attestor.MAX_ATTESTATION_AGE - 1)
    with pytest.raises(attestor.AttestationError, match="receipt expired"):
        attestor.verify(policy, now=NOW)


def test_report_stale_beyond_canonical_attestation_age(feed, measured, policy):
    install(feed, 10 ** 11, at=NOW - attestor.MAX_ATTESTATION_AGE - 1, with_receipt=False)
    measured["available"] = 10 ** 11
    with pytest.raises(attestor.AttestationError, match="report stale"):
        attestor.verify(policy, now=NOW)


def test_malformed_observation_time_fails_closed(feed, measured, policy):
    raw = install(feed, 10 ** 11)
    row = json.loads(raw)
    row["checked_at_epoch"] = "not-a-number"
    raw = canonical(row)
    feed["report"] = raw
    feed["receipt"] = receipt(raw)
    measured["available"] = 10 ** 11
    with pytest.raises(attestor.AttestationError, match="observation time"):
        attestor.verify(policy, now=NOW)


def test_attest_publishes_receipt_that_verify_accepts(feed, measured, policy, monkeypatch):
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    written = {}

    def write_owned_json(path, value, *, owner=0, group=1001, mode=0o444,
                         protected_ancestry=False):
        written.update(path=path, value=value, owner=owner, group=group,
                       protected_ancestry=protected_ancestry)

    monkeypatch.setattr(attestor.readiness, "write_owned_json", write_owned_json)
    value = attestor.attest(SERVER, SCOPE, policy=policy, now=NOW)
    assert written["path"] == attestor.RECEIPT_PATH
    assert written["owner"] == 0 and written["group"] == 0
    assert written["protected_ancestry"] is True
    assert value == written["value"]
    feed["receipt"] = canonical(value)
    result = attestor.verify(policy, now=NOW)
    assert result.trust == "HOST_OWNED"
    assert result.receipt_sha256 == digest(value)


def test_attest_requires_host_owned_execution(feed, measured, policy, monkeypatch):
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    monkeypatch.setattr(attestor, "host_identity",
                        lambda: attestor.HostIdentity(SERVER, 1001))
    with pytest.raises(attestor.AttestationError, match="host identity mismatch"):
        attestor.attest(SERVER, SCOPE, policy=policy, now=NOW)


def test_module_cli_help_exits_zero(capsys):
    with pytest.raises(SystemExit) as exc:
        attestor.main(["--help"])
    assert exc.value.code == 0
    assert "usage" in capsys.readouterr().out


def test_receipt_digest_mismatch_blocked(feed, measured, policy):
    raw = install(feed, 10 ** 11)
    feed["receipt"] = receipt(raw, source_sha256="0" * 64)
    measured["available"] = 10 ** 11
    with pytest.raises(attestor.AttestationError, match="digest or exact counter"):
        attestor.verify(policy, now=NOW)


def test_receipt_server_mismatch_blocked(feed, measured, policy):
    raw = install(feed, 10 ** 11)
    feed["receipt"] = receipt(raw, server="other-host")
    measured["available"] = 10 ** 11
    with pytest.raises(attestor.AttestationError, match="digest or exact counter"):
        attestor.verify(policy, now=NOW)


def test_receipt_schema_version_blocked(feed, measured, policy):
    raw = install(feed, 10 ** 11)
    feed["receipt"] = receipt(raw, schema_version="herdr-capacity-receipt-1")
    measured["available"] = 10 ** 11
    with pytest.raises(attestor.AttestationError, match="digest or exact counter"):
        attestor.verify(policy, now=NOW)


def test_receipt_counter_drift_has_no_tolerance(feed, measured, policy):
    """No drift/slack tolerance: a one-byte receipt counter change is blocked."""
    raw = install(feed, 10 ** 11)
    data = json.loads(feed["receipt"])
    data["available_bytes"] += 1
    feed["receipt"] = canonical(data)
    measured["available"] = 10 ** 11
    with pytest.raises(attestor.AttestationError, match="digest or exact counter"):
        attestor.verify(policy, now=NOW)


def test_report_floor_mismatch_blocked(feed, measured, policy):
    """A report whose counters imply another floor must not pass host policy."""
    row = json.loads(report(10 ** 11))
    row["required_bytes"] = FLOOR
    row["missing_bytes"] = 0
    row["margin_bytes"] = 10 ** 11 - FLOOR
    raw = canonical(row)
    feed["report"] = raw
    feed["receipt"] = receipt(raw)
    measured["available"] = 10 ** 11
    with pytest.raises(attestor.AttestationError, match="required bytes disagree"):
        attestor.verify(policy, now=NOW)


def test_policy_cannot_lower_canonical_floor_or_guard():
    """A host-selected policy may not weaken the installed watcher threshold."""
    with pytest.raises(attestor.AttestationError, match="below the installed watcher floor"):
        attestor.AttestorPolicy(SERVER, SCOPE, floor=FLOOR - 1, start_guard=GUARD)
    with pytest.raises(attestor.AttestationError, match="below the installed watcher floor"):
        attestor.AttestorPolicy(SERVER, SCOPE, floor=FLOOR, start_guard=0)
    # The canonical values remain accepted.
    assert attestor.AttestorPolicy(SERVER, SCOPE, floor=FLOOR, start_guard=GUARD).floor == FLOOR


def test_attest_refuses_to_overwrite_newer_receipt_with_older(feed, measured, policy, monkeypatch):
    """An older report must not replace a fresher protected receipt."""
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    written = {}

    def write_owned_json(path, value, *, owner=0, group=1001, mode=0o444,
                         protected_ancestry=False):
        written.update(path=path, value=value)

    monkeypatch.setattr(attestor.readiness, "write_owned_json", write_owned_json)
    newer = attestor.attest(SERVER, SCOPE, policy=policy, now=NOW)
    assert newer["event_at"] == NOW - 1
    # A stale report (older event_at) must not overwrite the newer receipt.
    stale = install(feed, 10 ** 11, at=NOW - 5)
    feed["receipt"] = canonical(newer)
    assert json.loads(stale)["checked_at_epoch"] < newer["event_at"]
    with pytest.raises(attestor.AttestationError, match="older than the protected receipt"):
        attestor.attest(SERVER, SCOPE, policy=policy, now=NOW)
    assert written["value"]["event_at"] == NOW - 1


def test_concurrent_attest_cannot_leave_an_older_receipt(measured, policy, monkeypatch, tmp_path):
    """Two racing host issuers must never leave the older receipt installed.

    The check of the installed receipt and the write that replaces it are one
    host-lock-guarded critical section; without it both issuers can read the
    same older state, both pass the freshness comparison and the slower write
    can leave a receipt older than the one already installed.
    """
    receipt_path = tmp_path / "receipt.json"
    monkeypatch.setattr(attestor, "RECEIPT_PATH", str(receipt_path))

    def read_protected(path, *, owner=0, limit=1048576):
        assert (path, owner, limit) == (str(receipt_path), 0, attestor.MAX_RECEIPT_BYTES)
        try:
            return receipt_path.read_bytes()
        except FileNotFoundError:
            raise FileNotFoundError(path)

    def write_owned_json(path, value, *, owner=0, group=1001, mode=0o444,
                         protected_ancestry=False):
        assert path == str(receipt_path) and owner == 0 and group == 0
        assert protected_ancestry is True
        # A slow host write widens the check-then-write window this test targets.
        time.sleep(0.005)
        raw = (json.dumps(value, sort_keys=True) + "\n").encode()
        temporary = receipt_path.with_name(receipt_path.name + ".tmp")
        temporary.write_bytes(raw)
        os.replace(temporary, receipt_path)

    monkeypatch.setattr(attestor.readiness, "read_protected", read_protected)
    monkeypatch.setattr(attestor.readiness, "write_owned_json", write_owned_json)

    newer = report(10 ** 11, at=NOW - 1)
    older = report(10 ** 11, at=NOW - 5)
    measured["available"] = 10 ** 11
    side = threading.local()

    def read_capacity_report():
        return newer if getattr(side, "value", None) == "newer" else older

    monkeypatch.setattr(attestor.readiness, "read_capacity_report", read_capacity_report)

    def run(name):
        side.value = name
        barrier.wait()
        try:
            attestor.attest(SERVER, SCOPE, policy=policy, now=NOW)
        except attestor.AttestationError:
            pass

    for _ in range(12):
        receipt_path.unlink(missing_ok=True)
        barrier = threading.Barrier(2)
        threads = [threading.Thread(target=run, args=(name,))
                   for name in ("older", "newer")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert json.loads(receipt_path.read_bytes())["event_at"] == NOW - 1


def test_receipt_lock_fails_closed_for_non_host_owned_lock(feed, measured, policy):
    """A lock file the host does not own must block publication."""
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    lock_path = Path(attestor.RECEIPT_PATH + ".lock")
    lock_path.write_text("")
    os.chmod(lock_path, 0o666)
    with pytest.raises(attestor.AttestationError, match="receipt lock is not host-owned"):
        attestor.attest(SERVER, SCOPE, policy=policy, now=NOW)


def test_report_changed_during_attestation_blocked(feed, measured, policy):
    install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    original = feed["report"]
    feed["report"] = report(10 ** 11 + 1)
    with pytest.raises(attestor.AttestationError, match="changed during attestation"):
        attestor.verify(policy, now=NOW, report=original)


def test_report_replaced_after_read_blocked(feed, measured, policy):
    raw = install(feed, 10 ** 11)
    measured["available"] = 10 ** 11
    feed["report"] = report(10 ** 11 + 1)
    with pytest.raises(attestor.AttestationError, match="changed during attestation"):
        attestor.verify(policy, now=NOW, report=raw)


@pytest.mark.parametrize("raw", [b"{", b'{"ready":false,"ready":true}', b" " * 65537])
def test_malformed_report_blocked(feed, measured, policy, raw):
    feed["report"] = raw
    with pytest.raises(ValueError):
        attestor.verify(policy, now=NOW)


def test_symlink_measurement_blocked(tmp_path):
    target = tmp_path / "real"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(attestor.AttestationError, match="symlink"):
        attestor.measure_filesystem(str(link))


def test_missing_measurement_path_blocked(tmp_path):
    with pytest.raises(attestor.AttestationError, match="unavailable"):
        attestor.measure_filesystem(str(tmp_path / "missing"))


def test_measurement_path_traversal_denied():
    with pytest.raises(attestor.AttestationError, match="invalid capacity measurement path"):
        attestor.measure_filesystem("/../etc")


def test_inode_race_blocked(monkeypatch, tmp_path):
    first = tmp_path / "a"
    first.mkdir()
    second = tmp_path / "b"
    second.mkdir()
    snapshots = [(os.stat(first), os.statvfs(first)), (os.stat(second), os.statvfs(second))]
    monkeypatch.setattr(attestor, "_snapshot", lambda path: snapshots.pop(0))
    with pytest.raises(attestor.AttestationError, match="inode race"):
        attestor.measure_filesystem(str(first))


@pytest.mark.skipif(os.name != "posix", reason="host filesystem identity requires POSIX")
def test_real_root_measurement_is_independent():
    result = attestor.measure_filesystem("/")
    info = os.stat("/")
    counters = os.statvfs("/")
    assert result.device == info.st_dev
    assert result.inode == info.st_ino
    assert result.available_bytes == counters.f_bavail * counters.f_frsize
    assert result.fragment_size == counters.f_frsize
    assert result.mount == "/"
