"""Trusted machine-readable review receipts.

A GitHub review or comment is untrusted prose.  It can only become a repair
signal when it carries a strict, machine-readable receipt whose schema, HEAD,
verdict and author are all bounded.  Prose around the receipt is ignored
entirely: no instruction, path, command or URL from a comment is ever
interpreted.
"""
from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .evidence import digest

SCHEMA = "herdr-review-receipt-1"
RECEIPT_MARKER = "herdr-review-receipt"
MAX_COMMENT_BYTES = 65536
_RECEIPT_RE = re.compile(
    rb"<!--\s*herdr-review-receipt\s*(\{.*?\})\s*-->", re.DOTALL
)
_HEX40 = re.compile(r"[0-9a-f]{40}\Z")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_VERDICTS = frozenset({"CHANGES_REQUESTED", "APPROVED"})


class ReviewReceiptError(ValueError):
    """A receipt-like comment failed the strict receipt contract."""


@dataclass(frozen=True)
class ReviewReceipt:
    """A validated receipt.  It is evidence of a review signal, not a command."""

    head_sha: str
    verdict: str
    finding_id: str
    review_id: int
    reviewer: str
    scope: str = "review"

    def __post_init__(self) -> None:
        if type(self.head_sha) is not str or _HEX40.fullmatch(self.head_sha) is None:
            raise ReviewReceiptError("invalid head")
        if self.verdict not in _VERDICTS:
            raise ReviewReceiptError("invalid verdict")
        if type(self.review_id) is not int or self.review_id <= 0:
            raise ReviewReceiptError("invalid review id")
        if type(self.reviewer) is not str or _TOKEN.fullmatch(self.reviewer) is None:
            raise ReviewReceiptError("invalid reviewer")
        if type(self.finding_id) is not str or _TOKEN.fullmatch(self.finding_id) is None:
            raise ReviewReceiptError("invalid finding id")
        if self.scope != "review":
            raise ReviewReceiptError("invalid scope")

    @property
    def evidence_sha256(self) -> str:
        return digest([SCHEMA, self.head_sha, self.verdict, self.finding_id,
                       self.review_id, self.reviewer, self.scope])

    def as_dict(self) -> dict[str, Any]:
        return {
            "receipt": RECEIPT_MARKER,
            "version": 1,
            "head": self.head_sha,
            "verdict": self.verdict,
            "finding_id": self.finding_id,
            "review_id": self.review_id,
            "reviewer": self.reviewer,
            "scope": self.scope,
        }


def _allowed(value: Any, key: str) -> Any:
    if type(value) is not str:
        raise ReviewReceiptError(f"invalid {key}")
    return value


def parse_review_receipt(body: str, *, reviewer: str) -> ReviewReceipt | None:
    """Return a validated receipt, or ``None`` when the comment is not one.

    Raises :class:`ReviewReceiptError` only when the body contains a receipt
    marker whose JSON is present but invalid.  The caller treats that as an
    untrusted comment and ignores it; it never executes or paraphrases it.
    """
    if type(body) is not str or len(body.encode("utf-8")) > MAX_COMMENT_BYTES:
        return None
    if RECEIPT_MARKER not in body:
        return None
    matches = _RECEIPT_RE.findall(body.encode("utf-8"))
    if len(matches) != 1:
        # Ambiguity is a reject, not a guess.
        if matches:
            raise ReviewReceiptError("ambiguous review receipt")
        return None
    try:
        raw = json.loads(matches[0].decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReviewReceiptError("invalid review receipt JSON") from exc
    if type(raw) is not dict:
        raise ReviewReceiptError("review receipt must be an object")
    required = {"receipt", "version", "head", "verdict", "finding_id",
                "review_id", "reviewer", "scope"}
    if set(raw) != required:
        raise ReviewReceiptError("unexpected review receipt fields")
    if raw["receipt"] != RECEIPT_MARKER or raw["version"] != 1:
        raise ReviewReceiptError("unsupported review receipt")
    if _allowed(raw["head"], "head") != raw["head"]:
        raise ReviewReceiptError("invalid head")
    if _allowed(raw["verdict"], "verdict") != raw["verdict"]:
        raise ReviewReceiptError("invalid verdict")
    if _allowed(raw["finding_id"], "finding_id") != raw["finding_id"]:
        raise ReviewReceiptError("invalid finding id")
    if type(raw["review_id"]) is not int or raw["review_id"] <= 0:
        raise ReviewReceiptError("invalid review id")
    if _allowed(raw["reviewer"], "reviewer") != raw["reviewer"]:
        raise ReviewReceiptError("invalid reviewer")
    if _allowed(raw["scope"], "scope") != raw["scope"]:
        raise ReviewReceiptError("invalid scope")
    if raw["reviewer"] != reviewer:
        raise ReviewReceiptError("review receipt author mismatch")
    return ReviewReceipt(
        head_sha=raw["head"],
        verdict=raw["verdict"],
        finding_id=raw["finding_id"],
        review_id=raw["review_id"],
        reviewer=raw["reviewer"],
        scope=raw["scope"],
    )


def receipt_from_review(
    review: Mapping[str, Any],
    pull_request: Mapping[str, Any],
    *,
    reviewer: str,
) -> ReviewReceipt | None:
    """Build a receipt from a structured ``pull_request_review.submitted``.

    Only ``APPROVED`` and ``CHANGES_REQUESTED`` are decisions.  The body is
    deliberately not read; the review ID and HEAD are the signal.
    """
    if not isinstance(review, Mapping) or not isinstance(pull_request, Mapping):
        return None
    raw_state = review.get("state")
    if not isinstance(raw_state, str):
        return None
    # GitHub emits lowercase structured review states; the receipt and
    # downstream verdicts are canonical uppercase.
    state = raw_state.strip().upper()
    if state not in _VERDICTS:
        return None
    review_id = review.get("id")
    pr = pull_request.get("number")
    head = (pull_request.get("head") or {}).get("sha")
    if type(review_id) is not int or review_id <= 0:
        return None
    if type(pr) is not int or pr <= 0:
        return None
    if type(head) is not str or _HEX40.fullmatch(head) is None:
        return None
    if type(reviewer) is not str or _TOKEN.fullmatch(reviewer) is None:
        return None
    commit_id = review.get("commit_id")
    if type(commit_id) is not str or _HEX40.fullmatch(commit_id) is None:
        return None
    if commit_id != head:
        return None
    return ReviewReceipt(
        head_sha=commit_id,
        verdict=state,
        finding_id=f"review-{review_id}",
        review_id=review_id,
        reviewer=reviewer,
        scope="review",
    )


def receipt_from_comment(
    comment: Mapping[str, Any],
    pull_request: Mapping[str, Any],
    *,
    reviewer: str,
) -> ReviewReceipt | None:
    """Validate a receipt embedded in an issue/PR comment.

    The comment body is untrusted input.  The only fields used are those in
    the strict receipt object; prose, links and commands are ignored.
    """
    if not isinstance(comment, Mapping) or not isinstance(pull_request, Mapping):
        return None
    body = comment.get("body")
    if type(body) is not str:
        return None
    try:
        receipt = parse_review_receipt(body, reviewer=reviewer)
    except ReviewReceiptError:
        return None
    if receipt is None:
        return None
    pr = pull_request.get("number")
    head = (pull_request.get("head") or {}).get("sha")
    if type(pr) is not int or pr <= 0:
        return None
    if type(head) is not str or _HEX40.fullmatch(head) is None:
        return None
    if receipt.head_sha != head:
        return None
    return receipt