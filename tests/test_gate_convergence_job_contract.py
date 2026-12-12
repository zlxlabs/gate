"""Structural and execution-level contracts for gate-v2's `convergence` job.

`convergence` is a signal-only job: it runs gate-hub's
`scripts/review/review-convergence-advisor` (from the published hub snapshot,
never from PR code) only when this round's `primary` verdict is failure, and
publishes the advisor's three-value verdict as its own check
(`gate / convergence`, written by the GitHub Actions platform from the job
name) for agent-config's resume-stop gate (agent-config#9572).

Two invariants make it safe to add to a workflow every caller pins:
advisory isolation — the job never enters the `gate` aggregator's `needs`, so
a red advisor cannot block a merge, and the guard shape — no run for draft /
fork / hosted / dependabot / invalid author, and none when primary did not
fail. success ⇔ (entry exit 0 AND first summary line
`CONVERGENCE-VERDICT converging`); patch_chasing / uncertain / any exception
is a failure with a grep-able `CONVERGENCE-JOB-ERROR:` reason.
"""
from pathlib import Path

import os
import subprocess

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"
HEAD_SHA = "h" * 40
ENTRY = "scripts/review/review-convergence-advisor"
VERDICT_RE = "CONVERGENCE-VERDICT (converging|patch_chasing|uncertain)"
PARSED_VERDICTS = {
    "CONVERGENCE-VERDICT converging": "converging",
    "CONVERGENCE-VERDICT patch_chasing": "patch_chasing",
    "CONVERGENCE-VERDICT uncertain": "uncertain",
}

STUB_SOURCE = '''import os
import sys

record_path = os.environ.get("FAKE_ENTRY_ARGV_RECORD")
if record_path:
    with open(record_path, "w", encoding="utf-8") as record:
        record.write(" ".join(sys.argv[1:]))
with open(os.environ["GITHUB_STEP_SUMMARY"], "w", encoding="utf-8") as summary:
    summary.write(os.environ.get("FAKE_SUMMARY_TEXT", ""))
sys.stderr.write(os.environ.get("FAKE_ERROR_TEXT", ""))
sys.exit(int(os.environ.get("FAKE_ENTRY_EXIT", "0")))
'''


def _jobs():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _job():
    return _jobs()["convergence"]


def _step():
    job = _job()
    assert len(job["steps"]) == 1
    return job["steps"][0]


# ── structural contracts ─────────────────────────────────────────────────


def test_convergence_job_runs_only_after_a_failed_primary():
    jobs = _jobs()
    primary = jobs["primary"]
    job = jobs["convergence"]
    # `needs` must list ONLY direct dependencies: the needs context does not
    # expose indirect ones, and the job's verdict input is primary's result.
    assert job["needs"] == ["primary"]
    # The classifier guards are primary's own responsibility: a primary that
    # ran and failed already satisfied them, so convergence re-checks only the
    # guards it can still observe on its own dependencies.
    expected_if = primary["if"].replace(
        "${{ ", "${{ always() && needs.primary.result == 'failure' && "
    ).replace(
        "needs.classify_pr_paths.outputs.review_expected != 'false' && ", ""
    )
    assert job["if"] == expected_if
    assert (
        "always() && needs.primary.result == 'failure'" in job["if"]
    )
    for guard in (
        "github.event.pull_request.draft != true",
        "github.event.pull_request.head.repo.full_name == github.repository",
        "inputs.runner == 'self'",
        "toJSON(github.event.pull_request.user.login) != '\"dependabot[bot]\"'",
    ):
        assert guard in job["if"], guard


def test_convergence_is_advisory_and_never_reddens_the_required_gate():
    jobs = _jobs()
    assert jobs["convergence"]["continue-on-error"] is True
    assert jobs["gate"]["needs"] == [
        "quality", "primary", "classify_pr_paths", "reply_arbiter_enforce",
    ]
    for name, job in jobs.items():
        if name == "convergence":
            continue
        assert "convergence" not in set(job.get("needs", [])), name


def test_convergence_runs_on_the_same_review_lane_as_advisor():
    jobs = _jobs()
    assert jobs["convergence"]["runs-on"] == jobs["advisor"]["runs-on"]
    assert jobs["convergence"]["timeout-minutes"] == jobs["advisor"]["timeout-minutes"]


def test_convergence_step_invokes_the_published_hub_entry():
    step = _step()
    run = step["run"]
    assert step.get("continue-on-error") is not True
    assert f'"scripts/review/review-convergence-advisor"' in run
    assert "hub_dir" in run  # entry resolved under the hub snapshot dir
    assert VERDICT_RE in run
    assert "re.fullmatch" in run
    assert 'if verdict != "converging" or exit_code != "0"' in run
    assert 'line.startswith(("CONVERGENCE-", "REVIEW-CONVERGENCE-"))' in run
    assert "CONVERGENCE-JOB-ERROR: reason=" in run
    assert "except Exception" in run
    assert step["env"]["GATE_HUB_DIR"] == "/opt/gate-hub"
    assert step["env"]["GH_REPO"] == "${{ github.repository }}"


# ── execution-level contracts (stub hub snapshot) ────────────────────────


def _make_hub(tmp_path):
    review = tmp_path / "scripts" / "review"
    review.mkdir(parents=True)
    entry = review / "review-convergence-advisor"
    entry.write_text(STUB_SOURCE, encoding="utf-8")
    entry.chmod(0o755)
    return tmp_path


def _run_step(tmp_path, *, extra_env, summary, cwd=REPO_ROOT, hub=None,
              github_expressions=None):
    env = dict(os.environ)
    env.pop("GH_REPO", None)
    for key, value in (_step().get("env") or {}).items():
        rendered = str(value)
        for expr, replacement in (github_expressions or {}).items():
            rendered = rendered.replace(expr, replacement)
        env[key] = rendered
    env["GATE_HUB_DIR"] = str(hub if hub is not None else _make_hub(tmp_path / "hub"))
    env["GITHUB_STEP_SUMMARY"] = str(summary)
    env.update(extra_env)
    return subprocess.run(
        ["bash", "-c", _step()["run"]], cwd=cwd, env=env,
        capture_output=True, text=True, check=False,
    )


def _run_convergence(tmp_path, *, summary_text=None, exit_code=0, error_text="",
                     cwd=REPO_ROOT, hub=None):
    summary = tmp_path / "summary.md"
    proc = _run_step(
        tmp_path,
        extra_env={
            "FAKE_SUMMARY_TEXT": summary_text or "",
            "FAKE_ENTRY_EXIT": str(exit_code),
            "FAKE_ERROR_TEXT": error_text,
            "REPOSITORY": "zlxlabs/caller", "PR_NUMBER": "42",
            "HEAD_SHA": HEAD_SHA, "GH_TOKEN": "stub-token",
        },
        summary=summary, cwd=cwd, hub=hub,
    )
    return proc, summary.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "first_line,exit_code,expect_success",
    [
        ("CONVERGENCE-VERDICT converging", 0, True),
        ("CONVERGENCE-VERDICT patch_chasing", 0, False),
        ("CONVERGENCE-VERDICT uncertain", 0, False),
        ("not a verdict line", 0, False),
        ("", 0, False),
        ("CONVERGENCE-VERDICT converging", 3, False),  # exit 0 is required
    ],
)
def test_convergence_job_succeeds_only_on_converging_with_exit_zero(
    tmp_path, first_line, exit_code, expect_success,
):
    proc, summary = _run_convergence(
        tmp_path, summary_text=f"{first_line}\n" if first_line else "",
        exit_code=exit_code,
    )
    expected_verdict = PARSED_VERDICTS.get(first_line, "error")
    last_line = summary.strip().splitlines()[-1]
    result_line = (
        f"CONVERGENCE-RESULT verdict={expected_verdict} exit={exit_code} "
        f"head={HEAD_SHA}"
    )
    assert last_line == result_line
    assert result_line in proc.stdout
    error_lines = [
        line for line in summary.splitlines()
        if line.startswith("CONVERGENCE-JOB-ERROR: reason=")
    ]
    if expect_success:
        assert proc.returncode == 0, proc.stderr
        assert error_lines == []
    else:
        assert proc.returncode != 0
        assert error_lines
        # every failure reason is mirrored into the job log as well
        assert all(line in proc.stdout for line in error_lines)


def test_convergence_job_keeps_the_advisors_verdict_reason_and_evidence(
    tmp_path,
):
    summary_text = (
        "CONVERGENCE-VERDICT patch_chasing\n"
        "理由: 同一断言连续三轮失败，修复未触及断言\n"
        "证据: gate-hub run 12345 summary artifact gate-run-12345\n"
    )
    proc, summary = _run_convergence(tmp_path, summary_text=summary_text)
    assert proc.returncode != 0
    # the three-value verdict原文 plus the advisor's reason and evidence
    # location survive into the step summary unchanged
    assert summary_text in summary
    assert (
        "CONVERGENCE-JOB-ERROR: reason=verdict_not_converging "
        "verdict=patch_chasing" in summary
    )
    logged = [
        line for line in proc.stdout.splitlines()
        if line.startswith("CONVERGENCE-SUMMARY: ")
    ]
    assert logged == [
        "CONVERGENCE-SUMMARY: CONVERGENCE-VERDICT patch_chasing",
        "CONVERGENCE-SUMMARY: 理由: 同一断言连续三轮失败，修复未触及断言",
        "CONVERGENCE-SUMMARY: 证据: gate-hub run 12345 summary artifact gate-run-12345",
    ]


def test_convergence_step_passes_the_pr_number_to_the_entry(tmp_path):
    argv_record = tmp_path / "argv.txt"
    workdir = tmp_path / "non-git-workdir"
    workdir.mkdir()
    assert subprocess.run(
        ["git", "rev-parse", "--git-dir"], cwd=workdir, capture_output=True,
    ).returncode != 0
    summary = tmp_path / "summary.md"
    proc = _run_step(
        tmp_path,
        extra_env={
            "FAKE_SUMMARY_TEXT": "CONVERGENCE-VERDICT converging\n",
            "FAKE_ENTRY_EXIT": "0",
            "FAKE_ERROR_TEXT": "",
            "FAKE_ENTRY_ARGV_RECORD": str(argv_record),
            "PR_NUMBER": "9572",
            "HEAD_SHA": HEAD_SHA,
            "GH_TOKEN": "stub-token",
        },
        summary=summary,
        cwd=workdir,
        github_expressions={"${{ github.repository }}": "zlxlabs/agent-config"},
    )
    assert proc.returncode == 0, proc.stderr
    assert argv_record.read_text(encoding="utf-8") == "9572"


def test_convergence_job_fails_loudly_when_the_entry_is_missing(tmp_path):
    missing_hub = tmp_path / "missing-hub"
    missing_hub.mkdir()
    proc, summary = _run_convergence(tmp_path, hub=missing_hub)
    assert proc.returncode != 0
    last_line = summary.strip().splitlines()[-1]
    assert last_line.startswith("CONVERGENCE-RESULT verdict=error exit=")
    assert last_line.endswith(f"head={HEAD_SHA}")
    assert (
        "CONVERGENCE-JOB-ERROR: reason=advisor_failed type=FileNotFoundError"
    ) in summary
    # the failure stays greppable in the job log, not only in the summary
    assert (
        "CONVERGENCE-JOB-ERROR: reason=advisor_failed type=FileNotFoundError"
    ) in proc.stdout


def test_convergence_job_never_lets_error_lines_inject_workflow_commands(tmp_path):
    proc, summary = _run_convergence(
        tmp_path,
        summary_text="CONVERGENCE-VERDICT converging\n",
        error_text=(
            "REVIEW-CONVERGENCE-ERROR: pwned%0A::error::annotation\r\n"
            "::error::raw-line\n"
            "ordinary stderr line\n"
        ),
    )
    assert proc.returncode == 0, proc.stderr
    # % is stripped so the runner cannot decode %0A into a fresh command line
    assert (
        "::warning::REVIEW-CONVERGENCE-ERROR: pwned0A::error::annotation"
    ) in proc.stdout
    log_lines = (proc.stdout + proc.stderr).splitlines()
    assert not any(line.startswith("::error::") for line in log_lines)
    # lines the entry did not prefix with its own anchor never reach the log
    assert "ordinary stderr line" not in proc.stdout + proc.stderr
    # the summary keeps the raw entry-derived line; only the log is sanitized
    assert "REVIEW-CONVERGENCE-ERROR: pwned%0A::error::annotation" in summary
