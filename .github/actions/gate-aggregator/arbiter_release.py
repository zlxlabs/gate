#!/usr/bin/env python3
"""Fail-closed consumer of one arbiter-audit/v1 job output (#2649 card D2).

The aggregator calls ``consume_arbiter_release`` after it has the canonical
audit bytes in hand. A closed switch, a bad payload, or an overturn that fails
any binding check contributes nothing, so the terminal envelope stays identical
to a run with the switch off.

An overturn may come from another model family (preferred) or the same one
(allowed when no cross-family leg is available). Both families are copied onto
the released row as written, so the two can be told apart afterwards.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import zlib
from typing import Any

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_RELEASE_ITEM_FIELDS = (
    "finding_id", "producer_family", "arbiter_family", "author_reply_digest",
    "evidence_check_ids", "audit_sha256", "source_attempt",
)
_TURN_FAILURE_MARKERS = (
    "turn_failed", "turn_timeout", "turn_failure", "budget_exhausted",
)
# A GitHub job output is capped at 1 MB, so a real arbiter-audit/v1 write is far
# below this. A payload that inflates past it is a high-ratio stream, not a
# release, and must not be materialized in the aggregator's memory.
_MAX_RELEASE_PAYLOAD_BYTES = 4 * 1024 * 1024


def _release_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value) and value.strip() == value


def _decode_arbiter_release(payload_b64: str) -> tuple[dict[str, Any] | None, str | None]:
    """Decode the job-output bytes. A bad payload is a typed reject, not an exception."""
    try:
        inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
        # max_length stops the allocation one byte past the cap, so a high-ratio
        # stream is never materialized in full. Non-empty unconsumed_tail means
        # output beyond the cap is still pending; unused_data means bytes past
        # the gzip member; eof False means the stream was truncated.
        raw = inflater.decompress(
            base64.b64decode(payload_b64, validate=True),
            _MAX_RELEASE_PAYLOAD_BYTES + 1,
        )
        if (
            len(raw) > _MAX_RELEASE_PAYLOAD_BYTES
            or inflater.unconsumed_tail
            or inflater.unused_data
            or not inflater.eof
        ):
            return None, "release_payload_invalid"
        record = json.loads(raw)
    except (
        # zlib.error: a readable gzip header over a corrupt deflate stream.
        # RecursionError: pathologically nested JSON. The payload crosses a job
        # boundary, so none of these may take the required gate job down.
        OSError, ValueError, EOFError, zlib.error, RecursionError,
    ):
        return None, "release_payload_invalid"
    if not isinstance(record, dict):
        return None, "release_payload_invalid"
    return record, None


def _finding_index(audit: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    findings = (audit.get("result") or {}).get("findings") if isinstance(audit.get("result"), dict) else None
    index: dict[str, list[dict[str, Any]]] = {}
    if isinstance(findings, list):
        for finding in findings:
            if isinstance(finding, dict) and isinstance(finding.get("id"), str):
                index.setdefault(finding["id"], []).append(finding)
    return index


def _evidence_ok(record: dict[str, Any], finding_id: str, cited: Any) -> bool:
    """Independent evidence gate: a cited id must be this finding's own ok check with output."""
    if not isinstance(cited, list) or not cited or not all(isinstance(item, str) and item for item in cited):
        return False
    own: dict[str, dict[str, Any]] = {}
    # The payload is untrusted shape: a non-list here is "no evidence", never a crash.
    premises = record.get("premise_checks")
    if not isinstance(premises, list):
        return False
    for premise in premises:
        if not isinstance(premise, dict) or premise.get("id") != finding_id:
            continue
        checks = premise.get("checks")
        if not isinstance(checks, list):
            continue
        for check in checks:
            if isinstance(check, dict) and isinstance(check.get("id"), str):
                own[check["id"]] = check
    return any(
        (check := own.get(evidence_id)) is not None
        and check.get("status") == "ok"
        and isinstance(check.get("output_bytes"), int)
        and not isinstance(check.get("output_bytes"), bool)
        and check["output_bytes"] > 0
        for evidence_id in cited
    )


def _audit_unavailable(record: dict[str, Any]) -> str | None:
    reason = record.get("unavailable_reason")
    if reason is not None:
        return "arbiter_unavailable"
    if record.get("turn_failure") is not None:
        # Optional top-level key since gate-hub #2985: present only when an adapter
        # turn itself failed. The producer voids that round, but the consumer must
        # not rely on it: one failed turn disqualifies the whole payload.
        return "arbiter_turn_failure"
    decisions = record.get("decisions")
    if not isinstance(decisions, list):
        return "release_schema_invalid"
    for decision in decisions:
        if not isinstance(decision, dict):
            continue
        text = decision.get("reason") if isinstance(decision.get("reason"), str) else ""
        if any(marker in text for marker in _TURN_FAILURE_MARKERS):
            return "arbiter_turn_failure"
    return None


def _release_item(
    decision: dict[str, Any], *, audit_sha256: str, source_attempt: int,
    release_mode: str,
) -> dict[str, Any]:
    item = {
        "finding_id": decision["finding_id"],
        "producer_family": decision["producer_family"],
        "arbiter_family": decision["arbiter_family"],
        "evidence_check_ids": list(decision["evidence_check_ids"]),
        "audit_sha256": audit_sha256,
        "source_attempt": source_attempt,
    }
    if release_mode == "agent_comment":
        # Independent-verify items carry no digest key at all (there was no
        # author reply to digest), so downstream consumers must treat a
        # missing key as no digest. Agent-comment items always carry the
        # validated digest.
        item["author_reply_digest"] = decision.get("author_reply_digest")
    return item


# Callers that omit ``tier`` stay on the strictest policy: only must_respond
# overturns release. personal/internal may also release a block (gate-hub#3057);
# saas joins them (user ruling 2026-12-14, gate-hub#3110: the most severe tier
# releases on replayable evidence). Security / test_integrity findings never
# release on any tier (owner-protected categories, gate-hub#3110).
_BLOCK_RELEASE_TIERS = frozenset({"personal", "internal", "saas"})
_OWNER_PROTECTED_CATEGORIES = frozenset({"security", "test_integrity"})

# Producer-explicit release mode (gate-hub#3110): the enforce job's
# author_source, published as the ``release_mode`` job output. The consumer
# never infers mode from decision contents (that inference was the bypass
# on zlxlabs/gate#570): an unknown/empty mode releases nothing.
_RELEASE_MODES = frozenset({"agent_comment", "independent_verify"})
_MODE_REJECT_REASONS = frozenset({
    "release_mode_mismatch", "release_mode_unknown", "author_reply_digest_missing",
})


def _releasable_gate_actions(tier: str | None) -> frozenset[str]:
    if tier in _BLOCK_RELEASE_TIERS:
        return frozenset({"must_respond", "block"})
    return frozenset({"must_respond"})


def consume_arbiter_release(
    *,
    payload_b64: str,
    release_attempt: str,
    # Default "" keeps pre-existing callers fail-closed instead of raising:
    # an empty mode is unknown, so the whole payload is rejected below.
    release_mode: str = "",
    switch_state: str,
    audit: Any,
    audit_bytes: bytes | None,
    identity: Any,
    repository: str,
    audit_source_attempt: int | None,
    tier: str | None = None,
) -> dict[str, Any] | None:
    """Fail-closed consumer of one ``arbiter-audit/v1`` job output.

    Returns the terminal ``arbiter_release`` block only when at least one
    overturn survives every binding check. Any audit-level failure, a closed
    switch, or a payload that names nothing releasable returns None so the
    terminal envelope stays byte-identical to today. Per-finding rejects are
    kept only alongside a release that was actually consumed, except
    mode rejects (``release_mode_mismatch`` / ``release_mode_unknown`` /
    ``author_reply_digest_missing``), which are returned even with zero
    released so the reject reason stays visible in the release record;
    the terminal projection still drops an empty ``released`` list.
    ``release_mode`` is producer-explicit (the enforce job's
    ``author_source``): ``independent_verify`` rejects any digest-bearing
    decision, ``agent_comment`` requires a legal sha256 digest on every
    overturn, and anything else rejects the whole payload.
    """
    if switch_state != "1" or not payload_b64:
        return None
    record, payload_error = _decode_arbiter_release(payload_b64)
    if payload_error or record is None:
        return None
    if not isinstance(audit, dict) or audit_bytes is None or audit_source_attempt is None:
        return None
    digest = hashlib.sha256(audit_bytes).hexdigest()
    audit_reason = _audit_unavailable(record)
    bound = (
        record.get("schema") == "arbiter-audit/v1"
        and record.get("head_sha") == identity.head_sha
        and _SHA40_RE.fullmatch(identity.head_sha or "") is not None
        and record.get("repository") == repository
        and record.get("pr") == identity.pr
        and record.get("primary_audit_digest") == digest
        and _SHA256_RE.fullmatch(digest) is not None
        and release_attempt == str(audit_source_attempt)
        and audit_reason is None
    )
    if not bound:
        return None
    index = _finding_index(audit)
    seen: set[str] = set()
    released: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    decisions = record.get("decisions")
    if not isinstance(decisions, list):
        return None
    if release_mode not in _RELEASE_MODES:
        rejected_mode: list[dict[str, str]] = [
            {
                "finding_id": decision["finding_id"]
                if isinstance(decision.get("finding_id"), str) else "",
                "reason": "release_mode_unknown",
            }
            for decision in decisions
            if isinstance(decision, dict) and decision.get("decision") == "overturn"
        ]
        if not rejected_mode:
            rejected_mode = [{"finding_id": "", "reason": "release_mode_unknown"}]
        return {"released": [], "released_count": 0, "rejected": rejected_mode}
    if release_mode == "independent_verify":
        mismatched: list[dict[str, str]] = [
            {
                "finding_id": decision["finding_id"]
                if isinstance(decision.get("finding_id"), str) else "",
                "reason": "release_mode_mismatch",
            }
            for decision in decisions
            if isinstance(decision, dict) and "author_reply_digest" in decision
        ]
        if mismatched:
            return {"released": [], "released_count": 0, "rejected": mismatched}
    for decision in decisions:
        if not isinstance(decision, dict) or decision.get("decision") != "overturn":
            continue
        finding_id = decision.get("finding_id")
        matches = index.get(finding_id) if isinstance(finding_id, str) else None
        # The audit payload is untrusted shape: a non-string category (e.g. a
        # list/dict) is unhashable and would crash the frozenset lookup, so
        # the isinstance guard must run first and fail closed.
        category = matches[0].get("category") if matches else None
        reason = None
        if not isinstance(finding_id, str) or not finding_id:
            reason = "finding_id_invalid"
        elif finding_id in seen:
            reason = "duplicate_finding_id"
        elif matches is None:
            reason = "finding_not_in_audit"
        elif len(matches) != 1:
            reason = "finding_id_not_unique"
        elif matches[0].get("severity") == "blocker":
            reason = "blocker_not_releasable"
        elif matches[0].get("trigger_kind") == "measured":
            reason = "measured_not_releasable"
        elif not isinstance(category, str) or category in _OWNER_PROTECTED_CATEGORIES:
            reason = "owner_protected_category"
        elif matches[0].get("gate_action") not in _releasable_gate_actions(tier):
            reason = "not_must_respond"
        elif release_mode == "agent_comment" and (
            "author_reply_digest" not in decision
            or not _release_text(decision.get("author_reply_digest"))
            or _SHA256_RE.fullmatch(decision["author_reply_digest"]) is None
        ):
            # Mode comes from the producer, never from decision contents:
            # in agent_comment mode every overturn must carry a legal
            # sha256 digest. In independent_verify mode a present digest
            # already rejected the whole payload above, and an absent one
            # is that mode's shape; the evidence gate below is unchanged.
            reason = "author_reply_digest_missing"
        elif not _release_text(decision.get("producer_family")) or not _release_text(decision.get("arbiter_family")):
            reason = "family_missing"
        elif not _evidence_ok(record, finding_id, decision.get("evidence_check_ids")):
            reason = "evidence_gate_failed"
        seen.add(finding_id) if isinstance(finding_id, str) else None
        if reason is None:
            released.append(_release_item(
                decision, audit_sha256=digest, source_attempt=audit_source_attempt,
                release_mode=release_mode,
            ))
        else:
            rejected.append({"finding_id": finding_id if isinstance(finding_id, str) else "", "reason": reason})
    if not released:
        if any(item["reason"] in _MODE_REJECT_REASONS or item["reason"] in {
            "blocker_not_releasable", "measured_not_releasable"
        } for item in rejected):
            return {"released": [], "released_count": 0, "rejected": rejected}
        return None
    return {"released": released, "released_count": len(released), "rejected": rejected}

