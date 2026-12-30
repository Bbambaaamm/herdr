"""Durable waiting and bounded repair for CI/review results (#53).

This module adds the missing edge between GitHub results and the existing
#100 admission gate plus the existing scheduler.  It deliberately does not
contain a scheduler, a queue, a model, or a timer:

* :class:`WaitingLedger` is a durable, transactional record of the waiting
  cycle, its HEAD bindings, repair attempts, and delivery IDs.
* :class:`RecoveryCoordinator` is event-driven.  ``handle`` processes one
  validated GitHub event; ``drain`` re-reads non-terminal cycles after a
  restart.  Nothing here wakes on a clock.
* :class:`SchedulerRepairDispatcher` submits a bounded child through the
  existing scheduler/ownership path and verifies the new durable fencing
  token.  It never submits an unverified attempt.

Safety properties implemented here (tests in
``tests/herdr/test_ci_review_autonomy.py``): exact-HEAD binding, delivery-ID
idempotency, semantic dedup through the #100 journal, owner/task binding,
budget/capacity/model probes, one active repair per cycle, a hard repair
ceiling, no second attempt after UNKNOWN, and a READY decision only when CI
and review PASS at the same HEAD.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol, cast

from herdr.admission import AdmissionControl, DenyReason, ResourceUsage
from herdr.child_ownership import ChildOwnership, WriteScope
from herdr.defect_admission import (
    DecisionJournal,
    DefectCategory,
    DefectContext,
    DefectObservation,
    DefectSource,
)
from herdr.defect_event_bridge import propose_defect
from herdr.defect_event_bridge import repair_tools as _writer_tools
from herdr.evidence import digest
from herdr.scheduler import ChildProposal, DenyDecision, DynamicChildScheduler

_SCHEMA = "herdr-ci-review-autonomy-1"
_HEX40 = __import__("re").compile(r"[0-9a-f]{40}\Z")
_TERM = frozenset(
    {"COMPLETE", "CLOSED", "BLOCKED", "HUMAN_GATE", "UNKNOWN", "CANCELED"}
)
# Only explicit, reversible pre-claim resource denials may be reconsidered.
_RESOURCE_WAITS = frozenset({
    DenyReason.GLOBAL_AGENT_LIMIT, DenyReason.PER_REPO_AGENT_LIMIT,
    DenyReason.PER_ISSUE_AGENT_LIMIT, DenyReason.QUEUE_BACKPRESSURE,
    DenyReason.RESOURCE_PRESSURE, DenyReason.CPU_BUDGET, DenyReason.RAM_BUDGET,
})


@dataclass(frozen=True)
class BacklogIssue:
    """A pure backlog record used by the next-issue selector.

    This is a selector, not a scheduler: it does not poll, claim or schedule.
    The caller reads the authoritative backlog once and passes the subset that
    is dependency-ready.  ``completed_numbers`` lets the caller feed the
    cycles already completed by this coordinator.
    """

    number: int
    title: str = ""
    dependencies: tuple[int, ...] = ()
    state: str = "open"
    labels: tuple[str, ...] = ()
    completed: bool = False


def select_next_issue(
    issues: Sequence[BacklogIssue],
    *,
    completed_numbers: Collection[int] = frozenset(),
) -> int | None:
    """Return the lowest-numbered dependency-ready issue, or ``None``.

    An issue is ready when it is open/incomplete, every dependency is present
    in the completed set or marked completed, and the issue itself is not in
    ``completed_numbers``.  The function is pure and side-effect free.
    """
    completed = set(completed_numbers)
    for issue in issues:
        if issue.completed or issue.state.lower() in {"closed", "merged"}:
            # Only explicit completion evidence or explicitly supported
            # terminal states satisfy dependencies.  A non-open but
            # nonterminal state (in_progress/blocked/waiting) does not.
            completed.add(issue.number)
    eligible = [
        issue.number
        for issue in issues
        if not issue.completed
        and issue.state.lower() in {"open", "ready"}
        and issue.number not in completed
        and all(dep in completed for dep in issue.dependencies)
    ]
    return min(eligible) if eligible else None


def _now() -> int:
    return int(time.time())


def _as_int(value: object, default: int = 0) -> int:
    if value is None:
        return default
    return int(cast(Any, value))


def _json_bytes(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()


@dataclass(frozen=True)
class CycleBinding:
    """Binding of one PR to its original durable task and workspace.

    The task ID, budget, attempt ceiling and workspace must come from the
    original lifecycle.  They are not inferred from a webhook.
    """

    task_id: str
    repo: str
    pr: int
    head_sha: str
    workspace: str
    cycle_id: str = ""
    max_repairs: int = 3
    budget_remaining: int | None = None
    parent_role: str = "writer"
    parent_tools: tuple[str, ...] = (
        "read_file",
        "write_file",
        "patch",
        "run_tests",
        "git_diff",
        "search",
    )
    parent_permissions: tuple[str, ...] = ("write",)
    created_at: int = 0


@dataclass(frozen=True)
class Wait:
    wait_id: str
    cycle_id: str
    kind: str
    head_sha: str
    state: str
    event_id: str = ""
    evidence_sha256: str = ""
    updated_at: int = 0


@dataclass(frozen=True)
class RepairRecord:
    repair_id: str
    cycle_id: str
    fingerprint: str
    head_sha: str
    attempt: int
    task_id: str = ""
    fence: int = 0
    status: str = "SUBMITTED"
    submitted_at: int = 0
    takeover_verified: bool = False
    evidence_sha256: str = ""
    updated_at: int = 0


@dataclass(frozen=True)
class Cycle:
    cycle_id: str
    task_id: str
    repo: str
    pr: int
    head_sha: str
    workspace: str
    status: str
    ci_head: str | None
    review_head: str | None
    ci_state: str
    review_state: str
    active_repair_id: str | None
    repairs_used: int
    repeat_count: int
    max_repairs: int
    budget_remaining: int | None
    fence: int
    last_event_id: str
    last_error: str
    created_at: int
    updated_at: int
    closed_at: int | None
    parent_role: str = "writer"
    parent_tools: tuple[str, ...] = ()
    parent_permissions: tuple[str, ...] = ()
    waits: tuple[Wait, ...] = ()
    active_repair: RepairRecord | None = None
    ci_checks: tuple[Mapping[str, object], ...] = ()
    ready_handoff_id: str = ""


@dataclass(frozen=True)
class CycleAction:
    cycle_id: str
    action: str
    reason: str = ""
    repair_id: str | None = None
    cycle: Cycle | None = None


@dataclass(frozen=True)
class RepairPlan:
    cycle_id: str
    issue: str
    fingerprint: str
    head_sha: str
    finding_id: str
    failing_checks: tuple[str, ...]
    evidence_sha256: tuple[str, ...]
    inputs: tuple[Mapping[str, object], ...]
    objective: str


@dataclass(frozen=True)
class RepairHandle:
    repair_id: str
    task_id: str
    fence: int
    attempt: int
    submitted_at: int
    evidence_sha256: str = ""


class RepairSubmitError(RuntimeError):
    pass


class RepairUnverifiedError(RuntimeError):
    pass


class RepairDispatcher(Protocol):
    def submit(
        self,
        cycle: Cycle,
        plan: RepairPlan,
        proposal: Mapping[str, object],
        *,
        repair_id: str | None = None,
    ) -> RepairHandle: ...

    def verify(self, cycle: Cycle, handle: RepairHandle) -> bool: ...


class BudgetProbe(Protocol):
    def check(
        self, cycle: Cycle, fingerprint: str, head_sha: str
    ) -> tuple[bool, str]: ...


class CapacityProbe(Protocol):
    def check(self, cycle: Cycle) -> tuple[bool, str]: ...


class ModelProbe(Protocol):
    def available(self) -> tuple[bool, str]: ...


class AcceptanceHook(Protocol):
    def on_ready(self, cycle: Cycle) -> Mapping[str, object]: ...


class NoopAcceptance:
    """Acceptance is an external gate; this hook never merges or deploys."""

    def on_ready(self, cycle: Cycle) -> Mapping[str, object]:
        return {
            "cycle_id": cycle.cycle_id,
            "head_sha": cycle.head_sha,
            "ready": True,
            "merge_authorized": False,
            "requires_human": True,
            "reason": "acceptance-hook-not-configured",
        }


class _DefaultBudget:
    def check(
        self, cycle: Cycle, fingerprint: str, head_sha: str
    ) -> tuple[bool, str]:
        if cycle.repairs_used >= cycle.max_repairs:
            return False, "repair-ceiling"
        if cycle.budget_remaining is not None and cycle.budget_remaining <= 0:
            return False, "budget-exhausted"
        return True, "ok"


class _DefaultCapacity:
    def check(self, cycle: Cycle) -> tuple[bool, str]:
        return True, "ok"


class _DefaultModel:
    def available(self) -> tuple[bool, str]:
        return True, "ok"


def repair_write_scopes(workspace: str) -> tuple[WriteScope, ...]:
    """Declare finite, deterministic repair scopes excluding control paths.

    The launch validator rejects a repository-root scope because it would
    require mounting ``.git``/herdr control state.  Listing the workspace's
    top-level regular files/directories (excluding control paths) keeps the
    repair writable while leaving every control path outside the ownership
    contract.
    """
    root = Path(workspace)
    try:
        entries = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError as exc:
        raise RepairSubmitError("worktree-unavailable") from exc
    scopes: list[WriteScope] = []
    for entry in entries:
        if entry.name in {".git", ".herdr"} or entry.name.startswith(".herdr-"):
            continue
        if entry.is_symlink():
            continue
        if entry.is_dir():
            kind = "directory"
        elif entry.is_file():
            kind = "file"
        else:
            continue
        scopes.append(WriteScope(kind, entry.name))
    if not scopes:
        raise RepairSubmitError("no-repair-scopes")
    if len(scopes) > 64:
        raise RepairSubmitError("repair-scope-bound")
    return tuple(scopes)


class SchedulerRepairDispatcher:
    """Submit a bounded repair child on the existing scheduler path.

    The child inherits the parent's role/tools/permissions (the scheduler
    enforces no escalation) and receives a finite write scope.  The compact
    finding context is carried in the child objective; no transcript is
    passed.  ``spawn_child`` is the existing admission/execution entry point,
    not a new queue.
    """

    def __init__(
        self,
        scheduler: DynamicChildScheduler,
        *,
        repair_tools: Sequence[str] | None = None,
        repair_permissions: Sequence[str] = ("write",),
        model: str = "laguna",
        fallback_model: str = "longcat",
    ) -> None:
        self.scheduler = scheduler
        self.repair_tools = (
            tuple(repair_tools)
            if repair_tools is not None
            else tuple(sorted(_writer_tools()))
        )
        self.repair_permissions = tuple(repair_permissions)
        self.model = model
        self.fallback_model = fallback_model

    def _objective(self, cycle: Cycle, plan: RepairPlan) -> str:
        checks = ", ".join(plan.failing_checks) or "unknown"
        return (
            "Resolve the exact-head CI/review finding. "
            f"cycle_id={plan.cycle_id} task_id={cycle.task_id} pr={cycle.pr} "
            f"head_sha={plan.head_sha} finding_id={plan.finding_id} "
            f"failing_checks={checks} evidence_sha256={plan.evidence_sha256[0]} "
            "Use only this bounded finding context and the workspace; do not "
            "request or include a prior transcript. Make the smallest fix, run "
            "the repository checks, and leave a new commit. "
            "Report the new HEAD and the checks run."
        )

    def submit(
        self,
        cycle: Cycle,
        plan: RepairPlan,
        proposal: Mapping[str, object],
        *,
        repair_id: str | None = None,
    ) -> RepairHandle:
        del proposal  # admission already happened; this is the execution seam
        parent_tools = set(cycle.parent_tools)
        child_tools = tuple(t for t in self.repair_tools if t in parent_tools)
        if not child_tools:
            raise RepairSubmitError("no-permitted-repair-tools")
        child_permissions = tuple(
            p for p in self.repair_permissions if p in set(cycle.parent_permissions)
        )
        if not child_permissions:
            raise RepairSubmitError("no-permitted-repair-permissions")
        ownership = ChildOwnership(
            write_scope=repair_write_scopes(str(cycle.workspace)),
            decision_scope=(),
            hard_dependencies=(),
            shared_dependencies=(),
            integration_owner=cycle.task_id,
            handoff_ref=f"handoff:{cycle.cycle_id}:{plan.cycle_id[-6:]}",
        )
        child_task = self._objective(cycle, plan)
        # Bind the original worktree by its real identity (path|dev:ino), not
        # a synthetic repo/pr/head string.  A missing workspace is a hard
        # submit failure: the child must not run against an unverified path.
        try:
            workspace_stat = Path(cycle.workspace).stat()
        except OSError as exc:
            raise RepairSubmitError("worktree-identity-unavailable") from exc
        worktree_identity = (
            f"{cycle.workspace}|{workspace_stat.st_dev}:{workspace_stat.st_ino}"
        )
        proposal_obj = ChildProposal(
            parent_role=cycle.parent_role,
            parent_tools=cycle.parent_tools,
            child_role="writer",
            child_tools=child_tools,
            child_task=child_task,
            child_model=self.model,
            child_fallback_model=self.fallback_model,
            parent_permissions=cycle.parent_permissions,
            child_permissions=child_permissions,
            worktree_identity=worktree_identity,
            ownership=ownership,
        )
        node = self.scheduler.spawn_child(cycle.task_id, proposal_obj)
        if isinstance(node, DenyDecision):
            raise RepairSubmitError(f"child-denied:{node.reason.value}")
        try:
            record = self.scheduler.record_for(node.id)
        except KeyError as exc:
            raise RepairSubmitError("child-not-recorded") from exc
        if record.node.id != node.id or record.node.parent_id != cycle.task_id:
            raise RepairSubmitError("child-ownership-mismatch")
        return RepairHandle(
            repair_id=repair_id or plan.cycle_id,
            task_id=node.id,
            fence=_as_int(record.fencing_token, 0),
            attempt=_as_int(getattr(record, "attempt", 0), 0),
            submitted_at=_as_int(getattr(record, "created_at", 0) or _now(), 0),
        )

    def verify(self, cycle: Cycle, handle: RepairHandle) -> bool:
        try:
            record = self.scheduler.record_for(handle.task_id)
        except KeyError:
            return False
        return (
            record.fencing_token == handle.fence
            and record.node.parent_id == cycle.task_id
            and record.state.name.upper() in {"PENDING", "RUNNING"}
        )


def _is_newer_ci_execution(
    existing_run: str,
    existing_attempt: int,
    existing_observed: int,
    new_run: str,
    new_attempt: int,
    new_observed: int,
) -> bool:
    """Return True when a newer CI execution should replace a stored result.

    GitHub workflow reruns keep the run ID and increment ``run_attempt``, so
    the execution key is ``(run_id, run_attempt)``.  A migrated row with no
    execution ID and no observation is bootstrapped by the first
    post-migration event instead of being permanently nonreplaceable.
    Missing IDs fall back to observation time where available; events
    without any identity keep the legacy delivery-order path.
    """
    if not existing_run and not existing_observed:
        return True
    if existing_run and new_run:
        if existing_run.isdigit() and new_run.isdigit():
            old = (int(existing_run), existing_attempt)
            new = (int(new_run), new_attempt)
            if new == old:
                return False
            return new > old
        if (existing_run, existing_attempt) == (new_run, new_attempt):
            return False
        return (new_run, new_attempt) > (existing_run, existing_attempt)
    if existing_run or new_run:
        if existing_observed and new_observed:
            return new_observed > existing_observed
        return False
    return True


class WaitingLedger:
    """Transactional SQLite ledger.  One connection per instance; use a lock.

    A restart reopens the same file.  ``drain`` reads non-terminal rows and
    applies already-delivered events; it does not invent events.
    """

    def __init__(self, path: str | Path, *, clock: Callable[[], int] = _now) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path), timeout=30, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA busy_timeout=10000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> WaitingLedger:  # noqa: PYI034 - runtime context manager returns self
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _init_schema(self) -> None:
        with self._lock, self._conn:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS cycles (
                    cycle_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    repo TEXT NOT NULL,
                    pr INTEGER NOT NULL,
                    head_sha TEXT NOT NULL,
                    head_event_at INTEGER NOT NULL DEFAULT 0,
                    workspace TEXT NOT NULL,
                    status TEXT NOT NULL,
                    ci_head TEXT,
                    review_head TEXT,
                    ci_state TEXT NOT NULL,
                    review_state TEXT NOT NULL,
                    active_repair_id TEXT,
                    repairs_used INTEGER NOT NULL DEFAULT 0,
                    repeat_count INTEGER NOT NULL DEFAULT 0,
                    max_repairs INTEGER NOT NULL DEFAULT 3,
                    budget_remaining INTEGER,
                    fence INTEGER NOT NULL DEFAULT 0,
                    parent_role TEXT NOT NULL DEFAULT 'writer',
                    parent_tools TEXT NOT NULL DEFAULT '[]',
                    parent_permissions TEXT NOT NULL DEFAULT '[]',
                    last_event_id TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL,
                    closed_at INTEGER,
                    UNIQUE(repo, pr, task_id)
                );
                CREATE TABLE IF NOT EXISTS waits (
                    wait_id TEXT PRIMARY KEY,
                    cycle_id TEXT NOT NULL REFERENCES cycles(cycle_id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    head_sha TEXT NOT NULL,
                    state TEXT NOT NULL,
                    event_id TEXT NOT NULL DEFAULT '',
                    evidence_sha256 TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL,
                    UNIQUE(cycle_id, kind, head_sha)
                );
                CREATE TABLE IF NOT EXISTS ci_checks (
                    cycle_id TEXT NOT NULL REFERENCES cycles(cycle_id) ON DELETE CASCADE,
                    head_sha TEXT NOT NULL,
                    finding_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    evidence_sha256 TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL,
                    check_run_id TEXT NOT NULL DEFAULT '',
                    observed_at INTEGER NOT NULL DEFAULT 0,
                    run_attempt INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (cycle_id, head_sha, finding_id)
                );
                CREATE TABLE IF NOT EXISTS review_checks (
                    cycle_id TEXT NOT NULL REFERENCES cycles(cycle_id) ON DELETE CASCADE,
                    head_sha TEXT NOT NULL,
                    finding_id TEXT NOT NULL,
                    state TEXT NOT NULL,
                    evidence_sha256 TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL,
                    check_run_id TEXT NOT NULL DEFAULT '',
                    observed_at INTEGER NOT NULL DEFAULT 0,
                    run_attempt INTEGER NOT NULL DEFAULT 1,
                    PRIMARY KEY (cycle_id, head_sha, finding_id)
                );
                CREATE TABLE IF NOT EXISTS ready_decisions (
                    cycle_id TEXT PRIMARY KEY,
                    head_sha TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    acceptance_json TEXT NOT NULL,
                    handoff_id TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS repairs (
                    repair_id TEXT PRIMARY KEY,
                    cycle_id TEXT NOT NULL REFERENCES cycles(cycle_id) ON DELETE CASCADE,
                    fingerprint TEXT NOT NULL,
                    head_sha TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    task_id TEXT NOT NULL DEFAULT '',
                    fence INTEGER NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,
                    submitted_at INTEGER NOT NULL,
                    takeover_verified INTEGER NOT NULL DEFAULT 0,
                    evidence_sha256 TEXT NOT NULL DEFAULT '',
                    updated_at INTEGER NOT NULL,
                    UNIQUE(cycle_id, fingerprint, head_sha, attempt)
                );
                CREATE TABLE IF NOT EXISTS events (
                    delivery_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    action TEXT NOT NULL DEFAULT '',
                    repository TEXT NOT NULL DEFAULT '',
                    pr INTEGER,
                    head_sha TEXT,
                    event_at INTEGER NOT NULL,
                    received_at INTEGER NOT NULL,
                    cycle_id TEXT REFERENCES cycles(cycle_id),
                    state TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    payload_sha256 TEXT NOT NULL,
                    payload TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS handoffs (
                    handoff_id TEXT PRIMARY KEY,
                    cycle_id TEXT NOT NULL REFERENCES cycles(cycle_id) ON DELETE CASCADE,
                    kind TEXT NOT NULL,
                    head_sha TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    payload TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_cycles_status ON cycles(status);
                CREATE INDEX IF NOT EXISTS idx_waits_cycle ON waits(cycle_id);
                CREATE INDEX IF NOT EXISTS idx_repairs_cycle ON repairs(cycle_id);
                """
            )
            if not any(row["name"] == "head_event_at" for row in
                       self._conn.execute("PRAGMA table_info(cycles)")):
                self._conn.execute(
                    "ALTER TABLE cycles ADD COLUMN head_event_at INTEGER NOT NULL DEFAULT 0"
                )
                self._conn.execute(
                    "UPDATE cycles SET head_event_at=COALESCE((SELECT MAX(event_at) FROM events "
                    "WHERE cycle_id=cycles.cycle_id AND head_sha=cycles.head_sha "
                    "AND event_type='pull_request.synchronize' AND state='PROCESSED'),0)"
                )
            # CI fences by execution identity, not delivery order.  Older
            # ledgers predate the check_run_id/observed_at columns; add them
            # with defaults so existing rows remain readable (unknown
            # execution IDs fall back to the legacy path in record_ci_check).
            ci_columns = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(ci_checks)").fetchall()
            }
            if "check_run_id" not in ci_columns:
                self._conn.execute(
                    "ALTER TABLE ci_checks ADD COLUMN check_run_id TEXT NOT NULL DEFAULT ''"
                )
            if "observed_at" not in ci_columns:
                self._conn.execute(
                    "ALTER TABLE ci_checks ADD COLUMN observed_at INTEGER NOT NULL DEFAULT 0"
                )
            if "run_attempt" not in ci_columns:
                self._conn.execute(
                    "ALTER TABLE ci_checks ADD COLUMN run_attempt INTEGER NOT NULL DEFAULT 1"
                )
            # A delivered failure that never reached admission may be reconsidered.
            # Legacy failures and submitted repairs never acquire this marker.
            for table in ("ci_checks", "review_checks"):
                if not any(row["name"] == "deferred_signal" for row in
                           self._conn.execute(f"PRAGMA table_info({table})")):
                    self._conn.execute(
                        f"ALTER TABLE {table} ADD COLUMN deferred_signal TEXT NOT NULL DEFAULT ''"
                    )
            # Durable replay needs the original event, not only its digest.
            # Older ledgers predate the payload column; new rows are always
            # written with it, and an old RECEIVED row is recovered as UNKNOWN
            # rather than silently lost.
            event_columns = {
                row["name"]
                for row in self._conn.execute("PRAGMA table_info(events)").fetchall()
            }
            if "payload" not in event_columns:
                self._conn.execute(
                    "ALTER TABLE events ADD COLUMN payload TEXT NOT NULL DEFAULT ''"
                )

    # ------------------------------------------------------------------ cycle
    def open_cycle(self, binding: CycleBinding) -> Cycle:
        if not binding.task_id or not binding.repo or binding.pr <= 0:
            raise ValueError("invalid cycle binding")
        if not _HEX40.fullmatch(binding.head_sha):
            raise ValueError("invalid head sha")
        if not binding.workspace:
            raise ValueError("empty workspace")
        if type(binding.created_at) is not int or not 0 <= binding.created_at <= 253402300799:
            raise ValueError("invalid binding timestamp")
        now = self._clock()
        bound_at = binding.created_at or now
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT * FROM cycles WHERE repo=? AND pr=? AND task_id=?",
                (binding.repo, binding.pr, binding.task_id),
            ).fetchone()
            if row is not None:
                cycle = self._cycle_from_row(row)
                if cycle.head_sha == binding.head_sha:
                    return cycle
                # A09: a terminal cycle is not reopened/reset by a late or
                # newer head binding.  The caller must create a new cycle; a
                # terminal COMPLETE/CLOSED/BLOCKED cycle keeps its evidence.
                if cycle.status in _TERM:
                    return cycle
                if bound_at <= (row["head_event_at"] or row["created_at"]):
                    return cycle
                self._reset_locked(cycle, binding.head_sha, now, bound_at=bound_at)
                row = self._conn.execute(
                    "SELECT * FROM cycles WHERE cycle_id=?", (cycle.cycle_id,)
                ).fetchone()
                return self._cycle_from_row(row)
            cycle_id = binding.cycle_id or f"cyc-{_digest([binding.repo, binding.pr, binding.task_id, binding.head_sha])[:24]}"
            self._conn.execute(
                """
                INSERT INTO cycles (
                    cycle_id, task_id, repo, pr, head_sha, workspace, status,
                    ci_head, review_head, ci_state, review_state, active_repair_id,
                    repairs_used, repeat_count, max_repairs, budget_remaining, fence,
                    parent_role, parent_tools, parent_permissions, last_event_id,
                    last_error, created_at, updated_at, closed_at, head_event_at
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                (
                    cycle_id,
                    binding.task_id,
                    binding.repo,
                    binding.pr,
                    binding.head_sha,
                    binding.workspace,
                    "WAITING_CI",
                    None,
                    None,
                    "PENDING",
                    "PENDING",
                    None,
                    0,
                    0,
                    binding.max_repairs,
                    binding.budget_remaining,
                    0,
                    binding.parent_role,
                    _json(list(binding.parent_tools)),
                    _json(list(binding.parent_permissions)),
                    "",
                    "",
                    now,
                    now,
                    None,
                    bound_at,
                ),
            )
            self._conn.executemany(
                "INSERT INTO waits (wait_id, cycle_id, kind, head_sha, state, updated_at) "
                "VALUES (?,?,?,?, 'WAITING', ?)",
                [
                    (
                        f"wait-{cycle_id}-CI-{binding.head_sha}",
                        cycle_id,
                        "CI",
                        binding.head_sha,
                        now,
                    ),
                    (
                        f"wait-{cycle_id}-REVIEW-{binding.head_sha}",
                        cycle_id,
                        "REVIEW",
                        binding.head_sha,
                        now,
                    ),
                ],
            )
        return self.get_cycle(cycle_id)  # type: ignore[return-value]

    def get_cycle(self, cycle_id: str) -> Cycle | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM cycles WHERE cycle_id=?", (cycle_id,)
            ).fetchone()
            return self._cycle_from_row(row) if row is not None else None

    def get_cycle_for_pr(self, repo: str, pr: int) -> Cycle | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM cycles WHERE repo=? AND pr=? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (repo, pr),
            ).fetchone()
            return self._cycle_from_row(row) if row is not None else None

    def iter_cycles(self, statuses: Sequence[str] | None = None) -> list[Cycle]:
        if statuses is None:
            statuses = ("WAITING_CI", "WAITING_REVIEW", "WAITING_REPAIR", "REPAIRING", "VERIFYING")
        marks = ",".join("?" for _ in statuses)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM cycles WHERE status IN ({marks}) ORDER BY created_at, cycle_id",
                statuses,
            ).fetchall()
            return [self._cycle_from_row(row) for row in rows]

    def _cycle_from_row(self, row: sqlite3.Row) -> Cycle:
        data = dict(row)
        data.pop("head_event_at", None)  # internal ordering fence only
        parent_tools = tuple(json.loads(data.pop("parent_tools") or "[]"))
        parent_permissions = tuple(json.loads(data.pop("parent_permissions") or "[]"))
        waits = tuple(
            Wait(**dict(w))
            for w in self._conn.execute(
                "SELECT * FROM waits WHERE cycle_id=? ORDER BY kind, head_sha",
                (data["cycle_id"],),
            )
        )
        active = None
        if data.get("active_repair_id"):
            active = _repair_from_row(
                self._conn.execute(
                    "SELECT * FROM repairs WHERE repair_id=?",
                    (data["active_repair_id"],),
                ).fetchone()
            ) if self._conn.execute(
                "SELECT 1 FROM repairs WHERE repair_id=?",
                (data["active_repair_id"],),
            ).fetchone() else None
        checks = tuple(
            dict(row)
            for row in self._conn.execute(
                "SELECT * FROM ci_checks WHERE cycle_id=? ORDER BY head_sha, finding_id",
                (data["cycle_id"],),
            )
        )
        ready = self._conn.execute(
            "SELECT * FROM ready_decisions WHERE cycle_id=?", (data["cycle_id"],)
        ).fetchone()
        ready_handoff_id = str(ready["handoff_id"]) if ready is not None else ""
        return Cycle(
            **data,
            parent_tools=parent_tools,
            parent_permissions=parent_permissions,
            waits=waits,
            active_repair=active,
            ci_checks=checks,
            ready_handoff_id=ready_handoff_id,
        )

    def _reset_locked(self, cycle: Cycle, new_head: str, now: int, *,
                      bound_at: int | None = None) -> None:
        if cycle.active_repair is not None and cycle.active_repair.status in {"SUBMITTED", "RUNNING"}:
            self._conn.execute(
                "UPDATE repairs SET status='SUPERSEDED', updated_at=? WHERE repair_id=?",
                (now, cycle.active_repair.repair_id),
            )
        self._conn.execute(
            "UPDATE cycles SET head_sha=?, status='WAITING_CI', ci_head=NULL, "
            "review_head=NULL, ci_state='PENDING', review_state='PENDING', "
            "active_repair_id=NULL, last_error='', repeat_count=0, updated_at=?, "
            "head_event_at=MAX(head_event_at,?) "
            "WHERE cycle_id=?",
            (new_head, now, now if bound_at is None else bound_at, cycle.cycle_id),
        )
        self._conn.execute(
            "UPDATE waits SET state='STALE', updated_at=? WHERE cycle_id=? AND head_sha<>?",
            (now, cycle.cycle_id, new_head),
        )
        self._conn.execute(
            "DELETE FROM ci_checks WHERE cycle_id=? AND head_sha<>?",
            (cycle.cycle_id, new_head),
        )
        self._conn.execute(
            "DELETE FROM review_checks WHERE cycle_id=? AND head_sha<>?",
            (cycle.cycle_id, new_head),
        )
        self._conn.execute(
            "DELETE FROM ready_decisions WHERE cycle_id=? AND head_sha<>?",
            (cycle.cycle_id, new_head),
        )
        for kind in ("CI", "REVIEW"):
            self._conn.execute(
                "INSERT OR IGNORE INTO waits (wait_id, cycle_id, kind, head_sha, state, updated_at) "
                "VALUES (?,?,?,?, 'WAITING', ?)",
                (f"wait-{cycle.cycle_id}-{kind}-{new_head}", cycle.cycle_id, kind, new_head, now),
            )

    def reset_for_head(self, cycle_id: str, new_head: str) -> None:
        """Bind the cycle to a new exact HEAD (for example synchronize)."""
        now = self._clock()
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT * FROM cycles WHERE cycle_id=?", (cycle_id,)
            ).fetchone()
            if row is None:
                raise KeyError(cycle_id)
            cycle = self._cycle_from_row(row)
            # A09: terminal cycles are terminal; a late synchronize/open for
            # a different head must not overwrite the terminal evidence.
            if cycle.status in _TERM:
                return
            self._reset_locked(cycle, new_head, now)

    def synchronize_head(self, cycle: Cycle, new_head: str, event_at: int, *,
                         authoritative: bool) -> bool:
        """Fence webhook transitions by the PR update time, never delivery order."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT * FROM cycles WHERE cycle_id=?", (cycle.cycle_id,)
            ).fetchone()
            if (row is None or row["status"] in _TERM or row["head_sha"] != cycle.head_sha
                    or not _HEX40.fullmatch(new_head)
                    or (not authoritative and event_at <= (row["head_event_at"] or row["created_at"]))):
                return False
            if new_head != cycle.head_sha:
                # Supersede an active repair only in this same transaction.
                self._reset_locked(self._cycle_from_row(row), new_head, self._clock(), bound_at=event_at)
            else:
                self._conn.execute(
                    "UPDATE cycles SET head_event_at=MAX(head_event_at,?) WHERE cycle_id=?",
                    (event_at, cycle.cycle_id),
                )
            return True

    def _event_seen(self, delivery_id: str) -> bool:
        with self._lock:
            return self._conn.execute(
                "SELECT 1 FROM events WHERE delivery_id=?", (delivery_id,)
            ).fetchone() is not None

    # ---------------------------------------------------------------- events
    def record_event(
        self,
        event: Mapping[str, object],
        *,
        cycle_id: str | None,
        state: str,
        reason: str = "",
    ) -> str:
        delivery = event["delivery_id"]
        if not isinstance(delivery, str) or not delivery:
            raise ValueError("delivery_id required")
        payload_sha = _digest(
            [
                str(event.get("event_type", "")),
                str(event.get("action", "")),
                str(event.get("repository", "")),
                "" if event.get("pr") is None else str(event["pr"]),
                "" if event.get("head_sha") is None else str(event["head_sha"]),
                str(event.get("event_at", "")),
                str(event.get("received_at", "")),
            ]
        )
        event_payload = json.dumps(dict(event), sort_keys=True, default=str)
        with self._lock, self._conn:
            try:
                self._conn.execute(
                    "INSERT INTO events (delivery_id, event_type, action, repository, pr, "
                    "head_sha, event_at, received_at, cycle_id, state, reason, "
                    "payload_sha256, payload) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        delivery,
                        str(event.get("event_type", "")),
                        str(event.get("action", "")),
                        str(event.get("repository", "")),
                        None if event.get("pr") is None else _as_int(event["pr"], 0),
                        None if event.get("head_sha") is None else str(event["head_sha"]),
                        _as_int(event.get("event_at", 0), 0),
                        _as_int(event.get("received_at", 0), 0),
                        cycle_id,
                        state,
                        reason,
                        payload_sha,
                        event_payload,
                    ),
                )
                return "INSERTED"
            except sqlite3.IntegrityError:
                return "DUPLICATE"

    def finalize_event(
        self, delivery_id: str, state: str, reason: str = ""
    ) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE events SET state=?, reason=? WHERE delivery_id=?",
                (state, reason, delivery_id),
            )

    def iter_events(self, states: Sequence[str]) -> list[dict[str, object]]:
        if not states:
            return []
        marks = ",".join("?" for _ in states)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM events WHERE state IN ({marks}) "
                "ORDER BY received_at, delivery_id",
                tuple(states),
            ).fetchall()
        return [dict(row) for row in rows]

    # ----------------------------------------------------------------- waits
    def _can_record(self, cycle_id: str, head_sha: str) -> bool:
        """Called under the write lock so a late result cannot rewrite a closed cycle."""
        row = self._conn.execute(
            "SELECT status FROM cycles WHERE cycle_id=? AND head_sha=?", (cycle_id, head_sha),
        ).fetchone()
        return row is not None and row["status"] not in _TERM

    def mark_wait(
        self,
        cycle_id: str,
        kind: str,
        head_sha: str,
        state: str,
        *,
        event_id: str = "",
        evidence_sha256: str = "",
    ) -> None:
        now = self._clock()
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            current = self._conn.execute(
                "SELECT head_sha, status FROM cycles WHERE cycle_id=?", (cycle_id,)
            ).fetchone()
            if current is None or current["status"] in _TERM:
                return
            if state == "STALE" and current["head_sha"] == head_sha:
                return
            if state != "STALE" and current["head_sha"] != head_sha:
                # The head changed between interpreting the event and recording the wait.
                return
            self._conn.execute(
                "INSERT INTO waits (wait_id, cycle_id, kind, head_sha, state, event_id, "
                "evidence_sha256, updated_at) VALUES (?,?,?,?,?,?,?,?) "
                "ON CONFLICT(cycle_id, kind, head_sha) DO UPDATE SET "
                "state=excluded.state, event_id=COALESCE(NULLIF(excluded.event_id,''), waits.event_id), "
                "evidence_sha256=COALESCE(NULLIF(excluded.evidence_sha256,''), waits.evidence_sha256), "
                "updated_at=excluded.updated_at",
                (
                    f"wait-{cycle_id}-{kind}-{head_sha}",
                    cycle_id,
                    kind,
                    head_sha,
                    state,
                    event_id,
                    evidence_sha256,
                    now,
                ),
            )
            if state == "STALE":
                return
            if kind == "CI":
                failed = self._conn.execute(
                    "SELECT 1 FROM ci_checks WHERE cycle_id=? AND head_sha=? AND state='FAILED' LIMIT 1",
                    (cycle_id, head_sha),
                ).fetchone()
                passed = self._conn.execute(
                    "SELECT 1 FROM ci_checks WHERE cycle_id=? AND head_sha=? AND state='PASSED' LIMIT 1",
                    (cycle_id, head_sha),
                ).fetchone()
                aggregate = "FAILED" if failed is not None else ("PASSED" if passed is not None else "PENDING")
                self._conn.execute(
                    "UPDATE waits SET state=? WHERE cycle_id=? AND kind='CI' AND head_sha=?",
                    (aggregate, cycle_id, head_sha),
                )
                self._conn.execute(
                    "UPDATE cycles SET ci_state=?, ci_head=?, last_event_id=?, updated_at=? "
                    "WHERE cycle_id=?",
                    (aggregate, head_sha, event_id, now, cycle_id),
                )
            elif kind == "REVIEW":
                # A different coordinator can commit a later review between
                # record_review_check and this wait update.
                latest = self._latest_review(cycle_id, head_sha)
                if latest is not None:
                    state = latest["state"]
                    self._conn.execute(
                        "UPDATE waits SET state=? WHERE cycle_id=? AND kind='REVIEW' AND head_sha=?",
                        (state, cycle_id, head_sha),
                    )
                self._conn.execute(
                    "UPDATE cycles SET review_state=?, review_head=?, last_event_id=?, updated_at=? "
                    "WHERE cycle_id=?",
                    (state, head_sha, event_id, now, cycle_id),
                )

    def record_ci_check(
        self,
        cycle_id: str,
        *,
        head_sha: str,
        finding_id: str,
        state: str,
        evidence_sha256: str = "",
        check_run_id: str = "",
        observed_at: int = 0,
        run_attempt: int = 1,
        aggregate_suite: bool = False,
    ) -> bool:
        """Durable per-workflow/check result for the current HEAD.

        A newer execution (higher ``(check_run_id, run_attempt)``) may
        replace an older result.  An older execution arriving late must not
        overwrite a newer failure, because that could publish READY for a
        HEAD whose newest CI still failed.  A migrated row with no
        execution ID/observation is bootstrapped by the first post-
        migration event.  Events without an execution ID keep the legacy
        delivery-order path (the live CI adapter always supplies one).
        """
        now = self._clock()
        with self._lock, self._conn:
            # The Python lock is per ledger instance. Fence the read and
            # upsert together across coordinators, as for review decisions.
            self._conn.execute("BEGIN IMMEDIATE")
            if not self._can_record(cycle_id, head_sha):
                return False
            existing = self._conn.execute(
                "SELECT check_run_id, observed_at, run_attempt, state FROM ci_checks "
                "WHERE cycle_id=? AND head_sha=? AND finding_id=?",
                (cycle_id, head_sha, finding_id),
            ).fetchone()
            if aggregate_suite and existing is not None and existing["check_run_id"] == check_run_id:
                # A GitHub suite may finish again with the same ID and no
                # run_attempt. An ambiguous same-second result cannot clear a failure.
                if observed_at < existing["observed_at"] or (
                    observed_at == existing["observed_at"]
                    and (state != "FAILED" or existing["state"] == "FAILED")
                ):
                    return False
            elif existing is not None and not _is_newer_ci_execution(
                str(existing["check_run_id"] or ""),
                int(existing["run_attempt"] or 1),
                int(existing["observed_at"] or 0),
                check_run_id,
                max(1, run_attempt),
                observed_at,
            ):
                return False
            self._conn.execute(
                "INSERT INTO ci_checks (cycle_id, head_sha, finding_id, state, "
                "evidence_sha256, updated_at, check_run_id, observed_at, run_attempt) "
                "VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(cycle_id, head_sha, finding_id) DO UPDATE SET "
                "state=excluded.state, evidence_sha256=excluded.evidence_sha256, "
                "updated_at=excluded.updated_at, "
                "check_run_id=excluded.check_run_id, observed_at=excluded.observed_at, "
                "run_attempt=excluded.run_attempt, deferred_signal=''",
                (
                    cycle_id,
                    head_sha,
                    finding_id,
                    state,
                    evidence_sha256,
                    now,
                    check_run_id,
                    observed_at,
                    max(1, run_attempt),
                ),
            )
            failed = self._conn.execute(
                "SELECT 1 FROM ci_checks WHERE cycle_id=? AND head_sha=? AND state='FAILED' LIMIT 1",
                (cycle_id, head_sha),
            ).fetchone()
            passed = self._conn.execute(
                "SELECT 1 FROM ci_checks WHERE cycle_id=? AND head_sha=? AND state='PASSED' LIMIT 1",
                (cycle_id, head_sha),
            ).fetchone()
            aggregate = "FAILED" if failed is not None else ("PASSED" if passed is not None else "PENDING")
            self._conn.execute(
                "UPDATE cycles SET ci_state=?, ci_head=?, updated_at=? "
                "WHERE cycle_id=? AND head_sha=?",
                (aggregate, head_sha, now, cycle_id, head_sha),
            )
            return True

    def _latest_review(self, cycle_id: str, head_sha: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM review_checks WHERE cycle_id=? AND head_sha=? "
            "ORDER BY observed_at DESC, CAST(check_run_id AS INTEGER) DESC, run_attempt DESC, updated_at DESC, "
            "rowid DESC LIMIT 1", (cycle_id, head_sha),
        ).fetchone()

    def current_review_failure(self, cycle_id: str, head_sha: str, finding_id: str,
                               run_id: str, attempt: int) -> bool:
        with self._lock:
            row = self._latest_review(cycle_id, head_sha)
            return (row is not None and row["state"] == "FAILED"
                    and row["finding_id"] == finding_id and row["check_run_id"] == run_id
                    and row["run_attempt"] == attempt)

    def record_review_check(
        self,
        cycle_id: str,
        *,
        head_sha: str,
        finding_id: str,
        state: str,
        evidence_sha256: str = "",
        check_run_id: str = "",
        observed_at: int = 0,
        run_attempt: int = 1,
    ) -> bool:
        """Durable per-review decision, fenced by review execution identity.

        A pending review can receive its ID before another review is submitted.
        Use the submission time first and the execution identity to break ties.
        """
        now = self._clock()
        with self._lock, self._conn:
            # Native review findings include the review ID in their key.
            # Compare decisions across the HEAD before any wait or side effect.
            self._conn.execute("BEGIN IMMEDIATE")
            if not self._can_record(cycle_id, head_sha):
                return False
            existing = self._latest_review(cycle_id, head_sha)
            if existing is not None:
                previous_id = existing["check_run_id"]
                previous_time = existing["observed_at"]
                if previous_id and not check_run_id:
                    return False
                if observed_at < previous_time:
                    return False
                if (observed_at == previous_time or check_run_id == previous_id) and not _is_newer_ci_execution(
                    previous_id, existing["run_attempt"], previous_time,
                    check_run_id, max(1, run_attempt), observed_at,
                ):
                    return False
            self._conn.execute(
                "INSERT INTO review_checks (cycle_id, head_sha, finding_id, state, "
                "evidence_sha256, updated_at, check_run_id, observed_at, run_attempt) "
                "VALUES (?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(cycle_id, head_sha, finding_id) DO UPDATE SET "
                "state=excluded.state, evidence_sha256=excluded.evidence_sha256, "
                "updated_at=excluded.updated_at, "
                "check_run_id=excluded.check_run_id, observed_at=excluded.observed_at, "
                "run_attempt=excluded.run_attempt, deferred_signal=''",
                (
                    cycle_id,
                    head_sha,
                    finding_id,
                    state,
                    evidence_sha256,
                    now,
                    check_run_id,
                    observed_at,
                    max(1, run_attempt),
                ),
            )
            latest = self._latest_review(cycle_id, head_sha)
            if latest is not None:
                self._conn.execute(
                    "UPDATE cycles SET review_state=?, review_head=? "
                    "WHERE cycle_id=? AND head_sha=?",
                    (latest["state"], latest["head_sha"], cycle_id, head_sha),
                )
            return True

    def commit_ready(
        self,
        cycle_id: str,
        head_sha: str,
        decision: str,
        acceptance_json: str,
        handoff_id: str,
        *,
        rejection_reason: str = "acceptance-rejected-persisted",
    ) -> Cycle:
        """Persist an exact-head acceptance or rejection and its status atomically."""
        now = self._clock()
        with self._lock, self._conn:
            # Acquire the write lock before revalidating so a newer CI/review
            # event cannot invalidate readiness between the check and the
            # READY/handoff update (and before it can claim a repair).
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                current = self._conn.execute(
                    "SELECT status, ci_state, review_state, ci_head, review_head, "
                    "active_repair_id FROM cycles WHERE cycle_id=? AND head_sha=?",
                    (cycle_id, head_sha),
                ).fetchone()
                if current is None:
                    self._conn.rollback()
                    moved = self.get_cycle(cycle_id)
                    if moved is not None:
                        return moved
                    raise RuntimeError(f"cycle {cycle_id} vanished during ready commit")
                if (
                    current["active_repair_id"] not in (None, "")
                    or current["status"] in _TERM
                    or current["ci_state"] != "PASSED"
                    or current["review_state"] != "PASSED"
                    or current["ci_head"] != head_sha
                    or current["review_head"] != head_sha
                ):
                    self._conn.rollback()
                    stale = self.get_cycle(cycle_id)
                    if stale is None:
                        raise RuntimeError(f"cycle {cycle_id} vanished during ready commit")
                    return stale
                failed = self._conn.execute(
                    "SELECT 1 FROM ci_checks WHERE cycle_id=? AND head_sha=? "
                    "AND state='FAILED' LIMIT 1",
                    (cycle_id, head_sha),
                ).fetchone()
                latest_review = self._latest_review(cycle_id, head_sha)
                if failed is not None or (
                    latest_review is not None
                    and (
                        latest_review["state"] != "PASSED"
                        or latest_review["head_sha"] != head_sha
                    )
                ):
                    self._conn.rollback()
                    stale = self.get_cycle(cycle_id)
                    if stale is None:
                        raise RuntimeError(f"cycle {cycle_id} vanished during ready commit")
                    return stale
                existing = self._conn.execute(
                    "SELECT * FROM ready_decisions WHERE cycle_id=?",
                    (cycle_id,),
                ).fetchone()
                if decision != "ACCEPTED" or (existing and existing["decision"] != "ACCEPTED"):
                    # An acceptance callback can finish after a push or a close.
                    # Use the same fences as for a successful decision, and never
                    # generate a READY handoff for a persisted refusal.
                    self._conn.execute(
                        "INSERT OR IGNORE INTO ready_decisions "
                        "(cycle_id, head_sha, decision, acceptance_json, handoff_id, created_at) "
                        "VALUES (?,?,'REJECTED',?,'',?)",
                        (cycle_id, head_sha, acceptance_json, now),
                    )
                    self._conn.execute(
                        "UPDATE cycles SET status='BLOCKED', last_error=?, updated_at=? "
                        "WHERE cycle_id=? AND head_sha=?",
                        (rejection_reason[:500], now, cycle_id, head_sha),
                    )
                    refused = self.get_cycle(cycle_id)
                    if refused is None:
                        raise RuntimeError(f"cycle {cycle_id} vanished during rejection")
                    return refused
                if existing is not None:
                    if str(existing["head_sha"]) != head_sha:
                        self._conn.rollback()
                        raise RuntimeError("ready decision is bound to a different head")
                    if current["status"] != "READY":
                        # A newer failure can move an accepted head to
                        # WAITING_REPAIR (e.g. repair capacity was
                        # unavailable).  Once the current evidence passes
                        # again, restore durable READY in this same
                        # transaction instead of returning a stale status.
                        self._conn.execute(
                            "UPDATE cycles SET status='READY', active_repair_id=NULL, "
                            "updated_at=? WHERE cycle_id=? AND head_sha=?",
                            (now, cycle_id, head_sha),
                        )
                    handoff_id = str(existing["handoff_id"] or "")
                    if handoff_id:
                        handoff = self._conn.execute(
                            "SELECT 1 FROM handoffs WHERE handoff_id=?",
                            (handoff_id,),
                        ).fetchone()
                        if handoff is None:
                            self._conn.execute(
                                "INSERT OR IGNORE INTO handoffs "
                                "(handoff_id, cycle_id, kind, head_sha, created_at, payload) "
                                "VALUES (?,?,?,?,?,?)",
                                (handoff_id, cycle_id, "READY", head_sha,
                                 str(existing["created_at"] or now),
                                 str(existing["acceptance_json"] or "")),
                            )
                    fresh_cycle = self.get_cycle(cycle_id)
                    if fresh_cycle is None:
                        self._conn.rollback()
                        raise RuntimeError(f"cycle {cycle_id} vanished during ready commit")
                    self._conn.commit()
                    return fresh_cycle
                self._conn.execute(
                    "INSERT INTO ready_decisions "
                    "(cycle_id, head_sha, decision, acceptance_json, handoff_id, created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (cycle_id, head_sha, decision, acceptance_json, handoff_id, now),
                )
                self._conn.execute(
                    "UPDATE cycles SET status='READY', active_repair_id=NULL, updated_at=? "
                    "WHERE cycle_id=? AND head_sha=?",
                    (now, cycle_id, head_sha),
                )
                self._conn.execute(
                    "INSERT OR IGNORE INTO handoffs (handoff_id, cycle_id, kind, head_sha, "
                    "created_at, payload) VALUES (?,?,?,?,?,?)",
                    (handoff_id, cycle_id, "READY", head_sha, now, acceptance_json),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        fresh = self.get_cycle(cycle_id)
        if fresh is None:
            raise RuntimeError(f"cycle {cycle_id} vanished during ready commit")
        return fresh

    def get_ready_decision(self, cycle_id: str, head_sha: str) -> Mapping[str, object] | None:
        row = self._conn.execute(
            "SELECT * FROM ready_decisions WHERE cycle_id=? AND head_sha=?",
            (cycle_id, head_sha),
        ).fetchone()
        return dict(row) if row is not None else None

    def record_ready_decision(
        self,
        cycle_id: str,
        head_sha: str,
        decision: str,
        acceptance_json: str,
        handoff_id: str,
    ) -> None:
        """Persist the first acceptance decision for a cycle/head (fail-closed)."""
        now = self._clock()
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO ready_decisions "
                "(cycle_id, head_sha, decision, acceptance_json, handoff_id, created_at) "
                "VALUES (?,?,?,?,?,?) ON CONFLICT(cycle_id) DO NOTHING",
                (cycle_id, head_sha, decision, acceptance_json, handoff_id, now),
            )

    def set_status(self, cycle_id: str, status: str, *, reason: str = "") -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE cycles SET status=?, last_error=?, updated_at=? WHERE cycle_id=?",
                (status, reason, self._clock(), cycle_id),
            )

    def record_handoff(
        self,
        cycle_id: str,
        kind: str,
        head_sha: str,
        payload: Mapping[str, object],
    ) -> str:
        handoff_id = f"ho-{self._clock()}-{digest([cycle_id, kind, head_sha])[:16]}"
        self._conn.execute(
            "INSERT INTO handoffs (handoff_id, cycle_id, kind, head_sha, created_at, payload) "
            "VALUES (?,?,?,?,?,?)",
            (
                handoff_id,
                cycle_id,
                kind,
                head_sha,
                self._clock(),
                json.dumps(dict(payload), sort_keys=True, default=str),
            ),
        )
        return handoff_id

    def mark_unknown(self, cycle: Cycle, reason: str) -> None:
        """An exception belongs to the snapshot being processed, not its successor."""
        if cycle.status in _TERM:
            return
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE cycles SET status='UNKNOWN', last_error=?, updated_at=? "
                "WHERE cycle_id=? AND head_sha=? AND status=? AND repairs_used=? "
                "AND active_repair_id IS ?",
                (reason[:500], self._clock(), cycle.cycle_id, cycle.head_sha, cycle.status,
                 cycle.repairs_used, cycle.active_repair_id),
            )

    def mark_blocked(self, cycle_id: str, reason: str) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE cycles SET status='BLOCKED', last_error=?, updated_at=? "
                "WHERE cycle_id=?",
                (reason[:500], self._clock(), cycle_id),
            )

    def block_deferred(self, cycle: Cycle, signal: _Signal, source: str, reason: str) -> bool:
        return self.block_unclaimed(cycle, signal, source, reason, deferred=True)

    def block_unclaimed(self, cycle: Cycle, signal: _Signal, source: str, reason: str,
                        *, deferred: bool) -> bool:
        """Fence a denial from either the initial probes or a resumed failure."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            if cycle.status in _TERM or cycle.active_repair_id is not None:
                return False
            if deferred and (cycle.status != "WAITING_REPAIR"
                             or self.deferred_failure(cycle) != (signal, source)):
                return False
            if source == "REVIEW" and not self.current_review_failure(
                cycle.cycle_id, cycle.head_sha, signal.finding_id, signal.check_run_id, signal.run_attempt
            ):
                return False
            table = "review_checks" if source == "REVIEW" else "ci_checks"
            result = self._conn.execute(
                "UPDATE cycles SET status='BLOCKED', last_error=?, updated_at=? "
                "WHERE cycle_id=? AND head_sha=? AND status=? AND active_repair_id IS NULL "
                "AND repairs_used=? AND EXISTS ("
                f"SELECT 1 FROM {table} WHERE cycle_id=cycles.cycle_id AND head_sha=cycles.head_sha "
                "AND state='FAILED' AND finding_id=? AND check_run_id=? AND run_attempt=? "
                "AND deferred_signal=? AND evidence_sha256=?)",
                (reason[:500], self._clock(), cycle.cycle_id, cycle.head_sha, cycle.status,
                 cycle.repairs_used, signal.finding_id, signal.check_run_id, signal.run_attempt,
                 _json(asdict(signal)) if deferred else "", "".join(signal.evidence_sha256)),
            )
            return result.rowcount == 1

    def commit_closure(self, cycle: Cycle, head_sha: str, *, merged: bool) -> CycleAction:
        """Check the current evidence and close the same cycle under one write lock."""
        key = cycle.cycle_id
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            current = self.get_cycle(key)
            if current is None or current.head_sha != cycle.head_sha:
                return CycleAction(key, "STALE", "head-moved", cycle=current)
            if current.status in _TERM:
                if merged and current.status in {"BLOCKED", "UNKNOWN", "HUMAN_GATE"}:
                    return CycleAction(key, "BLOCKED", current.last_error or "merged-while-blocked",
                                       cycle=current)
                return CycleAction(key, "NOOP", "terminal", cycle=current)
            # A peer may have made this same attempt ready or deferred it
            # while the close event was being read. Consume that event against
            # current evidence, without carrying it across a repair boundary.
            if (current.repairs_used != cycle.repairs_used
                    or current.active_repair_id != cycle.active_repair_id):
                return CycleAction(key, "STALE", "closure-state-changed", cycle=current)
            if current.head_sha != head_sha:
                return CycleAction(key, "BLOCKED", "closed-head-mismatch", cycle=current)

            status, reason = "CLOSED", "closed"
            if merged:
                decision = self.get_ready_decision(key, head_sha)
                review = self._latest_review(key, head_sha)
                checks = [row for row in current.ci_checks if row["head_sha"] == head_sha]
                if decision is not None and decision["decision"] != "ACCEPTED":
                    status, reason = "BLOCKED", "acceptance-rejected-persisted"
                elif (current.status != "READY" or current.active_repair_id is not None
                      or current.ci_head != head_sha or current.review_head != head_sha
                      or current.ci_state != "PASSED" or current.review_state != "PASSED"
                      or decision is None or review is None or review["state"] != "PASSED"
                      or not checks or any(row["state"] != "PASSED" for row in checks)):
                    status, reason = "BLOCKED", "merged-without-exact-head-readiness"
                else:
                    status, reason = "COMPLETE", "merged-ready"
            self._conn.execute(
                "UPDATE cycles SET status=?, last_error=?, updated_at=? WHERE cycle_id=? AND head_sha=?",
                (status, reason, self._clock(), key, head_sha),
            )
            return CycleAction(key, status, reason, cycle=self.get_cycle(key))

    def mark_handoff(
        self, cycle_id: str, kind: str, head_sha: str, payload: Mapping[str, object]
    ) -> None:
        handoff_id = (
            f"ho-{self._clock()}-{_digest([cycle_id, kind, head_sha, payload])[:16]}"
            f"-{uuid.uuid4().hex[:8]}"
        )
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO handoffs (handoff_id, cycle_id, kind, head_sha, created_at, payload) "
                "VALUES (?,?,?,?,?,?)",
                (
                    handoff_id,
                    cycle_id,
                    kind,
                    head_sha,
                    self._clock(),
                    json.dumps(dict(payload), sort_keys=True, default=str),
                ),
            )

    # ---------------------------------------------------------------- repairs
    def get_repair(self, repair_id: str) -> RepairRecord | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM repairs WHERE repair_id=?", (repair_id,)
            ).fetchone()
            return _repair_from_row(row) if row is not None else None

    def handoffs(self, cycle_id: str) -> list[dict[str, object]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM handoffs WHERE cycle_id=? ORDER BY created_at, handoff_id",
                (cycle_id,),
            ).fetchall()
            return [dict(row) for row in rows]

    def defer_unclaimed(self, cycle: Cycle, signal: _Signal, source: str, reason: str) -> bool:
        """Remember only the exact pre-admission failure, never a started repair."""
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            current = self.get_cycle(cycle.cycle_id)
            if (current is None or current.status in _TERM or current.active_repair_id
                    or current.head_sha != cycle.head_sha or current.repairs_used != cycle.repairs_used):
                return False
            if source == "REVIEW" and not self.current_review_failure(
                cycle.cycle_id, cycle.head_sha, signal.finding_id, signal.check_run_id, signal.run_attempt
            ):
                return False
            table = "review_checks" if source == "REVIEW" else "ci_checks"
            # Missing execution identity is not sufficient for automatic recovery.
            marker = _json(asdict(signal)) if signal.check_run_id and signal.evidence_sha256 else ""
            updated = self._conn.execute(
                f"UPDATE {table} SET deferred_signal=? WHERE cycle_id=? AND head_sha=? "
                "AND finding_id=? AND state='FAILED' AND check_run_id=? AND run_attempt=? "
                "AND evidence_sha256=?",
                (marker, cycle.cycle_id, cycle.head_sha, signal.finding_id,
                 signal.check_run_id, signal.run_attempt, "".join(signal.evidence_sha256)),
            )
            if not updated.rowcount:
                return False
            self._conn.execute(
                "UPDATE cycles SET status='WAITING_REPAIR', last_error=?, updated_at=? WHERE cycle_id=?",
                (reason, self._clock(), cycle.cycle_id),
            )
            return True

    def deferred_failure(self, cycle: Cycle) -> tuple[_Signal, str] | None:
        """Recover at most one pending admission per cycle from its current checks."""
        with self._lock:
            row = self._latest_review(cycle.cycle_id, cycle.head_sha)
            source = "REVIEW"
            if row is None or row["state"] != "FAILED" or not row["deferred_signal"]:
                source = "CI"
                row = self._conn.execute(
                    "SELECT * FROM ci_checks WHERE cycle_id=? AND head_sha=? AND state='FAILED' "
                    "AND deferred_signal<>'' ORDER BY updated_at, finding_id LIMIT 1",
                    (cycle.cycle_id, cycle.head_sha),
                ).fetchone()
            if row is None:
                return None
            try:
                data = json.loads(row["deferred_signal"])
                signal = _Signal.from_mapping(data) if isinstance(data, dict) else None
            except (ValueError, TypeError):
                return None
            if (signal is None or signal.kind != source.lower() + "_fail"
                    or not signal.check_run_id or not signal.evidence_sha256
                    or signal.pr != cycle.pr or signal.head_sha != cycle.head_sha
                    or signal.finding_id != row["finding_id"] or signal.check_run_id != row["check_run_id"]
                    or signal.run_attempt != row["run_attempt"]
                    or "".join(signal.evidence_sha256) != row["evidence_sha256"]):
                return None
            return signal, source

    def claim_repair(
        self,
        cycle_id: str,
        *,
        fingerprint: str,
        head_sha: str,
        attempt: int,
        evidence_sha256: str,
        failing_finding_id: str | None = None,
        failing_check_run_id: str = "",
        failing_run_attempt: int = 1,
        failing_suite_time: int | None = None,
        failing_source: str = "CI",
        deferred_signal: str = "",
        admit: Callable[[], bool] | None = None,
    ) -> RepairRecord | None:
        now = self._clock()
        repair_id = f"rep-{_digest([cycle_id, fingerprint, head_sha, attempt])[:32]}"
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT * FROM cycles WHERE cycle_id=?", (cycle_id,)
                ).fetchone()
                if row is None:
                    self._conn.rollback()
                    return None
                cycle = self._cycle_from_row(row)
                if cycle.status in _TERM or cycle.active_repair_id is not None:
                    self._conn.rollback()
                    return None
                if cycle.head_sha != head_sha:
                    self._conn.rollback()
                    return None
                if (cycle.repairs_used >= cycle.max_repairs or attempt != cycle.repairs_used + 1
                        or (deferred_signal and (cycle.status != "WAITING_REPAIR"
                            or failing_finding_id is None))):
                    self._conn.rollback()
                    return None
                if failing_finding_id is not None:
                    # Revalidate inside the claim transaction: a newer
                    # execution may have superseded the triggering failure
                    # while admission/capacity probes were running.
                    if failing_source == "REVIEW" and not self.current_review_failure(
                        cycle_id, head_sha, failing_finding_id, failing_check_run_id, failing_run_attempt
                    ):
                        self._conn.rollback()
                        return None
                    table = "review_checks" if failing_source == "REVIEW" else "ci_checks"
                    failure_row = self._conn.execute(
                        f"SELECT state, check_run_id, run_attempt, observed_at, deferred_signal FROM {table} "
                        "WHERE cycle_id=? AND head_sha=? AND finding_id=?",
                        (cycle_id, head_sha, failing_finding_id),
                    ).fetchone()
                    if (
                        failure_row is None
                        or failure_row["state"] != "FAILED"
                        or str(failure_row["check_run_id"] or "") != failing_check_run_id
                        or int(failure_row["run_attempt"] or 1) != failing_run_attempt
                        or (failing_suite_time is not None and failure_row["observed_at"] != failing_suite_time)
                        or failure_row["deferred_signal"] != deferred_signal
                    ):
                        self._conn.rollback()
                        return None
                # Serialize the local decision journal with the claim. Otherwise
                # a duplicate can consume ALLOW during a concurrent deferral
                # and strand the winning delivery. No probes or dispatch here.
                if admit is not None and not admit():
                    self._conn.rollback()
                    return None
                # Consume pre-admission markers atomically with the claim.
                # A missing reply or an uncertain start must never reactivate them.
                for table in ("ci_checks", "review_checks"):
                    self._conn.execute(
                        f"UPDATE {table} SET deferred_signal='' WHERE cycle_id=? AND head_sha=?",
                        (cycle_id, head_sha),
                    )
                self._conn.execute(
                    "INSERT INTO repairs (repair_id, cycle_id, fingerprint, head_sha, attempt, "
                    "status, submitted_at, updated_at) VALUES (?,?,?,?,?,'SUBMITTED',?,?)",
                    (repair_id, cycle_id, fingerprint, head_sha, attempt, now, now),
                )
                self._conn.execute(
                    "UPDATE cycles SET repairs_used=repairs_used+1, repeat_count=repeat_count+1, "
                    "active_repair_id=?, status='REPAIRING', updated_at=? WHERE cycle_id=?",
                    (repair_id, now, cycle_id),
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return self.get_repair(repair_id)

    def complete_repair(
        self,
        repair_id: str,
        *,
        handle: RepairHandle | None = None,
        status: str = "SUBMITTED",
        new_head: str | None = None,
        evidence_sha256: str = "",
    ) -> None:
        now = self._clock()
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT cycle_id FROM repairs WHERE repair_id=?", (repair_id,)
            ).fetchone()
            if row is None:
                raise KeyError(repair_id)
            repair_row = self._conn.execute(
                "SELECT * FROM repairs WHERE repair_id=?", (repair_id,)
            ).fetchone()
            if repair_row is None:
                raise KeyError(repair_id)
            cycle_row = self._conn.execute(
                "SELECT * FROM cycles WHERE cycle_id=?", (row["cycle_id"],)
            ).fetchone()
            if cycle_row is None:
                raise KeyError(row["cycle_id"])
            cycle = self._cycle_from_row(cycle_row)
            # Fencing: completion is accepted only for the repair that is still
            # the cycle's current active repair and still on the cycle head.
            # A late completion from a superseded repair must not clear a newer
            # active repair or move a newer head.
            if cycle.active_repair_id != repair_id or cycle.head_sha != repair_row["head_sha"]:
                self._conn.execute(
                    "UPDATE repairs SET status='SUPERSEDED', updated_at=? "
                    "WHERE repair_id=? AND status IN ('SUBMITTED', 'RUNNING', 'VERIFIED')",
                    (now, repair_id),
                )
                self._conn.commit()
                raise RepairUnverifiedError("repair-not-current-active")
            if new_head is not None and (
                status != "DONE" or not _HEX40.fullmatch(new_head) or new_head == cycle.head_sha
            ):
                raise RepairUnverifiedError("repair-new-head-unverified")
            if status == "DONE":
                if (
                    handle is None
                    or handle.repair_id != repair_id
                    or handle.task_id != repair_row["task_id"]
                    or handle.fence != repair_row["fence"]
                ):
                    raise RepairUnverifiedError("repair-completion-unverified")
                if not repair_row["takeover_verified"]:
                    raise RepairUnverifiedError("repair-takeover-not-verified")
            elif handle is not None:
                # The first SUBMITTED binds the handle.  A later completion
                # cannot swap to a different task/fence while the repair is live.
                if repair_row["task_id"] and (
                    handle.repair_id != repair_id
                    or handle.task_id != repair_row["task_id"]
                    or handle.fence != repair_row["fence"]
                ):
                    raise RepairUnverifiedError("repair-handle-mismatch")
            task_id = handle.task_id if handle is not None else ""
            fence = handle.fence if handle is not None else 0
            self._conn.execute(
                "UPDATE repairs SET task_id=?, fence=?, status=?, takeover_verified=?, "
                "evidence_sha256=?, updated_at=? WHERE repair_id=?",
                (
                    task_id,
                    fence,
                    status,
                    1 if handle is not None else 0,
                    evidence_sha256,
                    now,
                    repair_id,
                ),
            )
            if status == "DONE":
                if _terminal_state(cycle) is not None:
                    # A terminal closure (e.g. an unmerged PR) wins over a
                    # late completion: detach the repair without reopening
                    # the lifecycle.
                    self._conn.execute(
                        "UPDATE cycles SET active_repair_id=NULL, updated_at=? "
                        "WHERE cycle_id=?",
                        (now, row["cycle_id"]),
                    )
                elif new_head is not None:
                    # Read back the verified DONE record before resetting so
                    # it is not superseded as if it were still in flight.
                    self._reset_locked(self._cycle_from_row(cycle_row), new_head, now)
                else:
                    self._conn.execute(
                        "UPDATE cycles SET active_repair_id=NULL, status='WAITING_CI', "
                        "ci_state='PENDING', review_state='PENDING', ci_head=NULL, "
                        "review_head=NULL, last_error='', updated_at=? WHERE cycle_id=?",
                        (now, row["cycle_id"]),
                    )

    def mark_repair_unknown(self, repair_id: str, reason: str) -> None:
        now = self._clock()
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT cycle_id FROM repairs WHERE repair_id=?", (repair_id,)
            ).fetchone()
            if row is None:
                return
            _fenced_repair_update(
                self._conn,
                repair_id=repair_id,
                cycle_id=row["cycle_id"],
                status="UNKNOWN",
                cycle_status="UNKNOWN",
                reason=reason,
                now=now,
            )
            self._conn.commit()

    def mark_repair_failed(self, repair_id: str, reason: str) -> None:
        now = self._clock()
        with self._lock, self._conn:
            self._conn.execute("BEGIN IMMEDIATE")
            row = self._conn.execute(
                "SELECT cycle_id FROM repairs WHERE repair_id=?", (repair_id,)
            ).fetchone()
            if row is None:
                return
            _fenced_repair_update(
                self._conn,
                repair_id=repair_id,
                cycle_id=row["cycle_id"],
                status="FAILED",
                cycle_status="WAITING_REPAIR",
                reason=reason,
                now=now,
            )
            self._conn.commit()

    def mark_repair_superseded(self, repair_id: str) -> None:
        now = self._clock()
        with self._lock, self._conn:
            self._conn.execute(
                "UPDATE repairs SET status='SUPERSEDED', updated_at=? "
                "WHERE repair_id=? AND status IN ('SUBMITTED', 'RUNNING')",
                (now, repair_id),
            )


def _terminal_state(cycle: Cycle) -> str | None:
    """Return the terminal state for a cycle, or None when it can still move."""
    return cycle.status if cycle.status in _TERM else None


def _fenced_repair_update(
    conn: sqlite3.Connection,
    *,
    repair_id: str,
    cycle_id: str,
    status: str,
    reason: str,
    now: int,
    cycle_status: str,
    allowed: frozenset[str] = frozenset({"SUBMITTED", "RUNNING", "VERIFIED", "FAILED", "UNKNOWN"}),
) -> bool:
    """Apply a repair transition only when the repair is the current active
    repair on the current head.  Stale/superseded/failed-terminal updates are
    rejected without touching the cycle (or are explicitly superseded)."""
    row = conn.execute("SELECT * FROM repairs WHERE repair_id=?", (repair_id,)).fetchone()
    if row is None:
        return False
    cycle = conn.execute("SELECT * FROM cycles WHERE cycle_id=?", (cycle_id,)).fetchone()
    if cycle is None:
        return False
    current = conn.execute(
        "SELECT 1 FROM cycles WHERE cycle_id=? AND active_repair_id=?",
        (cycle_id, repair_id),
    ).fetchone()
    if current is None or row["head_sha"] != cycle["head_sha"]:
        conn.execute(
            "UPDATE repairs SET status='SUPERSEDED', updated_at=? "
            "WHERE repair_id=? AND status IN ('SUBMITTED','RUNNING','VERIFIED')",
            (now, repair_id),
        )
        return False
    if cycle["status"] in _TERM:
        # Late notifications cannot reopen a closed cycle, resolve an
        # uncertain start, or release a newer owner's claim.
        if (cycle["status"] == "CLOSED" and status == "FAILED"
                and row["status"] in {"SUBMITTED", "RUNNING", "VERIFIED"}):
            conn.execute(
                "UPDATE repairs SET status='FAILED', updated_at=? WHERE repair_id=?",
                (now, repair_id),
            )
            conn.execute(
                "UPDATE cycles SET active_repair_id=NULL, updated_at=? "
                "WHERE cycle_id=? AND active_repair_id=? AND status='CLOSED'",
                (now, cycle_id, repair_id),
            )
        return False
    if status in {"FAILED", "UNKNOWN"}:
        # A FAILED attempt is terminal and is replaced by the next attempt;
        # an UNKNOWN attempt is authoritative/uncertain and stays active so
        # the coordinator cannot start a second economic attempt blindly.
        if cycle_status == "WAITING_REPAIR":
            conn.execute(
                "UPDATE cycles SET active_repair_id=NULL, status=?, last_error=?, updated_at=? "
                "WHERE cycle_id=? AND active_repair_id=?",
                (cycle_status, reason[:500], now, cycle_id, repair_id),
            )
        else:
            conn.execute(
                "UPDATE cycles SET status=?, last_error=?, updated_at=? "
                "WHERE cycle_id=? AND active_repair_id=?",
                (cycle_status, reason[:500], now, cycle_id, repair_id),
            )
    else:
        conn.execute(
            "UPDATE cycles SET active_repair_id=NULL, updated_at=? "
            "WHERE cycle_id=? AND active_repair_id=?",
            (now, cycle_id, repair_id),
        )
    conn.execute(
        "UPDATE repairs SET status=?, updated_at=? WHERE repair_id=? AND status IN "
        "('SUBMITTED','RUNNING','VERIFIED','FAILED','UNKNOWN')",
        (status, now, repair_id),
    )
    return True


def _repair_from_row(row: sqlite3.Row) -> RepairRecord:
    data = dict(row)
    return RepairRecord(
        repair_id=data["repair_id"],
        cycle_id=data["cycle_id"],
        fingerprint=data["fingerprint"],
        head_sha=data["head_sha"],
        attempt=data["attempt"],
        task_id=data["task_id"],
        fence=data["fence"],
        status=data["status"],
        submitted_at=data["submitted_at"],
        takeover_verified=bool(data["takeover_verified"]),
        evidence_sha256=data["evidence_sha256"],
        updated_at=data["updated_at"],
    )


def _digest(parts: Sequence[object]) -> str:
    import hashlib

    h = hashlib.sha256()
    for part in parts:
        h.update(_json_bytes(part))
        h.update(b"\x00")
    return h.hexdigest()


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def ready_handoff_id(cycle: Cycle, acceptance_json: str) -> str:
    return "ready-" + digest(["ready-decision", cycle.cycle_id, cycle.head_sha, acceptance_json])


class RecoveryCoordinator:
    def __init__(
        self,
        ledger: WaitingLedger,
        *,
        control: AdmissionControl,
        usage: ResourceUsage | Callable[[], ResourceUsage],
        journal: DecisionJournal,
        dispatcher: RepairDispatcher,
        budget: BudgetProbe | None = None,
        capacity: CapacityProbe | None = None,
        model: ModelProbe | None = None,
        acceptance: AcceptanceHook | None = None,
        clock: Callable[[], int] = _now,
        allowed_repositories: frozenset[str] = frozenset(),
        authoritative_head: Callable[[str, int], str | None] | None = None,
    ) -> None:
        self.ledger = ledger
        self.control = control
        self.usage = usage
        self.journal = journal
        self.dispatcher = dispatcher
        self.budget = budget if budget is not None else _DefaultBudget()
        self.capacity = capacity if capacity is not None else _DefaultCapacity()
        self.model = model if model is not None else _DefaultModel()
        self.acceptance = acceptance if acceptance is not None else NoopAcceptance()
        self.clock = clock
        self.allowed_repositories = allowed_repositories
        self.authoritative_head = authoritative_head
        self._explicit_probes = all(p is not None for p in (budget, capacity, model))
        self._lock = threading.RLock()

    # ------------------------------------------------------------- public API
    def handle(self, event: object) -> CycleAction:
        if not isinstance(event, Mapping):
            to_record = getattr(event, "to_record", None)
            if not callable(to_record):
                return CycleAction("", "REJECTED", "unsupported-event")
            event = to_record()
        if not isinstance(event, Mapping):
            return CycleAction("", "REJECTED", "unsupported-event")
        delivery = str(event.get("delivery_id", ""))
        if not delivery:
            return CycleAction("", "REJECTED", "missing-delivery-id")
        if not event.get("accepted"):
            self.ledger.record_event(
                event, cycle_id=None, state="REJECTED", reason=str(event.get("reason", "rejected"))
            )
            return CycleAction("", "REJECTED", str(event.get("reason", "rejected")))
        repo = str(event.get("repository", ""))
        pr = event.get("pr")
        if not repo or not isinstance(pr, int) or pr <= 0:
            self.ledger.record_event(
                event, cycle_id=None, state="REJECTED", reason="missing-repository-or-pr"
            )
            return CycleAction("", "REJECTED", "missing-repository-or-pr")
        # Read and claim the cycle under the coordinator lock.  A cycle read
        # outside the lock can be stale by the time a failure signal is applied;
        # a concurrent synchronize/reset would then make the stale HEAD the plan
        # and the submitted repair HEAD.
        with self._lock:
            cycle = self.ledger.get_cycle_for_pr(repo, pr)
            if cycle is None:
                self.ledger.record_event(
                    event, cycle_id=None, state="ORPHAN", reason="no-cycle-for-pr"
                )
                return CycleAction(cycle_id="", action="ORPHAN", reason="no-cycle-for-pr")
            if self.ledger._event_seen(delivery):  # type: ignore[attr-defined]
                # Preserve an original pending state. A redelivery must not turn a
                # RECEIVED event into DUPLICATE before its stored payload has been
                # replayed; recovery must go through the authoritative path.
                pending = next(
                    (
                        row
                        for row in self.ledger.iter_events(("RECEIVED",))
                        if row["delivery_id"] == delivery
                    ),
                    None,
                )
                if pending is not None:
                    actions = self._replay_received_events()
                    action = next(
                        (item for item in actions if item.cycle_id == str(pending["cycle_id"])),
                        actions[-1]
                        if actions
                        else CycleAction(cycle.cycle_id, "WAIT", "recovered", cycle=cycle),
                    )
                    return action
                return CycleAction(cycle.cycle_id, "DUPLICATE", "delivery-id-already-seen", cycle=cycle)
            inserted = self.ledger.record_event(
                event, cycle_id=cycle.cycle_id, state="RECEIVED"
            )
            if inserted == "DUPLICATE":
                # A concurrent writer owns the original, possibly still RECEIVED.
                return CycleAction(cycle.cycle_id, "DUPLICATE", "delivery-id-already-seen", cycle=cycle)
            try:
                action = self._apply_signals(cycle, event)
                self.ledger.finalize_event(delivery, "PROCESSED", "")
                return action
            except Exception as exc:  # noqa: BLE001 - fail closed; never a second attempt
                reason = f"{type(exc).__name__}: {exc}"[:500]
                try:
                    self.ledger.finalize_event(delivery, "UNKNOWN", reason)
                    self.ledger.mark_unknown(cycle, reason)
                except Exception:  # noqa: BLE001,S110 - bookkeeping must not mask UNKNOWN
                    pass
                return CycleAction(cycle.cycle_id, "UNKNOWN", reason, cycle=cycle)

    def _replay_received_events(self) -> list[CycleAction]:
        """Re-apply events that survived a crash in RECEIVED.

        The original payload is stored in the ledger; only its digest was
        available before this fix.  Replaying is idempotent at the cycle/repair
        level because the event is finalized PROCESSED only after the cycle
        transition, and a redelivery is still deduped by delivery ID.
        """
        actions: list[CycleAction] = []
        for row in self.ledger.iter_events(("RECEIVED",)):
            delivery = str(row["delivery_id"])
            payload = str(row.get("payload") or "")
            cycle_id = row.get("cycle_id")
            if not payload:
                self.ledger.finalize_event(delivery, "UNKNOWN", "received-event-without-payload")
                continue
            try:
                event = json.loads(payload)
            except Exception as exc:  # noqa: BLE001 - fail closed on a corrupt payload
                self.ledger.finalize_event(
                    delivery, "UNKNOWN", f"received-event-payload:{type(exc).__name__}"
                )
                continue
            if not isinstance(event, Mapping):
                self.ledger.finalize_event(delivery, "UNKNOWN", "received-event-not-mapping")
                continue
            cycle = self.ledger.get_cycle(str(cycle_id)) if cycle_id else None
            if cycle is None:
                self.ledger.finalize_event(delivery, "ORPHAN", "recovered-cycle-missing")
                continue
            try:
                action = self._apply_signals(cycle, event)
                self.ledger.finalize_event(delivery, "PROCESSED", "recovered")
                actions.append(action)
            except Exception as exc:  # noqa: BLE001 - fail closed; never a second attempt
                reason = f"{type(exc).__name__}: {exc}"[:500]
                try:
                    self.ledger.finalize_event(delivery, "UNKNOWN", reason)
                    self.ledger.mark_unknown(cycle, reason)
                except Exception:  # noqa: BLE001,S110 - bookkeeping must not mask UNKNOWN
                    pass
                actions.append(CycleAction(cycle.cycle_id, "UNKNOWN", reason, cycle=cycle))
        return actions

    def drain(self) -> list[CycleAction]:
        """Replay durable RECEIVED events, then re-evaluate non-terminal cycles.

        This is not a timer or a second scheduler: it is an idempotent read
        over the durable waiting state.  It never creates a repair for a cycle
        that has no delivered failure signal.
        """
        actions: list[CycleAction] = []
        actions.extend(self._replay_received_events())
        for cycle in self.ledger.iter_cycles():
            if cycle.active_repair_id is not None:
                repair = self.ledger.get_repair(cycle.active_repair_id)
                if repair is None:
                    actions.append(
                        CycleAction(cycle.cycle_id, "UNKNOWN", "active-repair-missing", cycle=cycle)
                    )
                    continue
                if repair.status == "UNKNOWN":
                    actions.append(
                        CycleAction(cycle.cycle_id, "UNKNOWN", repair.status, cycle=cycle)
                    )
                    continue
                actions.append(
                    CycleAction(cycle.cycle_id, "REPAIRING", "active-repair", cycle=cycle)
                )
                continue
            if cycle.status in {"READY", "COMPLETE", "CLOSED", "BLOCKED", "HUMAN_GATE"}:
                continue
            if (cycle.status == "WAITING_REPAIR" and self._explicit_probes
                    and cycle.repo in self.allowed_repositories and self.authoritative_head is not None):
                pending = self.ledger.deferred_failure(cycle)
                if pending is not None:
                    signal, source = pending
                    try:
                        head = self.authoritative_head(cycle.repo, cycle.pr)
                    except Exception:
                        head = None
                    if head != cycle.head_sha:
                        actions.append(CycleAction(cycle.cycle_id, "WAIT", "unconfirmed-head", cycle=cycle))
                        continue
                    actions.append(self._ensure_repair(cycle, signal, source, deferred=True))
                    continue
            action = self._evaluate(cycle)
            if action.action in {"READY", "BLOCKED", "HUMAN_GATE"}:
                actions.append(action)
        return actions

    # --------------------------------------------------------------- signals
    def _apply_signals(self, cycle: Cycle, event: Mapping[str, object]) -> CycleAction:
        signals = event.get("signals")
        if not isinstance(signals, list):
            return CycleAction(cycle.cycle_id, "REJECTED", "no-signals", cycle=cycle)
        last = CycleAction(cycle.cycle_id, "NONE", "no-signals", cycle=cycle)
        for raw in signals:
            if not isinstance(raw, Mapping):
                continue
            signal = _Signal.from_mapping(raw)
            if signal is None:
                continue
            last = self._apply_signal(cycle, signal, event)
            fresh = self.ledger.get_cycle(cycle.cycle_id)
            if fresh is not None:
                cycle = fresh
        return last

    def _apply_signal(
        self, cycle: Cycle, signal: _Signal, event: Mapping[str, object]
    ) -> CycleAction:
        event_id = str(event.get("delivery_id", ""))
        evidence = tuple(signal.evidence_sha256)
        if signal.kind in {"synchronize", "closed"}:
            if signal.kind == "synchronize":
                if cycle.status in _TERM and cycle.status != "UNKNOWN":
                    return CycleAction(cycle.cycle_id, "STALE", "terminal", cycle=cycle)
                if self.authoritative_head is not None:
                    authoritative = self.authoritative_head(cycle.repo, cycle.pr)
                    if authoritative != signal.head_sha:
                        return CycleAction(
                            cycle.cycle_id,
                            "STALE",
                            "head-superseded-by-authoritative",
                            cycle=cycle,
                        )
                changed = self.ledger.synchronize_head(
                    cycle, signal.head_sha, _as_int(event.get("event_at")),
                    authoritative=self.authoritative_head is not None,
                )
                if signal.head_sha == cycle.head_sha:
                    return CycleAction(cycle.cycle_id, "NONE", "same-head", cycle=cycle)
                if not changed:
                    return CycleAction(cycle.cycle_id, "STALE", "head-order-unproven",
                                       cycle=self.ledger.get_cycle(cycle.cycle_id))
                return CycleAction(cycle.cycle_id, "WAIT", "new-head", cycle=self.ledger.get_cycle(cycle.cycle_id))
            merged = signal.detail == "merged"
            if (merged and signal.head_sha == cycle.head_sha
                    and cycle.status not in _TERM and cycle.status != "READY"):
                # Probe acceptance outside the write transaction. The final
                # transition still revalidates the exact snapshot and evidence.
                action = self._evaluate(cycle)
                if action.action == "READY" and action.cycle is not None:
                    if action.cycle.head_sha != cycle.head_sha:
                        return CycleAction(cycle.cycle_id, "STALE", "head-moved", cycle=action.cycle)
                    cycle = action.cycle
            return self.ledger.commit_closure(cycle, signal.head_sha, merged=merged)

        if signal.kind == "ci_fail":
            if signal.head_sha != cycle.head_sha:
                self.ledger.mark_wait(cycle.cycle_id, "CI", signal.head_sha, "STALE", event_id=event_id, evidence_sha256="".join(evidence))
                return CycleAction(cycle.cycle_id, "STALE", "head-moved", cycle=self.ledger.get_cycle(cycle.cycle_id))
            if not self._record_ci_check(cycle, signal, "FAILED"):
                fresh = self.ledger.get_cycle(cycle.cycle_id)
                if (
                    fresh is not None
                    and fresh.head_sha == cycle.head_sha
                    and fresh.ci_state == "FAILED"
                    and fresh.active_repair_id is None
                    and fresh.status not in _TERM
                ):
                    # A crash can commit the result but leave the repair
                    # unclaimed.  Resume the repair for the same execution;
                    # claim_repair's active-repair guard keeps the replay
                    # idempotent when a repair is already in flight.
                    return self._resume_unclaimed(fresh, signal, "CI")
                return CycleAction(
                    cycle.cycle_id, "NOOP", "superseded-ci-execution", cycle=cycle
                )
            self.ledger.mark_wait(cycle.cycle_id, "CI", cycle.head_sha, "FAILED", event_id=event_id, evidence_sha256="".join(evidence))
            return self._ensure_repair(cycle, signal, "CI")

        if signal.kind == "review_fail":
            if signal.head_sha != cycle.head_sha:
                self.ledger.mark_wait(cycle.cycle_id, "REVIEW", signal.head_sha, "STALE", event_id=event_id, evidence_sha256="".join(evidence))
                return CycleAction(cycle.cycle_id, "STALE", "head-moved", cycle=self.ledger.get_cycle(cycle.cycle_id))
            if not self._record_review_check(cycle, signal, "FAILED"):
                fresh = self.ledger.get_cycle(cycle.cycle_id)
                if (
                    fresh is not None
                    and fresh.head_sha == cycle.head_sha
                    and fresh.review_state == "FAILED"
                    and fresh.active_repair_id is None
                    and fresh.status not in _TERM
                    and self.ledger.current_review_failure(
                        cycle.cycle_id, cycle.head_sha, signal.finding_id,
                        signal.check_run_id, signal.run_attempt,
                    )
                ):
                    # Same crash window for review decisions: the result is
                    # durable, but the repair was never claimed.  Resume it.
                    return self._resume_unclaimed(fresh, signal, "REVIEW")
                return CycleAction(
                    cycle.cycle_id, "NOOP", "superseded-review-execution", cycle=cycle
                )
            self.ledger.mark_wait(cycle.cycle_id, "REVIEW", cycle.head_sha, "FAILED", event_id=event_id, evidence_sha256="".join(evidence))
            return self._ensure_repair(cycle, signal, "REVIEW")

        if signal.kind == "ci_pass":
            if signal.head_sha != cycle.head_sha:
                self.ledger.mark_wait(cycle.cycle_id, "CI", signal.head_sha, "STALE", event_id=event_id, evidence_sha256="".join(evidence))
                return CycleAction(cycle.cycle_id, "STALE", "head-moved", cycle=cycle)
            if not self._record_ci_check(cycle, signal, "PASSED"):
                return CycleAction(
                    cycle.cycle_id, "NOOP", "superseded-ci-execution", cycle=cycle
                )
            self.ledger.mark_wait(cycle.cycle_id, "CI", cycle.head_sha, "PASSED", event_id=event_id, evidence_sha256="".join(evidence))
            fresh = self.ledger.get_cycle(cycle.cycle_id) or cycle
            return self._evaluate(fresh)

        if signal.kind == "review_pass":
            if signal.head_sha != cycle.head_sha:
                self.ledger.mark_wait(cycle.cycle_id, "REVIEW", signal.head_sha, "STALE", event_id=event_id, evidence_sha256="".join(evidence))
                return CycleAction(cycle.cycle_id, "STALE", "head-moved", cycle=cycle)
            if not self._record_review_check(cycle, signal, "PASSED"):
                return CycleAction(
                    cycle.cycle_id, "NOOP", "superseded-review-execution", cycle=cycle
                )
            self.ledger.mark_wait(cycle.cycle_id, "REVIEW", cycle.head_sha, "PASSED", event_id=event_id, evidence_sha256="".join(evidence))
            fresh = self.ledger.get_cycle(cycle.cycle_id) or cycle
            return self._evaluate(fresh)

        return CycleAction(cycle.cycle_id, "IGNORED", "unhandled-signal", cycle=cycle)

    def _record_ci_check(
        self,
        cycle: Cycle,
        signal: _Signal,
        state: str,
    ) -> bool:
        return self.ledger.record_ci_check(
            cycle.cycle_id,
            head_sha=cycle.head_sha,
            finding_id=signal.finding_id,
            state=state,
            evidence_sha256="".join(signal.evidence_sha256),
            check_run_id=signal.check_run_id,
            observed_at=signal.observed_at,
            run_attempt=signal.run_attempt,
            aggregate_suite=signal.source == "check_suite",
        )

    def _record_review_check(
        self,
        cycle: Cycle,
        signal: _Signal,
        state: str,
    ) -> bool:
        return self.ledger.record_review_check(
            cycle.cycle_id,
            head_sha=cycle.head_sha,
            finding_id=signal.finding_id,
            state=state,
            evidence_sha256="".join(signal.evidence_sha256),
            check_run_id=signal.check_run_id,
            observed_at=signal.observed_at,
            run_attempt=signal.run_attempt,
        )

    def _resume_unclaimed(self, cycle: Cycle, signal: _Signal, source: str) -> CycleAction:
        # A new delivery ID for an already deferred execution is not a fresh
        # authorization. Only drain may consume the original, fenced evidence.
        if cycle.status == "WAITING_REPAIR" and self.ledger.deferred_failure(cycle) is not None:
            return CycleAction(cycle.cycle_id, "WAIT", "awaiting-deferred-revalidation", cycle=cycle)
        return self._ensure_repair(cycle, signal, source)

    def _ensure_repair(
        self, cycle: Cycle, signal: _Signal, source: str, *, deferred: bool = False
    ) -> CycleAction:
        def wait(reason: str) -> CycleAction:
            if not self.ledger.defer_unclaimed(cycle, signal, source, reason):
                return CycleAction(cycle.cycle_id, "STALE", "failure-state-changed",
                                   cycle=self.ledger.get_cycle(cycle.cycle_id))
            return CycleAction(cycle.cycle_id, "WAIT", reason, cycle=cycle)

        def blocked(reason: str) -> CycleAction:
            if not self.ledger.block_unclaimed(cycle, signal, source, reason, deferred=deferred):
                return CycleAction(cycle.cycle_id, "STALE",
                                   "deferred-state-changed" if deferred else "failure-state-changed",
                                   cycle=self.ledger.get_cycle(cycle.cycle_id))
            return CycleAction(cycle.cycle_id, "BLOCKED", reason, cycle=cycle)

        if cycle.status in _TERM and cycle.status != "UNKNOWN":
            return CycleAction(cycle.cycle_id, "NOOP", "terminal", cycle=cycle)
        if cycle.status == "UNKNOWN" and cycle.active_repair_id is None:
            return CycleAction(cycle.cycle_id, "NOOP", "unknown-terminal", cycle=cycle)
        if cycle.active_repair_id is not None:
            repair = self.ledger.get_repair(cycle.active_repair_id)
            if repair is None:
                self.ledger.mark_unknown(cycle, "active-repair-missing")
                return CycleAction(cycle.cycle_id, "UNKNOWN", "active-repair-missing", cycle=cycle)
            if repair.status in {"SUBMITTED", "RUNNING", "VERIFIED"}:
                return CycleAction(cycle.cycle_id, "REPAIRING", "active-repair", cycle=cycle)
            if repair.status == "UNKNOWN":
                self.ledger.mark_unknown(cycle, "active-repair-unknown")
                return CycleAction(cycle.cycle_id, "UNKNOWN", "active-repair-unknown", cycle=cycle)
            if repair.status == "FAILED":
                self.ledger.mark_repair_failed(cycle.active_repair_id, repair.status)
                return CycleAction(cycle.cycle_id, "REPAIRING", "previous-repair-failed", cycle=cycle)
            return CycleAction(cycle.cycle_id, "NOOP", "repair-status", cycle=cycle)

        if cycle.repairs_used >= cycle.max_repairs:
            return blocked("repair-ceiling")
        if cycle.repeat_count >= cycle.max_repairs:
            return blocked("no-progress-ceiling")
        if self.allowed_repositories and cycle.repo not in self.allowed_repositories:
            return blocked("repository-not-authorized")

        # Only the read-only probes precede admission. An unavailable probe
        # leaves an existing deferral intact and must not starve other cycles.
        # Exceptions after admission must retain the ordinary uncertainty path.
        try:
            probe = "budget"
            budget_ok, budget_reason = self.budget.check(cycle, signal.finding_id or "", cycle.head_sha)
            if budget_ok:
                probe = "capacity"
                capacity_ok, capacity_reason = self.capacity.check(cycle)
                if capacity_ok:
                    probe = "model"
                    model_ok, model_reason = self.model.available()
                    if model_ok:
                        probe = "usage"
                        usage = self.usage() if callable(self.usage) else self.usage
        except Exception:
            return wait(f"{probe}-probe-unavailable")
        if not budget_ok:
            return blocked(budget_reason)
        if not capacity_ok:
            return wait(capacity_reason)
        if not model_ok:
            return wait(model_reason)
        if not isinstance(usage, ResourceUsage):
            return wait("usage-probe-unavailable")

        # A push can occur during slow probes, before the synchronize webhook.
        authority = self.authoritative_head
        if authority is not None or deferred:
            try:
                head = authority(cycle.repo, cycle.pr) if authority is not None else None
            except Exception:
                head = None
            if head != cycle.head_sha:
                return wait("unconfirmed-head")

        defect = self._defect(cycle, signal, source)
        plan = self._plan(cycle, signal, defect, {})
        proposal: dict = {}

        def admit() -> bool:
            nonlocal proposal
            proposal = propose_defect(
                defect,
                DefectContext(
                    repository_authorized=(
                        not self.allowed_repositories
                        or cycle.repo in self.allowed_repositories
                    ),
                    already_resolved=False,
                    active_repairs=0,
                    repeat_count=cycle.repeat_count,
                    budget_state="OK" if budget_ok else "EXHAUSTED",
                    credentials_state="OK",
                    capacity_ok=capacity_ok,
                    max_repairs=cycle.max_repairs,
                    task_id=cycle.task_id,
                ),
                self.control,
                usage,
                self.journal,
            )
            return bool(proposal.get("eligible") and not proposal.get("deduplicated")
                        and not (proposal.get("admission") or {}).get("denied"))

        claimed = self.ledger.claim_repair(
            cycle.cycle_id,
            fingerprint=plan.fingerprint,
            head_sha=plan.head_sha,
            attempt=cycle.repairs_used + 1,
            evidence_sha256="".join(plan.evidence_sha256),
            failing_finding_id=signal.finding_id,
            failing_check_run_id=signal.check_run_id,
            failing_run_attempt=max(1, signal.run_attempt),
            failing_suite_time=signal.observed_at if signal.source == "check_suite" else None,
            failing_source=source,
            admit=admit,
            deferred_signal=_json(asdict(signal)) if deferred else "",
        )
        if proposal:
            if not proposal.get("eligible"):
                return blocked(str(proposal.get("reason", "not-eligible")))
            if proposal.get("deduplicated"):
                return CycleAction(cycle.cycle_id, "DEDUPED", "defect-deduplicated", cycle=cycle)
            admission = proposal.get("admission") or {}
            if admission.get("denied"):
                reason = str(admission.get("reason", "admission-denied"))
                if reason in _RESOURCE_WAITS:
                    return wait(reason)
                return blocked(reason)

        if claimed is None:
            fresh = self.ledger.get_cycle(cycle.cycle_id)
            if (fresh is not None and fresh.head_sha == cycle.head_sha
                    and fresh.status == "WAITING_REPAIR" and self.ledger.deferred_failure(fresh)):
                return CycleAction(cycle.cycle_id, "WAIT", "awaiting-deferred-revalidation", cycle=fresh)
            if fresh is not None and fresh.head_sha != cycle.head_sha:
                return CycleAction(cycle.cycle_id, "STALE", "head-moved", cycle=fresh)
            return CycleAction(cycle.cycle_id, "REPAIRING", "claim-lost", cycle=fresh or cycle)
        try:
            handle = self.dispatcher.submit(
                cycle, plan, proposal, repair_id=claimed.repair_id
            )
        except RepairSubmitError as exc:
            self.ledger.mark_repair_unknown(claimed.repair_id, f"submit:{exc}")
            return CycleAction(cycle.cycle_id, "UNKNOWN", f"submit:{exc}", cycle=cycle)
        except Exception as exc:  # noqa: BLE001 - fail closed; no second economic attempt
            self.ledger.mark_repair_unknown(claimed.repair_id, f"submit:{type(exc).__name__}:{exc}")
            return CycleAction(cycle.cycle_id, "UNKNOWN", f"submit:{type(exc).__name__}", cycle=cycle)
        try:
            if not self.dispatcher.verify(cycle, handle):
                raise RepairUnverifiedError("takeover-unverified")
            self.ledger.complete_repair(
                claimed.repair_id,
                handle=handle,
                status="SUBMITTED",
                evidence_sha256=handle.evidence_sha256 or "".join(plan.evidence_sha256),
            )
        except Exception as exc:  # noqa: BLE001 - quarantine only this attempt
            reason = str(exc) if isinstance(exc, RepairUnverifiedError) else f"takeover:{type(exc).__name__}"
            self.ledger.mark_repair_unknown(claimed.repair_id, reason)
            current = self.ledger.get_cycle(cycle.cycle_id)
            if current is not None and current.active_repair_id != claimed.repair_id:
                return CycleAction(cycle.cycle_id, "STALE", "repair-superseded", cycle=current)
            return CycleAction(cycle.cycle_id, "UNKNOWN", reason, cycle=current)
        fresh = self.ledger.get_cycle(cycle.cycle_id)
        return CycleAction(
            cycle.cycle_id,
            "REPAIR",
            "repair-submitted",
            repair_id=claimed.repair_id,
            cycle=fresh,
        )

    def _plan(
        self,
        cycle: Cycle,
        signal: _Signal,
        defect: DefectObservation,
        proposal: Mapping[str, object],
    ) -> RepairPlan:
        del proposal
        evidence = tuple(signal.evidence_sha256) or (defect.fingerprint,)
        checks = tuple(
            part for part in str(signal.detail).replace(";", ",").split(",") if part
        ) or ("unknown",)
        inputs: tuple[Mapping[str, object], ...] = (
            {
                "cycle_id": cycle.cycle_id,
                "task_id": cycle.task_id,
                "pr": cycle.pr,
                "head_sha": cycle.head_sha,
                "fingerprint": defect.fingerprint,
                "finding_id": signal.finding_id or defect.finding_identity,
                "source": signal.source,
                "failing_checks": list(checks),
                "evidence_sha256": list(evidence),
                "workspace": cycle.workspace,
                "transcript_included": False,
            },
        )
        objective = (
            "Resolve the exact-head CI/review finding. "
            f"cycle_id={cycle.cycle_id} task_id={cycle.task_id} pr={cycle.pr} "
            f"head_sha={cycle.head_sha} finding_id={signal.finding_id or defect.finding_identity} "
            f"failing_checks={','.join(checks)} evidence_sha256={evidence[0]} "
            "Use only this bounded finding context and the workspace; do not request or include a prior transcript. "
            "Make the smallest fix, run the repository checks, and leave a new commit. "
            "Report the new HEAD and the checks run."
        )
        return RepairPlan(
            cycle_id=cycle.cycle_id,
            issue=f"ci-review-{cycle.cycle_id[:16]}",
            fingerprint=defect.fingerprint,
            head_sha=cycle.head_sha,
            finding_id=signal.finding_id or defect.finding_identity,
            failing_checks=checks,
            evidence_sha256=evidence,
            inputs=inputs,
            objective=objective,
        )

    def _defect(self, cycle: Cycle, signal: _Signal, source: str) -> DefectObservation:
        evidence = tuple(signal.evidence_sha256)
        # finding_identity and the subject use the stable check/workflow
        # identity.  check_run_id and event_revision are delivery/run identity
        # and stay out of the semantic fingerprint (a redelivery or a re-run of
        # the same check on the same head is the same defect).
        stable_finding = signal.finding_id or signal.event_revision
        if source == "REVIEW":
            # A review finding id is an untrusted contract value and may be
            # up to 128 characters; the subject token is limited to 64.
            # Keep the full value in finding_identity (semantic fingerprint)
            # and use a bounded stable hash in the subject.
            import hashlib

            review_subject = f"review-{hashlib.sha256(stable_finding.encode()).hexdigest()[:16]}"
            return DefectObservation(
                source=DefectSource.REVIEW_COMMENT,
                category=DefectCategory.REVIEW_FINDING,
                repository=cycle.repo,
                commit_sha=signal.head_sha,
                ref=f"refs/pull/{cycle.pr}/head",
                subject=(f"pr-{cycle.pr}", review_subject),
                observed_at=self.clock(),
                evidence_sha256=evidence,
                finding_identity=stable_finding,
                workflow="review",
                check_run_id=signal.finding_id or signal.event_revision,
                event_revision=signal.event_revision,
            )
        return DefectObservation(
            source=DefectSource.CI_CHECK,
            category=DefectCategory.VALIDATION_FAILURE,
            repository=cycle.repo,
            commit_sha=signal.head_sha,
            ref=f"refs/pull/{cycle.pr}/head",
            subject=(f"pr-{cycle.pr}", f"workflow-{signal.workflow or stable_finding}"),
            observed_at=self.clock(),
            evidence_sha256=evidence,
            finding_identity=stable_finding,
            workflow=signal.workflow or "workflow",
            check_run_id=signal.check_run_id or signal.event_revision,
            event_revision=signal.event_revision,
        )

    def _commit_ready(self, cycle: Cycle, decision: str, acceptance_json: str) -> Cycle:
        """Atomically persist the acceptance decision and publish READY/handoff.

        The ledger performs the decision row, cycle status and READY handoff in
        one SQLite transaction.  A crash cannot leave a READY cycle with no
        durable handoff/decision, and a replay cannot create a second READY
        handoff for the same cycle/head.
        """
        handoff_id = ready_handoff_id(cycle, acceptance_json)
        return self.ledger.commit_ready(
            cycle.cycle_id,
            cycle.head_sha,
            decision,
            acceptance_json,
            handoff_id,
        )

    def _acceptance(self, cycle: Cycle) -> tuple[bool, dict[str, object] | None, str]:
        """Return the authoritative AcceptanceHook decision for the current cycle."""
        try:
            accepted = self.acceptance.on_ready(cycle)
        except Exception as exc:  # noqa: BLE001 - acceptance must fail closed
            return False, None, f"acceptance-failed:{type(exc).__name__}"
        if not isinstance(accepted, Mapping) or accepted.get("ready") is not True:
            return False, None, "acceptance-not-ready"
        result = dict(accepted)
        for key, expected in self._ready_payload(cycle).items():
            if key == "merge_authorized" or key not in result:
                continue
            if type(result[key]) is not type(expected) or result[key] != expected:
                return False, None, "acceptance-binding-mismatch"
        if type(result.get("merge_authorized", False)) is not bool:
            return False, None, "acceptance-binding-mismatch"
        return True, result, ""

    def _evaluate(self, cycle: Cycle) -> CycleAction:
        if cycle.status in _TERM:
            return CycleAction(cycle.cycle_id, "NOOP", "terminal", cycle=cycle)
        if cycle.active_repair_id is not None:
            return CycleAction(cycle.cycle_id, "REPAIRING", "active-repair", cycle=cycle)
        if cycle.ci_state == "PASSED" and cycle.review_state == "PASSED" and cycle.ci_head == cycle.review_head == cycle.head_sha:
            def reject(reason: str, evidence: str) -> CycleAction:
                current = self.ledger.commit_ready(
                    cycle.cycle_id, cycle.head_sha, "REJECTED", evidence, "", rejection_reason=reason,
                )
                if current.head_sha != cycle.head_sha or current.status != "BLOCKED":
                    return CycleAction(cycle.cycle_id, "STALE", "ready-stale", cycle=current)
                return CycleAction(cycle.cycle_id, "BLOCKED", current.last_error, cycle=current)

            decision = self.ledger.get_ready_decision(cycle.cycle_id, cycle.head_sha)
            if decision is not None:
                if str(decision["decision"]) != "ACCEPTED":
                    return reject("acceptance-rejected-persisted", str(decision["acceptance_json"]))
                fresh = self._commit_ready(cycle, "ACCEPTED", str(decision["acceptance_json"]))
                if fresh.head_sha != cycle.head_sha or fresh.status != "READY" or not self._is_ready(fresh):
                    return CycleAction(cycle.cycle_id, "NOOP", "ready-stale", cycle=fresh)
                return CycleAction(
                    cycle.cycle_id,
                    "READY",
                    "persisted-acceptance-decision",
                    cycle=fresh,
                )
            ok, accepted, reason = self._acceptance(cycle)
            if not ok:
                payload = self._ready_payload(cycle)
                payload.update(reason={"reason": reason})
                return reject(reason, json.dumps(payload, sort_keys=True, separators=(",", ":")))
            payload = self._ready_payload(cycle)
            payload.update(accepted or {})
            acceptance_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
            fresh = self._commit_ready(cycle, "ACCEPTED", acceptance_json)
            if fresh.head_sha != cycle.head_sha or fresh.status != "READY" or not self._is_ready(fresh):
                return CycleAction(
                    cycle.cycle_id, "NOOP", "ready-stale", cycle=fresh
                )
            return CycleAction(
                cycle.cycle_id,
                "READY",
                "ci-and-review-passed",
                cycle=fresh,
            )
        # A durable FAILED wait is not a fresh authorization to repair: the
        # live event that produced it already went through admission and claim.
        # After a restart, re-emitting from the wait would duplicate an
        # economic attempt.  The live event path owns repairs.
        if cycle.ci_state == "FAILED" or cycle.review_state == "FAILED":
            return CycleAction(cycle.cycle_id, "WAIT", "awaiting-live-failure-signal", cycle=cycle)
        return CycleAction(cycle.cycle_id, "WAIT", "awaiting-evidence", cycle=cycle)

    def _is_ready(self, cycle: Cycle) -> bool:
        return (
            cycle.ci_state == "PASSED"
            and cycle.review_state == "PASSED"
            and cycle.ci_head == cycle.review_head == cycle.head_sha
            and cycle.active_repair_id is None
        )

    def _ready_payload(self, cycle: Cycle) -> dict[str, object]:
        return {
            "cycle_id": cycle.cycle_id,
            "task_id": cycle.task_id,
            "repo": cycle.repo,
            "pr": cycle.pr,
            "head_sha": cycle.head_sha,
            "ci_head": cycle.ci_head,
            "review_head": cycle.review_head,
            "repairs_used": cycle.repairs_used,
            "repeat_count": cycle.repeat_count,
            "workspace": cycle.workspace,
            "merge_authorized": False,
        }


@dataclass(frozen=True)
class _Signal:
    kind: str
    pr: int
    head_sha: str
    finding_id: str
    evidence_sha256: tuple[str, ...]
    detail: str
    source: str
    event_revision: str
    workflow: str = ""
    check_run_id: str = ""
    observed_at: int = 0
    run_attempt: int = 1

    @classmethod
    def from_mapping(cls, value: Mapping[str, object]) -> _Signal | None:
        try:
            pr_value = value["pr"]
            if type(pr_value) is not int:
                return None
            return cls(
                kind=str(value["kind"]),
                pr=pr_value,
                head_sha=str(value["head_sha"]),
                finding_id=str(value["finding_id"]),
                evidence_sha256=tuple(str(x) for x in value.get("evidence_sha256", ())),  # type: ignore[arg-type]
                detail=str(value.get("detail", "")),
                source=str(value.get("source", "")),
                event_revision=str(value["event_revision"]),
                workflow=str(value.get("workflow", "") or ""),
                check_run_id=str(value.get("check_run_id", "") or ""),
                observed_at=_as_int(value.get("observed_at", 0), 0),
                run_attempt=max(1, _as_int(value.get("run_attempt", 1), 1)),
            )
        except (KeyError, TypeError, ValueError):
            return None
