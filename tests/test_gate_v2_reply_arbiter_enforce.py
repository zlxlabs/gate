"""Contract tests for gate-v2.yml's ``reply_arbiter_enforce`` job (#2649 card D2).

The job runs the reply-arbiter enforcement path, publishes the arbiter
artifact (gzip+base64) for the required gate to consume, and stays off unless
the tier switch is the literal ``1``.
"""
from __future__ import annotations

import base64
import gzip
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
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
        "needs": {"primary": {"result": "failure"}},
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
    """The enforce ``if``: a failed primary and one tier disjunction."""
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
    assert disjunctions == 1, disjunctions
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
            "inputs.tier": tier, f"vars.{variable}": "1", "needs.primary.result": "success",
        })) is False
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


def test_enforce_budget_and_gate_release_wiring():
    job = _job()
    legs = _step(job, "Run independent arbiter")
    timeout = job["timeout-minutes"]
    assert type(timeout) is int
    leg_budget_s = int(legs["env"]["REVIEW_GATE_TIMEOUT_S"])
    assert timeout == 35 and leg_budget_s == 900
    publish = _step(job, "Publish arbiter release to job output")
    assert publish["id"] == "publish-release-output"
    assert "arbiter_exit == '0'" in publish["if"]
    assert job["outputs"]["release_b64"].endswith("outputs.release_b64 }}")
    assert job["outputs"]["release_mode"] == "${{ steps.publish-release-output.outputs.release_mode }}"
    assert set(job["outputs"]) == {"release_b64", "release_mode"}
    assert publish["env"]["AUTHOR_SOURCE"] == "${{ steps.enforce_legs.outputs.author_source }}"
    assert 'echo "release_mode=${AUTHOR_SOURCE:-}"' in publish["run"]
    gate = _raw()["jobs"]["gate"]
    assert gate["needs"] == ["quality", "preflight", "primary", "classify_pr_paths", JOB]
    aggregate = next(
        step for step in gate["steps"] if step.get("name") == "Aggregate required verdict"
    )
    assert aggregate["env"]["ARBITER_RELEASE_B64"] == (
        "${{ needs.reply_arbiter_enforce.outputs.release_b64 }}"
    )
    assert "ARBITER_RELEASE_ATTEMPT" not in aggregate["env"]
    assert aggregate["env"]["ARBITER_RELEASE_MODE"] == (
        "${{ needs.reply_arbiter_enforce.outputs.release_mode }}"
    )
    assert "--arbiter-release-b64" in aggregate["run"]
    assert "--arbiter-release-attempt" not in aggregate["run"]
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


@pytest.mark.parametrize("failed_tier", [None, "d30", "archive"])
def test_enforce_record_upload_invokes_both_tiers_or_fails_loud(tmp_path, failed_tier):
    _sparse_scripts(tmp_path)
    job = _job()
    record = _step(job, "Build reply arbiter enforce record")
    record_path = tmp_path / "out" / "reply-arbiter-enforce-record.json"
    built = _bash(record["run"], {
        "AUDIT_PATH": str(LIVE_AUDIT_SAMPLE), "AUDIT_ATTEMPT": "1", "PREFLIGHT_STATUS": "ok",
        "CHECKOUT_HEAD": "c" * 40, "REPOSITORY": "zlxlabs/gate", "PR_NUMBER": "513",
        "RUN_ID": "38216552886", "RUN_ATTEMPT": "1", "ARBITER_EXIT": "2",
        "RECORD_PATH": str(record_path), "GITHUB_STEP_SUMMARY": str(tmp_path / "summary"),
    }, tmp_path)
    assert built.returncode == 0, built.stderr
    assert json.loads(record_path.read_bytes())["schema"] == "reply-arbiter-enforce/v1"
    argv_log = tmp_path / "argv.jsonl"
    silo_exec = tmp_path / "silo-exec"
    silo_exec.write_text(
        f"#!{sys.executable}\nimport json, sys\n"
        "args = sys.argv[1:]\n"
        f"with open({str(argv_log)!r}, 'a') as log:\n"
        "    log.write(json.dumps(args) + '\\n')\n"
        f"sys.exit(1 if args[args.index('--tier') + 1] == {failed_tier!r} else 0)\n"
    )
    silo_exec.chmod(0o755)
    upload = _step(job, "Upload reply arbiter enforce record")
    env = {key: _substitute(upload["env"][key]) for key in ("ARTIFACT_NAME", "REPOSITORY_ID")}
    result = _bash(upload["run"], {**env, "SILO_EXEC": str(silo_exec), "RECORD_PATH": str(record_path)}, tmp_path)
    name = f"reply-arbiter-enforce-v1-1011924119-513-{'c' * 40}-38216552886-1"
    tiers = ["d30"] if failed_tier == "d30" else ["d30", "archive"]
    assert [json.loads(line) for line in argv_log.read_text().splitlines()] == [
        ["put", "--tier", tier, "--repo-id", "1011924119", "--name", name, "--file", str(record_path)]
        for tier in tiers
    ]
    assert result.returncode == (1 if failed_tier else 0), (result.stdout, result.stderr)
    if failed_tier:
        suffix = f"1011924119/{name}/{record_path.name}"
        assert result.stdout.splitlines() == [
            f"::warning::GATE-ARCHIVE-DEFERRED kind=reply-arbiter-enforce-record key={failed_tier}/{suffix} reason=upload_failed"
        ]
        fail = _step(job, "Fail reply arbiter enforce when record upload failed")
        assert upload["id"] == "enforce_upload" and upload["continue-on-error"] is True
        assert fail["if"] == "${{ always() && steps.enforce_upload.outcome == 'failure' }}"
        flagged = _bash(fail["run"], env, tmp_path)
        assert flagged.returncode == 1
        assert f"REPLY-ARBITER-ENFORCE-RECORD-UPLOAD-FAILED key=d30/{suffix}" in flagged.stdout
    else:
        assert "GATE-ARCHIVE-DEFERRED" not in result.stdout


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
        "AUTHOR_SOURCE": "independent_verify",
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
    assert published["release_mode"] == "independent_verify"
    assert set(published) == {"release_b64", "release_mode"}

    missing = tmp_path / "absent.json"
    output.write_text("", encoding="utf-8")
    env["ARBITER_PATH"] = str(missing)
    result = _bash(run, env, tmp_path)
    assert result.returncode == 0, result.stderr
    assert output.read_text(encoding="utf-8") == ""
    assert "artifact_missing" in summary.read_text(encoding="utf-8")


def test_independent_mode_release_is_published_on_arbiter_success(tmp_path):
    """The successful arbiter step alone is sufficient to publish a release."""
    publish = _step(_job(), "Publish arbiter release to job output")
    assert publish["if"] == (
        "always() && steps.enforce_preflight.outputs.status == 'ok'"
        " && steps.enforce_legs.outputs.arbiter_exit == '0'"
    )
    assert "author_exit" not in publish["if"]
    outputs, argv = _run_arbiter(tmp_path, exit_code=0)
    assert argv == ["--primary-audit", str(tmp_path / "primary-review-audit.json"),
                    "--out", outputs["arbiter_path"], "--prior-rounds", "0"]
    assert all(step.get("id") != "enforce_prior_rounds" for step in _job()["steps"])
    assert outputs["author_source"] == "independent_verify"
    assert "author_exit" not in outputs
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
    assert published["release_mode"] == "independent_verify"
    assert gzip.decompress(base64.b64decode(published["release_b64"])) == artifact.read_bytes()


def test_oversized_arbiter_payload_emits_no_release(tmp_path):
    arbiter_path = tmp_path / "arbiter.json"
    arbiter_path.write_bytes(b'{"schema":"arbiter-audit/v1","decisions":[]}\n')
    output = tmp_path / "github-output"
    output.touch()
    summary = tmp_path / "summary.md"
    publish = _step(_job(), "Publish arbiter release to job output")
    result = _bash(publish["run"].replace("${{ github.run_attempt }}", "1"), {
        "ARBITER_PATH": str(arbiter_path), "AUTHOR_SOURCE": "independent_verify",
        "MAX_PAYLOAD_CHARS": "1", "GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary),
    }, tmp_path)
    assert result.returncode == 0, result.stderr
    assert output.read_bytes() == b""
    assert "reason=payload_over_limit" in summary.read_text(encoding="utf-8")


def test_quality_runs_independently_and_skipped_quality_fails_closed():
    """gate#619: quality never depends on primary/review_clearance and skipped quality fails closed."""
    from test_gate_aggregator import AGG, _base_kwargs, _valid_primary_record

    quality = _raw()["jobs"]["quality"]
    assert quality["needs"] == ["classify_pr_paths", "preflight"]
    assert "primary" not in quality["if"]
    assert "review_clearance" not in quality["if"]
    outcome = AGG.evaluate(**_base_kwargs(
        quality_result="skipped", primary_result="failure",
        audit=_valid_primary_record(verdict="fail"),
    ))
    assert outcome.ok is False
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == (
        "ci_failure", "quality_skipped", "fail",
    )
    assert not any("integration_error" in problem for problem in outcome.problems)


def test_entry_failure_record_keeps_the_job_green(tmp_path):
    """A non-zero arbiter entry becomes a record without failing the job."""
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
         "--arbiter-exit", "2", "--summary-path", str(summary)],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["schema"] == "reply-arbiter-enforce/v1"
    assert record["reason"] == "entry_failed"
    assert record["entry_failures"] == {"arbiter": {"code": "arbiter_entry_failed", "exit": 2}}
    assert "arbiter:arbiter_entry_failed" in summary.read_text(encoding="utf-8")


def _run_arbiter(tmp_path: Path, *, exit_code: int) -> tuple[dict, list[str]]:
    review = tmp_path / "gate-hub" / "scripts" / "review"
    review.mkdir(parents=True)
    invocations_path = tmp_path / "review-invocations.jsonl"
    log_invocation = (
        "import json, pathlib, sys\n"
        "argv = sys.argv[1:]\n"
        f"with open({str(invocations_path)!r}, 'a', encoding='utf-8') as log:\n"
        "    log.write(json.dumps(sys.argv) + '\\n')\n"
    )
    (review / "review-reply-author").write_text(log_invocation, encoding="utf-8")
    arbiter_artifact = json.dumps({"schema": "arbiter-audit/v1", "decisions": []})
    arbiter = review / "review-arbiter"
    arbiter.write_text(
        log_invocation
        + f"pathlib.Path(argv[argv.index('--out') + 1]).write_text({arbiter_artifact!r})\n"
        + f"sys.exit({exit_code})\n",
        encoding="utf-8",
    )
    audit = tmp_path / "primary-review-audit.json"
    audit.write_text("{}", encoding="utf-8")
    output = tmp_path / "github_output"
    result = _bash(_step(_job(), "Run independent arbiter")["run"], {
        "AUDIT_PATH": str(audit), "OUT_DIR": str(tmp_path / "out"),
        "ARBITER_STDERR": str(tmp_path / "arbiter-stderr.log"),
        "GATE_HUB_DIR": str(tmp_path / "gate-hub"), "GITHUB_OUTPUT": str(output),
    }, tmp_path)
    assert result.returncode == 0, result.stderr
    outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    invocations = [json.loads(line) for line in invocations_path.read_text(encoding="utf-8").splitlines()]
    assert [argv[0] for argv in invocations] == [str(arbiter)]
    return outputs, invocations[0][1:]


def test_arbiter_step_preserves_failed_exit_and_discards_partial_artifact(tmp_path):
    outputs, _ = _run_arbiter(tmp_path, exit_code=2)
    assert outputs["arbiter_exit"] == "2"
    assert not Path(outputs["arbiter_path"]).exists()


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


ENFORCE_SCRIPT = REPO_ROOT / "scripts" / "reply_arbiter_enforce.py"


def _write_enforce_audit(
    tmp_path: Path, findings: list, *, head: str = "a" * 40,
    blocking_matrix: object = ...,
) -> Path:
    payload: dict = {
        "head_sha": head,
        "base_sha": "b" * 40,
        "merge_base_sha": "b" * 40,
        "repository": "zlxlabs/VideoTranscriptAPI",
        "result": {"findings": findings},
    }
    if blocking_matrix is not ...:
        payload["blocking_matrix"] = blocking_matrix
    audit = tmp_path / "audit.json"
    audit.write_text(json.dumps(payload), encoding="utf-8")
    return audit


def _run_preflight_cli(tmp_path: Path, audit: Path, *, head: str = "a" * 40) -> tuple[dict[str, str], str]:
    out = tmp_path / "preflight.env"
    proc = subprocess.run(
        [sys.executable, str(ENFORCE_SCRIPT), "preflight",
         "--audit", str(audit), "--head", head, "--out", str(out)],
        capture_output=True, text=True, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    kv = dict(line.split("=", 1) for line in out.read_text(encoding="utf-8").splitlines())
    return kv, proc.stdout


def _run_record_cli(
    tmp_path: Path, audit: Path, *, status: str = "ok", head: str = "a" * 40,
    decisions: list[dict] | None = None,
) -> tuple[dict, str, str]:
    record_path = tmp_path / "out" / "record.json"
    summary_path = tmp_path / "summary.md"
    cmd = [
        sys.executable, str(ENFORCE_SCRIPT), "record",
        "--out", str(record_path), "--audit", str(audit), "--audit-attempt", "1",
        "--head", head, "--repository", "zlxlabs/VideoTranscriptAPI",
        "--pr", "628", "--run-id", "53250116674", "--run-attempt", "1",
        "--status", status, "--summary-path", str(summary_path),
    ]
    if decisions is not None:
        arbiter = tmp_path / "arbiter.json"
        arbiter.write_text(json.dumps({"schema": "arbiter-audit/v1", "decisions": decisions}), encoding="utf-8")
        cmd += ["--arbiter", str(arbiter), "--arbiter-exit", "0"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    record = json.loads(record_path.read_text(encoding="utf-8"))
    return record, summary_path.read_text(encoding="utf-8"), proc.stdout


def test_preflight_and_record_handle_pure_block_audit(tmp_path):
    """Reproduce VideoTranscriptAPI#628: single saas/major/correctness/inferred/block finding."""
    audit = _write_enforce_audit(
        tmp_path,
        [{
            "id": "f-block-1", "tier": "saas", "severity": "major",
            "category": "correctness", "confidence": "inferred", "gate_action": "block",
        }],
        blocking_matrix={"version": 1, "tier": "saas"},
    )
    kv, preflight_stdout = _run_preflight_cli(tmp_path, audit)
    assert (kv["status"], kv["must_respond"], kv["block"]) == ("ok", "0", "1")
    assert "must_respond=0 block=1" in preflight_stdout

    record, summary, record_stdout = _run_record_cli(
        tmp_path, audit,
        decisions=[{
            "finding_id": "f-block-1", "decision": "overturn",
            "producer_family": "codex", "arbiter_family": "claude",
        }],
    )
    assert record["counts"]["must_respond"] == 0
    assert record["counts"]["block"] == 1
    assert record["counts"]["released"] == 1
    assert list(record["counts"].keys())[:2] == ["must_respond", "block"]
    assert record["must_respond_ids"] == []
    assert record["block_ids"] == ["f-block-1"]
    assert [(e["finding_id"], e["gate_action"], e["arbiter_decision"]) for e in record["entries"]] == [
        ("f-block-1", "block", "overturn"),
    ]
    assert "must_respond=0 block=1" in summary
    assert "released=1" in summary
    assert "REPLY-ARBITER-ENFORCE-RECORD" in record_stdout
    assert "must_respond=0 block=1" in record_stdout


def test_preflight_and_record_preserve_mixed_must_respond_and_block(tmp_path):
    """Mixed audit keeps original audit order and separates must_respond/block ids and counts."""
    audit = _write_enforce_audit(
        tmp_path,
        [
            {"id": "f-b1", "gate_action": "block"},
            {"id": "f-c1", "gate_action": "comment"},
            {"id": "f-m1", "gate_action": "must_respond"},
        ],
        blocking_matrix={"version": 1, "tier": "internal"},
    )
    kv, _ = _run_preflight_cli(tmp_path, audit)
    assert (kv["status"], kv["must_respond"], kv["block"]) == ("ok", "1", "1")

    record, summary, _ = _run_record_cli(
        tmp_path, audit,
        decisions=[
            {"finding_id": "f-b1", "decision": "overturn"},
            {"finding_id": "f-m1", "decision": "uphold"},
        ],
    )
    assert record["must_respond_ids"] == ["f-m1"]
    assert record["block_ids"] == ["f-b1"]
    assert record["counts"]["must_respond"] == 1
    assert record["counts"]["block"] == 1
    assert record["counts"]["released"] == 1
    assert record["counts"]["uphold"] == 1
    assert [(e["finding_id"], e["gate_action"], e["arbiter_decision"]) for e in record["entries"]] == [
        ("f-b1", "block", "overturn"),
        ("f-m1", "must_respond", "uphold"),
    ]
    assert "must_respond=1 block=1" in summary


@pytest.mark.parametrize("findings", [[], [{"id": "c1", "gate_action": "comment"}]])
def test_preflight_returns_no_must_respond_without_arbitrable_findings(tmp_path, findings):
    audit = _write_enforce_audit(tmp_path, findings, blocking_matrix={"version": 1, "tier": "personal"})
    kv, _ = _run_preflight_cli(tmp_path, audit)
    assert (kv["status"], kv["must_respond"], kv["block"]) == ("no_must_respond", "0", "0")


@pytest.mark.parametrize("bad_matrix", [
    {"version": 2, "tier": "saas"},
    {"version": True, "tier": "saas"},
    {"version": 1, "tier": "unknown"},
    {"version": 1, "tier": ["saas"]},
    None,
    [],
    "saas",
])
def test_preflight_fails_closed_on_invalid_blocking_matrix(tmp_path, bad_matrix):
    audit = _write_enforce_audit(
        tmp_path,
        [{"id": "f-b1", "gate_action": "block"}, {"id": "f-m1", "gate_action": "must_respond"}],
        blocking_matrix=bad_matrix,
    )
    kv, _ = _run_preflight_cli(tmp_path, audit)
    assert (kv["status"], kv["must_respond"], kv["block"]) == ("no_must_respond", "0", "0")


def test_preflight_ignores_malformed_findings_and_keeps_missing_matrix_compat(tmp_path):
    audit = _write_enforce_audit(
        tmp_path,
        [
            {"id": "", "gate_action": "block"},
            {"id": None, "gate_action": "must_respond"},
            {"id": "f-bad-1", "gate_action": ["block"]},
            {"id": "f-bad-2", "gate_action": {"action": "block"}},
            {"id": "f-bad-3", "gate_action": None},
            "not-a-dict",
            {"id": "f-ok-block", "gate_action": "block"},
        ],
    )
    kv, _ = _run_preflight_cli(tmp_path, audit)
    assert (kv["status"], kv["must_respond"], kv["block"]) == ("ok", "0", "1")


@pytest.mark.parametrize("finding,decision,expected_counter", [
    ({"id": "sec-1", "category": "security", "severity": "major", "gate_action": "block"}, "uphold", "uphold"),
    ({"id": "blk-1", "category": "correctness", "severity": "blocker", "gate_action": "block"}, "undetermined", "undetermined"),
])
def test_protected_block_findings_still_run_and_record_arbiter_decision(tmp_path, finding, decision, expected_counter):
    audit = _write_enforce_audit(tmp_path, [finding], blocking_matrix={"version": 1, "tier": "saas"})
    kv, _ = _run_preflight_cli(tmp_path, audit)
    assert (kv["status"], kv["must_respond"], kv["block"]) == ("ok", "0", "1")

    record, _, _ = _run_record_cli(
        tmp_path, audit,
        decisions=[{"finding_id": finding["id"], "decision": decision, "reason": "protected"}],
    )
    assert record["block_ids"] == [finding["id"]]
    assert record["must_respond_ids"] == []
    assert record["counts"][expected_counter] == 1
    assert record["counts"]["released"] == 0
    assert record["entries"][0]["gate_action"] == "block"
    assert record["entries"][0]["arbiter_decision"] == decision


@pytest.mark.parametrize("status", ["head_mismatch", "scope_prepare_failed"])
def test_non_ok_record_reports_must_respond_and_block_ids_and_counts(tmp_path, status):
    audit = _write_enforce_audit(
        tmp_path,
        [
            {"id": "f-m1", "gate_action": "must_respond"},
            {"id": "f-b1", "gate_action": "block"},
            {"id": "f-b2", "gate_action": "block"},
        ],
        blocking_matrix={"version": 1, "tier": "saas"},
    )
    if status == "head_mismatch":
        kv, _ = _run_preflight_cli(tmp_path, audit, head="d" * 40)
        assert (kv["status"], kv["must_respond"], kv["block"]) == ("head_mismatch", "1", "2")
    record, summary, _ = _run_record_cli(
        tmp_path, audit, status=status, head="d" * 40 if status == "head_mismatch" else "a" * 40,
    )
    assert record["reason"] == status
    assert record["entries"] == []
    assert record["must_respond_ids"] == ["f-m1"]
    assert record["block_ids"] == ["f-b1", "f-b2"]
    assert record["counts"]["must_respond"] == 1
    assert record["counts"]["block"] == 2
    assert "must_respond=1 block=2" in summary


def test_workflow_preflight_and_record_steps_accept_block_audit(tmp_path):
    """Cross-step boundary: gate-v2.yml's real preflight/record steps consume block outputs."""
    _sparse_scripts(tmp_path)
    audit = _write_enforce_audit(
        tmp_path,
        [{"id": "f-block-1", "gate_action": "block"}],
        blocking_matrix={"version": 1, "tier": "saas"},
    )
    payload_gz_b64 = base64.b64encode(gzip.compress(audit.read_bytes())).decode("ascii")
    gh_out = tmp_path / "github_output"
    gh_out.write_text("", encoding="utf-8")
    preflight_step = _step(_job(), "Decode canonical primary audit and preflight")
    res = _bash(preflight_step["run"], {
        "AUDIT_PAYLOAD_GZ_B64": payload_gz_b64,
        "AUDIT_PATH": str(tmp_path / "primary-review-audit.json"),
        "CHECKOUT_HEAD": "a" * 40,
        "PREFLIGHT_OUT": str(tmp_path / "preflight.env"),
        "GITHUB_OUTPUT": str(gh_out),
    }, tmp_path)
    assert res.returncode == 0, res.stderr
    outputs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert (outputs["status"], outputs["must_respond"], outputs["block"]) == ("ok", "0", "1")

    record_path = tmp_path / "out" / "reply-arbiter-enforce-record.json"
    summary_path = tmp_path / "summary.md"
    record_step = _step(_job(), "Build reply arbiter enforce record")
    built = _bash(record_step["run"], {
        "AUDIT_PATH": str(tmp_path / "primary-review-audit.json"),
        "AUDIT_ATTEMPT": "1",
        "PREFLIGHT_STATUS": outputs["status"],
        "CHECKOUT_HEAD": "a" * 40,
        "REPOSITORY": "zlxlabs/VideoTranscriptAPI",
        "PR_NUMBER": "628",
        "RUN_ID": "53250116674",
        "RUN_ATTEMPT": "1",
        "ARBITER_EXIT": "",
        "RECORD_PATH": str(record_path),
        "GITHUB_STEP_SUMMARY": str(summary_path),
    }, tmp_path)
    assert built.returncode == 0, built.stderr
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["schema"] == "reply-arbiter-enforce/v1"
    assert record["must_respond_ids"] == []
    assert record["block_ids"] == ["f-block-1"]
    assert record["counts"]["must_respond"] == 0
    assert record["counts"]["block"] == 1
    assert "must_respond=0 block=1" in summary_path.read_text(encoding="utf-8")
    assert "must_respond=0 block=1" in built.stdout
