"""Real TaskGraph, AdmissionControl and registry with offline host authorities."""
import builtins
import errno
import hashlib
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import pytest
from herdr.admission import AdmissionControl, AuditLog, ResourceUsage
from herdr.consumer_policies import allow_all_consumer_policy
from herdr.distributed_policy import load_distributed_policy
from herdr.fleet_admission import AdmissionInputs, FleetAdmission, FleetBlocked
from herdr.runtime import AdmissionRegistry, HerdrChildRuntime, HerdrRuntimeError
from tests.herdr.test_distributed_placement import _inventory, _request, NOW, GIB
from tests.herdr.test_scheduler import _node, _submit, _scheduler_with_budget

POLICY = load_distributed_policy(Path(__file__).resolve().parents[2] /
                                  "deploy/herdr/distributed-policy.json")


def sample(name, free=24 * GIB):
    cfg = POLICY.host(name)
    inv = _inventory(name, hostname=cfg.hostname, roles=cfg.roles,
                     allowed_task_kinds=cfg.allowed_task_kinds,
                     writable_paths=cfg.writable_probe_paths,
                     planning_reserve_bytes=cfg.planning_reserve_bytes,
                     available_disk=free)
    root = replace(inv.disks[0], mount="/")
    disks = (root,)
    if name == "worker02":
        disks += (replace(root, mount="/srv/herdr-data", fsid=501, device=301),)
    inv = replace(inv, disks=disks, policy_sha256=POLICY.sha256)
    return AdmissionInputs(inv, ResourceUsage(logical_cpus=8,
        total_ram_bytes=16 * GIB, mem_available_bytes=8 * GIB),
        free, 900000, 8 * GIB)


class Host:
    allowed = True
    probes = 0

    def __init__(self):
        self.inputs = (sample("staging", 80 * GIB), sample("worker01"), sample("worker02"))

    def observe(self, holds):
        self.last_holds = holds
        self.probes += 1
        return self.inputs

    def authorize(self, assignment, observation):
        return self.allowed

    def exited_and_settled(self, assignment, receipt):
        return receipt == ("verified", assignment["run_token"], assignment["fencing_token"])


@pytest.fixture
def ctx(tmp_path):
    host = Host()
    clock = [NOW]
    sched = _scheduler_with_budget(tmp_path, clock=lambda: clock[0])
    _submit(sched, [_node("root", permissions=()),
                    _node("a", parent_id="root", permissions=()),
                    _node("b", parent_id="root", permissions=())])
    registry = AdmissionRegistry(tmp_path / "registry.json", FleetAdmission(POLICY, host, 60))
    admission = AdmissionControl(audit_log=AuditLog(tmp_path / "admission.jsonl"),
                                 consumer_policy_hook=allow_all_consumer_policy)

    def reserve(task="a", kind="test", **kwargs):
        return registry.reserve_on_fleet(sched, admission,
                                         _request(task_id=task, task_kind=kind, **kwargs))
    return host, registry, reserve, clock, sched


def test_existing_registry_distributes_and_recovers_without_reissue(ctx):
    host, registry, reserve, clock, sched = ctx
    row = reserve()
    assert host.probes == 2
    assert (row["host_id"], row["mount"]) == ("worker01", "/")
    assert registry.capacity_snapshot()["entries"] == [row]
    with pytest.raises(FleetBlocked, match="already_reserved"):
        reserve()
    other = reserve("b", "inactive_archive")
    assert (other["host_id"], other["mount"]) == ("worker02", "/srv/herdr-data")
    cold = AdmissionRegistry(registry.path, registry.fleet)
    receipt = ("verified", row["run_token"], row["fencing_token"])
    with pytest.raises(FleetBlocked, match="central_exit_unproven"):
        cold.release_on_fleet(row["reservation_id"], receipt, scheduler=sched)
    assert sched.complete("a", "ok", agent_id=row["agent_id"], fencing_token=row["fencing_token"])
    clock[0] += 1900
    with pytest.raises(HerdrRuntimeError, match="fleet_exit_required"):
        AdmissionRegistry(registry.path).release(row["agent_id"])
    with pytest.raises(FleetBlocked, match="unproven"):
        cold.release_on_fleet(row["reservation_id"], ("verified", row["run_token"], 999), scheduler=sched)
    assert cold._read() == [row, other]
    cold.release_on_fleet(row["reservation_id"], receipt, scheduler=sched)
    assert cold._read() == [other]
    with pytest.raises(FleetBlocked, match="unknown_fleet"):
        cold.release_on_fleet(row["reservation_id"], None, scheduler=sched)


def test_locked_concurrent_admission_uses_one_registry(ctx):
    host, registry, reserve, _, _ = ctx
    def try_one(key):
        try:
            return reserve(key)["task_id"]
        except FleetBlocked as exc:
            assert "insufficient_disk" in str(exc)
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(try_one, ("a", "b")))
    assert sum(bool(v) for v in results) == 1
    assert len(registry._read()) == 1


@pytest.mark.parametrize("field", ["quota_bytes", "quota_inodes", "memory_headroom"])
def test_per_writer_quota_or_cgroup_cannot_be_ignored(ctx, field):
    host, registry, reserve, _, _ = ctx
    host.inputs = (replace(sample("worker01"), **{field: 1}),)
    with pytest.raises(FleetBlocked, match="effective_quota"):
        reserve()
    assert not registry.path.exists()


def test_unavailable_execution_does_not_fall_back_to_controller_or_storage(ctx):
    host, registry, reserve, _, _ = ctx
    host.inputs = (sample("staging", 80*GIB), sample("worker02", 80*GIB))
    with pytest.raises(FleetBlocked, match="unavailable"):
        reserve()
    assert reserve("b", "large_artifact")["host_id"] == "worker02"


def test_lease_drift_and_host_denial_do_not_create_holds(ctx):
    host, registry, reserve, clock, sched = ctx
    host.allowed = False
    with pytest.raises(FleetBlocked, match="authorization_missing"):
        reserve()
    host.allowed = True
    clock[0] += 2000
    with pytest.raises(FleetBlocked, match="fleet_unavailable"):
        reserve()
    assert not registry.path.exists()


def test_target_identity_drift_fails_before_commit(ctx):
    host, registry, reserve, _, _ = ctx
    first = sample("worker01")
    second = replace(first, inventory=replace(first.inventory, machine_id="new-machine"))
    values = iter([(first,), (second,)])
    host.observe = lambda holds: next(values)
    with pytest.raises(FleetBlocked, match="placement_changed"):
        reserve()
    assert not registry.path.exists()


def test_malformed_hold_cannot_disappear_into_legacy_path(ctx):
    host, registry, reserve, _, _ = ctx
    reserve()
    state = json.loads(registry.path.read_text())
    state["entries"][0]["disk_bytes"] = 1
    registry.path.write_text(json.dumps(state))
    with pytest.raises(FleetBlocked, match="invalid_fleet_reservation"):
        reserve("b")


def test_budget_check_survives_placement(ctx):
    host, registry, reserve, _, _ = ctx
    s = sample("worker01")
    host.inputs = (replace(s, usage=replace(s.usage, cpu=1.0)),)
    with pytest.raises(HerdrRuntimeError, match="child_admission_denied"):
        reserve()
    assert not registry.path.exists()


def test_denial_leaves_other_lane_usable_and_pending_survives_restart(ctx, tmp_path):
    host, registry, reserve, clock, sched = ctx
    sched.budget.max_global_concurrency = 1
    host.inputs = (sample("worker01", 1), sample("worker02"))
    with pytest.raises(FleetBlocked, match="insufficient_disk"):
        reserve()
    assert sched.record_for("a").run_token is None
    assert not any(e["event"] == "claim" for e in sched.audit_log.replay())
    row = reserve("b", "inactive_archive")
    assert row["host_id"] == "worker02"
    restored = _scheduler_with_budget(tmp_path, max_global=1, clock=lambda: clock[0])
    restored.replay()
    assert restored.record_for("a").run_token is None
    assert {node.id for node in restored.ready()} >= {"a"}
    assert restored.record_for("b").run_token == row["run_token"]
    with pytest.raises(FleetBlocked, match="task_not_dispatchable"):
        reserve()


def test_failed_task_releases_only_with_exact_exit(ctx):
    host, registry, reserve, clock, sched = ctx
    row = reserve()
    sched.fail("a")
    assert sched.record_for("a").lease is None
    with pytest.raises(FleetBlocked, match="unproven"):
        registry.release_on_fleet(row["reservation_id"], None, scheduler=sched)
    receipt = ("verified", row["run_token"], row["fencing_token"])
    registry.release_on_fleet(row["reservation_id"], receipt, scheduler=sched)
    assert not registry.capacity_snapshot()["entries"]


@pytest.mark.parametrize("load", [
    {"active_agents": 3}, {"agents_per_repo": {"QuantLab": 3}},
    {"agents_per_issue": {("QuantLab", "230"): 2}}, {"active_agents": -1},
    {"active_agents": True},
])
def test_external_load_adds_to_existing_holds(ctx, load):
    host, registry, reserve, clock, sched = ctx
    first = reserve()
    store = sample("worker02")
    host.inputs = (replace(store, usage=replace(store.usage, **load)),)
    with pytest.raises(HerdrRuntimeError, match="child_admission_denied"):
        reserve("b", "inactive_archive")
    assert host.last_holds == (first,)
    assert registry._read() == [first]
    assert sched.record_for("b").run_token is None


def test_uncertain_write_keeps_hold_and_cannot_reissue(ctx, monkeypatch):
    host, registry, reserve, clock, sched = ctx
    write = registry._write

    def interrupted(entries):
        write(entries)
        raise OSError("lost acknowledgement")

    monkeypatch.setattr(registry, "_write", interrupted)
    with pytest.raises(OSError, match="lost acknowledgement"):
        reserve()
    assert len(registry._read()) == 1
    assert sched.record_for("a").run_token is None
    with pytest.raises(FleetBlocked, match="already_reserved"):
        reserve()
    assert len(registry._read()) == 1


@pytest.mark.parametrize("reason", ["insufficient_disk", "stale_before_reservation"])
def test_capacity_denial_does_not_lock_a_shared_write_scope(tmp_path, monkeypatch, reason):
    from tests.herdr.test_child_ownership import parent, registry, ownership, proposal, scheduler

    owner = parent()
    store = registry(tmp_path)
    graph = scheduler(tmp_path, owner, store)
    graph.clock = lambda: NOW
    scope = ownership(owner, files=("src/one.py",))
    first = graph.delegate_child(owner.task_id, owner.run_token, "one", proposal(owner, scope))
    other = graph.delegate_child(owner.task_id, owner.run_token, "two", proposal(owner, scope))
    host = Host()
    if reason == "insufficient_disk":
        host.inputs = (sample("worker01", 1),)
    else:
        # The capacity sample was current on entering reserve(), but the
        # ownership store lock was contended long enough to invalidate it.
        read = store._read

        def delayed_read(directory):
            data = read(directory)
            graph.clock = lambda: NOW + 61
            return data

        monkeypatch.setattr(store, "_read", delayed_read)
    slots = AdmissionRegistry(tmp_path / "slots.json", FleetAdmission(POLICY, host, 60))
    admission = AdmissionControl(audit_log=AuditLog(tmp_path / "admission.jsonl"),
                                 consumer_policy_hook=allow_all_consumer_policy)
    with pytest.raises(FleetBlocked, match=reason):
        slots.reserve_on_fleet(graph, admission, _request(task_id=first.id, task_kind="test"))
    assert graph.record_for(first.id).ownership_reservation is None
    assert not slots._read()
    healthy = sample("worker01")
    host.inputs = (replace(healthy, inventory=replace(healthy.inventory,
                   collected_at_epoch=int(graph.current_time()))),)
    row = slots.reserve_on_fleet(graph, admission, _request(task_id=other.id, task_kind="test"))
    assert row["task_id"] == other.id and graph.record_for(other.id).ownership_reservation
    assert graph.record_for(first.id).run_token is None
    assert slots._read() == [row]


@pytest.mark.parametrize("case", ["conflict", "reserved", "claimed", "store_failure"])
def test_fleet_ownership_commit_order(tmp_path, monkeypatch, case):
    from tests.herdr.test_child_ownership import child, parent, registry, ownership, proposal, scheduler

    owner = parent()
    store = registry(tmp_path)
    graph = scheduler(tmp_path, owner, store)
    graph.clock = lambda: NOW
    scope = ownership(owner, files=("src/one.py",))
    task = graph.delegate_child(owner.task_id, owner.run_token, "one", proposal(owner, scope))
    slots = AdmissionRegistry(tmp_path / "slots.json", FleetAdmission(POLICY, Host(), 60))
    admission = AdmissionControl(audit_log=AuditLog(tmp_path / "admission.jsonl"),
                                 consumer_policy_hook=allow_all_consumer_policy)

    def attempt():
        return slots.reserve_on_fleet(graph, admission, _request(task_id=task.id, task_kind="test"))

    if case == "store_failure":
        def fail_write(*args):
            raise OSError("ownership publication failed")

        monkeypatch.setattr(store, "_write", fail_write)
        with pytest.raises(OSError, match="ownership publication failed"):
            attempt()
        assert graph.record_for(task.id).run_token is None
        assert len(slots._read()) == 1
        with pytest.raises(FleetBlocked, match="already_reserved"):
            attempt()
        return

    key = store.reserve(owner, "other" if case == "conflict" else task.id, scope)
    if case == "reserved":
        row = attempt()
        assert slots._read() == [row]
        assert graph.record_for(task.id).ownership_reservation == key
        return
    if case == "claimed":
        store.bind_claim(key, child(owner, task=task.id))
    with pytest.raises(FleetBlocked, match="task_not_dispatchable"):
        attempt()
    assert slots._read() == []
    assert graph.record_for(task.id).run_token is None


def _worker_runtime(tmp_path, host, registry, sched):
    """A trusted offline transport with no fallback to a local start."""
    class NoLocal:
        def run(self, *args, **kwargs):
            pytest.fail("fleet execution reached the controller runner")

    host.launches = []
    host.receipts = []
    host.approve_start = True
    host.lose_reply = False

    def authorize(row, node, digest):
        return host.approve_start and row["host_id"] == "worker01" and node.id == row["task_id"]

    def execute(row, node, prompt):
        assert registry.capacity_snapshot()["entries"] == [row]
        host.launches.append(row["reservation_id"])
        receipt = {"reservation_id": row["reservation_id"], "status": getattr(host, "outcome", "completed"),
                   "result": "verified build", "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest()}
        host.receipts.append(receipt)
        if host.lose_reply:
            raise TimeoutError("lost worker reply")
        return receipt

    host.authorize_worker_start = authorize
    host.execute_worker_once = execute
    host.exited_and_settled = lambda row, proof: proof in host.receipts
    host.never_started_and_settled = lambda row, proof: (
        proof == ("fenced", row["reservation_id"]) and row["reservation_id"] not in host.launches)
    return HerdrChildRuntime(sched, NoLocal(), cwd=tmp_path, admission_registry=registry,
        admission=AdmissionControl(audit_log=AuditLog(tmp_path / "worker-admission.jsonl"),
                                   consumer_policy_hook=allow_all_consumer_policy),
        env={"HERDR_ENV": "1", "HERDR_PANE_ID": "host"}, host_guard=lambda: True)


@pytest.mark.parametrize("reserved", [True, False])
def test_runtime_uses_exact_reservation_once_without_local_runner(ctx, tmp_path, reserved):
    host, registry, reserve, _, sched = ctx
    runtime = _worker_runtime(tmp_path, host, registry, sched)
    if reserved:
        row = reserve()
        assert runtime.run_parallel([sched.record_for("a").lease], {"a": "test"}) == {"a": True}
        assert host.launches == [row["reservation_id"]]
    else:
        assert runtime.run_fleet_child(_request(task_id="a"), "test")
    assert host.probes == 3 and len(host.launches) == 1
    assert registry._read() == []
    assert sched.record_for("a").state.value == "done"
    assert sum(e["event"] == "fleet_handoff" for e in sched.audit_log.replay()) == 1


@pytest.mark.parametrize("case", ["no_transport", "host_denied", "bad_fence", "node_changed",
                                  "full", "quota", "storage", "expired", "wrong_machine"])
def test_runtime_refuses_to_launch_and_retains_nonstart_without_proof(ctx, tmp_path, case):
    host, registry, reserve, clock, sched = ctx
    runtime = _worker_runtime(tmp_path, host, registry, sched)
    row = reserve(kind="inactive_archive" if case == "storage" else "test")
    rec = sched.record_for("a")
    lease = rec.lease
    if case == "no_transport":
        host.execute_worker_once = None
    elif case == "host_denied":
        host.approve_start = False
    elif case == "bad_fence":
        lease = replace(lease, fencing_token=lease.fencing_token + 1)
    elif case == "node_changed":
        rec.node = replace(rec.node, objective="different")
    elif case == "full":
        host.inputs = (sample("worker01", 1),)
    elif case == "quota":
        host.inputs = (replace(sample("worker01"), quota_bytes=1),)
    elif case == "expired":
        clock[0] += 2000
    elif case == "wrong_machine":
        s = sample("worker01")
        host.inputs = (replace(s, inventory=replace(s.inventory, machine_id="changed")),)
    with pytest.raises(FleetBlocked):
        runtime.run_parallel([lease], {"a": "test"})
    assert not host.launches
    assert registry._read() == [row]
    if case == "host_denied":
        with pytest.raises(FleetBlocked, match="nonstart_unproven"):
            registry.reconcile_unstarted(row["reservation_id"], ("fenced", "wrong"), scheduler=sched)
        assert registry._read() == [row]
        registry.reconcile_unstarted(row["reservation_id"], ("fenced", row["reservation_id"]), scheduler=sched)
        assert sched.record_for("a").lease is None and not registry._read()


def test_worker_timeout_cold_replay_accepts_receipt_without_second_start(ctx, tmp_path):
    host, registry, reserve, clock, sched = ctx
    runtime = _worker_runtime(tmp_path, host, registry, sched)
    row = reserve()
    host.lose_reply = True
    with pytest.raises(TimeoutError):
        runtime.run_parallel([sched.record_for("a").lease], {"a": "test"})
    restored = _scheduler_with_budget(tmp_path, clock=lambda: clock[0])
    restored.replay()
    runtime.scheduler = restored
    with pytest.raises(FleetBlocked, match="handoff_conflict"):
        runtime.run_parallel([restored.record_for("a").lease], {"a": "test"})
    with pytest.raises(FleetBlocked, match="nonstart_unproven"):
        registry.reconcile_unstarted(row["reservation_id"], ("fenced", row["reservation_id"]), scheduler=restored)
    receipt = host.receipts[0]
    with pytest.raises(FleetBlocked):
        runtime.finish_fleet_child(row["reservation_id"], {**receipt, "result": "different"})
    assert registry._read() == [row]
    assert runtime.finish_fleet_child(row["reservation_id"], receipt)
    assert host.launches == [row["reservation_id"]] and not registry._read()


def test_reconcile_unclaimed_hold_after_cold_restart_only_on_exact_proof(ctx, tmp_path, monkeypatch):
    host, registry, reserve, clock, sched = ctx
    _worker_runtime(tmp_path, host, registry, sched)
    write = registry._write

    def interrupted(entries):
        write(entries)
        raise OSError("lost write acknowledgement")

    monkeypatch.setattr(registry, "_write", interrupted)
    with pytest.raises(OSError):
        reserve()
    restored = _scheduler_with_budget(tmp_path, clock=lambda: clock[0])
    restored.replay()
    cold = AdmissionRegistry(registry.path, registry.fleet)
    row, = cold._read()
    with pytest.raises(FleetBlocked):
        cold.reconcile_unstarted(row["reservation_id"], None, scheduler=restored)
    with pytest.raises(FleetBlocked):
        cold.reconcile_unstarted(row["reservation_id"], ("fenced", "other"), scheduler=restored)
    assert cold._read() == [row]
    proof = ("fenced", row["reservation_id"])
    cold.reconcile_unstarted(row["reservation_id"], proof, scheduler=restored)
    assert not cold._read() and not host.launches
    assert restored.record_for("a").run_token is None
    assert "a" in {node.id for node in restored.ready()}
    with pytest.raises(FleetBlocked):
        cold.reconcile_unstarted(row["reservation_id"], proof, scheduler=restored)

    # A second pre-claim crash after replay uses a newly allocated fence.
    admission = AdmissionControl(audit_log=AuditLog(tmp_path / "again.jsonl"),
                                 consumer_policy_hook=allow_all_consumer_policy)
    monkeypatch.setattr(cold, "_write", interrupted)
    with pytest.raises(OSError):
        cold.reserve_on_fleet(restored, admission, _request(task_id="a"))
    again = _scheduler_with_budget(tmp_path, clock=lambda: clock[0])
    again.replay()
    fresh = AdmissionRegistry(registry.path, registry.fleet)
    retry, = fresh._read()
    assert retry["reservation_id"] != row["reservation_id"]
    with pytest.raises(FleetBlocked, match="nonstart_unproven"):
        fresh.reconcile_unstarted(retry["reservation_id"], proof, scheduler=again)
    fresh.reconcile_unstarted(retry["reservation_id"], ("fenced", retry["reservation_id"]), scheduler=again)
    assert not fresh._read()


def test_managed_worker_requires_bound_prompt_and_real_completion(tmp_path):
    from tests.herdr.test_child_ownership import parent, registry, ownership, proposal, scheduler

    owner = parent()
    graph = scheduler(tmp_path, owner, registry(tmp_path))
    graph.clock = lambda: NOW
    scope = ownership(owner, files=("src/one.py",))
    task = graph.delegate_child(owner.task_id, owner.run_token, "one", proposal(owner, scope))
    graph.bind_child_prompt(task.id, "approved")
    host = Host()
    slots = AdmissionRegistry(tmp_path / "slots.json", FleetAdmission(POLICY, host, 60))
    runtime = _worker_runtime(tmp_path, host, slots, graph)
    row = slots.reserve_on_fleet(graph, runtime.admission, _request(task_id=task.id))
    rec = graph.record_for(task.id)
    identity = {"run_token": rec.run_token, "idempotency_key": rec.idempotency_key}
    with pytest.raises(FleetBlocked, match="fleet_prompt_mismatch"):
        runtime.run_managed_child(rec.lease, "wrong", **identity)
    assert not host.launches
    # Trusted transport reply alone cannot replace delegated result evidence.
    with pytest.raises(FleetBlocked, match="fleet_completion_unproven"):
        runtime.run_managed_child(rec.lease, "approved", **identity)
    assert host.launches == [row["reservation_id"]]
    assert not rec.cleanup_complete and slots._read() == [row]


def test_recover_interrupted_nonstart_removal_without_double_failure(ctx, tmp_path, monkeypatch):
    host, registry, reserve, clock, sched = ctx
    _worker_runtime(tmp_path, host, registry, sched)
    row = reserve()
    proof = ("fenced", row["reservation_id"])

    def interrupted(entries):
        assert not entries
        raise OSError("interrupted before release")

    monkeypatch.setattr(registry, "_write", interrupted)
    with pytest.raises(OSError):
        registry.reconcile_unstarted(row["reservation_id"], proof, scheduler=sched)
    restored = _scheduler_with_budget(tmp_path, clock=lambda: clock[0])
    restored.replay()
    cold = AdmissionRegistry(registry.path, registry.fleet)
    cold.reconcile_unstarted(row["reservation_id"], proof, scheduler=restored)
    assert not cold._read()
    assert sum(e["event"] == "fail" for e in restored.audit_log.replay()) == 1


def test_execution_rejects_storage_before_a_claim_or_hold(ctx, tmp_path):
    host, registry, reserve, _, sched = ctx
    runtime = _worker_runtime(tmp_path, host, registry, sched)
    with pytest.raises(FleetBlocked, match="worker_execution_role_required"):
        runtime.run_fleet_child(_request(task_id="a", task_kind="inactive_archive"), "archive")
    assert not registry._read() and not host.launches
    assert not any(e["event"] == "claim" for e in sched.audit_log.replay())
    assert sched.record_for("a").run_token is None
    assert "a" in {node.id for node in sched.ready()}
    assert reserve(kind="inactive_archive")["host_id"] == "worker02"


@pytest.mark.parametrize("fault", ["none", "open", "fsync", "directory", "cleanup",
                                   "cold_cleanup", "cold_directory", "missing", "order", "fence",
                                   "evidence", "handoff", "completion_receipt", "completion_failure",
                                   "handoff_type", "contract_type"])
def test_verified_blocked_worker_needs_terminal_publication_and_cleanup(tmp_path, monkeypatch, fault):
    from herdr.scheduler import AuditLog as Journal, DynamicChildScheduler, SchedulerError
    from tests.herdr.test_child_ownership import parent, registry, ownership, proposal, scheduler

    owner = parent()
    graph = scheduler(tmp_path, owner, registry(tmp_path))
    graph.clock = lambda: NOW
    task = graph.delegate_child(owner.task_id, owner.run_token, "one",
                                proposal(owner, ownership(owner), writing=False))
    graph.bind_child_prompt(task.id, "approved")
    host = Host()
    host.outcome = "blocked"
    slots = AdmissionRegistry(tmp_path / "slots.json", FleetAdmission(POLICY, host, 60))
    runtime = _worker_runtime(tmp_path, host, slots, graph)
    row = slots.reserve_on_fleet(graph, runtime.admission, _request(task_id=task.id))
    rec = graph.record_for(task.id)
    with pytest.raises(FleetBlocked, match="fleet_completion_unproven"):
        runtime.run_managed_child(rec.lease, "approved", run_token=rec.run_token,
                                  idempotency_key=rec.idempotency_key)
    assert slots._read() == [row]
    assert graph.bind_execution_session(rec.id, rec.run_token, rec.agent_id, "worker-pane",
                                        "child-" + rec.run_token)
    evidence = [{"answer": "blocked"}]
    digest = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
    receipt, = host.receipts

    def publish(status="blocked"):
        return graph.publish_child_result(rec.id, rec.run_token, rec.agent_id, rec.fencing_token,
                                           rec.idempotency_key, digest, evidence, status=status)

    path = graph.audit_log._path
    original_open, original_fsync = builtins.open, os.fsync

    def full_disk(target, mode="r", *args, **kwargs):
        if target == path and mode == "a":
            raise OSError(errno.ENOSPC, "journal full")
        return original_open(target, mode, *args, **kwargs)

    def interrupt(action):
        journal_synced = False

        def fail_sync(fd):
            nonlocal journal_synced
            info = os.fstat(fd)
            if os.path.samestat(info, path.stat()):
                if fault not in ("directory", "cold_directory"):
                    raise OSError(errno.ENOSPC, "journal full")
                journal_synced = True
            if journal_synced and os.path.samestat(info, path.parent.stat()):
                raise OSError(errno.ENOSPC, "journal full")
            return original_fsync(fd)

        with monkeypatch.context() as m:
            if fault == "open":
                m.setattr(builtins, "open", full_disk)
            else:
                m.setattr(os, "fsync", fail_sync)
            with pytest.raises(OSError, match="journal full"):
                action()

    if fault in ("open", "fsync", "directory"):
        lease = rec.lease
        interrupt(publish)
        assert rec.state.value == "running" and rec.lease is lease and graph._claims[rec.id] is lease
        assert rec.result_status is None and rec.result_handoff is None
        assert not graph.mark_child_cleanup_complete(rec.id)
        with pytest.raises(FleetBlocked, match="fleet_completion_unproven"):
            runtime.finish_fleet_child(row["reservation_id"], receipt)
        assert slots._read() == [row]
        written = [e for e in Journal(path).replay() if e["event"] == "child_result"]
        assert len(written) == (0 if fault == "open" else 1)
        if written:
            with pytest.raises(SchedulerError, match="audit identity conflict"):
                publish("failed")
            # Even an identical visible result cannot be adopted until sync succeeds.
            interrupt(publish)
            assert rec.lease is lease and rec.state.value == "running"
    assert publish()
    with pytest.raises(FleetBlocked, match="central_exit_unproven"):
        runtime.finish_fleet_child(row["reservation_id"], receipt)
    assert slots._read() == [row]
    if fault in ("cleanup", "cold_cleanup", "cold_directory"):
        interrupt(lambda: graph.mark_child_cleanup_complete(rec.id))
        assert not rec.cleanup_complete
        with pytest.raises(FleetBlocked, match="central_exit_unproven"):
            runtime.finish_fleet_child(row["reservation_id"], receipt)
        assert slots._read() == [row]
    if fault in ("cold_cleanup", "cold_directory"):
        # Cleanup is visible to a restarted reader even though its sync failed.
        cold = DynamicChildScheduler(audit_log=Journal(path), ownership_parent=owner,
                                     ownership_registry=graph.ownership_registry)
        cold.replay()
        assert cold.record_for(rec.id).cleanup_complete
        runtime.scheduler = cold
        interrupt(lambda: runtime.finish_fleet_child(row["reservation_id"], receipt))
        assert slots._read() == [row]
    else:
        assert graph.mark_child_cleanup_complete(rec.id)
    if fault in ("missing", "order", "fence", "evidence", "handoff",
                 "completion_receipt", "completion_failure", "handoff_type", "contract_type"):
        saved_journal = path.read_bytes()
        rows = Journal(path).replay()
        cleanup = next(e for e in rows if e["event"] == "child_cleanup_complete")
        if fault == "fence":
            cleanup["fencing_token"] += 1
        elif fault in ("handoff_type", "contract_type"):
            result = next(e for e in rows if e["event"] == "child_result")
            if fault == "handoff_type":
                result["handoff"]["version"] = True
            else:
                result["completion_contract_version"] = float(result["completion_contract_version"])
        elif fault in ("evidence", "handoff", "completion_receipt", "completion_failure"):
            result = next(e for e in rows if e["event"] == "child_result")
            result[fault] = [] if fault == "evidence" else {"incomplete": True}
        else:
            rows.remove(cleanup)
            if fault == "order":
                rows.insert(next(i for i, e in enumerate(rows) if e["event"] == "child_result"), cleanup)
        path.write_text("".join(json.dumps(e) + "\n" for e in rows))
        with pytest.raises(FleetBlocked, match="fleet_terminal_unproven"):
            runtime.finish_fleet_child(row["reservation_id"], receipt)
        assert slots._read() == [row]
        path.write_bytes(saved_journal)
    assert runtime.finish_fleet_child(row["reservation_id"], receipt) is False
    assert not slots._read() and host.launches == [row["reservation_id"]]
    assert rec.state.value == "blocked"
    events = [e["event"] for e in Journal(path).replay()]
    assert events.count("child_result") == events.count("child_cleanup_complete") == 1
    restored = DynamicChildScheduler(audit_log=Journal(path), ownership_parent=owner,
                                     ownership_registry=graph.ownership_registry)
    restored.replay()
    saved = restored.record_for(rec.id)
    assert saved.cleanup_complete and saved.result_status == "blocked"
    assert saved.result_artifact_sha256 == digest and saved.result_handoff == rec.result_handoff


def test_delegated_nonstart_rechecks_cleanup_sync_after_restart(tmp_path, monkeypatch):
    from herdr.scheduler import AuditLog as Journal, DynamicChildScheduler
    from tests.herdr.test_child_ownership import parent, registry, ownership, proposal, scheduler

    owner = parent()
    graph = scheduler(tmp_path, owner, registry(tmp_path))
    graph.clock = lambda: NOW
    task = graph.delegate_child(owner.task_id, owner.run_token, "one",
                                proposal(owner, ownership(owner), writing=False))
    graph.bind_child_prompt(task.id, "approved")
    host = Host()
    slots = AdmissionRegistry(tmp_path / "slots.json", FleetAdmission(POLICY, host, 60))
    runtime = _worker_runtime(tmp_path, host, slots, graph)
    row = slots.reserve_on_fleet(graph, runtime.admission, _request(task_id=task.id))
    rid = row["reservation_id"]
    proof = ("fenced", rid)
    path = graph.audit_log._path
    original_fsync = os.fsync

    def fail_cleanup(fd):
        if (os.path.samestat(os.fstat(fd), path.stat())
                and b'"child_pre_delivery_cleanup_complete"' in path.read_bytes()):
            raise OSError(errno.ENOSPC, "cleanup sync failed")
        return original_fsync(fd)

    with monkeypatch.context() as m:
        m.setattr(os, "fsync", fail_cleanup)
        with pytest.raises(OSError, match="cleanup sync failed"):
            slots.reconcile_unstarted(rid, proof, scheduler=graph)
        assert slots._read() == [row]
        cold = DynamicChildScheduler(audit_log=Journal(path), ownership_parent=owner,
                                     ownership_registry=graph.ownership_registry)
        cold.replay()
        assert cold.record_for(task.id).cleanup_complete
        with pytest.raises(OSError, match="cleanup sync failed"):
            slots.reconcile_unstarted(rid, proof, scheduler=cold)
        assert slots._read() == [row]
    slots.reconcile_unstarted(rid, proof, scheduler=cold)
    assert not slots._read() and not host.launches
    assert sum(e["event"] == "child_pre_delivery_cleanup_complete" for e in Journal(path).replay()) == 1


@pytest.mark.parametrize("target", ["file", "directory"])
def test_admission_log_propagates_sync_failures(tmp_path, monkeypatch, target):
    path = tmp_path / "admission.jsonl"
    log = AuditLog(path)
    original_fsync = os.fsync

    def fail_sync(fd):
        if os.path.samestat(os.fstat(fd), (path if target == "file" else tmp_path).stat()):
            raise OSError(errno.ENOSPC, "audit sync failed")
        return original_fsync(fd)

    with monkeypatch.context() as m:
        m.setattr(os, "fsync", fail_sync)
        with pytest.raises(OSError, match="audit sync failed"):
            log.append({"event": "cancel", "task_id": "one"})
        with pytest.raises(OSError, match="audit sync failed"):
            log.flush(sync_existing=True)
    log.flush(sync_existing=True)
    assert [e["task_id"] for e in log.replay()] == ["one"]


@pytest.mark.parametrize("interrupted", ["none", "before_failure", "before_release"])
def test_verified_late_exit_retires_without_success_or_reissue(ctx, tmp_path, monkeypatch, interrupted):
    host, registry, reserve, clock, sched = ctx
    runtime = _worker_runtime(tmp_path, host, registry, sched)
    host.lose_reply = True
    row = reserve()
    rec = sched.record_for("a")
    with pytest.raises(TimeoutError):
        runtime.run_parallel([rec.lease], {"a": "test"})
    clock[0] = row["lease_until"]
    receipt, = host.receipts
    rid = row["reservation_id"]
    with pytest.raises(FleetBlocked, match="settlement_unproven"):
        runtime.finish_fleet_child(rid, None)
    with pytest.raises(FleetBlocked, match="settlement_unproven"):
        runtime.finish_fleet_child(rid, {**receipt, "result": "unverified"})
    original = rec.lease
    rec.lease = replace(original, fencing_token=original.fencing_token + 1)
    with pytest.raises(FleetBlocked, match="fleet_claim_mismatch"):
        runtime.finish_fleet_child(rid, receipt)
    rec.lease = original
    assert registry._read() == [row] and rec.state.value == "running"
    if interrupted != "none":
        def interrupt(*args):
            raise OSError("interrupted")

        with monkeypatch.context() as m:
            if interrupted == "before_failure":
                m.setattr(sched, "fail", interrupt)
            else:
                m.setattr(registry, "_write", interrupt)
            with pytest.raises(OSError, match="interrupted"):
                runtime.finish_fleet_child(rid, receipt)
        assert registry._read() == [row]
        restored = _scheduler_with_budget(tmp_path, clock=lambda: clock[0])
        restored.replay()
        runtime.scheduler = restored
        # A clock rollback must not revive a durably rejected result.
        clock[0] -= 1
    assert runtime.finish_fleet_child(rid, receipt) is False
    assert not registry._read() and host.launches == [rid]
    assert runtime.scheduler.record_for("a").state.value == "failed"
    events = [e["event"] for e in runtime.scheduler.audit_log.replay()]
    assert events.count("fail") == events.count("fleet_expired_exit") == 1
    assert "complete" not in events


@pytest.mark.parametrize("case", ["completed", "failed", "expired", "never_started"])
def test_registry_retains_hold_when_terminal_journal_write_runs_out_of_space(
        ctx, tmp_path, monkeypatch, case):
    host, registry, reserve, clock, sched = ctx
    runtime = _worker_runtime(tmp_path, host, registry, sched)
    row = reserve()
    rid = row["reservation_id"]
    rec = sched.record_for("a")
    if case != "never_started":
        host.outcome = "failed" if case == "failed" else "completed"
        host.lose_reply = True
        with pytest.raises(TimeoutError):
            runtime.run_parallel([rec.lease], {"a": "test"})
    if case == "expired":
        clock[0] = row["lease_until"]

    def settle():
        if case == "never_started":
            return registry.reconcile_unstarted(rid, ("fenced", rid), scheduler=runtime.scheduler)
        return runtime.finish_fleet_child(rid, host.receipts[0])

    terminal = "done" if case == "completed" else "failed"
    original_open = builtins.open

    def full_disk(path, mode="r", *args, **kwargs):
        if path == sched.audit_log._path and mode == "a" and rec.state.value == terminal:
            assert not sched.audit_log._buffer
            raise OSError(errno.ENOSPC, "journal full")
        return original_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(builtins, "open", full_disk)
        with pytest.raises(OSError, match="journal full"):
            settle()
    assert rec.state.value == terminal and rec.lease is None
    assert not any(e["event"] in ("fail", "complete") for e in sched.audit_log.replay())
    with pytest.raises(FleetBlocked, match="fleet_terminal_unproven"):
        settle()
    assert registry._read() == [row]

    restored = _scheduler_with_budget(tmp_path, clock=lambda: clock[0])
    restored.replay()
    assert restored.record_for("a").state.value == "running"
    runtime.scheduler = restored
    assert settle() is (None if case == "never_started" else case == "completed")
    assert restored.record_for("a").state.value == terminal
    assert not registry._read()
    assert host.launches == ([] if case == "never_started" else [rid])


@pytest.mark.parametrize("change", ["result", "fencing_token", "order"])
def test_recovered_completion_must_follow_handoff_and_match_verified_exit(
        ctx, tmp_path, monkeypatch, change):
    host, registry, reserve, _, sched = ctx
    runtime = _worker_runtime(tmp_path, host, registry, sched)
    row = reserve()

    def interrupt(entries):
        raise OSError("lost removal")

    with monkeypatch.context() as m:
        m.setattr(registry, "_write", interrupt)
        with pytest.raises(OSError, match="lost removal"):
            runtime.run_parallel([sched.record_for("a").lease], {"a": "test"})
    journal = sched.audit_log.replay()
    end = next(e for e in journal if e["event"] == "complete")
    if change == "order":
        journal.remove(end)
        journal.insert(next(i for i, e in enumerate(journal) if e["event"] == "fleet_handoff"), end)
    else:
        end[change] = "other result" if change == "result" else row["fencing_token"] + 1
    sched.audit_log._path.write_text("".join(json.dumps(e) + "\n" for e in journal))
    with pytest.raises(FleetBlocked, match="fleet_terminal_unproven"):
        runtime.finish_fleet_child(row["reservation_id"], host.receipts[0])
    assert registry._read() == [row]
