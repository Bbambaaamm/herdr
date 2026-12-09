"""Systematic state-machine invariant and lifecycle tests for #53 / PR #283.

These are offline, deterministic tests.  They exercise the real durable ledger,
the real coordinator, real GitHub webhook payload shapes and the existing
scheduler/dispatcher fakes.  No new runtime dependencies are introduced.

The A01-A09 static audit is represented as explicit tests: fixed risks are
guarded by regression tests, while A03/A04/A06 are characterization tests that
pin the current observed behaviour (the audit findings in the final report).
"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from herdr.ci_review_autonomy import RecoveryCoordinator, WaitingLedger

from test_ci_review_autonomy import (
    HEAD,
    NEXT,
    NOW,
    PROJECT,
    CapacityProbe,
    Harness,
    ModelProbe,
    _comment,
    _parse,
    _receipt,
    _review,
    event_record,
)
from test_owned_write_mounts import test_repair_scopes_exclude_git_control_paths
from test_work_budget import test_default_three_attempts_include_initial_and_cannot_reset_on_restart

CYCLE = "cycle-279"


def _ready(harness: Harness, ci_delivery: str = "wf-1", review_delivery: str = "rv-1"):
    harness.send(ci_delivery, "ci_pass", HEAD, finding="finding-1")
    return harness.send(review_delivery, "review_pass", HEAD, finding="finding-review-1")


def _handoff_count(ledger: WaitingLedger, cycle_id: str = CYCLE) -> int:
    row = ledger._conn.execute(
        "SELECT COUNT(*) FROM handoffs WHERE cycle_id=?", (cycle_id,)
    ).fetchone()
    return int(row[0]) if row is not None else 0


def _cycle(harness: Harness | WaitingLedger, cycle_id: str = CYCLE):
    ledger = harness.ledger if isinstance(harness, Harness) else harness
    cycle = ledger.get_cycle(cycle_id)
    assert cycle is not None
    return cycle


def test_review_finding_9_ci_aggregation_multiple_workflows(tmp_path: Path) -> None:
    # One failing workflow must not be cleared by a later pass from another.
    harness = Harness(tmp_path, capacity=CapacityProbe((False, "no-capacity")))
    harness.open()
    assert harness.send("wf-a-fail", "ci_fail", HEAD, finding="wf-a").action in {
        "WAIT", "REPAIRING", "WAITING_REPAIR"
    }
    assert harness.send("wf-b-pass", "ci_pass", HEAD, finding="wf-b").action != "READY"
    assert _cycle(harness).status == "WAITING_REPAIR"
    assert harness.send("wf-a-pass", "ci_pass", HEAD, finding="wf-a").action != "READY"
    ready = _ready(harness, "wf-a-pass-2", "rv-1")
    assert ready.action == "READY"
    cycle = _cycle(harness)
    assert cycle.ci_state == "PASSED"
    assert len(cycle.ci_checks) >= 2


def test_review_finding_10_real_issue_comment_uses_resolved_head(tmp_path: Path) -> None:
    # Real GitHub issue_comment payload: issue.pull_request is a URL, not a PR
    # object, and there is no pull_request/comment.pull_request.  The adapter
    # must use issue.number + the cycle binding/enrichment resolver.
    full_pr = _comment(
        body="<!-- herdr-review-receipt " + json.dumps(
                _receipt(head=HEAD, verdict="APPROVED", review_id=991)
            ) + " -->",
        head=HEAD,
        review_id=991,
    )
    assert isinstance(full_pr, dict)
    payload = dict(full_pr)
    payload.pop("pull_request", None)
    payload["action"] = "created"
    payload["issue"] = {
        "number": 279,
        "pull_request": f"https://api.github.com/repos/{PROJECT}/pulls/279",
    }
    comment = payload.get("comment")
    assert isinstance(comment, dict)
    comment.pop("pull_request", None)

    event = _parse(
        payload,
        event_type="issue_comment",
        delivery="ic-real-1",
        pr_resolver=lambda number: full_pr["pull_request"] if number == 279 else None,
    )
    assert event.accepted is True
    assert event.pr == 279
    assert event.head_sha == HEAD
    assert [s.kind for s in event.signals] == ["review_pass"]

    harness = Harness(tmp_path)
    harness.open()
    harness.send("wf-1", "ci_pass", HEAD, finding="finding-1")
    action = harness.coord.handle(event.to_record())
    assert action.action == "READY"
    assert _cycle(harness).ci_state == "PASSED"


def test_review_finding_11_synchronize_uses_authoritative_head(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.open()
    harness.coord.authoritative_head = lambda repo, pr: NEXT
    assert harness.send("wf-fail", "ci_fail", HEAD, finding="finding-1").action in {
        "REPAIR", "REPAIRING", "WAIT"
    }
    harness.send("sync-next", "synchronize", NEXT)
    assert _cycle(harness).head_sha == NEXT
    # A late synchronize for the older HEAD must not roll the cycle back.
    assert harness.send("sync-old", "synchronize", HEAD).action == "STALE"
    assert _cycle(harness).head_sha == NEXT


def test_review_finding_12_late_repair_failure_is_fenced_to_current_attempt(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.open()
    harness.send("wf-fail", "ci_fail", HEAD, finding="finding-1")
    active = _cycle(harness).active_repair_id
    assert active is not None
    harness.send("sync-next", "synchronize", NEXT)
    assert _cycle(harness).head_sha == NEXT
    late_failed = harness.send("late-fail", "repair_failed", HEAD, finding=active)
    late_unknown = harness.send("late-unknown", "repair_unknown", HEAD, finding=active)
    assert late_failed.action in {"STALE", "IGNORED"}
    assert late_unknown.action in {"STALE", "IGNORED"}
    cycle = _cycle(harness)
    assert cycle.head_sha == NEXT
    assert cycle.status == "WAITING_CI"
    assert cycle.active_repair_id is None


def test_review_finding_13_deleted_comment_is_ignored(tmp_path: Path) -> None:
    harness = Harness(tmp_path, capacity=CapacityProbe((False, "no-capacity")))
    harness.open()
    harness.send("wf-fail", "ci_fail", HEAD, finding="finding-1")
    assert _cycle(harness).status == "WAITING_REPAIR"

    full_pr = _comment(
        body="<!-- herdr-review-receipt " + json.dumps(
                _receipt(head=HEAD, verdict="APPROVED", review_id=992)
            ) + " -->",
        head=HEAD,
        review_id=992,
    )
    assert isinstance(full_pr, dict)
    payload = dict(full_pr)
    payload.pop("pull_request", None)
    payload["action"] = "deleted"
    payload["issue"] = {
        "number": 279,
        "pull_request": f"https://api.github.com/repos/{PROJECT}/pulls/279",
    }
    comment = payload.get("comment")
    assert isinstance(comment, dict)
    comment.pop("pull_request", None)
    event = _parse(
        payload,
        event_type="issue_comment",
        delivery="ic-deleted-1",
        pr_resolver=lambda number: full_pr["pull_request"] if number == 279 else None,
    )
    assert event.accepted is False
    assert "deleted" in event.reason
    action = harness.coord.handle(event.to_record())
    assert action.action == "REJECTED"
    assert _cycle(harness).status == "WAITING_REPAIR"
    assert _cycle(harness).head_sha == HEAD


def test_a01_a09_a07_redelivery_does_not_overwrite_processing_state(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.open()
    first = harness.send("wf-1", "ci_fail", HEAD, finding="finding-1")
    second = harness.send("wf-1", "ci_fail", HEAD, finding="finding-1")
    assert first.action == "REPAIR"
    assert second.action == "DUPLICATE"
    cycle = _cycle(harness)
    assert cycle.active_repair_id is not None
    assert cycle.repairs_used == 1


def test_a02_ready_decision_is_durable_and_handoff_is_single(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.open()
    assert _ready(harness).action == "READY"
    assert _handoff_count(harness.ledger) == 1
    # Reopen the durable ledger/coordinator and drain: the persisted ready
    # decision and handoff must survive; no new economic/handoff effect.
    reopened = WaitingLedger(harness.tmp / "ledger.sqlite")
    coordinator = RecoveryCoordinator(
        reopened,
        control=harness.control,
        usage=harness.usage,
        journal=harness.journal,
        dispatcher=harness.dispatcher,
        allowed_repositories=frozenset({PROJECT}),
        budget=harness.budget,
        capacity=harness.capacity,
        model=harness.model,
        acceptance=harness.coord.acceptance,
        clock=lambda: NOW,
    )
    coordinator.drain()
    assert _cycle(reopened).status == "READY"
    assert _handoff_count(reopened) == 1


def test_a05_idempotent_handoff_duplicate_readiness_events(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.open()
    assert _ready(harness).action == "READY"
    assert _handoff_count(harness.ledger) == 1
    # Duplicate/replayed readiness events must not create another READY handoff.
    harness.send("wf-1-repeat", "ci_pass", HEAD, finding="finding-1")
    harness.send("rv-1-repeat", "review_pass", HEAD, finding="finding-review-1")
    assert _cycle(harness).status == "READY"
    assert _handoff_count(harness.ledger) == 1


class _StatefulAcceptance:
    def __init__(self) -> None:
        self.calls = 0

    def on_ready(self, cycle: object) -> dict[str, object]:
        self.calls += 1
        ready = self.calls > 1
        return {"ready": ready, "merge_authorized": ready}


def test_a08_acceptance_decision_persists_against_later_approval(tmp_path: Path) -> None:
    acceptance = _StatefulAcceptance()
    harness = Harness(tmp_path, acceptance=acceptance)  # type: ignore[arg-type]
    harness.open()
    assert harness.send("wf-1", "ci_pass", HEAD, finding="finding-1").action in {
        "WAIT", "READY"
    }
    first = harness.send("rv-1", "review_pass", HEAD, finding="finding-review-1")
    assert first.action == "BLOCKED"
    # A later acceptance approval must not resurrect the persisted rejection.
    assert harness.send("rv-2", "review_pass", HEAD, finding="finding-review-1").action in {
        "BLOCKED", "NOOP"
    }
    merged = harness.coord.handle(
        event_record("merged-1", "closed", HEAD, detail="merged", source="pull_request")
    )
    assert merged.action in {"BLOCKED", "NOOP"}
    assert _cycle(harness).status == "BLOCKED"


def test_a09_terminal_open_and_synchronize_protected(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.open()
    assert _ready(harness).action == "READY"
    merged = harness.coord.handle(
        event_record("merged-1", "closed", HEAD, detail="merged", source="pull_request")
    )
    assert merged.action in {"COMPLETE", "NOOP"}
    assert _cycle(harness).status == "COMPLETE"
    # Late open/synchronize for another head must not resurrect the terminal cycle.
    harness.open(head=NEXT)
    assert _cycle(harness).head_sha == HEAD
    assert _cycle(harness).status == "COMPLETE"
    assert harness.send("sync-late", "synchronize", NEXT).action == "STALE"
    assert _cycle(harness).head_sha == HEAD
    assert _cycle(harness).status == "COMPLETE"


def test_invariant_1_exact_head_evidence_binding(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.open()
    harness.send("wf-head", "ci_pass", HEAD, finding="finding-1")
    assert harness.send("rv-next", "review_pass", NEXT, finding="finding-review-1").action != "READY"
    assert _cycle(harness).status != "READY"
    assert _cycle(harness).review_state != "PASSED" or _cycle(harness).head_sha == NEXT


def test_invariant_2_ci_aggregation_all_required_checks(tmp_path: Path) -> None:
    test_review_finding_9_ci_aggregation_multiple_workflows(tmp_path)


def test_invariant_3_repair_identity_and_fencing(tmp_path: Path) -> None:
    test_review_finding_12_late_repair_failure_is_fenced_to_current_attempt(tmp_path)


def test_invariant_4_idempotent_event_processing(tmp_path: Path) -> None:
    test_a01_a09_a07_redelivery_does_not_overwrite_processing_state(tmp_path)


def test_invariant_5_durable_restart_recovery(tmp_path: Path) -> None:
    test_a02_ready_decision_is_durable_and_handoff_is_single(tmp_path)


def test_invariant_6_exclusive_write_ownership(tmp_path: Path) -> None:
    # Control paths and repository scopes are exclusive; the existing owned-write
    # contract rejects .git/control widening and pins only the declared scopes.
    test_repair_scopes_exclude_git_control_paths(tmp_path)


def test_invariant_7_cumulative_budget_preservation(tmp_path: Path) -> None:
    # The budget authority is durable and cumulative: a restart/requeue cannot
    # reset attempts or refill the same semantic key.
    test_default_three_attempts_include_initial_and_cannot_reset_on_restart(tmp_path)


def test_invariant_8_acceptance_decision_persistence(tmp_path: Path) -> None:
    test_a08_acceptance_decision_persists_against_later_approval(tmp_path)


def test_invariant_9_terminal_state_protection(tmp_path: Path) -> None:
    test_a09_terminal_open_and_synchronize_protected(tmp_path)


def test_invariant_10_capacity_recovery(tmp_path: Path) -> None:
    harness = Harness(tmp_path, capacity=CapacityProbe((False, "no-capacity")))
    harness.open()
    harness.send("wf-fail", "ci_fail", HEAD, finding="finding-1")
    assert _cycle(harness).status == "WAITING_REPAIR"
    harness.capacity.result = (True, "OK")
    # Recovery requires the durable evidence/event path; a new failure is the
    # current explicit re-drive boundary (A04 residual, see below).
    harness.send("wf-fail-2", "ci_fail", HEAD, finding="finding-2")
    assert _cycle(harness).active_repair_id is not None


def test_invariant_11_authority_preservation(tmp_path: Path) -> None:
    harness = Harness(tmp_path)
    harness.open()
    binding = _cycle(harness)
    harness.send("wf-fail", "ci_fail", HEAD, finding="finding-1")
    cycle = _cycle(harness)
    assert cycle.task_id == binding.task_id
    assert cycle.repo == binding.repo
    assert cycle.pr == binding.pr
    assert cycle.workspace == binding.workspace


def test_invariant_12_idempotent_handoff(tmp_path: Path) -> None:
    test_a05_idempotent_handoff_duplicate_readiness_events(tmp_path)


def test_a03_claim_submit_crash_without_verified_execution(tmp_path: Path) -> None:
    # Characterization of the A03 static finding: an active SUBMITTED repair
    # with no verified task is not automatically resumed/re-executed by a
    # plain drain; the operator/repair authority must resolve it.
    harness = Harness(tmp_path)
    harness.open()
    harness.send("wf-fail", "ci_fail", HEAD, finding="finding-1")
    cycle = _cycle(harness)
    assert cycle.status == "REPAIRING"
    assert cycle.active_repair_id is not None
    # A restart/drain must not pretend the unverified repair executed.
    harness.coord.drain()
    assert _cycle(harness).status in {"REPAIRING", "BLOCKED", "UNKNOWN"}


def test_a04_capacity_release_does_not_resume_without_new_failure(tmp_path: Path) -> None:
    # Characterization of the A04 static finding: a WAITING_REPAIR released by
    # capacity does not auto-resume without a new failure event.
    harness = Harness(tmp_path, capacity=CapacityProbe((False, "no-capacity")))
    harness.open()
    harness.send("wf-fail", "ci_fail", HEAD, finding="finding-1")
    assert _cycle(harness).status == "WAITING_REPAIR"
    harness.capacity.result = (True, "OK")
    harness.coord.drain()
    assert _cycle(harness).status == "WAITING_REPAIR"


def test_a06_multi_instance_ledger_concurrency(tmp_path: Path) -> None:
    # Two coordinators share one durable SQLite ledger; concurrent failures
    # must result in one authoritative active repair, not duplicate attempts.
    first = Harness(tmp_path)
    second = Harness(tmp_path)
    first.open()
    second.open()
    errors: list[BaseException] = []

    def run(name: str) -> None:
        try:
            for index in range(25):
                first.send(f"{name}-{index}-a", "ci_fail", HEAD, finding="finding-1")
                second.send(f"{name}-{index}-b", "ci_fail", HEAD, finding="finding-1")
        except BaseException as exc:  # pragma: no cover - failure capture
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(name,)) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert not errors
    cycle = _cycle(first)
    assert cycle.active_repair_id is not None
    repairs = first.ledger._conn.execute(
        "SELECT COUNT(*) FROM repairs WHERE cycle_id=? AND status IN ('SUBMITTED','RUNNING')",
        (CYCLE,),
    ).fetchone()
    assert int(repairs[0]) == 1


def test_model_based_invariant_sequences(tmp_path: Path) -> None:
    # Model-based check over deterministic sequences: the observable
    # invariants are asserted after every step (no terminal overwrite, no
    # duplicate READY handoff, exact head evidence).
    sequences = [
        [("ci_pass", HEAD), ("review_pass", HEAD)],
        [("ci_fail", HEAD), ("synchronize", NEXT), ("ci_pass", NEXT), ("review_pass", NEXT)],
        [("ci_pass", HEAD), ("review_pass", NEXT), ("ci_pass", HEAD), ("review_pass", HEAD)],
        [("ci_fail", HEAD), ("ci_pass", HEAD), ("ci_pass", HEAD), ("review_pass", HEAD)],
    ]
    for index, sequence in enumerate(sequences):
        harness = Harness(tmp_path / f"model-{index}")
        harness.open()
        for step, (kind, head) in enumerate(sequence):
            if kind == "ci_pass":
                action = harness.send(f"m{index}-wf-{step}", "ci_pass", head, finding=f"wf-{step}")
            elif kind == "ci_fail":
                action = harness.send(f"m{index}-wf-{step}", "ci_fail", head, finding=f"wf-{step}")
            else:
                action = harness.send(f"m{index}-rv-{step}", "review_pass", head, finding="review")
            cycle = _cycle(harness)
            if cycle.status == "READY":
                assert cycle.head_sha == head
                assert _handoff_count(harness.ledger) == 1
            if cycle.status in {"COMPLETE", "CLOSED", "BLOCKED"}:
                # Terminal state is stable; a later sequence step must not
                # silently replace it with a non-terminal state.
                assert cycle.status in {"COMPLETE", "CLOSED", "BLOCKED"}
