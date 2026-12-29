"""A green quality job with failed business checks must not hide other failures.

A primary review cleared by disposition or a qualified arbiter release must
also not reopen an unavailable PR-size preflight, including when
``caller_checks`` is ``passed``.
"""

import pytest

from test_gate_aggregator import (
    AGG,
    _base_kwargs,
    _DIGEST_A,
    _failing_scoped_audit,
    _false_positive_receipt,
    _scope_for,
    _valid_primary_record,
)
from test_gate_aggregator_arbiter_release import (
    _audit,
    _bound_record,
    _overturn,
    _release,
)

_PREFLIGHT_UNAVAILABLE_PROBLEM = (
    "PR size preflight was unavailable (git measurement failed) — "
    "treated as an infrastructure problem, not a size decision"
)


def test_failed_caller_checks_do_not_mask_unavailable_preflight():
    outcome = AGG.evaluate(**_base_kwargs(
        quality_result="success", caller_checks="failed", preflight_result="unavailable",
    ))

    assert outcome.ok is False
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == (
        "review_unavailable", "quality_infra", "unavailable",
    )
    assert any("PR size preflight was unavailable" in problem for problem in outcome.problems)
    assert any("caller_checks=failed" in problem for problem in outcome.problems)


@pytest.mark.parametrize("primary_result,expected", [
    ("cancelled", ("review_unavailable", "primary_cancelled", "unavailable")),
    ("success", ("integration_error", "audit_missing", "unavailable")),
    ("failure", ("ci_failure", "quality_failure", "fail")),
], ids=["cancelled-review", "missing-audit", "blocking-findings"])
def test_failed_caller_checks_rank_below_integration_but_above_findings(primary_result, expected):
    audit = _valid_primary_record(verdict="fail") if primary_result == "failure" else None
    outcome = AGG.evaluate(**_base_kwargs(
        quality_result="success", caller_checks="failed", primary_result=primary_result, audit=audit,
    ))

    assert outcome.ok is False
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == expected
    assert any("caller_checks=failed" in problem for problem in outcome.problems)


@pytest.mark.parametrize("caller_checks,expected", [
    ("passed", ("code_pass", "disposition_resolved", "pass")),
    ("failed", ("ci_failure", "quality_failure", "fail")),
])
def test_resolved_primary_findings_cannot_release_failed_caller_checks(caller_checks, expected):
    audit = _failing_scoped_audit()
    scope = _scope_for(audit)
    receipt = _false_positive_receipt(scope)
    outcome = AGG.evaluate(**_base_kwargs(
        quality_result="success", caller_checks=caller_checks, primary_result="failure",
        audit=audit, scope=scope, audit_digest=_DIGEST_A, waiver_receipts=(receipt,),
        repository="zlxlabs/gate",
    ))

    assert outcome.disposition_audit.recorded_receipts == (receipt,)
    assert outcome.ok is (caller_checks == "passed")
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == expected


@pytest.mark.parametrize("preflight_result,expected", [
    ("unavailable", ("review_unavailable", "quality_infra", "unavailable")),
    ("success", ("ci_failure", "quality_failure", "fail")),
], ids=["preflight-unavailable", "preflight-success"])
def test_disposition_resolved_primary_keeps_unavailable_preflight(
    preflight_result, expected,
):
    audit = _failing_scoped_audit()
    scope = _scope_for(audit)
    receipt = _false_positive_receipt(scope)
    outcome = AGG.evaluate(**_base_kwargs(
        quality_result="success", caller_checks="failed", primary_result="failure",
        preflight_result=preflight_result,
        audit=audit, scope=scope, audit_digest=_DIGEST_A, waiver_receipts=(receipt,),
        repository="zlxlabs/gate",
    ))

    assert outcome.disposition_audit.recorded_receipts == (receipt,)
    assert outcome.ok is False
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == expected
    assert any("caller_checks=failed" in problem for problem in outcome.problems)
    assert any("PR size preflight was unavailable" in problem for problem in outcome.problems) is (
        preflight_result == "unavailable"
    )


def _resolved_primary(resolver):
    """Primary fail whose blocking finding is fully cleared by ``resolver``."""
    if resolver == "disposition":
        audit = _failing_scoped_audit()
        scope = _scope_for(audit)
        return audit, scope, {"waiver_receipts": (_false_positive_receipt(scope),)}
    if resolver != "release":
        raise AssertionError(f"unknown resolver {resolver!r}")
    audit = _audit()
    scope = _scope_for(audit)
    release = _release(audit, _bound_record(audit, _overturn()))
    assert release is not None and release["released_count"] == 1
    return audit, scope, {"arbiter_release": release}


@pytest.mark.parametrize("caller_checks", ["passed", "failed"])
@pytest.mark.parametrize("resolver", ["disposition", "release"])
def test_resolved_primary_stays_closed_when_preflight_unavailable(caller_checks, resolver):
    """Clearing findings must not publish pass while size measurement failed."""
    audit, scope, extra = _resolved_primary(resolver)
    outcome = AGG.evaluate(**_base_kwargs(
        quality_result="success", caller_checks=caller_checks, primary_result="failure",
        preflight_result="unavailable",
        audit=audit, scope=scope, audit_digest=_DIGEST_A, repository="zlxlabs/gate",
        **extra,
    ))

    assert outcome.disposition_audit.remaining_p1_ids == ()
    assert outcome.ok is False
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == (
        "review_unavailable", "quality_infra", "unavailable",
    )
    assert outcome.problems.count(_PREFLIGHT_UNAVAILABLE_PROBLEM) == 1
    assert any("caller_checks=failed" in problem for problem in outcome.problems) is (
        caller_checks == "failed"
    )


@pytest.mark.parametrize("resolver", ["disposition", "release"])
@pytest.mark.parametrize("preflight,expected", [
    ("unavailable", ("review_unavailable", "preflight_infra", "unavailable")),
    ("blocked", ("ci_failure", "preflight_failed", "fail")),
    ("success", ("ci_failure", "quality_failure", "fail")),
])
def test_structured_preflight_and_caller_failure_keep_terminal_review_evidence(resolver, preflight, expected):
    audit, scope, extra = _resolved_primary(resolver)
    outcome = AGG.evaluate(**_base_kwargs(
        quality_result="success", caller_checks="failed", primary_result="failure",
        preflight_result=preflight, preflight_job_result="success",
        preflight_reason="none" if preflight == "success" else "not_none",
        audit=audit, scope=scope, audit_digest=_DIGEST_A, repository="zlxlabs/gate",
        **extra,
    ))
    assert not outcome.ok
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == expected
    assert outcome.disposition_audit.remaining_p1_ids == ()
    terminal = AGG.build_terminal_envelope(
        repository="zlxlabs/gate", identity=_base_kwargs()["identity"], quality_result="success",
        primary_result="failure", review_expected=True, is_draft=False, runner="self", outcome=outcome,
    )
    assert terminal["audit"]["available"] is True
    assert terminal["primary_verdict"] == "fail"
    assert terminal["disposition_receipt_consumption"]["remaining_p1_ids"] == []
    if resolver == "release":
        assert terminal["arbiter_release"] == extra["arbiter_release"]
    else:
        assert terminal["disposition_receipt_consumption"]["consumed_count"] == 1


@pytest.mark.parametrize("resolver", ["disposition", "release"])
def test_resolved_primary_passes_when_preflight_succeeds(resolver):
    audit, scope, extra = _resolved_primary(resolver)
    outcome = AGG.evaluate(**_base_kwargs(
        quality_result="success", caller_checks="passed", primary_result="failure",
        preflight_result="success",
        audit=audit, scope=scope, audit_digest=_DIGEST_A, repository="zlxlabs/gate",
        **extra,
    ))

    assert outcome.ok is True
    assert outcome.gate_result == "pass"
    assert outcome.reason_code == (
        "disposition_resolved" if resolver == "disposition" else "arbiter_release_resolved"
    )
    assert _PREFLIGHT_UNAVAILABLE_PROBLEM not in outcome.problems
