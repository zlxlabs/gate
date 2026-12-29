"""Pure gate decision, audit validation, and terminal envelope construction."""
from __future__ import annotations

import importlib.util
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Optional, Sequence

_MODELS_NAME = "gate_aggregate_models"
_MODELS = sys.modules.get(_MODELS_NAME)
if _MODELS is None:
    _MODELS_SPEC = importlib.util.spec_from_file_location(
        _MODELS_NAME, Path(__file__).with_name("aggregate_models.py")
    )
    assert _MODELS_SPEC and _MODELS_SPEC.loader
    _MODELS = importlib.util.module_from_spec(_MODELS_SPEC)
    sys.modules[_MODELS_NAME] = _MODELS
    _MODELS_SPEC.loader.exec_module(_MODELS)
_PROJECTION_NAME = "gate_disposition_projection"
_PROJECTION = sys.modules.get(_PROJECTION_NAME)
if _PROJECTION is None:
    _PROJECTION_SPEC = importlib.util.spec_from_file_location(
        _PROJECTION_NAME, Path(__file__).with_name("disposition_projection.py")
    )
    assert _PROJECTION_SPEC and _PROJECTION_SPEC.loader
    _PROJECTION = importlib.util.module_from_spec(_PROJECTION_SPEC)
    sys.modules[_PROJECTION_NAME] = _PROJECTION
    _PROJECTION_SPEC.loader.exec_module(_PROJECTION)
_CONVERGENCE_NAME = "gate_convergence_from_aggregate"
_CONVERGENCE = sys.modules.get(_CONVERGENCE_NAME)
if _CONVERGENCE is None:
    _CONVERGENCE_SPEC = importlib.util.spec_from_file_location(
        _CONVERGENCE_NAME, Path(__file__).with_name("convergence.py")
    )
    assert _CONVERGENCE_SPEC and _CONVERGENCE_SPEC.loader
    _CONVERGENCE = importlib.util.module_from_spec(_CONVERGENCE_SPEC)
    sys.modules[_CONVERGENCE_NAME] = _CONVERGENCE
    _CONVERGENCE_SPEC.loader.exec_module(_CONVERGENCE)
_GATE_ACTION_NAME = "gate_action_from_aggregate"
_GATE_ACTION = sys.modules.get(_GATE_ACTION_NAME)
if _GATE_ACTION is None:
    _GATE_ACTION_SPEC = importlib.util.spec_from_file_location(
        _GATE_ACTION_NAME, Path(__file__).with_name("gate_action.py")
    )
    assert _GATE_ACTION_SPEC and _GATE_ACTION_SPEC.loader
    _GATE_ACTION = importlib.util.module_from_spec(_GATE_ACTION_SPEC)
    sys.modules[_GATE_ACTION_NAME] = _GATE_ACTION
    _GATE_ACTION_SPEC.loader.exec_module(_GATE_ACTION)

from gate_aggregate_models import (  # noqa: E402
    CALLER_CHECKS_DOMAIN, GATE_RESULT_DOMAIN, IDENTITY_QUINTUPLE,
    PRIMARY_RESULT_DOMAIN, PRIMARY_SKIP_REASON_DOMAIN, PRIMARY_VERDICT_DOMAIN,
    PREFLIGHT_RESULT_DOMAIN, QUALITY_RESULT_DOMAIN, RUNNER_DOMAIN,
    SYNTHETIC_STATUS_ARTIFACT_MISSING, SYNTHETIC_STATUS_TIMED_OUT,
    TERMINAL_CLASSIFICATION_DOMAIN, TERMINAL_PRIMARY_VERDICT_DOMAIN,
    TERMINAL_REASON_DOMAIN, Identity, Outcome, _IDENTITY_INT_FIELDS,
    _is_strict_int,
)
from gate_disposition_projection import (  # noqa: E402
    empty_disposition_receipt_audit, project_disposition_receipt_audit,
)


def build_terminal_envelope(
    *, repository: str, identity: Identity, quality_result: str, primary_result: str, review_expected: bool,
    is_draft: bool, runner: str, outcome: Outcome,
) -> dict[str, Any]:
    """Build the versioned machine-readable gate terminal envelope."""
    if outcome.classification not in TERMINAL_CLASSIFICATION_DOMAIN or outcome.reason_code not in TERMINAL_REASON_DOMAIN or outcome.gate_result not in GATE_RESULT_DOMAIN:
        raise ValueError("terminal field is outside the finite domain")
    if outcome.skip_reason not in (None,) + PRIMARY_SKIP_REASON_DOMAIN:
        raise ValueError("primary skip reason is outside the finite domain")
    if outcome.primary_verdict is not None and outcome.primary_verdict not in TERMINAL_PRIMARY_VERDICT_DOMAIN:
        raise ValueError("terminal primary_verdict is outside the finite domain")
    envelope = {
        "schema_version": 1, "kind": "gate_terminal", "repository": repository,
        "repository_id": identity.repository_id, "pr_number": identity.pr, "run_id": identity.run_id,
        "run_attempt": identity.run_attempt, "head_sha": identity.head_sha,
        "quality_result": quality_result,
        "primary_result": primary_result,
        "skip_reason": outcome.skip_reason,
        "review_expected": review_expected,
        "is_draft": is_draft,
        "runner": runner,
        "gate_result": outcome.gate_result,
        "classification": outcome.classification,
        "reason_code": outcome.reason_code,
        "audit": {"available": outcome.audit_available, "source_attempt": outcome.audit_source_attempt if outcome.audit_available else None, "artifact_name": outcome.audit_artifact_name if outcome.audit_available else None},
        "disposition_receipt_consumption": project_disposition_receipt_audit(
            outcome.disposition_audit,
        ),
    }
    if outcome.disposition_scan_issues:
        envelope["disposition_receipt_consumption"].update(
            scan_complete=False, scan_issues=list(outcome.disposition_scan_issues),
        )
    if outcome.arbiter_release is not None:
        envelope["arbiter_release"] = outcome.arbiter_release
    if outcome.primary_verdict is not None:
        envelope["primary_verdict"] = outcome.primary_verdict
    if outcome.convergence is not None:
        envelope["convergence"] = dict(outcome.convergence)
    if outcome.recorded_disposition_claims:
        envelope["recorded_disposition_claims"] = list(outcome.recorded_disposition_claims)
    if outcome.convergence_shadow is not None:
        envelope["convergence_shadow"] = dict(outcome.convergence_shadow)
    if outcome.finding_relation is not None:
        envelope["finding_relation"] = outcome.finding_relation
    return envelope

_CONVERGENCE_SCOPE_FIELDS = (
    "base_sha", "diff_digest", "policy_version", "policy_digest",
    "caller_sha", "reusable_workflow_sha",
)

_canonical_p1_findings = _GATE_ACTION.p1_findings

def _convergence_scope_from_audit(
    audit: Any, identity: Identity,
) -> tuple[Optional[Any], tuple[str, ...]]:
    """Project the complete immutable Scope carried by a canonical audit."""
    if not isinstance(audit, dict):
        return None, ()
    missing_fields = tuple(sorted(field for field in _CONVERGENCE_SCOPE_FIELDS if field not in audit))
    if missing_fields:
        return None, missing_fields
    return _CONVERGENCE.Scope(
        repository_id=identity.repository_id,
        pr_number=identity.pr,
        base_sha=audit["base_sha"],
        head_sha=identity.head_sha,
        diff_digest=audit["diff_digest"],
        policy_version=audit["policy_version"],
        policy_digest=audit["policy_digest"],
        tier=audit.get("tier") if audit.get("tier") in _CONVERGENCE.SUPPORTED_TIERS else "internal",
        caller_sha=audit["caller_sha"],
        reusable_workflow_sha=audit["reusable_workflow_sha"],
    ), ()

def validate_audit_identity(record: Any, identity: Identity) -> list[str]:
    """Independent, minimal-but-strict structural check — NOT a
    re-implementation of gate-hub's validate_primary_record (that full schema
    validation already ran once, inside review-primary, before this record
    was ever written). This aggregator only needs to confirm what it must
    itself trust before basing a merge decision on the downloaded file: it
    parses as an object, it is a primary_review record at schema_version 1
    (this aggregator is the only writer of synthetic_primary records — a
    downloaded synthetic_primary would mean something upstream is badly
    confused), the verdict is a known value, the identity quintuple matches
    the current run/PR/head with EXACT types (rejecting e.g. a bool where an
    int is required; an earlier source run_attempt is valid but a future one
    is rejected), and — for verdicts that name a reviewer — that the
    reviewer field is actually populated.
    """
    if not isinstance(record, dict):
        return [f"primary audit is not a JSON object (top-level type: {type(record).__name__})"]
    errors: list[str] = []

    if record.get("kind") != "primary_review":
        errors.append(f"unexpected audit kind {record.get('kind')!r} (expected 'primary_review')")

    schema_version = record.get("schema_version")
    if type(schema_version) is not int or schema_version not in {1, 2}:
        errors.append(f"schema_version must be exactly int 1 or 2, got {schema_version!r}")

    verdict = record.get("verdict")
    if verdict not in PRIMARY_VERDICT_DOMAIN:
        errors.append(f"verdict {verdict!r} is not in the accepted domain {PRIMARY_VERDICT_DOMAIN!r}")

    expected = identity.as_dict()
    for key in IDENTITY_QUINTUPLE:
        value = record.get(key)
        if key in _IDENTITY_INT_FIELDS:
            if not _is_strict_int(value):
                errors.append(
                    f"{key} must be a genuine int (not bool/str/other), got {value!r} ({type(value).__name__})"
                )
                continue
        else:  # head_sha
            if not (isinstance(value, str) and value):
                errors.append(f"{key} must be a non-empty string, got {value!r} ({type(value).__name__})")
                continue
        if key == "run_attempt":
            if value > expected[key]:
                errors.append(
                    f"identity mismatch on 'run_attempt': audit={value!r} "
                    f"exceeds current run_attempt={expected[key]!r}"
                )
            continue
        if value != expected[key]:
            errors.append(f"identity mismatch on {key!r}: audit={value!r} expected={expected[key]!r}")

    if isinstance(verdict, str) and verdict in ("pass", "fail", "unavailable"):
        reviewer = record.get("reviewer")
        if not isinstance(reviewer, str) or not reviewer:
            errors.append(f"reviewer must be a non-empty string when verdict is {verdict!r}, got {reviewer!r}")

    return errors

def build_synthetic_audit(*, identity: Identity, status: str, reason: str) -> dict[str, Any]:
    """Best-effort synthetic audit trail shaped like gate-hub's
    contracts.build_synthetic_primary (kind/schema_version/status/reason/
    verdict/attempts/shadow_mode/expected_shadows + the identity quintuple
    this aggregator actually knows). Fields build_synthetic_primary also
    carries but this workflow-side aggregator has no way to derive
    (base_sha, diff_digest, policy_version, policy_digest, registry_commit,
    caller_sha, reusable_workflow_sha, job_id, reviewer) are deliberately
    OMITTED rather than fabricated — per the plan's "Caller / reusable
    workflow boundary", policy resolution belongs to gate-hub, not this
    aggregator. This record is a workflow-side Step Summary audit trail, not
    a drop-in replacement for gate-hub's canonical schema or ledger input.
    """
    if status not in (SYNTHETIC_STATUS_TIMED_OUT, SYNTHETIC_STATUS_ARTIFACT_MISSING):
        raise ValueError(f"invalid synthetic status: {status!r}")
    payload = identity.as_dict()
    payload.update(
        {
            "kind": "synthetic_primary",
            "schema_version": 1,
            "status": status,
            "reason": reason,
            "verdict": None,
            "attempts": [],
            "shadow_mode": "detached",
            "expected_shadows": [],
        }
    )
    return payload

def _applied_arbiter_release(block: Any) -> dict[str, Any] | None:
    """Envelope block for a release that already passed consumer checks.

    ``None`` (missing, empty, or malformed) leaves the disposition audit and the
    terminal envelope untouched. The aggregator owns the fail-closed checks;
    this only projects a non-empty ``released`` list onto the outcome.
    """
    if not isinstance(block, dict):
        return None
    released = block.get("released")
    if not isinstance(released, list) or not released:
        return None
    if not all(
        isinstance(item, dict) and isinstance(item.get("finding_id"), str) and item["finding_id"]
        for item in released
    ):
        return None
    rejected = block.get("rejected")
    if not isinstance(rejected, list):
        rejected = []
    return {
        "released": list(released),
        "released_count": len(released),
        "rejected": list(rejected),
    }


def evaluate(
    *,
    quality_result: str,
    primary_result: str,
    runner: str,
    is_draft: bool,
    review_expected: bool,
    audit: Any,
    audit_error: Optional[str],
    identity: Identity,
    pr_author: Any,
    is_fork: bool = False,
    classify_review_expected: str = "",
    audit_source_attempt: Optional[int] = None,
    audit_artifact_name: Optional[str] = None,
    scope: Optional[Any] = None,
    audit_digest: Optional[str] = None,
    legacy_raw_audit_digest: Optional[str] = None,
    waiver_receipts: Sequence[Any] = (),
    disposition_scan_issues: tuple[str, ...] = (),
    caller_checks: str = "",
    caller_signal: str = "",
    preflight_result: str = "",
    preflight_job_result: str = "",
    preflight_reason: str = "",
    repository: str | None = None,
    prior_eligible_run_ids: Sequence[int] = (),
    convergence_history_status: str = "history_unavailable",
    neighbor_evidence: Optional[dict[str, Any]] = None,
    arbiter_release: Any = None,
    arbiter_enforce_result: str = "",
    quality_reusable: bool = False,
    reuse_caller_checks: str = "",
    finding_conflict: bool = False,
) -> Outcome:
    """The pure decision core — no I/O, no GitHub API, fully unit-testable.

    `audit`/`audit_error` are pre-fetched by the thin CLI wrapper (`main`):
    `audit` is either the parsed JSON value found on disk (which may be any
    JSON type, not necessarily an object — see `validate_audit_identity`), or
    None; when None, `audit_error` explains why (download failed, no file,
    bad JSON, ...). Draft skip decisions use only the event payload: this run
    represents checks from the draft stage, while a non-draft run with no
    trusted primary result still fails closed. See tests/test_gate_aggregator.py
    for the judgement matrix this function must satisfy.
    """
    notes: list[str] = []
    problems: list[str] = []
    synthetic: Optional[dict[str, Any]] = None
    # A preflight failure wins the decision, but does not invalidate review evidence.
    preflight_result = (preflight_result or "").strip()
    preflight_failure = None
    if preflight_job_result:
        if preflight_result == "blocked" and preflight_job_result in ("success", "failure"):
            preflight_failure = ("ci_failure", "preflight_failed", "fail", "preflight blocked")
        elif preflight_job_result != "success" or preflight_result != "success" or preflight_reason != "none":
            preflight_failure = ("review_unavailable", "preflight_infra", "unavailable", "preflight unavailable or inconsistent")
    elif preflight_result == "blocked":
        preflight_failure = (
            "ci_failure", "quality_failure", "fail",
            "PR size preflight blocked (PR exceeds the single-review budget) — split the PR and retry",
        )
    elif preflight_result == "unavailable":
        preflight_failure = (
            "review_unavailable", "quality_infra", "unavailable",
            "PR size preflight was unavailable (git measurement failed) — treated as an infrastructure problem, not a size decision",
        )

    invalid_inputs = []
    author_problem = None
    if not isinstance(pr_author, str) or not pr_author:
        author_problem = "PR author missing or is not a non-empty string — fail-closed"
    elif pr_author == "dependabot[bot]" and not (is_draft is True and primary_result == "skipped"):
        author_problem = "Dependabot PR author has no trusted primary review — fail-closed"
    if runner not in RUNNER_DOMAIN:
        invalid_inputs.append(f"runner input {runner!r} is not a recognized value (expected one of {RUNNER_DOMAIN!r}) — fail-closed")
    if quality_result not in QUALITY_RESULT_DOMAIN:
        invalid_inputs.append(f"quality job result {quality_result!r} is not a recognized value — fail-closed")
    if arbiter_enforce_result not in ("",) + PRIMARY_RESULT_DOMAIN:
        invalid_inputs.append(
            f"reply_arbiter_enforce job result {arbiter_enforce_result!r} is not a recognized value — fail-closed"
        )
    if primary_result not in PRIMARY_RESULT_DOMAIN:
        invalid_inputs.append(f"primary job result {primary_result!r} is not a recognized value (expected one of {PRIMARY_RESULT_DOMAIN!r}) — fail-closed")
    if type(is_draft) is not bool or type(review_expected) is not bool:
        invalid_inputs.append("draft/review_expected must be genuine booleans — fail-closed")
    if type(is_fork) is not bool:
        invalid_inputs.append("is_fork must be a genuine boolean — fail-closed")
    if not isinstance(classify_review_expected, str):
        invalid_inputs.append("classify_review_expected must be a string — fail-closed")
    reuse_requested = quality_reusable is True and quality_result == "skipped"
    caller_checks = ((reuse_caller_checks if reuse_requested else caller_checks) or "").strip()
    if caller_checks not in ("",) + CALLER_CHECKS_DOMAIN:
        invalid_inputs.append(f"caller_checks input {caller_checks!r} is not a recognized value (expected one of {CALLER_CHECKS_DOMAIN!r} or empty when the evidence step never ran) — fail-closed")
    if preflight_result not in PREFLIGHT_RESULT_DOMAIN:
        invalid_inputs.append(f"preflight_result input {preflight_result!r} is not a recognized value — fail-closed")
    if preflight_failure:
        problems.append(preflight_failure[3])
    if author_problem or invalid_inputs:
        if preflight_failure:
            classification, reason_code, gate_result, _ = preflight_failure
            return Outcome(ok=False, problems=problems, classification=classification,
                           reason_code=reason_code, gate_result=gate_result)
        if author_problem:
            return Outcome(ok=False, problems=[author_problem], classification="review_unavailable",
                           reason_code="primary_unavailable", gate_result="unavailable")
        return Outcome(ok=False, problems=invalid_inputs)

    primary_classification = primary_reason = None
    audit_available = False
    primary_verdict: Optional[str] = None
    audit_source = artifact_name = None
    skip_reason = None
    quality_reused = reuse_requested and caller_checks == "passed"
    quality_succeeded = quality_result == "success" or quality_reused
    if quality_succeeded:
        notes.append("quality: verified reuse" if quality_reused else "quality: success")

    if primary_result == "skipped":
        if is_draft:
            skip_reason = "draft"
            notes.append(f"primary: skipped and accepted (draft={is_draft}, review_expected={review_expected})")
            notes.append("draft event check records quality for the draft stage; primary review is not expected")
            primary_classification, primary_reason = "expected_skip", "review_not_expected"
        elif is_fork:
            skip_reason = "fork"
            notes.append(f"primary: skipped and accepted (draft={is_draft}, review_expected={review_expected})")
            primary_classification, primary_reason = "expected_skip", "review_not_expected"
        elif runner != "self":
            skip_reason = "hosted_runner"
            notes.append(f"primary: skipped and accepted (draft={is_draft}, review_expected={review_expected})")
            primary_classification, primary_reason = "expected_skip", "review_not_expected"
        elif classify_review_expected == "false":
            skip_reason = "review_exempt"
            notes.append(f"primary: skipped and accepted (draft={is_draft}, review_expected={review_expected})")
            primary_classification, primary_reason = "expected_skip", "review_not_expected"
        else:
            problems.append(
                "primary job was skipped but no skip reason could be derived from draft, fork, runner, "
                "or classify output — an unexplained skip is never accepted as a passing primary review"
            )
            primary_classification, primary_reason = "integration_error", "unexpected_primary_skip"
    elif primary_result == "cancelled":
        synthetic = build_synthetic_audit(identity=identity, status=SYNTHETIC_STATUS_TIMED_OUT, reason="primary job concluded 'cancelled' before a canonical audit could be finalized")
        problems.append("primary job was cancelled before completion — fail-closed, synthetic audit generated")
        primary_classification, primary_reason = "review_unavailable", "primary_cancelled"
    elif audit is None:
        synthetic = build_synthetic_audit(identity=identity, status=SYNTHETIC_STATUS_ARTIFACT_MISSING, reason=audit_error or "primary audit artifact was not found")
        problems.append(f"primary audit artifact missing ({audit_error or 'not found'}) — fail-closed")
        primary_classification, primary_reason = "integration_error", "audit_missing"
    else:
        errors = validate_audit_identity(audit, identity)
        if errors:
            synthetic = build_synthetic_audit(identity=identity, status=SYNTHETIC_STATUS_ARTIFACT_MISSING, reason="downloaded primary audit failed validation: " + "; ".join(errors))
            problems.append("primary audit failed validation: " + "; ".join(errors))
            primary_classification, primary_reason = "integration_error", "audit_invalid"
        else:
            verdict = audit["verdict"]
            audit_source = audit["run_attempt"]
            if audit_source_attempt != audit_source or not (isinstance(audit_artifact_name, str) and audit_artifact_name):
                synthetic = build_synthetic_audit(identity=identity, status=SYNTHETIC_STATUS_ARTIFACT_MISSING, reason=("downloaded primary audit source attempt does not match the selected artifact output: " f"audit={audit_source!r} selected={audit_source_attempt!r}"))
                problems.append(
                    "primary audit source run_attempt mismatch: "
                    f"audit={audit_source!r} selected={audit_source_attempt!r}"
                )
                audit_source = None
                primary_classification, primary_reason = "integration_error", "audit_source_mismatch"
            else:
                audit_available = verdict in ("pass", "fail", "unavailable")
                artifact_name = audit_artifact_name
                notes.append(f"primary audit source run_attempt={audit_source} (current run_attempt={identity.run_attempt})")
                if verdict == "pass":
                    if primary_result != "success":
                        audit_available = False
                        audit_source = artifact_name = None
                        problems.append(
                            f"primary audit verdict is 'pass' but the job result is {primary_result!r} — inconsistent, fail-closed"
                        )
                        primary_classification, primary_reason = "integration_error", "job_audit_mismatch"
                    else:
                        notes.append("primary: pass")
                        primary_classification, primary_reason = "code_pass", "primary_pass"
                elif verdict == "fail":
                    primary_classification, primary_reason = "code_fail", "primary_findings"
                elif verdict == "unavailable":
                    problems.append("primary review verdict is 'unavailable'")
                    primary_classification, primary_reason = "review_unavailable", "primary_unavailable"
                else:
                    audit_available = False
                    audit_source = artifact_name = None
                    problems.append(
                        f"primary audit verdict {verdict!r} is not accepted: canary-stage primary never legitimately writes "
                        "not_expected/waived; companion-field validation is not wired yet"
                    )
                    primary_classification, primary_reason = "integration_error", "audit_invalid"
                if primary_result == "success" and verdict in ("fail", "unavailable"):
                    audit_available = False
                    audit_source = artifact_name = None
                    problems.append(f"primary job succeeded but audit verdict is {verdict!r} — inconsistent, fail-closed")
                    primary_classification, primary_reason = "integration_error", "job_audit_mismatch"
                if audit_available:
                    primary_verdict = verdict

    # Project releases only from a validated audit, regardless of the winning verdict.
    disposition_audit = release_block = None
    if scope is not None and audit_available and audit_digest is not None:
        p1_findings = () if primary_verdict == "unavailable" and audit.get("result") is None else _canonical_p1_findings(audit)
    else:
        p1_findings = ()
    if p1_findings is None:
        primary_verdict = None
        audit_available = False
        audit_source = artifact_name = None
        primary_classification, primary_reason = "integration_error", "audit_invalid"
        problems.append("canonical finding severity is missing, unknown, or malformed — fail-closed")
    elif scope is not None and audit_available and audit_digest is not None:
        p1_ids = tuple(item[0] for item in p1_findings)
        primary = _CONVERGENCE.CanonicalPrimary(
            schema_version=1,
            repository_id=identity.repository_id,
            pr_number=identity.pr,
            head_sha=identity.head_sha,
            run_id=identity.run_id,
            run_attempt=identity.run_attempt,
            verdict=audit["verdict"],
            p1_ids=p1_ids,
            p1_findings=p1_findings,
        )
        # Blocking-matrix-v1 audits widen the receipt-coverable set to every
        # finding whose gate_action is block/must_respond (including a saas minor).
        projection = _GATE_ACTION.disposition_projection(audit, primary)
        disposition_ids, disposition_primary, gate_actions, invalid_note = (
            projection if projection is not None else (p1_ids, primary, None, None)
        )
        if invalid_note:
            notes.append(invalid_note)
        disposition_audit = _CONVERGENCE.record_dispositions(
            disposition_ids,
            waiver_receipts,
            scope=scope,
            primary=disposition_primary,
            audit_digest=audit_digest,
            legacy_raw_audit_digest=legacy_raw_audit_digest,
            repository=repository,
            neighbor_evidence=neighbor_evidence,
            gate_actions=gate_actions,
        )
        # A qualified release changes only the remaining findings, not the
        # receipt audit used to explain how dispositions were applied.
        release_block = _applied_arbiter_release(arbiter_release)
        if release_block is not None:
            released_ids = {item["finding_id"] for item in release_block["released"]}
            disposition_audit = replace(
                disposition_audit,
                remaining_p1_ids=tuple(
                    finding_id for finding_id in disposition_audit.remaining_p1_ids
                    if finding_id not in released_ids
                ),
            )

    remaining = disposition_audit is not None and bool(disposition_audit.remaining_p1_ids)
    releasing_receipts = disposition_audit is not None and any(
        r.disposition in ("false-positive", "deferred") for r in disposition_audit.recorded_receipts
    )
    findings_cleared = not remaining and (releasing_receipts or release_block is not None)
    would_pass_primary = not remaining and (
        primary_classification == "code_pass" or (primary_classification == "code_fail" and findings_cleared)
    )

    quality_failure = None
    if caller_checks == "failed":
        problems.append("quality business checks reported failure (caller_checks=failed) — a code problem")
        quality_failure = ("ci_failure", "quality_failure")
    elif caller_checks == "signal_terminated":
        sig = (caller_signal or "").strip() or "unknown"
        problems.append(f"quality tests were terminated by signal {sig} — infrastructure (host memory/eviction), not a code problem")
        quality_failure = ("review_unavailable", "quality_infra")
    elif quality_result == "failure":
        evidence = caller_checks or "missing (the evidence record step never ran)"
        problems.append(f"quality job failed but the business checks show no failure (caller_checks={evidence}) — treated as an infrastructure problem, not a code problem")
        quality_failure = ("review_unavailable", "quality_infra")
    elif not quality_succeeded and quality_result != "cancelled":
        problems.append(f"quality job result is {quality_result!r} (required: success)")
        quality_failure = ("ci_failure", "quality_skipped")

    # Choose once from highest to lowest priority; evidence remains intact.
    if preflight_failure:
        classification, reason_code, _, _ = preflight_failure
    elif quality_succeeded and preflight_result != "success" and would_pass_primary:
        # Compatibility for callers without preflight job metadata: a review
        # cannot pass on missing or non-terminal measurement evidence.
        problems.append("PR size preflight evidence was missing or non-terminal — treated as an infrastructure problem, not a size decision")
        classification, reason_code = "review_unavailable", "quality_infra"
    elif primary_result == "cancelled":
        classification, reason_code = "review_unavailable", "primary_cancelled"
    elif quality_result == "cancelled" or arbiter_enforce_result == "cancelled":
        source = "quality" if quality_result == "cancelled" else "reply_arbiter_enforce"
        problems.append(f"{source} job was cancelled before completion — superseded run is unavailable")
        classification, reason_code = "review_unavailable", "quality_cancelled"
    elif primary_classification in ("integration_error", "review_unavailable"):
        classification, reason_code = primary_classification, primary_reason
    elif quality_failure:
        classification, reason_code = quality_failure
    elif remaining and disposition_scan_issues:
        problems.append("disposition receipt scan incomplete; unresolved blocking findings cannot be adjudicated")
        classification, reason_code = "review_unavailable", "disposition_scan_incomplete"
    elif would_pass_primary and finding_conflict:
        problems.append("cross-round finding conflict requires manual review (manual_required)")
        classification, reason_code = "code_fail", "primary_findings"
    elif remaining or (primary_classification == "code_fail" and not findings_cleared):
        problems.append("primary review verdict is 'fail'" if primary_classification == "code_fail"
                        else "primary review still has unresolved blocking findings")
        classification, reason_code = "code_fail", "primary_findings"
    elif primary_classification == "code_fail":
        if release_block is not None:
            classification, reason_code = "code_pass", "arbiter_release_resolved"
            notes.append("qualified arbiter releases cleared the remaining blocking findings for this head and audit")
        else:
            classification, reason_code = "code_pass", "disposition_resolved"
            notes.append("all current P1 findings are covered by active evidence-bound gate-disposition receipts")
    else:
        classification, reason_code = primary_classification, primary_reason

    gate_result = {
        "code_pass": "pass", "code_fail": "fail", "expected_skip": "skipped", "ci_failure": "fail",
        "review_unavailable": "unavailable", "integration_error": "unavailable",
    }[classification]
    outcome = Outcome(
        ok=gate_result in ("pass", "skipped"), classification=classification, reason_code=reason_code,
        gate_result=gate_result, notes=notes, problems=problems, synthetic_audit=synthetic,
        skip_reason=skip_reason, audit_available=audit_available, primary_verdict=primary_verdict,
        audit_source_attempt=audit_source, audit_artifact_name=artifact_name,
        disposition_audit=disposition_audit, disposition_scan_issues=disposition_scan_issues,
        recorded_disposition_claims=(list(_CONVERGENCE.recorded_disposition_lines(disposition_audit))
                                     if disposition_audit is not None else []),
        arbiter_release=release_block,
    )
    if scope is not None:
        eligible_this_round = (
            gate_result in ("pass", "fail")
            and preflight_failure is None
            and quality_result != "cancelled"
            and arbiter_enforce_result != "cancelled"
            and audit_available
            and audit_source is not None
            and isinstance(audit, dict)
            and audit.get("verdict") in ("pass", "fail")
        )
        outcome.convergence_shadow = {
            **_CONVERGENCE.pr_round_budget(
                prior_run_ids=prior_eligible_run_ids,
                current_run_id=identity.run_id,
                current_eligible=eligible_this_round,
                tier=scope.tier,
                history_status=convergence_history_status,
            ),
            "eligible_this_round": eligible_this_round,
        }
    return outcome
