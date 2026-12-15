"""Contract tests for gate-v2.yml's ``reply_arbiter_enforce`` job (#2649 card D2).

The job runs the reply-arbiter enforcement path, publishes the arbiter
artifact (gzip+base64) for the required gate to consume, and stays off unless
the tier switch is the literal ``1``.
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import os
import re
import shlex
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"
JOB = "reply_arbiter_enforce"
LIVE_AUDIT_SAMPLE = REPO_ROOT / "tests" / "fixtures" / "primary-audit-v2-live-sample.json"

GHA_VALUES = {
    "${{ github.repository_id }}": "1011924119",
    "${{ github.event.pull_request.number }}": "513",
    "${{ github.event.pull_request.head.sha }}": "c" * 40,
    "${{ github.run_id }}": "38216552886",
    "${{ github.run_attempt }}": "1",
    "${{ runner.temp }}": "/runner/_temp",
    "${{ github.workspace }}": "/workspace",
    "${{ github.repository }}": "zlxlabs/gate",
}


def _substitute(value: str) -> str:
    for expression, literal in GHA_VALUES.items():
        value = value.replace(expression, literal)
    assert "${{" not in value, value
    return value


def _bash(run: str, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", run],
        cwd=cwd, env={**os.environ, **env}, capture_output=True, text=True, timeout=120,
    )


def _sparse_scripts(tmp_path: Path) -> None:
    """Mirror the job's sparse checkout layout: _gate-silo-src/scripts -> this repo's scripts."""
    target = tmp_path / "_gate-silo-src" / "scripts"
    if target.is_symlink():
        return
    target.parent.mkdir(parents=True, exist_ok=True)
    target.symlink_to(REPO_ROOT / "scripts")


def _comparison(operand: str, context: dict) -> bool:
    match = re.fullmatch(
        r"\s*([A-Za-z0-9_.]+)\s*(==|!=)\s*(?:'([^']*)'|([A-Za-z0-9_.]+))\s*", operand
    )
    assert match, f"unsupported enforce if operand: {operand!r}"
    left, operator, literal, right_path = match.groups()

    def resolve(path: str):
        value = context
        for part in path.split("."):
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        return value

    actual = resolve(left)
    expected = literal if right_path is None else resolve(right_path)
    return (operator == "==") == (actual == expected)


def _split_top_level(expression: str, operator: str) -> list[str]:
    parts, depth, current = [], 0, []
    index = 0
    while index < len(expression):
        chunk = expression[index:]
        if chunk.startswith(operator) and depth == 0:
            parts.append("".join(current))
            current = []
            index += len(operator)
            continue
        character = expression[index]
        depth += (character == "(") - (character == ")")
        current.append(character)
        index += 1
    parts.append("".join(current))
    return parts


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


def test_enforce_if_is_tier_literal_and_not_muted_by_shadow():
    condition = _job()["if"]
    assert condition.startswith("${{ !cancelled() &&")
    # The shadow switch used to mute enforcement entirely. It must not appear
    # in this condition at all: observation and enforcement are independent.
    assert "REPLY_ARBITER_SHADOW" not in condition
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
    # Both switches at '1': the shadow keeps observing and enforce still runs.
    assert _evaluate(condition, _context(**{"vars.REPLY_ARBITER_SHADOW": "1"})) is True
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
    assert job["outputs"]["release_mode"] == "${{ steps.publish-release-output.outputs.release_mode }}"
    assert job["outputs"]["all_blocking_released"] == (
        "${{ steps.publish-release-output.outputs.all_blocking_released || 'false' }}"
    )
    assert publish["env"]["AUTHOR_SOURCE"] == "${{ steps.enforce_legs.outputs.author_source }}"
    assert 'echo "release_mode=${AUTHOR_SOURCE:-}"' in publish["run"]
    assert "blocking-release-signal" in publish["run"]
    quality = _raw()["jobs"]["quality"]
    assert quality["needs"] == ["classify_pr_paths", "primary", JOB]
    assert "needs.reply_arbiter_enforce.outputs.all_blocking_released == 'true'" in quality["if"]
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
    assert aggregate["env"]["ARBITER_RELEASE_MODE"] == (
        "${{ needs.reply_arbiter_enforce.outputs.release_mode }}"
    )
    assert "--arbiter-release-b64" in aggregate["run"]
    assert "--arbiter-release-attempt" in aggregate["run"]
    assert '--arbiter-release-mode "$ARBITER_RELEASE_MODE"' in aggregate["run"]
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
    _sparse_scripts(tmp_path)
    job = _job()
    publish = _step(job, "Publish arbiter release to job output")
    artifact = tmp_path / "arbiter-audit.json"
    payload = b'{"schema":"arbiter-audit/v1","decisions":[]}\n'
    artifact.write_bytes(payload)
    output = tmp_path / "github_output"
    summary = tmp_path / "summary.md"
    env = {
        "ARBITER_PATH": str(artifact),
        "AUTHOR_SOURCE": "agent_comment",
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
    assert published["release_mode"] == "agent_comment"
    assert published["all_blocking_released"] == "false"

    missing = tmp_path / "absent.json"
    output.write_text("", encoding="utf-8")
    env["ARBITER_PATH"] = str(missing)
    result = _bash(run, env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert output.read_text(encoding="utf-8") == "all_blocking_released=false\n"
    assert "artifact_missing" in summary.read_text(encoding="utf-8")


def test_independent_mode_release_is_published_on_arbiter_success(tmp_path):
    """The publish gate keys on the arbiter leg only. Independent-verify mode
    runs no author leg (author_exit empty), so requiring author_exit == '0'
    here would publish nothing, ever, in that mode. Retained from #570;
    extended to lock the explicit release_mode publication alongside it."""
    publish = _step(_job(), "Publish arbiter release to job output")
    assert publish["if"] == (
        "always() && steps.enforce_preflight.outputs.status == 'ok'"
        " && steps.enforce_legs.outputs.arbiter_exit == '0'"
    )
    assert "author_exit" not in publish["if"]
    # End to end at the step boundary: the miss legs produce no author exit,
    # yet the publish step still emits the arbiter bytes as release_b64 and
    # the producer mode as release_mode.
    outputs, calls, _env, _received = _run_legs(tmp_path, [_comment(
        {"schema": "author-replies/v1", "head": HEAD, "replies": [dict(AUTHOR_REPLY)]},
        association="CONTRIBUTOR")])
    assert outputs["author_source"] == "independent_verify"
    assert outputs["author_exit"] == ""
    assert outputs["arbiter_exit"] == "0"
    artifact = Path(outputs["arbiter_path"])
    assert artifact.is_file()
    output = tmp_path / "release_output"
    output.write_text("", encoding="utf-8")
    summary = tmp_path / "release_summary.md"
    run = publish["run"].replace("${{ github.run_attempt }}", "3")
    result = _bash(run, {
        "ARBITER_PATH": str(artifact),
        "AUTHOR_SOURCE": outputs["author_source"],
        "MAX_PAYLOAD_CHARS": "120000",
        "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(summary),
    }, tmp_path)
    assert result.returncode == 0, result.stderr
    published = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()
    )
    assert published["release_attempt"] == "3"
    assert published["release_mode"] == "independent_verify"
    assert published["all_blocking_released"] == "false"
    assert gzip.decompress(base64.b64decode(published["release_b64"])) == artifact.read_bytes()


SIGNAL_HEAD = "c" * 40
SIGNAL_REPO = "zlxlabs/gate"
SIGNAL_REPO_ID = "1011924119"
SIGNAL_PR = "513"


def _signal_finding(finding_id: str, gate_action: str = "must_respond") -> dict:
    return {
        "id": finding_id, "severity": "major", "trigger_kind": "inferred",
        "file": "src/lock.py", "line": 12, "category": "correctness",
        "gate_action": gate_action,
    }


def _signal_audit(*findings: dict) -> dict:
    return {
        "kind": "primary_review", "schema_version": 1, "repository": SIGNAL_REPO,
        "head_sha": SIGNAL_HEAD, "verdict": "fail",
        "blocking_matrix": {"version": 1, "tier": "personal"},
        "result": {"findings": list(findings)},
    }


def _signal_arbiter(audit_bytes: bytes, *decisions: dict) -> dict:
    return {
        "schema": "arbiter-audit/v1", "repository": SIGNAL_REPO, "pr": int(SIGNAL_PR),
        "head_sha": SIGNAL_HEAD,
        "primary_audit_digest": hashlib.sha256(audit_bytes).hexdigest(),
        "unavailable_reason": None,
        "decisions": list(decisions),
        "premise_checks": [
            {"id": decision["finding_id"], "checks": [
                {"id": check_id, "status": "ok", "output_bytes": 72}
                for check_id in decision.get("evidence_check_ids", [])
            ]} for decision in decisions
        ],
    }


def _signal_overturn(finding_id: str) -> dict:
    return {
        "finding_id": finding_id, "decision": "overturn",
        "reason": "核查输出证明引用代码与 finding 描述不符",
        "evidence_check_ids": [f"{finding_id}:1"],
        "producer_family": "openai", "arbiter_family": "deepseek",
    }


def _publish_signal(tmp_path: Path, audit_bytes: bytes, arbiter: dict, **overrides) -> dict:
    _sparse_scripts(tmp_path)
    audit_path = tmp_path / "signal-audit.json"
    audit_path.write_bytes(audit_bytes)
    arbiter_path = tmp_path / "signal-arbiter.json"
    arbiter_path.write_text(json.dumps(arbiter, ensure_ascii=False), encoding="utf-8")
    output = tmp_path / "signal_output"
    output.write_text("", encoding="utf-8")
    env = {
        "ARBITER_PATH": str(arbiter_path), "AUTHOR_SOURCE": "independent_verify",
        "MAX_PAYLOAD_CHARS": "120000", "AUDIT_PATH": str(audit_path),
        "AUDIT_ATTEMPT": "1", "REPOSITORY": SIGNAL_REPO,
        "REPOSITORY_ID": SIGNAL_REPO_ID, "PR_NUMBER": SIGNAL_PR,
        "HEAD_SHA": SIGNAL_HEAD, "RUN_ID": "77", "RUN_ATTEMPT": "1",
        "ARBITER_SWITCH": "1", "GITHUB_OUTPUT": str(output),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "signal_summary.md"),
    }
    env.update(overrides)
    run = _step(_job(), "Publish arbiter release to job output")["run"].replace(
        "${{ github.run_attempt }}", "1"
    )
    result = _bash(run, env, tmp_path)
    assert result.returncode == 0, result.stderr
    return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())


def test_all_blocking_released_is_true_only_when_every_blocking_finding_is_released(tmp_path):
    audit = _signal_audit(_signal_finding("f-1"))
    audit_bytes = json.dumps(audit, ensure_ascii=False).encode("utf-8")
    arbiter = _signal_arbiter(audit_bytes, _signal_overturn("f-1"))
    published = _publish_signal(tmp_path, audit_bytes, arbiter)
    assert published["all_blocking_released"] == "true"

    partial_audit = _signal_audit(_signal_finding("f-1"), _signal_finding("f-2"))
    partial_bytes = json.dumps(partial_audit, ensure_ascii=False).encode("utf-8")
    partial = _signal_arbiter(partial_bytes, _signal_overturn("f-1"))
    published = _publish_signal(tmp_path, partial_bytes, partial, MAX_PAYLOAD_CHARS="120000")
    # Same tmp_path reuses output file; _publish_signal truncates it before each run.
    assert published["release_b64"]
    assert published["all_blocking_released"] == "false"


def test_all_blocking_released_rejects_block_findings_and_ungated_evidence(tmp_path):
    mixed_audit = _signal_audit(
        _signal_finding("f-1"), _signal_finding("f-2", gate_action="block"),
    )
    mixed_bytes = json.dumps(mixed_audit, ensure_ascii=False).encode("utf-8")
    mixed = _signal_arbiter(mixed_bytes, _signal_overturn("f-1"))
    assert _publish_signal(tmp_path, mixed_bytes, mixed)["all_blocking_released"] == "false"

    audit = _signal_audit(_signal_finding("f-1"))
    audit_bytes = json.dumps(audit, ensure_ascii=False).encode("utf-8")
    arbiter = _signal_arbiter(audit_bytes, _signal_overturn("f-1"))
    arbiter["premise_checks"][0]["checks"][0]["status"] = "failed"
    assert _publish_signal(tmp_path, audit_bytes, arbiter)["all_blocking_released"] == "false"


def test_all_blocking_released_is_false_on_missing_or_oversized_payload(tmp_path):
    audit = _signal_audit(_signal_finding("f-1"))
    audit_bytes = json.dumps(audit, ensure_ascii=False).encode("utf-8")
    arbiter = _signal_arbiter(audit_bytes, _signal_overturn("f-1"))
    published = _publish_signal(tmp_path, audit_bytes, arbiter, MAX_PAYLOAD_CHARS="1")
    assert "release_b64" not in published
    assert published["all_blocking_released"] == "false"


def test_unreleased_primary_failure_skips_quality_and_aggregator_keeps_code_fail():
    """gate#578: quality skipped without a full release keeps the real code_fail."""
    from test_gate_aggregator import AGG, _base_kwargs, _valid_primary_record

    quality = _raw()["jobs"]["quality"]
    assert "needs.reply_arbiter_enforce.outputs.all_blocking_released == 'true'" in quality["if"]
    outcome = AGG.evaluate(**_base_kwargs(
        quality_result="skipped", primary_result="failure",
        audit=_valid_primary_record(verdict="fail"),
    ))
    assert outcome.ok is False
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == (
        "code_fail", "primary_findings", "fail",
    )
    assert not any("integration_error" in problem for problem in outcome.problems)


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


# ---------------------------------------------------------------------------
# Downstream-agent replies channel (gate-hub#3034)
# ---------------------------------------------------------------------------

LEGS = "Run reply author and arbiter legs"
HEAD = "c" * 40
AUTHOR_REPLY = {"finding_id": "f-1", "decision": "rebut", "reason": "已补断言"}
BUILTIN_REPLIES = {"schema": "author-replies/v1", "head": HEAD,
                   "replies": [{"finding_id": "f-1", "decision": "concede"}],
                   "producer": "builtin"}


def _fake_gate_hub(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Stand-in gate-hub: each leg logs its call, emits its artifact, arbiter records input."""
    review = tmp_path / "gate-hub" / "scripts" / "review"
    review.mkdir(parents=True)
    calls = tmp_path / "legs.log"
    received = tmp_path / "arbiter-input.json"
    arbiter_artifact = json.dumps({"schema": "arbiter-audit/v1", "decisions": []})
    # The job invokes both entries as `python3 <path>`, so the stubs are python too.
    (review / "review-reply-author").write_text(
        "import json, pathlib, sys\n"
        "argv = sys.argv[1:]\n"
        f"pathlib.Path({str(calls)!r}).open('a').write('review-reply-author\\n')\n"
        f"pathlib.Path(argv[argv.index('--out') + 1]).write_text(json.dumps({BUILTIN_REPLIES!r}))\n",
        encoding="utf-8")
    prior_path = tmp_path / "prior-rounds.txt"
    argv_path = tmp_path / "arbiter-argv.json"
    (review / "review-arbiter").write_text(
        "import json, pathlib, sys\n"
        "argv = sys.argv[1:]\n"
        f"pathlib.Path({str(calls)!r}).open('a').write('review-arbiter\\n')\n"
        f"pathlib.Path({str(argv_path)!r}).write_text(json.dumps(argv))\n"
        f"pathlib.Path({str(prior_path)!r}).write_text("
        "argv[argv.index('--prior-rounds') + 1])\n"
        "received_text = (pathlib.Path(argv[argv.index('--author-replies') + 1]).read_text()"
        " if '--author-replies' in argv else '')\n"
        f"pathlib.Path({str(received)!r}).write_text(received_text)\n"
        f"pathlib.Path(argv[argv.index('--out') + 1]).write_text({arbiter_artifact!r})\n",
        encoding="utf-8")
    return tmp_path / "gate-hub", calls, received


def _fake_gh(tmp_path: Path, comments: list[dict]) -> str:
    """PATH entry whose ``gh`` answers ``gh api --paginate`` with the given comments."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/sh\ncat <<'JSON'\n" + json.dumps(comments, ensure_ascii=False) + "\nJSON\n",
        encoding="utf-8")
    gh.chmod(0o755)
    return f"{bin_dir}:{os.environ['PATH']}"


def _comment(payload: dict | None, association: str = "OWNER") -> dict:
    if payload is None:
        return {"id": 1, "author_association": association, "body": "普通评论"}
    body = "```gate-author-replies-v1\n" + json.dumps(payload, ensure_ascii=False) + "\n```\n"
    return {"id": 1, "author_association": association, "body": body}


def _run_legs(tmp_path: Path, comments: list[dict], prior_rounds: str = "0", fail_gh: bool = False
              ) -> tuple[dict, list[str], dict, Path]:
    """Run the real legs step block against stubbed gh + gate-hub entries."""
    _sparse_scripts(tmp_path)
    gate_hub, calls, received = _fake_gate_hub(tmp_path)
    audit = tmp_path / "primary-review-audit.json"
    audit.write_text("{}", encoding="utf-8")
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    env = {
        "AUDIT_PATH": str(audit),
        "OUT_DIR": str(tmp_path / "out"),
        "AUTHOR_STDERR": str(tmp_path / "author-stderr.log"),
        "ARBITER_STDERR": str(tmp_path / "arbiter-stderr.log"),
        "GATE_HUB_DIR": str(gate_hub),
        "REPOSITORY": "zlxlabs/gate",
        "PR_NUMBER": "3034",
        "PR_AUTHOR": "alice",
        "CHECKOUT_HEAD": HEAD,
        "AGENT_REPLIES_STATUS": str(tmp_path / "agent-replies.env"),
        "GITHUB_OUTPUT": str(output),
        "PATH": _failing_gh(tmp_path) if fail_gh else _fake_gh(tmp_path, comments),
        "PRIOR_ROUNDS": prior_rounds,
    }
    result = _bash(_step(_job(), LEGS)["run"], env, tmp_path)
    assert result.returncode == 0, result.stderr
    outputs = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()
    )
    calls_made = calls.read_text(encoding="utf-8").split() if calls.exists() else []
    return outputs, calls_made, env, received


def _failing_gh(tmp_path: Path) -> str:
    """PATH entry whose ``gh`` fails, so extract-agent-replies gets no comments."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    gh.chmod(0o755)
    return f"{bin_dir}:{os.environ['PATH']}"


def _arbiter_argv(received: Path) -> list[str]:
    return json.loads((received.parent / "arbiter-argv.json").read_text(encoding="utf-8"))


def test_legs_step_uses_the_agent_comment_and_skips_the_builtin_author(tmp_path):
    payload = {"schema": "author-replies/v1", "head": HEAD, "replies": [dict(AUTHOR_REPLY)]}
    outputs, calls, env, received = _run_legs(tmp_path, [_comment(payload)])
    # The paid simulated author never runs; the agent's own replies go to the arbiter.
    assert calls == ["review-arbiter"]
    assert outputs["author_exit"] == "0"
    assert outputs["author_source"] == "agent_comment"
    assert "--author-replies" in _arbiter_argv(received)
    assert json.loads(received.read_text(encoding="utf-8")) == payload
    assert Path(outputs["arbiter_path"]).is_file()


def test_legs_step_runs_independent_verify_without_a_trusted_comment(tmp_path):
    """No real author reply (gate-hub#3110): no simulated author leg, and the
    arbiter runs without --author-replies (independent per-finding verify)."""
    outputs, calls, env, received = _run_legs(tmp_path, [_comment(
        {"schema": "author-replies/v1", "head": HEAD, "replies": [dict(AUTHOR_REPLY)]},
        association="CONTRIBUTOR")])
    assert calls == ["review-arbiter"]
    assert "review-reply-author" not in calls
    assert outputs["author_exit"] == ""
    assert outputs["author_source"] == "independent_verify"
    assert "--author-replies" not in _arbiter_argv(received)
    assert received.read_text(encoding="utf-8") == ""
    assert Path(outputs["arbiter_path"]).is_file()


def test_legs_step_fetch_failure_publishes_fetch_failed_but_still_runs_arbiter(tmp_path):
    """Fetch failure (status=error) is not a miss: the arbiter still runs for
    the audit trail, but author_source=fetch_failed publishes a release_mode
    outside the aggregator's legal set, so nothing releases."""
    outputs, calls, _env, received = _run_legs(tmp_path, [], fail_gh=True)
    assert calls == ["review-arbiter"]
    assert outputs["author_source"] == "fetch_failed"
    assert outputs["author_exit"] == ""
    assert outputs["arbiter_exit"] == "0"
    assert "--author-replies" not in _arbiter_argv(received)
    assert Path(outputs["arbiter_path"]).is_file()
    run = _step(_job(), LEGS)["run"]
    assert 'author_source=fetch_failed' in run
    assert '"error"' in run


def test_legs_step_forwards_the_resolved_prior_rounds_not_a_literal():
    """--prior-rounds is this PR's resolved eligible-round count, never a hardcoded 0."""
    legs = _step(_job(), LEGS)
    invocations = [
        line for line in _bash_lines(legs["run"])
        if "review-arbiter" in line and "--primary-audit" in line
    ]
    # One invocation per branch (reply mode and independent-verify mode);
    # both must forward the resolved count, never a literal.
    assert len(invocations) == 2, invocations
    for invocation in invocations:
        argv = shlex.split(invocation)
        assert argv[argv.index("--prior-rounds") + 1] == "$PRIOR_ROUNDS"
    assert legs["env"]["PRIOR_ROUNDS"] == (
        "${{ steps.enforce_prior_rounds.outputs.prior_rounds }}"
    )
    resolver = _step(_job(), "Resolve prior eligible primary rounds")
    assert resolver["id"] == "enforce_prior_rounds"
    assert resolver["if"] == "steps.enforce_preflight.outputs.status == 'ok'"
    assert "_load_pr_convergence_history" in resolver["run"]
    assert "_eligible_primary_round" in resolver["run"]
    assert "GATE-ARBITER-PRIOR-ROUNDS-DEGRADED:" in resolver["run"]
    # The aggregator the resolver imports is part of the job's sparse checkout.
    checkout = _step(_job(), "Checkout gate tools for reply arbiter enforce")
    assert ".github/actions/gate-aggregator" in checkout["env"]["GATE_CHECKOUT_SPARSE"]


def _bash_lines(run: str) -> list[str]:
    return re.sub(r"\\\n\s*", " ", run).splitlines()


def test_prior_rounds_resolver_degrades_loudly_and_passes_a_real_count(tmp_path):
    """The resolver step prints the history count, and a broken history is a logged 0."""
    _sparse_scripts(tmp_path)
    aggregator = tmp_path / "_gate-silo-src" / ".github" / "actions" / "gate-aggregator"
    aggregator.mkdir(parents=True)
    (aggregator / "aggregate.py").write_text(
        "def _load_pr_convergence_history(**_kwargs):\n"
        "    class History:\n"
        "        rows = [\n"
        "            {'_eligible_primary_round': True, 'run_id': 11},\n"
        "            {'_eligible_primary_round': True, 'run_id': 22},\n"
        "            {'_eligible_primary_round': False, 'run_id': 33},\n"
        "            {'_eligible_primary_round': True, 'run_id': 99},\n"
        "        ]\n"
        "    return 'available', (), History()\n",
        encoding="utf-8",
    )
    resolver = _step(_job(), "Resolve prior eligible primary rounds")
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    env = {
        "REPOSITORY": "zlxlabs/gate", "REPOSITORY_ID": "1", "PR_NUMBER": "7",
        "RUN_ID": "99", "GITHUB_OUTPUT": str(output),
    }
    result = _bash(resolver["run"], env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "GATE-ARBITER-PRIOR-ROUNDS-DEGRADED:" not in result.stderr
    assert "prior_rounds=2" in output.read_text(encoding="utf-8")

    (aggregator / "aggregate.py").write_text(
        "def _load_pr_convergence_history(**_kwargs):\n"
        "    return 'history_unavailable', (), None\n",
        encoding="utf-8",
    )
    output.write_text("", encoding="utf-8")
    result = _bash(resolver["run"], env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert "GATE-ARBITER-PRIOR-ROUNDS-DEGRADED:" in result.stderr
    assert "prior_rounds=0" in output.read_text(encoding="utf-8")


def test_legs_step_passes_the_nonzero_prior_rounds_to_the_arbiter(tmp_path):
    """The value the legs step forwards is exactly what the arbiter receives."""
    outputs, calls, _env, received = _run_legs(tmp_path, [_comment({
        "schema": "author-replies/v1", "head": HEAD, "replies": [dict(AUTHOR_REPLY)],
    })], prior_rounds="3")
    assert calls == ["review-arbiter"]
    assert received.parent.joinpath("prior-rounds.txt").read_text(encoding="utf-8") == "3"
    assert outputs["arbiter_exit"] == "0"


def test_legs_step_asks_for_agent_replies_before_the_arbiter_without_a_simulated_author():
    run = _step(_job(), LEGS)["run"]
    assert "extract-agent-replies" in run
    assert '--pr-author "$PR_AUTHOR"' in run
    assert run.index("extract-agent-replies") < run.index("review-arbiter")
    # gate-hub#3110: the enforce job never runs the builtin simulated author.
    assert "review-reply-author" not in run
    assert "independent_verify" in run
    env = _step(_job(), LEGS)["env"]
    for key, value in (
        ("REPOSITORY", "${{ github.repository }}"),
        ("PR_NUMBER", "${{ github.event.pull_request.number }}"),
        ("PR_AUTHOR", "${{ github.event.pull_request.user.login }}"),
        ("CHECKOUT_HEAD", "${{ github.event.pull_request.head.sha }}"),
    ):
        assert env[key] == value


def test_record_step_consumes_the_author_source_output():
    record = _step(_job(), "Build reply arbiter enforce record")
    assert record["env"]["AUTHOR_SOURCE"] == "${{ steps.enforce_legs.outputs.author_source }}"
    assert '--author-source "${AUTHOR_SOURCE:-independent_verify}"' in record["run"]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()


def test_scope_step_makes_candidate_merge_commit_descend_from_head(tmp_path):
    """A depth-1 merge checkout hides parents in .git/shallow.

    Fetching head/base at --depth=1 still leaves ``merge-base --is-ancestor
    <head> HEAD`` failing, which is the entry error ``candidate commit must
    descend from the selected PR remote head``. The scope step must repair
    that lineage, and must fail with SCOPE-MISSING lineage when HEAD does not
    descend from the audited head.
    """
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "config", "user.email", "t@e")
    _git(origin, "config", "user.name", "t")
    _git(origin, "config", "uploadpack.allowReachableSHA1InWant", "true")
    (origin / "f").write_text("base\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "base")
    base = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "-b", "pr")
    (origin / "f").write_text("head\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "head")
    head = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "-b", "side")
    (origin / "g").write_text("other\n", encoding="utf-8")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-qm", "other")
    other = _git(origin, "rev-parse", "HEAD")
    _git(origin, "checkout", "-q", "main")
    _git(origin, "merge", "-q", "--no-ff", "pr", "-m", "merge")
    merge = _git(origin, "rev-parse", "HEAD")
    assert subprocess.run(
        ["git", "merge-base", "--is-ancestor", head, merge], cwd=origin,
    ).returncode == 0
    sample = json.loads(LIVE_AUDIT_SAMPLE.read_bytes())

    def run_scope(name: str, audit: dict) -> tuple[subprocess.CompletedProcess, Path]:
        workspace = tmp_path / name
        subprocess.run(
            ["git", "clone", "-q", "--depth", "1", "--no-local", str(origin), str(workspace)],
            check=True, capture_output=True, text=True,
        )
        assert _git(workspace, "rev-parse", "HEAD") == merge
        assert _git(workspace, "rev-parse", "--is-shallow-repository") == "true"
        scripts = workspace / "_gate-silo-src" / "scripts"
        scripts.parent.mkdir(parents=True)
        scripts.symlink_to(REPO_ROOT / "scripts")
        audit_path = workspace / "audit.json"
        audit_path.write_text(json.dumps(audit), encoding="utf-8")
        runner_temp = workspace / "runner-temp"
        runner_temp.mkdir()
        output = workspace / "github_output"
        output.write_text("", encoding="utf-8")
        scope = _step(_job(), "Materialize review scope commits")
        result = _bash(_substitute(scope["run"]), {
            "AUDIT_PATH": str(audit_path),
            "RUNNER_TEMP": str(runner_temp),
            "GITHUB_OUTPUT": str(output),
            "GATE_HUB_GIT_MIRROR_DIR": "",
        }, workspace)
        return result, output

    good = {**sample, "head_sha": head, "base_sha": base, "merge_base_sha": base,
            "candidate_commit_sha": merge}
    bad = {**sample, "head_sha": other, "base_sha": base, "merge_base_sha": base,
           "candidate_commit_sha": merge}
    result, output = run_scope(f"ok-{JOB}", good)
    assert result.returncode == 0, result.stderr
    assert "SCOPE-READY" in result.stdout
    assert output.read_text(encoding="utf-8") == ""
    lineage = subprocess.run(
        ["git", "merge-base", "--is-ancestor", head, "HEAD"], cwd=tmp_path / f"ok-{JOB}",
    )
    assert lineage.returncode == 0, result.stderr
    result, output = run_scope(f"bad-{JOB}", bad)
    assert result.returncode != 0
    assert "REPLY-ARBITER-ENFORCE-SCOPE-MISSING lineage" in result.stderr
    assert "scope_status=scope_prepare_failed" in output.read_text(encoding="utf-8")
