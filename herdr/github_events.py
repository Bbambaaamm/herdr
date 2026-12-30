"""GitHub webhook adapter for the #53 autonomous CI/review cycle.

The adapter is a pure, fail-closed translator:

* the authorized transport is the GitHub webhook signature (``sha256=`` HMAC
  over the exact raw bytes);
* delivery identity is ``X-GitHub-Delivery``;
* the repository scope and policy are checked before any signal is produced;
* the event time must be present and within the configured freshness/skew
  window;
* only the supported event types are understood;
* review prose is never interpreted.  A review becomes a signal only through
  a strict :mod:`herdr.review_receipts` receipt from a trusted reviewer, or
  through the structured ``pull_request_review.submitted`` decision.

The adapter does not call GitHub, do not use the API, and do not schedule
anything.  It emits normalized signals for the durable cycle ledger.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .evidence import digest
from .review_receipts import (
    ReviewReceiptError,
    receipt_from_comment,
    receipt_from_review,
)

SCHEMA = "herdr-github-events-1"
MAX_BODY_BYTES = 1_048_576
MAX_SIGNALS = 64
_DELIVERY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,254}\Z")
_REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}/[A-Za-z0-9][A-Za-z0-9_.-]{0,63}\Z")
_HEX40 = re.compile(r"[0-9a-f]{40}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_SIGNATURE = re.compile(r"sha256=([0-9a-f]{64})\Z")
_SUPPORTED = {
    "workflow_run.completed",
    "check_suite.completed",
    "pull_request_review.submitted",
    "pull_request_review_comment",
    "issue_comment",
    "pull_request.synchronize",
    "pull_request.closed",
}
_CI_FAILURES = frozenset({"failure", "timed_out", "action_required"})
_CI_PASSES = frozenset({"success"})
_CI_IGNORED = frozenset({"cancelled", "skipped", "neutral", "stale", "pending", "queued"})


class GitHubEventError(ValueError):
    """Malformed or unauthenticated transport.  Never process such an event."""


@dataclass(frozen=True)
class GitHubEventConfig:
    allowed_repositories: frozenset[str]
    trusted_reviewers: frozenset[str]
    max_event_age_seconds: int = 86400
    max_future_skew_seconds: int = 300

    def __post_init__(self) -> None:
        if not self.allowed_repositories:
            raise GitHubEventError("no allowed repositories")
        for repo in self.allowed_repositories:
            if type(repo) is not str or _REPO.fullmatch(repo) is None:
                raise GitHubEventError("invalid allowed repository")
        if not self.trusted_reviewers:
            raise GitHubEventError("no trusted reviewers")
        for reviewer in self.trusted_reviewers:
            if type(reviewer) is not str or not re.fullmatch(
                    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})?", reviewer):
                raise GitHubEventError("invalid trusted reviewer")
        for name in ("max_event_age_seconds", "max_future_skew_seconds"):
            value = getattr(self, name)
            if type(value) is not int or value < 0:
                raise GitHubEventError(f"invalid {name}")


@dataclass(frozen=True)
class NormalizedSignal:
    """One normalized, exact-head fact extracted from a webhook payload."""

    kind: str  # ci_pass | ci_fail | review_pass | review_fail | synchronize | closed
    pr: int
    head_sha: str
    finding_id: str | None
    evidence_sha256: str
    detail: str
    source: str
    event_revision: str
    observed_at: int
    actor: str = ""
    workflow: str = ""
    check_run_id: str = ""
    run_attempt: int = 1

    def __post_init__(self) -> None:
        if self.kind not in {
            "ci_pass", "ci_fail", "review_pass", "review_fail",
            "synchronize", "closed",
        }:
            raise ValueError("invalid signal kind")
        if type(self.pr) is not int or self.pr <= 0:
            raise ValueError("invalid signal PR")
        if type(self.head_sha) is not str or _HEX40.fullmatch(self.head_sha) is None:
            raise ValueError("invalid signal HEAD")
        if type(self.evidence_sha256) is not str or _HEX64.fullmatch(self.evidence_sha256) is None:
            raise ValueError("invalid signal evidence")
        if type(self.event_revision) is not str or not self.event_revision:
            raise ValueError("invalid signal revision")
        if type(self.run_attempt) is not int or self.run_attempt < 1:
            raise ValueError("invalid signal run attempt")
        if self.finding_id is not None and (
                type(self.finding_id) is not str
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z", self.finding_id)):
            raise ValueError("invalid signal finding id")

    def to_record(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "pr": self.pr,
            "head_sha": self.head_sha,
            "finding_id": self.finding_id,
            "evidence_sha256": [self.evidence_sha256],
            "detail": self.detail,
            "source": self.source,
            "event_revision": self.event_revision,
            "observed_at": self.observed_at,
            "actor": self.actor,
            "workflow": self.workflow,
            "check_run_id": self.check_run_id,
            "run_attempt": self.run_attempt,
        }


@dataclass(frozen=True)
class GitHubEvent:
    delivery_id: str
    event_type: str
    action: str
    repository: str
    pr: int | None
    head_sha: str | None
    event_at: int
    received_at: int
    accepted: bool
    reason: str
    signals: tuple[NormalizedSignal, ...] = ()
    ignored: tuple[str, ...] = field(default_factory=tuple)
    payload: Mapping[str, Any] = field(default_factory=dict)

    @property
    def event_id(self) -> str:
        """Delivery-scoped identity; a redelivery is the same event."""
        return digest([SCHEMA, self.delivery_id, self.event_type, self.action,
                       self.repository, self.pr, self.head_sha, self.event_at])

    def to_record(self) -> dict[str, Any]:
        """Bridge form for the durable ledger/coordinator.

        The ledger stores scalars only; this keeps the adapter's public object
        usable without turning signals into a second transport format.
        """
        return {
            "delivery_id": self.delivery_id,
            "event_type": self.event_type,
            "action": self.action,
            "repository": self.repository,
            "pr": self.pr,
            "head_sha": self.head_sha,
            "event_at": self.event_at,
            "received_at": self.received_at,
            "accepted": self.accepted,
            "reason": self.reason,
            "signals": [s.to_record() for s in self.signals],
        }


def verify_signature(secret: str, raw: bytes, header: str | None) -> None:
    """Verify ``X-Hub-Signature-256`` over the exact raw body."""
    if type(secret) is not str or not secret:
        raise GitHubEventError("missing webhook secret")
    if type(header) is not str or _SIGNATURE.fullmatch(header) is None:
        raise GitHubEventError("invalid or missing signature header")
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"), raw, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, header):
        raise GitHubEventError("signature mismatch")


def _iso_to_epoch(value: Any) -> int | None:
    if type(value) is int and not isinstance(value, bool):
        return value if 0 <= value <= 253402300799 else None
    if type(value) is not str:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)  # noqa: UP017
    return int(parsed.timestamp())


def _event_at(payload: Mapping[str, Any], event_type: str) -> int | None:
    """Read the authoritative nested event/observation/completion timestamp.

    GitHub webhooks do not carry a top-level ``timestamp``; the CI events put
    their completion/observation time in the nested object.  Reading that
    nested value keeps real webhook payloads and the freshness gate aligned,
    even when a caller supplies a stale or synthetic top-level field.
    """
    candidates: list[Any] = []
    if event_type == "workflow_run.completed":
        run = payload.get("workflow_run")
        if isinstance(run, Mapping):
            candidates.append(run.get("updated_at"))
            candidates.append(run.get("created_at"))
    elif event_type == "check_suite.completed":
        suite = payload.get("check_suite")
        if isinstance(suite, Mapping):
            # Native suites report updated_at / created_at. Keep the earlier
            # completion fields for archived events from the offline adapter.
            candidates.extend(suite.get(key) for key in (
                "updated_at", "completed_at", "created_at", "started_at"
            ))
    elif event_type == "pull_request_review.submitted":
        review = payload.get("review")
        if isinstance(review, Mapping):
            candidates.append(review.get("submitted_at"))
    elif event_type in {"pull_request_review_comment", "issue_comment"}:
        comment = payload.get("comment")
        if isinstance(comment, Mapping):
            candidates.append(comment.get("created_at"))
    elif event_type in {"pull_request.synchronize", "pull_request.closed"}:
        pull_request = payload.get("pull_request")
        if isinstance(pull_request, Mapping):
            candidates.append(pull_request.get("updated_at"))
            candidates.append(pull_request.get("closed_at"))
    for candidate in candidates:
        parsed = _iso_to_epoch(candidate)
        if parsed is not None:
            return parsed
    return None


def _head_sha(payload: Mapping[str, Any], event_type: str) -> str | None:
    candidates: list[Any] = []
    if event_type == "workflow_run.completed":
        candidates.append((payload.get("workflow_run") or {}).get("head_sha"))
    elif event_type == "check_suite.completed":
        candidates.append((payload.get("check_suite") or {}).get("head_sha"))
    else:
        pr = payload.get("pull_request")
        if isinstance(pr, Mapping):
            candidates.append((pr.get("head") or {}).get("sha"))
        review = payload.get("review")
        if isinstance(review, Mapping):
            review_pr = review.get("pull_request")
            if isinstance(review_pr, Mapping):
                candidates.append((review_pr.get("head") or {}).get("sha"))
        comment = payload.get("comment")
        if isinstance(comment, Mapping):
            comment_pr = comment.get("pull_request")
            if isinstance(comment_pr, Mapping):
                candidates.append((comment_pr.get("head") or {}).get("sha"))
        issue = payload.get("issue")
        if isinstance(issue, Mapping):
            issue_pr = issue.get("pull_request")
            if isinstance(issue_pr, Mapping):
                candidates.append((issue_pr.get("head") or {}).get("sha"))
    for candidate in candidates:
        if type(candidate) is str and _HEX40.fullmatch(candidate) is not None:
            return candidate
    return None


def _pr_number(payload: Mapping[str, Any], head: str | None) -> int | None:
    if isinstance(payload.get("pull_request"), Mapping):
        pr = payload["pull_request"].get("number")
        if type(pr) is int and pr > 0:
            return pr
    if isinstance(payload.get("review"), Mapping):
        review_pr = payload["review"].get("pull_request")
        pr = review_pr.get("number") if isinstance(review_pr, Mapping) else None
        if type(pr) is int and pr > 0:
            return pr
    if isinstance(payload.get("comment"), Mapping):
        comment_pr = payload["comment"].get("pull_request")
        pr = comment_pr.get("number") if isinstance(comment_pr, Mapping) else None
        if type(pr) is int and pr > 0:
            return pr
    if isinstance(payload.get("issue"), Mapping):
        issue = payload["issue"]
        # A real issue_comment payload carries only a pull_request URL on the
        # issue, not a full PR object.  The PR number is the issue number.
        if type(issue.get("number")) is int and issue["number"] > 0:
            return issue["number"]
    for key in ("workflow_run", "check_suite"):
        obj = payload.get(key)
        if not isinstance(obj, Mapping):
            continue
        prs = obj.get("pull_requests")
        if type(prs) is not list:
            continue
        exact = [p for p in prs if isinstance(p, Mapping) and p.get("head", {}).get("sha") == head] \
            if head else []
        chosen = exact or [p for p in prs if isinstance(p, Mapping) and type(p.get("number")) is int]
        if chosen:
            number = chosen[0].get("number")
            if type(number) is int and number > 0:
                return number
    return None


def _evidence(*parts: Any) -> str:
    return digest([SCHEMA, *parts])


def _stable_definition(repo: str, *parts: Any) -> str:
    """Stable, numeric check-definition id (never a per-run instance id)."""
    value = int(hashlib.sha256(digest([repo, *parts]).encode()).hexdigest()[:15], 16)
    return str(value or 1)


def _app_identity(app: Any) -> str:
    if isinstance(app, Mapping):
        return str(app.get("slug") or app.get("id") or app.get("name") or "")
    return str(app or "")


def _check_run_signal(
    repo: str,
    pr: int,
    head: str,
    now: int,
    run: Mapping[str, Any],
    *,
    kind: str,
    detail: str,
    source: str,
    suite: Mapping[str, Any],
) -> NormalizedSignal | None:
    """Build a per-check signal with a stable check definition identity."""
    run_id = str(run.get("id") or "")
    name = run.get("name")
    if not run_id or type(name) is not str or not name:
        return None
    app = _app_identity(suite.get("app")) or _app_identity(run.get("app")) or None
    workflow, suite_name = _suite_scope(suite)
    # Keep the old key when no workflow or suite label is available.
    scope = (workflow, suite_name) if workflow or suite_name else ()
    definition = _stable_definition(repo, "check", name, app, *scope)
    evidence = _evidence("check_run", run_id, head, run.get("conclusion"), definition, name)
    return NormalizedSignal(
        kind=kind, pr=pr, head_sha=head, finding_id=definition,
        evidence_sha256=evidence, detail=detail, source=source,
        event_revision=run_id, observed_at=now, workflow=definition,
        check_run_id=run_id,
    )


def _suite_scope(suite: Mapping[str, Any]) -> tuple[str, str]:
    workflow = suite.get("workflow")
    if isinstance(workflow, Mapping):
        workflow = workflow.get("id") or workflow.get("path") or workflow.get("name")
    return str(suite.get("workflow_id") or workflow or ""), str(suite.get("name") or "")


def _suite_definition(repo: str, suite: Mapping[str, Any]) -> str:
    """Stable suite identity independent of the execution (suite) ID."""
    return _stable_definition(repo, "check-suite", _app_identity(suite.get("app")), *_suite_scope(suite))


def _ci_signal(payload: Mapping[str, Any], *, event_type: str, repo: str, pr: int,
               head: str, now: int) -> tuple[NormalizedSignal, ...]:
    if event_type == "workflow_run.completed":
        run = payload["workflow_run"]
        conclusion = run.get("conclusion")
        if conclusion not in _CI_PASSES | _CI_FAILURES:
            return ()
        if head != run.get("head_sha"):
            return ()
        definition = _stable_definition(
            repo, "workflow", str(run.get("workflow_id") or run.get("id")),
            run.get("name") or "",
        )
        run_id = str(run.get("id") or "")
        if not run_id:
            return ()
        attempt = run.get("run_attempt", 1)
        if type(attempt) is not int or attempt < 1:
            attempt = 1
        evidence = _evidence("workflow_run", run_id, head, conclusion, definition)
        kind = "ci_pass" if conclusion in _CI_PASSES else "ci_fail"
        return (NormalizedSignal(
            kind=kind, pr=pr, head_sha=head, finding_id=definition,
            evidence_sha256=evidence, detail=str(conclusion), source="workflow_run",
            event_revision=run_id, observed_at=now, actor="",
            workflow=definition, check_run_id=run_id, run_attempt=attempt,
        ),)

    suite = payload["check_suite"]
    conclusion = suite.get("conclusion")
    runs = suite.get("check_runs")
    if runs is not None and type(runs) is not list:
        return ()
    if not isinstance(runs, list):
        runs = []
    if head != suite.get("head_sha"):
        return ()
    for run in runs:
        if not isinstance(run, Mapping) or run.get("head_sha", head) != head:
            return ()
        app = run.get("app")
        parent = suite.get("app")
        if isinstance(app, Mapping) and isinstance(parent, Mapping) and any(
            app.get(k) is not None and parent.get(k) is not None and app[k] != parent[k]
            for k in ("id", "slug")
        ):
            return ()
    if conclusion in _CI_PASSES and all(
            isinstance(r, Mapping) and r.get("conclusion") in _CI_PASSES | {"skipped", "neutral"}
            for r in runs):
        suite_id = str(suite.get("id") or "")
        if not suite_id:
            return ()
        signals: list[NormalizedSignal] = []
        for run in runs[:MAX_SIGNALS]:
            if run.get("conclusion") not in _CI_PASSES:
                continue
            signal = _check_run_signal(
                repo, pr, head, now, run, kind="ci_pass", detail="success",
                source="check_run", suite=suite,
            )
            if signal is not None:
                signals.append(signal)
        if runs:
            # An ignored or invalid run cannot clear a prior failure.
            return tuple(signals)
        definition = _suite_definition(repo, suite)
        evidence = _evidence("check_suite", suite_id, head, "success", now)
        return (NormalizedSignal(
            kind="ci_pass", pr=pr, head_sha=head, finding_id=definition,
            evidence_sha256=evidence, detail="success", source="check_suite",
            event_revision=suite_id, observed_at=now, workflow=definition,
            check_run_id=suite_id,
        ),)
    failed = [r for r in runs if isinstance(r, Mapping)
              and r.get("conclusion") in _CI_FAILURES]
    if not failed:
        if conclusion in _CI_FAILURES:
            definition = _suite_definition(repo, suite)
            suite_id = str(suite.get("id") or "")
            if not suite_id:
                return ()
            evidence = _evidence("check_suite", suite_id, head, str(conclusion), now)
            return (NormalizedSignal(
                kind="ci_fail", pr=pr, head_sha=head, finding_id=definition,
                evidence_sha256=evidence, detail=str(conclusion),
                source="check_suite", event_revision=suite_id, observed_at=now,
                workflow=definition, check_run_id=suite_id,
            ),)
        return ()
    signals: list[NormalizedSignal] = []
    for run in failed[:MAX_SIGNALS]:
        signal = _check_run_signal(
            repo, pr, head, now, run, kind="ci_fail",
            detail=str(run.get("conclusion")), source="check_run", suite=suite,
        )
        if signal is not None:
            signals.append(signal)
    return tuple(signals)


def _review_signal(review: Mapping[str, Any], pull_request: Mapping[str, Any], *,
                   repo: str, pr: int, head: str, now: int,
                   reviewer: str, trusted: frozenset[str]) -> NormalizedSignal | None:
    if reviewer not in trusted:
        return None
    receipt = receipt_from_review(review, pull_request, reviewer=reviewer)
    if receipt is None or receipt.head_sha != head:
        return None
    kind = "review_pass" if receipt.verdict == "APPROVED" else "review_fail"
    return NormalizedSignal(
        kind=kind, pr=pr, head_sha=head, finding_id=receipt.finding_id,
        evidence_sha256=receipt.evidence_sha256, detail=receipt.verdict,
        source="pull_request_review", event_revision=str(receipt.review_id),
        observed_at=now, actor=reviewer, workflow="review",
        check_run_id=str(receipt.review_id),
    )


def _comment_signals(payload: Mapping[str, Any], *, event_type: str, repo: str,
                     pr: int, head: str, now: int,
                     trusted: frozenset[str],
                     pull_request: Mapping[str, Any] | None = None) -> tuple[NormalizedSignal, ...]:
    comment = payload.get("comment")
    if not isinstance(comment, Mapping):
        return ()
    reviewer = (comment.get("user") or {}).get("login")
    if type(reviewer) is not str:
        return ()
    pr_obj = pull_request
    if not isinstance(pr_obj, Mapping):
        issue = payload.get("issue")
        if isinstance(issue, Mapping) and isinstance(issue.get("pull_request"), Mapping):
            pr_obj = issue.get("pull_request")
        elif isinstance(issue, Mapping) and type(issue.get("number")) is int:
            pr_obj = issue
    if not isinstance(pr_obj, Mapping) and pr_obj is None:
        issue = payload.get("issue")
        if isinstance(issue, Mapping) and type(issue.get("number")) is int:
            pr_obj = issue
    if not isinstance(pr_obj, Mapping):
        return ()
    try:
        receipt = receipt_from_comment(comment, pr_obj, reviewer=reviewer)
    except (ReviewReceiptError, ValueError, TypeError, KeyError):
        return ()
    if receipt is None or receipt.reviewer not in trusted:
        return ()
    kind = "review_pass" if receipt.verdict == "APPROVED" else "review_fail"
    return (NormalizedSignal(
        kind=kind, pr=pr, head_sha=head, finding_id=receipt.finding_id,
        evidence_sha256=receipt.evidence_sha256, detail=receipt.verdict,
        source=event_type, event_revision=str(receipt.review_id),
        observed_at=now, actor=reviewer, workflow="review",
        check_run_id=str(receipt.review_id),
    ),)


_NATIVE_EVENT_ACTIONS = {
    ("workflow_run", "completed"): "workflow_run.completed",
    ("check_suite", "completed"): "check_suite.completed",
    ("pull_request_review", "submitted"): "pull_request_review.submitted",
    ("pull_request", "synchronize"): "pull_request.synchronize",
    ("pull_request", "closed"): "pull_request.closed",
}


def _normalize_event(event_type: str, action: str) -> str | None:
    """Normalize a native GitHub event/action pair before support checks.

    GitHub sends the activity name and action separately.  The integration's
    durable event vocabulary is the dotted internal form; native headers must
    be mapped before dispatch, not treated as opaque unknown names.
    """
    if event_type in _SUPPORTED:
        return event_type
    return _NATIVE_EVENT_ACTIONS.get((event_type, action))


def parse_event(
    raw: bytes,
    headers: Mapping[str, str],
    config: GitHubEventConfig,
    *,
    secret: str,
    now: int,
    received_at: int | None = None,
    head_resolver: Callable[[int], str | None] | None = None,
    pr_resolver: Callable[[int], Mapping[str, Any] | None] | None = None,
) -> GitHubEvent:
    """Verify, parse and normalize one raw webhook delivery.

    Raises :class:`GitHubEventError` only for unauthenticated/transport
    failure.  Policy rejections and ignored events are returned with
    ``accepted=False`` so the durable ledger can record why.
    """
    if type(raw) is not bytes or len(raw) > MAX_BODY_BYTES:
        raise GitHubEventError("invalid webhook body")
    verify_signature(secret, raw, headers.get("X-Hub-Signature-256"))
    delivery_id = headers.get("X-GitHub-Delivery")
    event_type = headers.get("X-GitHub-Event")
    if delivery_id is not None and _DELIVERY.fullmatch(delivery_id) is None:
        raise GitHubEventError("invalid delivery id")
    if type(delivery_id) is not str or delivery_id == "":
        raise GitHubEventError("missing delivery id")
    if type(event_type) is not str:
        raise GitHubEventError("missing event type")
    try:
        payload = json.loads(raw.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GitHubEventError("invalid webhook JSON") from exc
    if type(payload) is not dict:
        raise GitHubEventError("webhook payload must be an object")

    raw_action = payload.get("action")
    action = raw_action if type(raw_action) is str else ""
    normalized_event_type = _normalize_event(event_type, action)
    if normalized_event_type is None:
        # A well-formed transport event, but not this integration's business.
        return GitHubEvent(
            delivery_id=delivery_id,
            event_type=event_type,
            action=action,
            repository="",
            pr=None,
            head_sha=None,
            event_at=now,
            received_at=received_at if received_at is not None else now,
            accepted=False,
            reason="unsupported_event",
            payload=payload,
        )
    event_type = normalized_event_type

    repository_obj = payload.get("repository")
    repository = repository_obj.get("full_name") if isinstance(repository_obj, Mapping) else None
    if type(repository) is not str or _REPO.fullmatch(repository) is None:
        return GitHubEvent(delivery_id, event_type, action,
                           repository or "", None, None, now,
                           received_at if received_at is not None else now,
                           False, "invalid_repository", payload=payload)
    if repository not in config.allowed_repositories:
        return GitHubEvent(delivery_id, event_type, action,
                           repository, None, None, now,
                           received_at if received_at is not None else now,
                           False, "repository_not_allowed", payload=payload)

    event_at = _event_at(payload, event_type)
    if event_at is None:
        return GitHubEvent(delivery_id, event_type, action,
                           repository, None, None, now,
                           received_at if received_at is not None else now,
                           False, "missing_event_time", payload=payload)
    if event_at > now + config.max_future_skew_seconds:
        return GitHubEvent(delivery_id, event_type, action,
                           repository, None, None, event_at,
                           received_at if received_at is not None else now,
                           False, "future_event", payload=payload)
    if now - event_at > config.max_event_age_seconds:
        return GitHubEvent(delivery_id, event_type, action,
                           repository, None, None, event_at,
                           received_at if received_at is not None else now,
                           False, "stale_event", payload=payload)

    head = _head_sha(payload, event_type)
    pr = _pr_number(payload, head)
    resolved_pr = None
    if head is None and event_type in {"pull_request_review_comment", "issue_comment"} and type(pr) is int:
        if head_resolver is not None:
            resolved = head_resolver(pr)
            if type(resolved) is str and _HEX40.fullmatch(resolved) is not None:
                head = resolved
        if pr_resolver is not None:
            # Resolve once. An issue link is not a PR snapshot, and two reads
            # could bind a receipt to a different head after a push.
            enriched = pr_resolver(pr)
            if isinstance(enriched, Mapping):
                target = enriched.get("head")
                sha = target.get("sha") if isinstance(target, Mapping) else None
                if (type(enriched.get("number")) is int and enriched["number"] == pr
                        and type(sha) is str and _HEX40.fullmatch(sha) is not None
                        and (head is None or head == sha)):
                    resolved_pr = enriched
                    head = sha
                else:
                    head = None
    if (
        event_type in {"pull_request_review_comment", "issue_comment"}
        and payload.get("action") == "deleted"
    ):
        return GitHubEvent(
            delivery_id, event_type, action, repository, pr, head, event_at,
            received_at if received_at is not None else now, False,
            "ignored-deleted-comment", payload=payload,
        )
    if head is None or pr is None:
        return GitHubEvent(delivery_id, event_type, action,
                           repository, pr, head, event_at,
                           received_at if received_at is not None else now,
                           False, "missing_pr_or_head", payload=payload)

    signals: list[NormalizedSignal] = []
    ignored: list[str] = []

    if event_type == "pull_request.synchronize":
        signals.append(NormalizedSignal(
            kind="synchronize", pr=pr, head_sha=head, finding_id=None,
            evidence_sha256=_evidence("synchronize", head, pr),
            detail="synchronize", source="pull_request",
            event_revision=delivery_id, observed_at=now,
        ))
    elif event_type == "pull_request.closed":
        pr_obj = payload.get("pull_request") or {}
        merged = pr_obj.get("merged") is True
        signals.append(NormalizedSignal(
            kind="closed", pr=pr, head_sha=head, finding_id=None,
            evidence_sha256=_evidence("closed", head, pr, merged),
            detail="merged" if merged else "unmerged", source="pull_request",
            event_revision=delivery_id, observed_at=now,
        ))
    elif event_type in {"workflow_run.completed", "check_suite.completed"}:
        signals.extend(_ci_signal(payload, event_type=event_type, repo=repository,
                                  pr=pr, head=head, now=event_at))
    elif event_type == "pull_request_review.submitted":
        review = payload.get("review")
        pr_obj = payload.get("pull_request")
        if isinstance(review, Mapping) and isinstance(pr_obj, Mapping):
            reviewer = (review.get("user") or {}).get("login")
            if type(reviewer) is str:
                signal = _review_signal(
                    review, pr_obj, repo=repository, pr=pr, head=head, now=event_at,
                    reviewer=reviewer, trusted=config.trusted_reviewers,
                )
                if signal is not None:
                    signals.append(signal)
                else:
                    ignored.append("untrusted_or_stale_review")
    elif event_type in {"pull_request_review_comment", "issue_comment"}:
        review_pull_request = resolved_pr or payload.get("pull_request")
        if not isinstance(review_pull_request, Mapping):
            issue = payload.get("issue")
            link = issue.get("pull_request") if isinstance(issue, Mapping) else None
            if isinstance(link, Mapping) and "head" in link:
                review_pull_request = link
            elif link or event_type == "pull_request_review_comment":
                review_pull_request = {"number": pr, "head": {"sha": head}}
        if isinstance(review_pull_request, Mapping):
            target = review_pull_request.get("head")
            if (review_pull_request.get("number") != pr or not isinstance(target, Mapping)
                    or target.get("sha") != head):
                review_pull_request = {}
        signals.extend(_comment_signals(payload, event_type=event_type, repo=repository,
                                        pr=pr, head=head, now=event_at,
                                        trusted=config.trusted_reviewers,
                                        pull_request=review_pull_request))

    if not signals:
        return GitHubEvent(
            delivery_id, event_type, action, repository, pr, head, event_at,
            received_at if received_at is not None else now, False,
            "no_signal" if not ignored else "ignored",
            ignored=tuple(ignored), payload=payload,
        )
    return GitHubEvent(
        delivery_id, event_type, action, repository, pr, head, event_at,
        received_at if received_at is not None else now, True, "",
        signals=tuple(signals[:MAX_SIGNALS]), ignored=tuple(ignored), payload=payload,
    )


def _reject_constant(value: str) -> Any:
    raise ValueError(f"non-finite JSON number: {value}")
