"""Publish the actual gate-terminal and previous-context bytes for gate#481."""
import json
import subprocess
from pathlib import Path

import pytest

from test_gate_aggregator import AGG, _cli_args
from test_gate_aggregator_caller_checks import _false_positive_receipt, _scope_for
from test_review_ledger import _live_record_audit, _run_live_record_cli

CONV = AGG._CONVERGENCE


def _audit(verdict, severity):
    audit = _live_record_audit()
    audit["verdict"] = audit["result"]["verdict"] = verdict
    audit["result"]["findings"][0].update(
        severity=severity, trigger_kind="inferred", file="src/lock.py", line=12,
    )
    return audit


def _receipt(audit, **changes):
    return _false_positive_receipt(
        _scope_for(audit), audit_digest=CONV.canonical_audit_digest(audit),
        finding_id=audit["result"]["findings"][0]["id"], **changes,
    )


@pytest.mark.parametrize("severity", ["major", "blocker"])
def test_terminal_pass_requires_all_p1_resolved(tmp_path, monkeypatch, severity):
    audit = _audit("pass", severity)
    finding_id = audit["result"]["findings"][0]["id"]
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(audit), encoding="utf-8")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GH_TOKEN", "fixture-token")
    monkeypatch.setattr(AGG, "_load_pr_convergence_history", lambda **_: ("available", (), AGG.HistoryLoad()))

    with_receipt = (
        ((_receipt(audit),), 0, "pass", "primary_pass", [])
        if severity == "major" else
        ((_receipt(audit),), 1, "fail", "primary_findings", [finding_id])
    )
    for receipts, expected_rc, expected_result, expected_reason, remaining in (
        with_receipt,
        ((), 1, "fail", "primary_findings", [finding_id]),
    ):
        monkeypatch.setattr(AGG, "_fetch_disposition_receipts", lambda **_: AGG.DispositionScan(tuple(receipts)))
        rc = AGG.main(_cli_args(audit_dir, summary))
        terminal = json.loads(summary.with_name("gate-terminal.json").read_bytes())
        assert terminal["primary_verdict"] == "pass"
        assert terminal["disposition_receipt_consumption"]["remaining_p1_ids"] == remaining
        assert (terminal["gate_result"], terminal["reason_code"], rc) == (
            expected_result, expected_reason, expected_rc,
        )


def _render_previous(tmp_path, monkeypatch, ledger_bytes, receipt):
    ledger_key = AGG._ledger_latest_key(123, 42)

    def silo_get(argv, timeout):
        assert argv[:3] == ["get", "--key", ledger_key]
        Path(argv[argv.index("--dest") + 1]).write_bytes(ledger_bytes)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setattr(AGG, "_silo_cli", silo_get)
    output = tmp_path / "previous.json"
    name = CONV.disposition_receipt_artifact_name(receipt)
    key = f"d30/123/{name}/{name}.json"
    raw = json.dumps({**receipt.as_dict(), "kind": CONV.DISPOSITION_RECEIPT_KIND}).encode()
    monkeypatch.setattr(AGG, "_silo_objects_under", lambda prefix, _: [(key, raw)] if key.startswith(prefix) else [])
    assert AGG.main([
        "--render-previous-context", "--repository-id", "123", "--pr-number", "42",
        "--run-id", "1000", "--run-attempt", "1", "--previous-json", str(output),
    ]) == 0
    return json.loads(output.read_bytes())


@pytest.mark.parametrize(("changes", "reason"), [
    ({"head_sha": "f" * 40}, "head_sha_mismatch"),
    ({"approver_id": 0}, "malformed_receipt"),
    ({"epoch": "f" * 64}, "epoch_mismatch_stale"),
])
def test_previous_only_releases_with_active_receipt(tmp_path, monkeypatch, capsys, changes, reason):
    audit = _audit("fail", "major")
    finding = audit["result"]["findings"][0]
    proc, ledger_path, _ = _run_live_record_cli(tmp_path / "ledger", audit=audit)
    assert proc.returncode == 0, proc.stderr
    ledger_bytes = ledger_path.read_bytes()
    for receipt_changes, active in (({}, True), (changes, False)):
        receipt = _receipt(audit, **receipt_changes)
        payload = _render_previous(tmp_path, monkeypatch, ledger_bytes, receipt)
        assert payload["head_sha"] == audit["head_sha"]
        assert payload["findings"] == [finding]
        assert payload["open_findings"] == ([] if active else [finding])
        assert [item["finding_id"] for item in payload["dispositions"]] == ([finding["id"]] if active else [])
        if active:
            assert payload["dispositions"] == [{
                "finding_id": finding["id"], "head_sha": audit["head_sha"], "disposition": "false-positive",
                "approved_at": receipt.approved_at, "reason": receipt.reason, "tracking_issue": None,
                "counterevidence": {field: receipt.counterevidence[field] for field in ("command", "output", "result", "pointer")},
            }]
        else:
            assert f"reason={reason}" in capsys.readouterr().err


def test_previous_rejected_receipt_is_preserved_as_read_only_context(tmp_path, monkeypatch):
    audit = _audit("fail", "blocker")
    finding = audit["result"]["findings"][0]
    proc, ledger_path, _ = _run_live_record_cli(tmp_path / "ledger", audit=audit)
    assert proc.returncode == 0, proc.stderr
    receipt = _receipt(
        audit, disposition="rejected", counterevidence=None,
        reason="legacy sol verifier retracted this finding",
    )

    payload = _render_previous(tmp_path, monkeypatch, ledger_path.read_bytes(), receipt)

    assert payload["dispositions"] == [{
        "finding_id": finding["id"], "head_sha": audit["head_sha"], "disposition": "rejected",
        "approved_at": receipt.approved_at, "reason": receipt.reason, "tracking_issue": None,
        "counterevidence": None,
    }]
    assert payload["open_findings"] == [finding]


def test_rejected_receipt_does_not_release_current_gate(tmp_path, monkeypatch):
    audit = _audit("pass", "major")
    finding_id = audit["result"]["findings"][0]["id"]
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(audit), encoding="utf-8")
    summary = tmp_path / "summary.md"
    receipt = _receipt(audit, disposition="rejected", counterevidence=None, reason="legacy rejection")
    monkeypatch.setenv("GH_TOKEN", "fixture-token")
    monkeypatch.setattr(AGG, "_load_pr_convergence_history", lambda **_: ("available", (), AGG.HistoryLoad()))
    monkeypatch.setattr(AGG, "_fetch_disposition_receipts", lambda **_: AGG.DispositionScan((receipt,)))
    assert AGG.main(_cli_args(audit_dir, summary)) == 1
    terminal = json.loads(summary.with_name("gate-terminal.json").read_bytes())
    assert terminal["gate_result"] == "fail"
    assert terminal["disposition_receipt_consumption"]["remaining_p1_ids"] == [finding_id]


def test_carry_only_finding_cannot_be_released_by_current_false_positive(tmp_path, monkeypatch):
    old = _audit("fail", "minor")
    old.update(head_sha="f" * 40, run_id=998)
    finding = old["result"]["findings"][0]
    finding.update(origin="sol_verify", gate_action="must_respond")
    current = _audit("pass", "major")
    current["result"]["findings"] = []
    relation = AGG.build_finding_relation([], {"available": True, "head_sha": old["head_sha"], "findings": [finding]})
    terminal = AGG.build_terminal_envelope(
        repository=current["repository"], identity=AGG.Identity(123, current["head_sha"], 999, 1, 42),
        quality_result="success", primary_result="success", review_expected=True, is_draft=False, runner="self",
        outcome=AGG.Outcome(ok=True, classification="code_pass", reason_code="primary_pass",
                            gate_result="pass", finding_relation=relation),
    )
    proc, ledger_path, _ = _run_live_record_cli(tmp_path / "ledger", audit=current, terminal=terminal)
    assert proc.returncode == 0, proc.stderr
    receipt = _false_positive_receipt(
        _scope_for(current), audit_digest=CONV.canonical_audit_digest(current),
        finding_id=finding["id"], finding_key=AGG._GATE_ACTION.canonical_finding_key(finding),
    )
    payload = _render_previous(tmp_path, monkeypatch, ledger_path.read_bytes(), receipt)
    assert payload["dispositions"] == []
    assert payload["open_findings"] == [finding]
