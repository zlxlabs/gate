"""Disposition scope, single-round receipt helpers, and the PR round budget."""
from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path
from typing import Any, Sequence

_CONTRACT_NAME = "gate_convergence_contract"
_CONTRACT = sys.modules.get(_CONTRACT_NAME)
if _CONTRACT is None:
    _CONTRACT_SPEC = importlib.util.spec_from_file_location(
        _CONTRACT_NAME, Path(__file__).with_name("convergence_contract.py")
    )
    if _CONTRACT_SPEC is None or _CONTRACT_SPEC.loader is None:
        raise ImportError("convergence contract is unavailable")
    _CONTRACT = importlib.util.module_from_spec(_CONTRACT_SPEC)
    sys.modules[_CONTRACT_NAME] = _CONTRACT
    _CONTRACT_SPEC.loader.exec_module(_CONTRACT)

_RECEIPTS_NAME = "gate_disposition_receipts"
_RECEIPTS = sys.modules.get(_RECEIPTS_NAME)
if _RECEIPTS is None:
    _RECEIPTS_SPEC = importlib.util.spec_from_file_location(
        _RECEIPTS_NAME, Path(__file__).with_name("disposition_receipts.py")
    )
    if _RECEIPTS_SPEC is None or _RECEIPTS_SPEC.loader is None:
        raise ImportError("disposition receipt contract is unavailable")
    _RECEIPTS = importlib.util.module_from_spec(_RECEIPTS_SPEC)
    sys.modules[_RECEIPTS_NAME] = _RECEIPTS
    _RECEIPTS_SPEC.loader.exec_module(_RECEIPTS)

_DISPOSITIONS_NAME = "gate_dispositions"
_DISPOSITIONS = sys.modules.get(_DISPOSITIONS_NAME)
if _DISPOSITIONS is None:
    _DISPOSITIONS_SPEC = importlib.util.spec_from_file_location(
        _DISPOSITIONS_NAME, Path(__file__).with_name("dispositions.py")
    )
    if _DISPOSITIONS_SPEC is None or _DISPOSITIONS_SPEC.loader is None:
        raise ImportError("disposition decision module is unavailable")
    _DISPOSITIONS = importlib.util.module_from_spec(_DISPOSITIONS_SPEC)
    sys.modules[_DISPOSITIONS_NAME] = _DISPOSITIONS
    _DISPOSITIONS_SPEC.loader.exec_module(_DISPOSITIONS)

from gate_convergence_contract import (
    CANONICAL_AUDIT_DIGEST_FINDING_FIELDS, CANONICAL_AUDIT_DIGEST_SCOPE_FIELDS,
    COUNTEREVIDENCE_ARGV_CONTRACT_VERSION, COUNTEREVIDENCE_ARGV_TEMPLATE,
    COUNTEREVIDENCE_RERUN_TIMEOUT_S, DEFERRED_RECEIPT_REJECT_REASON,
    DISPOSITION_KINDS, DISPOSITION_REASON_DISPLAY_MAX, DISPOSITION_RECEIPT_KIND,
    DISPOSITION_RECEIPT_SCHEMA_VERSION, GATE_ACTION_ISSUANCE_ERROR,
    KNOWN_SEVERITIES, NEIGHBOR_LINE_TOLERANCE, NEIGHBOR_POLICY_SCOPE_FIELDS,
    P1_SEVERITIES, SUPPORTED_TIERS,
    CanonicalPrimary, ConvergenceError, DispositionAudit,
    DispositionReceipt, DispositionStatus, NeighborEvidence, ReceiptValidationError,
    Scope, ScopeValidationError, _GATE_ACTION, _approved_at_has_time,
    _audit_digest_errors, _bounded_disposition_text, _canonical_finding_sort_key,
    _canonical_json, _current_p1_keys, _decode_canonical_finding_key,
    _nonempty_text, _primary_finding_record, _receipt_audit_digest_matches,
    _sha256, _strict_int, _stable_primary_matches,
    canonical_audit_binding, canonical_audit_digest, canonical_finding_key,
    coverable_matches, counterevidence_argv_reason, deferred_gate_rejected,
    gate_coverable, gate_coverable_error, narrow_stable_key_matches_by_id,
    neighbor_finding_key,
)
from gate_disposition_receipts import (
    _behavior_gate_replay_reason, _counterevidence_reason, _tracking_issue_reason,
    parse_disposition_receipt,
)
from gate_dispositions import (
    _actionable_disposition_reason, _ambiguous_finding_key_status,
    _argv_matches_except_head, _consume_neighbor_disposition,
    _counterevidence_expired, _disposition_status, _legacy_disposition_stub,
    _neighbor_epoch_mismatch, _neighbor_evidence_for, _neighbor_primary_matches,
    _scope_errors, disposition_status, record_dispositions, validate_disposition_receipt,
)


def disposition_receipt_artifact_name(receipt: DispositionReceipt) -> str:
    """Reconstruct the producer artifact name bound to one receipt payload.

    The target component hashes finding_key AND finding_id: same-key
    receipts for distinct same-key P1s must not share an artifact name, or
    the dual-read merge (keyed by name) would drop one of them.
    """

    digest_prefix = receipt.audit_digest[:12]
    if receipt.finding_key:
        target_component = hashlib.sha256(
            _canonical_json([receipt.finding_key, receipt.finding_id])
        ).hexdigest()[:12]
    else:
        target_component = receipt.finding_id
    return (
        f"gate-disposition-receipt-v{DISPOSITION_RECEIPT_SCHEMA_VERSION}-"
        f"{receipt.epoch}-{digest_prefix}-{target_component}"
    )


def recorded_disposition_lines(audit: DispositionAudit) -> tuple[str, ...]:
    """Render bounded, evidence-linked audit lines for consumed receipts."""

    lines: list[str] = []
    for receipt in audit.recorded_receipts:
        target = receipt.finding_key or receipt.finding_id
        if receipt.disposition == "false-positive":
            evidence = receipt.counterevidence or {}
            pointer = _bounded_disposition_text(evidence.get("pointer", ""))
            command = _bounded_disposition_text(evidence.get("command", ""))
            rerun = evidence.get("gate_rerun")
            excerpt = rerun.get("excerpt") if isinstance(rerun, dict) else None
            output_value = excerpt if isinstance(excerpt, str) and excerpt.strip() else evidence.get("output", "")
            output = _bounded_disposition_text(output_value)
            evidence_text = f"pointer={pointer}; command={command}; output={output}"
        else:
            evidence_text = f"pointer={_bounded_disposition_text(receipt.tracking_issue or '')}"
        lines.append(
            f"disposition={receipt.disposition} finding={_bounded_disposition_text(target)} "
            f"{evidence_text} receipt={disposition_receipt_artifact_name(receipt)} "
            f"reason={_bounded_disposition_text(receipt.reason)}"
        )
    return tuple(lines)


_PR_ROUND_LIMIT_BY_TIER = {"personal": 5, "internal": 5, "saas": 12}


def validate_scope(scope: Scope) -> None:
    """Validate every scope guard and raise on any unknown or malformed one."""

    if not isinstance(scope, Scope):
        raise ScopeValidationError(f"scope must be Scope, got {type(scope).__name__}")
    errors = _scope_errors(scope)
    if errors:
        raise ScopeValidationError("invalid scope: " + "; ".join(errors))


def derive_epoch(scope: Scope) -> str:
    """Return the generation guard: SHA-256 of canonical Scope JSON."""

    validate_scope(scope)
    return _sha256(scope.as_dict())


def pr_round_budget(
    *,
    prior_run_ids: Sequence[int],
    current_run_id: int,
    current_eligible: bool,
    tier: str,
    history_status: str = "available",
) -> dict[str, Any]:
    """Derive the eligible primary count across all PR heads.

    A workflow rerun shares its run id with the original attempt, so run ids
    are the counting unit. History unavailability is a third state, never a
    zero-count alias.
    """
    if tier not in _PR_ROUND_LIMIT_BY_TIER:
        raise ConvergenceError(f"unsupported tier for PR round budget {tier!r}")
    if history_status not in {"available", "history_unavailable"}:
        raise ConvergenceError(f"invalid PR round history status {history_status!r}")
    if type(current_run_id) is not int or current_run_id <= 0:
        raise ConvergenceError("current_run_id must be a positive integer")
    if type(current_eligible) is not bool:
        raise ConvergenceError("current_eligible must be a boolean")
    limit = _PR_ROUND_LIMIT_BY_TIER[tier]
    if history_status == "history_unavailable":
        return {
            "history_status": "history_unavailable",
            "limit": limit,
            "terminal_decision": "history_unavailable",
        }
    run_ids: set[int] = set()
    for run_id in prior_run_ids:
        if type(run_id) is not int or run_id <= 0:
            raise ConvergenceError("prior run ids must be positive integers")
        run_ids.add(run_id)
    if current_eligible:
        run_ids.add(current_run_id)
    eligible_rounds = len(run_ids)
    return {
        "history_status": "available",
        "eligible_rounds": eligible_rounds,
        "limit": limit,
        "terminal_decision": "arbitration_required" if eligible_rounds >= limit else "collecting",
    }
