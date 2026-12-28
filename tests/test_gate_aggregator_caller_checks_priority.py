"""A green quality job with failed business checks must not hide other failures."""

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
    ("failure", ("code_fail", "primary_findings", "fail")),
], ids=["cancelled-review", "missing-audit", "blocking-findings"])
def test_failed_caller_checks_do_not_mask_primary_failure(primary_result, expected):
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
