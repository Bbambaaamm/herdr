"""Deterministic, offline Router v5 decision contract.

This module consumes the existing :mod:`herdr.capability` registry only.  It
never discovers providers, calls model APIs, or changes scheduler state.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Mapping, Sequence

from .capability import (
    CapabilityMatch,
    CapabilityRegistry,
    CapabilityRequirement,
    CapabilityScope,
    Reason,
    RuntimeStateSnapshot,
)
from .telemetry import EventType, TelemetryEvent

ROUTING_SCHEMA_VERSION = "1.0.0"
_TOKEN = re.compile(r"^[A-Za-z0-9._:/@+-]{1,256}$")


class RoutingError(ValueError):
    """Invalid routing contract input."""


class FailureKind(StrEnum):
    MODEL_NOT_FOUND = "MODEL_NOT_FOUND"
    INSUFFICIENT_CREDITS = "INSUFFICIENT_CREDITS"
    RATE_LIMITED = "RATE_LIMITED"
    RATE_LIMIT_QUOTA = "RATE_LIMIT_QUOTA"
    PROVIDER_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
    PROVIDER_SERVER_ERROR = "PROVIDER_SERVER_ERROR"
    AUTH_INVALID = "AUTH_INVALID"
    CAPABILITY_MISMATCH = "CAPABILITY_MISMATCH"
    TOOL_INCOMPATIBLE = "TOOL_INCOMPATIBLE"
    CONTEXT_LIMIT = "CONTEXT_LIMIT"
    TRANSPORT_TIMEOUT = "TRANSPORT_TIMEOUT"
    POLICY_DENIED = "POLICY_DENIED"
    BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
    UNKNOWN = "UNKNOWN"


# Kinds for which a *different approved candidate* may legally be tried.
# Authorization and budget denials are terminal: no timing guidance can
# authorize an alternative candidate.
RETRYABLE_FAILURES = frozenset({
    FailureKind.RATE_LIMITED,
    FailureKind.RATE_LIMIT_QUOTA,
    FailureKind.PROVIDER_UNAVAILABLE,
    FailureKind.PROVIDER_SERVER_ERROR,
    FailureKind.TRANSPORT_TIMEOUT,
    FailureKind.MODEL_NOT_FOUND,
    FailureKind.INSUFFICIENT_CREDITS,
    FailureKind.CAPABILITY_MISMATCH,
    FailureKind.TOOL_INCOMPATIBLE,
    FailureKind.CONTEXT_LIMIT,
})


class FailureScope(StrEnum):
    CANDIDATE_LOCAL = "candidate_local"
    ROUTING_WIDE = "routing_wide"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ScopeAttestation:
    """Trusted scope origin supplied by an existing policy/budget boundary."""

    executor_id: str
    scope: FailureScope
    source: str
    evidence_sha256: str

    def __post_init__(self) -> None:
        _token(self.executor_id, "executor_id")
        object.__setattr__(self, "scope", FailureScope(self.scope))
        _token(self.source, "scope source")
        if not re.fullmatch(r"[0-9a-f]{64}", self.evidence_sha256):
            raise RoutingError("scope evidence must be lowercase sha256")
        if self.scope is FailureScope.UNKNOWN:
            raise RoutingError("unknown scope cannot be attested")


    @classmethod
    def for_context(
        cls,
        executor_id: str,
        scope: FailureScope,
        source: str,
        registry_hash: str,
        requirement_hash: str,
    ) -> "ScopeAttestation":
        payload = {
            "executor_id": executor_id,
            "scope": FailureScope(scope).value,
            "source": source,
            "registry_hash": registry_hash,
            "requirement_hash": requirement_hash,
        }
        evidence = hashlib.sha256(
            json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return cls(executor_id, FailureScope(scope), source, evidence)

    def verifies(self, registry_hash: str, requirement_hash: str) -> bool:
        expected = self.for_context(
            self.executor_id, self.scope, self.source, registry_hash, requirement_hash
        )
        return self.evidence_sha256 == expected.evidence_sha256


# Mapping input order# use this explicit stable precedence; attempted_fallbacks is a sorted set.
_FAILURE_PRECEDENCE = {
    FailureKind.POLICY_DENIED: 90,
    FailureKind.BUDGET_EXCEEDED: 80,
    FailureKind.INSUFFICIENT_CREDITS: 70,
    FailureKind.AUTH_INVALID: 65,
    FailureKind.MODEL_NOT_FOUND: 60,
    FailureKind.CONTEXT_LIMIT: 55,
    FailureKind.TOOL_INCOMPATIBLE: 50,
    FailureKind.CAPABILITY_MISMATCH: 40,
    FailureKind.RATE_LIMIT_QUOTA: 35,
    FailureKind.RATE_LIMITED: 30,
    FailureKind.PROVIDER_UNAVAILABLE: 20,
    FailureKind.PROVIDER_SERVER_ERROR: 18,
    FailureKind.TRANSPORT_TIMEOUT: 15,
    FailureKind.UNKNOWN: 10,
}


def _token(value: str, field: str) -> None:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise RoutingError(f"{field} must be a safe token")


def _digest(value: Mapping[str, Any]) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return hashlib.sha256(raw).hexdigest()


@dataclass(frozen=True)
class RejectedCandidate:
    executor_id: str
    provider_id: str
    model: str
    reason: str
    failure: FailureKind | None = None
    scope: FailureScope = FailureScope.CANDIDATE_LOCAL

    def __post_init__(self) -> None:
        for name in ("executor_id", "provider_id", "model", "reason"):
            _token(getattr(self, name), name)
        if self.failure is not None:
            object.__setattr__(self, "failure", FailureKind(self.failure))
        object.__setattr__(self, "scope", FailureScope(self.scope))

    def to_json(self) -> dict[str, Any]:
        return {
            "executor_id": self.executor_id,
            "provider_id": self.provider_id,
            "model": self.model,
            "reason": self.reason,
            "failure": self.failure.value if self.failure else None,
            "scope": self.scope.value,
        }


@dataclass(frozen=True)
class RoutingDecision:
    """Versioned immutable result of one deterministic offline routing attempt."""

    policy_version: str
    registry_hash: str
    requirement_hash: str
    selected_model: str | None
    selected_provider: str | None
    selected_executor: str | None
    reasons: tuple[str, ...]
    rejected_candidates: tuple[RejectedCandidate, ...] = ()
    # Sorted executor IDs for prior failures; this is an unordered aggregate,
    # not an execution-order trace.
    attempted_fallbacks: tuple[str, ...] = ()
    failure: FailureKind | None = None
    failure_scope: FailureScope | None = None
    attempts: int = 0
    max_attempts: int = 1
    schema_version: str = ROUTING_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema_version != ROUTING_SCHEMA_VERSION:
            raise RoutingError("incompatible routing decision schema")
        for name in ("policy_version", "registry_hash", "requirement_hash"):
            _token(getattr(self, name), name)
        for name in ("selected_model", "selected_provider", "selected_executor"):
            value = getattr(self, name)
            if value is not None:
                _token(value, name)
        selected = (self.selected_model, self.selected_provider, self.selected_executor)
        if any(value is None for value in selected) and any(value is not None for value in selected):
            raise RoutingError("selected model, provider and executor must be all present or all absent")
        if self.selected_model is not None and self.failure is not None:
            raise RoutingError("selected route cannot carry a failure")
        if self.selected_model is None and self.failure is None:
            raise RoutingError("failed decision without selected route requires failure")
        if not isinstance(self.reasons, (tuple, list)) or not self.reasons:
            raise RoutingError("reasons must be non-empty")
        for reason in self.reasons:
            _token(reason, "reason")
        if not isinstance(self.rejected_candidates, (tuple, list)):
            raise RoutingError("rejected_candidates must be a sequence")
        rejected = tuple(self.rejected_candidates)
        if any(not isinstance(item, RejectedCandidate) for item in rejected):
            raise RoutingError("rejected_candidates must be typed")
        object.__setattr__(self, "rejected_candidates", rejected)
        attempted = tuple(self.attempted_fallbacks)
        for executor_id in attempted:
            _token(executor_id, "attempted_fallback")
        if len(attempted) != len(set(attempted)):
            raise RoutingError("attempted_fallbacks contains duplicates")
        object.__setattr__(self, "attempted_fallbacks", attempted)
        object.__setattr__(self, "reasons", tuple(self.reasons))
        if self.failure is not None:
            object.__setattr__(self, "failure", FailureKind(self.failure))
            object.__setattr__(self, "failure_scope", FailureScope(self.failure_scope or FailureScope.CANDIDATE_LOCAL))
        elif self.failure_scope is not None:
            raise RoutingError("failure_scope requires failure")
        if type(self.attempts) is not int or self.attempts < 0:
            raise RoutingError("attempts must be non-negative")
        if type(self.max_attempts) is not int or not 1 <= self.max_attempts <= 16:
            raise RoutingError("max_attempts must be bounded")
        if self.attempts > self.max_attempts:
            raise RoutingError("attempts cannot exceed max_attempts")

    @property
    def digest(self) -> str:
        return _digest(self.to_json(include_digest=False))

    def to_json(self, *, include_digest: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema_version": self.schema_version,
            "policy_version": self.policy_version,
            "registry_hash": self.registry_hash,
            "requirement_hash": self.requirement_hash,
            "selected_model": self.selected_model,
            "selected_provider": self.selected_provider,
            "selected_executor": self.selected_executor,
            "reasons": list(self.reasons),
            "rejected_candidates": [item.to_json() for item in self.rejected_candidates],
            "attempted_fallbacks": list(self.attempted_fallbacks),
            "failure": self.failure.value if self.failure else None,
            "failure_scope": self.failure_scope.value if self.failure_scope else None,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
        }
        if include_digest:
            data["decision_sha256"] = self.digest
        return data

    @classmethod
    def from_json(cls, raw: Mapping[str, Any], *, trusted: bool = True) -> "RoutingDecision":
        values = dict(raw)
        expected = values.pop("decision_sha256", None)
        if trusted and expected is None:
            raise RoutingError("trusted routing decision requires decision_sha256")
        values["reasons"] = tuple(values["reasons"])
        values["rejected_candidates"] = tuple(
            RejectedCandidate(
                executor_id=item["executor_id"],
                provider_id=item["provider_id"],
                model=item["model"],
                reason=item["reason"],
                failure=item.get("failure"),
                scope=item.get("scope", FailureScope.CANDIDATE_LOCAL),
            )
            for item in values["rejected_candidates"]
        )
        values["attempted_fallbacks"] = tuple(values.get("attempted_fallbacks", ()))
        decision = cls(**values)
        if expected is not None and expected != decision.digest:
            raise RoutingError("routing decision digest mismatch")
        return decision

    def to_telemetry_event(
        self,
        *,
        sequence: int,
        timestamp: str,
        issue: str,
        task_id: str,
        attempt: int,
        agent_id: str,
        role: str,
    ) -> TelemetryEvent:
        """Project the decision into the existing closed telemetry contract."""
        fallback = self.attempted_fallbacks
        event_type = EventType.MODEL_FALLBACK if fallback else EventType.MODEL_ROUTE
        return TelemetryEvent(
            sequence=sequence,
            timestamp=timestamp,
            event_type=event_type,
            issue=issue,
            task_id=task_id,
            attempt=attempt,
            agent_id=agent_id,
            role=role,
            provider=self.selected_provider,
            model=self.selected_model,
            router_decision=self.digest,
            fallback_chain=fallback,
            reason=self.reasons[0],
            blocker=self.failure.value if self.failure else None,
        )


def classify_failure(
    *,
    status_code: int | None = None,
    message: str = "",
    model_known: bool | None = None,
) -> FailureKind:
    """Classify provider observations without contacting a provider.

    Credit errors win over status-code heuristics so a 404 carrying an explicit
    insufficient-credit response cannot be misreported as a missing model.
    """
    text = message.lower()
    # Explicit authorization and budget denials are terminal for the stated
    # candidate and must not be masked by transport/status heuristics.
    if "policy denied" in text or "permission denied" in text:
        return FailureKind.POLICY_DENIED
    if "budget exceeded" in text or "budget limit" in text:
        return FailureKind.BUDGET_EXCEEDED
    if status_code == 403:
        return FailureKind.POLICY_DENIED
    if status_code == 402:
        return FailureKind.BUDGET_EXCEEDED
    if status_code == 401:
        return FailureKind.AUTH_INVALID
    if any(term in text for term in ("insufficient credit", "insufficient funds", "credit exhausted",
                                     "credits exhausted", "billing limit", "payment required")):
        return FailureKind.INSUFFICIENT_CREDITS
    if status_code == 429 or any(term in text for term in ("rate limit", "too many requests")):
        # A 429 is transient fair-share throttling unless the provider states the
        # quota itself is exhausted; the two need different recovery budgets.
        if any(term in text for term in ("quota exhausted", "quota depleted", "daily quota",
                                         "monthly quota", "limit reached", "quota reached")):
            return FailureKind.RATE_LIMIT_QUOTA
        if "quota exceeded" in text:
            return FailureKind.RATE_LIMIT_QUOTA
        return FailureKind.RATE_LIMITED
    if any(term in text for term in ("model not found", "unknown model", "no such model",
                                     "model does not exist")) or (status_code == 404 and model_known is False):
        return FailureKind.MODEL_NOT_FOUND
    if any(term in text for term in ("context length", "context window", "context limit",
                                     "maximum context", "too many tokens", "token limit exceeded")):
        return FailureKind.CONTEXT_LIMIT
    if any(term in text for term in ("tool call not supported", "unsupported tool", "tool not supported",
                                     "tool incompatible", "tools are not supported")):
        return FailureKind.TOOL_INCOMPATIBLE
    if any(term in text for term in ("timeout", "timed out", "deadline exceeded")):
        return FailureKind.TRANSPORT_TIMEOUT
    if status_code == 500:
        return FailureKind.PROVIDER_SERVER_ERROR
    if status_code in (502, 503, 504) or any(term in text for term in ("provider unavailable",
                                                                         "service unavailable",
                                                                         "temporarily unavailable",
                                                                         "upstream timeout")):
        return FailureKind.PROVIDER_UNAVAILABLE
    if "capability mismatch" in text:
        return FailureKind.CAPABILITY_MISMATCH
    return FailureKind.UNKNOWN


def classify_failure_scope(message: str) -> FailureScope:
    """Classify whether an explicit denial applies to one candidate or the route."""
    text = message.lower()
    if any(term in text for term in ("task-wide", "routing-wide", "global policy", "all candidates", "entire task")):
        return FailureScope.ROUTING_WIDE
    if any(term in text for term in ("candidate-local", "candidate local", "single candidate", "this candidate")):
        return FailureScope.CANDIDATE_LOCAL
    return FailureScope.UNKNOWN


def _reason_failure(reason: Reason) -> FailureKind:
    if reason in (Reason.POLICY_DENIED, Reason.DATA_POLICY_DENIED):
        return FailureKind.POLICY_DENIED
    if reason is Reason.BUDGET_EXCEEDED:
        return FailureKind.BUDGET_EXCEEDED
    if reason is Reason.RATE_LIMITED:
        return FailureKind.RATE_LIMITED
    if reason is Reason.RUNTIME_UNAVAILABLE:
        return FailureKind.PROVIDER_UNAVAILABLE
    return FailureKind.CAPABILITY_MISMATCH


def _scope_for_failure(
    executor_id: str,
    failure: FailureKind,
    scopes: Mapping[str, FailureScope],
    attestations: Mapping[str, ScopeAttestation],
    registry_hash: str,
    requirement_hash: str,
) -> FailureScope:
    if failure is FailureKind.UNKNOWN:
        raise RoutingError("unknown failure cannot authorize fallback: " + executor_id)
    explicit = scopes.get(executor_id)
    if failure in (FailureKind.POLICY_DENIED, FailureKind.BUDGET_EXCEEDED):
        # Terminal policy/budget denials are fail-closed unless an existing
        # trusted boundary proves otherwise. Caller-supplied scope metadata and
        # attestations are descriptive only and cannot authorize fallback here.
        raise RoutingError(
            "terminal policy or budget denial has no trusted boundary; fallback disabled: "
            + executor_id
        )
    if explicit is FailureScope.UNKNOWN:
        raise RoutingError("failure scope is uncertain and cannot authorize fallback: " + executor_id)
    return explicit or FailureScope.CANDIDATE_LOCAL


def _terminal_failure(
    failed: Mapping[str, FailureKind], rejections: Sequence[Any]
) -> FailureKind:
    candidates = list(failed.values())
    candidates.extend(_reason_failure(item.reason) for item in rejections)
    if not candidates:
        return FailureKind.CAPABILITY_MISMATCH
    return max(candidates, key=lambda item: (_FAILURE_PRECEDENCE[item], item.value))


def _model_for(registry: CapabilityRegistry, match: CapabilityMatch) -> str:
    caps = {item.id: item for item in registry.snapshot.capabilities}
    return caps[match.capability_id].spec_id


def _rejection_for_registry(
    registry: CapabilityRegistry,
    executor_id: str | None,
    reason: Reason,
) -> RejectedCandidate:
    executors = {item.id: item for item in registry.snapshot.executors}
    providers = {item.id: item for item in registry.snapshot.providers}
    caps = {item.id: item for item in registry.snapshot.capabilities}
    if executor_id is None or executor_id not in executors:
        return RejectedCandidate(
            executor_id="unknown",
            provider_id="unknown",
            model="unknown",
            reason=reason.value,
            failure=_reason_failure(reason),
        )
    executor = executors[executor_id]
    return RejectedCandidate(
        executor_id=executor.id,
        provider_id=executor.provider_id,
        model=caps[executor.capability_id].spec_id,
        reason=reason.value,
        failure=_reason_failure(reason),
        scope=(FailureScope.UNKNOWN if reason in (Reason.POLICY_DENIED, Reason.DATA_POLICY_DENIED, Reason.BUDGET_EXCEEDED)
               else FailureScope.CANDIDATE_LOCAL),
    )


def select_route(
    registry: CapabilityRegistry,
    requirement: CapabilityRequirement,
    policy: CapabilityScope,
    runtime_state: Sequence[RuntimeStateSnapshot],
    *,
    at: str,
    policy_version: str,
    max_attempts: int = 1,
    failed_executors: Mapping[str, FailureKind] | None = None,
    failed_scopes: Mapping[str, FailureScope] | None = None,
    scope_attestations: Mapping[str, ScopeAttestation] | None = None,
) -> RoutingDecision:
    """Select a route from the existing registry, deterministically and offline."""
    if max_attempts < 1 or max_attempts > 16:
        raise RoutingError("max_attempts must be between 1 and 16")
    failed = {key: FailureKind(value) for key, value in (failed_executors or {}).items()}
    scopes = {key: FailureScope(value) for key, value in (failed_scopes or {}).items()}
    attestations = dict(scope_attestations or {})
    if set(scopes) - set(failed) or set(attestations) - set(failed):
        raise RoutingError("scope metadata contains an executor without a failure")
    if any(not isinstance(item, ScopeAttestation) for item in attestations.values()):
        raise RoutingError("scope_attestations must be typed")
    result = registry.candidates(requirement, policy, tuple(runtime_state), at=at)
    resolved_scopes = {
        executor_id: _scope_for_failure(
            executor_id, failure, scopes, attestations,
            result.registry_hash, requirement.hash,
        )
        for executor_id, failure in failed.items()
    }
    known_ids = {item.id for item in registry.snapshot.executors}
    rejection_by_id = {item.executor_id: item.reason for item in result.rejections if item.executor_id}
    eligible_ids = {item.executor_id for item in result.matches}
    runtime_reasons = {Reason.RUNTIME_UNAVAILABLE, Reason.RUNTIME_STALE, Reason.RUNTIME_MISSING, Reason.RATE_LIMITED}
    invalid_failed = sorted(
        executor_id for executor_id in failed
        if executor_id not in known_ids
        or (executor_id not in eligible_ids and rejection_by_id.get(executor_id) not in runtime_reasons)
    )
    if invalid_failed:
        raise RoutingError("failed executor is not compatible with the current routing context: " + ",".join(invalid_failed))
    routing_wide = any(resolved_scopes[executor_id] is FailureScope.ROUTING_WIDE
                       for executor_id in failed)
    rejected = [_rejection_for_registry(registry, item.executor_id, item.reason) for item in result.rejections]
    for executor_id, failure in sorted(failed.items()):
        match = next((item for item in result.matches if item.executor_id == executor_id), None)
        if match is not None:
            rejected.append(RejectedCandidate(
                executor_id=executor_id,
                provider_id=match.provider_id,
                model=_model_for(registry, match),
                reason="fallback:" + failure.value,
                failure=failure,
                scope=resolved_scopes[executor_id],
            ))
        else:
            executor = next(item for item in registry.snapshot.executors if item.id == executor_id)
            provider = next(item for item in registry.snapshot.providers if item.id == executor.provider_id)
            capability = next(item for item in registry.snapshot.capabilities if item.id == executor.capability_id)
            rejected.append(RejectedCandidate(
                executor_id=executor.id,
                provider_id=provider.id,
                model=capability.spec_id,
                reason="fallback:" + failure.value,
                failure=failure,
                scope=resolved_scopes[executor_id],
            ))
    exhausted = len(failed) >= max_attempts or routing_wide
    available = [] if exhausted else [item for item in result.matches if item.executor_id not in failed]
    # candidates() retains the authorized price order when alternative models are requested.
    if available and len(available) > 0:
        chosen = available[0]
        model = _model_for(registry, chosen)
        reasons = ("preferred_provider" if chosen.preference_score else
                   "lowest_known_candidate_cost" if requirement.alternative_capabilities else
                   "deterministic_registry_order",)
        if failed:
            reasons = reasons + ("bounded_fallback",)
        return RoutingDecision(
            policy_version=policy_version,
            registry_hash=result.registry_hash,
            requirement_hash=requirement.hash,
            selected_model=model,
            selected_provider=chosen.provider_id,
            selected_executor=chosen.executor_id,
            reasons=reasons,
            rejected_candidates=tuple(rejected),
            attempted_fallbacks=tuple(sorted(failed)),
            attempts=min(len(failed) + 1, max_attempts),
            max_attempts=max_attempts,
        )
    if failed or result.rejections:
        failure = _terminal_failure(failed, result.rejections)
    elif requirement.legacy_model_hints and not available:
        failure = FailureKind.MODEL_NOT_FOUND
    else:
        failure = FailureKind.CAPABILITY_MISMATCH
    reasons = tuple(item.reason for item in rejected) or ("no_compatible_candidate",)
    rejection_failures = [_reason_failure(item.reason) for item in result.rejections]
    if routing_wide:
        terminal_scope = FailureScope.ROUTING_WIDE
    elif rejection_failures and all(item in (FailureKind.POLICY_DENIED, FailureKind.BUDGET_EXCEEDED)
                                    for item in rejection_failures):
        # Candidate-set observations do not prove a task-wide boundary.
        terminal_scope = FailureScope.UNKNOWN
    elif any(item in (FailureKind.POLICY_DENIED, FailureKind.BUDGET_EXCEEDED)
             for item in rejection_failures):
        terminal_scope = FailureScope.UNKNOWN
    else:
        terminal_scope = FailureScope.CANDIDATE_LOCAL
    return RoutingDecision(
        policy_version=policy_version,
        registry_hash=result.registry_hash,
        requirement_hash=requirement.hash,
        selected_model=None,
        selected_provider=None,
        selected_executor=None,
        reasons=reasons,
        rejected_candidates=tuple(rejected),
        attempted_fallbacks=tuple(sorted(failed)),
        failure=failure,
        failure_scope=terminal_scope,
        attempts=min(len(failed), max_attempts),
        max_attempts=max_attempts,
    )


def bounded_fallback(
    registry: CapabilityRegistry,
    requirement: CapabilityRequirement,
    policy: CapabilityScope,
    runtime_state: Sequence[RuntimeStateSnapshot],
    *,
    at: str,
    policy_version: str,
    failed_executors: Mapping[str, FailureKind],
    failed_scopes: Mapping[str, FailureScope] | None = None,
    scope_attestations: Mapping[str, ScopeAttestation] | None = None,
    max_attempts: int = 3,
) -> RoutingDecision:
    """Retry only compatible registry candidates and stop at a fixed bound."""
    if len(failed_executors) >= max_attempts:
        return select_route(
            registry, requirement, policy, runtime_state, at=at,
            policy_version=policy_version, max_attempts=max_attempts,
            failed_executors=failed_executors, failed_scopes=failed_scopes,
            scope_attestations=scope_attestations,
        )
    return select_route(
        registry, requirement, policy, runtime_state, at=at,
        policy_version=policy_version, max_attempts=max_attempts,
        failed_executors=failed_executors, failed_scopes=failed_scopes,
            scope_attestations=scope_attestations,
    )


# --- Retry timing -----------------------------------------------------------
#
# Router v5 stays the only routing authority, so retry timing is derived here
# from the provider's own headers instead of delegating to the Hermes native
# fallback chain (which Herdr deliberately keeps empty for managed tasks).

RETRY_WAIT_CAP_SECONDS = 900.0
_BACKOFF_BASE_SECONDS = 1.0
_BACKOFF_CAP_SECONDS = 60.0


@dataclass(frozen=True)
class RetryGuidance:
    """One normalized, bounded wait before the next attempt."""

    retryable: bool
    wait_seconds: float | None
    source: str
    raw: str | None = None

    def __post_init__(self) -> None:
        if type(self.retryable) is not bool:
            raise RoutingError("retryable must be boolean")
        if self.retryable and self.wait_seconds is None:
            raise RoutingError("retryable guidance requires a wait")
        if self.wait_seconds is not None:
            if type(self.wait_seconds) is not float or not 0.0 <= self.wait_seconds <= RETRY_WAIT_CAP_SECONDS:
                raise RoutingError("retry wait must be a bounded float")
        if not self.retryable and self.wait_seconds is not None:
            raise RoutingError("non-retryable guidance cannot carry a wait")
        if self.source not in (
            "none", "retry_after", "reset_timestamp", "backoff",
            "deadline_exceeded", "unknown",
        ):
            raise RoutingError("unknown retry guidance source")

    def to_json(self) -> dict[str, Any]:
        return {
            "retryable": self.retryable,
            "wait_seconds": self.wait_seconds,
            "source": self.source,
            "raw": self.raw,
        }

    @classmethod
    def from_json(cls, value: Mapping[str, Any]) -> "RetryGuidance":
        retryable = value.get("retryable")
        if type(retryable) is not bool:
            raise RoutingError("retryable must be a JSON boolean")
        wait = value.get("wait_seconds")
        if wait is not None and type(wait) is not float:
            raise RoutingError("wait_seconds must be a JSON number or null")
        source = value.get("source")
        if not isinstance(source, str):
            raise RoutingError("retry source must be text")
        raw = value.get("raw")
        if raw is not None and not isinstance(raw, str):
            raise RoutingError("retry raw hint must be text or null")
        return cls(retryable=retryable, wait_seconds=wait, source=source, raw=raw)


def parse_retry_after(value: Any, *, at: float) -> float | None:
    """Normalize a Retry-After header (delta-seconds or HTTP date) to seconds.

    The returned value is deliberately *unbounded*: whether the wait is legal is
    decided by ``plan_retry`` against the retry cap and the task deadline, so an
    over-cap hint can never be silently shortened into an earlier attempt.
    """
    raw = _parse_retry_after_raw(value, at=at)
    return raw


def _parse_retry_after_raw(value: Any, *, at: float) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = float(value)
        return seconds if seconds >= 0.0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if re.fullmatch(r"[0-9]+", text):
        return float(text)
    parsed = _parse_http_date(text)
    if parsed is None:
        return None
    delta = parsed - at
    return delta if delta >= 0.0 else None


def normalize_reset_timestamp(value: Any, *, at: float) -> float | None:
    """Normalize a provider reset hint (epoch seconds or ISO-8601) to seconds.

    Unbounded for the same reason as ``parse_retry_after``; a timezone-naive
    timestamp is rejected rather than silently assumed to be UTC.
    """
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        delta = float(value) - at
        return delta if delta >= 0.0 else None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if re.fullmatch(r"[0-9]+(\.[0-9]+)?", text):
        delta = float(text) - at
        return delta if delta >= 0.0 else None
    parsed = _parse_iso8601(text)
    if parsed is None:
        return None
    delta = parsed - at
    return delta if delta >= 0.0 else None


def bounded_backoff(attempt: int, *, seed: str = "") -> float:
    """Deterministic, capped exponential backoff with bounded jitter."""
    if type(attempt) is not int or attempt < 1:
        raise RoutingError("backoff attempt must be a positive integer")
    exponent = min(attempt - 1, 5)
    base = min(_BACKOFF_BASE_SECONDS * (2 ** exponent), _BACKOFF_CAP_SECONDS)
    jitter = 0.0
    if seed:
        digest = hashlib.sha256(seed.encode("utf-8")).digest()
        jitter = (int.from_bytes(digest[:8], "big") % 1000) / 1000.0
    return base + (jitter if base < _BACKOFF_CAP_SECONDS else 0.0)


def plan_retry(
    *,
    failure: FailureKind,
    retry_after: Any = None,
    reset_at: Any = None,
    at: float,
    attempt: int,
    deadline: float | None = None,
    seed: str = "",
) -> RetryGuidance:
    """Choose one legal wait for a failed attempt, or declare it terminal.

    Explicit provider guidance wins; a normalized reset timestamp is honoured
    next; otherwise a bounded backoff is used.  A hint that exceeds the retry
    cap is *not* shortened: without a durable deferral store the only legal
    outcomes are waiting the full capped time inside the deadline or
    terminating, so an over-cap hint fails closed instead of producing an
    earlier attempt.
    """
    if type(at) is not float or not 0.0 < at < 4102444800.0:
        raise RoutingError("retry reference time must be a POSIX epoch float")
    if failure not in RETRYABLE_FAILURES:
        return RetryGuidance(False, None, "none")
    if deadline is not None:
        if type(deadline) is not float or deadline <= at:
            return RetryGuidance(False, None, "deadline_exceeded")
        remaining = deadline - at
    else:
        remaining = RETRY_WAIT_CAP_SECONDS
    for source, raw_value in (
        ("retry_after", retry_after),
        ("reset_timestamp", reset_at),
    ):
        if raw_value is None:
            continue
        wait = (
            parse_retry_after(raw_value, at=at)
            if source == "retry_after"
            else normalize_reset_timestamp(raw_value, at=at)
        )
        if wait is None:
            continue
        if wait > RETRY_WAIT_CAP_SECONDS or wait > remaining:
            return RetryGuidance(False, None, "deadline_exceeded", raw=str(raw_value))
        return RetryGuidance(True, wait, source, raw=str(raw_value))
    wait = min(bounded_backoff(attempt, seed=seed), remaining)
    if wait <= 0.0:
        return RetryGuidance(False, None, "deadline_exceeded")
    return RetryGuidance(True, wait, "backoff")


def _parse_http_date(value: str) -> float | None:
    from email.utils import parsedate_to_datetime

    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


def _parse_iso8601(value: str) -> float | None:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        from datetime import datetime

        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.timestamp()


@dataclass(frozen=True)
class ShadowCostComparison:
    """Read-only price/quality probe, NEVER an executable RoutingDecision.

    All quality flags are caller-declared synthetic evidence. No provider
    request, reservation, charging, or scheduler handoff is authorized here.
    """
    registry_hash: str
    requirement_hash: str
    baseline_decision_sha256: str
    baseline_executor_id: str | None
    baseline_quote_microusd: int | None
    shadow_executor_id: str | None
    shadow_quote_microusd: int | None
    hypothetical_quote_gap_microusd: int | None
    status: str
    quality_basis: str = "synthetic_declared_only"

    def to_json(self) -> dict[str, Any]:
        return {
            "schema_version": "herdr-router-v5-cost-shadow-1",
            "registry_hash": self.registry_hash,
            "requirement_hash": self.requirement_hash,
            "baseline_decision_sha256": self.baseline_decision_sha256,
            "baseline_executor_id": self.baseline_executor_id,
            "baseline_quote_microusd": self.baseline_quote_microusd,
            "shadow_executor_id": self.shadow_executor_id,
            "shadow_quote_microusd": self.shadow_quote_microusd,
            "hypothetical_quote_gap_microusd": self.hypothetical_quote_gap_microusd,
            "status": self.status,
            "quality_basis": self.quality_basis,
            "actual_token_savings": None,
            "actual_cost_savings_microusd": None,
            "quality_verified_live": False,
            "may_execute": False,
        }


def compare_cost_aware_shadow(
    registry: CapabilityRegistry,
    requirement: CapabilityRequirement,
    policy: CapabilityScope,
    runtime_state: Sequence[RuntimeStateSnapshot],
    *,
    at: str,
    policy_version: str,
    synthetic_quality_pass: Mapping[str, bool],
) -> ShadowCostComparison:
    """Compare cheapest *eligible* synthetic quote without granting a route.

    Reuses exactly the existing capability/privacy/availability/budget filter.
    The default select_route remains completely unchanged. A missing/stale
    quote or incomplete quality declarations blocks this shadow comparison,
    rather than being interpreted as zero cost or acceptable quality.
    """
    baseline = select_route(
        registry, requirement, policy, runtime_state,
        at=at, policy_version=policy_version,
    )
    eligible = registry.candidates(
        requirement, policy, tuple(runtime_state), at=at,
    )
    ids = {match.executor_id for match in eligible.matches}
    if not isinstance(synthetic_quality_pass, Mapping):
        raise RoutingError("shadow quality declarations must be a mapping")
    if set(synthetic_quality_pass) != ids or any(
        type(value) is not bool for value in synthetic_quality_pass.values()
    ):
        raise RoutingError("synthetic quality declarations must exactly cover eligible executors")
    states = {state.executor_id: state for state in runtime_state}
    prices: dict[str, int] = {}
    for match in eligible.matches:
        state = states[match.executor_id]
        price = state.estimated_cost_microusd
        if (state.requirement_hash != requirement.hash or type(price) is not int
                or price < 0):
            return ShadowCostComparison(
                eligible.registry_hash, requirement.hash, baseline.digest,
                baseline.selected_executor, None, None, None, None,
                "BLOCKED_UNKNOWN_QUOTE",
            )
        prices[match.executor_id] = price
    if baseline.selected_executor is None or baseline.selected_executor not in prices:
        return ShadowCostComparison(
            eligible.registry_hash, requirement.hash, baseline.digest,
            baseline.selected_executor, None, None, None, None,
            "BLOCKED_NO_BASELINE",
        )
    baseline_price = prices[baseline.selected_executor]
    quality_pass = [
        executor_id for executor_id in sorted(ids)
        if synthetic_quality_pass[executor_id]
    ]
    if not quality_pass:
        return ShadowCostComparison(
            eligible.registry_hash, requirement.hash, baseline.digest,
            baseline.selected_executor, baseline_price, None, None, None,
            "BLOCKED_NO_QUALITY_PASS",
        )
    cheapest = min(quality_pass, key=lambda executor_id: (prices[executor_id], executor_id))
    price = prices[cheapest]
    return ShadowCostComparison(
        eligible.registry_hash, requirement.hash, baseline.digest,
        baseline.selected_executor, baseline_price, cheapest, price,
        baseline_price - price,
        "SYNTHETIC_COMPARISON_ONLY",
    )
