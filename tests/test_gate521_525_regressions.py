"""Regressions for #525 deferred preflight edges and #521 ledger surrogate writes."""
import json
import subprocess
import sys
from pathlib import Path

from test_gate_aggregator_dispositions import (
    AGG,
    CONV,
    IDENTITY,
    _deferred_receipt,
    _deferred_status,
    _finding,
    _matrix_audit,
    _scope_for,
)
from test_pr_size_preflight import _commit_raw_path, _module as _preflight_module, _stub_compare
from test_review_ledger import _module as _ledger_module, _v2_audit


def _projection(audit):
    return AGG._GATE_ACTION.disposition_projection(
        audit,
        CONV.CanonicalPrimary(
            schema_version=1,
            repository_id=IDENTITY.repository_id,
            pr_number=IDENTITY.pr,
            head_sha=IDENTITY.head_sha,
            run_id=IDENTITY.run_id,
            run_attempt=IDENTITY.run_attempt,
            verdict=audit["verdict"],
            p1_ids=(),
            p1_findings=(),
        ),
    )


def test_deferred_preflight_keeps_empty_matrix_and_legacy_key_fallback():
    """Empty v1 gate_actions is not a legacy audit; a key-shaped finding_id still matches.

    ``if not gate_actions`` rejects ``{}`` before the v3 branch can return True,
    so validate_disposition_receipt reports deferred_not_allowed_for_tier instead
    of finding_not_current_p1. Dropping the no-finding_key stable-key fallback
    does the same to a legacy receipt whose finding_id is the canonical key.
    """
    empty_audit = _matrix_audit([])
    scope = _scope_for(empty_audit)
    digest = CONV.canonical_audit_digest(empty_audit)
    key = CONV.canonical_finding_key(
        {"file": "src/lock.py", "line": 12, "category": "correctness", "severity": "major"},
    )
    v3 = _deferred_receipt(
        scope, audit_digest=digest, finding_id="f3", finding_key=key,
        tracking_issue="https://github.com/zlxlabs/gate/issues/12",
    )
    _ids, primary, gate_actions, _note = _projection(empty_audit)
    assert gate_actions == {}
    assert AGG._GATE_ACTION.deferred_release_allowed(
        v3, primary=primary, gate_actions=gate_actions,
    ) is True
    assert AGG._GATE_ACTION.deferred_release_allowed(
        v3, primary=primary, gate_actions=None,
    ) is False
    status, _ids = _deferred_status(empty_audit, v3)
    assert (status.valid, status.active, status.reason_code) == (
        False, False, "finding_not_current_p1",
    )

    target = _finding("f3", line=12, gate_action="must_respond")
    keyed = _matrix_audit([target])
    legacy = _deferred_receipt(
        _scope_for(keyed),
        audit_digest=CONV.canonical_audit_digest(keyed),
        finding_id=CONV.canonical_finding_key(target),
        tracking_issue="https://github.com/zlxlabs/gate/issues/12",
    )
    assert legacy.finding_key == ""
    _ids, primary, gate_actions, _note = _projection(keyed)
    assert AGG._GATE_ACTION.deferred_release_allowed(
        legacy, primary=primary, gate_actions=gate_actions,
    ) is True
    status, _ids = _deferred_status(keyed, legacy)
    assert status.reason_code == "finding_target_not_exact"
    assert status.active is False


def test_ledger_writes_utf8_for_preflight_non_utf8_excluded_path(tmp_path, monkeypatch, capsys):
    preflight = _preflight_module()
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
    base = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    raw_path = "目录".encode() + b"/\xff.png"
    _commit_raw_path(repo, raw_path, b"\x89PNG\r\n")
    subprocess.run(["git", "commit", "-qm", "head"], cwd=repo, check=True)
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    produced = tmp_path / "preflight.json"
    monkeypatch.chdir(repo)
    monkeypatch.setenv("GITHUB_REPOSITORY", "fixture/repo")
    monkeypatch.setenv("PR_NUMBER", "0")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    _stub_compare(preflight, monkeypatch, base)
    monkeypatch.setattr(sys, "argv", [
        "preflight.py", "--base-sha", base, "--head-sha", head,
        "--max-diff-lines", "20", "--warn-lines", "40", "--max-review-shards", "3",
        "--output", str(produced),
    ])
    assert preflight.main() == 0
    capsys.readouterr()
    produced_bytes = produced.read_bytes()
    produced_bytes.decode("utf-8")
    measured = json.loads(produced_bytes.decode("utf-8"))
    assert measured["excluded_files"][0]["path"].encode("utf-8", "surrogateescape") == raw_path

    ledger = _ledger_module()
    audit_path = tmp_path / "audit.json"
    audit_path.write_text(json.dumps(_v2_audit("pass")), encoding="utf-8")
    output = tmp_path / "ledger.jsonl"
    monkeypatch.setattr(sys, "argv", [
        "build_ledger.py",
        "--audit-path", str(audit_path),
        "--preflight-path", str(produced),
        "--install-path", str(tmp_path / "missing-install.json"),
        "--output", str(output),
        "--repository", "zlxlabs/app",
        "--pr-number", "7",
        "--run-id", "10",
        "--run-attempt", "1",
        "--head-sha", "head",
        "--expected-repository-id", "123",
        "--expected-base-sha", "base",
        "--expected-caller-sha", "b" * 40,
        "--expected-reusable-workflow-sha", "c" * 40,
        "--codex-expected", "true",
    ])
    assert ledger.main() == 0
    stdout = capsys.readouterr().out.encode("utf-8")
    ledger_bytes = output.read_bytes()
    for payload in (ledger_bytes, stdout):
        payload.decode("utf-8")
        row = json.loads(payload.decode("utf-8"))
        path = row["preflight"]["excluded_files"][0]["path"]
        assert path.encode("utf-8", "surrogateescape") == raw_path

    chinese = tmp_path / "chinese.jsonl"
    plain = json.loads(ledger_bytes.decode("utf-8"))
    plain["preflight"]["excluded_files"][0]["path"] = "目录/报告.png"
    ledger.write_ledger(chinese, plain)
    chinese_bytes = chinese.read_bytes()
    assert "目录".encode() in chinese_bytes
    assert json.loads(chinese_bytes.decode("utf-8"))["preflight"]["excluded_files"][0]["path"] == "目录/报告.png"
