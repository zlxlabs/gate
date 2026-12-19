import hashlib
import importlib.util
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
PRODUCER = ROOT / ".github/actions/gate-disposition/issue_receipt.py"
ARGV_VECTORS = ROOT / ".github/actions/gate-aggregator/counterevidence_argv_v1_vectors.json"
REPOSITORY = "zlxlabs/gate"
SCOPE = {
    "repository_id": 123,
    "pr_number": 42,
    "base_sha": "b" * 40,
    "head_sha": "h" * 40,
    "diff_digest": "d" * 64,
    "policy_version": "policy-v1",
    "policy_digest": "p" * 64,
    "tier": "personal",
    "caller_sha": "c" * 40,
    "reusable_workflow_sha": "w" * 40,
}
COUNTEREVIDENCE = {
    "command": "pytest -q tests/test_regression.py",
    "output": "1 passed",
    "result": "refuted",
    "pointer": "tests/test_regression.py::test_behavior",
}


def _git_env():
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": "gate-test",
        "GIT_AUTHOR_EMAIL": "gate-test@example.com",
        "GIT_COMMITTER_NAME": "gate-test",
        "GIT_COMMITTER_EMAIL": "gate-test@example.com",
    })
    return env


def _seed_caller_repo(root, *, relpath="src/lock.py", literal="locked-behavior", source_text=None):
    repo = Path(root) / "caller"
    (repo / relpath).parent.mkdir(parents=True, exist_ok=True)
    (repo / relpath).write_text(source_text or f"{literal}\n", encoding="utf-8")
    env = _git_env()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "config", "user.email", "gate-test@example.com"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "config", "user.name", "gate-test"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "add", relpath], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "commit", "-m", "seed"], cwd=repo, check=True, capture_output=True, env=env)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True, env=env).strip()
    return repo, sha, relpath, literal


def _allowlisted_ce(sha, *, relpath="src/lock.py", literal="locked-behavior", output="1 passed"):
    return {
        "command": f"git grep -n -F -e {literal} {sha} -- {relpath}",
        "output": output,
        "result": "refuted",
        "pointer": relpath,
    }


def _audit(tier="personal", *, trigger_kind="inferred", head_sha=None, base_sha=None,
           severity="major", gate_action=None, matrix=False, origin=None, category="correctness"):
    audit = {
        **SCOPE,
        "repository": REPOSITORY,
        "pr": 42,
        "run_id": 7,
        "run_attempt": 1,
        "verdict": "fail",
        "result": {
            "findings": [
                {
                    "id": "finding-one",
                    "severity": severity,
                    "trigger_kind": trigger_kind,
                    "file": "src/guard.py",
                    "line": 12,
                    "category": category,
                    **({"origin": origin} if origin is not None else {}),
                }
            ]
        },
        "tier": tier,
    }
    if gate_action is not None:
        audit["result"]["findings"][0]["gate_action"] = gate_action
    if matrix:
        version = matrix.get("version", 1) if isinstance(matrix, dict) else 1
        audit["blocking_matrix"] = {"version": version, "tier": tier}
    if head_sha is not None:
        audit["head_sha"] = head_sha
    if base_sha is not None:
        audit["base_sha"] = base_sha
    return audit


def _issue(tmp_path, *, disposition=None, counterevidence=None, tracking_issue=None,
           tier="personal", trigger_kind="inferred", head_sha=None, base_sha=None, repo_dir=None,
           severity="major", gate_action=None, matrix=False, origin=None, category="correctness",
           reason="canonical evidence reviewed"):
    tmp_path.mkdir(parents=True, exist_ok=True)
    head_sha = head_sha or SCOPE["head_sha"]
    audit_path = tmp_path / "audit.json"
    audit_path.write_text(json.dumps(_audit(
        tier, trigger_kind=trigger_kind, head_sha=head_sha, base_sha=base_sha,
        severity=severity, gate_action=gate_action, matrix=matrix,
        origin=origin, category=category,
    )))
    output_dir = tmp_path / "output"
    scope = {**SCOPE, "tier": tier, "head_sha": head_sha}
    if base_sha is not None:
        scope["base_sha"] = base_sha
    command = [
        sys.executable, str(PRODUCER), "issue",
        "--output-dir", str(output_dir), "--audit-path", str(audit_path),
        "--repository", REPOSITORY,
        "--repository-id", "123", "--pr-number", "42",
        "--head-sha", head_sha, "--finding-id", "finding-one",
        "--reason", reason, "--scope-json", json.dumps(scope),
        "--approver", "owner", "--approver-id", "10",
        "--approved-at", "2026-09-25T09:00:00Z", "--triggering-actor", "owner",
    ]
    if disposition is not None:
        command.extend(("--disposition", disposition))
    if counterevidence is not None:
        command.extend(("--counterevidence-json", json.dumps(counterevidence)))
    if tracking_issue is not None:
        command.extend(("--tracking-issue", tracking_issue))
    if repo_dir is not None:
        command.extend(("--repo-dir", str(repo_dir)))
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    return result, output_dir


def test_false_positive_producer_writes_v3_counterevidence_payload(tmp_path):
    repo, sha, relpath, literal = _seed_caller_repo(tmp_path)
    counterevidence = _allowlisted_ce(sha, relpath=relpath, literal=literal)
    result, output_dir = _issue(
        tmp_path / "issue", disposition="false-positive",
        counterevidence=counterevidence, head_sha=sha, repo_dir=repo,
    )

    assert result.returncode == 0, result.stderr
    artifact = json.loads(result.stdout)["artifact"]
    payload_bytes = (output_dir / artifact).read_bytes()
    payload = json.loads(payload_bytes)
    assert payload_bytes == json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    assert payload["kind"] == "gate-disposition-receipt-v3"
    assert payload["schema_version"] == 3
    assert payload["disposition"] == "false-positive"
    submitted = {key: value for key, value in payload["counterevidence"].items() if key != "gate_rerun"}
    assert submitted == counterevidence
    rerun = payload["counterevidence"]["gate_rerun"]
    assert rerun["exit_code"] == 0
    assert rerun["match_count"] >= 1
    assert rerun["argv"] == ["git", "grep", "-n", "-F", "-e", literal, sha, "--", relpath]
    assert "tracking_issue" not in payload


def test_shared_argv_v1_vectors_drive_real_receipt_signer(tmp_path):
    vectors = json.loads(ARGV_VECTORS.read_text(encoding="utf-8"))
    convergence = _convergence_module()
    assert vectors["contract_version"] == convergence.COUNTEREVIDENCE_ARGV_CONTRACT_VERSION
    allowed = next(case for case in vectors["cases"] if case["id"] == "allowed_simple_path")
    repo, sha, relpath, literal = _seed_caller_repo(tmp_path / "allowed")
    argv = list(allowed["argv"])
    argv[5], argv[6], argv[8] = literal, sha, relpath
    counterevidence = _allowlisted_ce(sha, relpath=relpath, literal=literal)
    counterevidence["command"] = shlex.join(argv)
    result, output_dir = _issue(
        tmp_path / "signed", disposition="false-positive", counterevidence=counterevidence,
        head_sha=sha, repo_dir=repo,
    )
    assert result.returncode == 0, result.stderr
    artifact = json.loads(result.stdout)["artifact"]
    signed = json.loads((output_dir / artifact).read_bytes())
    assert signed["counterevidence"]["gate_rerun"]["argv"] == argv



@pytest.mark.parametrize(
    "counterevidence",
    [
        None,
        {key: value for key, value in COUNTEREVIDENCE.items() if key != "command"},
        {**COUNTEREVIDENCE, "output": ""},
        {**COUNTEREVIDENCE, "pointer": "  "},
    ],
)
def test_false_positive_producer_rejects_missing_evidence_before_writing(tmp_path, counterevidence):
    result, output_dir = _issue(tmp_path, disposition="false-positive", counterevidence=counterevidence)

    assert result.returncode != 0
    assert "counterevidence_required" in result.stderr
    assert not output_dir.exists()


def test_false_positive_producer_requires_refuted_result(tmp_path):
    result, output_dir = _issue(
        tmp_path, disposition="false-positive",
        counterevidence={**COUNTEREVIDENCE, "result": "confirmed"},
    )

    assert result.returncode != 0
    assert "counterevidence_result_not_refuted" in result.stderr
    assert not output_dir.exists()


@pytest.mark.parametrize("tracking_issue", ["#12", "https://github.com/zlxlabs/gate/issues/12"])
def test_deferred_producer_reports_tier_rejection_for_valid_same_repository_reference(
    tmp_path, tracking_issue,
):
    result, output_dir = _issue(tmp_path, disposition="deferred", tracking_issue=tracking_issue)

    assert result.returncode != 0
    assert "deferred_not_allowed_for_tier" in result.stderr
    assert "tracking_issue_" not in result.stderr
    assert not output_dir.exists()


@pytest.mark.parametrize(
    "tracking_issue",
    [
        "",
        "12",
        "#0",
        "https://github.com/other/repo/issues/12",
        "https://github.com/zlxlabs/gate/pull/12",
    ],
)
def test_deferred_producer_rejects_invalid_or_cross_repository_reference(tmp_path, tracking_issue):
    result, output_dir = _issue(tmp_path, disposition="deferred", tracking_issue=tracking_issue)

    assert result.returncode != 0
    assert "tracking_issue_" in result.stderr
    assert not output_dir.exists()


@pytest.mark.parametrize("tier", ["personal", "internal", "saas"])
def test_deferred_producer_rejected_at_every_tier(tmp_path, tier):
    result, output_dir = _issue(tmp_path / tier, disposition="deferred", tracking_issue="#12", tier=tier)

    assert result.returncode != 0
    assert "deferred_not_allowed_for_tier" in result.stderr
    assert not output_dir.exists()


def test_false_positive_producer_rejects_measured_p1(tmp_path):
    result, output_dir = _issue(
        tmp_path, disposition="false-positive", counterevidence=COUNTEREVIDENCE,
        trigger_kind="measured",
    )

    assert result.returncode != 0
    assert "finding_id must identify an inferred P1 finding" in result.stderr
    assert not output_dir.exists()


def test_legacy_five_input_producer_call_fails_closed_without_evidence(tmp_path):
    result, output_dir = _issue(tmp_path)

    assert result.returncode != 0
    assert "counterevidence_required" in result.stderr
    assert not output_dir.exists()


# gate#240: same file, line null, same category/severity — the four-field
# stable key cannot tell these P1s apart, so the exact finding_id must.
SAME_KEY_IDS = (
    "correctness-incomplete-producer-discovery",
    "correctness-dynamic-producer-declaration-gap",
)
SAME_KEY_FINDING = {
    "severity": "major",
    "trigger_kind": "inferred",
    "file": "src/producers.py",
    "line": None,
    "category": "correctness",
}


def _same_key_audit(head_sha=None):
    audit = _audit(head_sha=head_sha)
    audit["result"] = {
        "findings": [{"id": finding_id, **SAME_KEY_FINDING} for finding_id in SAME_KEY_IDS]
    }
    return audit


def _issue_same_key(tmp_path, *, finding_id, disposition="false-positive",
                    counterevidence=COUNTEREVIDENCE, head_sha=None, repo_dir=None):
    tmp_path.mkdir(parents=True, exist_ok=True)
    head_sha = head_sha or SCOPE["head_sha"]
    audit_path = tmp_path / "audit.json"
    audit_path.write_text(json.dumps(_same_key_audit(head_sha=head_sha)))
    output_dir = tmp_path / "output"
    scope = {**SCOPE, "head_sha": head_sha}
    command = [
        sys.executable, str(PRODUCER), "issue",
        "--output-dir", str(output_dir), "--audit-path", str(audit_path),
        "--repository", REPOSITORY,
        "--repository-id", "123", "--pr-number", "42",
        "--head-sha", head_sha, "--finding-id", finding_id,
        "--reason", "canonical evidence reviewed", "--scope-json", json.dumps(scope),
        "--approver", "owner", "--approver-id", "10",
        "--approved-at", "2026-09-25T09:00:00Z", "--triggering-actor", "owner",
        "--disposition", disposition,
    ]
    if counterevidence is not None:
        command.extend(("--counterevidence-json", json.dumps(counterevidence)))
    if repo_dir is not None:
        command.extend(("--repo-dir", str(repo_dir)))
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    return result, output_dir


def test_same_key_null_line_p1s_issue_distinct_false_positive_receipts_per_finding_id(tmp_path):
    repo, sha, relpath, literal = _seed_caller_repo(tmp_path)
    counterevidence = _allowlisted_ce(sha, relpath=relpath, literal=literal)
    first, first_dir = _issue_same_key(
        tmp_path / "first", finding_id=SAME_KEY_IDS[0],
        counterevidence=counterevidence, head_sha=sha, repo_dir=repo,
    )
    second, second_dir = _issue_same_key(
        tmp_path / "second", finding_id=SAME_KEY_IDS[1],
        counterevidence=counterevidence, head_sha=sha, repo_dir=repo,
    )

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    first_artifact = json.loads(first.stdout)["artifact"]
    second_artifact = json.loads(second.stdout)["artifact"]
    assert first_artifact != second_artifact
    first_payload = json.loads((first_dir / first_artifact).read_bytes())
    second_payload = json.loads((second_dir / second_artifact).read_bytes())
    assert first_payload["finding_id"] == SAME_KEY_IDS[0]
    assert second_payload["finding_id"] == SAME_KEY_IDS[1]
    assert first_payload["finding_key"] == second_payload["finding_key"]


def test_same_key_audit_still_rejects_unknown_finding_id(tmp_path):
    result, output_dir = _issue_same_key(tmp_path, finding_id="no-such-finding")

    assert result.returncode != 0
    assert "finding_id must identify exactly one canonical audit finding" in result.stderr
    assert not output_dir.exists()


def _convergence_module():
    path = ROOT / ".github" / "actions" / "gate-aggregator" / "convergence.py"
    spec = importlib.util.spec_from_file_location("gate_convergence_issue_receipt_tests", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_producer_receipt_bytes_consume_against_same_key_primary(tmp_path):
    convergence = _convergence_module()
    repo, sha, relpath, literal = _seed_caller_repo(tmp_path)
    counterevidence = _allowlisted_ce(sha, relpath=relpath, literal=literal)
    receipts = []
    for finding_id in SAME_KEY_IDS:
        result, output_dir = _issue_same_key(
            tmp_path / finding_id, finding_id=finding_id,
            counterevidence=counterevidence, head_sha=sha, repo_dir=repo,
        )
        assert result.returncode == 0, result.stderr
        artifact = json.loads(result.stdout)["artifact"]
        receipts.append(
            convergence.parse_disposition_receipt(json.loads((output_dir / artifact).read_bytes()))
        )

    scope_fields = {**SCOPE, "head_sha": sha}
    scope = convergence.Scope(**scope_fields)
    primary = convergence.CanonicalPrimary(
        schema_version=1,
        repository_id=SCOPE["repository_id"],
        pr_number=SCOPE["pr_number"],
        head_sha=sha,
        run_id=7,
        run_attempt=1,
        verdict="fail",
        p1_ids=SAME_KEY_IDS,
        p1_findings=tuple(
            (finding_id, SAME_KEY_FINDING["severity"], SAME_KEY_FINDING["trigger_kind"],
             SAME_KEY_FINDING["file"], SAME_KEY_FINDING["line"], SAME_KEY_FINDING["category"])
            for finding_id in SAME_KEY_IDS
        ),
    )
    audit_digest = convergence.canonical_audit_digest(_same_key_audit(head_sha=sha))

    statuses = tuple(
        convergence.validate_disposition_receipt(
            receipt, scope=scope, primary=primary, audit_digest=audit_digest,
        )
        for receipt in receipts
    )
    assert [(status.valid, status.active) for status in statuses] == [(True, True), (True, True)]
    assert [status.reason_code for status in statuses] == [
        "active_false_positive", "active_false_positive",
    ]

    full = convergence.record_dispositions(
        primary.p1_ids, tuple(receipts), scope=scope, primary=primary, audit_digest=audit_digest,
    )
    assert full.recorded_finding_ids == SAME_KEY_IDS
    assert full.remaining_p1_ids == ()

    partial = convergence.record_dispositions(
        primary.p1_ids, (receipts[0],), scope=scope, primary=primary, audit_digest=audit_digest,
    )
    assert partial.recorded_finding_ids == (SAME_KEY_IDS[0],)
    assert partial.remaining_p1_ids == (SAME_KEY_IDS[1],)


def _producer_module():
    spec = importlib.util.spec_from_file_location("issue_receipt_under_test", PRODUCER)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "command",
    [
        pytest.param(
            f"git grep -n -F -e locked-behavior {'b' * 40} -- src/lock.py",
            id="sha_not_equal_head_sha",
        ),
        pytest.param(
            f"git grep -n -F -e locked-behavior abc1234 -- src/lock.py",
            id="short_sha",
        ),
        pytest.param(
            f"git grep -n -F -e locked-behavior {SCOPE['head_sha']} -- src/lock.py extra",
            id="extra_argument",
        ),
        pytest.param(
            f"git grep -n -F -e locked-behavior {SCOPE['head_sha']}",
            id="missing_pathspec",
        ),
        pytest.param(
            f"git grep -n -P -e locked-behavior {SCOPE['head_sha']} -- src/lock.py",
            id="other_flag_perl",
        ),
        pytest.param(
            f"git grep -n -E -e locked-behavior {SCOPE['head_sha']} -- src/lock.py",
            id="other_flag_extended",
        ),
        pytest.param(
            f"git grep -n -F -e -n {SCOPE['head_sha']} -- src/lock.py",
            id="literal_starting_with_dash",
        ),
        pytest.param(
            f"git grep -n -F -e locked-behavior {SCOPE['head_sha']} -- src/../lock.py",
            id="pathspec_contains_dotdot",
        ),
        pytest.param(
            f"git grep -n -F -e locked-behavior {SCOPE['head_sha']} -- /abs/lock.py",
            id="pathspec_absolute",
        ),
        pytest.param(
            f"git grep -n -F -e locked-behavior {SCOPE['head_sha']} -- :(literal)src/lock.py",
            id="pathspec_magic_colon",
        ),
    ],
)
def test_false_positive_producer_rejects_command_not_allowlisted(tmp_path, command):
    counterevidence = {**COUNTEREVIDENCE, "command": command}
    result, output_dir = _issue(
        tmp_path, disposition="false-positive", counterevidence=counterevidence,
    )
    assert result.returncode != 0
    assert "counterevidence_command_not_allowlisted" in result.stderr
    assert not output_dir.exists()


@pytest.mark.parametrize(
    ("expectation", "literal", "reason"),
    [
        ("present", "absent-literal", "counterevidence_rerun_no_match"),
        ("absent", "absent-literal", "counterevidence_rerun_no_match"),
        ("absent", "present-text", "counterevidence_rerun_match_found"),
    ],
)
def test_false_positive_producer_rejects_unproven_match_expectations(tmp_path, expectation, literal, reason):
    repo, sha, relpath, _literal = _seed_caller_repo(tmp_path, literal="present-text")
    counterevidence = _allowlisted_ce(sha, relpath=relpath, literal=literal)
    if expectation == "absent":
        counterevidence["match_expectation"] = expectation
    result, output_dir = _issue(
        tmp_path / "issue", disposition="false-positive",
        counterevidence=counterevidence, head_sha=sha,
        base_sha=sha if expectation == "absent" else None, repo_dir=repo,
    )
    assert result.returncode != 0
    assert reason in result.stderr
    assert not output_dir.exists()


def test_false_positive_producer_rejects_forged_output_when_rerun_no_match(tmp_path):
    repo, sha, relpath, _literal = _seed_caller_repo(tmp_path, literal="present-text")
    counterevidence = _allowlisted_ce(
        sha, relpath=relpath, literal="forged-absent-literal",
        output=f"{relpath}:1:forged-absent-literal",
    )
    result, output_dir = _issue(
        tmp_path / "issue", disposition="false-positive",
        counterevidence=counterevidence, head_sha=sha, repo_dir=repo,
    )
    assert result.returncode != 0
    assert "counterevidence_rerun_no_match" in result.stderr
    assert not output_dir.exists()


@pytest.mark.parametrize("missing_side", ["head", "base"])
def test_false_positive_producer_rejects_object_missing(tmp_path, missing_side):
    if missing_side == "head":
        repo = tmp_path / "not-a-repo"
        repo.mkdir()
        sha = "a" * 40
        base_sha = None
        counterevidence = _allowlisted_ce(sha)
    else:
        literal = "media.capswriter"
        origin, base_sha, relpath, _ = _seed_caller_repo(
            tmp_path, relpath="src/lock.py", literal=literal,
        )
        (origin / relpath).write_text("no legacy reference\n", encoding="utf-8")
        subprocess.run(["git", "add", relpath], cwd=origin, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "remove legacy import"], cwd=origin, check=True,
                       capture_output=True, env=_git_env())
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=origin, text=True).strip()
        repo = _prepare_caller_head(origin, tmp_path / "shallow", sha, blob_filter=False)
        counterevidence = _allowlisted_ce(sha, relpath="*.py", literal=literal)
        counterevidence["match_expectation"] = "absent"
    result, output_dir = _issue(
        tmp_path / "issue", disposition="false-positive",
        counterevidence=counterevidence, head_sha=sha, base_sha=base_sha, repo_dir=repo,
    )
    assert result.returncode != 0
    assert "counterevidence_head_object_missing" in result.stderr
    assert not output_dir.exists()


def test_rerun_timeout_is_counterevidence_rerun_timeout(tmp_path, monkeypatch):
    repo, sha, relpath, literal = _seed_caller_repo(tmp_path)
    module = _producer_module()
    real_run = module.subprocess.run

    def grep_only_times_out(argv, *_args, **_kwargs):
        if argv[1] == "grep":
            raise subprocess.TimeoutExpired(cmd=argv, timeout=30)
        return real_run(argv, *_args, **_kwargs)

    monkeypatch.setattr(module.subprocess, "run", grep_only_times_out)
    with pytest.raises(ValueError, match="counterevidence_rerun_timeout"):
        module.rerun_counterevidence(
            f"git grep -n -F -e {literal} {sha} -- {relpath}", sha, repo,
        )


@pytest.mark.parametrize("failure", ["spawn", "exit"])
def test_rerun_failure_is_counterevidence_rerun_failed(tmp_path, monkeypatch, failure):
    repo, sha, relpath, literal = _seed_caller_repo(tmp_path)
    module = _producer_module()
    real_run = module.subprocess.run

    def fail(argv, *_args, **_kwargs):
        if argv[1] != "grep":
            return real_run(argv, *_args, **_kwargs)
        if failure == "spawn":
            raise OSError("git is not executable")
        return subprocess.CompletedProcess(argv, 2, stdout=b"", stderr=b"grep failed")

    monkeypatch.setattr(module.subprocess, "run", fail)
    with pytest.raises(ValueError, match="counterevidence_rerun_failed"):
        module.rerun_counterevidence(
            f"git grep -n -F -e {literal} {sha} -- {relpath}", sha, repo,
        )


def test_false_positive_producer_writes_gate_rerun_from_real_git_grep(tmp_path):
    repo, sha, relpath, literal = _seed_caller_repo(tmp_path)
    forged = "forged-output-that-must-not-be-trusted"
    counterevidence = _allowlisted_ce(sha, relpath=relpath, literal=literal, output=forged)
    result, output_dir = _issue(
        tmp_path / "issue", disposition="false-positive",
        counterevidence=counterevidence, head_sha=sha, repo_dir=repo,
    )
    assert result.returncode == 0, result.stderr
    artifact = json.loads(result.stdout)["artifact"]
    payload_bytes = (output_dir / artifact).read_bytes()
    payload = json.loads(payload_bytes)
    rerun = payload["counterevidence"]["gate_rerun"]
    actual = subprocess.run(
        rerun["argv"], cwd=repo, capture_output=True, check=True,
    )
    assert rerun["argv"] == ["git", "grep", "-n", "-F", "-e", literal, sha, "--", relpath]
    assert rerun["exit_code"] == 0
    assert rerun["match_count"] >= 1
    assert rerun["stdout_sha256"] == hashlib.sha256(actual.stdout).hexdigest()
    assert actual.stdout.decode("utf-8")[:2000] == rerun["excerpt"]
    assert literal in rerun["excerpt"]
    assert payload["counterevidence"]["output"] == forged
    convergence = _convergence_module()
    receipt = convergence.parse_disposition_receipt(payload)
    scope = convergence.Scope(**{**SCOPE, "head_sha": sha})
    primary = convergence.CanonicalPrimary(
        schema_version=1,
        repository_id=SCOPE["repository_id"],
        pr_number=SCOPE["pr_number"],
        head_sha=sha,
        run_id=7,
        run_attempt=1,
        verdict="fail",
        p1_ids=("finding-one",),
        p1_findings=(("finding-one", "major", "inferred", "src/guard.py", 12, "correctness"),),
    )
    status = convergence.validate_disposition_receipt(
        receipt, scope=scope, primary=primary,
        audit_digest=convergence.canonical_audit_digest(_audit(head_sha=sha)),
    )
    assert (status.valid, status.active, status.reason) == (True, True, "active_false_positive")


def _prepare_caller_head(origin: Path, root: Path, sha: str, *, blob_filter: bool) -> Path:
    """Rebuild the disposition workflow's caller-head fetch against `origin`.

    gate#302: the disposition step prepares repo_dir with `git init` plus a
    depth-1 fetch of the PR head. A file:// origin has to opt into the two
    server-side capabilities GitHub already grants its callers (fetch by sha,
    blob filtering), otherwise the fetch quietly degrades and the fixture stops
    reproducing the runner.
    """
    for capability in ("uploadpack.allowAnySHA1InWant", "uploadpack.allowFilter"):
        subprocess.run(
            ["git", "config", capability, "true"],
            cwd=origin, check=True, capture_output=True,
        )
    target = root / "caller-head"
    target.mkdir(parents=True)
    subprocess.run(["git", "init", "--quiet"], cwd=target, check=True, capture_output=True)
    subprocess.run(
        ["git", "remote", "add", "origin", f"file://{origin}"],
        cwd=target, check=True, capture_output=True,
    )
    argv = ["git", "-C", str(target), "fetch", "--depth", "1"]
    if blob_filter:
        argv.append("--filter=blob:none")
    argv.extend(["origin", sha])
    subprocess.run(argv, check=True, capture_output=True)
    return target


def test_blob_filtered_caller_head_reports_missing_head_object_not_timeout(tmp_path):
    """gate#302: a partial clone used to burn the whole 30s budget on fetches."""
    repo, sha, relpath, literal = _seed_caller_repo(tmp_path)
    partial = _prepare_caller_head(repo, tmp_path / "partial", sha, blob_filter=True)
    inventory = subprocess.run(
        ["git", "-C", str(partial), "rev-list", "--objects", "--missing=print", sha, "--", relpath],
        check=True, capture_output=True,
    ).stdout
    assert any(line.startswith(b"?") for line in inventory.splitlines())

    module = _producer_module()
    started = time.monotonic()
    with pytest.raises(ValueError, match="counterevidence_head_object_missing"):
        module.rerun_counterevidence(
            f"git grep -n -F -e {literal} {sha} -- {relpath}", sha, partial,
        )
    assert time.monotonic() - started < 30


@pytest.mark.parametrize("expectation", ["present", "absent"])
def test_disposition_workflow_fetches_only_required_commits(tmp_path, expectation):
    absent = expectation == "absent"
    if absent:
        literal = "media.capswriter"
        repo, base_sha, relpath, _ = _seed_caller_repo(
            tmp_path, relpath="src/lock.py", literal=literal,
            source_text=(literal + "\n") * 6,
        )
        (repo / relpath).write_text("from official_sdk import Client\n", encoding="utf-8")
        subprocess.run(["git", "add", relpath], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "remove legacy import"], cwd=repo, check=True,
                       capture_output=True, env=_git_env())
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    else:
        repo, sha, _relpath, _literal = _seed_caller_repo(tmp_path)
        base_sha = None
    for capability in ("uploadpack.allowAnySHA1InWant", "uploadpack.allowFilter"):
        subprocess.run(["git", "config", capability, "true"], cwd=repo, check=True, capture_output=True)
    workflow = yaml.safe_load((ROOT / ".github/workflows/gate-v2-disposition.yml").read_text())
    fetch_step = next(
        step for step in workflow["jobs"]["control"]["steps"]
        if step.get("name") == "Fetch caller head for counterevidence rerun"
    )
    trace = tmp_path / "git-trace.jsonl"
    workspace = tmp_path / "workflow"
    workspace.mkdir()
    env = {
        **os.environ, "GITHUB_WORKSPACE": str(workspace), "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_ENV": str(tmp_path / "github-env"), "GH_TOKEN": "test-token",
        "CURRENT_HEAD_SHA": sha,
        "CURRENT_SCOPE_JSON": json.dumps({"base_sha": base_sha or SCOPE["base_sha"]}),
        "DISPOSITION_COUNTEREVIDENCE_JSON": json.dumps({"match_expectation": expectation}),
        "GATE_SOURCE_DECIDE_SCRIPT": workflow["env"]["GATE_SOURCE_DECIDE_SCRIPT"],
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.file://{repo}.insteadOf",
        "GIT_CONFIG_VALUE_0": "https://github.com/owner/repo.git",
        "GIT_TRACE2_EVENT": str(trace),
    }
    fetch_result = subprocess.run(
        ["bash", "-e", "-u", "-o", "pipefail", "-c", fetch_step["run"]],
        cwd=ROOT, env=env, capture_output=True, text=True,
    )
    assert fetch_result.returncode == 0, fetch_result.stderr
    caller_dir = Path((tmp_path / "github-env").read_text().split("CALLER_HEAD_DIR=", 1)[1].strip())
    events = [json.loads(line) for line in trace.read_text().splitlines()]
    fetch_argv = next(event["argv"] for event in events
                      if event.get("event") == "start" and "fetch" in event.get("argv", []))
    expected_shas = [sha, base_sha] if absent else [sha]
    assert fetch_argv[-(len(expected_shas) + 1):] == ["origin", *expected_shas]
    if not absent:
        return
    prepared = caller_dir
    evidence = _allowlisted_ce(
        sha, relpath="*.py", literal=literal,
        output="legacy reference absent after SDK migration",
    )
    evidence["match_expectation"] = expectation
    result, output_dir = _issue(
        tmp_path / "issue", disposition="false-positive", counterevidence=evidence,
        head_sha=sha, base_sha=base_sha, repo_dir=prepared,
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads((output_dir / json.loads(result.stdout)["artifact"]).read_bytes())
    receipt_evidence = payload["counterevidence"]
    rerun = receipt_evidence["gate_rerun"]
    assert receipt_evidence["result"] == "refuted" and rerun["excerpt"]
    base_rerun = rerun["base_rerun"]
    assert base_rerun["match_count"] == 6
    assert base_rerun["argv"][5:7] == [literal, base_sha]
    assert (rerun["argv"][6], rerun["exit_code"], rerun["match_count"]) == (sha, 1, 0)
    convergence = _convergence_module()
    receipt = convergence.parse_disposition_receipt(payload)
    scope = convergence.Scope(**{**SCOPE, "base_sha": base_sha or SCOPE["base_sha"], "head_sha": sha})
    primary = convergence.CanonicalPrimary(
        schema_version=1, repository_id=SCOPE["repository_id"], pr_number=SCOPE["pr_number"],
        head_sha=sha, run_id=7, run_attempt=1, verdict="fail", p1_ids=("finding-one",),
        p1_findings=(("finding-one", "major", "inferred", "src/guard.py", 12, "correctness"),),
    )
    status = convergence.validate_disposition_receipt(
        receipt, scope=scope, primary=primary,
        audit_digest=convergence.canonical_audit_digest(_audit(head_sha=sha, base_sha=base_sha)),
    )
    assert (status.valid, status.active, status.reason) == (True, True, "active_false_positive")
    wrong_scope = convergence.Scope(**{**scope.as_dict(), "base_sha": "f" * 40, "tier": scope.tier})
    rejected = convergence.validate_disposition_receipt(
        receipt, scope=wrong_scope, primary=primary,
        audit_digest=convergence.canonical_audit_digest(_audit(head_sha=sha, base_sha=base_sha)),
    )
    assert rejected.reason_code == "epoch_mismatch_stale"


def test_rejected_producer_refuses_sol_verify_finding(tmp_path):
    result, output_dir = _issue(
        tmp_path, disposition="rejected", origin="sol_verify",
        tier="internal", matrix=True, gate_action="must_respond",
    )

    assert result.returncode != 0
    assert "disposition must be false-positive or deferred" in result.stderr
    assert not list(output_dir.rglob("*.json"))


def test_rejected_producer_bytes_consume_against_current_primary():
    """跨边界：历史 producer 落盘的 rejected 回执字节可被现行 gate consumer 解析并记录，但不释放 finding。

    rejected 签发已退役（gate-hub#3034），字节改取真实 producer 产物的冻结件
    tests/rejected_receipt_producer_fixture.json：issue_receipt.py @ a7df098 针对
    下方同一 audit 与 Scope 签发的回执。原签发用例的形状断言一并落在这里。
    """
    convergence = _convergence_module()
    raw_bytes = (ROOT / "tests" / "rejected_receipt_producer_fixture.json").read_bytes()
    payload = json.loads(raw_bytes)
    assert raw_bytes == json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    assert payload["kind"] == "gate-disposition-receipt-v3"
    assert "counterevidence" not in payload
    assert "tracking_issue" not in payload
    receipt = convergence.parse_disposition_receipt(payload)
    assert receipt.disposition == "rejected"

    scope = convergence.Scope(**{**SCOPE, "tier": "internal"})
    primary = convergence.CanonicalPrimary(
        schema_version=1, repository_id=SCOPE["repository_id"], pr_number=SCOPE["pr_number"],
        head_sha=SCOPE["head_sha"], run_id=7, run_attempt=1, verdict="fail",
        p1_ids=("finding-one",),
        p1_findings=(("finding-one", "major", "inferred", "src/guard.py", 12, "correctness"),),
    )
    audit_digest = convergence.canonical_audit_digest(
        _audit(origin="sol_verify", tier="internal", matrix=True, gate_action="must_respond"),
    )
    status = convergence.validate_disposition_receipt(
        receipt, scope=scope, primary=primary, audit_digest=audit_digest,
    )
    assert (status.valid, status.active) == (True, True)
    assert status.reason_code == "active_rejected"
    audit = convergence.record_dispositions(
        primary.p1_ids, (receipt,), scope=scope, primary=primary, audit_digest=audit_digest,
    )
    assert audit.recorded_finding_ids == ("finding-one",)
    assert audit.remaining_p1_ids == ("finding-one",)


@pytest.mark.parametrize("tier", ["personal", "internal", "saas"])
def test_rejected_producer_rejects_block_gate_action(tmp_path, tier):
    """续修缺陷 2：blocking-matrix v1 下 gate_action=block 的 finding 不得 rejected。"""
    result, output_dir = _issue(
        tmp_path / tier, disposition="rejected", origin="sol_verify",
        tier=tier, matrix=True, gate_action="block",
    )

    assert result.returncode != 0
    assert "disposition must be false-positive or deferred" in result.stderr
    assert not output_dir.exists()


@pytest.mark.parametrize("tier", ["personal", "internal", "saas"])
def test_rejected_producer_refuses_must_respond_matrix_at_every_tier(tmp_path, tier):
    """must_respond + sol_verify 曾是三档 tier 唯一可签发 rejected 的组合；签发退役后一律拒绝。"""
    result, output_dir = _issue(
        tmp_path / tier, disposition="rejected", origin="sol_verify",
        tier=tier, matrix=True, gate_action="must_respond",
    )

    assert result.returncode != 0
    assert "disposition must be false-positive or deferred" in result.stderr
    assert not output_dir.exists()


def test_rejected_producer_fails_closed_on_legacy_audit_without_matrix(tmp_path):
    """续修缺陷 2：无 blocking_matrix 的旧 audit 对 rejected fail closed。"""
    result, output_dir = _issue(tmp_path, disposition="rejected", origin="sol_verify")

    assert result.returncode != 0
    assert "disposition must be false-positive or deferred" in result.stderr
    assert not output_dir.exists()


@pytest.mark.parametrize("origin", [None, "primary"])
def test_rejected_producer_rejects_finding_without_sol_verify_origin(tmp_path, origin):
    """卡 2：主审 finding（无 origin）或非 sol_verify origin → 拒绝，不签发。"""
    result, output_dir = _issue(tmp_path, disposition="rejected", origin=origin)

    assert result.returncode != 0
    assert "disposition must be false-positive or deferred" in result.stderr
    assert not output_dir.exists()


@pytest.mark.parametrize("category", ["test_integrity", "security"])
def test_rejected_producer_rejects_owner_protected_categories(tmp_path, category):
    """卡 3：test_integrity / security → 拒绝（owner 确认流程本卡不实现）。"""
    result, output_dir = _issue(
        tmp_path, disposition="rejected", origin="sol_verify", category=category,
    )

    assert result.returncode != 0
    assert "disposition must be false-positive or deferred" in result.stderr
    assert not output_dir.exists()


@pytest.mark.parametrize("reason", ["   ", "\t\n"])
def test_rejected_producer_rejects_blank_reason(tmp_path, reason):
    """卡 4a：reason 全空白 → 拒绝（签发已整体退役，在 reason 校验之前即被 disposition 检查挡下）。"""
    result, output_dir = _issue(
        tmp_path, disposition="rejected", origin="sol_verify", reason=reason,
    )

    assert result.returncode != 0
    assert "disposition must be false-positive or deferred" in result.stderr
    assert not output_dir.exists()

    for disposition in ("false-positive", "deferred"):
        result, output_dir = _issue(
            tmp_path / disposition, disposition=disposition, reason=reason,
            counterevidence=COUNTEREVIDENCE, tracking_issue="https://github.com/example/repo/issues/1",
        )
        assert result.returncode != 0
        assert "reason must be non-empty" in result.stderr
        assert not output_dir.exists()


def test_rejected_producer_rejects_empty_reason(tmp_path):
    """卡 4b：reason 空串 → _required 既有机制拒绝（base 行为不变，回归守卫）。"""
    result, output_dir = _issue(
        tmp_path, disposition="rejected", origin="sol_verify", reason="",
    )

    assert result.returncode != 0
    assert "reason is required" in result.stderr
    assert not output_dir.exists()


def test_producer_local_immutable_keeps_original_when_triggering_actor_differs(tmp_path, monkeypatch):
    """gate#530: triggering_actor and triggering_actor_source are auth metadata, not semantics."""
    monkeypatch.delenv("GITHUB_TRIGGERING_ACTOR", raising=False)
    repo, sha, relpath, literal = _seed_caller_repo(tmp_path)
    counterevidence = _allowlisted_ce(sha, relpath=relpath, literal=literal)
    work = tmp_path / "shared"
    first, output_dir = _issue(
        work, disposition="false-positive", counterevidence=counterevidence,
        head_sha=sha, repo_dir=repo,
    )
    assert first.returncode == 0, first.stderr
    artifact = json.loads(first.stdout)["artifact"]
    original = (output_dir / artifact).read_bytes()
    assert json.loads(original)["triggering_actor"] == "owner"
    assert json.loads(original)["triggering_actor_source"] == "cli"

    scope = {**SCOPE, "head_sha": sha}
    command = [
        sys.executable, str(PRODUCER), "issue",
        "--output-dir", str(output_dir), "--audit-path", str(work / "audit.json"),
        "--repository", REPOSITORY, "--repository-id", "123", "--pr-number", "42",
        "--head-sha", sha, "--finding-id", "finding-one",
        "--reason", "canonical evidence reviewed", "--scope-json", json.dumps(scope),
        "--approver", "second-owner", "--approver-id", "11",
        "--approved-at", "2026-09-25T10:00:00Z",
        "--disposition", "false-positive",
        "--counterevidence-json", json.dumps(counterevidence), "--repo-dir", str(repo),
    ]
    env = {k: v for k, v in os.environ.items() if k != "GITHUB_TRIGGERING_ACTOR"}
    env["GITHUB_TRIGGERING_ACTOR"] = "second-owner"
    second = subprocess.run(command, cwd=ROOT, env=env, capture_output=True, text=True)
    assert second.returncode == 0, second.stderr
    assert json.loads(second.stdout)["written"] is False
    assert "keeping the original" in second.stderr
    assert (output_dir / artifact).read_bytes() == original

