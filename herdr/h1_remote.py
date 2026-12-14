"""One-shot H1 control channel. The SDK never inherits the control connection."""
import hashlib
import json
import stat
import os
from pathlib import Path
import runpy
import socket
import ssl
import sys
import time
import tempfile
import re

from .autonomy_gate import disk_headroom_blocker
from .canonical_case_claim import claimed_root_identity
from .evidence import EvidenceMissing, EvidenceStore, canonical, digest
from .h1_issuer import require
from .h1_outer_case import INTENT, TASK, MARKER, PURPOSE, CUSTODY, RECORD_HASH, CLAIM_WORKER
from .host_configuration import _read_configuration
from .ownership_epoch import legacy_admission_guard
from .recovery_unknown import held
from .runtime_publication import validate_publication_record

CONFIG = Path("/etc/herdr/h1-dispatch.json")
ENROLLMENT = Path("/etc/herdr/h1-worker01-enrollment.json")
HOST = "herdr-worker-01"
ADDRESS = ("10.77.0.2", 19453)
OUTER = Path("/opt/herdr-h1-worker01-remote-9300bde6")
BASE_PUBLICATION = "9fe3dd734b477f38ebb2ffbefc2ba9cced4466e39cb248006b37d199c4de15ff"
SLOT = digest({"task": TASK, "purpose": PURPOSE})
LIMIT = 32768


def check_window(row):
    start, end = row["not_before"], row["expires_at"]
    require(type(start) is int and type(end) is int and start <= time.time() < end
            and end - start <= 1500, "inactive H1 window")


def assignment(task, approval):
    identity = claimed_root_identity(task).to_json()
    require(task["id"] == TASK and task["repo"] == "Bbambaaamm/herdr"
            and task["max_attempts"] == 1 and task["attempt_id"] == 0
            and type(task["fencing_token"]) is int and task["fencing_token"] == 1
            and task["ownership_epoch"] == dict(version=1, run_token=task["run_token"],
                                               fencing_token=task["fencing_token"]),
            "H1 epoch mismatch")
    return dict(identity=identity, worker_id=HOST, purpose=PURPOSE, artifact=approval["artifact"],
                runtime=RECORD_HASH, admission_sha256=approval["task_sha256"],
                not_before=approval["not_before"], expires_at=approval["expires_at"],
                boot_id=approval["boot_id"], epoch=task["ownership_epoch"],
                attempt={k: task[k] for k in ("attempt_id", "idempotency_key", "attempt_started_at")})


def allocate(root, approval, worker):
    """Dispatcher lock and legacy_admission_guard are held by the caller."""
    check_window(approval)
    pending = root / "pending" / (TASK + ".json")
    running = root / "blocked" / pending.name
    require(not any(os.path.lexists(root / state / pending.name)
                    for state in ("running", "blocked", "done", "failed", "results")),
            "prior H1 state")
    task = json.loads(pending.read_bytes())
    require(task["id"] == TASK and task["repo"] == "Bbambaaamm/herdr"
            and task.get("max_attempts") == 1 and task.get("attempts", 0) == 0
            and not held(task) and not any(k in task for k in (
                "parent_task_id", "run_token", "attempt_state", "execution_session",
                "ownership_epoch", "fencing_token", "h1", "dispatch_admission"))
            and digest(task) == approval["task_sha256"]
            and approval["purpose"] == PURPOSE and approval["worker_id"] == HOST
            and task.get("parent_tools") == [] and task.get("parent_permissions") == []
            and approval["base_publication"] == BASE_PUBLICATION
            and re.fullmatch("[0-9a-f]{64}", approval["artifact"]), "unapproved H1 task")
    require(not disk_headroom_blocker(task["repo"], "herdr"), "capacity denied")
    # Spend the original slot before generating entropy. A torn claim stays held.
    with (root / MARKER).open("xb") as marker:
        os.fchmod(marker.fileno(), 0o400)
        os.fsync(marker.fileno())
        EvidenceStore(root)._sync_directory()
        worker["prepare_attempt"](task)
        row = assignment(task, approval)
        marker.write(canonical(row))
        marker.flush()
        os.fsync(marker.fileno())
    task["h1"] = {"assignment": row, "state": "allocated"}
    task["attempt_state"] = "delivery_uncertain"
    require(digest(json.loads(pending.read_bytes())) == row["admission_sha256"], "pending changed")
    # Publish a complete epoch before moving the task into the existing hold lane.
    worker["write_json"](pending, task)
    EvidenceStore._exclusive_publish(pending, running)
    EvidenceStore(pending.parent)._sync_directory()
    EvidenceStore(running.parent)._sync_directory()
    return row


def exchange(stream, message):
    data = canonical(message)
    require(0 < len(data) <= LIMIT, "oversize H1 frame")
    stream.sendall(len(data).to_bytes(4, "big") + data)


def receive(stream):
    deadline = time.monotonic() + 8

    def exact(size):
        data = bytearray()
        while len(data) < size:
            remaining = deadline - time.monotonic()
            require(remaining > 0, "H1 read timeout")
            stream.settimeout(remaining)
            chunk = stream.recv(size - len(data))
            require(chunk, "truncated H1 frame")
            data.extend(chunk)
        return bytes(data)
    length = int.from_bytes(exact(4), "big")
    require(0 < length <= LIMIT, "invalid H1 frame")
    raw = exact(length)
    message = json.loads(raw)
    require(type(message) is dict and canonical(message) == raw, "noncanonical H1 frame")
    return message


def channel(sock, server, pin, *, directory=Path("/etc/herdr")):
    # Fixed host-managed mutual TLS inputs. No key material in task or payload.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(str(directory / "h1-ca.pem"))
    context.load_cert_chain(directory / "h1-cert.pem", directory / "h1-key.pem", password=b"")
    sock.settimeout(8)
    stream = context.wrap_socket(sock, server_side=server, server_hostname=None if server else HOST)
    if hashlib.sha256(stream.getpeercert(binary_form=True)).hexdigest() != pin:
        stream.close()
        raise ValueError("unexpected H1 peer")
    return stream


def deliver(store, request, enrollment):
    require(set(request) == {"operation", "assignment"} and request["operation"] in ("deliver", "status"),
            "unsupported H1 operation")
    row = request["assignment"]
    require(row["worker_id"] == HOST and row["artifact"] == enrollment["artifact"]
            and row["runtime"] == RECORD_HASH and row["purpose"] == PURPOSE
            and row["identity"]["task_id"] == TASK and row["identity"]["consumer"] == "github:Bbambaaamm/herdr"
            and row["boot_id"] == enrollment["boot_id"]
            and digest(row) == enrollment["assignment_sha256"]
            and type(row["identity"]["fencing_token"]) is int and row["identity"]["fencing_token"] == 1
            and row["epoch"] == dict(version=1, run_token=row["identity"]["run_token"], fencing_token=1),
            "H1 enrollment mismatch")
    receipt = {"assignment": row, "state": "received"}
    try:
        prior = store.read("operational-report", SLOT)
    except EvidenceMissing:
        if request["operation"] == "status":
            return {"assignment": row, "state": "unconfirmed"}
        check_window(row)
        require(not disk_headroom_blocker("Bbambaaamm/herdr", "herdr"), "capacity denied")
        store.publish("operational-report", SLOT, receipt)
        prior = store.read("operational-report", SLOT)
    require(canonical(prior) == canonical(receipt), "conflicting H1 receipt")
    return prior


def dispatch(root, worker_path, operation):
    require(os.uname().nodename.split(".")[0] == "quantlab-staging-01", "control host required")
    approval = _read_configuration(CONFIG)
    require(hashlib.sha256(worker_path.read_bytes()).hexdigest() == CLAIM_WORKER, "worker build mismatch")
    with legacy_admission_guard(root):
        sys.path.insert(0, str(worker_path.parent))
        try:
            worker = runpy.run_path(str(worker_path))
        finally:
            sys.path.pop(0)
        require(worker["ROOT"] == root, "wrong task store")
        if operation == "allocate":
            return allocate(root, approval, worker)
        running = root / "blocked" / (TASK + ".json")
        if not running.exists() and operation == "status":
            running = root / "done" / running.name
        return reconcile(root, running, approval, worker["write_json"], operation, remote)


def remote(operation, row, approval):
    with socket.create_connection(ADDRESS, timeout=5) as sock:
        with channel(sock, False, approval["peer_sha256"]) as stream:
            exchange(stream, {"assignment": row, "operation": operation})
            return receive(stream)


def reconcile(root, running, approval, write, operation, transport):
    task = json.loads(running.read_bytes())
    row = assignment(task, approval)
    state = task["h1"]
    info = (root / MARKER).lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and info.st_nlink == 1
            and stat.S_IMODE(info.st_mode) == 0o400, "unsafe claim marker")
    require(not any(os.path.lexists(root / lane / running.name)
                    for lane in ("pending", "running", "done", "blocked", "failed") if root / lane != running.parent), "conflicting owner")
    require(canonical(row) == (root / MARKER).read_bytes()
            and canonical(row) == canonical(state["assignment"])
            and task["attempt_state"] == {"exit_verified": "blocked", "retired": "settled"}.get(
                state["state"], "delivery_uncertain") and not held(task),
            "stale H1 ownership")
    require(operation in ("deliver", "status"), "invalid H1 operation")
    if state["state"] == "retired":
        final = EvidenceStore(root).read("operational-report", digest({"retired": SLOT}))
        require(digest(final) == state["retirement_sha256"] and final["assignment"] == row,
                "H1 retirement changed")
        if running.parent == root / "blocked":
            finish(root, running)
        return final
    require(running.parent == root / "blocked", "unexpected H1 lane")
    if state["state"] == "exit_verified":
        previous = EvidenceStore(root).read("operational-report", SLOT)
        require(digest(previous) == state["evidence_sha256"] and previous["assignment"] == row,
                "H1 result changed")
        operation = "status"
    if operation == "deliver" and state["state"] == "allocated":
        check_window(row)
        require(not disk_headroom_blocker(task["repo"], "herdr"), "capacity denied")
        state["state"] = "unconfirmed"
        write(running, task)
    else:
        operation = "status"
    response = transport(operation, row, approval)
    require(canonical(json.loads(running.read_bytes())) == canonical(task)
            and canonical(response.get("assignment")) == canonical(row)
            and response["state"] in ("received", "unconfirmed", "unknown", "exited", "retired"), "changed H1 assignment")
    require(response["state"] != "unconfirmed" or state["state"] in ("allocated", "unconfirmed"),
            "remote H1 acknowledgement disappeared")
    if response["state"] in ("exited", "retired"):
        verified_exit(row, response["result"], approval["grant_sha256"])
        require(response["result"]["binding"]["authority_sha256"] == approval["authority_sha256"],
                "unexpected authority")
        exited = dict(assignment=row, state="exited", result=response["result"])
        EvidenceStore(root).publish("operational-report", SLOT, exited)
        task.update(attempt_state="blocked", blocker="h1_requires_resource_release_verification")
        state.update(state="exit_verified", evidence_sha256=digest(exited))
        if response["state"] == "retired":
            proof = response["retirement"]
            require(proof["profiles"] == 5 and re.fullmatch("[0-9a-f]{64}", proof["proposal_sha256"])
                    and proof["binding"] == response["result"]["binding"], "H1 retirement mismatch")
            EvidenceStore(root).publish("operational-report", digest({"retired": SLOT}), response)
            state.update(state="retired", retirement_sha256=digest(response))
            task.pop("blocker", None)
            task["attempt_state"] = "settled"
        write(running, task)
        if state["state"] == "retired":
            finish(root, running)
    elif response["state"] == "unknown":
        require(state["state"] != "exit_verified", "H1 evidence regression")
        state["state"] = "unknown"
        write(running, task)
    elif response["state"] == "received":
        require(state["state"] in ("allocated", "unconfirmed", "received"), "H1 receipt regression")
        require(set(response) == {"assignment", "state"}, "unexpected receipt fields")
        state.update(state="received", receipt_sha256=digest(response))
        write(running, task)
    return response


def finish(root, path):
    EvidenceStore._exclusive_publish(path, root / "done" / path.name)
    EvidenceStore(root / "done")._sync_directory()
    EvidenceStore(path.parent)._sync_directory()


def verified_exit(row, result, grant_hash):
    require(set(result) == {"binding", "identity", "grant_sha256", "pid", "start_ticks", "outcome", "exit"}
            and canonical(result["identity"]) == canonical(row["identity"])
            and result["binding"]["boot_id"] == row["boot_id"]
            and result["grant_sha256"] == grant_hash
            and result["outcome"] == "H1_GATEWAY_INITIALIZED_AND_EXITED"
            and type(result["exit"]) is int and result["exit"] == 0
            and all(type(result[k]) is int and result[k] > 0 for k in ("pid", "start_ticks")),
            "unbound H1 exit evidence")


def observation(custody, receipt):
    if receipt["state"] != "received":
        return receipt
    row = receipt["assignment"]
    try:
        intent = custody._read(INTENT)
    except FileNotFoundError:
        return receipt
    authority = custody.authority()
    approval = authority["h1_approval"]
    require(canonical(approval["identity"]) == canonical(row["identity"])
            and approval["publication_sha256"] == row["artifact"]
            and approval["claim_sha256"] == digest(receipt)
            and intent["grant_sha256"] == approval["grant_sha256"]
            and intent["binding"] == custody.state()["binding"]
            and intent["binding"]["authority_sha256"] == digest(authority),
            "different H1 custody")
    try:
        result = custody._read("h1-9300bde6-exit.json")
    except FileNotFoundError:
        return dict(receipt, state="unknown")
    require(result["binding"] == intent["binding"], "wrong H1 attempt")
    verified_exit(row, result, approval["grant_sha256"])
    exited = dict(receipt, state="exited", result=result)
    if custody.state().get("phase") != "RETIRED":
        return exited
    try:
        custody._read("outer-policy-retirement-unknown.json")
    except FileNotFoundError:
        pass
    else:
        return dict(receipt, state="unknown")
    try:
        complete = custody._read("outer-policy-retirement-complete.json")
    except FileNotFoundError:
        return exited
    proposal = custody._read("outer-policy-retirement-intent.json")
    require(proposal["build_sha256"] == authority["build_sha256"]
            and proposal["nonce"] == authority["nonce"]
            and complete == dict(proposal_sha256=digest(proposal), profiles=5),
            "different H1 retirement")
    return dict(exited, state="retired", retirement=dict(complete, binding=intent["binding"]))


PROJECTION = Path("/var/lib/herdr-h1-worker01/received.json")


def project(receipt):
    """Expose the nonsecret immutable receipt to the host UID, never a queue."""
    parent = PROJECTION.parent
    from .policy_launch import _verify_root_owned_ancestry
    _verify_root_owned_ancestry(parent)
    fd, name = tempfile.mkstemp(dir=parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(canonical(receipt))
            stream.flush()
            os.fchmod(fd, 0o444)
            os.fsync(fd)
        try:
            EvidenceStore._exclusive_publish(name, PROJECTION)
        except FileExistsError:
            require(canonical(_read_configuration(PROJECTION)) == canonical(receipt),
                    "conflicting H1 projection")
        EvidenceStore(parent)._sync_directory()
    finally:
        Path(name).unlink(missing_ok=True)


def received_task(*, live):
    enrollment = _read_configuration(ENROLLMENT)
    receipt = _read_configuration(PROJECTION)
    row = receipt["assignment"]
    require(os.uname().nodename.split(".")[0] == HOST
            and canonical(receipt) == canonical(dict(assignment=row, state="received"))
            and digest(row) == enrollment["assignment_sha256"]
            and row["boot_id"] == enrollment["boot_id"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            and row["artifact"] == enrollment["artifact"]
            and row["purpose"] == PURPOSE and row["worker_id"] == HOST and row["runtime"] == RECORD_HASH,
            "H1 protected receipt mismatch")
    if live:
        check_window(row)
    task = dict(enrollment["pending_task"])
    require(digest(task) == row["admission_sha256"] and task["id"] == TASK
            and task["parent_tools"] == [] and task["parent_permissions"] == []
            and not task.get("parent_task_id") and task.get("attempts", 0) == 0,
            "H1 original admission mismatch")
    task.update(run_token=row["identity"]["run_token"], fencing_token=row["identity"]["fencing_token"],
                ownership_epoch=row["epoch"], attempt_state="dispatching", **row["attempt"])
    require(canonical(assignment(task, dict(row, task_sha256=row["admission_sha256"]))) == canonical(row),
            "H1 remote identity mismatch")
    return task, digest(receipt)


def serve():
    """One connected private socket from the host service manager, one frame."""
    require(sys.flags.isolated and sys.flags.safe_path, "isolated host interpreter required")
    require(os.geteuid() == 0 and os.uname().nodename.split(".")[0] == HOST, "H1 host required")
    enrollment = _read_configuration(ENROLLMENT)
    require(enrollment["boot_id"] == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            and validate_publication_record(_read_configuration(OUTER / "publication.json"),
                                            expected_version=OUTER.name)["record_sha256"] == enrollment["artifact"]
            and hashlib.sha256((OUTER / "code/agent-stack/bin/agent-task-worker").read_bytes()).hexdigest()
            == CLAIM_WORKER, "worker publication or boot changed")
    from .host_configuration import _tree, _tree_manifest_sha256
    code = _tree(enrollment["code"], immutable=True)
    require(code.source == OUTER / "code" and _tree_manifest_sha256(code) ==
            _read_configuration(OUTER / "publication.json")["trees"]["code"]["manifest_sha256"],
            "unexpected receiver manifest")
    code.freeze(None, ()).close()
    require(Path(__file__).resolve(strict=True) == OUTER / "code/herdr/h1_remote.py"
            and Path(sys.executable).resolve(strict=True).is_relative_to(OUTER / "python"),
            "receiver must execute the protected publication")
    package = Path("/opt/agent-platform/herdr-offline-03414499dd0d1986")
    bridge = runpy.run_path(str(OUTER / "code/agent-stack/bin/offline-case-host-entry"))
    for name, expected in bridge["EXPECTED_PACKAGE"].items():
        bridge["checked_bytes"](package / name, expected)
    sys.path.insert(0, str(package))
    from offline_case import custody as custody_module
    require(Path(custody_module.__file__).resolve(strict=True) == package / "offline_case/custody.py",
            "different H1 custody implementation")
    with socket.socket(fileno=0) as sock:
        require(sock.getsockname() == ADDRESS, "private H1 endpoint required")
        with channel(sock, True, enrollment["peer_sha256"]) as stream:
            request = receive(stream)
            with custody_module.RootCustody(CUSTODY) as custody:
                response = deliver(EvidenceStore(CUSTODY), request, enrollment)
                if response["state"] == "received":
                    project(response)
                observation_result = observation(custody, response)
            exchange(stream, observation_result)


if __name__ == "__main__":
    serve()
