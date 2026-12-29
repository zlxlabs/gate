"""Cross-process disposition receipt and terminal envelope contract tests."""

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
AGGREGATE_PATH = ROOT / ".github" / "actions" / "gate-aggregator" / "aggregate.py"
DISPOSITION_PRODUCER = ROOT / ".github" / "actions" / "gate-disposition" / "issue_receipt.py"
COUNTEREVIDENCE = {
    "command": "pytest -q tests/test_regression.py",
    "output": "1 passed",
    "result": "refuted",
    "pointer": "tests/test_regression.py::test_regression",
}
COUNTEREVIDENCE_JSON = json.dumps(COUNTEREVIDENCE, sort_keys=True)


def _seed_caller_repo(root, *, relpath="src/lock.py", literal="locked-behavior"):
    repo = Path(root) / "caller"
    if (repo / ".git").exists():
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        return repo, sha, relpath, literal
    (repo / relpath).parent.mkdir(parents=True, exist_ok=True)
    (repo / relpath).write_text(f"{literal}\n", encoding="utf-8")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "gate-test",
        "GIT_AUTHOR_EMAIL": "gate-test@example.com",
        "GIT_COMMITTER_NAME": "gate-test",
        "GIT_COMMITTER_EMAIL": "gate-test@example.com",
    }
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "config", "user.email", "gate-test@example.com"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "config", "user.name", "gate-test"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "add", relpath], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "commit", "-m", "seed"], cwd=repo, check=True, capture_output=True, env=env)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True, env=env).strip()
    return repo, sha, relpath, literal


def _allowlisted_ce(sha, *, relpath="src/lock.py", literal="locked-behavior"):
    return {
        "command": f"git grep -n -F -e {literal} {sha} -- {relpath}",
        "output": "1 passed",
        "result": "refuted",
        "pointer": "tests/test_regression.py::test_regression",
    }


def _bind_head(tmp_path):
    repo, sha, relpath, literal = _seed_caller_repo(tmp_path)
    return repo, sha, _scope(head_sha=sha), _allowlisted_ce(sha, relpath=relpath, literal=literal)


def _aggregate():
    spec = importlib.util.spec_from_file_location("gate_aggregate_artifact", AGGREGATE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


AGG = _aggregate()
CONV = AGG._CONVERGENCE


def _scope(**changes):
    values = dict(
        repository_id=123,
        pr_number=42,
        base_sha="b" * 40,
        head_sha="h" * 40,
        diff_digest="d" * 64,
        policy_version="policy-v1",
        policy_digest="p" * 64,
        tier="internal",
        caller_sha="c" * 40,
        reusable_workflow_sha="w" * 40,
    )
    values.update(changes)
    return CONV.Scope(**values)


SCOPE = _scope()


def _producer_env(**extra):
    env = {"PATH": os.environ["PATH"], "GITHUB_TRIGGERING_ACTOR": "octocat"}
    env.update(extra)
    return env


def _scoped_audit(scope=SCOPE, *, run_id=77, run_attempt=1, verdict="pass"):
    return {
        "kind": "primary_review", "schema_version": 1,
        "repository_id": scope.repository_id, "head_sha": scope.head_sha,
        "run_id": run_id, "run_attempt": run_attempt, "pr": scope.pr_number,
        "verdict": verdict, "reviewer": "codex-sub",
        "base_sha": scope.base_sha, "diff_digest": scope.diff_digest,
        "policy_version": scope.policy_version, "policy_digest": scope.policy_digest,
        "tier": scope.tier, "caller_sha": scope.caller_sha,
        "reusable_workflow_sha": scope.reusable_workflow_sha,
        "result": {"findings": []},
    }


def test_aggregate_cli_terminal_bytes_preserve_review_attempt(tmp_path):
    audit = _scoped_audit()
    audit_dir = tmp_path / "primary-audit"
    audit_dir.mkdir()
    (audit_dir / "primary-review-audit.json").write_bytes(json.dumps(audit, indent=2).encode() + b"\n")
    terminal_path = tmp_path / "gate-terminal.json"
    artifact_name = f"primary-audit-v2-{SCOPE.repository_id}-{SCOPE.head_sha}-77-1"
    subprocess.run([
        sys.executable, str(AGGREGATE_PATH),
        "--quality-result", "success", "--primary-result", "success",
        "--preflight-result", "success", "--runner", "self", "--is-draft", "false",
        "--review-expected", "true", "--pr-author-json", '"zj1123581321"',
        "--repository-id", str(SCOPE.repository_id), "--repository", "zlxlabs/gate",
        "--head-sha", SCOPE.head_sha, "--run-id", "77", "--run-attempt", "2",
        "--pr-number", str(SCOPE.pr_number), "--audit-source-attempt", "1",
        "--audit-artifact-name", artifact_name, "--audit-dir", str(audit_dir),
        "--terminal-path", str(terminal_path),
    ], check=True, capture_output=True, env=_producer_env())
    terminal = json.loads(terminal_path.read_bytes())
    assert terminal["kind"] == "gate_terminal"
    assert terminal["gate_result"] == "pass"
    assert (terminal["repository_id"], terminal["pr_number"], terminal["head_sha"]) == (
        SCOPE.repository_id, SCOPE.pr_number, SCOPE.head_sha,
    )
    assert (terminal["run_id"], terminal["run_attempt"]) == (77, 2)
    assert terminal["audit"] == {"available": True, "source_attempt": 1, "artifact_name": artifact_name}


def test_audit_digest_is_canonical_not_raw_bytes():
    first = _scoped_audit()
    first["duration_ms"] = 1
    second = dict(first)
    second["duration_ms"] = 999
    first_bytes = json.dumps(first, indent=2).encode()
    second_bytes = json.dumps(second, indent=2).encode()
    assert CONV.canonical_audit_digest(first) == CONV.canonical_audit_digest(second)
    assert hashlib.sha256(first_bytes).hexdigest() != hashlib.sha256(second_bytes).hexdigest()


def test_disposition_producer_writes_minimal_receipt_bytes_from_raw_audit(tmp_path):
    repo, sha, scope, counterevidence = _bind_head(tmp_path)
    audit = {
        "kind": "primary_review", "schema_version": 1,
        "repository_id": 123, "pr": 42, "head_sha": sha,
        "base_sha": scope.base_sha, "diff_digest": scope.diff_digest,
        "policy_version": scope.policy_version, "policy_digest": scope.policy_digest,
        "tier": scope.tier,
        "caller_sha": scope.caller_sha, "reusable_workflow_sha": scope.reusable_workflow_sha,
        "run_id": 77, "run_attempt": 1,
        "result": {"findings": [{
            "id": "p1", "severity": "major", "trigger_kind": "inferred",
            "file": "src/lock.py", "line": 12, "category": "correctness",
        }]},
    }
    audit_bytes = json.dumps(audit, indent=2, ensure_ascii=False).encode("utf-8") + b"\n"
    audit_path = tmp_path / "canonical-audit.json"
    audit_path.write_bytes(audit_bytes)
    output_dir = tmp_path / "artifacts"
    epoch = CONV.derive_epoch(scope)
    digest = CONV.canonical_audit_digest(audit)
    argv = [
        sys.executable, str(DISPOSITION_PRODUCER), "issue",
        "--output-dir", str(output_dir), "--audit-path", str(audit_path),
        "--repository-id", "123", "--pr-number", "42", "--head-sha", sha,
        "--finding-id", "p1",
        "--scope-json", json.dumps(scope.as_dict(), sort_keys=True),
        "--reason", "locked upstream behavior",
        "--counterevidence-json", json.dumps(counterevidence),
        "--approver", "octocat",
        "--approver-id", "1",
        "--approved-at", "2026-08-30T12:00:00Z",
        "--repo-dir", str(repo),
    ]
    producer_env = _producer_env(GITHUB_RUN_ID="control-77", GITHUB_ACTOR="maintainer")
    first = subprocess.run(argv, check=True, capture_output=True, text=True, env=producer_env)
    assert first.args == argv
    result = json.loads(first.stdout)
    artifact_path = Path(result["path"])
    payload_bytes = artifact_path.read_bytes()
    payload = json.loads(payload_bytes)
    stable_key = CONV.canonical_finding_key(audit["result"]["findings"][0])
    # gate#240: the target component hashes the canonical JSON of
    # [finding_key, finding_id] so same-key receipts cannot share a name.
    target_digest = hashlib.sha256(
        json.dumps([stable_key, "p1"], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12]
    assert result["artifact"] == f"gate-disposition-receipt-v3-{epoch}-{digest[:12]}-{target_digest}"
    assert payload_bytes == json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert payload["kind"] == CONV.DISPOSITION_RECEIPT_KIND
    assert set(payload) - {"kind"} == set(CONV.DispositionReceipt.__dataclass_fields__) - {"tracking_issue"}
    assert payload["audit_digest"] == digest
    assert payload["finding_id"] == "p1" and payload["finding_key"] == stable_key
    assert payload["approver"] == "octocat"
    assert payload["approver_id"] == 1
    assert payload["approved_at"] == "2026-08-30T12:00:00Z"
    assert payload["triggering_actor"] == "octocat"
    assert payload["triggering_actor_source"] == "env"
    assert payload["schema_version"] == 3
    assert b'"triggering_actor":"octocat"' in payload_bytes
    assert b'"triggering_actor_source":"env"' in payload_bytes
    assert b'"schema_version":3' in payload_bytes
    receipt = CONV.DispositionReceipt(**{
        field: payload[field]
        for field in CONV.DispositionReceipt.__dataclass_fields__
        if field in payload
    })
    assert receipt.as_dict() == {
        field: payload[field] for field in receipt.__dataclass_fields__ if field in payload
    }
    second = subprocess.run(argv, check=True, capture_output=True, text=True, env=producer_env)
    assert json.loads(second.stdout)["written"] is False
    assert artifact_path.read_bytes() == payload_bytes
    parsed = CONV.parse_disposition_receipt(json.loads(payload_bytes))
    primary = CONV.CanonicalPrimary(
        schema_version=1, repository_id=scope.repository_id, pr_number=scope.pr_number,
        head_sha=sha, run_id=77, run_attempt=1, verdict="fail", p1_ids=("p1",),
        p1_findings=(("p1", "major", "inferred", "src/lock.py", 12, "correctness"),),
    )
    status = CONV.validate_disposition_receipt(
        parsed, scope=scope, primary=primary, audit_digest=digest,
    )
    assert (status.active, status.reason) == (True, "active_false_positive")
    assert (parsed.approver, parsed.approver_id, parsed.approved_at) == (
        "octocat", 1, "2026-08-30T12:00:00Z",
    )
    assert (parsed.triggering_actor, parsed.triggering_actor_source) == ("octocat", "env")


def test_disposition_producer_rejects_non_p1_finding(tmp_path):
    audit = {
        "result": {"findings": [{"id": "minor", "severity": "minor"}]},
    }
    audit_path = tmp_path / "audit.json"
    audit_path.write_text(json.dumps(audit, sort_keys=True))
    argv = [
        sys.executable, str(DISPOSITION_PRODUCER), "issue", "--output-dir", str(tmp_path),
        "--audit-path", str(audit_path), "--repository-id", "123", "--pr-number", "42",
        "--head-sha", SCOPE.head_sha, "--finding-id", "minor", "--reason", "reason",
        "--counterevidence-json", COUNTEREVIDENCE_JSON,
        "--approver", "octocat", "--approver-id", "1",
        "--approved-at", "2026-08-30T12:00:00Z",
        "--scope-json", json.dumps(SCOPE.as_dict()),
    ]
    failed = subprocess.run(argv, capture_output=True, text=True, env=_producer_env())
    assert failed.returncode == 1
    assert "finding_id must identify a P1 finding" in failed.stderr


def test_disposition_producer_resolves_stable_key_collision_by_exact_finding_id(tmp_path):
    repo, sha, scope, counterevidence = _bind_head(tmp_path)
    findings = [
        {
            "id": "p1", "severity": "major", "trigger_kind": "inferred",
            "file": "src/lock.py", "line": 12, "category": "correctness",
        },
        {
            "id": "p2", "severity": "major", "trigger_kind": "inferred",
            "file": "src/lock.py", "line": 12, "category": "correctness",
        },
    ]
    audit = {
        "kind": "primary_review", "schema_version": 1,
        "repository_id": 123, "pr": 42, "head_sha": sha,
        "base_sha": scope.base_sha, "diff_digest": scope.diff_digest,
        "policy_version": scope.policy_version, "policy_digest": scope.policy_digest,
        "tier": scope.tier, "caller_sha": scope.caller_sha,
        "reusable_workflow_sha": scope.reusable_workflow_sha,
        "run_id": 77, "run_attempt": 1, "result": {"findings": findings},
    }
    audit_path = tmp_path / "audit.json"
    audit_path.write_text(json.dumps(audit), encoding="utf-8")

    def issue(output_dir, finding_id):
        argv = [
            sys.executable, str(DISPOSITION_PRODUCER), "issue",
            "--output-dir", str(output_dir), "--audit-path", str(audit_path),
            "--repository-id", "123", "--pr-number", "42", "--head-sha", sha,
            "--finding-id", finding_id, "--reason", "reason", "--approver", "octocat",
            "--counterevidence-json", json.dumps(counterevidence),
            "--approver-id", "1", "--approved-at", "2026-08-30T12:00:00Z",
            "--scope-json", json.dumps(scope.as_dict(), sort_keys=True),
            "--repo-dir", str(repo),
        ]
        return subprocess.run(argv, capture_output=True, text=True, env=_producer_env())

    # gate#240: the exact finding_id singles out one of the same-key P1s.
    issued = issue(tmp_path / "out", "p1")
    assert issued.returncode == 0, issued.stderr
    payload = json.loads(
        (tmp_path / "out" / json.loads(issued.stdout)["artifact"]).read_bytes()
    )
    assert payload["finding_id"] == "p1"
    assert payload["finding_key"] == CONV.canonical_finding_key(findings[0])

    # An id outside the collision set never resolves a finding and still
    # fails closed (the receipt-level zero-hit branch is covered in
    # tests/test_gate_convergence.py).
    rejected = issue(tmp_path / "out-rejected", "p3")
    assert rejected.returncode == 1
    assert "finding_id must identify exactly one canonical audit finding" in rejected.stderr
    assert not (tmp_path / "out-rejected").exists()


def test_disposition_producer_rejects_id_and_different_key_collision(tmp_path):
    findings = [
        {
            "id": "placeholder",
            "severity": "major", "trigger_kind": "inferred",
            "file": "src/a.py", "line": 10, "category": "correctness",
        },
        {
            "id": "p2",
            "severity": "major", "trigger_kind": "inferred",
            "file": "src/b.py", "line": 20, "category": "security",
        },
    ]
    target = CONV.canonical_finding_key(findings[1])
    findings[0]["id"] = target
    audit = {
        "kind": "primary_review", "schema_version": 1,
        "repository_id": 123, "pr": 42, "head_sha": SCOPE.head_sha,
        "base_sha": SCOPE.base_sha, "diff_digest": SCOPE.diff_digest,
        "policy_version": SCOPE.policy_version, "policy_digest": SCOPE.policy_digest,
        "tier": SCOPE.tier, "caller_sha": SCOPE.caller_sha,
        "reusable_workflow_sha": SCOPE.reusable_workflow_sha,
        "run_id": 77, "run_attempt": 1, "result": {"findings": findings},
    }
    audit_path = tmp_path / "audit.json"
    audit_path.write_text(json.dumps(audit), encoding="utf-8")
    argv = [
        sys.executable, str(DISPOSITION_PRODUCER), "issue",
        "--output-dir", str(tmp_path / "out"), "--audit-path", str(audit_path),
        "--repository-id", "123", "--pr-number", "42", "--head-sha", SCOPE.head_sha,
        "--finding-id", target, "--reason", "reason", "--approver", "octocat",
        "--counterevidence-json", COUNTEREVIDENCE_JSON,
        "--approver-id", "1", "--approved-at", "2026-08-30T12:00:00Z",
        "--scope-json", json.dumps(SCOPE.as_dict(), sort_keys=True),
    ]
    failed = subprocess.run(argv, capture_output=True, text=True, env=_producer_env())
    assert failed.returncode == 1
    assert "matches both a finding id and a different stable key" in failed.stderr
    assert "cannot determine" in failed.stderr


def test_issue_function_bytes_feed_parse_disposition_receipt(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_TRIGGERING_ACTOR", raising=False)
    repo, sha, scope, counterevidence = _bind_head(tmp_path)
    audit = {
        "kind": "primary_review", "schema_version": 1,
        "repository_id": 123, "pr": 42, "head_sha": sha,
        "base_sha": scope.base_sha, "diff_digest": scope.diff_digest,
        "policy_version": scope.policy_version, "policy_digest": scope.policy_digest,
        "tier": scope.tier,
        "caller_sha": scope.caller_sha, "reusable_workflow_sha": scope.reusable_workflow_sha,
        "run_id": 77, "run_attempt": 1,
        "result": {"findings": [{
            "id": "p1", "severity": "major", "trigger_kind": "inferred",
            "file": "src/lock.py", "line": 12, "category": "correctness",
        }]},
    }
    audit_path = tmp_path / "canonical-audit.json"
    audit_path.write_bytes(json.dumps(audit, indent=2).encode("utf-8") + b"\n")
    output_dir = tmp_path / "out"
    spec = importlib.util.spec_from_file_location("gate_disposition_issue_receipt", DISPOSITION_PRODUCER)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    args = argparse.Namespace(
        output_dir=str(output_dir),
        audit_path=str(audit_path),
        repository_id="123",
        pr_number="42",
        head_sha=sha,
        finding_id="p1",
        reason="locked upstream behavior",
        approver="octocat",
        approver_id="7",
        approved_at="2026-08-30T12:00:00Z",
        triggering_actor="octocat",
        counterevidence_json=json.dumps(counterevidence),
        scope_json=json.dumps(scope.as_dict(), sort_keys=True),
        repo_dir=str(repo),
        input_stdin=False,
    )
    assert module.issue(args, {}) == 0
    produced = next(output_dir.iterdir())
    payload = json.loads(produced.read_bytes())
    receipt = CONV.parse_disposition_receipt(payload)
    primary = CONV.CanonicalPrimary(
        schema_version=1, repository_id=scope.repository_id, pr_number=scope.pr_number,
        head_sha=sha, run_id=77, run_attempt=1, verdict="fail", p1_ids=("p1",),
        p1_findings=(("p1", "major", "inferred", "src/lock.py", 12, "correctness"),),
    )
    status = CONV.validate_disposition_receipt(
        receipt, scope=scope, primary=primary,
        audit_digest=CONV.canonical_audit_digest(audit),
    )
    assert status.reason == "active_false_positive"
    assert (receipt.approver, receipt.approver_id, receipt.approved_at) == (
        "octocat", 7, "2026-08-30T12:00:00Z",
    )
    assert (receipt.triggering_actor, receipt.triggering_actor_source) == ("octocat", "cli")


def _assert_receipt_actor_bytes(path, *, actor, source):
    payload_bytes = path.read_bytes()
    payload = json.loads(payload_bytes)
    assert payload["triggering_actor"] == actor
    assert payload["triggering_actor_source"] == source
    assert payload["schema_version"] == 3
    assert f'"triggering_actor":"{actor}"'.encode("utf-8") in payload_bytes
    assert f'"triggering_actor_source":"{source}"'.encode("utf-8") in payload_bytes
    assert b'"schema_version":3' in payload_bytes
    parsed = CONV.parse_disposition_receipt(payload)
    assert parsed.triggering_actor == actor
    assert parsed.triggering_actor_source == source
    assert parsed.schema_version == 3
    return payload


def test_issue_receipt_env_overrides_cli(tmp_path):
    argv, env = _p1_issue_argv(tmp_path)
    env["GITHUB_TRIGGERING_ACTOR"] = "  env-owner  "
    argv.extend(["--triggering-actor", "cli-actor"])
    result = subprocess.run(argv, capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stderr
    artifact = Path(json.loads(result.stdout)["path"])
    _assert_receipt_actor_bytes(artifact, actor="env-owner", source="env")


def test_issue_receipt_blank_env_falls_through_to_cli(tmp_path):
    argv, env = _p1_issue_argv(tmp_path)
    env["GITHUB_TRIGGERING_ACTOR"] = "   "
    argv.extend(["--triggering-actor", "  cli-actor  ", "--input-stdin"])
    result = subprocess.run(
        argv, capture_output=True, text=True, env=env,
        input=json.dumps({"triggering_actor": "envelope-actor"}),
    )
    assert result.returncode == 0, result.stderr
    artifact = Path(json.loads(result.stdout)["path"])
    _assert_receipt_actor_bytes(artifact, actor="cli-actor", source="cli")


def test_issue_receipt_envelope_when_env_and_cli_blank(tmp_path):
    argv, env = _p1_issue_argv(tmp_path)
    env.pop("GITHUB_TRIGGERING_ACTOR", None)
    argv.append("--input-stdin")
    result = subprocess.run(
        argv, capture_output=True, text=True, env=env,
        input=json.dumps({"triggering_actor": "  envelope-actor  "}),
    )
    assert result.returncode == 0, result.stderr
    artifact = Path(json.loads(result.stdout)["path"])
    _assert_receipt_actor_bytes(artifact, actor="envelope-actor", source="envelope")


def test_issue_receipt_all_blank_sources_fail_closed(tmp_path):
    argv, env = _p1_issue_argv(tmp_path)
    env["GITHUB_TRIGGERING_ACTOR"] = "   "
    argv.extend(["--triggering-actor", "   ", "--input-stdin"])
    result = subprocess.run(
        argv, capture_output=True, text=True, env=env,
        input=json.dumps({"triggering_actor": "   "}),
    )
    assert result.returncode != 0
    assert "triggering_actor is required" in result.stderr
    out_dir = tmp_path / "artifacts"
    assert not out_dir.exists() or list(out_dir.iterdir()) == []


def test_issue_receipt_missing_all_sources_fail_closed(tmp_path):
    argv, env = _p1_issue_argv(tmp_path)
    env.pop("GITHUB_TRIGGERING_ACTOR", None)
    result = subprocess.run(argv, capture_output=True, text=True, env=env)
    assert result.returncode != 0
    assert "triggering_actor is required" in result.stderr
    out_dir = tmp_path / "artifacts"
    assert not out_dir.exists() or list(out_dir.iterdir()) == []


@pytest.mark.parametrize(
    "override,needle",
    [
        ({"--approver": "   "}, "approver must be non-empty"),
        ({"--approver-id": "0"}, "approver_id must be a positive integer"),
        ({"--approver-id": None}, "approver_id is required"),
        ({"--approved-at": "2026-08-30"}, "time-of-day"),
        ({"--approved-at": None}, "approved_at is required"),
        ({"--approved-at": "2026-08-30Tnot-a-time"}, "ISO-8601 timestamp"),
    ],
)
def test_disposition_producer_rejects_malformed_auth_fields(tmp_path, override, needle):
    audit = {
        "kind": "primary_review", "schema_version": 1,
        "repository_id": 123, "pr": 42, "head_sha": SCOPE.head_sha,
        "base_sha": SCOPE.base_sha, "diff_digest": SCOPE.diff_digest,
        "policy_version": SCOPE.policy_version, "policy_digest": SCOPE.policy_digest,
        "tier": SCOPE.tier,
        "caller_sha": SCOPE.caller_sha, "reusable_workflow_sha": SCOPE.reusable_workflow_sha,
        "result": {"findings": [{"id": "p1", "severity": "major", "trigger_kind": "inferred"}]},
    }
    audit_path = tmp_path / "audit.json"
    audit_path.write_text(json.dumps(audit, sort_keys=True))
    argv = [
        sys.executable, str(DISPOSITION_PRODUCER), "issue",
        "--output-dir", str(tmp_path), "--audit-path", str(audit_path),
        "--repository-id", "123", "--pr-number", "42", "--head-sha", SCOPE.head_sha,
        "--finding-id", "p1", "--reason", "reason",
        "--approver", "octocat", "--approver-id", "1",
        "--approved-at", "2026-08-30T12:00:00Z",
        "--scope-json", json.dumps(SCOPE.as_dict()),
        "--counterevidence-json", COUNTEREVIDENCE_JSON,
    ]
    flag, value = next(iter(override.items()))
    index = argv.index(flag)
    if value is None:
        del argv[index:index + 2]
    else:
        argv[index + 1] = value
    failed = subprocess.run(argv, capture_output=True, text=True, env=_producer_env())
    assert failed.returncode == 1
    assert needle in failed.stderr


def _p1_issue_argv(tmp_path, *, approved_at="2026-08-30T12:00:00Z", reason="locked upstream behavior", trigger_kind="inferred"):
    repo, sha, scope, counterevidence = _bind_head(tmp_path)
    finding = {
        "id": "p1", "severity": "major", "file": "src/lock.py", "line": 12,
        "category": "correctness",
    }
    if trigger_kind is not None:
        finding["trigger_kind"] = trigger_kind
    audit = {
        "kind": "primary_review", "schema_version": 1,
        "repository_id": 123, "pr": 42, "head_sha": sha,
        "base_sha": scope.base_sha, "diff_digest": scope.diff_digest,
        "policy_version": scope.policy_version, "policy_digest": scope.policy_digest,
        "tier": scope.tier,
        "caller_sha": scope.caller_sha, "reusable_workflow_sha": scope.reusable_workflow_sha,
        "run_id": 77, "run_attempt": 1,
        "result": {"findings": [finding]},
    }
    audit_path = tmp_path / "canonical-audit.json"
    audit_path.write_text(json.dumps(audit, indent=2), encoding="utf-8")
    argv = [
        sys.executable, str(DISPOSITION_PRODUCER), "issue",
        "--output-dir", str(tmp_path / "artifacts"), "--audit-path", str(audit_path),
        "--repository-id", "123", "--pr-number", "42", "--head-sha", sha,
        "--finding-id", "p1",
        "--scope-json", json.dumps(scope.as_dict(), sort_keys=True),
        "--reason", reason,
        "--approver", "octocat",
        "--approver-id", "1",
        "--approved-at", approved_at,
        "--counterevidence-json", json.dumps(counterevidence),
        "--repo-dir", str(repo),
    ]
    return argv, _producer_env()


def test_disposition_producer_same_params_new_approved_at_is_noop(tmp_path):
    first_argv, env = _p1_issue_argv(tmp_path, approved_at="2026-08-30T12:00:00Z")
    first = subprocess.run(first_argv, check=True, capture_output=True, text=True, env=env)
    first_result = json.loads(first.stdout)
    artifact_path = Path(first_result["path"])
    original = artifact_path.read_bytes()
    second_argv, env = _p1_issue_argv(tmp_path, approved_at="2026-08-30T12:00:01Z")
    second = subprocess.run(second_argv, capture_output=True, text=True, env=env)
    assert second.returncode == 0
    assert json.loads(second.stdout)["written"] is False
    assert artifact_path.read_bytes() == original
    assert "keeping the original" in second.stderr


def test_disposition_producer_reason_change_still_conflicts(tmp_path):
    first_argv, env = _p1_issue_argv(tmp_path, reason="locked upstream behavior")
    subprocess.run(first_argv, check=True, capture_output=True, text=True, env=env)
    second_argv, env = _p1_issue_argv(tmp_path, reason="a different reason")
    second = subprocess.run(second_argv, capture_output=True, text=True, env=env)
    assert second.returncode == 1
    assert "immutable artifact conflict" in second.stderr


@pytest.mark.parametrize("trigger_kind", ["measured", "unmeasurable", None, "unknown"])
def test_disposition_producer_rejects_non_inferred_trigger_kind(tmp_path, trigger_kind):
    argv, env = _p1_issue_argv(tmp_path, trigger_kind=trigger_kind)
    failed = subprocess.run(argv, capture_output=True, text=True, env=env)
    assert failed.returncode == 1
    assert "finding_id must identify an inferred P1 finding" in failed.stderr


def _failing_runtime_audit(*, duration_ms, run_attempt, findings=None):
    findings = findings or [{
        "id": "p1", "severity": "major", "trigger_kind": "inferred",
        "file": "lock.py", "line": 12, "category": "correctness",
    }]
    return {
        "kind": "primary_review", "schema_version": 1,
        "repository_id": SCOPE.repository_id, "pr": SCOPE.pr_number,
        "head_sha": SCOPE.head_sha, "base_sha": SCOPE.base_sha,
        "diff_digest": SCOPE.diff_digest, "policy_version": SCOPE.policy_version,
        "policy_digest": SCOPE.policy_digest, "tier": SCOPE.tier,
        "caller_sha": SCOPE.caller_sha, "reusable_workflow_sha": SCOPE.reusable_workflow_sha,
        "run_id": 77, "run_attempt": run_attempt, "verdict": "fail", "reviewer": "codex-sub",
        "duration_ms": duration_ms, "total_tokens": duration_ms * 3,
        "started_at": f"2026-08-27T0{run_attempt}:00:00Z",
        "result": {"findings": findings},
    }


def test_disposition_receipt_records_same_findings_across_runtime_bytes(tmp_path):
    repo, sha, scope, counterevidence = _bind_head(tmp_path)
    first = _failing_runtime_audit(duration_ms=11, run_attempt=2)
    first["head_sha"] = sha
    second = _failing_runtime_audit(
        duration_ms=99, run_attempt=4,
        findings=[{
            "id": "model-renamed", "severity": "major", "trigger_kind": "inferred",
            "file": "lock.py", "line": 12, "category": "correctness",
        }],
    )
    second["head_sha"] = sha
    assert CONV.canonical_audit_digest(first) == CONV.canonical_audit_digest(second)
    assert hashlib.sha256(json.dumps(first).encode()).hexdigest() != hashlib.sha256(
        json.dumps(second).encode()
    ).hexdigest()
    audit_path = tmp_path / "audit.json"
    audit_path.write_bytes(json.dumps(first, indent=2).encode() + b"\n")
    argv = [
        sys.executable, str(DISPOSITION_PRODUCER), "issue",
        "--output-dir", str(tmp_path / "out"), "--audit-path", str(audit_path),
        "--repository-id", "123", "--pr-number", "42", "--head-sha", sha,
        "--finding-id", "p1", "--reason", "locked upstream behavior",
        "--counterevidence-json", json.dumps(counterevidence),
        "--approver", "octocat", "--approver-id", "1",
        "--approved-at", "2026-08-30T12:00:00Z",
        "--scope-json", json.dumps(scope.as_dict(), sort_keys=True),
        "--repo-dir", str(repo),
    ]
    produced = subprocess.run(argv, check=True, capture_output=True, text=True, env=_producer_env())
    payload = json.loads(Path(json.loads(produced.stdout)["path"]).read_bytes())
    receipt = CONV.parse_disposition_receipt(payload)
    digest = CONV.canonical_audit_digest(second)
    primary = CONV.CanonicalPrimary(
        schema_version=1, repository_id=scope.repository_id, pr_number=scope.pr_number,
        head_sha=sha, run_id=77, run_attempt=4, verdict="fail",
        p1_ids=("model-renamed",),
        p1_findings=(("model-renamed", "major", "inferred", "lock.py", 12, "correctness"),),
    )
    status = CONV.validate_disposition_receipt(
        receipt, scope=scope, primary=primary, audit_digest=digest,
    )
    assert status.reason == "active_false_positive"
    recorded = CONV.record_dispositions(
        primary.p1_ids, (receipt,), scope=scope, primary=primary, audit_digest=digest,
    )
    assert recorded.primary_p1_ids == primary.p1_ids
    assert recorded.recorded_finding_ids == ("model-renamed",)
    other = _failing_runtime_audit(
        duration_ms=99, run_attempt=4,
        findings=[{
            "id": "p2", "severity": "major", "trigger_kind": "inferred",
            "file": "lock.py", "line": 13, "category": "correctness",
        }],
    )
    other["head_sha"] = sha
    mismatched_primary = CONV.CanonicalPrimary(
        schema_version=1, repository_id=scope.repository_id, pr_number=scope.pr_number,
        head_sha=sha, run_id=77, run_attempt=4, verdict="fail",
        p1_ids=("p2",),
        p1_findings=(("p2", "major", "inferred", "lock.py", 13, "correctness"),),
    )
    mismatched = CONV.validate_disposition_receipt(
        receipt, scope=scope, primary=mismatched_primary,
        audit_digest=CONV.canonical_audit_digest(other),
    )
    assert mismatched.reason_code == "audit_digest_mismatch"
    assert receipt.finding_key in mismatched.reason


def test_legacy_raw_bytes_receipt_can_resolve_with_counterevidence():
    audit = _failing_runtime_audit(duration_ms=11, run_attempt=2)
    raw = json.dumps(audit, indent=2).encode() + b"\n"
    legacy = hashlib.sha256(raw).hexdigest()
    canonical = CONV.canonical_audit_digest(audit)
    assert canonical != legacy
    receipt = CONV.DispositionReceipt(
        schema_version=CONV.DISPOSITION_RECEIPT_SCHEMA_VERSION,
        disposition="false-positive",
        repository_id=str(SCOPE.repository_id), pr_number=SCOPE.pr_number,
        epoch=CONV.derive_epoch(SCOPE), head_sha=SCOPE.head_sha,
        audit_digest=legacy, finding_id="p1", reason="locked upstream behavior",
        counterevidence={
            "command": "pytest -q tests/test_regression.py",
            "output": "1 passed",
            "result": "refuted",
            "pointer": "tests/test_regression.py::test_regression",
        },
        approver="octocat", approver_id=1, approved_at="2026-08-30T12:00:00Z",
    )
    identity = AGG.Identity(123, SCOPE.head_sha, 77, 2, 42)
    kwargs = dict(
        quality_result="success", primary_result="failure", runner="self",
        is_draft=False, review_expected=True, audit=audit, audit_error=None,
        identity=identity, pr_author="zj1123581321", audit_source_attempt=2,
        audit_artifact_name="primary-audit-v2-2",
        scope=SCOPE, audit_digest=canonical, waiver_receipts=(receipt,),
    )
    without_legacy = AGG.evaluate(**kwargs)
    with_legacy = AGG.evaluate(**kwargs, legacy_raw_audit_digest=legacy)
    assert without_legacy.gate_result == "fail"
    assert with_legacy.gate_result == "fail"
    assert with_legacy.disposition_audit.recorded_receipts == ()
    assert {reason for _receipt, reason in with_legacy.disposition_audit.rejected_receipts} == {
        "counterevidence_not_rerun",
    }
    assert {reason for _receipt, reason in without_legacy.disposition_audit.rejected_receipts} == {
        "counterevidence_not_rerun",
    }


def _aggregate_case(audit, *, primary_result="success", identity=None):
    identity = identity or AGG.Identity(repository_id=123, head_sha=SCOPE.head_sha, run_id=77, run_attempt=2, pr=42)
    raw = json.dumps(audit, sort_keys=True, separators=(",", ":")).encode() + b"\n"
    return AGG.evaluate(
        quality_result="success", primary_result=primary_result, runner="self",
        is_draft=False, review_expected=True, audit=audit, audit_error=None,
        identity=identity, pr_author="zj1123581321", audit_source_attempt=1,
        audit_artifact_name="primary-audit-v1-1",
        scope=SCOPE, audit_digest=hashlib.sha256(raw).hexdigest(),
    )


@pytest.mark.parametrize("finding", [{}, {"severity": None}, {"severity": 3}, {"severity": "unknown"}, {"id": "minor", "severity": "minor"}, {"id": "nit", "severity": "nit"}])
def test_handoff_requires_known_finding_severity_and_verified_identity(finding):
    audit = {
        "kind": "primary_review", "schema_version": 1, "repository_id": 123,
        "head_sha": SCOPE.head_sha, "run_id": 77, "run_attempt": 1, "pr": 42,
        "verdict": "pass", "reviewer": "codex", "result": {"findings": [finding]},
    }
    outcome = _aggregate_case(audit)
    if finding.get("severity") in ("minor", "nit"):
        assert outcome.disposition_audit is not None
        assert outcome.disposition_audit.primary_p1_ids == ()
    else:
        assert outcome.disposition_audit is None and outcome.reason_code == "audit_invalid"


def test_handoff_rejects_identity_and_job_verdict_mismatch():
    audit = {
        "kind": "primary_review", "schema_version": 1, "repository_id": 123,
        "head_sha": SCOPE.head_sha, "run_id": 77, "run_attempt": 1, "pr": 42,
        "verdict": "pass", "reviewer": "codex", "result": {"findings": []},
    }
    bad_identity = dict(audit, repository_id=999)
    wrong_identity = _aggregate_case(bad_identity)
    wrong_verdict = _aggregate_case(dict(audit, verdict="fail"), primary_result="success")
    for outcome in (wrong_identity, wrong_verdict):
        assert outcome.disposition_audit is None
        assert outcome.gate_result == "unavailable"


def _terminal_record(run_id):
    return json.dumps({
        "schema_version": 1,
        "kind": "gate_terminal",
        "repository": "zlxlabs/gate",
        "repository_id": 123,
        "pr_number": 42,
        "run_id": run_id,
        "run_attempt": 1,
        "head_sha": "a" * 40,
        "gate_result": "pass",
        "primary_result": "success",
        "audit": {"available": True, "source_attempt": 1, "artifact_name": "primary-audit-v2-x"},
        "classification": "code_pass",
        "reason_code": "primary_pass",
    }).encode()


def test_history_budget_exhaustion_is_greppable_and_bounded(monkeypatch, capsys):
    """gate#290 回滚的根因锁：`_load_pr_convergence_history` 的 Silo 读取与
    GitHub 回退共享一个 HISTORY_RECONSTRUCTION 墙钟预算（此处压到 1 秒），
    预算耗尽必须快速判 `history_unavailable` 并打出可 grep 的
    reason=history_budget_exhausted，绝不允许无界扫描拖死汇总 job。
    红验方式：去掉 `_fetch_silo_terminal_history` 里 `silo_timeout()` 的
    deadline 检查后，本测试必须以断言失败转红（打桩为可控 sleep，不存在挂起）。"""
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setenv("GATE_HISTORY_RECONSTRUCTION_BUDGET_SECONDS", "1")
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setattr(AGG, "_pr_target_run_ids", lambda **kwargs: kwargs["run_attempts"].update({101: 1, 102: 1, 103: 1}) or [101, 102, 103])
    keys = [
        f"d30/123/gate-terminal-v1-123-{'a' * 40}-{run_id}-1/gate-terminal.json"
        for run_id in (101, 102, 103)
    ]

    def slow_silo_cli(argv, timeout_s):
        if argv[0] == "list":
            return subprocess.CompletedProcess(
                argv, 0, stdout="".join(f"{key}\n" for key in keys), stderr="",
            )
        time.sleep(0.6)
        name = argv[argv.index("--key") + 1].split("/")[2]
        run_id = int(name.rsplit("-", 2)[-2])
        Path(argv[argv.index("--dest") + 1]).write_bytes(_terminal_record(run_id))
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    monkeypatch.setattr(AGG, "_silo_cli", slow_silo_cli)
    started = time.monotonic()
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=123, pr_number=42,
    )
    elapsed = time.monotonic() - started
    output = capsys.readouterr().out
    assert (status, run_ids) == ("history_unavailable", ())
    assert history.incomplete_reasons == ["history budget exhausted"]
    assert "GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=history_budget_exhausted" in output
    assert elapsed < 5
