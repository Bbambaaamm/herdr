# CI/review continuation (#53)

Minimal native integration layer for the existing GitHub intake, EventEnvelope,
TaskGraph, scheduler, admission gate, and execution recovery. This is not a new
scheduler, queue, timer, or model session.

## Scenario

Historical reproducible scenario: **PR #279**, repository `Bbambaaamm/herdr`,
original HEAD `a`*40, post-repair HEAD `b`*40. The offline tests drive this
cycle with the real adapter, durable SQLite ledger, admission gate, coordinator,
and the real `SchedulerRepairDispatcher` (scheduler is stubbed only at the
spawn/record boundary).

## Components

- `herdr/github_events.py` — authenticated GitHub event adapter. Verifies the
  transport signature, repository scope, PR/HEAD, delivery/event identity,
  timestamp/policy, and normalizes the supported event kinds into a
  `GitHubEvent` with signals. Comment and review bodies are untrusted input.
- `herdr/ci_review_autonomy.py` — durable waiting ledger and recovery
  coordinator. It owns cycle state, waits, repairs, handoffs, and the decision
  to submit a bounded repair through the existing admission/execution path.
- `herdr/review_receipts.py` — trusted review-receipt parsing for issue comments
  and review comments. A receipt is valid only with a trusted reviewer, the
  exact HEAD, a supported verdict, and an unambiguous marker.
- `SchedulerRepairDispatcher` — builds a bounded child proposal (exact HEAD,
  finding ID, evidence hash, failing checks) and submits it through the existing
  `DynamicChildScheduler` / admission path. No transcript is passed.

## Events

| Event | Signal |
| --- | --- |
| `workflow_run.completed`, `check_suite.completed` | `ci_pass` / `ci_fail` |
| `pull_request_review.submitted`, `pull_request_review_comment` | `review_pass` / `review_fail` from a trusted receipt |
| `issue_comment` | `review_pass` / `review_fail` from a trusted receipt |
| `pull_request.synchronize` | head advance; active repair superseded |
| `pull_request.closed` | merged + current HEAD ready → COMPLETE; otherwise CLOSED |

CI PASS and review PASS must be bound to the same current HEAD. A pass for an
older HEAD is stale, never a completion.

## Durable waiting state

After a PR is sent, the cycle remains in the ledger while waiting for CI/review.
Waiting does not run a model session and does not consume model tokens. The
cycle preserves task ID, budget, attempt count, fence, workspace binding,
parent role/tools/permissions, and execution evidence. A restart reopens the
same ledger and drains non-terminal cycles without inventing events or creating
a second economic attempt on an UNKNOWN delivery.

## Automatic repair

On a relevant CI failure or review finding, in order:

1. verify the exact current HEAD;
2. verify the owner of the original work;
3. deduplicate by delivery/HEAD/finding;
4. check remaining budget and permission;
5. check eligible-host capacity and model availability;
6. build a bounded finding context (no full transcript);
7. submit through the existing admission and execution path;
8. verify actual takeover (fence, parent, child ownership);
9. require new exact-head CI and review after the fix.

If submission is UNKNOWN, the repair stays UNKNOWN and the next delivery does
not create a second attempt. A new, distinct failure after the wait can resume
the durable wait. The repair ceiling (`max_repairs`) blocks endless repair
loops; the cycle becomes BLOCKED rather than looping.

## Completion and next issue

When current-HEAD CI and review both pass, the cycle is READY. A merged PR with
current-HEAD readiness completes as COMPLETE; an unmerged PR closes. Human
approval is still required where the acceptance policy says so. After verified
completion and allowed integration, the selector picks the next dependency-ready
issue; it does not start a second concurrent implementation task.

## Safety matrix covered by offline tests

Duplicate webhook/delivery; stale review; review for an old HEAD; restart during
waiting; Hermes outage/restart; model unavailable; no capacity; concurrent CI and
review signals; forged/untrusted receipt comment; budget exhaustion; UNKNOWN
submission; repair ceiling; head advance/supersede; closed merged/unmerged;
bounded child objective/ownership/tool subset/worktree binding. No test calls a
model or network.

## Physical pilot (not run in this session)

The definition of done also requires one separately authorized physical pilot:
Issue → Hermes → PR → CI/review FAIL → automatic repair → fix → new exact-head
CI/review PASS → acceptance gate, plus restart and next authorized issue. That
pilot requires explicit human authorization, a real GitHub secret/token, a
staging target, and access to the real CI/review providers. It was not started
here because it is an external, live, potentially paid/irreversible action and
the current session has no such authorization. The offline layer is ready for
that pilot; the pilot record and any live outcome must be produced by an
explicitly authorized operator session.

## Verification

- `tests/herdr/test_ci_review_autonomy.py`: 32 passed (offline, no model/network).
- Focused relevant suite: 156 passed (`test_ci_review_autonomy`, `test_scheduler`,
  `test_taskgraph`, `test_admission`).
- `test_work_budget_runtime.py` has one environment-only failure: AF_UNIX path
  too long in the pytest temp path, unrelated to this change.
- Full repo collection is blocked by missing optional dependencies and stale
  duplicate test basenames (`issue-45-*`, `tools/offline_case_source/overlays`),
  not by this change.
