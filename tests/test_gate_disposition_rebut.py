"""Rebut disposition: issuance eligibility, evidence shape, anti-replay
tombstone steps and arbiter-outcome extraction in gate-v2-disposition.yml.

The producer/consumer pair is exercised over real receipt bytes: the
issuer's on-disk payload is parsed by the aggregator consumer, mirroring
the cross-job Silo boundary the workflow relies on.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
PRODUCER = ROOT / ".github/actions/gate-disposition/issue_receipt.py"
WORKFLOW = ROOT / ".github/workflows/gate-v2-disposition.yml"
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
FINDING_ID = "finding-one"
CITATION = {"file": "src/guard.py", "line": 12, "quote": "locked behavior"}
REBUTTAL = {
    "finding_id": FINDING_ID,
    "decision": "rebut",
    "reason": "the cited guard already implements the claimed behavior",
    "citations": [CITATION],
}
EVIDENCE = {
    "kind": "rebut_arbiter",
    "decision": "overturn",
    "arbiter_audit_digest": "a" * 64,
    "producer_family": "family-producer",
    "arbiter_family": "family-arbiter",
    "evidence_check_ids": ["finding-one:1"],
    "citations": [CITATION],
}


def _audit(*, tier="personal", trigger_kind="inferred", gate_action="must_respond",
           category="correctness", redline=None, matrix=True):
    finding = {
        "id": FINDING_ID,
        "severity": "major",
        "trigger_kind": trigger_kind,
        "file": "src/guard.py",
        "line": 12,
        "category": category,
        "gate_action": gate_action,
    }
    if redline is not None:
        finding["redline"] = redline
    audit = {
        **SCOPE,
        "repository": REPOSITORY,
        "pr": 42,
        "run_id": 7,
        "run_attempt": 1,
        "verdict": "fail",
        "result": {"findings": [finding]},
        "tier": tier,
    }
    if matrix:
        audit["blocking_matrix"] = {"version": 1, "tier": tier}
    return audit


def _issue(tmp_path, *, evidence=None, rebuttal=None, **audit_kwargs):
    tmp_path.mkdir(parents=True, exist_ok=True)
    audit = _audit(**audit_kwargs)
    tier = audit_kwargs.get("tier", "personal")
    audit_path = tmp_path / "audit.json"
    audit_path.write_text(json.dumps(audit))
    output_dir = tmp_path / "output"
    scope = {**SCOPE, "tier": tier}
    command = [
        sys.executable, str(PRODUCER), "issue",
        "--output-dir", str(output_dir), "--audit-path", str(audit_path),
        "--repository", REPOSITORY,
        "--repository-id", "123", "--pr-number", "42",
        "--head-sha", SCOPE["head_sha"], "--finding-id", FINDING_ID,
        "--reason", "rebutted with arbiter overturn",
        "--scope-json", json.dumps(scope),
        "--approver", "owner", "--approver-id", "10",
        "--approved-at", "2026-09-25T09:00:00Z", "--triggering-actor", "owner",
        "--disposition", "rebut",
    ]
    if evidence is not None:
        command.extend(("--counterevidence-json", json.dumps(evidence)))
    if rebuttal is not None:
        command.extend(("--rebuttal-json", rebuttal if isinstance(rebuttal, str) else json.dumps(rebuttal)))
    result = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
    return result, output_dir, audit


def _convergence_module():
    path = ROOT / ".github" / "actions" / "gate-aggregator" / "convergence.py"
    spec = importlib.util.spec_from_file_location("gate_convergence_rebut_tests", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _sole_payload(result, output_dir):
    assert result.returncode == 0, result.stderr
    artifact = json.loads(result.stdout)["artifact"]
    return (output_dir / artifact).read_bytes()


@pytest.mark.parametrize("tier", ["personal", "internal", "saas"])
def test_rebut_overturn_must_respond_issues_v3_receipt_every_tier(tmp_path, tier):
    result, output_dir, _audit_obj = _issue(
        tmp_path / tier, evidence=EVIDENCE, rebuttal=REBUTTAL, tier=tier,
    )
    payload_bytes = _sole_payload(result, output_dir)
    payload = json.loads(payload_bytes)
    assert payload_bytes == json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()
    assert payload["kind"] == "gate-disposition-receipt-v3"
    assert payload["schema_version"] == 3
    assert payload["disposition"] == "rebut"
    assert payload["counterevidence"] == EVIDENCE
    assert "tracking_issue" not in payload


def test_rebut_receipt_bytes_consume_against_current_primary(tmp_path):
    """跨发布边界: 签发侧落盘字节被消费侧解析接受并覆盖 finding。"""
    convergence = _convergence_module()
    result, output_dir, audit = _issue(tmp_path, evidence=EVIDENCE, rebuttal=REBUTTAL)
    payload_bytes = _sole_payload(result, output_dir)
    receipt = convergence.parse_disposition_receipt(json.loads(payload_bytes))
    assert receipt.disposition == "rebut"
    scope = convergence.Scope(**SCOPE)
    primary = convergence.CanonicalPrimary(
        schema_version=1,
        repository_id=SCOPE["repository_id"],
        pr_number=SCOPE["pr_number"],
        head_sha=SCOPE["head_sha"],
        run_id=7,
        run_attempt=1,
        verdict="fail",
        p1_ids=(FINDING_ID,),
        p1_findings=((FINDING_ID, "major", "inferred", "src/guard.py", 12, "correctness"),),
    )
    audit_digest = convergence.canonical_audit_digest(audit)
    gate_actions = {FINDING_ID: "must_respond"}
    status = convergence.validate_disposition_receipt(
        receipt, scope=scope, primary=primary, audit_digest=audit_digest,
        gate_actions=gate_actions,
    )
    assert (status.valid, status.active, status.reason_code) == (True, True, "active_rebut")
    full = convergence.record_dispositions(
        primary.p1_ids, (receipt,), scope=scope, primary=primary,
        audit_digest=audit_digest, gate_actions=gate_actions,
    )
    assert full.recorded_finding_ids == (FINDING_ID,)
    assert full.remaining_p1_ids == ()


@pytest.mark.parametrize("decision", ["uphold", "undetermined"])
def test_rebut_non_overturn_evidence_is_refused(tmp_path, decision):
    result, output_dir, _ = _issue(
        tmp_path, evidence={**EVIDENCE, "decision": decision}, rebuttal=REBUTTAL,
    )
    assert result.returncode != 0
    assert "rebut_evidence_not_overturn" in result.stderr
    assert not output_dir.exists()


def test_rebut_block_finding_is_not_eligible(tmp_path):
    result, output_dir, _ = _issue(
        tmp_path, evidence=EVIDENCE, rebuttal=REBUTTAL, gate_action="block",
    )
    assert result.returncode != 0
    assert "REBUT_NOT_ELIGIBLE:gate_action_not_must_respond" in result.stderr
    assert not output_dir.exists()


@pytest.mark.parametrize("category", ["security", "test_integrity"])
def test_rebut_owner_protected_category_is_not_eligible(tmp_path, category):
    result, output_dir, _ = _issue(
        tmp_path, evidence=EVIDENCE, rebuttal=REBUTTAL, category=category,
    )
    assert result.returncode != 0
    assert "REBUT_NOT_ELIGIBLE:owner_protected_category" in result.stderr
    assert not output_dir.exists()


def test_rebut_security_redline_is_not_eligible(tmp_path):
    result, output_dir, _ = _issue(
        tmp_path, evidence=EVIDENCE, rebuttal=REBUTTAL,
        redline="注入类（SQLi/XSS/SSRF）",
    )
    assert result.returncode != 0
    assert "REBUT_NOT_ELIGIBLE:security_redline" in result.stderr
    assert not output_dir.exists()


def test_rebut_legacy_audit_is_not_eligible(tmp_path):
    result, output_dir, _ = _issue(
        tmp_path, evidence=EVIDENCE, rebuttal=REBUTTAL, matrix=False,
    )
    assert result.returncode != 0
    assert "REBUT_NOT_ELIGIBLE:legacy_audit" in result.stderr
    assert not output_dir.exists()


def test_rebut_measured_trigger_is_refused(tmp_path):
    result, output_dir, _ = _issue(
        tmp_path, evidence=EVIDENCE, rebuttal=REBUTTAL, trigger_kind="measured",
    )
    assert result.returncode != 0
    assert "rebut_requires_inferred_trigger" in result.stderr
    assert not output_dir.exists()


def test_rebut_missing_evidence_is_refused(tmp_path):
    result, output_dir, _ = _issue(tmp_path, evidence=None, rebuttal=REBUTTAL)
    assert result.returncode != 0
    assert "rebut_evidence_required" in result.stderr
    assert not output_dir.exists()


@pytest.mark.parametrize(
    "evidence_changes, reason",
    [
        ({"arbiter_audit_digest": "short"}, "rebut_evidence_digest_invalid"),
        ({"producer_family": ""}, "rebut_evidence_family_invalid"),
        ({"arbiter_family": ""}, "rebut_evidence_family_invalid"),
        ({"evidence_check_ids": []}, "rebut_evidence_check_ids_invalid"),
        ({"citations": []}, "rebut_citations_invalid"),
        ({"kind": "other"}, "rebut_evidence_kind_invalid"),
    ],
)
def test_rebut_malformed_evidence_is_refused(tmp_path, evidence_changes, reason):
    result, output_dir, _ = _issue(
        tmp_path, evidence={**EVIDENCE, **evidence_changes}, rebuttal=REBUTTAL,
    )
    assert result.returncode != 0
    assert reason in result.stderr
    assert not output_dir.exists()


@pytest.mark.parametrize(
    "rebuttal, reason",
    [
        ("not json at all", "JSONDecodeError"),
        ({**REBUTTAL, "finding_id": "other-finding"}, "REBUT_INPUT_INVALID:finding_id_mismatch"),
        ({**REBUTTAL, "decision": "concede"}, "REBUT_INPUT_INVALID:decision_not_rebut"),
        ({**REBUTTAL, "reason": "  "}, "REBUT_INPUT_INVALID:reason_empty"),
        ({**REBUTTAL, "citations": []}, "REBUT_INPUT_INVALID:citations_empty"),
        ({**REBUTTAL, "citations": [{"file": "src/guard.py", "line": 0, "quote": "x"}]},
         "REBUT_INPUT_INVALID:citation_line_invalid"),
        ({**REBUTTAL, "citations": [{"file": "src/guard.py", "line": 12, "quote": " "}]},
         "REBUT_INPUT_INVALID:citation_quote_empty"),
        ({**REBUTTAL, "citations": [{"file": "../escape.py", "line": 12, "quote": "x"}]},
         "REBUT_INPUT_INVALID:citation_file_invalid"),
        ({**REBUTTAL, "citations": [{"file": "/abs.py", "line": 12, "quote": "x"}]},
         "REBUT_INPUT_INVALID:citation_file_invalid"),
        (["not", "an", "object"], "REBUT_INPUT_INVALID:payload_not_object"),
    ],
)
def test_rebut_malformed_rebuttal_is_refused_before_issuance(tmp_path, rebuttal, reason):
    result, output_dir, _ = _issue(tmp_path, evidence=EVIDENCE, rebuttal=rebuttal)
    assert result.returncode != 0
    assert reason in result.stderr
    assert not output_dir.exists()


# ── 工作流: rebut-arbitrate job 合同与步骤行为 ──


def _workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _job(name):
    return _workflow()["jobs"][name]


def _step(job_name, step_name):
    return next(s for s in _job(job_name)["steps"] if s.get("name") == step_name)


def test_rebut_arbitrate_job_is_independent_without_environment():
    job = _job("rebut-arbitrate")
    assert "environment" not in job
    assert job["runs-on"] == ["self-hosted", "linux", "codex"]
    assert job["needs"] == "replay-plan"
    assert "rebut == 'true'" in job["if"]
    assert "concurrency" not in job
    assert set(job["permissions"]) <= {"actions", "contents", "pull-requests"}
    names = [s.get("name") for s in job["steps"]]
    # 防重掷检查与资格检查必须排在调模型(arbiter)之前。
    assert names.index("Check rebut attempt tombstone") < names.index(
        "Run cross-family arbiter on rebuttal"
    )
    assert names.index("Check rebut eligibility") < names.index(
        "Run cross-family arbiter on rebuttal"
    )
    assert names.index("Validate rebuttal shape") < names.index(
        "Run cross-family arbiter on rebuttal"
    )
    arbiter_run = _step("rebut-arbitrate", "Run cross-family arbiter on rebuttal")["run"]
    assert "review-arbiter" in arbiter_run
    assert "--author-replies" in arbiter_run
    assert "--prior-rounds 0" in arbiter_run
    # 非 overturn 的 typed 失败与墓碑写入都在仲裁之后、签发之前。
    extract_run = _step("rebut-arbitrate", "Extract rebut arbitration decision")["run"]
    assert "REBUT_NOT_OVERTURNED" not in extract_run  # 由 judge step 打印
    judge = _step("rebut-arbitrate", "Fail rebut when not overturned")
    assert "REBUT_NOT_OVERTURNED:" in judge["run"]


def test_rebut_typed_markers_present_in_workflow():
    text = WORKFLOW.read_text(encoding="utf-8")
    for marker in (
        "REBUT_INPUT_INVALID", "REBUT_NOT_ELIGIBLE", "REBUT_NOT_OVERTURNED",
        "REBUT_ALREADY_ATTEMPTED", "REBUT_RECEIPT_ISSUED",
    ):
        assert marker in text, marker


def test_control_requires_rebut_arbitrate_success_or_skip():
    control = _job("control")
    assert "rebut-arbitrate" in control["needs"]
    assert "needs.rebut-arbitrate.result == 'success'" in control["if"]
    assert "needs.rebut-arbitrate.result == 'skipped'" in control["if"]
    fetch = _step("control", "Fetch rebut arbitration evidence")
    assert fetch["env"]["EVIDENCE_NAME"] == "${{ needs.rebut-arbitrate.outputs.evidence_name }}"
    assert fetch["env"]["EVIDENCE_DIR"] == "${{ runner.temp }}/rebut-evidence"
    issue_run = _step("control", "Issue immutable disposition artifact")["run"]
    assert "--rebuttal-json" in issue_run
    assert "rebut-evidence.json" in issue_run
    assert "REBUT_RECEIPT_ISSUED" in issue_run


def _stub_silo(tmp_path, *, get_rc, dest_payload=None):
    """Fake SILO_EXEC: records argv, answers get with a canned rc/payload."""
    log = tmp_path / "silo-calls.log"
    script = tmp_path / "silo-stub.sh"
    lines = [
        "#!/bin/sh",
        f'echo "$@" >> "{log}"',
        'if [ "$1" = get ]; then',
        f"  if [ {get_rc} -eq 0 ]; then",
    ]
    if dest_payload is not None:
        lines.append(f"    cat > \"$5\" <<'JSON'\n{dest_payload}\nJSON")
    lines += [
        "  fi",
        f"  exit {get_rc}",
        "fi",
        "exit 0",
        "",
    ]
    script.write_text("\n".join(lines))
    script.chmod(0o755)
    return script, log


def test_tombstone_hit_rejects_second_submission_without_model_call(tmp_path):
    """第二次 rebut 提交: tombstone 命中即 REBUT_ALREADY_ATTEMPTED, 模型腿不跑。"""
    step = _step("rebut-arbitrate", "Check rebut attempt tombstone")
    prior = json.dumps({"decision": "uphold"})
    silo, log = _stub_silo(tmp_path, get_rc=0, dest_payload=prior)
    github_output = tmp_path / "github-output"
    github_output.write_text("attempt_name=gate-rebut-attempt-v1-seeded\n")
    env = {
        **os.environ,
        "SILO_EXEC": str(silo),
        "GITHUB_OUTPUT": str(github_output),
        "GITHUB_REPOSITORY_ID": "123",
        "RUNNER_TEMP": str(tmp_path),
        "CURRENT_HEAD_SHA": SCOPE["head_sha"],
        "FINDING_KEY": '{"category":["value","correctness"]}',
    }
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]], env=env,
        capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "REBUT_ALREADY_ATTEMPTED:uphold" in result.stderr
    calls = log.read_text()
    assert "get --key d30/123/gate-rebut-attempt-v1-" in calls
    # 模型调用在独立的后续 step, 本 step 失败即整 job 停, 不会走到 arbiter。
    arbiter_run = _step("rebut-arbitrate", "Run cross-family arbiter on rebuttal")["run"]
    assert "review-arbiter" in arbiter_run  # 对照: 模型入口只在后续 step


def test_tombstone_absent_lets_submission_proceed(tmp_path):
    step = _step("rebut-arbitrate", "Check rebut attempt tombstone")
    silo, log = _stub_silo(tmp_path, get_rc=2)
    github_output = tmp_path / "github-output"
    github_output.write_text("")
    env = {
        **os.environ,
        "SILO_EXEC": str(silo),
        "GITHUB_OUTPUT": str(github_output),
        "GITHUB_REPOSITORY_ID": "123",
        "RUNNER_TEMP": str(tmp_path),
        "CURRENT_HEAD_SHA": SCOPE["head_sha"],
        "FINDING_KEY": '{"category":["value","correctness"]}',
    }
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]], env=env,
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    outputs = dict(
        line.split("=", 1) for line in github_output.read_text().splitlines() if "=" in line
    )
    expected = hashlib.sha256(json.dumps(
        [SCOPE["head_sha"], env["FINDING_KEY"]],
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    ).encode()).hexdigest()[:32]
    assert outputs["attempt_name"] == f"gate-rebut-attempt-v1-{expected}"
    assert outputs["attempt_name"] in log.read_text()


def _heredoc_python(run_text):
    start = run_text.index("<<'PY'\n") + len("<<'PY'\n")
    end = run_text.index("\nPY\n", start)
    return run_text[start:end]


def _run_extract(tmp_path, *, decision, premise_status="ok", families=("fam-a", "fam-b")):
    step = _step("rebut-arbitrate", "Extract rebut arbitration decision")
    audit_path = tmp_path / "primary-audit.json"
    audit_path.write_bytes(b'{"primary": true}')
    audit_bytes = audit_path.read_bytes()
    record = {
        "head_sha": SCOPE["head_sha"],
        "primary_audit_digest": hashlib.sha256(audit_bytes).hexdigest(),
        "decisions": [{
            "finding_id": FINDING_ID,
            "decision": decision,
            "evidence_check_ids": [f"{FINDING_ID}:1"],
            "producer_family": families[0],
            "arbiter_family": families[1],
        }],
        "premise_checks": [{
            "id": FINDING_ID,
            "checks": [{"id": f"{FINDING_ID}:1", "status": premise_status, "output_bytes": 42}],
        }],
    }
    arbiter_path = tmp_path / "arbiter-audit.json"
    arbiter_path.write_text(json.dumps(record))
    github_output = tmp_path / "github-output"
    github_output.write_text("")
    env = {
        **os.environ,
        "ARBITER_EXIT": "0",
        "ARBITER_PATH": str(arbiter_path),
        "AUDIT_PATH": str(audit_path),
        "ATTEMPT_NAME": "gate-rebut-attempt-v1-test",
        "FINDING_KEY": "key-seed",
        "FINDING_ID_INPUT": FINDING_ID,
        "REBUTTAL_JSON": json.dumps(REBUTTAL),
        "CURRENT_HEAD_SHA": SCOPE["head_sha"],
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(github_output),
    }
    result = subprocess.run(
        [sys.executable, "-", ], input=_heredoc_python(step["run"]),
        env=env, capture_output=True, text=True,
    )
    outputs = dict(
        line.split("=", 1) for line in github_output.read_text().splitlines() if "=" in line
    )
    return result, outputs, tmp_path


@pytest.mark.parametrize(
    "decision, premise_status, families, expected",
    [
        ("overturn", "ok", ("fam-a", "fam-b"), "overturn"),
        ("uphold", "ok", ("fam-a", "fam-b"), "uphold"),
        ("undetermined", "ok", ("fam-a", "fam-b"), "undetermined"),
        # 证据门: overturn 但无 ok premise check → 降级 undetermined, 不交签发。
        ("overturn", "truncated", ("fam-a", "fam-b"), "undetermined"),
        ("overturn", "ok", ("", "fam-b"), "undetermined"),
    ],
)
def test_extract_step_decision_matrix(tmp_path, decision, premise_status, families, expected):
    result, outputs, root = _run_extract(
        tmp_path, decision=decision, premise_status=premise_status, families=families,
    )
    assert result.returncode == 0, result.stderr
    assert outputs["decision"] == expected
    assert outputs["tombstone_ready"] == "true"
    attempt = json.loads((root / "rebut-attempt" / "rebut-attempt.json").read_text())
    assert attempt["decision"] == expected
    assert attempt["arbiter_audit_digest"] == hashlib.sha256(
        (root / "arbiter-audit.json").read_bytes()
    ).hexdigest()
    evidence_path = root / "rebut-evidence" / "rebut-evidence.json"
    if expected == "overturn":
        evidence = json.loads(evidence_path.read_text())
        assert evidence["kind"] == "rebut_arbiter"
        assert evidence["decision"] == "overturn"
        assert evidence["arbiter_audit_digest"] == attempt["arbiter_audit_digest"]
        assert evidence["producer_family"] == families[0]
        assert evidence["arbiter_family"] == families[1]
        assert evidence["evidence_check_ids"] == [f"{FINDING_ID}:1"]
        assert evidence["citations"] == REBUTTAL["citations"]
    else:
        assert not evidence_path.exists()


def test_extract_step_arbiter_failure_writes_no_tombstone(tmp_path):
    step = _step("rebut-arbitrate", "Extract rebut arbitration decision")
    env = {
        **os.environ,
        "ARBITER_EXIT": "2",
        "ARBITER_PATH": str(tmp_path / "missing.json"),
        "AUDIT_PATH": str(tmp_path / "missing-audit.json"),
        "ATTEMPT_NAME": "gate-rebut-attempt-v1-test",
        "FINDING_KEY": "key-seed",
        "FINDING_ID_INPUT": FINDING_ID,
        "REBUTTAL_JSON": json.dumps(REBUTTAL),
        "CURRENT_HEAD_SHA": SCOPE["head_sha"],
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(tmp_path / "github-output"),
    }
    result = subprocess.run(
        [sys.executable, "-"], input=_heredoc_python(step["run"]),
        env=env, capture_output=True, text=True,
    )
    assert result.returncode != 0
    assert "REBUT_ARBITER_FAILED:exit=2" in result.stderr
    assert not (tmp_path / "rebut-attempt").exists()
