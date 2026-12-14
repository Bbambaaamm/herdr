"""Operator side of the Worker01 constructor handoff. No SDK or provider imports."""
from datetime import datetime
import hashlib
import os
from pathlib import Path
import time

CUSTODY = Path("/var/lib/herdr-offline-03414499dd0d1986")
INTENT = "h1-9300bde6-send-intent.json"

from .h1_issuer import require, require_bootstrap_scope
from .security import SecurityGrant, canonical_json_bytes

VERSION = "herdr-h1-worker01-9300bde6"
RECORD = Path("/opt") / VERSION / "publication.json"
RECORD_HASH = "8c368ba6b3d3e2baf571a636cf5c1df6549285030852ffaecf59f12fbc7eb5cf"
PURPOSE = "worker01-h1-constructor-once-v1"
CONSUMER = "github:Bbambaaamm/herdr"


BRIDGE = "agent-stack/bin/offline-case-host-entry"
WORKER = "agent-stack/bin/agent-task-worker"
ORIGINAL_WORKER = "bb47d11f7defda6bdfeb9b9ea7948e92e31ce84fac22f3a083d4032e70696c42"
CLAIM_WORKER = "06afc1ffb5d6d18ea00bf614107600ae286ee5d266813c75a3c6b96c06cc3d9d"
TASK = "h1-worker01-03414499dd0d1986968b2393d44275d0"
ENROLLMENT = Path("/etc/herdr/h1-worker01-enrollment.json")
ORIGINAL_BRIDGE = "72ce972510bed9b9b7d50c40288921d2573226d05c4500080b55f0f517d489a9"
OUTER_BRIDGE = "79eada10c4ce204bef06ade43da8061c96162bab27470499fc269e2964826746"


def require_outer_composition(files, original, effective):
    """Allow only the reviewed bridge and this operator module over the accepted code."""
    from .runtime_publication import _manifest_sha256
    require(all(original["trees"][role]["manifest_sha256"] == effective["trees"][role]["manifest_sha256"]
                for role in ("hermes", "python")), "different Hermes or Python publication")
    baseline = dict(files)
    require(baseline.get(BRIDGE) == OUTER_BRIDGE and
            baseline.pop("herdr/h1_outer_case.py", None) == hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "reviewed operator module and H1 outer bridge required")
    require(baseline.get(WORKER) == CLAIM_WORKER, "reviewed H1 claim worker required")
    if "herdr/h1_remote.py" in baseline:
        for name, old in (
            ("canonical_case_claim.py", "06eb364ad012fb8caa54a2f95eaee33bd996081edcc9d008a0805f0780a86dc4"),
            ("canonical_case_effects.py", "edc1ba35e746e79ac9ff33d8a363c8bcd5d5b2c262eea097078ffd5de7d4c424"),
            ("h1_remote.py", None),
        ):
            require(baseline.pop("herdr/" + name) == hashlib.sha256(Path(__file__).with_name(name).read_bytes()).hexdigest(),
                    "remote H1 module mismatch")
            if old:
                baseline["herdr/" + name] = old
    baseline[WORKER] = ORIGINAL_WORKER
    baseline[BRIDGE] = ORIGINAL_BRIDGE
    require(_manifest_sha256(baseline) == original["trees"]["code"]["manifest_sha256"],
            "unrelated code change in H1 composition")


MARKER = ".h1-worker01-03414499-claim"
TASK_ROOT = Path("/home/agentops/.local/state/agent-stack/tasks")


def handoff_worker_claim(root, path, task, challenge, allocate, persist):
    """Called under the real worker loop lock, before pane or model routing."""
    from . import host_configuration as host

    require(os.uname().nodename.split(".")[0] == "herdr-worker-01" and os.geteuid() == 1001,
            "H1 claim requires Worker01 service identity")
    require(path == root / "running" / (TASK + ".json") and task["id"] == TASK
            and task.get("repo") == "Bbambaaamm/herdr" and not task.get("parent_task_id"),
            "wrong H1 canonical root task")
    from .canonical_case_claim import claimed_root_identity
    from .policy_launch import process_start_ticks
    ack = task.get("dispatch_admission")
    require(isinstance(challenge, str) and ack == {"nonce": challenge, "pid": os.getpid(),
            "start_ticks": process_start_ticks(os.getpid()), "parent_pid": os.getppid()},
            "original dispatcher challenge required")
    enrollment = host._read_configuration(ENROLLMENT)
    # Only the dispatcher's transport challenge/receipt and timestamp can change
    # after review of the pending task and before its first worker entry.
    projection = {k: v for k, v in task.items() if k not in
                  ("dispatch_admission", "dispatch_admission_nonce", "dispatch_admission_parent_pid",
                   "dispatch_claimed_at")}
    require(enrollment == {"purpose": PURPOSE, "task_id": TASK, "publication": RECORD_HASH,
                           "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
                           "task_sha256": hashlib.sha256(canonical_json_bytes(projection)).hexdigest()},
            "protected H1 enrollment differs; reconcile existing handoff")
    require(task.get("max_attempts") == 1 and not any(task.get(k) for k in
            ("run_token", "execution_session", "ownership_epoch", "fencing_token", "attempt_state")),
            "H1 requires a fresh attempt")
    # Spend before allocation. An interrupted or replayed handoff stays held,
    # even when the dispatcher presents the original pending bytes again.
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fd = os.open(MARKER, os.O_CREAT | os.O_EXCL | os.O_WRONLY |
                     os.O_NOFOLLOW, 0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            os.fsync(fd)
            os.fsync(directory)
            allocate(task)
            require(task["ownership_epoch"] == {"version": 1, "run_token": task["run_token"],
                    "fencing_token": task["fencing_token"]}, "missing canonical ownership epoch")
            persist(path, task)
            receipt = {"enrollment_sha256": hashlib.sha256(canonical_json_bytes(enrollment)).hexdigest(),
                       "identity": claimed_root_identity(task).to_json(), "dispatch_admission": ack}
            stream.write(canonical_json_bytes(receipt))
            stream.flush()
            os.fchmod(fd, 0o400)
            os.fsync(fd)
    finally:
        os.close(directory)
    return 0


def verify_claim_receipt(root, identity):
    from . import host_configuration as host
    from offline_case.case import parse, pinned_bytes
    import stat

    require(Path(root) == TASK_ROOT, "original worker task store required")
    marker = TASK_ROOT / MARKER
    for parent in marker.parents:
        info = parent.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid in (0, 1001)
                and not info.st_mode & 0o022, "untrusted claim ancestry")
    before = marker.lstat()
    require(stat.S_ISREG(before.st_mode) and before.st_uid == 1001
            and stat.S_IMODE(before.st_mode) == 0o400, "incomplete worker claim")
    raw = pinned_bytes(marker, maximum=4096)
    after = marker.lstat()
    require((before.st_ino, before.st_dev, before.st_ctime_ns) ==
            (after.st_ino, after.st_dev, after.st_ctime_ns),
            "claim changed during observation")
    receipt = parse(raw, 4096)
    enrollment = host._read_configuration(ENROLLMENT)
    validate_claim_receipt(receipt, enrollment, identity)
    return hashlib.sha256(raw).hexdigest()


def validate_claim_receipt(receipt, enrollment, identity):
    ack = receipt.get("dispatch_admission")
    require(enrollment.get("purpose") == PURPOSE and enrollment.get("task_id") == TASK
            and enrollment.get("publication") == RECORD_HASH
            and enrollment.get("boot_id") == Path("/proc/sys/kernel/random/boot_id").read_text().strip()
            and isinstance(ack, dict) and set(ack) == {"nonce", "pid", "start_ticks", "parent_pid"}
            and all(type(ack[k]) is int and ack[k] > 0 for k in ("pid", "start_ticks", "parent_pid"))
            and isinstance(ack["nonce"], str) and len(ack["nonce"]) == 32
            and receipt == {"dispatch_admission": ack, "identity": identity,
                "enrollment_sha256": hashlib.sha256(canonical_json_bytes(enrollment)).hexdigest()},
            "H1 claim differs from enrollment or original grant")


def operator_request():
    """Derive the reviewable request from protected inputs; never mint a grant."""
    from . import host_configuration as host
    from .launch_plan_issuer import _policy
    from .runtime_publication import validate_publication_record
    from .bootstrap_self_observation import MODE, measured_confinement

    require(os.uname().nodename.split(".")[0] == "herdr-worker-01", "Worker01 required")
    record = validate_publication_record(host._read_configuration(RECORD), expected_version=VERSION)
    require(record["record_sha256"] == RECORD_HASH, "unexpected H1 publication")
    issuer, policy = _policy()
    binding = policy["private_launch"]["runtime_publication"]
    effective = validate_publication_record(host._read_configuration(binding["record_path"]),
                                            expected_version=binding["version"],
                                            expected_approval_sha256=binding["approval_sha256"])
    require(binding["version"] == "herdr-h1-worker01-remote-9300bde6"
            and binding["record_path"] == "/opt/herdr-h1-worker01-remote-9300bde6/publication.json"
            and policy["code"]["source"] == "/opt/herdr-h1-worker01-remote-9300bde6/code"
            and policy["private_launch"].get("self_observation") == MODE
            and "agent-stack/bin/offline-case-host-entry" in issuer["entrypoints"],
            "issuer must authorize the published H1 controller")
    require_outer_composition(policy["code"]["files"], record, effective)
    grant = SecurityGrant.from_dict(policy["templates"][CONSUMER])
    require_bootstrap_scope(grant)
    selector = host._read_configuration("/etc/herdr/offline-case-host.json")
    identity = grant.identity.to_json()
    require(policy["host_uid"] == selector["host_uid"] == 1001
            and selector["task_id"] == TASK
            and type(selector["fencing_token"]) is int
            and all(selector[k] == identity[k] for k in ("task_id", "run_token", "fencing_token"))
            and selector["host_policy_sha256"] == issuer["host_policy_sha256"],
            "protected selector differs from H1 grant")
    from .h1_remote import received_task
    from .canonical_case_claim import claimed_root_identity
    task, claim_sha = received_task(live=True)
    require(claimed_root_identity(task).to_json() == identity
            and effective["record_sha256"] == host._read_configuration(ENROLLMENT)["artifact"],
            "grant differs from remote H1 receipt")
    _, source, loaded, program = measured_confinement()
    return {"purpose": PURPOSE, "claim_sha256": claim_sha, "worker_source_sha256": source, "loaded_policy_sha256": loaded,
            "filter_sha256": program, "host": "herdr-worker-01", "original_publication_sha256": RECORD_HASH,
            "publication_sha256": effective["record_sha256"],
            "policy_sha256": issuer["host_policy_sha256"],
            "selector_sha256": hashlib.sha256(canonical_json_bytes(selector)).hexdigest(),
            "boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
            "identity": identity, "grant_sha256": grant.hash,
            "not_before": int(datetime.fromisoformat(grant.issued_at).timestamp()),
            "expires_at": int(datetime.fromisoformat(grant.expires_at).timestamp()),
            "attempts": 1, "tools": [], "network": "none", "model_calls": 0,
            "fixture_operations": 0, "writable_results": 0}


def require_live_approval(approved, current, now):
    require(canonical_json_bytes(approved) == canonical_json_bytes(current)
            and current["purpose"] == PURPOSE and current["not_before"] <= now < current["expires_at"]
            and 0 < current["expires_at"] - current["not_before"] <= 1500,
            "missing, stale or mismatched H1 operator approval")


def require_case_approval(authority, current, now):
    require_live_approval(authority["h1_approval"], current, now)
    require(authority["purpose"] == "H1_WORKER01_ONE_CONSTRUCTOR"
            and authority["boot_id"] == current["boot_id"]
            and current["not_before"] <= authority["not_before"] <= now
            and now < authority["deadline"] <= current["expires_at"],
            "H1 operator approval differs from complete outer authority")


def prepare_authority():
    """Read the exact installed build and kernel inputs used by the original operator."""
    from offline_case import case, driver
    from offline_case.admission import NativeAdmission
    from offline_case.native import NativeHost
    from .h1_issuer import EXECUTOR

    request = operator_request()
    root = driver.OWN_ROOT
    build = case.parse(case.pinned_bytes(root / "integration-manifest.json", root_owned=True), 262144)
    case.validate_build(build, root, baseline=root / "accepted-source", root_owned=True, installed=True)
    from offline_case.outer_lifecycle import verify_host_commands
    verify_host_commands()
    client = NativeAdmission.from_configuration(build=build)
    host = NativeHost(build=build, admission=client)
    files = build["files"]
    row = dict(schema=2, purpose="H1_WORKER01_ONE_CONSTRUCTOR", nonce=case.NONCE,
               case_unit=case.CASE, cleanup_unit=case.CLEANUP, cleanup_timer=case.TIMER,
               profile=case.PROFILE, observer=case.OBSERVER, preparer=case.PREP,
               host_profile=case.HOST_PROFILE, operator_profile=case.OPERATOR_PROFILE,
               baseline_sha256=case.BASELINE, baseline_state_sha256=case.BASELINE_STATE,
               executor=EXECUTOR, build_sha256=case.sha(case.canonical(build)),
               driver_sha256=files["offline_case/driver.py"], payload_sha256=files["offline_case/payload.py"],
               budget=dict(case.BUDGET, managed_children=0, depth=1, fanout=0, fixture_http=0),
               boot_id=request["boot_id"], not_before=request["not_before"], deadline=request["expires_at"],
               h1_approval=request, challenge=hashlib.sha256(canonical_json_bytes(request)).hexdigest())
    inputs = host.root_inputs()
    for name, body in inputs.items():
        row[name + "_sha256"] = case.sha(body)
    for name, label in (("compiled_profile_sha256", case.PROFILE), ("observer_compiled_sha256", case.OBSERVER),
                        ("prep_compiled_sha256", case.PREP), ("host_compiled_sha256", case.HOST_PROFILE),
                        ("operator_compiled_sha256", case.OPERATOR_PROFILE)):
        row[name] = host.io.loaded_profile_sha256(label)
    require(row["host_selector_sha256"] == client.selector_sha256, "selector changed during preparation")
    case.validate_authority(row, build, now=int(time.time()), free=host.capacity(), boot=host.boot_id())
    return row


def publish_approval(reviewed_sha256):
    """Atomically publish a single complete decision in the original root custody."""
    from offline_case.custody import RootCustody

    with RootCustody(CUSTODY) as custody:
        current = prepare_authority()
        require(hashlib.sha256(canonical_json_bytes(current)).hexdigest() == reviewed_sha256,
                "operator must confirm the exact current authority")
        require(custody.state() is None and not custody.consumed(None),
                "original attempt already spent or uncertain")
        custody._publish("authority.json", current, exclusive=True)
        require(custody.authority() == current, "authority readback failed")


def run_root_phase(client, binding, budget):
    """Sole root RPC under consumed case custody; a lost reply is never resent."""
    from offline_case.case import BUDGET, canonical, sha
    from offline_case.custody import ATTEMPT
    from offline_case.custody import RootCustody

    expected = dict(BUDGET, managed_children=0, depth=1, fanout=0, fixture_http=0)
    require(canonical_json_bytes(budget) == canonical_json_bytes(expected), "constructor-only budget required")
    with RootCustody(CUSTODY) as custody:
        current = operator_request()
        authority = custody.authority()
        require_case_approval(authority, current, time.time())
        require(all(client.selector[k] == current["identity"][k]
                    for k in ("task_id", "run_token", "fencing_token"))
                and hashlib.sha256(canonical_json_bytes(client.selector)).hexdigest() == current["selector_sha256"],
                "H1 selector identity differs")
        require(custody.state() == {"phase": "START_INTENT", "binding": binding}
                and binding == custody._read(ATTEMPT)
                and binding["boot_id"] == current["boot_id"]
                and binding["authority_sha256"] == sha(canonical(authority))
                and canonical_json_bytes(authority["budget"]) == canonical_json_bytes(expected),
                "original consumed H1 operator intent required")
        custody._publish(INTENT, {"binding": binding, "grant_sha256": current["grant_sha256"]}, exclusive=True)
    result = client._call("run", binding, phase="root", budget=expected)
    require(type(result) is dict and set(result) == {"binding", "identity", "grant_sha256", "pid",
            "start_ticks", "outcome", "exit"} and result["binding"] == binding
            and canonical_json_bytes(result["identity"]) == canonical_json_bytes(current["identity"])
            and result["grant_sha256"] == current["grant_sha256"]
            and result["outcome"] == "H1_GATEWAY_INITIALIZED_AND_EXITED"
            and type(result["exit"]) is int and result["exit"] == 0
            and all(type(result[k]) is int and result[k] > 0 for k in ("pid", "start_ticks")),
            "authenticated H1 constructor exit receipt required")
    with RootCustody(CUSTODY) as custody:
        require(custody.state() == {"phase": "START_INTENT", "binding": binding},
                "case fenced before result acceptance")
        custody._publish("h1-9300bde6-exit.json", result, exclusive=True)
    return result
