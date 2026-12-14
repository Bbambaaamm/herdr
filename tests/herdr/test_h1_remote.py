"""Linux process tests. No production queue, issuer, SDK or network endpoint."""
import copy
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import runpy
import socket
import subprocess
import time

import pytest

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Linux task owner")
if os.name == "posix":
    from herdr import h1_remote as h
    from herdr.security import SecurityError
    from herdr.evidence import EvidenceError

BIN = Path(__file__).resolve().parents[2] / "agent-stack/bin"


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(BIN))
    worker = runpy.run_path(str(BIN / "agent-task-worker"))
    for name in ("pending", "running", "blocked", "done", "results", "worker"):
        (tmp_path / name).mkdir()
    worker["prepare_attempt"].__globals__["RESULTS"] = tmp_path / "results"
    monkeypatch.setattr(h, "disk_headroom_blocker", lambda *_: None)
    task = dict(id=h.TASK, repo="Bbambaaamm/herdr", max_attempts=1, parent_tools=[], parent_permissions=[], agent="herdr-hermes")
    pending = tmp_path / "pending" / (h.TASK + ".json")
    worker["write_json"](pending, task)
    now = int(time.time())
    approval = dict(task_sha256=h.digest(task), worker_id=h.HOST, base_publication=h.BASE_PUBLICATION, artifact="a"*64,
                    purpose=h.PURPOSE, not_before=now-1, expires_at=now+300, boot_id="test-boot")
    with h.legacy_admission_guard(tmp_path):
        row = h.allocate(tmp_path, approval, worker)
    running = tmp_path / "blocked" / pending.name
    assert not pending.exists() and json.loads(running.read_bytes())["ownership_epoch"] == row["epoch"]
    assert row["epoch"]["fencing_token"] == 1 and (tmp_path / h.MARKER).read_bytes() == h.canonical(row)
    with pytest.raises(SecurityError):
        h.allocate(tmp_path, approval, worker)
    return tmp_path, running, approval, worker["write_json"], row


def accept(root, row, op="deliver"):
    enrollment = dict(artifact="a"*64, assignment_sha256=h.digest(row), boot_id=row["boot_id"])
    return h.deliver(h.EvidenceStore(root / "worker"), dict(operation=op, assignment=row), enrollment)


@pytest.mark.parametrize("field,value", [("worker_id", "worker02"), ("artifact", "0"*64),
                                         ("expires_at", 1), ("fencing_token", 2)])
def test_wrong_target_artifact_expiry_or_fence(case, field, value):
    root, _, _, _, row = case
    bad = copy.deepcopy(row)
    if field == "fencing_token":
        bad["identity"][field] = value
        bad["epoch"][field] = value
    else:
        bad[field] = value
    with pytest.raises(SecurityError):
        accept(root, bad)
    assert not list((root / "worker").glob("operational-report-*"))


def test_capacity_and_unapproved_input(case, monkeypatch):
    root, _, _, _, row = case
    with pytest.raises(SecurityError):
        h.deliver(h.EvidenceStore(root / "worker"), dict(operation="deliver", assignment=row),
                  dict(artifact="a"*64, assignment_sha256="0"*64, boot_id=row["boot_id"]))
    monkeypatch.setattr(h, "disk_headroom_blocker", lambda *_: "low")
    with pytest.raises(SecurityError):
        accept(root, row)
    assert accept(root, row, "status")["state"] == "unconfirmed"


def test_repeated_delivery_and_corrupt_receipt(case):
    root, _, _, _, row = case
    first = accept(root, row)
    path, = (root / "worker").glob("operational-report-*")
    inode = path.stat().st_ino
    assert first == accept(root, row) and path.stat().st_ino == inode
    path.write_bytes(b"{}")
    with pytest.raises(EvidenceError):
        accept(root, row)


def test_concurrent_processes(case):
    root, _, _, _, row = case
    ctx = multiprocessing.get_context("fork")
    with ctx.Pool(3) as pool:
        replies = pool.starmap(accept, [(root, row)] * 3)
    assert replies == [accept(root, row, "status")] * 3
    assert len(list((root / "worker").glob("operational-report-*"))) == 1


@pytest.mark.parametrize("after", [False, True])
def test_lost_ack_restart_never_reissues(case, after):
    root, running, approval, write, row = case
    def drop(operation, original, config):
        assert operation == "deliver" and original == row
        if after:
            accept(root, original)
        os._exit(47)

    ctx = multiprocessing.get_context("fork")
    proc = ctx.Process(target=h.reconcile, args=(root, running, approval, write, "deliver", drop))
    proc.start()
    proc.join(10)
    assert proc.exitcode == 47 and json.loads(running.read_bytes())["h1"]["state"] == "unconfirmed"

    def query(operation, original, config):
        assert operation == "status"
        return accept(root, original, operation)

    reply = h.reconcile(root, running, approval, write, "deliver", query)
    assert reply["state"] == ("received" if after else "unconfirmed")
    assert len(list((root / "worker").glob("operational-report-*"))) == int(after)
    assert json.loads(running.read_bytes())["ownership_epoch"] == row["epoch"]


def test_changed_epoch_during_exchange(case):
    root, running, approval, write, row = case
    def stale(operation, original, config):
        task = json.loads(running.read_bytes())
        task["fencing_token"] += 1
        write(running, task)
        return accept(root, original)

    with pytest.raises(SecurityError):
        h.reconcile(root, running, approval, write, "deliver", stale)
    assert json.loads(running.read_bytes())["fencing_token"] == 2


def peer(sock, directory, pin, root, enrollment):
    with h.channel(sock, True, pin, directory=directory) as stream:
        request = h.receive(stream)
        reply = h.deliver(h.EvidenceStore(root / "worker"), request, enrollment)
        h.exchange(stream, reply)


def test_mutual_tls_recipient_restart(case):
    root, running, approval, write, row = case
    certs = []
    for name in ("control", h.HOST):
        directory = root / name
        directory.mkdir()
        cert = directory / "h1-cert.pem"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "ed25519", "-nodes", "-days", "1",
                        "-subj", "/CN=" + name, "-addext", "subjectAltName=DNS:" + name,
                        "-keyout", str(directory / "h1-key.pem"), "-out", str(cert)], check=True)
        certs.append(cert.read_bytes())
    for name in ("control", h.HOST):
        (root / name / "h1-ca.pem").write_bytes(b"".join(certs))
    import ssl
    pins = [hashlib.sha256(ssl.PEM_cert_to_DER_cert(c.decode())).hexdigest() for c in certs]

    def transport(operation, original, config):
        left, right = socket.socketpair()
        ctx = multiprocessing.get_context("fork")
        enrollment = dict(artifact="a"*64, assignment_sha256=h.digest(row), boot_id=row["boot_id"])
        proc = ctx.Process(target=peer, args=(right, root / h.HOST, pins[0], root, enrollment))
        proc.start()
        right.close()
        with h.channel(left, False, pins[1], directory=root / "control") as stream:
            h.exchange(stream, dict(operation=operation, assignment=original))
            reply = h.receive(stream)
        proc.join(10)
        assert proc.exitcode == 0
        return reply

    for op in ("deliver", "status"):
        reply = h.reconcile(root, running, approval, write, op, transport)
        assert reply == {"state": "received", "assignment": row}
    assert len(list((root / "worker").glob("operational-report-*"))) == 1


def test_remote_projection_is_original_epoch(case, monkeypatch):
    root, running, approval, write, row = case
    pending = dict(id=h.TASK, repo="Bbambaaamm/herdr", max_attempts=1,
                   parent_tools=[], parent_permissions=[], agent="herdr-hermes")
    row["boot_id"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    enrollment = dict(assignment_sha256=h.digest(row), boot_id=row["boot_id"],
                      artifact=row["artifact"], pending_task=pending)
    receipt = accept(root, row)
    monkeypatch.setattr(h, "_read_configuration", {h.ENROLLMENT: enrollment, h.PROJECTION: receipt}.__getitem__)
    from types import SimpleNamespace
    monkeypatch.setattr(h.os, "uname", lambda: SimpleNamespace(nodename=h.HOST))
    task, claim = h.received_task(live=True)
    assert claim == h.digest(receipt)
    assert task["ownership_epoch"] == json.loads(running.read_bytes())["ownership_epoch"]
    pending["parent_tools"].append("terminal")
    with pytest.raises(SecurityError):
        h.received_task(live=True)


def test_lost_exit_and_issuer_denial_cannot_reopen(case):
    root, running, approval, write, row = case
    receipt = accept(root, row)
    class Custody:
        def _read(self, name):
            raise FileNotFoundError(name)
    assert h.observation(Custody(), receipt) == receipt
    approval.update(grant_sha256="b"*64, authority_sha256="c"*64)
    def unknown(op, assignment, policy):
        assert op == "status"
        return dict(receipt, state="unknown")
    h.reconcile(root, running, approval, write, "status", unknown)
    h.reconcile(root, running, approval, write, "deliver", unknown)
    assert json.loads(running.read_bytes())["h1"]["state"] == "unknown"
    assert not list(root.glob("operational-report-*"))


def test_exit_bound_to_original_authority_and_immutable_report(case):
    root, running, approval, write, row = case
    receipt = accept(root, row)
    authority = dict(nonce="test", build_sha256="d"*64, h1_approval=dict(identity=row["identity"], publication_sha256=row["artifact"],
                                      claim_sha256=h.digest(receipt), grant_sha256="b"*64))
    approval.update(grant_sha256="b"*64, authority_sha256=h.digest(authority))
    binding = dict(boot_id=row["boot_id"], authority_sha256=h.digest(authority))
    intent = dict(binding=binding, grant_sha256="b"*64)
    records = {h.INTENT: intent}
    class Custody:
        def authority(self):
            return authority
        def state(self):
            return {"binding": binding, "phase": records.get("phase")}
        def _read(self, name):
            if name not in records:
                raise FileNotFoundError(name)
            return records[name]
    def query(op, assignment, policy):
        assert op == "status"
        return h.observation(Custody(), receipt)
    assert h.reconcile(root, running, approval, write, "status", query)["state"] == "unknown"
    from herdr.policy_launch import process_start_ticks
    result = dict(intent, identity=row["identity"], pid=os.getpid(), start_ticks=process_start_ticks(os.getpid()),
                  outcome="H1_GATEWAY_INITIALIZED_AND_EXITED", exit=1)
    records["h1-9300bde6-exit.json"] = result
    with pytest.raises(SecurityError):
        h.reconcile(root, running, approval, write, "status", query)
    assert not list(root.glob("operational-report-*"))
    result["exit"] = 0
    response = h.reconcile(root, running, approval, write, "status", query)
    assert response == h.EvidenceStore(root).read("operational-report", h.SLOT)
    assert h.reconcile(root, running, approval, write, "deliver", query) == response
    assert json.loads(running.read_bytes())["attempt_state"] == "blocked"


    records["phase"] = "RETIRED"
    proposal = dict(nonce="test", build_sha256="d"*64)
    records["outer-policy-retirement-intent.json"] = proposal
    records["outer-policy-retirement-complete.json"] = dict(proposal_sha256=h.digest(proposal), profiles=5)
    final = h.reconcile(root, running, approval, write, "status", query)
    done = root / "done" / running.name
    assert not running.exists() and json.loads(done.read_bytes())["attempt_state"] == "settled"
    assert h.reconcile(root, done, approval, write, "status", None) == final


def test_central_worker_and_recovery_cannot_refence(case, monkeypatch):
    root, running, approval, write, row = case
    snapshot = running.read_bytes()
    worker = runpy.run_path(str(BIN / "agent-task-worker"))
    with pytest.raises(EvidenceError, match="already allocated"):
        worker["prepare_attempt"](json.loads(snapshot))
    recovery = runpy.run_path(str(BIN / "agent-stack-recovery"))
    def unexpected(*args):
        pytest.fail("ordinary recovery touched H1")
    env = recovery["reconcile_watchdog_blocked_tasks"].__globals__
    env.update(BLOCKED=running.parent, active_worker_tasks=lambda: set(),
               ensure_live_task_bridge=unexpected, matching_result=unexpected)
    recovery["reconcile_watchdog_blocked_tasks"]()
    recovery["reconcile_verification_pending"]()
    assert running.read_bytes() == snapshot
    assert (root / h.MARKER).read_bytes() == h.canonical(row)


def test_receipt_disappearance_is_not_a_state_transition(case):
    root, running, approval, write, row = case
    h.reconcile(root, running, approval, write, "deliver", lambda *_: accept(root, row))
    snapshot = running.read_bytes()
    with pytest.raises(SecurityError, match="disappeared"):
        h.reconcile(root, running, approval, write, "status",
                    lambda *_: dict(assignment=row, state="unconfirmed"))
    assert running.read_bytes() == snapshot


def test_dispatcher_explicit_status_uses_original_claim(case, monkeypatch):
    import sys
    root, running, approval, write, row = case
    dispatcher = runpy.run_path(str(BIN / "agent-task-dispatcher"))
    env = dispatcher["main"].__globals__
    env.update(ROOT=root, DISPATCH_LOCK=root / "dispatcher.lock")
    monkeypatch.setattr(sys, "argv", ["agent-task-dispatcher", "--h1-worker01", "status"])
    monkeypatch.setattr(h, "_read_configuration", lambda path: approval)
    from types import SimpleNamespace
    monkeypatch.setattr(h.os, "uname", lambda: SimpleNamespace(nodename="quantlab-staging-01"))
    actual = runpy.run_path
    def load_worker(path):
        result = actual(path)
        result["ROOT"] = root
        return result
    monkeypatch.setattr(h.runpy, "run_path", load_worker)
    def status(op, original, config):
        assert op == "status" and original == row
        return accept(root, row, op)
    monkeypatch.setattr(h, "remote", status)
    before = running.read_bytes()
    assert dispatcher["main"]() == 0
    assert running.read_bytes() == before
    assert not list((root / "worker").glob("operational-report-*"))
