"""Integration controls for the primary-audit annotate step after gate-hub#3034.

These behavior-preservation controls were retained from gate#492's G6 suite.
They cover job/audit classification and ordinary annotate failure propagation;
the retired sol_verify carry-flip and exit-42 contract are intentionally absent.
"""
from __future__ import annotations

import json
import os
import subprocess

from test_gate_aggregator import AGG, ROOT


def _finding(**changes):
    finding = {
        "id": "sol-review-1",
        "origin": "sol_verify",
        "gate_action": "must_respond",
        "file": "src/module.py",
        "line": 1,
        "severity": "major",
        "trigger_kind": "inferred",
        "category": "correctness",
        "trigger": "输入处于边界条件时执行该路径",
        "evidence": "代码路径未检查该输入范围",
        "title": "检查边界条件",
        "issue": "边界条件未处理",
        "acceptance": "覆盖边界输入并验证结果",
    }
    finding.update(changes)
    return finding


def _audit(*, target: str, current_findings: list[dict] | None = None, run_id=999, attempt=1) -> dict:
    findings = current_findings or []
    verdict = "fail" if findings else "pass"
    return {
        "kind": "primary_review", "schema_version": 1,
        "repository_id": 123, "repository": "zlxlabs/caller", "pr": 42,
        "head_sha": target, "base_sha": "b" * 40, "diff_digest": "d" * 64,
        "policy_version": "policy-v1", "policy_digest": "e" * 64,
        "registry_commit": "a" * 40, "caller_sha": "c" * 40,
        "reusable_workflow_sha": "f" * 40, "run_id": run_id, "run_attempt": attempt,
        "job_id": 777, "reviewer": "fixture", "verdict": verdict, "tier": "personal",
        "shadow_mode": "detached", "expected_shadows": [], "attempts": [], "cost": 0, "tokens": [],
        "result": {"verdict": verdict, "findings": findings, "summary": "fixture review"},
    }


def _cli_env(target: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in (
            "GH_TOKEN", "GITHUB_TOKEN", "SILO_ENDPOINT", "SILO_STORE",
            "GITHUB_REPOSITORY", "REPOSITORY_ID", "HEAD_SHA", "RUN_ID",
            "RUN_ATTEMPT", "PR_NUMBER",
        )
    }
    env.update({
        "GITHUB_REPOSITORY": "zlxlabs/caller",
        "REPOSITORY_ID": "123",
        "HEAD_SHA": target,
        "RUN_ID": "999",
        "RUN_ATTEMPT": "1",
        "PR_NUMBER": "42",
    })
    return env


def _annotate_step() -> dict:
    from test_gate_v2_contract import WORKFLOW, yaml

    raw = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return next(
        step for step in raw["jobs"]["primary"]["steps"]
        if step.get("name") == "Annotate primary findings with cross-round relation"
    )


def _run_annotate_step(tmp_path, *, target: str, audit: dict | None = None,
                       raw_audit_bytes: bytes | None = None, previous_payload: dict | None = None):
    """Run the real Annotate step script from gate-v2.yml against real source."""
    step = _annotate_step()
    workspace = tmp_path / "step-workspace"
    runner_temp = workspace / "runner-temp"
    aggregator_parent = workspace / "_gate-silo-src" / ".github" / "actions"
    aggregator_parent.mkdir(parents=True)
    runner_temp.mkdir()
    os.symlink(ROOT / ".github" / "actions" / "gate-aggregator", aggregator_parent / "gate-aggregator")
    script = step["run"].replace("${{ runner.temp }}", str(runner_temp))
    assert "${{" not in script, script
    audit_path = runner_temp / "primary-review-audit.json"
    if raw_audit_bytes is not None:
        audit_path.write_bytes(raw_audit_bytes)
    elif audit is not None:
        audit_path.write_text(json.dumps(audit), encoding="utf-8")
    if previous_payload is not None:
        (runner_temp / "previous-findings.json").write_text(
            json.dumps(previous_payload), encoding="utf-8",
        )
    proc = subprocess.run(
        ["bash", "-c", script],
        cwd=workspace,
        env={**_cli_env(target), "RUNNER_TEMP": str(runner_temp)},
        capture_output=True, text=True, check=False,
    )
    return step, proc, audit_path


def _run_gate(
    tmp_path, monkeypatch, audit_path, target, *, quality_result="success", receipts=(), annotate_rc,
    review_primary_failed=False, run_id=999, attempt=1,
):
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir(exist_ok=True)
    (audit_dir / "primary-review-audit.json").write_bytes(audit_path.read_bytes())
    terminal = tmp_path / "gate-terminal.json"
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-token")
    monkeypatch.setattr(AGG, "_fetch_disposition_receipts", lambda **_kwargs: AGG.DispositionScan(tuple(receipts)))
    # The primary job's conclusion comes from step exit codes, never the audit verdict.
    primary_result = "failure" if annotate_rc != 0 or review_primary_failed else "success"
    args = [
        "--quality-result", quality_result,
        "--caller-checks", "failed" if quality_result == "failure" else "passed",
        "--preflight-result", "success", "--primary-result", primary_result,
        "--runner", "self", "--is-draft", "false", "--is-fork", "false",
        "--pr-author-json", '"owner"', "--review-expected", "true",
        "--repository-id", "123", "--repository", "zlxlabs/caller",
        "--head-sha", target, "--run-id", str(run_id), "--run-attempt", str(attempt),
        "--pr-number", "42", "--audit-source-attempt", str(attempt),
        "--audit-artifact-name", "primary-audit-v2-fixture",
        "--audit-dir", str(audit_dir), "--terminal-path", str(terminal),
        "--summary-path", str(summary),
    ]
    return AGG.main(args), terminal, summary


def test_successful_annotate_with_failing_audit_still_yields_job_audit_mismatch(tmp_path, monkeypatch):
    # When neither review-primary nor annotate failed but the audit says fail,
    # the gate must still fail closed into job_audit_mismatch.
    target = "b" * 40
    audit = _audit(target=target, current_findings=[_finding()])
    _step, proc, audit_path = _run_annotate_step(tmp_path, target=target, audit=audit)
    assert proc.returncode == 0, proc.stderr

    exit_code, terminal_path, _summary = _run_gate(
        tmp_path, monkeypatch, audit_path, target, annotate_rc=proc.returncode,
    )
    terminal = json.loads(terminal_path.read_bytes())
    assert exit_code == 1
    assert (terminal["gate_result"], terminal["classification"], terminal["reason_code"]) == (
        "unavailable", "integration_error", "job_audit_mismatch",
    )


def test_failed_review_primary_plus_successful_annotate_stays_code_fail(tmp_path, monkeypatch):
    # An already-failing review round stays code_fail/primary_findings;
    # annotate exiting 0 must not resurrect the job to success.
    target = "b" * 40
    audit = _audit(target=target, current_findings=[_finding()])
    _step, proc, audit_path = _run_annotate_step(tmp_path, target=target, audit=audit)
    assert proc.returncode == 0, proc.stderr

    exit_code, terminal_path, _summary = _run_gate(
        tmp_path, monkeypatch, audit_path, target,
        annotate_rc=proc.returncode, review_primary_failed=True,
    )
    terminal = json.loads(terminal_path.read_bytes())
    assert exit_code == 1
    assert (terminal["gate_result"], terminal["classification"], terminal["reason_code"]) == (
        "fail", "code_fail", "primary_findings",
    )


def test_annotate_step_propagates_its_own_error_as_1_not_42(tmp_path):
    # Corrupt audit JSON surfaces the annotate command's own exit code 1.
    _step, proc, _audit_path = _run_annotate_step(
        tmp_path, target="b" * 40, raw_audit_bytes=b"{ not json",
    )
    assert proc.returncode == 1
    assert "GATE-CARRY-VERDICT-FLIP" not in proc.stdout


def test_annotate_step_has_no_continue_on_error_and_propagates_exit_code():
    step = _annotate_step()
    script = step["run"]
    assert "continue-on-error" not in step
    assert "set -euo pipefail" in script
    assert "|| rc=$?" not in script
    assert script.rstrip().endswith(
        '--previous-findings-path "${RUNNER_TEMP}/previous-findings.json"'
    )


def test_primary_relation_records_previous_context_source_head(tmp_path):
    source = "a" * 40
    finding = _finding()
    previous_path = tmp_path / "previous.json"
    previous_path.write_text(json.dumps({
        "available": True, "head_sha": source,
        "findings": [finding], "open_findings": [finding],
    }), encoding="utf-8")
    audit_path = tmp_path / "primary-audit.json"
    audit_path.write_text(json.dumps({
        "verdict": "pass", "result": {"findings": []},
    }), encoding="utf-8")
    assert AGG._annotate_primary_audit_cli([
        "--audit-path", str(audit_path), "--previous-findings-path", str(previous_path),
    ]) == 0
    relation = json.loads(audit_path.read_text(encoding="utf-8"))["finding_relation"]
    assert relation["previous_head_sha"] == source


def test_historical_rejected_receipt_not_projected_as_resolved():
    raw_bytes = (ROOT / "tests" / "rejected_receipt_producer_fixture.json").read_bytes()
    receipt = AGG._CONVERGENCE.parse_disposition_receipt(json.loads(raw_bytes))
    audit = AGG._CONVERGENCE.DispositionAudit(
        primary_p1_ids=("finding-one",),
        recorded_receipts=(receipt,),
        rejected_receipts=(),
        statuses=(),
        recorded_finding_ids=("finding-one",),
        remaining_p1_ids=("finding-one",),
    )
    projected = AGG.project_disposition_receipt_audit(audit)
    assert len(projected["recorded"]) == 1
    assert projected["recorded"][0]["disposition_claim"] == "rejected"
    assert projected["resolved"] == []
    assert projected["consumed_count"] == 0
    assert projected["remaining_p1_ids"] == ["finding-one"]
