"""Carry blockers must keep an unhandled sol must_respond finding closed."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
AGGREGATE_PATH = ROOT / ".github/actions/gate-aggregator/aggregate.py"
LEDGER_PATH = ROOT / ".github/actions/review-ledger/build_ledger.py"
REJECTED_RECEIPT_FIXTURE = ROOT / "tests/rejected_receipt_producer_fixture.json"


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


AGG = _load("carry_blockers_aggregate_test", AGGREGATE_PATH)
LEDGER = _load("carry_blockers_ledger_test", LEDGER_PATH)
CARRY = AGG._CARRY_BLOCKERS

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Gate Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Gate Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}


def _git(*args: str, cwd: Path) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args], cwd=cwd, env={**os.environ, **GIT_ENV},
        check=True, capture_output=True, text=True,
    )
    return proc.stdout.strip()


def _two_commit_repo(
    tmp_path: Path, *, change_file: bool = False, delete_file: bool = False, file: str = "src/module.py",
) -> tuple[Path, str, str]:
    repo = tmp_path / "caller"
    repo.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo)
    path = repo / file
    path.parent.mkdir(parents=True)
    path.write_text("answer = 42\n", encoding="utf-8")
    _git("add", "--", file, cwd=repo)
    _git("commit", "-qm", "previous review head", cwd=repo)
    source = _git("rev-parse", "HEAD", cwd=repo)
    if delete_file:
        _git("rm", "--", file, cwd=repo)
        _git("commit", "-qm", "delete finding file", cwd=repo)
    elif change_file:
        path.write_text("answer = 43\n", encoding="utf-8")
        _git("add", "--", file, cwd=repo)
        _git("commit", "-qm", "change finding file", cwd=repo)
    else:
        _git("commit", "--allow-empty", "-qm", "new head, same file blob", cwd=repo)
    target = _git("rev-parse", "HEAD", cwd=repo)
    return repo, source, target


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


def _annotate(
    tmp_path, monkeypatch, repo, source, target, *, prior=None, current_findings=None,
    open_findings=None, missing_blobs=False, missing_env=None, expect_flip=False,
    previous_path=None, run_id=999, attempt=1, blocking_matrix=False,
):
    if previous_path is None:
        prior = prior or _finding()
        previous_path = tmp_path / "previous-findings.json"
        previous_path.write_text(json.dumps({
            "available": True, "head_sha": source, "findings": [prior],
            "open_findings": [prior] if open_findings is None else open_findings,
        }), encoding="utf-8")
    audit_path = tmp_path / "primary-audit.json"
    audit = _audit(target=target, current_findings=current_findings, run_id=run_id, attempt=attempt)
    if blocking_matrix:
        audit["blocking_matrix"] = {"version": 1, "tier": "personal"}
    audit_path.write_text(json.dumps(audit), encoding="utf-8")
    monkeypatch.setenv("GITHUB_REPOSITORY", "zlxlabs/caller")
    monkeypatch.setenv("REPOSITORY_ID", "123")
    monkeypatch.setenv("HEAD_SHA", target)
    monkeypatch.setenv("RUN_ID", str(run_id))
    monkeypatch.setenv("RUN_ATTEMPT", str(attempt))
    monkeypatch.setenv("PR_NUMBER", "42")
    monkeypatch.setenv("GH_TOKEN", "fixture-token")
    if missing_env:
        monkeypatch.delenv(missing_env)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    git_config = tmp_path / "gitconfig"
    remote = tmp_path / "nonexistent-repo" if missing_blobs else repo
    git_config.write_text(
        f'[url "{remote.as_uri()}"]\n\tinsteadOf = https://github.com/zlxlabs/caller.git\n', encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(git_config))
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", "/dev/null")

    rc = AGG._annotate_primary_audit_cli([
        "--audit-path", str(audit_path), "--previous-findings-path", str(previous_path),
    ])
    # 42 is the public CLI contract for a carried-finding verdict flip
    # (gate#492); tests assert the literal, not the producer's constant.
    assert rc == (42 if expect_flip else 0)
    return audit_path, rc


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
    # The primary job's conclusion is derived from step exit codes, never from
    # the audit verdict: a failed review-primary step or a failed annotate step
    # (including the carry verdict-flip code 42) makes the job red (gate#492).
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


def test_primary_audit_carries_unreleased_sol_finding_and_current_run_rejection_releases(
    tmp_path, monkeypatch, capsys,
):
    repo, source, target = _two_commit_repo(tmp_path)
    audit_path, rc = _annotate(tmp_path, monkeypatch, repo, source, target, expect_flip=True)
    raw_audit = audit_path.read_bytes()
    assert raw_audit.endswith(b"\n")
    audit = json.loads(raw_audit)
    prior = _finding()
    assert audit["result"]["findings"] == [prior]
    assert audit["result"]["verdict"] == audit["verdict"] == "fail"
    assert audit["finding_relation"]["carried_findings"] == [{
        "id": prior["id"], "carried_from_head_sha": source,
        "evidence_reason": "blob_unchanged",
    }]
    out = capsys.readouterr().out
    assert "GATE-CARRIED-FINDING id=sol-review-1 reason=blob_unchanged" in out
    assert "GATE-CARRY-VERDICT-FLIP id=sol-review-1" in out

    blocked, terminal_path, _summary = _run_gate(tmp_path, monkeypatch, audit_path, target, annotate_rc=rc)
    terminal = json.loads(terminal_path.read_bytes())
    assert blocked == 1
    assert (terminal["gate_result"], terminal["classification"], terminal["reason_code"]) == (
        "fail", "code_fail", "primary_findings",
    )
    assert terminal["finding_relation"]["carried_findings"] == audit["finding_relation"]["carried_findings"]
    assert LEDGER._validate_finding_relation(terminal["finding_relation"]) == terminal["finding_relation"]
    row = AGG._terminal_row(terminal, repository="zlxlabs/caller", repository_id=123, pr_number=42)
    panel = AGG.render_status_panel([row])
    assert "改代码，或对本轮该条签发 rejected。" in panel

    scope, missing = AGG._convergence_scope_from_audit(audit, AGG.Identity(123, target, 999, 1, 42))
    assert scope is not None and not missing
    receipt = AGG._CONVERGENCE.DispositionReceipt(
        schema_version=3, disposition="rejected", repository_id="123", pr_number=42,
        epoch=AGG._CONVERGENCE.derive_epoch(scope), head_sha=target,
        audit_digest=AGG._CONVERGENCE.canonical_audit_digest(audit),
        finding_id=prior["id"],
        finding_key=AGG._GATE_ACTION.canonical_finding_key(prior),
        reason="owner accepts the verifier rejection", approver="owner", approver_id=1,
        approved_at="2026-11-26T10:00:00Z", triggering_actor="owner",
        triggering_actor_source="cli",
    )
    released, released_path, _summary = _run_gate(
        tmp_path, monkeypatch, audit_path, target, receipts=(receipt,), annotate_rc=rc,
    )
    terminal = json.loads(released_path.read_bytes())
    assert released == 0
    assert (terminal["gate_result"], terminal["classification"], terminal["reason_code"]) == (
        "pass", "code_pass", "disposition_resolved",
    )
    assert terminal["disposition_receipt_consumption"]["consumed_count"] == 1
    assert terminal["disposition_receipt_consumption"]["remaining_p1_ids"] == []
    row = AGG._terminal_row(
        terminal, repository="zlxlabs/caller", repository_id=123, pr_number=42,
    )
    panel = AGG.render_status_panel([row])
    assert "上一轮未处置的 sol 问题（已并入本轮主审）" not in panel


def test_carry_keeps_an_existing_failure_reason(tmp_path, monkeypatch):
    repo, source, target = _two_commit_repo(tmp_path)
    audit_path, rc = _annotate(tmp_path, monkeypatch, repo, source, target, expect_flip=True)
    exit_code, terminal_path, _summary = _run_gate(
        tmp_path, monkeypatch, audit_path, target, quality_result="failure", annotate_rc=rc,
    )
    terminal = json.loads(terminal_path.read_bytes())
    assert exit_code == 1
    assert terminal["finding_relation"]["carried_findings"]
    assert (terminal["gate_result"], terminal["classification"], terminal["reason_code"]) == (
        "fail", "ci_failure", "quality_failure",
    )


def test_changed_file_blob_releases_carry_without_terminal_field(tmp_path, monkeypatch):
    repo, source, target = _two_commit_repo(tmp_path, change_file=True)
    audit_path, rc = _annotate(tmp_path, monkeypatch, repo, source, target)
    audit = json.loads(audit_path.read_bytes())
    assert audit["result"]["findings"] == []
    assert "carried_findings" not in audit["finding_relation"]
    exit_code, terminal_path, _summary = _run_gate(tmp_path, monkeypatch, audit_path, target, annotate_rc=rc)
    terminal = json.loads(terminal_path.read_bytes())
    assert exit_code == 0
    assert terminal["gate_result"] == "pass"
    assert "carry_blockers" not in terminal
    assert "carried_findings" not in terminal["finding_relation"]


def test_same_current_audit_key_is_not_added_as_duplicate_carry_finding(tmp_path, monkeypatch):
    repo, source, target = _two_commit_repo(tmp_path)
    current = _finding(id="current-review-id")
    audit_path, _rc = _annotate(tmp_path, monkeypatch, repo, source, target, current_findings=[current])
    audit = json.loads(audit_path.read_bytes())
    assert [finding["id"] for finding in audit["result"]["findings"]] == [current["id"]]
    assert "carried_findings" not in audit["finding_relation"]
    assert AGG._GATE_ACTION.canonical_finding_key(_finding()) == AGG._GATE_ACTION.canonical_finding_key(current)


def test_candidates_defaults_to_canonical_path_predicate():
    canonical = _finding()
    noncanonical = _finding(id="sol-review-2", file=f"./{canonical['file']}")
    items = CARRY.candidates(
        open_findings=[canonical, noncanonical], current_findings=[],
        source_head_sha="a" * 40, current_head_sha="b" * 40,
        canonical_finding_key=AGG._GATE_ACTION.canonical_finding_key,
    )
    assert [(item["file"], item["_safe_path"]) for item in items] == [
        (canonical["file"], True),
        (noncanonical["file"], False),
    ]


def test_consumed_g2a_inherited_rejection_key_is_not_a_carry_blocker():
    finding = _finding()
    key = AGG._GATE_ACTION.canonical_finding_key(finding)
    audit = SimpleNamespace(statuses=(SimpleNamespace(
        receipt=SimpleNamespace(finding_key=key), active=True, valid=True,
        matched_by="inherited_rejected",
    ),))
    inherited = CARRY.inherited_rejection_keys(audit)
    assert inherited == {key}
    assert CARRY.candidates(
        open_findings=[finding], current_findings=[], source_head_sha="a" * 40,
        current_head_sha="b" * 40,
        canonical_finding_key=AGG._GATE_ACTION.canonical_finding_key,
        is_canonical_path=AGG._NEIGHBOR_EVIDENCE.is_canonical_path,
        inherited_keys=inherited,
    ) == []


@pytest.mark.parametrize(
    "changes",
    [
        {"origin": "reviewer"},
        {"id": "sol_verify_infra.fetch"},
        {"gate_action": "comment"},
    ],
    ids=["non-sol-origin", "infra-id", "comment-action"],
)
def test_non_sol_infra_and_comment_findings_never_carry(tmp_path, monkeypatch, changes):
    repo, source, target = _two_commit_repo(tmp_path)
    prior = _finding(**changes)
    audit_path, _rc = _annotate(tmp_path, monkeypatch, repo, source, target, prior=prior)
    audit = json.loads(audit_path.read_bytes())
    assert audit["result"]["findings"] == []
    assert "carried_findings" not in audit["finding_relation"]


def test_inherited_rejection_removed_from_open_context_is_not_carried(tmp_path, monkeypatch):
    repo, source, target = _two_commit_repo(tmp_path)
    audit_path, _rc = _annotate(tmp_path, monkeypatch, repo, source, target, open_findings=[])
    audit = json.loads(audit_path.read_bytes())
    assert audit["result"]["findings"] == []
    assert "carried_findings" not in audit["finding_relation"]


def test_blob_evidence_failure_carries_and_exposes_reason_in_primary_audit(tmp_path, monkeypatch, capsys):
    repo, source, target = _two_commit_repo(tmp_path)
    audit_path, rc = _annotate(tmp_path, monkeypatch, repo, source, target, missing_blobs=True, expect_flip=True)
    audit = json.loads(audit_path.read_bytes())
    assert audit["result"]["findings"] == [_finding()]
    assert audit["finding_relation"]["carried_findings"][0]["evidence_reason"] == "blob_evidence_unavailable"
    assert "GATE-CARRIED-FINDING id=sol-review-1 reason=blob_evidence_unavailable" in capsys.readouterr().out
    exit_code, terminal_path, _summary = _run_gate(tmp_path, monkeypatch, audit_path, target, annotate_rc=rc)
    terminal = json.loads(terminal_path.read_bytes())
    assert exit_code == 1
    assert terminal["gate_result"] == "fail"
    assert terminal["finding_relation"]["carried_findings"][0]["evidence_reason"] == "blob_evidence_unavailable"


@pytest.mark.parametrize(("source", "old_oid"), [
    ("a" * 40, "d" * 40),
    ("a" * 40, None),
    ("a" * 40, ""),
    ("a" * 40, b"d" * 40),
    (None, None),
    ("a" * 39, None),
], ids=["verified-source", "missing-oid", "empty-oid", "non-string-oid", "missing-sha", "invalid-sha"])
def test_verified_current_absence_requires_source_oid(source, old_oid):
    target, prior = "b" * 40, _finding()
    items = CARRY.candidates(
        open_findings=[prior], current_findings=[], source_head_sha=source, current_head_sha=target,
        canonical_finding_key=AGG._GATE_ACTION.canonical_finding_key,
        is_canonical_path=AGG._NEIGHBOR_EVIDENCE.is_canonical_path,
    )
    assert len(items) == 1
    path = prior["file"]
    blob_oids = {} if old_oid is None else {(source, path): old_oid}
    blockers = CARRY.blockers(items, blob_oids, verified_absent={(target, path)})
    assert [item["evidence_reason"] for item in blockers] == (
        [] if isinstance(old_oid, str) and old_oid else ["blob_evidence_unavailable"]
    )
    blockers = CARRY.blockers(items, blob_oids, verified_absent={("c" * 40, path)})
    assert [item["evidence_reason"] for item in blockers] == ["blob_evidence_unavailable"]
    assert CARRY.blob_fetch_requests(items) == (
        {(source, path), (target, path)} if source == "a" * 40 else set()
    )
    assert CARRY.blob_fetch_requests([items[0] | {"current_head_sha": "b" * 39}]) == set()


@pytest.mark.parametrize(("case", "reason", "diagnostic"), [
    ("deleted", None, None),
    ("deleted-no-source", "blob_evidence_unavailable", None),
    ("deleted-source-fetch-failed", "blob_evidence_unavailable", "git_fetch_failed"),
    ("unchanged", "blob_unchanged", None),
    ("fetch-failed", "blob_evidence_unavailable", "git_fetch_failed"),
    ("fetch-timeout", "blob_evidence_unavailable", "git_fetch_timeout"),
    ("tree-query-failed", "blob_evidence_unavailable", "blob_missing"),
    ("tree-query-timeout", "blob_evidence_unavailable", "blob_lookup_timeout"),
    ("ancestor-query-failed", "blob_evidence_unavailable", "blob_missing"),
    ("ancestor-query-timeout", "blob_evidence_unavailable", "blob_lookup_timeout"),
    ("invalid-path", "blob_evidence_unavailable", None),
    ("GH_TOKEN", "blob_evidence_unavailable", "environment_missing"),
    ("GITHUB_REPOSITORY", "blob_evidence_unavailable", "environment_missing"),
])
def test_carry_annotation_with_real_current_head(tmp_path, monkeypatch, capsys, case, reason, diagnostic):
    path = "patrol/checks/silo_pending_runs.py"
    repo, source, target = _two_commit_repo(tmp_path, delete_file=case != "unchanged", file=path)
    real_git = AGG._NEIGHBOR_EVIDENCE._run_git

    def git_with_fault(argv, **kwargs):
        if case == "fetch-timeout" and argv[3:4] == ["fetch"] and argv[-1] == target:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout_s"])
        if argv[3:5] == ["--literal-pathspecs", "ls-tree"]:
            assert argv[5:9] == ["--full-tree", "-z", target, "--"]
            if argv[9:] == [path]:
                if case == "tree-query-failed":
                    return subprocess.CompletedProcess(argv, 128, stdout=b"")
                if case == "tree-query-timeout":
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout_s"])
            else:
                assert argv[9:] == ["patrol", "patrol/checks"]
                if case == "ancestor-query-failed":
                    return subprocess.CompletedProcess(argv, 128, stdout=b"")
                if case == "ancestor-query-timeout":
                    raise subprocess.TimeoutExpired(argv, kwargs["timeout_s"])
        return real_git(argv, **kwargs)

    monkeypatch.setattr(AGG._NEIGHBOR_EVIDENCE, "_run_git", git_with_fault)
    if case == "deleted-no-source":
        source = None
    elif case == "deleted-source-fetch-failed":
        source = "f" * 40
    prior = _finding(file=f"./{path}" if case == "invalid-path" else path)
    audit_path, _ = _annotate(
        tmp_path, monkeypatch, repo, source, target, prior=prior, expect_flip=reason is not None,
        missing_blobs=case == "fetch-failed",
        missing_env=case if case in {"GH_TOKEN", "GITHUB_REPOSITORY"} else None,
    )
    audit = json.loads(audit_path.read_bytes())
    out, err = capsys.readouterr()
    if diagnostic:
        assert f"GATE-CARRY-BLOCKER-EVIDENCE-UNAVAILABLE reason={diagnostic}" in out
    if reason == "blob_evidence_unavailable":
        assert f"GATE-CARRIED-FINDING id={prior['id']} reason={reason}" in err
    if reason is None:
        assert audit["result"]["verdict"] == audit["verdict"] == "pass"
        assert audit["result"]["findings"] == []
        assert audit["finding_relation"]["open_findings"] == []
        assert "carried_findings" not in audit["finding_relation"]
        assert "GATE-CARRIED-FINDING" not in out
        assert "GATE-CARRY-VERDICT-FLIP" not in out
    else:
        assert audit["result"]["verdict"] == audit["verdict"] == "fail"
        assert audit["result"]["findings"] == [prior]
        assert audit["finding_relation"]["open_findings"] == [prior]
        assert audit["finding_relation"]["carried_findings"] == [{
            "id": prior["id"], "carried_from_head_sha": source, "evidence_reason": reason,
        }]
        assert f"GATE-CARRIED-FINDING id={prior['id']} reason={reason}" in out


@pytest.mark.parametrize(("mode", "kind"), [("160000", "commit"), ("100644", "blob"), ("120000", "blob")])
def test_non_tree_ancestor_is_not_verified_absent(tmp_path, monkeypatch, capsys, mode, kind):
    ancestor, path = "src/checks", "src/checks/module.py"
    repo, source, _ = _two_commit_repo(tmp_path, delete_file=True, file=path)
    old_oid = _git("rev-parse", f"{source}:{path}", cwd=repo)
    replacement = source if kind == "commit" else old_oid
    _git("update-index", "--add", "--cacheinfo", f"{mode},{replacement},{ancestor}", cwd=repo)
    _git("commit", "--amend", "-qm", "replace finding directory", cwd=repo)
    target = _git("rev-parse", "HEAD", cwd=repo)
    assert _git("ls-tree", target, "--", ancestor, cwd=repo) == f"{mode} {kind} {replacement}\t{ancestor}"
    assert _git("--literal-pathspecs", "ls-tree", "--full-tree", "-z", target, "--", path, cwd=repo) == ""

    prior = _finding(file=path)
    audit_path, _ = _annotate(tmp_path, monkeypatch, repo, source, target, prior=prior, expect_flip=True)
    audit = json.loads(audit_path.read_bytes())
    assert audit["result"]["findings"] == [prior]
    assert audit["finding_relation"]["carried_findings"] == [{
        "id": prior["id"], "carried_from_head_sha": source, "evidence_reason": "blob_evidence_unavailable",
    }]
    assert f"GATE-CARRIED-FINDING id={prior['id']} reason=blob_evidence_unavailable" in capsys.readouterr().err
    assert AGG._NEIGHBOR_EVIDENCE.collect_carry_file_evidence(
        repository="zlxlabs/caller", current_head_sha=target,
        head_paths=[(source, path), (target, path)], token="fixture",
    ) == ({(source, path): old_oid}, set())


@pytest.mark.parametrize("boundary", ["gitlink", "dot-path"])
def test_quoted_carry_blocker_survives_unverified_path(tmp_path, monkeypatch, boundary):
    path = "src/module.py"
    quote = "answer = 42"
    repo, source, target = _two_commit_repo(tmp_path, delete_file=True, file=path)
    if boundary == "gitlink":
        submodule = tmp_path / "submodule"
        submodule.mkdir()
        _git("init", "-q", "-b", "main", cwd=submodule)
        _git("commit", "--allow-empty", "-qm", "independent checkout", cwd=submodule)
        _git("-c", "protocol.file.allow=always", "submodule", "add", str(submodule), "src", cwd=repo)
        _git("commit", "--amend", "-qm", "replace src with submodule", cwd=repo)
        target = _git("rev-parse", "HEAD", cwd=repo)
        submodule_sha = _git("rev-parse", "HEAD", cwd=submodule)
        assert _git("ls-tree", target, "--", "src", cwd=repo) == f"160000 commit {submodule_sha}\tsrc"

    assert _git("show", f"{source}:{path}", cwd=repo) == quote
    assert _git("ls-tree", target, "--", path, cwd=repo) == ""
    assert f"-{quote}" in _git("diff", "--unified=0", source, target, "--", path, cwd=repo).splitlines()
    prior = _finding(file=f"./{path}" if boundary == "dot-path" else path, quote=quote)
    audit_path, rc = _annotate(tmp_path, monkeypatch, repo, source, target, prior=prior, expect_flip=True)
    assert AGG._NEIGHBOR_EVIDENCE.collect_anchor_updates(
        findings=[prior], repository="zlxlabs/caller", previous_head_sha=source,
        current_head_sha=target, token="fixture",
    ) == {}

    audit = json.loads(audit_path.read_bytes())
    assert audit["verdict"] == audit["result"]["verdict"] == "fail"
    assert audit["finding_relation"]["open_findings"] == [prior]
    assert audit["result"]["findings"] == [prior]
    assert audit["finding_relation"]["carried_findings"] == [{
        "id": prior["id"], "carried_from_head_sha": source, "evidence_reason": "blob_evidence_unavailable",
    }]
    exit_code, terminal_path, _ = _run_gate(tmp_path, monkeypatch, audit_path, target, annotate_rc=rc)
    terminal = json.loads(terminal_path.read_bytes())
    assert exit_code == 1
    assert terminal["gate_result"] == "fail"
    assert terminal["finding_relation"]["open_findings"] == [prior]


@pytest.mark.parametrize("path", ["./src/module.py", "src/../src/module.py", "/src/module.py", "src//module.py"])
def test_noncanonical_path_cannot_release_on_changed_blob(tmp_path, monkeypatch, capsys, path):
    repo, source, target = _two_commit_repo(tmp_path, change_file=True)
    requests = [(source, path), (target, path)]
    changed_oids = {(sha, path): _git("rev-parse", f"{sha}:src/module.py", cwd=repo) for sha, _ in requests}
    assert changed_oids[(source, path)] != changed_oids[(target, path)]
    prior = _finding(file=path)
    audit_path, _ = _annotate(tmp_path, monkeypatch, repo, source, target, prior=prior, expect_flip=True)
    audit = json.loads(audit_path.read_bytes())
    assert audit["result"]["findings"] == [prior]
    assert audit["finding_relation"]["carried_findings"][0]["evidence_reason"] == "blob_evidence_unavailable"
    assert f"GATE-CARRIED-FINDING id={prior['id']} reason=blob_evidence_unavailable" in capsys.readouterr().err

    items = CARRY.candidates(
        open_findings=[prior], current_findings=[], source_head_sha=source, current_head_sha=target,
        canonical_finding_key=AGG._GATE_ACTION.canonical_finding_key,
        is_canonical_path=AGG._NEIGHBOR_EVIDENCE.is_canonical_path,
    )
    assert CARRY.blob_fetch_requests(items) == set()
    for absent in (set(), {(target, path)}):
        assert [b["evidence_reason"] for b in CARRY.blockers(items, changed_oids, absent)] == [
            "blob_evidence_unavailable",
        ]
    collect_args = dict(
        repository="zlxlabs/caller", current_head_sha=target, head_paths=requests, token="fixture",
    )
    assert AGG._NEIGHBOR_EVIDENCE.collect_carry_file_evidence(**collect_args) == ({}, set())
    if path.startswith("./"):
        assert AGG._NEIGHBOR_EVIDENCE.collect_file_blob_oids(**collect_args) == changed_oids


@pytest.fixture
def ledger_round(tmp_path, monkeypatch):
    latest = tmp_path / "ledger-latest.jsonl"

    def silo_get(argv, _timeout):
        assert argv[:4] == [
            "get", "--key", "d30/123/codex-review-ledger-latest-v1-123-pr42/ledger.jsonl", "--dest",
        ]
        if not latest.exists():
            return subprocess.CompletedProcess(argv, 2, stdout="", stderr="absent")
        Path(argv[4]).write_bytes(latest.read_bytes())
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setattr(AGG, "_silo_cli", silo_get)
    monkeypatch.setattr(AGG, "_fetch_silo_disposition_receipts", lambda **_: AGG.DispositionScan())
    monkeypatch.setattr(AGG, "_load_pr_convergence_history", lambda **_: (
        "available", (), AGG.HistoryLoad(),
    ))

    def run(repo, head, run_id, attempt=1, *, current=(), expect_flip=False, receipt_audit=None):
        work = tmp_path / f"run-{run_id}-attempt-{attempt}"
        work.mkdir()
        previous = work / "previous-findings.json"
        has_previous = latest.exists()
        assert AGG.main([
            "--render-previous-context", "--repository-id", "123", "--pr-number", "42",
            "--run-id", str(run_id), "--run-attempt", str(attempt), "--previous-json", str(previous),
        ]) == 0
        context = json.loads(previous.read_bytes())
        assert context["available"] is has_previous
        audit_path, rc = _annotate(
            work, monkeypatch, repo, context.get("head_sha"), head,
            previous_path=previous, run_id=run_id, attempt=attempt, current_findings=list(current),
            expect_flip=expect_flip, blocking_matrix=True,
        )
        audit = json.loads(audit_path.read_bytes())
        receipts = ()
        if receipt_audit is not None:
            receipt_path = tmp_path / receipt_audit / audit_path.name
            receipts = (_rejected_receipt(json.loads(receipt_path.read_bytes())),)
        rc, terminal_path, _ = _run_gate(
            work, monkeypatch, audit_path, head, annotate_rc=rc, run_id=run_id, attempt=attempt,
            receipts=receipts, review_primary_failed=bool(current),
        )
        terminal = json.loads(terminal_path.read_bytes())
        entry = LEDGER.build_entry(
            repository="zlxlabs/caller", pr_number=42, run_id=run_id, run_attempt=attempt, head_sha=head,
            preflight={
                "diff_lines": 1, "classification": "single", "review_plan": "single",
                "thresholds": {"single_turn_lines": 4000},
            },
            audit=audit, terminal_envelope=terminal,
        )
        LEDGER.write_ledger(latest, entry)
        raw = latest.read_bytes()
        recorded = json.loads(raw)
        assert raw == (json.dumps(recorded, ensure_ascii=False, sort_keys=True) + "\n").encode()
        assert (recorded["head_sha"], recorded["run_id"], recorded["run_attempt"]) == (head, run_id, attempt)
        assert recorded["finding_relation"] == terminal["finding_relation"]
        return rc, terminal, recorded["finding_relation"]["open_findings"], context

    return run


def _rejected_receipt(audit):
    """Return the retired producer's ``rejected`` receipt for ``audit``.

    New ``rejected`` receipts are no longer issued (gate-hub#3034), so the
    consumer is fed the frozen real producer artifact
    (rejected_receipt_producer_fixture.json, issue_receipt.py @ a7df098) with
    only the fields that producer bound to the issuing round recomputed the
    same way: epoch over the audit's Scope, head_sha, audit_digest and the
    canonical key of the rejected finding. The field set, the disposition and
    the auth block stay the artifact's own.
    """
    fixture_raw = REJECTED_RECEIPT_FIXTURE.read_bytes()
    fixture = json.loads(fixture_raw)
    assert fixture_raw == json.dumps(fixture, sort_keys=True, separators=(",", ":")).encode()
    assert fixture["disposition"] == "rejected"
    head, run_id, attempt = audit["head_sha"], audit["run_id"], audit["run_attempt"]
    scope, missing = AGG._convergence_scope_from_audit(audit, AGG.Identity(123, head, run_id, attempt, 42))
    assert scope is not None and not missing
    finding, = [item for item in audit["result"]["findings"] if item["id"] == "sol-review-1"]
    raw = json.dumps({
        **fixture,
        "epoch": AGG._CONVERGENCE.derive_epoch(scope),
        "head_sha": head,
        "audit_digest": AGG._CONVERGENCE.canonical_audit_digest(audit),
        "finding_id": finding["id"],
        "finding_key": AGG._CONVERGENCE.canonical_finding_key(finding),
    }, sort_keys=True, separators=(",", ":")).encode()
    receipt = AGG._CONVERGENCE.parse_disposition_receipt(json.loads(raw))
    assert (receipt.disposition, receipt.head_sha, receipt.finding_id) == ("rejected", head, "sol-review-1")
    return receipt


def test_unhandled_sol_finding_survives_same_head_ledger_rerun(tmp_path, ledger_round):
    repo, h1, h2 = _two_commit_repo(tmp_path)
    finding = _finding()
    rc, terminal, opened, _ = ledger_round(repo, h1, 998)
    assert (rc, terminal["gate_result"], opened) == (0, "pass", [])
    rc, terminal, opened, _ = ledger_round(repo, h2, 999, current=[finding])
    assert (rc, terminal["gate_result"], opened) == (1, "fail", [finding])
    rc, terminal, opened, previous = ledger_round(repo, h2, 999, 2, expect_flip=True)
    assert previous["open_findings"] == [finding]
    assert (rc, terminal["gate_result"], opened) == (1, "fail", [finding])
    assert terminal["finding_relation"]["carried_findings"] == [{
        "id": finding["id"], "carried_from_head_sha": h2, "evidence_reason": "blob_unchanged",
    }]


@pytest.mark.parametrize("delete_file", [False, True], ids=["changed-blob", "verified-delete"])
def test_git_release_does_not_revive_after_ledger_rerun(tmp_path, ledger_round, delete_file):
    repo, h1, h2 = _two_commit_repo(tmp_path, change_file=not delete_file, delete_file=delete_file)
    finding = _finding()
    rc, terminal, opened, _ = ledger_round(repo, h1, 998, current=[finding])
    assert (rc, terminal["gate_result"], opened) == (1, "fail", [finding])
    rc, terminal, released_open, previous = ledger_round(repo, h2, 999)
    assert previous["open_findings"] == [finding]
    assert (rc, terminal["gate_result"]) == (0, "pass")
    rc, terminal, opened, previous = ledger_round(repo, h2, 999, 2)
    assert (released_open, previous["open_findings"], opened) == ([], [], [])
    assert (rc, terminal["gate_result"]) == (0, "pass")


@pytest.mark.parametrize("inherited", [False, True], ids=["same-head", "same-blob-inherited"])
def test_consumed_rejected_receipt_does_not_revive_after_ledger_rerun(tmp_path, ledger_round, inherited):
    repo, h1, h2 = _two_commit_repo(tmp_path)
    finding = _finding()
    rc, terminal, opened, _ = ledger_round(repo, h1, 998, current=[finding])
    assert (rc, terminal["gate_result"], opened) == (1, "fail", [finding])
    head, run_id, attempt = (h2, 999, 1) if inherited else (h1, 998, 2)
    receipt_audit = "run-998-attempt-1" if inherited else "run-998-attempt-2"
    rc, terminal, rejected_open, previous = ledger_round(
        repo, head, run_id, attempt, current=[finding], receipt_audit=receipt_audit,
    )
    assert previous["open_findings"] == [finding]
    assert (rc, terminal["gate_result"], terminal["reason_code"]) == (0, "pass", "disposition_resolved")
    consumption = terminal["disposition_receipt_consumption"]
    assert consumption["consumed_count"] == 1
    if inherited:
        assert consumption["resolved"][0]["matched_by"] == "inherited_rejected"
    rc, terminal, opened, previous = ledger_round(repo, head, run_id, attempt + 1)
    assert (rejected_open, previous["open_findings"], opened) == ([], [], [])
    assert (rc, terminal["gate_result"]) == (0, "pass")


def test_consumed_inherited_rejection_prunes_both_repeat_ids(tmp_path, ledger_round):
    repo, h1, h2 = _two_commit_repo(tmp_path)
    prior = _finding()
    current = _finding(id="sol-review-renumbered")
    rc, terminal, opened, _ = ledger_round(repo, h1, 998, current=[prior])
    assert (rc, terminal["gate_result"], opened) == (1, "fail", [prior])

    rc, terminal, opened, previous = ledger_round(
        repo, h2, 999, current=[current], receipt_audit="run-998-attempt-1",
    )
    assert previous["open_findings"] == [prior]
    assert (rc, terminal["gate_result"], terminal["reason_code"]) == (0, "pass", "disposition_resolved")
    item, = terminal["finding_relation"]["items"]
    assert (item["id"], item["relation_to_previous"], item["previous_finding_id"]) == (
        current["id"], "repeat", prior["id"],
    )
    consumption = terminal["disposition_receipt_consumption"]
    assert consumption["consumed_count"] == 1
    resolved, = consumption["resolved"]
    assert (resolved["finding_id"], resolved["matched_by"], resolved["receipt_finding_id"]) == (
        current["id"], "inherited_rejected", prior["id"],
    )
    assert opened == []

    rc, terminal, opened, previous = ledger_round(repo, h2, 999, 2)
    assert (previous["open_findings"], opened) == ([], [])
    assert (rc, terminal["gate_result"]) == (0, "pass")
    assert terminal["disposition_receipt_consumption"]["consumed_count"] == 0


@pytest.mark.parametrize("case", ["different-key", "non-sol", "block", "conflict", "still-reported"])
def test_consumed_rejected_receipt_keeps_uncovered_prior_id(case):
    head = "a" * 40
    audit = _audit(target=head, current_findings=[_finding()])
    audit["blocking_matrix"] = {"version": 1, "tier": "personal"}
    receipt = _rejected_receipt(audit)

    prior = _finding(**{
        "different-key": {"line": 2}, "non-sol": {"origin": "primary"}, "block": {"gate_action": "block"},
    }.get(case, {}))
    current = _finding(
        id="sol-review-renumbered", previous_finding_id=prior["id"],
        relation_to_previous="conflict" if case == "conflict" else "repeat",
    )
    findings = [current]
    if case == "still-reported":
        findings.append({**prior, "relation_to_previous": "repeat", "previous_finding_id": prior["id"]})
    relation = AGG.build_finding_relation(findings, {"available": True, "findings": [prior]})
    consumption = AGG._CONVERGENCE.DispositionAudit(
        primary_p1_ids=tuple(finding["id"] for finding in findings),
        recorded_receipts=(receipt,), rejected_receipts=(), recorded_finding_ids=(current["id"],),
    )
    pruned = AGG._close_consumed_false_positive_carry(relation, findings, consumption)
    assert [item["id"] for item in pruned["open_findings"]] == [prior["id"]]


def test_no_carry_blocker_keeps_terminal_golden_shape():
    outcome = AGG.Outcome(
        ok=True, classification="code_pass", reason_code="primary_pass", gate_result="pass",
        audit_available=True, audit_source_attempt=1, audit_artifact_name="primary-audit-v2-1",
    )
    envelope = AGG.build_terminal_envelope(
        repository="zlxlabs/gate", identity=AGG.Identity(123, "a" * 40, 999, 1, 42),
        quality_result="success", primary_result="success", review_expected=True,
        is_draft=False, runner="self", outcome=outcome,
    )
    assert "carry_blockers" not in envelope
    serialized = json.dumps(envelope, ensure_ascii=False, indent=2) + "\n"
    assert '"disposition_receipt_consumption"' in serialized
    assert not serialized.endswith('"carry_blockers": []}\n')
