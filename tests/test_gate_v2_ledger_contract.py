"""Domain-specific Required Gate v2 contract tests."""
import json
import os
import random
import subprocess

import pytest

from test_gate_v2_contract import (
    ABANDONED_FIXTURE, REVIEW_EXPECTED_IF, _assert_ledger_scheduling_contract,
    _evaluate_ledger_if, _load_workflow, _run_ledger_resolver,
)

def test_ledger_resolver_allows_quality_skipped_by_current_preflight(tmp_path):
    result, output = _run_ledger_resolver(
        tmp_path, current=1, review_expected="true",
        extra_env={
            "QUALITY_LEDGER_INPUT_UPLOAD": "",
            "QUALITY_RESULT": "skipped",
            "PREFLIGHT_JOB_RESULT": "success", "QUALITY_PREFLIGHT_RESULT": "blocked",
        },
    )
    assert result.returncode == 0, result.stdout + result.stderr
    fields = dict(line.split("=", 1) for line in output.splitlines())
    assert fields["input_artifact_id"] == ""
    assert fields["input_short_circuited"] == "true"
    assert "current preflight fields are read from the preflight job" in result.stdout


def test_ledger_job_builds_and_uploads_v2_review_ledger_without_gating():
    raw, _ = _load_workflow()
    quality_steps = raw["jobs"]["quality"]["steps"]
    gate_steps = raw["jobs"]["gate"]["steps"]
    ledger = raw["jobs"]["ledger"]
    steps = ledger["steps"]
    input_publish = next(step for step in quality_steps if step.get("name") == "Publish v2 review ledger inputs")
    input_download = next(step for step in steps if step.get("name") == "Download v2 review ledger inputs")
    build_index = next(i for i, step in enumerate(steps) if step.get("name") == "Build v2 review effectiveness ledger")
    upload_index = next(i for i, step in enumerate(steps) if step.get("name") == "Upload v2 review effectiveness ledger")

    assert ledger["needs"] == ["quality", "preflight", "primary", "gate", "classify_pr_paths"]
    assert ledger["if"] == "${{ always() && !(github.event_name == 'pull_request' && github.event.action == 'converted_to_draft') }}"
    assert ledger["continue-on-error"] is True
    assert not any(step.get("name") == "Build v2 review effectiveness ledger" for step in gate_steps)
    assert not any(step.get("name") == "Upload v2 review effectiveness ledger" for step in gate_steps)
    assert input_publish["if"] == "always()"
    assert input_publish["continue-on-error"] is True
    assert "uses" not in input_publish
    assert "pr-size-preflight.json" in input_publish["env"]["PREFLIGHT"]
    assert "install-result.json" in input_publish["env"]["INSTALL"]
    assert "needs.quality.outputs.ledger_input_bundle" in input_download["env"]["LEDGER_INPUT_BUNDLE"]
    assert input_download["env"]["DEST"] == "${{ runner.temp }}/review-ledger-input"
    assert "ARTIFACT_PREFIX" not in input_download.get("env", {})
    assert "$SILO_EXEC" not in input_download["run"]
    terminal_read = next(step for step in steps if step.get("id") == "read-gate-terminal-for-ledger")
    assert terminal_read["env"]["TERMINAL_B64"] == "${{ needs.gate.outputs.terminal_json_gz_b64 }}"
    assert terminal_read["env"]["TERMINAL_PATH"] == "${{ runner.temp }}/gate-terminal/gate-terminal.json"
    assert terminal_read["if"] == "always()"
    assert terminal_read["continue-on-error"] is True
    # audit channel (design A.3): the ledger reads needs.primary.outputs instead
    # of resolving/downloading the audit from Silo.
    audit_read = next(step for step in steps if step.get("name") == "Read canonical primary audit from primary job output for ledger")
    assert audit_read["id"] == "read-primary-audit-for-ledger"
    assert audit_read["if"] == "always()"
    # Ledger-side read remains fail-loud at the step outcome; step-level
    # continue-on-error keeps this bookkeeping job check green.
    assert audit_read["continue-on-error"] is True
    assert audit_read["env"]["AUDIT_B64"] == "${{ needs.primary.outputs.audit_json_gz_b64 }}"
    assert audit_read["env"]["AUDIT_BYTES_DECLARED"] == "${{ needs.primary.outputs.audit_bytes }}"
    assert audit_read["env"]["AUDIT_FILENAME"] == "primary-review-audit.json"
    audit_read_run = audit_read["run"]
    assert 'success|failure) reviewed=true' in audit_read_run
    assert "refusing to ledger a reviewed run without its audit record" in audit_read_run
    assert "audit fields will be null" in audit_read_run
    assert "base64 -d" in audit_read_run
    assert "gunzip -c" in audit_read_run
    assert "truncated (declared=" in audit_read_run
    assert 'mv "$tmp" "$AUDIT_DIR/$AUDIT_FILENAME"' in audit_read_run
    build = steps[build_index]
    assert build["id"] == "build-review-ledger"
    assert build["uses"] == "./_gate-aggregator-src/.github/actions/review-ledger"
    assert build["with"]["audit-path"] == "${{ runner.temp }}/primary-audit/primary-review-audit.json"
    materialize = next(step for step in steps if step.get("name") == "Materialize current preflight ledger input")
    assert materialize["env"]["PREFLIGHT_JSON_B64"] == "${{ needs.preflight.outputs.preflight_json_b64 }}"
    assert build["with"]["preflight-path"] == "${{ runner.temp }}/current-preflight.json"
    assert build["with"]["codex-expected"] == REVIEW_EXPECTED_IF
    assert build["with"]["codex-waived"] is False
    assert build["with"]["expected-repository-id"] == "${{ github.repository_id }}"
    assert build["with"]["expected-base-sha"] == "${{ github.event.pull_request.base.sha }}"
    assert build["with"]["expected-caller-sha"] == "${{ github.workflow_sha }}"
    assert build["with"]["expected-reusable-workflow-sha"] == "${{ job.workflow_sha }}"
    assert build["with"]["terminal-path"] == (
        "${{ steps.read-gate-terminal-for-ledger.outputs.terminal_artifact_name != '' && "
        "format('{0}/gate-terminal/gate-terminal.json', runner.temp) || '' }}"
    )
    assert "token" not in build["with"]

    upload = steps[upload_index]
    assert upload["if"] == "success() && steps.build-review-ledger.outcome == 'success'"
    assert "uses" not in upload
    assert upload["env"]["ARTIFACT_NAME"] == (
        "codex-review-ledger-v2-${{ github.repository_id }}-${{ github.event.pull_request.head.sha }}"
        "-${{ github.run_id }}-${{ github.run_attempt }}"
    )
    assert upload["env"]["LEDGER_PATH"] == "${{ runner.temp }}/review-ledger/ledger.jsonl"
    assert "--tier d30" in upload["run"]
    assert "$SILO_EXEC" in upload["run"]

    latest = next(step for step in steps if step.get("name") == "Upload v2 review effectiveness ledger latest pointer")
    assert steps.index(latest) == upload_index + 1
    assert "uses" not in latest
    assert latest["if"] == "success() && steps.build-review-ledger.outcome == 'success'"
    assert latest["continue-on-error"] is True
    assert latest["env"]["ARTIFACT_NAME"] == (
        "codex-review-ledger-latest-v1-${{ github.repository_id }}-pr${{ github.event.pull_request.number }}"
    )
    assert latest["env"]["LEDGER_PATH"] == upload["env"]["LEDGER_PATH"]
    assert "--tier d30" in latest["run"]
    assert "--monotonic-ledger-latest" in latest["run"]
    assert '--terminal-path "${{ runner.temp }}/gate-terminal/gate-terminal.json"' in latest["run"]
    assert "--name \"$ARTIFACT_NAME\"" in latest["run"]
    assert "--file \"$LEDGER_PATH\"" in latest["run"]
    assert "$SILO_EXEC" in latest["run"]
    assert "list" not in latest["run"]

    # Silo uploads keep failures at the step outcome while making the job check green.
    assert upload["continue-on-error"] is True
    assert "GATE-ARCHIVE-DEFERRED kind=review-ledger " in upload["run"]
    assert "GATE-ARCHIVE-DEFERRED kind=review-ledger-latest " in latest["run"]

    archive_steps = [
        step for step in steps if step.get("name") == "Upload v2 raw review ledger to permanent archive"
    ]
    assert len(archive_steps) == 1
    archive = archive_steps[0]
    assert steps.index(archive) == steps.index(latest) + 1
    assert archive["if"] == "always() && steps.build-review-ledger.outcome == 'success'"
    assert archive["continue-on-error"] is True
    assert archive["env"]["ARTIFACT_NAME"] == upload["env"]["ARTIFACT_NAME"]
    assert archive["env"]["LEDGER_PATH"] == upload["env"]["LEDGER_PATH"]
    assert "--tier archive" in archive["run"]
    assert "--repo-id \"${{ github.repository_id }}\"" in archive["run"]
    assert "--name \"$ARTIFACT_NAME\"" in archive["run"]
    assert "--file \"$LEDGER_PATH\"" in archive["run"]
    assert "GATE-ARCHIVE-DEFERRED kind=review-ledger-archive " in archive["run"]

    audit_archive = next(step for step in steps if step.get("name") == "Archive canonical primary audit permanently")
    assert audit_archive["if"] == "always() && needs.primary.outputs.audit_key != ''"
    assert audit_archive["continue-on-error"] is True
    assert audit_archive["env"]["ARTIFACT_NAME"] == "${{ needs.primary.outputs.audit_key }}"
    assert "GATE-ARCHIVE-DEFERRED kind=primary-audit-archive " in audit_archive["run"]

    terminal_archive = next(step for step in steps if step.get("name") == "Archive gate terminal envelope permanently")
    assert terminal_archive["continue-on-error"] is True
    assert "GATE-ARCHIVE-DEFERRED kind=gate-terminal-archive " in terminal_archive["run"]

    record_upload = next(step for step in steps if step.get("name") == "Upload live review record/v1 to permanent Silo")
    assert record_upload["continue-on-error"] is True
    assert "GATE-ARCHIVE-DEFERRED kind=review-record " in record_upload["run"]

def test_ledger_resolve_failure_skips_build_and_both_uploads():
    steps = _load_workflow()[0]["jobs"]["ledger"]["steps"]
    named = {step.get("name"): step for step in steps}
    outcomes = {
        "resolve-ledger-artifacts": "failure",
        "read-primary-audit-for-ledger": "success",
        "read-gate-terminal-for-ledger": "success",
    }
    build = named["Build v2 review effectiveness ledger"]
    assert not _evaluate_ledger_if(build["if"], outcomes, job_success=True)
    outcomes["build-review-ledger"] = "skipped"
    for name in (
        "Upload v2 review effectiveness ledger",
        "Upload v2 review effectiveness ledger latest pointer",
    ):
        assert not _evaluate_ledger_if(named[name]["if"], outcomes, job_success=True)

    # A rejected terminal must also prevent the build, independently of input resolution.
    outcomes["resolve-ledger-artifacts"] = "success"
    outcomes["read-gate-terminal-for-ledger"] = "failure"
    assert not _evaluate_ledger_if(build["if"], outcomes, job_success=True)

    # Known-success control: the terminal reader accepts an optional absence
    # as success, so the build can proceed once the other inputs are ready.
    outcomes.update({"read-gate-terminal-for-ledger": "success", "build-review-ledger": "success"})
    assert _evaluate_ledger_if(build["if"], outcomes, job_success=True)
    for name in (
        "Upload v2 review effectiveness ledger",
        "Upload v2 review effectiveness ledger latest pointer",
    ):
        assert _evaluate_ledger_if(named[name]["if"], outcomes, job_success=True)

@pytest.mark.parametrize("regression", ["three_minute_limit", "repository_only_lock"])
def test_ledger_scheduling_contract_rejects_known_regressions(regression):
    raw, _ = _load_workflow()
    ledger = raw["jobs"]["ledger"]
    if regression == "three_minute_limit":
        ledger["timeout-minutes"] = 3
    else:
        ledger["concurrency"] = {
            "group": "gate-required-v2-ledger-${{ github.repository_id }}",
            "cancel-in-progress": False,
        }

    with pytest.raises(AssertionError):
        _assert_ledger_scheduling_contract(raw)

def test_ledger_job_has_ten_minute_limit_and_no_shared_concurrency():
    raw, _ = _load_workflow()
    _assert_ledger_scheduling_contract(raw)

def test_ledger_build_step_has_one_minute_timeout():
    raw, _ = _load_workflow()
    build = next(
        step for step in raw["jobs"]["ledger"]["steps"]
        if step.get("name") == "Build v2 review effectiveness ledger"
    )
    assert build["timeout-minutes"] == 1

def test_ledger_steps_emit_start_progress_markers():
    raw, _ = _load_workflow()
    steps = raw["jobs"]["ledger"]["steps"]
    names = (
        "Checkout ledger action at this workflow's own commit",
        "Resolve Silo hostname via MagicDNS",
        "Resolve v2 ledger artifacts",
        "Download v2 review ledger inputs",
        "Read canonical primary audit from primary job output for ledger",
        "Read gate terminal from gate job output",
        "Build v2 review effectiveness ledger",
        "Upload v2 review effectiveness ledger",
        "Upload v2 review effectiveness ledger latest pointer",
    )

    assert len([step for step in steps if step.get("name") in names]) == len(names)
    for name in names:
        index = next(i for i, step in enumerate(steps) if step.get("name") == name)
        step = steps[index]
        marker = f'echo "::notice::step-start: {name}"'
        if "uses" in step:
            progress = steps[index - 1]
            assert progress["name"] == f"Mark {name} start"
            assert progress["run"] == marker
        else:
            assert step["run"].splitlines()[0] == marker

def test_ledger_resolver_uses_quality_output_not_storage():
    raw, _ = _load_workflow()
    resolver = next(s for s in raw["jobs"]["ledger"]["steps"] if s.get("id") == "resolve-ledger-artifacts")
    assert resolver["if"] == "always()"
    assert resolver["env"]["CURRENT_ATTEMPT"] == "${{ github.run_attempt }}"
    assert resolver["env"]["REVIEW_EXPECTED"] == REVIEW_EXPECTED_IF
    assert resolver["env"]["QUALITY_LEDGER_INPUT_UPLOAD"] == "${{ needs.quality.outputs.ledger_input_upload }}"
    for marker in ("$SILO_EXEC", "TERMINAL_RESOLVE", "/attempts/", "audit_artifact_id"):
        assert marker not in resolver["run"]


@pytest.mark.parametrize("upload_env,expected_token", [
    ({"QUALITY_LEDGER_INPUT_UPLOAD": "failure"}, "quality upload outcome: failure"),
    ({"QUALITY_LEDGER_INPUT_UPLOAD": ""}, "quality upload outcome: unknown"),
])
def test_ledger_resolver_missing_input_reports_quality_upload_outcome(
    tmp_path, upload_env, expected_token,
):
    result, _output = _run_ledger_resolver(tmp_path, current=1, extra_env=upload_env)
    combined = result.stderr + result.stdout
    assert result.returncode != 0
    assert expected_token in combined
    assert "No matching required ledger input artifact found" in combined

def test_ledger_resolver_skipped_quality_with_primary_failure_still_requires_input(tmp_path):
    """gate#619: quality no longer short-circuits on primary failure."""
    result, _output = _run_ledger_resolver(
        tmp_path, current=1,
        extra_env={
            "QUALITY_RESULT": "skipped",
            "PRIMARY_RESULT": "failure",
            "QUALITY_LEDGER_INPUT_UPLOAD": "",
        },
    )
    combined = result.stderr + result.stdout
    assert result.returncode != 0
    assert "quality upload outcome: unknown" in combined
    assert "No matching required ledger input artifact found" in combined

def test_ledger_resolver_skipped_quality_without_primary_failure_still_requires_input(tmp_path):
    result, _output = _run_ledger_resolver(
        tmp_path, current=1,
        extra_env={"QUALITY_RESULT": "skipped", "PRIMARY_RESULT": "success", "QUALITY_LEDGER_INPUT_UPLOAD": ""},
    )
    combined = result.stderr + result.stdout
    assert result.returncode != 0
    assert "quality upload outcome: unknown" in combined
    assert "No matching required ledger input artifact found" in combined

def test_ledger_resolver_step_env_and_download_guard_literals():
    raw, _ = _load_workflow()
    ledger_steps = raw["jobs"]["ledger"]["steps"]
    resolve = next(s for s in ledger_steps if s.get("name") == "Resolve v2 ledger artifacts")
    assert resolve["env"]["QUALITY_RESULT"] == "${{ needs.quality.result }}"
    download = next(s for s in ledger_steps if s.get("name") == "Download v2 review ledger inputs")
    assert download["if"] == "steps.resolve-ledger-artifacts.outputs.input_artifact_id != ''"
    terminal_read = next(s for s in ledger_steps if s.get("id") == "read-gate-terminal-for-ledger")
    assert terminal_read["env"]["REVIEW_EXPECTED"] == "${{ steps.resolve-ledger-artifacts.outputs.review_expected }}"

def test_ledger_build_step_forwards_input_short_circuited():
    """W5: Build 步 with: 必须把解析器的 input_short_circuited 原样传进 action。"""
    raw, _ = _load_workflow()
    matches = [
        s for s in raw["jobs"]["ledger"]["steps"]
        if s.get("name") == "Build v2 review effectiveness ledger"
    ]
    assert len(matches) == 1
    build = matches[0]
    assert "input-short-circuited" in build.get("with", {})
    assert build["with"]["input-short-circuited"] == (
        "${{ steps.resolve-ledger-artifacts.outputs.input_short_circuited }}"
    )

@pytest.mark.parametrize("bad", ["bogus", "", "true"])
def test_ledger_resolver_result_domain_rejects_illegal_values(tmp_path, bad):
    result, _output = _run_ledger_resolver(tmp_path, current=1, extra_env={"QUALITY_RESULT": bad})
    combined = result.stderr + result.stdout
    assert result.returncode != 0
    assert "QUALITY_RESULT must be one of" in combined

@pytest.mark.parametrize("quality_result", ["success", "failure", "cancelled", "skipped"])
def test_ledger_resolver_result_domain_accepts_legal_values(tmp_path, quality_result):
    result, output = _run_ledger_resolver(tmp_path, current=1, extra_env={"QUALITY_RESULT": quality_result})
    combined = result.stderr + result.stdout
    assert result.returncode == 0, combined
    assert "must be one of" not in combined
    assert "input_artifact_id=d1/1/review-ledger-input-v2-1\n" in output

def test_ledger_resolver_has_no_audit_outputs_after_channel_split(tmp_path):
    """Audit resolve removed (design A.3): the resolver no longer emits audit_*.

    The audit reaches the ledger through needs.primary.outputs (see
    test_gate_v2_audit_output_channel.py for the read-step behavior contract).
    """
    fixture = json.loads(ABANDONED_FIXTURE.read_text(encoding="utf-8"))
    observed = fixture["observed_env"]
    result, output = _run_ledger_resolver(
        tmp_path,
        current=fixture["identity"]["run_attempt"],
        review_expected=observed["REVIEW_EXPECTED"],
        extra_env={"QUALITY_RESULT": observed["QUALITY_RESULT"]},
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert "audit_artifact_id=" not in output
    assert "audit_source_attempt=" not in output
    assert "input_artifact_id=d1/1/review-ledger-input-v2-1\n" in output
    assert "terminal_artifact_id=" not in output

@pytest.mark.parametrize("primary_result", ["success", "failure"])
def test_ledger_audit_read_still_fail_louds_for_reviewed_success_or_failure(tmp_path, primary_result):
    """Reviewed run + missing audit output must fail the read step (exit 1).

    Same input contract the required Silo resolve enforced before the channel
    split; step-level continue-on-error keeps the ledger job check green.
    """
    raw, _ = _load_workflow()
    step = next(s for s in raw["jobs"]["ledger"]["steps"] if s.get("name") == "Read canonical primary audit from primary job output for ledger")
    env = {
        "PRIMARY_RESULT_RAW": primary_result,
        "PRIMARY_RESULT": primary_result,
        "AUDIT_B64": "",
        "AUDIT_BYTES_DECLARED": "",
        "AUDIT_DIR": str(tmp_path / "primary-audit"),
        "AUDIT_FILENAME": "primary-review-audit.json",
    }
    proc = subprocess.run(["bash", "-c", step["run"]], env={**os.environ, **env}, capture_output=True, text=True, timeout=30)
    combined = proc.stderr + proc.stdout
    assert proc.returncode != 0
    assert "refusing to ledger a reviewed run without its audit record" in combined

@pytest.mark.parametrize("review_expected", ["true", "false", ""])
def test_ledger_requires_terminal_unless_review_not_expected(tmp_path, review_expected):
    step = next(s for s in _load_workflow()[0]["jobs"]["ledger"]["steps"]
                if s.get("id") == "read-gate-terminal-for-ledger")
    target = tmp_path / "gate-terminal.json"
    output = tmp_path / "output"
    result = subprocess.run(["bash", "-c", step["run"]], env={
        "PATH": os.environ["PATH"], "REVIEW_EXPECTED": review_expected, "TERMINAL_B64": "",
        "TERMINAL_PATH": str(target), "GITHUB_OUTPUT": str(output),
    }, capture_output=True, text=True, timeout=10)
    if review_expected == "false":
        assert result.returncode == 0, result.stderr
        assert "primary review was not expected" in result.stdout
    else:
        assert result.returncode != 0
        assert "Required gate terminal job output missing" in result.stderr
    assert not target.exists() and not output.exists()

@pytest.mark.parametrize("patch,diagnostic", [
    ({"kind": "primary_review"}, "run identity"),
    ({"schema_version": True}, "run identity"),
    ({"repository": "other/repo"}, "run identity"),
    ({"repository_id": "1"}, "run identity"),
    ({"pr_number": 99}, "run identity"),
    ({"head_sha": "other"}, "run identity"),
    ({"run_id": 99}, "run identity"),
    ({"run_attempt": 3}, "source attempt"),
    ({"run_attempt": 0}, "source attempt"),
    ({"run_attempt": True}, "source attempt"),
    ({"run_attempt": "1"}, "source attempt"),
])
def test_terminal_consumer_rejects_wrong_identity_and_attempt(tmp_path, patch, diagnostic):
    jobs = _load_workflow()[0]["jobs"]
    encoder = next(s for s in jobs["gate"]["steps"] if s.get("id") == "encode-gate-terminal")
    reader = next(s for s in jobs["ledger"]["steps"] if s.get("id") == "read-gate-terminal-for-ledger")
    source = tmp_path / "gate-terminal.json"
    source.write_text(json.dumps({
        "kind": "gate_terminal", "schema_version": 1, "repository": "owner/repo",
        "repository_id": 1, "pr_number": 2, "head_sha": "a" * 40, "run_id": 3, "run_attempt": 1,
        **patch,
    }))
    output = tmp_path / "gate-output"
    subprocess.run(["bash", "-c", encoder["run"]], check=True, timeout=10, env={
        "PATH": os.environ["PATH"], "TERMINAL_PATH": str(source), "GITHUB_OUTPUT": str(output),
        "TERMINAL_KEY": f"gate-terminal-v1-1-{'a' * 40}-3-1",
    })
    encoded = dict(line.split("=", 1) for line in output.read_text().splitlines())
    payload = encoded["terminal_json_gz_b64"]
    target = tmp_path / "ledger-terminal.json"
    ledger_output = tmp_path / "ledger-output"
    result = subprocess.run(["bash", "-c", reader["run"]], capture_output=True, text=True, timeout=10, env={
        "PATH": os.environ["PATH"], "TERMINAL_B64": payload, "REVIEW_EXPECTED": "true",
        "REPOSITORY": "owner/repo", "REPO_ID": "1", "PR_NUMBER": "2", "HEAD_SHA": "a" * 40,
        "RUN_ID": "3", "CURRENT_ATTEMPT": "2", "TERMINAL_PATH": str(target), "GITHUB_OUTPUT": str(ledger_output),
    })
    assert result.returncode != 0 and diagnostic in result.stderr
    assert not target.exists() and not ledger_output.exists()


@pytest.mark.parametrize("state,error", [
    ("oversized", "exceeds the single environment variable budget"),
    ("missing", "gate terminal missing or empty"),
    ("empty", "gate terminal missing or empty"),
])
def test_terminal_encode_failure_keeps_the_key_for_deferred_archive(tmp_path, state, error):
    jobs = _load_workflow()[0]["jobs"]
    gate = jobs["gate"]
    encoder = next(s for s in gate["steps"] if s.get("id") == "encode-gate-terminal")
    assert gate["outputs"]["terminal_key"] == "${{ steps.encode-gate-terminal.outputs.terminal_key }}"
    terminal_key = encoder["env"]["TERMINAL_KEY"]
    for context, value in {
        "github.repository_id": "1", "github.event.pull_request.head.sha": "a" * 40,
        "github.run_id": "3", "github.run_attempt": "2",
    }.items():
        terminal_key = terminal_key.replace("${{ " + context + " }}", value)
    assert terminal_key == f"gate-terminal-v1-1-{'a' * 40}-3-2"
    source = tmp_path / "gate-terminal.json"
    if state == "oversized":
        source.write_text(json.dumps({"evidence": random.Random(634).randbytes(150_000).hex()}))
    elif state == "empty":
        source.touch()
    output = tmp_path / "output"
    result = subprocess.run(["bash", "-c", encoder["run"]], capture_output=True, text=True, timeout=10, env={
        "PATH": os.environ["PATH"], "TERMINAL_PATH": str(source), "GITHUB_OUTPUT": str(output),
        "TERMINAL_KEY": terminal_key,
    })
    assert result.returncode != 0 and error in result.stderr
    emitted = dict(line.split("=", 1) for line in output.read_text().splitlines())
    assert emitted == {"terminal_key": terminal_key}

    archive = next(s for s in jobs["ledger"]["steps"] if s.get("name") == "Archive gate terminal envelope permanently")
    decoded_name = "steps.read-gate-terminal-for-ledger.outputs.terminal_artifact_name"
    published_key = "needs.gate.outputs.terminal_key"
    assert archive["if"] == f"always() && ({decoded_name} != '' || {published_key} != '')"
    assert archive["env"]["ARTIFACT_NAME"] == f"${{{{ {decoded_name} || {published_key} }}}}"
    assert archive["continue-on-error"] is True
    # There is no payload to decode. Pass the only available key to the real archive step.
    archive_result = subprocess.run(["bash", "-c", archive["run"]], capture_output=True, text=True, timeout=10, env={
        "PATH": os.environ["PATH"], "TERMINAL_PATH": str(tmp_path / "ledger" / "gate-terminal.json"),
        "REPO_ID": "1", "ARTIFACT_NAME": emitted["terminal_key"],
    })
    assert archive_result.returncode == 1, archive_result.stderr
    assert (
        f"::warning::GATE-ARCHIVE-DEFERRED kind=gate-terminal-archive "
        f"key=archive/1/{terminal_key}/gate-terminal.json reason=source_file_missing"
    ) in archive_result.stdout.splitlines()


def test_ledger_resolver_quality_success_still_requires_input_on_cancelled_primary(tmp_path):
    result, _output = _run_ledger_resolver(
        tmp_path,
        current=1,
        review_expected="true",
        extra_env={"QUALITY_RESULT": "success", "PRIMARY_RESULT": "cancelled", "QUALITY_LEDGER_INPUT_UPLOAD": ""},
    )
    combined = result.stderr + result.stdout
    assert result.returncode != 0
    assert "No matching required ledger input artifact found" in combined

def test_ledger_persistence_never_gates_the_conclusion():
    """Inverted contract (design A/E): Silo bookkeeping failures only warn.

    Every Silo bookkeeping step is protected at the step level; audit read still
    fails loudly in its step outcome, while the job's check stays green.
    """
    raw, _ = _load_workflow()
    ledger_steps = raw["jobs"]["ledger"]["steps"]
    for name in (
        "Download v2 review ledger inputs",
        "Build v2 review effectiveness ledger",
    ):
        step = next(s for s in ledger_steps if s.get("name") == name)
        assert "continue-on-error" not in step
    for name in (
        "Resolve v2 ledger artifacts",
        "Read canonical primary audit from primary job output for ledger",
        "Read gate terminal from gate job output",
    ):
        step = next(s for s in ledger_steps if s.get("name") == name)
        assert step["continue-on-error"] is True
    job_level = raw["jobs"]["ledger"].get("continue-on-error") is True
    assert job_level
    for name in (
        "Upload v2 review effectiveness ledger",
        "Upload v2 review effectiveness ledger latest pointer",
    ):
        step = next(s for s in ledger_steps if s.get("name") == name)
        assert step["continue-on-error"] is True
        assert "GATE-ARCHIVE-DEFERRED" in step["run"]
    for name in (
        "Upload v2 raw review ledger to permanent archive",
        "Archive canonical primary audit permanently",
        "Archive gate terminal envelope permanently",
        "Upload live review record/v1 to permanent Silo",
    ):
        step = next(s for s in ledger_steps if s.get("name") == name)
        assert step["continue-on-error"] is True
        assert "GATE-ARCHIVE-DEFERRED" in step["run"]

def test_empty_bundle_download_fails_loud(tmp_path):
    raw, _ = _load_workflow()
    download = next(
        step for step in raw["jobs"]["ledger"]["steps"]
        if step.get("name") == "Download v2 review ledger inputs"
    )
    dest = tmp_path / "review-ledger-input"
    env = {**os.environ, "LEDGER_INPUT_BUNDLE": "", "DEST": str(dest)}
    result = subprocess.run(["bash", "-c", download["run"]], env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert "review ledger input bundle missing" in result.stderr
