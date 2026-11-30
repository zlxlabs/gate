"""gate#492 (G6): carried-finding verdict flips must fail the primary job.

Layer 1 (deadlock): ``_annotate_primary_audit_cli`` used to flip a passing
audit to fail AFTER "Run review-primary" had locked a success job conclusion,
so the gate failed closed into ``job_audit_mismatch`` — a terminal with no
usable audit, hence unappealable. The flip now prints a
``GATE-CARRY-VERDICT-FLIP`` sentinel and returns a distinct exit code that
gate-v2.yml's "Annotate primary findings with cross-round relation" step turns
into a step failure, so the gate classifies code_fail/primary_findings — an
appealable terminal. An audit that was already failing is untouched.

Layer 2 (wrong carry): on a same-head rerun the blob criterion compared the
tree against itself (always equal); ``blockers()`` now releases such findings
with reason ``same_head_no_evidence`` instead of carrying them.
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

FLIP_EXIT_CODE = AGG._PREVIOUS_CONTEXT.CARRY_VERDICT_FLIP_EXIT_CODE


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


def test_real_cli_carry_flip_exits_distinctly_and_prints_sentinel(tmp_path):
    target = "b" * 40
    prior, previous_path, audit_path = _pass_audit_with_carryable_prior(tmp_path, target)

    proc = subprocess.run(
        [
            sys.executable, str(MODULE_PATH), "--annotate-primary-audit",
            "--audit-path", str(audit_path), "--previous-findings-path", str(previous_path),
        ],
        cwd=ROOT, env=_cli_env(target), capture_output=True, text=True, check=False,
    )

    assert proc.returncode == FLIP_EXIT_CODE == 42, proc.stderr
    assert f"GATE-CARRY-VERDICT-FLIP id={prior['id']}" in proc.stdout
    assert f"GATE-CARRIED-FINDING id={prior['id']}" in proc.stdout
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    assert audit["verdict"] == audit["result"]["verdict"] == "fail"
    assert [item["id"] for item in audit["finding_relation"]["carried_findings"]] == [prior["id"]]


def test_workflow_annotate_step_fails_on_flip_and_gate_classifies_code_fail(tmp_path, monkeypatch):
    from test_gate_v2_contract import WORKFLOW, yaml

    raw = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    step = next(
        step for step in raw["jobs"]["primary"]["steps"]
        if step.get("name") == "Annotate primary findings with cross-round relation"
    )
    workspace = tmp_path / "workflow-step"
    runner_temp = workspace / "runner-temp"
    aggregator_dir = workspace / "_gate-silo-src" / ".github" / "actions"
    aggregator_dir.mkdir(parents=True)
    runner_temp.mkdir()
    os.symlink(ROOT / ".github" / "actions" / "gate-aggregator", aggregator_dir / "gate-aggregator")
    script = step["run"].replace("${{ runner.temp }}", str(runner_temp))
    assert "${{" not in script, script

    target = "b" * 40
    prior, previous_path, audit_path = _pass_audit_with_carryable_prior(runner_temp, target)
    proc = subprocess.run(
        ["bash", "-c", script],
        cwd=workspace,
        env={**_cli_env(target), "RUNNER_TEMP": str(runner_temp)},
        capture_output=True, text=True, check=False,
    )

    assert proc.returncode != 0
    assert f"GATE-CARRY-VERDICT-FLIP id={prior['id']}" in proc.stdout
    assert "::error::" in proc.stdout

    # The step failure makes the primary job red, so the gate job sees
    # primary_result=failure together with the flipped verdict=fail audit and
    # classifies an appealable code_fail — not the job_audit_mismatch deadlock.
    exit_code, terminal_path, _summary = _run_gate(tmp_path, monkeypatch, audit_path, target)
    terminal = json.loads(terminal_path.read_bytes())
    assert exit_code == 1
    assert (terminal["gate_result"], terminal["classification"], terminal["reason_code"]) == (
        "fail", "code_fail", "primary_findings",
    )
    assert terminal["finding_relation"]["carried_findings"]


def test_carry_into_an_already_failing_audit_keeps_exit_zero_and_no_sentinel(
    tmp_path, monkeypatch, capsys,
):
    repo, source, target = _two_commit_repo(tmp_path)
    current = _finding(id="current-round-major", file="src/other.py", line=5)
    audit_path = _annotate(tmp_path, monkeypatch, repo, source, target, current_findings=[current])

    audit = json.loads(audit_path.read_bytes())
    assert audit["verdict"] == audit["result"]["verdict"] == "fail"
    assert {finding["id"] for finding in audit["result"]["findings"]} == {
        "current-round-major", "sol-review-1",
    }
    out = capsys.readouterr().out
    assert "GATE-CARRIED-FINDING id=sol-review-1" in out
    assert "GATE-CARRY-VERDICT-FLIP" not in out


def test_same_head_rerun_releases_carry_as_same_head_no_evidence(tmp_path, monkeypatch, capsys):
    repo, source, _target = _two_commit_repo(tmp_path)
    audit_path = _annotate(tmp_path, monkeypatch, repo, source, source)

    audit = json.loads(audit_path.read_bytes())
    assert audit["verdict"] == audit["result"]["verdict"] == "pass"
    assert audit["result"]["findings"] == []
    assert "carried_findings" not in audit["finding_relation"]
    assert "GATE-CARRY-RELEASED id=sol-review-1 reason=same_head_no_evidence" in capsys.readouterr().out


def test_different_head_unchanged_blob_still_carries(tmp_path, monkeypatch):
    repo, source, target = _two_commit_repo(tmp_path)
    audit_path = _annotate(tmp_path, monkeypatch, repo, source, target, expect_flip=True)

    audit = json.loads(audit_path.read_bytes())
    assert audit["finding_relation"]["carried_findings"] == [{
        "id": "sol-review-1",
        "carried_from_head_sha": source,
        "evidence_reason": "blob_unchanged",
    }]
