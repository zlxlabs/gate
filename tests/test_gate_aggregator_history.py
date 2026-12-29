"""Current terminal validation and disposition evidence."""
import json
from pathlib import Path

import pytest

from test_gate_aggregator import (
    AGG,
    CONV,
    IDENTITY,
    _CANARY_REPO_ID,
    _DIGEST_A,
    _DIGEST_B,
    _TERMINAL_GOLDEN,
    _base_kwargs,
    _canary_terminal_bytes,
    _cli_args,
    _evaluate_failing_primary,
    _failing_scoped_audit,
    _false_positive_receipt,
    _real_convergence_history_silo_objects,
    _relation_audit,
    _resolved_line,
    _scope_for,
    _terminal_for,
    _valid_primary_record,
    _valid_scoped_primary_record,
)

PR9771_FIXTURE = (Path(__file__).resolve().parent / "fixtures" / "convergence_history"
                  / "agent-config-pr-9771-same-head-rerun.json")


def test_terminal_reason_domain_lock():
    assert AGG.TERMINAL_REASON_DOMAIN == (
        "preflight_failed", "preflight_infra",
        "previous_history_unavailable", "primary_pass", "primary_findings", "disposition_resolved", "arbiter_release_resolved", "disposition_scan_incomplete", "review_not_expected", "primary_unavailable", "primary_cancelled",
        "quality_failure", "quality_infra", "quality_cancelled", "quality_skipped", "audit_missing", "audit_invalid",
        "audit_source_mismatch", "job_audit_mismatch", "unexpected_primary_skip",
    )


def test_terminal_publish_barrier_failures(tmp_path, monkeypatch):
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(_valid_primary_record()))
    terminal_path = tmp_path / "gate-terminal.json"
    summary_path = tmp_path / "summary.md"
    summary_path.mkdir()
    with pytest.raises(OSError):
        AGG.main(_cli_args(audit_dir, summary_path, terminal_path=str(terminal_path)))
    assert not terminal_path.exists()
    original_write_text = Path.write_text

    def partial_write_then_fail(path, data, **kwargs):
        if path.name == ".gate-terminal.json.tmp":
            path.write_bytes(data.encode())
            raise OSError("simulated partial terminal write")
        return original_write_text(path, data, **kwargs)

    monkeypatch.setattr(Path, "write_text", partial_write_then_fail)
    with pytest.raises(OSError, match="simulated partial terminal write"):
        AGG.main(_cli_args(audit_dir, tmp_path / "summary.txt", terminal_path=str(terminal_path)))
    assert not terminal_path.exists()


def test_terminal_envelope_bytes_unchanged_by_rendering_work():
    # gate-terminal.json is a cross-job publish boundary. Receipt audit stays
    # present even when no receipt could be recorded.
    outcome = AGG.Outcome(
        ok=True, classification="code_pass", reason_code="primary_pass", gate_result="pass",
        audit_available=True, audit_source_attempt=1, audit_artifact_name="primary-audit-v2-1",
    )
    envelope = AGG.build_terminal_envelope(
        repository="zlxlabs/gate", identity=IDENTITY, quality_result="success",
        primary_result="success", review_expected=True, is_draft=False, runner="self", outcome=outcome,
    )
    assert json.dumps(envelope, ensure_ascii=False, indent=2) + "\n" == _TERMINAL_GOLDEN


@pytest.mark.parametrize("include_null", [False, True], ids=["legacy-missing", "legacy-null"])
def test_terminal_history_keeps_missing_or_null_primary_verdict_unknown(include_null):
    record = json.loads(_canary_terminal_bytes())
    if include_null:
        record["primary_verdict"] = None
    row = AGG._terminal_row(record, repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42)
    assert row["primary_verdict"] is None


@pytest.mark.parametrize("verdict", ["not_expected", "waived"])
def test_terminal_rejects_nonreview_primary_verdicts(verdict):
    outcome = AGG.Outcome(
        ok=False, classification="integration_error", reason_code="audit_invalid",
        gate_result="unavailable", primary_verdict=verdict,
    )
    with pytest.raises(ValueError, match="terminal primary_verdict"):
        _terminal_for(outcome)


@pytest.mark.parametrize("reason,valid", [("future_preflight_code", True), ("", False), (None, False), ("bad-code", False), ("Upper", False)])
def test_terminal_history_reason_forward_compatibility(reason, valid):
    record = {
        "schema_version": 1, "kind": "gate_terminal", "repository": "zlxlabs/gate",
        "repository_id": 123, "pr_number": 42, "run_id": 9, "run_attempt": 1,
        "head_sha": "a" * 40, "gate_result": "pass", "classification": "code_pass",
        "reason_code": reason,
    }
    if valid:
        assert AGG._terminal_row(record, repository="zlxlabs/gate", repository_id=123, pr_number=42)["reason_code"] == reason
    else:
        with pytest.raises(ValueError):
            AGG._terminal_row(record, repository="zlxlabs/gate", repository_id=123, pr_number=42)


@pytest.mark.parametrize("changes,diagnostic", [
    ({"pr_number": 77}, "identity"), ({"schema_version": True}, "schema"),
])
def test_terminal_row_rejects_other_pr_and_bad_schema(changes, diagnostic):
    valid = json.loads(_canary_terminal_bytes())
    assert AGG._terminal_row(valid, repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42)["gate_result"] == "pass"
    with pytest.raises(ValueError, match=diagnostic):
        AGG._terminal_row({**valid, **changes}, repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42)


def test_terminal_projects_structured_audit_from_record_dispositions_objects():
    audit = _failing_scoped_audit()
    scope = _scope_for(audit)
    receipt = _false_positive_receipt(scope)
    outcome = _evaluate_failing_primary(audit, waiver_receipts=(receipt,))
    block = _terminal_for(outcome)["disposition_receipt_consumption"]
    assert block["recorded"][0]["finding_id"] == "p1"
    assert block["recorded"][0]["disposition_claim"] == "false-positive"
    assert block["recorded"][0]["evidence_pointer"] == "tests/test_regression.py::test_regression"
    assert block["recorded"][0]["counterevidence_command"] == "pytest -q tests/test_regression.py"
    assert block["recorded"][0]["counterevidence_output"] == "1 passed"
    assert block["resolved"][0]["disposition"] == "false-positive"
    assert block["resolved"][0]["evidence_pointer"] == "tests/test_regression.py::test_regression"
    assert block["consumed_count"] == 1
    assert block["remaining_p1_ids"] == []
    assert outcome.recorded_disposition_claims == [_resolved_line(receipt)]
    assert "receipt claim" not in json.dumps(block)


def test_terminal_structured_block_does_not_parse_g4_display_strings():
    audit = _failing_scoped_audit()
    scope = _scope_for(audit)
    receipt = _false_positive_receipt(scope, finding_id="p1")
    g4 = _resolved_line(receipt)
    consumption = CONV.DispositionAudit(
        primary_p1_ids=(), recorded_receipts=(receipt,), rejected_receipts=(), recorded_finding_ids=("p1",),
    )
    outcome = AGG.Outcome(
        ok=False, classification="code_fail", reason_code="primary_findings", gate_result="fail",
        recorded_disposition_claims=[g4], disposition_audit=consumption,
    )
    block = _terminal_for(outcome, primary_result="success")["disposition_receipt_consumption"]
    assert block["resolved"][0]["evidence_pointer"] == "tests/test_regression.py::test_regression"
    assert block["recorded"][0]["finding_id"] == "p1"
    assert isinstance(block["recorded"][0], dict)
    assert block["recorded"][0]["triggering_actor"] == "octocat"
    assert g4 != block["recorded"][0]


def test_terminal_stable_audit_separates_human_id_and_finding_key():
    audit = _failing_scoped_audit()
    scope = _scope_for(audit)
    stable_key = CONV.canonical_finding_key(audit["result"]["findings"][0])
    receipt = _false_positive_receipt(scope, finding_id="p1", finding_key=stable_key)
    outcome = _evaluate_failing_primary(audit, waiver_receipts=(receipt,))
    claims = _terminal_for(outcome)["disposition_receipt_consumption"]["recorded"]
    assert claims[0]["finding_id"] == "p1"
    assert claims[0]["finding_key"] == stable_key


def test_terminal_empty_audit_when_evaluate_sees_no_receipts():
    audit = _failing_scoped_audit()
    outcome = _evaluate_failing_primary(audit, waiver_receipts=())
    block = _terminal_for(outcome)["disposition_receipt_consumption"]
    assert {**block, "remaining_p1_ids": []} == AGG.empty_disposition_receipt_audit()
    assert block["remaining_p1_ids"] == ["p1"]
    assert outcome.disposition_audit is not None
    assert outcome.disposition_audit.recorded_receipts == ()


def test_terminal_rejected_receipts_project_reason_counts_without_fail_closed():
    audit = _failing_scoped_audit()
    scope = _scope_for(audit)
    mismatched = _false_positive_receipt(scope, audit_digest=_DIGEST_B)
    unknown = _false_positive_receipt(scope, finding_id="other-finding")
    outcome = _evaluate_failing_primary(audit, waiver_receipts=(mismatched, unknown))
    block = _terminal_for(outcome)["disposition_receipt_consumption"]
    assert block["resolved"] == []
    assert block["consumed_count"] == 0
    assert block["rejected_count"] == 2
    assert block["rejected_reasons"] == {"audit_digest_mismatch": 1, "finding_not_current_p1": 1}
    assert block["fail_closed"] is False
    assert outcome.recorded_disposition_claims == []


def test_real_silo_d30_terminal_fixture_still_validates_current_row():
    fixture, objects = _real_convergence_history_silo_objects()
    assert len(fixture["source_keys"]) >= 2
    rows = []
    for _, raw in objects:
        record = json.loads(raw)
        assert "findings" not in record and "result" not in record
        row = AGG._terminal_row(record, repository=fixture["repository"], repository_id=fixture["repository_id"],
                                pr_number=fixture["pr_number"])
        assert row["gate_result"] == record["gate_result"]
        rows.append(row)
    assert {row["run_id"] for row in rows} == {35424466527, 35423752741}


@pytest.mark.parametrize("case,expected", [
    ("pass", ("pass", "primary_pass")), ("fail", ("fail", "primary_findings")),
    ("manual_conflict", ("fail", "primary_findings")),
])
def test_current_verdict_preserves_conflict_and_finding_gate(case, expected):
    conflict = False
    primary_result = "success"
    if case == "pass":
        audit = _valid_scoped_primary_record(verdict="pass", result={"findings": []})
    elif case == "fail":
        primary_result = "failure"
        audit = _failing_scoped_audit()
    else:
        current = {
            "id": "round-b", "severity": "major", "file": "src/lock.py", "line": 12,
            "category": "correctness", "issue": "must not advance the lease",
            "acceptance": "leave the lease at evidence",
        }
        previous = {**current, "id": "round-a", "issue": "must advance the lease",
                    "acceptance": "advance the lease to closed"}
        audit = _relation_audit(**current)
        relation = AGG.build_finding_relation([current], {"available": True, "findings": [previous]})
        assert relation["review_terminal"] == "manual_required"
        conflict = True
    outcome = AGG.evaluate(**_base_kwargs(primary_result=primary_result, audit=audit, scope=_scope_for(audit),
                                          audit_digest=_DIGEST_A, finding_conflict=conflict))
    assert (outcome.gate_result, outcome.reason_code) == expected
    assert outcome.ok is (case == "pass")


def test_same_head_rerun_keeps_real_disposition_bound_without_history(tmp_path, monkeypatch):
    fixture = json.loads(PR9771_FIXTURE.read_text(encoding="utf-8"))
    audit = fixture["current_audit"]
    current = fixture["current_run"]
    identity = AGG.Identity(fixture["repository_id"], audit["head_sha"], current["run_id"],
                            current["run_attempt"], fixture["pr_number"])
    scope, missing = AGG._convergence_scope_from_audit(audit, identity)
    assert not missing and scope is not None
    recorded = dict(fixture["recorded_receipt"], epoch=CONV.derive_epoch(scope),
                    audit_digest=CONV.canonical_audit_digest(audit))
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(audit, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "fixture-token")
    monkeypatch.setattr(AGG, "_fetch_disposition_receipts",
                        lambda **_: AGG.DispositionScan((CONV.DispositionReceipt(**recorded),)))
    summary = tmp_path / "summary.md"
    rc = AGG.main(_cli_args(
        audit_dir, summary, identity=identity, repository=fixture["repository"],
        primary_result="failure", audit_source_attempt=str(current["audit_source_attempt"]),
    ))
    terminal = json.loads(summary.with_name("gate-terminal.json").read_bytes())
    assert (terminal["gate_result"], terminal["reason_code"], rc) == ("pass", "disposition_resolved", 0)
    assert terminal["disposition_receipt_consumption"]["consumed_count"] == 1
    text = summary.read_text(encoding="utf-8")
    assert "previous history stale:" not in text
    assert "previous history unknown:" not in text


@pytest.mark.parametrize("previous_run_id", [102, None])
def test_unavailable_pointer_does_not_block_clean_audit(tmp_path, monkeypatch, previous_run_id):
    audit = _valid_scoped_primary_record(verdict="pass", result={"findings": []})
    relation = {
        "schema_version": 1, "counts": {"new": 0, "repeat": 0, "conflict": 0},
        "review_terminal": "unchanged", "items": [], "history_status": "unknown",
        "history_detail": "silo-ledger-unreadable:RuntimeError",
    }
    if previous_run_id is not None:
        relation["previous_run_id"] = previous_run_id
    audit["finding_relation"] = relation
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(audit), encoding="utf-8")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    summary = tmp_path / "summary.md"
    rc = AGG.main(_cli_args(audit_dir, summary))
    terminal = json.loads(summary.with_name("gate-terminal.json").read_bytes())
    assert (terminal["gate_result"], terminal["reason_code"], rc) == ("pass", "primary_pass", 0)
    assert terminal["finding_relation"]["history_detail"] == relation["history_detail"]
    assert "prior_run_ids=" not in summary.read_text(encoding="utf-8")


def test_clean_pass_after_annotating_missing_pointer(tmp_path):
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    audit = _valid_scoped_primary_record(verdict="pass", result={"findings": []}, run_id=12, pr=42)
    audit.update(repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID)
    audit_path = audit_dir / "primary-review-audit.json"
    audit_path.write_text(json.dumps(audit), encoding="utf-8")
    previous = tmp_path / "previous.json"
    previous.write_text(json.dumps({"available": False, "detail": "silo-ledger-latest-absent"}))
    assert AGG.main([
        "--annotate-primary-audit", "--audit-path", str(audit_path), "--previous-findings-path", str(previous),
    ]) == 0
    summary = tmp_path / "summary.md"
    identity = AGG.Identity(_CANARY_REPO_ID, audit["head_sha"], 12, 1, 42)
    assert AGG.main(_cli_args(audit_dir, summary, identity=identity, repository="zlxlabs/gate")) == 0
    terminal = json.loads(summary.with_name("gate-terminal.json").read_bytes())
    assert (terminal["gate_result"], terminal["reason_code"]) == ("pass", "primary_pass")
    assert terminal["finding_relation"]["history_status"] == "unknown"


def test_terminal_row_ignores_historical_late_discovery_shadow():
    """Retired late_discovery_shadow blocks in d30 gate_terminal records stay read-tolerant."""
    fixture = json.loads(PR9771_FIXTURE.read_text(encoding="utf-8"))
    record = {
        **fixture["terminal_envelopes"][0],
        "late_discovery_shadow": {
            "status": "classified", "eligible_round": 2,
            "items": [{"finding_id": "f1", "classification": "late_discovery"}],
            "counts": {"repeat": 0, "fix_delta": 0, "redline": 0, "late_discovery": 1},
        },
    }
    row = AGG._terminal_row(
        record, repository=fixture["repository"], repository_id=fixture["repository_id"],
        pr_number=fixture["pr_number"],
    )
    assert row["run_id"] == record["run_id"]
    assert "late_discovery_shadow" not in row
