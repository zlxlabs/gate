"""Contract + cross-boundary tests for gate-v2.yml's non-required ``sol_async`` job.

Design docs/designs/261206-sol-async-comment.md card 3 (gate repo). The job runs the
gate-hub producer ``scripts/review/sol_async_entry.py`` after a green primary, then
uploads the ``sol-async-v1`` audit record to Silo and publishes ONE PR comment.

What is locked here:

* the ``if`` predicate, evaluated against real scenarios (primary fail/skip, switch
  ``1``/missing/other, fork PR) — the job must not even start in those;
* ``sol_async`` is absent from every other job's ``needs`` and from the gate/ledger
  conclusion path, so a red or skipped async job can neither redden nor green a PR;
* per-PR concurrency with ``cancel-in-progress`` and a group of its own;
* the entry step uses primary's GitHub token source and no Silo/AWS credentials
  (the model subprocess only gets gate-hub's existing ``REPLAY_ENV_ALLOWLIST``);
* the entry argv matches the real producer's CLI (``tests/fixtures/sol_async/entry_cli.json``,
  transcribed from gate-hub at a pinned commit) and the job consumes exactly the
  producer's artifact filenames;
* the Silo key is the shared ``d30`` contract literal, computed through the real
  ``scripts/silo_store.build_key``;
* the verdict channel round-trips byte-exact: primary's real publish run block
  produces the payload, this job's real decode run block consumes it.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from pathlib import Path

import yaml

from scripts import silo_store

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "sol_async"
ENTRY_CLI = json.loads((FIXTURES / "entry_cli.json").read_text(encoding="utf-8"))
JOB = "sol_async"
CREDENTIAL_KEY = re.compile(r"^(GITHUB_TOKEN|SILO_|AWS_)")

# Concrete values for the workflow expressions the sol_async steps interpolate.
GHA_VALUES = {
    "${{ github.repository_id }}": "1011924119",
    "${{ github.event.pull_request.number }}": "513",
    "${{ github.event.pull_request.head.sha }}": "c" * 40,
    "${{ github.run_id }}": "38216552886",
    "${{ github.run_attempt }}": "1",
    "${{ runner.temp }}": "/runner/_temp",
    "${{ github.workspace }}": "/workspace",
}


def _raw() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _job() -> dict:
    return _raw()["jobs"][JOB]


def _step(job: dict, name: str) -> dict:
    return next(step for step in job["steps"] if step.get("name") == name)


def _joined(run: str) -> list[str]:
    """Run-block lines with shell line continuations folded away."""
    return re.sub(r"\\\n\s*", " ", run).splitlines()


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


# ── if: predicate ───────────────────────────────────────────────────────────


def _context(**overrides) -> dict:
    context = {
        "needs": {"primary": {"result": "success"}},
        "vars": {"SOL_VERIFIER_SOFT_LANDING": "async"},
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
        if value is None:
            node.pop(parts[-1], None)
        else:
            node[parts[-1]] = value
    return context


def _resolve(path: str, context: dict):
    value = context
    for part in path.split("."):
        if not isinstance(value, dict) or part not in value:
            return None
        value = value[part]
    return value


def _evaluate(condition: str, context: dict) -> bool:
    """Evaluate the job's own ``if`` (a flat conjunction of ``path == 'literal'``)."""
    body = condition.strip()
    assert body.startswith("${{") and body.endswith("}}"), condition
    expression = body[3:-2].strip()
    assert "||" not in expression, "sol_async must not start when any conjunct is false"
    for operand in expression.split("&&"):
        if operand.strip() == "always()":
            continue
        match = re.fullmatch(
            r"\s*([A-Za-z0-9_.]+)\s*(==|!=)\s*(?:'([^']*)'|([A-Za-z0-9_.]+))\s*", operand
        )
        assert match, f"unsupported sol_async if operand: {operand!r}"
        left, operator, literal, right_path = match.groups()
        actual = _resolve(left, context)
        expected = literal if right_path is None else _resolve(right_path, context)
        if (operator == "==") != (actual == expected):
            return False
    return True


def test_sol_async_runs_only_for_a_green_primary_async_switch_and_same_repo_pr():
    condition = _job()["if"]
    assert _evaluate(condition, _context()) is True
    scenarios = {
        "primary failed": {"needs.primary.result": "failure"},
        "primary cancelled": {"needs.primary.result": "cancelled"},
        "primary skipped": {"needs.primary.result": "skipped"},
        "switch is the sync literal 1": {"vars.SOL_VERIFIER_SOFT_LANDING": "1"},
        "switch missing": {"vars.SOL_VERIFIER_SOFT_LANDING": None},
        "switch is another value": {"vars.SOL_VERIFIER_SOFT_LANDING": "ASYNC"},
        "fork pull request": {
            "github.event.pull_request.head.repo.full_name": "attacker/gate",
        },
    }
    for label, overrides in scenarios.items():
        assert _evaluate(condition, _context(**overrides)) is False, label


# ── aggregation independence ────────────────────────────────────────────────


def test_sol_async_is_not_part_of_the_gate_aggregation():
    raw = _raw()
    assert raw["jobs"][JOB]["needs"] == ["primary"]
    for name, job in raw["jobs"].items():
        needs = job.get("needs") or []
        needs = [needs] if isinstance(needs, str) else list(needs)
        if name == "sol_async_publish":
            assert needs == [JOB]
        else:
            assert JOB not in needs, name
        assert "sol_async_publish" not in needs, name
    assert raw["jobs"]["gate"]["needs"] == ["quality", "primary", "classify_pr_paths", "reply_arbiter_enforce"]
    assert raw["jobs"]["ledger"]["needs"] == ["quality", "primary", "gate", "classify_pr_paths"]
    for name in ("gate", "ledger", "quality", "primary"):
        assert JOB not in yaml.safe_dump(raw["jobs"][name], allow_unicode=True), name
    # A red async job stays visible (no job-level continue-on-error) but cannot be
    # a required check: nothing depends on it.
    assert raw["jobs"][JOB].get("continue-on-error") is None


def test_sol_async_concurrency_cancels_stale_runs_per_pr_in_its_own_group():
    raw = _raw()
    concurrency = raw["jobs"][JOB]["concurrency"]
    assert concurrency["cancel-in-progress"] is True
    group = concurrency["group"]
    assert "github.event.pull_request.number" in group
    assert "sol-async" in group
    other_groups = {
        name: job["concurrency"]["group"]
        for name, job in raw["jobs"].items()
        if name != JOB and "concurrency" in job
    }
    assert group not in other_groups.values(), other_groups


# ── credential isolation ────────────────────────────────────────────────────


def test_sol_async_entry_step_uses_primary_token_without_silo_or_aws_credentials():
    raw = _raw()
    job = raw["jobs"][JOB]
    assert not (job.get("env") or {}), "sol_async must not declare job-level env"
    entry = _step(job, "Run sol async entry")
    primary = _step(raw["jobs"]["primary"], "Run review-primary")
    assert entry["env"]["GH_TOKEN"] == primary["env"]["GH_TOKEN"]
    offenders = sorted(key for key in (entry.get("env") or {}) if CREDENTIAL_KEY.match(key))
    assert offenders == [], offenders
    run = entry["run"]
    assert "github.token" not in run and "secrets." not in run
    # Publishing and uploading have their own step-scoped credentials.
    publish_job = raw["jobs"]["sol_async_publish"]
    publish = _step(publish_job, "Publish sol async comment")
    assert publish["env"]["GH_TOKEN"] == "${{ github.token }}"
    upload = _step(job, "Upload sol async audit record")
    assert upload["env"]["AWS_ACCESS_KEY_ID"] == "${{ secrets.SILO_ACCESS_KEY }}"
    assert upload["env"]["AWS_SECRET_ACCESS_KEY"] == "${{ secrets.SILO_SECRET_KEY }}"


# ── producer argv / artifacts (cross-repo contract) ─────────────────────────


def test_sol_async_entry_argv_matches_the_gate_hub_producer_cli():
    job = _job()
    entry = _step(job, "Run sol async entry")
    invocation = next(
        line for line in _joined(entry["run"]) if ENTRY_CLI["script"] in line
    )
    tokens = shlex.split(invocation)
    assert tokens[0] == "python3"
    assert tokens[1].endswith(ENTRY_CLI["script"])
    flags = re.findall(r"--[a-z-]+", invocation)
    assert len(flags) == len(set(flags)), flags
    assert sorted(flags) == sorted(ENTRY_CLI["options"]), flags
    for option, spec in ENTRY_CLI["options"].items():
        if spec["required"]:
            assert option in flags, option

    # The job consumes exactly the producer's artifacts, and the audit path is the
    # one this job decoded from primary's job output.
    decode = _step(job, "Decode canonical primary audit for sol async")
    assert decode["env"]["AUDIT_PAYLOAD_GZ_B64"] == "${{ needs.primary.outputs.audit_json_gz_b64 }}"
    assert entry["env"]["PRIMARY_AUDIT_PATH"] == decode["env"]["AUDIT_PATH"]
    out_dir = entry["env"]["OUT_DIR"]
    verify = _step(job, "Verify sol async artifacts")
    assert verify["env"]["RECORD_PATH"] == f"{out_dir}/{ENTRY_CLI['artifacts']['record']}"
    assert verify["env"]["COMMENT_PATH"] == f"{out_dir}/{ENTRY_CLI['artifacts']['comment']}"


def test_sol_async_publishes_after_the_entry_with_the_reviewed_head():
    raw = _raw()
    job = raw["jobs"][JOB]
    publish_job = raw["jobs"]["sol_async_publish"]
    assert publish_job["needs"] == [JOB]
    assert "always()" in publish_job["if"]
    assert _evaluate(publish_job["if"], {"needs": {JOB: {"result": "failure", "outputs": {"comment_gz_b64": "payload"}}}})
    assert not _evaluate(publish_job["if"], {"needs": {JOB: {"result": "failure", "outputs": {"comment_gz_b64": ""}}}})
    encode = _step(job, "Encode sol async comment for job output")
    decode = _step(publish_job, "Decode sol async comment")
    assert job["outputs"]["comment_gz_b64"] == "${{ steps.sol_comment.outputs.comment_gz_b64 }}"
    assert encode["id"] == "sol_comment"
    assert decode["env"]["COMMENT_PAYLOAD_GZ_B64"] == "${{ needs.sol_async.outputs.comment_gz_b64 }}"
    assert decode["env"]["COMMENT_PATH"] == _step(publish_job, "Publish sol async comment")["env"]["COMMENT_PATH"]
    names = [step.get("name") for step in job["steps"]]
    assert names.index("Run sol async entry") < names.index("Upload sol async audit record")
    assert not any("actions/upload-artifact@" in step.get("uses", "") or "actions/download-artifact@" in step.get("uses", "") for j in (job, publish_job) for step in j["steps"])
    assert all(not any(key.startswith(("AWS_", "SILO_")) for key in step.get("env", {})) for step in publish_job["steps"])
    publish = _step(publish_job, "Publish sol async comment")
    invocation = next(line for line in _joined(publish["run"]) if "sol_async_publish.py" in line)
    assert re.findall(r"--[a-z-]+", invocation) == [
        "--repository", "--pr", "--head", "--comment-file",
    ]
    assert publish["env"]["HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
    assert publish["env"]["COMMENT_PATH"].endswith(ENTRY_CLI["artifacts"]["comment"])
    concurrency = publish_job["concurrency"]
    assert concurrency["cancel-in-progress"] is True
    assert "github.event.pull_request.number" in concurrency["group"]
    assert concurrency["group"] != job["concurrency"]["group"]


# ── Silo key (shared contract with the weekly card) ─────────────────────────


def test_sol_async_audit_key_matches_the_shared_d30_contract():
    job = _job()
    upload = _step(job, "Upload sol async audit record")
    assert upload["env"]["ARTIFACT_NAME"] == (
        "sol-async-v1-${{ github.repository_id }}-${{ github.event.pull_request.number }}"
        "-${{ github.event.pull_request.head.sha }}-${{ github.run_id }}-${{ github.run_attempt }}"
    )
    assert upload["continue-on-error"] is True
    invocation = next(line for line in _joined(upload["run"]) if " put " in line)
    tokens = shlex.split(invocation)
    assert tokens[1] == "put"
    options = dict(zip(tokens[2::2], tokens[3::2]))
    assert options["--tier"] == "d30"

    def env_value(option: str) -> str:
        return _substitute(upload["env"][options[option].strip("$")])

    repo_id = env_value("--repo-id")
    name = env_value("--name")
    record = Path(env_value("--file"))
    assert record.name == ENTRY_CLI["artifacts"]["record"]
    assert silo_store.build_key(options["--tier"], repo_id, name, record.name) == (
        "d30/1011924119/sol-async-v1-1011924119-513-" + "c" * 40
        + "-38216552886-1/sol-async-record.json"
    )


def test_sol_async_audit_failures_emit_the_actual_deferred_key(tmp_path):
    upload = _step(_job(), "Upload sol async audit record")
    artifact = _substitute(upload["env"]["ARTIFACT_NAME"])
    key = f"d30/1011924119/{artifact}/sol-async-record.json"
    retry = tmp_path / "gate_bounded_retry.py"
    executable = tmp_path / "silo_exec.sh"
    executable.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$CALLS"\nexit "$PUT_STATUS"\n')
    executable.chmod(0o755)
    calls = tmp_path / "calls"
    env = {
        "RUNNER_TEMP": str(tmp_path), "SILO_STORE": str(tmp_path / "silo_store.py"),
        "SILO_ENDPOINT": "http://silo", "SILO_EXEC": str(executable),
        "REPOSITORY_ID": "1011924119", "ARTIFACT_NAME": artifact,
        "RECORD_PATH": str(tmp_path / "sol-async-record.json"), "CALLS": str(calls),
        "PUT_STATUS": "1",
    }
    warning = f"::warning::GATE-ARCHIVE-DEFERRED kind=sol-async-record key={key} reason=upload_failed"
    retry.write_text('print("127.0.0.1 localhost")\n')
    result = _bash(upload["run"], env, tmp_path)
    assert result.returncode != 0 and warning in result.stdout
    assert calls.read_text().splitlines() == [
        "put", "--tier", "d30", "--repo-id", "1011924119", "--name", artifact,
        "--file", env["RECORD_PATH"],
    ]
    result = _bash(upload["run"], {**env, "PUT_STATUS": "0"}, tmp_path)
    assert result.returncode == 0 and "GATE-ARCHIVE-DEFERRED" not in result.stdout
    calls.unlink()
    retry.write_text("raise SystemExit(1)\n")
    result = _bash(upload["run"], env, tmp_path)
    assert result.returncode != 0 and warning in result.stdout and not calls.exists()


def test_sol_async_upload_failure_fails_job_before_network_diagnosis(tmp_path):
    job = _job()
    upload = _step(job, "Upload sol async audit record")
    fail = _step(job, "Fail sol async job when audit record upload failed")
    assert "always()" in fail["if"]
    for outcome, expected in (("failure", True), ("success", False), ("skipped", False)):
        assert _evaluate(fail["if"], {"steps": {upload["id"]: {"outcome": outcome}}}) is expected
    names = [step.get("name") for step in job["steps"]]
    assert names.index(upload["name"]) < names.index(fail["name"]) < names.index("Diagnose silo network after job failure") == len(names) - 1
    assert fail["env"]["ARTIFACT_NAME"] == upload["env"]["ARTIFACT_NAME"]
    assert fail["env"]["REPOSITORY_ID"] == upload["env"]["REPOSITORY_ID"]
    env = {key: _substitute(value) for key, value in fail["env"].items()}
    result = _bash(fail["run"], env, tmp_path)
    assert result.returncode != 0
    assert result.stdout.strip() == (
        "::error::SOL-ASYNC-AUDIT-UPLOAD-FAILED key=d30/1011924119/"
        + env["ARTIFACT_NAME"] + "/sol-async-record.json"
    )


# ── budget / permissions ────────────────────────────────────────────────────


def test_sol_async_review_gate_timeout_matches_the_job_timeout():
    job = _job()
    entry = _step(job, "Run sol async entry")
    timeout = job["timeout-minutes"]
    assert type(timeout) is int and timeout > 5
    assert int(entry["env"]["REVIEW_GATE_TIMEOUT_S"]) == (timeout - 5) * 60


def test_sol_async_permissions_are_minimal_and_inside_the_workflow_ceiling():
    raw = _raw()
    ceiling = raw["permissions"]
    declared = raw["jobs"][JOB]["permissions"]
    assert declared == {"actions": "read", "contents": "read", "pull-requests": "read"}
    publish = raw["jobs"]["sol_async_publish"]
    assert publish["permissions"] == {"contents": "read", "pull-requests": "write"}
    sol_jobs = {name: job for name, job in raw["jobs"].items() if name.startswith("sol_async")}
    assert [name for name, job in sol_jobs.items() if job["permissions"].get("pull-requests") == "write"] == ["sol_async_publish"]
    assert "sol_async_entry.py" not in yaml.safe_dump(publish["steps"])
    assert all(level != "write" for level in declared.values())
    for scope, level in declared.items():
        assert ceiling.get(scope) == "write" or level == "read", scope


# ── verdict channel round-trip (producer → this job) ────────────────────────


def test_sol_async_decodes_primarys_published_audit_byte_exact(tmp_path):
    samples = sorted((REPO_ROOT / "tests" / "fixtures").glob("*live-sample.json"))
    assert len(samples) == 1, samples
    audit_bytes = samples[0].read_bytes()
    publish = _step(_raw()["jobs"]["primary"], "Publish canonical primary audit to job output")
    decode = _step(_job(), "Decode canonical primary audit for sol async")

    source = tmp_path / "primary-review-audit.json"
    source.write_bytes(audit_bytes)
    output = tmp_path / "github_output"
    output.write_text("", encoding="utf-8")
    produced = _bash(
        _substitute(publish["run"]),
        {
            "AUDIT_PATH": str(source),
            "AUDIT_KEY": "audit-key-fixture",
            "MAX_PAYLOAD_CHARS": "120000",
            "GITHUB_OUTPUT": str(output),
        },
        tmp_path,
    )
    assert produced.returncode == 0, produced.stderr
    payload = dict(
        line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()
    )["audit_json_gz_b64"]

    target = tmp_path / "sol-async" / "primary-review-audit.json"
    consumed = _bash(
        decode["run"],
        {"AUDIT_PAYLOAD_GZ_B64": payload, "AUDIT_PATH": str(target)},
        tmp_path,
    )
    assert consumed.returncode == 0, consumed.stderr
    assert target.read_bytes() == audit_bytes

    # An empty payload is a hard failure: the async leg never runs on a guess.
    missing = tmp_path / "never-written.json"
    refused = _bash(
        decode["run"],
        {"AUDIT_PAYLOAD_GZ_B64": "", "AUDIT_PATH": str(missing)},
        tmp_path,
    )
    assert refused.returncode != 0
    assert not missing.exists()


def test_sol_async_comment_output_round_trips_and_rejects_missing_or_oversize(tmp_path):
    job = _job()
    encode = _step(job, "Encode sol async comment for job output")
    decode = _step(_raw()["jobs"]["sol_async_publish"], "Decode sol async comment")
    source = tmp_path / "comment.md"
    comment = "复审结果 ✅\n".encode() * 100
    source.write_bytes(comment)
    output = tmp_path / "output"
    output.write_text("")
    env = {"COMMENT_PATH": str(source), "MAX_PAYLOAD_CHARS": "120000", "GITHUB_OUTPUT": str(output)}
    result = _bash(encode["run"], env, tmp_path)
    assert result.returncode == 0, result.stderr
    key, payload = output.read_text().strip().split("=", 1)
    assert key == "comment_gz_b64"
    target = tmp_path / "decoded" / "comment.md"
    result = _bash(decode["run"], {"COMMENT_PAYLOAD_GZ_B64": payload, "COMMENT_PATH": str(target)}, tmp_path)
    assert result.returncode == 0, result.stderr
    assert target.read_bytes() == comment
    assert _bash(encode["run"], {**env, "MAX_PAYLOAD_CHARS": "1"}, tmp_path).returncode != 0
    assert _bash(decode["run"], {"COMMENT_PAYLOAD_GZ_B64": "", "COMMENT_PATH": str(target)}, tmp_path).returncode != 0
    source.unlink()
    assert _bash(encode["run"], env, tmp_path).returncode != 0
