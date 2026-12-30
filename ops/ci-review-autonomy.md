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
| `pull_request_review.submitted` | Structured approval or change request by a trusted reviewer on the exact commit |
| `issue_comment`, `pull_request_review_comment` | `review_pass` / `review_fail` from a trusted receipt |
| `pull_request.synchronize` | head advance; active repair superseded |
| `pull_request.closed` | Verified merge → COMPLETE, unmerged closure → CLOSED, missing merge evidence → BLOCKED |

CI PASS and review PASS must be bound to the same current HEAD. A pass for an
different HEAD cannot complete this cycle. Native check suites use the nested
`updated_at` or `created_at`. Review order follows `submitted_at` (receipt
comments use `created_at`). A draft can receive a lower ID before a later
submission. IDs order otherwise simultaneous submissions. Receipt time at
the coordinator is recorded separately.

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
not create a second attempt. A pre-claim resource denial can resume on a later `drain()` with the original
evidence, explicit probes and a fresh authoritative HEAD check. An unrelated CI
pass cannot clear a failing check. A superseded attempt cannot update its successor. The repair ceiling (`max_repairs`) blocks endless repair
loops; the cycle becomes BLOCKED rather than looping.

## Completion and next issue

READY requires passing CI and review on the current HEAD. If configured, the
acceptance hook must return boolean `ready: true` and any supplied cycle and
commit identifiers must match. Recheck durable evidence before completion.
After verified completion and allowed integration the selector picks the
lowest-numbered open issue with all dependencies completed. Existing human
approval requirements still apply.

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

Run the offline checks from the repository root with the CI dependencies.

```sh
python -m pytest -q tests/herdr/test_ci_review_autonomy.py tests/herdr/test_state_machine_invariants.py
```

Record the tested commit, CI link, review outcomes and physical pilot status
in #53. A test count from an earlier commit cannot establish current readiness.
