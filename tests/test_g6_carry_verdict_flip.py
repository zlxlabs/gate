"""gate#492 (G6): a carried-finding verdict flip must fail the primary job.

``_annotate_primary_audit_cli`` used to flip a passing audit to fail AFTER
"Run review-primary" had locked a success job conclusion, so the gate failed
closed into ``job_audit_mismatch`` — a terminal with no usable audit, hence
unappealable. The flip now prints a ``GATE-CARRY-VERDICT-FLIP`` sentinel and
exits 42; gate-v2.yml's "Annotate primary findings with cross-round relation"
step propagates that exit code, so the gate classifies
code_fail/primary_findings — an appealable terminal. An audit that was
already failing is untouched.

This file locks the exit-code contract as the literal 42 (the public CLI
contract the workflow step consumes), never the producer's constant, so the
tests collect and fail per-function on the unfixed baseline.

Scope note: this PR deliberately does NOT change carry policy for same-head
reruns; the stale-carry question is designed separately (review verdict on
PR #493).
"""
from __future__ import annotations

import os
import subprocess
import sys

from test_carry_blockers import (
    AGG,
    _annotate,
    _audit,
    _finding,
    _run_gate,
    _two_commit_repo,
    json,
)
from test_gate_aggregator import MODULE_PATH, ROOT

# The public contract gate-v2.yml's Annotate step consumes; asserted as a
# literal so these tests collect and fail per-function on the base commit.
FLIP_EXIT_CODE = 42


def _cli_env(target: str) -> dict[str, str]:
    env = {
        key: value
        for key, value in os.environ.items()
        if key
        not in (
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "SILO_ENDPOINT",
            "SILO_STORE",
            "GITHUB_REPOSITORY",
            "REPOSITORY_ID",
            "HEAD_SHA",
            "RUN_ID",
            "RUN_ATTEMPT",
            "PR_NUMBER",
        )
    }
    # No token on purpose: blob evidence stays unavailable, so the carry
    # decision fails closed (blob_evidence_unavailable) without any network.
    env.update({
        "GITHUB_REPOSITORY": "zlxlabs/caller",
        "REPOSITORY_ID": "123",
        "HEAD_SHA": target,
        "RUN_ID": "999",
        "RUN_ATTEMPT": "1",
        "PR_NUMBER": "42",
    })
    return env


def _pass_audit_with_carryable_prior(tmp_path, target: str):
    prior = _finding()
    previous_path = tmp_path / "previous-findings.json"
    previous_path.write_text(json.dumps({
        "available": True, "head_sha": "a" * 40,
        "findings": [prior], "open_findings": [prior],
    }), encoding="utf-8")
    audit_path = tmp_path / "primary-review-audit.json"
    audit_path.write_text(json.dumps(_audit(target=target)), encoding="utf-8")
    return prior, previous_path, audit_path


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


def test_real_cli_carry_flip_exits_42_and_prints_sentinel(tmp_path):
    target = "b" * 40
    prior, previous_path, audit_path = _pass_audit_with_carryable_prior(tmp_path, target)

    proc = subprocess.run(
        [
            sys.executable, str(MODULE_PATH), "--annotate-primary-audit",
            "--audit-path", str(audit_path), "--previous-findings-path", str(previous_path),
        ],
        cwd=ROOT, env=_cli_env(target), capture_output=True, text=True, check=False,
    )

    assert proc.returncode == FLIP_EXIT_CODE, proc.stderr
    assert f"GATE-CARRY-VERDICT-FLIP id={prior['id']}" in proc.stdout
    assert f"GATE-CARRIED-FINDING id={prior['id']}" in proc.stdout
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit["verdict"] == audit["result"]["verdict"] == "fail"
    assert [item["id"] for item in audit["finding_relation"]["carried_findings"]] == [prior["id"]]


def test_workflow_step_exit_code_drives_job_status_and_gate_classifies_code_fail(tmp_path, monkeypatch):
    target = "b" * 40
    prior = _finding()
    _step, proc, audit_path = _run_annotate_step(
        tmp_path, target=target, audit=_audit(target=target),
        previous_payload={
            "available": True, "head_sha": "a" * 40,
            "findings": [prior], "open_findings": [prior],
        },
    )

    # The step propagates the flip exit code verbatim — not just "nonzero".
    assert proc.returncode == FLIP_EXIT_CODE, proc.stderr
    assert f"GATE-CARRY-VERDICT-FLIP id={prior['id']}" in proc.stdout
    assert "::error::" in proc.stdout

    # The primary job's status is derived from the step's ACTUAL exit code
    # (review-primary passed in this scenario), so the gate job sees
    # primary_result=failure together with the flipped verdict=fail audit and
    # classifies an appealable code_fail — not the job_audit_mismatch deadlock.
    exit_code, terminal_path, _summary = _run_gate(
        tmp_path, monkeypatch, audit_path, target, annotate_rc=proc.returncode,
    )
    terminal = json.loads(terminal_path.read_bytes())
    assert exit_code == 1
    assert (terminal["gate_result"], terminal["classification"], terminal["reason_code"]) == (
        "fail", "code_fail", "primary_findings",
    )
    assert terminal["finding_relation"]["carried_findings"]


def test_successful_annotate_with_failing_audit_still_yields_job_audit_mismatch(tmp_path, monkeypatch):
    # Behavior-preservation control for the deadlock detector: when neither
    # review-primary nor the annotate step failed (rc == 0) but the audit says
    # fail, the gate must still fail closed into job_audit_mismatch.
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
    # Behavior-preservation control: an already-failing review round is
    # classified code_fail/primary_findings; annotate exiting 0 must not
    # resurrect the job to success.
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
    # A genuinely broken annotate run (corrupt audit JSON) must surface as its
    # own exit code 1, never as the flip signal.
    _step, proc, _audit_path = _run_annotate_step(
        tmp_path, target="b" * 40, raw_audit_bytes=b"{ not json",
    )
    assert proc.returncode == 1
    assert "GATE-CARRY-VERDICT-FLIP" not in proc.stdout


def test_annotate_step_has_no_continue_on_error_and_propagates_exit_code():
    step = _annotate_step()
    assert "continue-on-error" not in step
    assert step["run"].rstrip().endswith('exit "$rc"')


def test_carry_into_an_already_failing_audit_keeps_exit_zero_and_no_sentinel(
    tmp_path, monkeypatch, capsys,
):
    repo, source, target = _two_commit_repo(tmp_path)
    current = _finding(id="current-round-major", file="src/other.py", line=5)
    audit_path, rc = _annotate(tmp_path, monkeypatch, repo, source, target, current_findings=[current])
    assert rc == 0

    audit = json.loads(audit_path.read_bytes())
    assert audit["verdict"] == audit["result"]["verdict"] == "fail"
    assert {finding["id"] for finding in audit["result"]["findings"]} == {
        "current-round-major", "sol-review-1",
    }
    out = capsys.readouterr().out
    assert "GATE-CARRIED-FINDING id=sol-review-1" in out
    assert "GATE-CARRY-VERDICT-FLIP" not in out
