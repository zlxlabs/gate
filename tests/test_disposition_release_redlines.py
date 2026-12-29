import json

import pytest

from test_gate_aggregator import (
    CONV,
    _deferred_receipt,
    _evaluate_failing_primary,
    _false_positive_receipt,
    _receipt_payload,
    _scope_for,
    _terminal_for,
    _valid_scoped_primary_record,
)
from test_gate_convergence import _REPLAY_FILE, _replay_status
from test_gate_disposition_issue_receipt import REPOSITORY, SCOPE, _allowlisted_ce, _issue, _seed_caller_repo


FINDING_CASES = [
    pytest.param("correctness", "inferred", "major", id="ordinary"),
    pytest.param("security", "inferred", "major", id="security"),
    pytest.param("test_integrity", "inferred", "major", id="test-integrity"),
    pytest.param("correctness", "measured", "major", id="measured"),
    pytest.param(" \t", "inferred", "major", id="blank-category"),
    pytest.param("correctness", "inferred", "blocker", id="blocker"),
]
DISPOSITION_CASES = [
    pytest.param("false-positive", "block", id="false-positive"),
    pytest.param("deferred", "must_respond", id="deferred"),
]


@pytest.mark.parametrize("category,trigger_kind,severity", FINDING_CASES)
@pytest.mark.parametrize("disposition,gate_action", DISPOSITION_CASES)
def test_disposition_cli_redlines_and_receipt_round_trip(
    tmp_path, disposition, gate_action, category, trigger_kind, severity,
):
    repo, sha, relpath, literal = _seed_caller_repo(tmp_path)
    result, output = _issue(
        tmp_path / "issue", disposition=disposition, tracking_issue="#12",
        counterevidence=_allowlisted_ce(sha, relpath=relpath, literal=literal),
        repo_dir=repo, head_sha=sha, category=category, trigger_kind=trigger_kind,
        gate_action=gate_action, matrix=True, severity=severity,
    )
    if category in ("security", "test_integrity"):
        expected_error = "PROTECTED_CATEGORY_NOT_DISPOSABLE"
    elif not category.strip():
        expected_error = "FINDING_CATEGORY_INVALID"
    elif severity == "blocker":
        expected_error = "BLOCKER_NOT_RELEASABLE"
    elif trigger_kind == "measured":
        expected_error = (
            "FINDING_TRIGGER_NOT_INFERRED" if disposition == "false-positive"
            else "MEASURED_FINDING_NOT_DISPOSABLE"
        )
    else:
        expected_error = None
    if expected_error is not None:
        assert (result.returncode, output.exists()) == (1, False), result.stderr
        assert expected_error in result.stderr
        return

    assert result.returncode == 0, result.stderr
    artifact = json.loads(result.stdout)["artifact"]
    assert list(output.iterdir()) == [output / artifact]
    payload = json.loads((output / artifact).read_bytes())
    assert payload["kind"] == "gate-disposition-receipt-v3"
    assert payload["disposition"] == disposition
    if disposition == "false-positive":
        assert payload["counterevidence"]["gate_rerun"]["exit_code"] == 0
    else:
        assert payload["tracking_issue"] == "#12"

    receipt = CONV.parse_disposition_receipt(payload)
    audit = json.loads((tmp_path / "issue" / "audit.json").read_bytes())
    scope = CONV.Scope(**{**SCOPE, "head_sha": sha})
    ids, primary, actions, _invalid = CONV._GATE_ACTION.disposition_projection(
        audit,
        CONV.CanonicalPrimary(
            schema_version=1, repository_id=scope.repository_id, pr_number=scope.pr_number,
            head_sha=sha, run_id=audit["run_id"], run_attempt=audit["run_attempt"],
            verdict="fail", p1_ids=(), p1_findings=(),
        ),
    )
    recorded = CONV.record_dispositions(
        ids, (receipt,), scope=scope, primary=primary,
        audit_digest=CONV.canonical_audit_digest(audit), repository=REPOSITORY, gate_actions=actions,
    )
    assert recorded.rejected_receipts == ()
    assert recorded.recorded_finding_ids == ("finding-one",)
    assert recorded.remaining_p1_ids == ()


@pytest.mark.parametrize("category,trigger_kind,severity", FINDING_CASES)
@pytest.mark.parametrize("disposition,gate_action", DISPOSITION_CASES)
@pytest.mark.parametrize("stable_key", [True, False], ids=["key-bound", "id-bound"])
def test_disposition_gate_consumes_only_ordinary_receipts(
    disposition, gate_action, category, trigger_kind, severity, stable_key,
):
    finding = {
        "id": "p1", "severity": severity, "trigger_kind": trigger_kind, "gate_action": gate_action,
        "file": "src/lock.py", "line": 12, "category": category,
    }
    audit = _valid_scoped_primary_record(
        verdict="fail", tier="internal", blocking_matrix={"version": 1, "tier": "internal"},
        result={"findings": [finding]},
    )
    scope = _scope_for(audit)
    digest = CONV.canonical_audit_digest(audit)
    make_receipt = _false_positive_receipt if disposition == "false-positive" else _deferred_receipt
    historical = make_receipt(
        scope, audit_digest=digest, finding_key=CONV.canonical_finding_key(finding) if stable_key else "",
    )
    receipt = CONV.parse_disposition_receipt(json.loads(json.dumps(_receipt_payload(historical))))
    assert receipt.disposition == disposition
    outcome = _evaluate_failing_primary(audit, audit_digest=digest, waiver_receipts=(receipt,))
    block = _terminal_for(outcome)["disposition_receipt_consumption"]
    if category in ("security", "test_integrity"):
        reason = "protected_category_not_disposable"
    elif not category.strip():
        reason = "finding_category_invalid"
    elif severity == "blocker":
        reason = "blocker_not_releasable"
    elif trigger_kind == "measured":
        reason = (
            "finding_trigger_not_inferred" if disposition == "false-positive"
            else "measured_finding_not_disposable"
        )
    else:
        assert outcome.gate_result == "pass"
        assert block["consumed_count"] == 1
        assert block["remaining_p1_ids"] == []
        return
    assert outcome.gate_result == "fail"
    assert block["consumed_count"] == 0
    assert block["remaining_p1_ids"] == ["p1"]
    assert block["rejected_reasons"] == {reason: 1}


@pytest.mark.parametrize("category,trigger_kind,severity", FINDING_CASES)
def test_neighbor_replay_checks_current_finding_redlines(category, trigger_kind, severity):
    current = (("new-id", severity, trigger_kind, _REPLAY_FILE, 190, category),)
    *_context, status = _replay_status(current)
    if category in ("security", "test_integrity"):
        expected = (False, False, "protected_category_not_disposable")
    elif not category.strip():
        expected = (False, False, "finding_category_invalid")
    elif severity == "blocker":
        expected = (False, False, "blocker_not_releasable")
    elif trigger_kind == "measured":
        expected = (False, False, "finding_trigger_not_inferred")
    else:
        expected = (True, True, "active_false_positive")
    assert (status.valid, status.active, status.reason_code) == expected


@pytest.mark.parametrize("disposition,gate_action", DISPOSITION_CASES)
@pytest.mark.parametrize("finding", [
    pytest.param(("p1", "major", "inferred"), id="legacy-missing-category"),
    pytest.param(("p1", "major", "inferred", "src/lock.py", 12, ["correctness"]), id="non-string-category"),
])
def test_id_bound_receipt_rejects_unclassifiable_primary_findings(disposition, gate_action, finding):
    audit = _valid_scoped_primary_record(verdict="fail")
    scope = _scope_for(audit)
    digest = CONV.canonical_audit_digest(audit)
    primary = CONV.CanonicalPrimary(
        schema_version=1, repository_id=scope.repository_id, pr_number=scope.pr_number,
        head_sha=scope.head_sha, run_id=audit["run_id"], run_attempt=audit["run_attempt"],
        verdict="fail", p1_ids=("p1",), p1_findings=(finding,),
    )
    make_receipt = _false_positive_receipt if disposition == "false-positive" else _deferred_receipt
    receipt = make_receipt(scope, audit_digest=digest)
    recorded = CONV.record_dispositions(
        primary.p1_ids, (receipt,), scope=scope, primary=primary, audit_digest=digest,
        repository=REPOSITORY, gate_actions={"p1": gate_action},
    )
    assert recorded.recorded_receipts == ()
    assert recorded.rejected_receipts == ((receipt, "finding_category_invalid"),)
    assert recorded.remaining_p1_ids == ("p1",)
