"""Contract tests for gate-v2.yml's ``reply_arbiter_enforce`` job (#2649 card D2).

The job runs the same two producer legs as the shadow job, but it publishes the
arbiter artifact (gzip+base64) for the required gate to consume, and it stays
off unless the tier switch is the literal ``1`` and the shadow switch is not.
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import re
import subprocess
from pathlib import Path

import yaml

from test_gate_v2_reply_arbiter_shadow import (
    GHA_VALUES,
    _bash,
    _comparison,
    _split_top_level,
    _substitute,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"
JOB = "reply_arbiter_enforce"


def _raw() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _job() -> dict:
    return _raw()["jobs"][JOB]


def _step(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step.get("name") == name)


def _context(**overrides) -> dict:
    context = {
        "needs": {"primary": {"result": "success"}},
        "vars": {
            "REPLY_ARBITER_ENFORCE_PERSONAL": "1",
            "REPLY_ARBITER_ENFORCE_INTERNAL": None,
            "REPLY_ARBITER_ENFORCE_SAAS": None,
            "REPLY_ARBITER_SHADOW": "0",
        },
        "inputs": {"tier": "personal"},
        "github": {
            "repository": "zlxlabs/gate",
            "event": {"pull_request": {"head": {"repo": {"full_name": "zlxlabs/gate"}}}},
        },
    }
    for path, value in overrides.items():
        node = context
        parts = path.split(".")
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        if value is None and parts[-1] in node:
            node.pop(parts[-1])
        else:
            node[parts[-1]] = value
    return context


def _evaluate(condition: str, context: dict) -> bool:
    """The enforce ``if``: one primary-result disjunction plus one tier disjunction."""
    body = condition.strip()
    assert body.startswith("${{") and body.endswith("}}")
    expression = body[3:-2].strip()
    disjunctions = 0
    for conjunct in _split_top_level(expression, "&&"):
        conjunct = conjunct.strip()
        if conjunct in ("always()", "!cancelled()"):
            continue
        if conjunct.startswith("(") and conjunct.endswith(")"):
            alternatives = [part.strip() for part in _split_top_level(conjunct[1:-1], "||")]
            disjunctions += 1
            if not any(_tier_or_result(part, context) for part in alternatives):
                return False
        elif not _comparison(conjunct, context):
            return False
    assert disjunctions == 2, disjunctions
    return True


def _tier_or_result(part: str, context: dict) -> bool:
    """A disjunct is a primary-result comparison or one ``(tier && switch)`` pair."""
    inner = part.strip()
    if inner.startswith("(") and inner.endswith(")"):
        inner = inner[1:-1].strip()
    if "&&" not in inner:
        return _comparison(inner, context)
    return all(_comparison(piece.strip(), context) for piece in _split_top_level(inner, "&&"))


def test_enforce_if_is_tier_literal_and_mutually_exclusive_with_shadow():
    condition = _job()["if"]
    assert condition.startswith("${{ !cancelled() &&")
    assert "vars.REPLY_ARBITER_SHADOW != '1'" in condition
    for tier, variable in (
        ("personal", "REPLY_ARBITER_ENFORCE_PERSONAL"),
        ("internal", "REPLY_ARBITER_ENFORCE_INTERNAL"),
        ("saas", "REPLY_ARBITER_ENFORCE_SAAS"),
    ):
        assert f"inputs.tier == '{tier}' && vars.{variable} == '1'" in condition
        assert _evaluate(condition, _context(**{
            "inputs.tier": tier, f"vars.{variable}": "1",
        })) is True
        assert _evaluate(condition, _context(**{
            "inputs.tier": tier, f"vars.{variable}": "1",
            "needs.primary.result": "failure",
        })) is True
    # Both switches at '1': the shadow wins and enforce does not run (item 11).
    assert _evaluate(condition, _context(**{"vars.REPLY_ARBITER_SHADOW": "1"})) is False
    refused = {
        "primary cancelled": {"needs.primary.result": "cancelled"},
        "primary skipped": {"needs.primary.result": "skipped"},
        "personal switch is 0": {"vars.REPLY_ARBITER_ENFORCE_PERSONAL": "0"},
        "personal switch looks truthy": {"vars.REPLY_ARBITER_ENFORCE_PERSONAL": "true"},
        "personal switch missing": {"vars.REPLY_ARBITER_ENFORCE_PERSONAL": None},
        "wrong tier for the set switch": {"inputs.tier": "internal"},
        "fork": {"github.event.pull_request.head.repo.full_name": "attacker/gate"},
    }
    for label, overrides in refused.items():
        assert _evaluate(condition, _context(**overrides)) is False, label


def test_enforce_budget_locks_two_legs_plus_reserve_and_gate_reads_the_output():
    job = _job()
    legs = _step(job, "Run reply author and arbiter legs")
    timeout = job["timeout-minutes"]
    assert type(timeout) is int
    leg_budget_s = int(legs["env"]["REVIEW_GATE_TIMEOUT_S"])
    assert timeout == (leg_budget_s * 2) // 60 + 5
    assert timeout == 35 and leg_budget_s == 900
    publish = _step(job, "Publish arbiter release to job output")
    assert publish["id"] == "publish-release-output"
    assert "arbiter_exit == '0'" in publish["if"]
    assert job["outputs"]["release_b64"].endswith("outputs.release_b64 }}")
    assert job["outputs"]["release_attempt"].endswith("outputs.release_attempt }}")
    gate = _raw()["jobs"]["gate"]
    assert gate["needs"] == ["quality", "primary", "classify_pr_paths", JOB]
    aggregate = next(
        step for step in gate["steps"] if step.get("name") == "Aggregate required verdict"
    )
    assert aggregate["env"]["ARBITER_RELEASE_B64"] == (
        "${{ needs.reply_arbiter_enforce.outputs.release_b64 }}"
    )
    assert aggregate["env"]["ARBITER_RELEASE_ATTEMPT"] == (
        "${{ needs.reply_arbiter_enforce.outputs.release_attempt }}"
    )
    assert "--arbiter-release-b64" in aggregate["run"]
    assert "--arbiter-release-switch" in aggregate["run"]
    # A skipped enforce (draft / fork / hosted / review-exempt all skip primary,
    # which skips this job) contributes an empty output; the gate still runs.
    assert str(gate["if"]).startswith("${{ always()")


def test_enforce_record_upload_uses_its_own_d30_prefix():
    job = _job()
    upload = _step(job, "Upload reply arbiter enforce record")
    name = _substitute(upload["env"]["ARTIFACT_NAME"])
    assert name.startswith("reply-arbiter-enforce-v1-")
    assert "reply-arbiter-shadow" not in name
    record = _step(job, "Build reply arbiter enforce record")
    assert "scripts/reply_arbiter_enforce.py" in record["run"]
    assert "scripts/reply_arbiter_shadow.py" not in record["run"]


def test_publish_step_emits_the_real_artifact_bytes_or_nothing(tmp_path):
    """Cross-job boundary: the step's gzip+base64 is the artifact, or empty on failure."""
    job = _job()
    publish = _step(job, "Publish arbiter release to job output")
    artifact = tmp_path / "arbiter-audit.json"
    payload = b'{"schema":"arbiter-audit/v1","decisions":[]}\n'
    artifact.write_bytes(payload)
    output = tmp_path / "github_output"
    summary = tmp_path / "summary.md"
    env = {
        "ARBITER_PATH": str(artifact),
        "MAX_PAYLOAD_CHARS": "120000",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
    }
    # The step body references github.run_attempt; substitute the one expression.
    run = publish["run"].replace("${{ github.run_attempt }}", "3")
    result = _bash(run, env, tmp_path)
    assert result.returncode == 0, result.stderr
    published = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()
    )
    decoded = gzip.decompress(base64.b64decode(published["release_b64"]))
    assert decoded == payload
    assert published["release_attempt"] == "3"

    missing = tmp_path / "absent.json"
    output.write_text("", encoding="utf-8")
    env["ARBITER_PATH"] = str(missing)
    result = _bash(run, env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert output.read_text(encoding="utf-8") == ""
    assert "artifact_missing" in summary.read_text(encoding="utf-8")


def test_entry_failure_record_keeps_the_job_green(tmp_path):
    """Item 1 at the job boundary: a non-zero author leg is a record, exit 0."""
    script = REPO_ROOT / "scripts" / "reply_arbiter_enforce.py"
    audit = tmp_path / "audit.json"
    audit.write_text(json.dumps({
        "head_sha": "a" * 40, "base_sha": "b" * 40, "merge_base_sha": "b" * 40,
        "repository": "zlxlabs/gate",
        "result": {"findings": [{"id": "p1", "gate_action": "must_respond"}]},
    }), encoding="utf-8")
    record_path = tmp_path / "out" / "record.json"
    summary = tmp_path / "summary.md"
    result = subprocess.run(
        ["python3", str(script), "record", "--out", str(record_path), "--audit", str(audit),
         "--audit-attempt", "1", "--head", "a" * 40, "--repository", "zlxlabs/gate",
         "--pr", "7", "--run-id", "1", "--run-attempt", "1", "--status", "ok",
         "--author-exit", "2", "--summary-path", str(summary)],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["schema"] == "reply-arbiter-enforce/v1"
    assert record["reason"] == "entry_failed"
    assert record["entry_failures"]["author"]["exit"] == 2
    assert "author:author_entry_failed" in summary.read_text(encoding="utf-8")
