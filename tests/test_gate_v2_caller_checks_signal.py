"""SIGTERM'd quality tests are infrastructure (gate-hub#1696, redone on cd67f37).

gate#361 shipped the right verdict logic but drove the entry path through a
custom `shell:` template; Actions splits `shell:` on whitespace and ignores
quoting, so every entry-mode call died with exit 2 before the job started
(gate-hub run 39608183604) and gate#363 reverted it. This redo uses only the
default shell: every script under test here is the literal `run:` text parsed
out of gate-v2.yml, written to a temp file and executed the way Actions runs
it — `bash --noprofile --norc -eo pipefail <file>` — with only the GitHub
env vars and the $GITHUB_OUTPUT file stubbed.
"""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github/workflows/gate-v2.yml"
AGGREGATOR = REPO_ROOT / ".github/actions/gate-aggregator/aggregate.py"

# Four dollars: make expands $$ to a literal $ before handing the recipe to
# sh, so the spawned shell sees `kill -TERM $$` (its own PID).
_SIGTERM_MAKE_RECIPE = "true; sh -c 'kill -TERM $$$$'"


def _load():
    return yaml.safe_load(WORKFLOW.read_text())


def _step(step_id: str) -> dict:
    return next(s for s in _load()["jobs"]["quality"]["steps"] if s.get("id") == step_id)


def _output_map(path: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if "=" in line)


def _run_step_as_actions(step_id: str, tmp_path: Path, cwd: Path, env_extra=None):
    """Execute the step's literal run: text under the default Actions shell.

    `bash --noprofile --norc -eo pipefail {0}` is exactly what GitHub Actions
    uses for an unshelled `run:` block on Linux. Sourcing the helper and
    calling the function directly would NOT exercise the -e interplay, so the
    real run-block text goes through a temp file instead.
    """
    script = tmp_path / f"gha-{step_id}.sh"
    script.write_text(_step(step_id)["run"])
    env = os.environ.copy()
    env.update(env_extra or {})
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        cwd=cwd, env=env, capture_output=True, text=True, check=False,
    )


def _install_helper(tmp_path: Path) -> None:
    tmp_path.mkdir(parents=True, exist_ok=True)
    completed = _run_step_as_actions(
        "install-termination-helper", tmp_path, cwd=tmp_path,
        env_extra={"RUNNER_TEMP": str(tmp_path)},
    )
    assert completed.returncode == 0, completed.stderr
    assert (tmp_path / "gate_record_termination.sh").is_file()


def _run_entry(tmp_path: Path, cwd: Path):
    tmp_path.mkdir(parents=True, exist_ok=True)
    _install_helper(tmp_path)
    output = tmp_path / "github-output"
    artifact = tmp_path / "gate-quality"
    artifact.mkdir(parents=True, exist_ok=True)
    env = {
        "GITHUB_OUTPUT": str(output),
        "RUNNER_TEMP": str(tmp_path),
        "GATE_ARTIFACT_DIR": str(artifact),
    }
    completed = _run_step_as_actions("run-quality", tmp_path, cwd=cwd, env_extra=env)
    return completed, _output_map(output) if output.exists() else {}


def _run_record(tmp_path: Path, *, quality_outcome="success", quality_out=None,
                entry_outcome="success", lint_retention_outcome="success",
                python_acyclicity_outcome="success"):
    tmp_path.mkdir(parents=True, exist_ok=True)
    quality_out = quality_out or {}
    output = tmp_path / "github-output"
    completed = _run_step_as_actions(
        "caller-checks-outcome", tmp_path, cwd=tmp_path,
        env_extra={
            "GITHUB_OUTPUT": str(output),
            "PREFLIGHT_OUTCOME": "success", "PREFLIGHT_STATUS": "success",
            "RUN_QUALITY_OUTCOME": quality_outcome,
            "RUN_QUALITY_TERMINATION": quality_out.get("termination", ""),
            "RUN_QUALITY_SIGNAL": quality_out.get("signal", ""),
            "RUN_QUALITY_EXIT_CODE": quality_out.get("exit_code", ""),
            "QUALITY_ENTRY_OUTCOME": entry_outcome,
            "RETENTION_LINT_OUTCOME": lint_retention_outcome,
            "PYTHON_ACYCLICITY_OUTCOME": python_acyclicity_outcome,
        },
    )
    assert completed.returncode == 0, completed.stderr
    return _output_map(output)


def _makefile(cwd: Path, recipe: str) -> None:
    cwd.mkdir(parents=True, exist_ok=True)
    (cwd / "Makefile").write_text(".PHONY: test\ntest:\n\t" + recipe + "\n")


def _write_entry(cwd: Path, body: str = "exec make test") -> None:
    scripts = cwd / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    entry = scripts / "gate-quality"
    entry.write_text("#!/bin/sh\n" + body + "\n")
    entry.chmod(entry.stat().st_mode | stat.S_IEXEC)


def _aggregate(tmp_path: Path, caller_checks: str, caller_signal: str):
    tmp_path.mkdir(parents=True, exist_ok=True)
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    (audit_dir / "primary-review-audit.json").write_text(json.dumps({
        "kind": "primary_review", "schema_version": 1, "repository_id": 123,
        "head_sha": "a" * 40, "run_id": 999, "run_attempt": 1, "pr": 42,
        "verdict": "pass", "reviewer": "test",
    }))
    summary, terminal = tmp_path / "summary.md", tmp_path / "gate-terminal.json"
    completed = subprocess.run(
        [sys.executable, str(AGGREGATOR),
         "--quality-result", "failure", "--caller-checks", caller_checks,
         "--caller-signal", caller_signal, "--preflight-result", "success",
         "--primary-result", "success", "--runner", "self",
         "--is-draft", "false", "--is-fork", "false",
         "--classify-review-expected", "true", "--review-expected", "true",
         "--pr-author-json", json.dumps("test-human"),
         "--repository-id", "123", "--repository", "zlxlabs/gate",
         "--head-sha", "a" * 40, "--run-id", "999", "--run-attempt", "1",
         "--pr-number", "42", "--audit-source-attempt", "1",
         "--audit-artifact-name", "primary-audit-v2-1",
         "--audit-dir", str(audit_dir), "--summary-path", str(summary),
         "--terminal-path", str(terminal)],
        cwd=REPO_ROOT, capture_output=True, text=True, check=False,
    )
    return completed, summary.read_text(), json.loads(terminal.read_text())


# ── static guard: the gate#361 outage must not be reproducible ───────────

def test_quality_step_uses_default_actions_shell():
    # gate#361 set `shell: "bash --noprofile --norc -c '...'"` on run-quality;
    # Actions splits `shell:` on whitespace without honouring quotes, so the
    # command never parsed and the job failed with exit 2 before starting.
    # Only the default shell (no key) or the bare `bash` value may appear.
    shell = _step("run-quality").get("shell")
    assert shell in (None, "bash"), (
        f"run-quality must not carry a custom shell: template (gate#361 outage); got {shell!r}"
    )


def test_workflow_wires_signal_terminated_outputs():
    raw = _load()
    text = WORKFLOW.read_text()
    helper = _step("install-termination-helper")
    record, quality = _step("caller-checks-outcome"), _step("run-quality")
    assert text.count("SIGNAL_PREDICATE") == 1
    assert "SIGNAL_PREDICATE" in helper["run"] and "CI-SLOT-MEM:" in helper["run"]
    assert "Nested make" in helper["run"]
    assert "SIGNAL_PREDICATE" not in quality["run"]
    assert '. "${RUNNER_TEMP}/gate_record_termination.sh"' in quality["run"]
    assert "gate_run_and_record ./scripts/gate-quality" in quality["run"]
    assert record["env"]["RUN_QUALITY_TERMINATION"] == "${{ steps.run-quality.outputs.termination }}"
    assert record["env"]["RUN_QUALITY_SIGNAL"] == "${{ steps.run-quality.outputs.signal }}"
    assert record["env"]["RUN_QUALITY_EXIT_CODE"] == "${{ steps.run-quality.outputs.exit_code }}"
    assert "caller_checks=signal_terminated" in record["run"]
    step = next(s for s in raw["jobs"]["gate"]["steps"] if s.get("id") == "aggregate-required-verdict")
    assert '--caller-signal "$QUALITY_CALLER_SIGNAL"' in step["run"]
    assert step["env"]["QUALITY_CALLER_SIGNAL"] == "${{ needs.quality.outputs.caller_signal }}"
    publish = next(s for s in raw["jobs"]["gate"]["steps"] if s.get("name") == "Publish gate status panel")
    assert "--publish-only" in publish["run"]
    assert "--caller-signal" not in publish["run"]


# ── producer: the helper runs the real run: blocks under `bash -e` ────────

def test_sigterm_producer_writes_signal_terminated(tmp_path):
    cwd = tmp_path / "src"
    _write_entry(cwd)
    _makefile(cwd, _SIGTERM_MAKE_RECIPE)
    completed, outputs = _run_entry(tmp_path / "out", cwd)
    assert completed.returncode != 0
    assert "Error 143" in completed.stdout + completed.stderr
    assert outputs["termination"] == "signal_terminated"
    assert outputs["signal"] == "15"


def test_direct_sigterm_producer_writes_signal_terminated(tmp_path):
    cwd = tmp_path / "src"
    _write_entry(cwd, "kill -TERM $$")
    completed, outputs = _run_entry(tmp_path / "out", cwd)
    assert completed.returncode == 143
    assert outputs == {"termination": "signal_terminated", "signal": "15", "exit_code": "143"}


def test_exit_1_producer_stays_failed(tmp_path):
    cwd = tmp_path / "src"
    _write_entry(cwd, "exit 1")
    completed, outputs = _run_entry(tmp_path / "out", cwd)
    assert completed.returncode == 1
    assert outputs == {"termination": "failed", "signal": "0", "exit_code": "1"}


@pytest.mark.parametrize("use_make", [False, True])
def test_passing_producer_writes_passed(tmp_path, use_make):
    cwd = tmp_path / "src"
    if use_make:
        _write_entry(cwd)
        _makefile(cwd, "true")
    else:
        _write_entry(cwd, "exit 0")
    completed, outputs = _run_entry(tmp_path / "out", cwd)
    assert completed.returncode == 0
    assert outputs == {"termination": "passed", "signal": "0", "exit_code": "0"}


# ── record step: priority and counter-examples ────────────────────────────

def test_make_error_1_stays_failed(tmp_path):
    cwd = tmp_path / "src"
    _write_entry(cwd)
    _makefile(cwd, "sh -c 'exit 1'")
    completed, outputs = _run_entry(tmp_path / "out", cwd)
    assert completed.returncode != 0
    assert "Error 1" in completed.stdout + completed.stderr
    assert outputs["termination"] == "failed" and outputs["signal"] == "0"
    record = _run_record(tmp_path / "record", quality_outcome="failure", quality_out=outputs)
    assert record["caller_checks"] == "failed"
    agg, summary, terminal = _aggregate(tmp_path / "agg", record["caller_checks"], "")
    assert agg.returncode == 1
    assert (terminal["classification"], terminal["reason_code"]) == ("ci_failure", "quality_failure")
    assert "quality_failure" in summary


def test_missing_entry_is_a_caller_failure_not_infrastructure(tmp_path):
    detect = _run_step_as_actions(
        "quality-entry", tmp_path, cwd=tmp_path,
        env_extra={"GITHUB_OUTPUT": str(tmp_path / "detect-output"), "GATE_ARTIFACT_DIR": str(tmp_path / "artifacts")},
    )
    assert detect.returncode == 1, detect.stdout + detect.stderr
    assert _step("caller-checks-outcome")["env"]["QUALITY_ENTRY_OUTCOME"] == "${{ steps.quality-entry.outcome }}"
    record = _run_record(
        tmp_path / "record", entry_outcome="failure", quality_outcome="skipped",
        lint_retention_outcome="skipped", python_acyclicity_outcome="skipped",
    )
    assert record["caller_checks"] == "failed"
    agg, summary, terminal = _aggregate(tmp_path / "agg", record["caller_checks"], "")
    assert agg.returncode == 1
    assert (terminal["classification"], terminal["reason_code"]) == ("ci_failure", "quality_failure")
    assert "quality_failure" in summary


def test_entry_failure_without_signal_stays_failed(tmp_path):
    cwd = tmp_path / "src"
    _write_entry(cwd, "exit 1")
    completed, outputs = _run_entry(tmp_path / "entry", cwd)
    assert outputs["termination"] == "failed"
    record = _run_record(
        tmp_path / "record", quality_outcome="failure", quality_out=outputs,
    )
    assert record["caller_checks"] == "failed"


# ── artifact retention lint feeds caller checks (gate-hub#2419) ───────────

def test_retention_lint_step_is_wired_into_caller_checks():
    steps = _load()["jobs"]["quality"]["steps"]
    ids = [s.get("id") for s in steps]
    lint_idx = ids.index("artifact-retention-lint")
    source_idx = next(
        i for i, s in enumerate(steps)
        if s.get("name") == "Checkout gate actions at this workflow's own commit"
    )
    remove_idx = next(
        i for i, s in enumerate(steps)
        if str(s.get("name", "")).startswith("Remove gate action source before caller checks")
    )
    # Must run while _gate-action-src is still present.
    assert source_idx < lint_idx < remove_idx
    step = steps[lint_idx]
    assert step["uses"] == "./_gate-action-src/.github/actions/artifact-retention-lint"
    assert step["with"]["scan-root"] == "${{ github.workspace }}"
    record = _step("caller-checks-outcome")
    assert record["env"]["RETENTION_LINT_OUTCOME"] == "${{ steps.artifact-retention-lint.outcome }}"
    assert "$RETENTION_LINT_OUTCOME" in record["run"]


def test_retention_lint_failure_forces_caller_checks_failed(tmp_path):
    record = _run_record(tmp_path / "record", lint_retention_outcome="failure")
    assert record["caller_checks"] == "failed"


def test_retention_lint_failure_outranks_test_signal(tmp_path):
    cwd = tmp_path / "src"
    _write_entry(cwd)
    _makefile(cwd, _SIGTERM_MAKE_RECIPE)
    completed, outputs = _run_entry(tmp_path / "out", cwd)
    assert completed.returncode != 0
    assert outputs["termination"] == "signal_terminated"
    record = _run_record(
        tmp_path / "record", quality_outcome="failure", quality_out=outputs,
        lint_retention_outcome="failure",
    )
    # A retention violation is other_failed: caller_checks must stay failed,
    # never reclassify a red PR as quality infra.
    assert record["caller_checks"] == "failed"


def test_retention_lint_step_uses_continue_on_error():
    # A lint failure must NOT skip the caller's own quality steps (quality
    # entry / tests): continue-on-error keeps the job flowing while the step
    # outcome stays "failure" for caller-checks-outcome to record.
    step = _step("artifact-retention-lint")
    assert step.get("continue-on-error") is True, (
        "retention lint failure would skip every later non-always() quality "
        "step; the author would never see their test results in the same run"
    )
    record = _step("caller-checks-outcome")
    assert "$RETENTION_LINT_OUTCOME" in record["run"]


def test_caller_checks_enforcement_is_the_last_quality_step():
    quality = _load()["jobs"]["quality"]
    steps = quality["steps"]
    enforce = _step("enforce-caller-checks")
    assert steps[-2]["name"] == "Warn on quality reuse receipt upload failure"
    assert steps[-1] == enforce
    ids = [step.get("id") for step in steps]
    assert ids.index("artifact-retention-lint") < ids.index("run-quality") < ids.index("caller-checks-outcome")
    assert enforce["if"] == "${{ !cancelled() && steps.caller-checks-outcome.outputs.caller_checks == 'failed' }}"
    assert enforce.get("continue-on-error", False) is False
    assert quality.get("continue-on-error", False) is False


def test_retention_lint_failure_blocks_quality_after_passing_tests(tmp_path):
    cwd = tmp_path / "src"
    _write_entry(cwd)
    _makefile(cwd, "true")
    workflows = cwd / ".github/workflows"
    workflows.mkdir(parents=True)
    workflow = workflows / "release.yml"
    workflow.write_text(
        "jobs:\n  release:\n    steps:\n      - uses: actions/upload-artifact@v4\n"
        "        with:\n          path: dist/\n",
    )
    lint = subprocess.run(
        [sys.executable, str(REPO_ROOT / ".github/actions/artifact-retention-lint/lint_retention.py"), str(cwd)],
        cwd=cwd, capture_output=True, text=True, check=False,
    )
    assert lint.returncode == 1, lint.stderr
    assert "retention-days" in lint.stdout + lint.stderr
    tests, outputs = _run_entry(tmp_path / "tests", cwd)
    assert tests.returncode == 0 and outputs["termination"] == "passed"
    record = _run_record(
        tmp_path / "record", quality_out=outputs, lint_retention_outcome="failure",
    )
    assert record["caller_checks"] == "failed"
    enforce = _run_step_as_actions("enforce-caller-checks", tmp_path, cwd)
    assert enforce.returncode == 1
    assert "::error::GATE-CALLER-CHECKS-FAILED" in enforce.stdout
    agg, _, terminal = _aggregate(tmp_path / "agg", record["caller_checks"], "")
    assert agg.returncode == 1
    assert (terminal["classification"], terminal["reason_code"], terminal["gate_result"]) == (
        "ci_failure", "quality_failure", "fail",
    )


# ── e2e: SIGTERM'd subprocess → GITHUB_OUTPUT bytes → aggregate.py ───────

def test_e2e_entry_sigterm_reaches_quality_infra(tmp_path):
    cwd = tmp_path / "src"
    _write_entry(cwd)
    _makefile(cwd, _SIGTERM_MAKE_RECIPE)
    entry_run, entry_out = _run_entry(tmp_path / "entry", cwd)
    assert entry_run.returncode != 0
    assert entry_out["termination"] == "signal_terminated" and entry_out["signal"] == "15"
    record = _run_record(
        tmp_path / "record", quality_outcome="failure", quality_out=entry_out,
    )
    assert record["caller_checks"] == "signal_terminated" and record["caller_signal"] == "15"
    assert record["caller_exit_code"] == entry_out["exit_code"] == str(entry_run.returncode)
    agg, summary, terminal = _aggregate(
        tmp_path / "agg", record["caller_checks"], record["caller_signal"],
    )
    assert agg.returncode == 1
    assert terminal["gate_result"] == "unavailable"
    assert (terminal["classification"], terminal["reason_code"]) == ("review_unavailable", "quality_infra")
    assert "signal 15" in summary and "quality_infra" in summary
