"""Structural and execution-level contracts for gate-v2's `convergence` job.

`convergence` is a signal-only job: it runs gate-hub's
`scripts/review/review-convergence-advisor` (from the published hub snapshot,
never from PR code) only when this round's `primary` verdict is failure, and
publishes the advisor's three-value verdict as its own check
(`gate / convergence`, written by the GitHub Actions platform from the job
name) for agent-config's resume-stop gate (agent-config#9572).

Invariants that make it safe to add to a workflow every caller pins:

- advisory isolation — the job never enters the `gate` aggregator's `needs`, so
  a red advisor cannot block a merge (and no job-level `continue-on-error` may
  mask its own check-run either);
- the guard shape — no run for draft / fork / hosted / dependabot / invalid
  author, and none when primary did not fail;
- immutable input — the verdict is computed from THIS run's head only, handed
  to the entry as `HEAD_SHA`. The job never reads the PR's live head
  (`pulls/<pr>`), because that value moves: sampling it before/after the entry
  leaves windows (a push that reverts, an empty read) in which another head's
  convergence state would be published under this run's check;
- the entry reports back the head it analysed (`CONVERGENCE-HEAD <sha>`, second
  summary line) and a run only succeeds when that line equals the run's head
  verbatim — passing `HEAD_SHA` in does not prove the entry used it.

Operationally the job must also stay bounded and reapable: the entry's stdout /
stderr go to temp files and only a bounded tail is read for diagnostics, and on
timeout the entry's whole process group (it starts a new session) is killed
before the `CONVERGENCE-JOB-ERROR` and `CONVERGENCE-RESULT` lines are emitted.

success ⇔ (entry exit 0 AND first summary line `CONVERGENCE-VERDICT
converging` AND second summary line `CONVERGENCE-HEAD <this run's head>`);
patch_chasing / uncertain / an unbound head / any exception is a failure with a
grep-able `CONVERGENCE-JOB-ERROR:` reason.
"""
from pathlib import Path

import os
import re
import subprocess
import time

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"
HEAD_SHA = "h" * 40
OTHER_HEAD_SHA = "f" * 40
ENTRY = "scripts/review/review-convergence-advisor"
VERDICT_RE = "CONVERGENCE-VERDICT (converging|patch_chasing|uncertain)"
PARSED_VERDICTS = {
    "CONVERGENCE-VERDICT converging": "converging",
    "CONVERGENCE-VERDICT patch_chasing": "patch_chasing",
    "CONVERGENCE-VERDICT uncertain": "uncertain",
}
# Wall-clock the step keeps after the entry subprocess expires, for reading the
# summary, printing CONVERGENCE-JOB-ERROR and writing the final
# CONVERGENCE-RESULT line.
PARSE_MARGIN_SECONDS = 120
TAIL_BYTES_CONSTANT = "ENTRY_OUTPUT_TAIL_BYTES"

STUB_SOURCE = '''import os
import subprocess
import sys
import time

record_path = os.environ.get("FAKE_ENTRY_ARGV_RECORD")
if record_path:
    with open(record_path, "w", encoding="utf-8") as record:
        record.write(" ".join(sys.argv[1:]))
env_path = os.environ.get("FAKE_ENTRY_ENV_RECORD")
if env_path:
    with open(env_path, "w", encoding="utf-8") as record:
        for key in ("HEAD_SHA", "PR_NUMBER", "REPOSITORY"):
            record.write(f"{key}={os.environ.get(key, '')}\\n")
child_marker = os.environ.get("FAKE_ENTRY_CHILD_MARKER")
if child_marker:
    # A descendant in the entry's own process group that outlives a kill of the
    # direct child only: it proves the timeout path reaps the group.
    subprocess.Popen([
        sys.executable, "-c",
        "import sys, time\\ntime.sleep(float(sys.argv[2]))\\n"
        "open(sys.argv[1], 'a').write('ALIVE')",
        child_marker, os.environ.get("FAKE_ENTRY_CHILD_SLEEP", "2"),
    ])
time.sleep(float(os.environ.get("FAKE_ENTRY_SLEEP", "0")))
with open(os.environ["GITHUB_STEP_SUMMARY"], "w", encoding="utf-8") as summary:
    summary.write(os.environ.get("FAKE_SUMMARY_TEXT", ""))
# Chatty entries write diagnostics before and after a large blob of noise, so a
# bounded tail read can be told apart from an unbounded one.
sys.stderr.write(os.environ.get("FAKE_ERROR_HEAD", ""))
noise_bytes = int(os.environ.get("FAKE_ERROR_NOISE_BYTES", "0") or "0")
if noise_bytes:
    noise_line = "noise-" + "x" * 200 + "\\n"
    sys.stderr.write(noise_line * (noise_bytes // len(noise_line) + 1))
sys.stderr.write(os.environ.get("FAKE_ERROR_TEXT", ""))
sys.exit(int(os.environ.get("FAKE_ENTRY_EXIT", "0")))
'''

# The job must not bind its verdict to the live PR head. Any
# `gh api repos/<repo>/pulls/<pr>` read means that regression is back, so the
# stub records the call and fails loudly instead of serving a head.
GH_STUB_SOURCE = '''#!/usr/bin/env python3
import os
import sys

with open(os.environ["FAKE_GH_ENDPOINTS"], "a", encoding="utf-8") as endpoints:
    endpoints.write(" ".join(sys.argv[1:]) + "\\n")
sys.stderr.write("gh: the convergence job must not read the live PR head\\n")
sys.exit(1)
'''


def _jobs():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _job():
    return _jobs()["convergence"]


def _step():
    job = _job()
    assert len(job["steps"]) == 1
    return job["steps"][0]


def _summary(*, first_line="CONVERGENCE-VERDICT converging", head_line=None,
             extra_lines=()):
    """Compose an entry summary: verdict first, then the analysed head."""
    if head_line is None:
        head_line = f"CONVERGENCE-HEAD {HEAD_SHA}"
    lines = [first_line]
    if head_line:
        lines.append(head_line)
    lines.extend(extra_lines)
    return "\n".join(lines) + "\n"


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
    # No continue-on-error (feedback correctness-convergence-failure-masked): a
    # job-level mask can hide a non-converging verdict from the check-run, and
    # the sibling `advisor` job does not mask either. Isolation comes from the
    # aggregator's needs, not from hiding this job's conclusion.
    assert jobs["convergence"].get("continue-on-error") is None
    assert "continue-on-error" not in str(jobs["convergence"])
    assert jobs["gate"]["needs"] == [
        "quality", "primary", "classify_pr_paths", "reply_arbiter_enforce",
    ]
    for name, job in jobs.items():
        if name == "convergence":
            continue
        assert "convergence" not in set(job.get("needs", [])), name


def test_convergence_never_reads_the_live_pr_head():
    run = _step()["run"]
    # feedback correctness-convergence-unbound-pr-head: the fix is to remove the
    # mutable input, not to sample it more carefully. No PR read, no sampling
    # bookkeeping, no head consistency verdict of any kind.
    assert "pulls/" not in run
    assert '"gh", "api"' not in run
    for gone in ("head_before", "head_after", "head_moved", "pr_head_sha"):
        assert gone not in run, gone
    # the immutable input is this run's head, taken from the event and handed to
    # the entry explicitly rather than inherited by accident
    assert 'head_sha = os.environ["HEAD_SHA"]' in run
    assert 'advisor_env["HEAD_SHA"] = head_sha' in run
    assert "head={head_sha}" in run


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
    assert step["env"]["HEAD_SHA"] == "${{ github.event.pull_request.head.sha }}"
    assert step["env"]["GH_REPO"] == "${{ github.repository }}"
    assert step["env"]["REPOSITORY"] == "${{ github.repository }}"
    assert step["env"]["GH_TOKEN"] == "${{ github.token }}"


def test_convergence_step_bounds_entry_output_and_reaps_its_process_group():
    run = _step()["run"]
    # reliability-convergence-unbounded-stderr: stdout/stderr go to temp files
    # and only a bounded tail is read, so a chatty entry cannot accumulate in
    # memory and diagnostics survive a killed entry.
    assert "stderr=subprocess.PIPE" not in run
    assert "stdout=subprocess.DEVNULL, stderr=subprocess.PIPE" not in run
    assert 'stdout=out_handle, stderr=err_handle' in run
    assert "read_tail(entry_stderr, ENTRY_OUTPUT_TAIL_BYTES)" in run
    assert re.search(r"ENTRY_OUTPUT_TAIL_BYTES = (\d+)", run)
    # reliability-convergence-timeout-descendants: the entry runs in its own
    # session and the timeout path kills the whole group, not just the child.
    assert "start_new_session=True" in run
    assert "os.killpg(process.pid, signum)" in run
    assert "terminate_entry(process)" in run


# ── execution-level contracts (stub hub snapshot) ────────────────────────


def _make_hub(tmp_path):
    review = tmp_path / "scripts" / "review"
    review.mkdir(parents=True)
    entry = review / "review-convergence-advisor"
    entry.write_text(STUB_SOURCE, encoding="utf-8")
    entry.chmod(0o755)
    return tmp_path


def _make_gh(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    gh = bin_dir / "gh"
    gh.write_text(GH_STUB_SOURCE, encoding="utf-8")
    gh.chmod(0o755)
    return bin_dir


def _run_step(tmp_path, *, extra_env, summary, cwd=REPO_ROOT, hub=None,
              github_expressions=None, run_text=None):
    env = dict(os.environ)
    env.pop("GH_REPO", None)
    for key, value in (_step().get("env") or {}).items():
        rendered = str(value)
        for expr, replacement in (github_expressions or {}).items():
            rendered = rendered.replace(expr, replacement)
        env[key] = rendered
    env["GATE_HUB_DIR"] = str(hub if hub is not None else _make_hub(tmp_path / "hub"))
    env["GITHUB_STEP_SUMMARY"] = str(summary)
    env["FAKE_GH_ENDPOINTS"] = str(tmp_path / "gh-endpoints.txt")
    # a `gh` that fails if it is ever invoked: the job must never read the PR
    env["PATH"] = f"{_make_gh(tmp_path)}:{os.environ['PATH']}"
    env.update(extra_env)
    script = _step()["run"] if run_text is None else run_text
    return subprocess.run(
        ["bash", "-c", script], cwd=cwd, env=env,
        capture_output=True, text=True, check=False,
    )


def _run_convergence(tmp_path, *, summary_text=None, exit_code=0, error_text="",
                     cwd=REPO_ROOT, hub=None, run_text=None, extra_env=None):
    summary = tmp_path / "summary.md"
    env = {
        "FAKE_SUMMARY_TEXT": _summary() if summary_text is None else summary_text,
        "FAKE_ENTRY_EXIT": str(exit_code),
        "FAKE_ERROR_TEXT": error_text,
        "REPOSITORY": "zlxlabs/caller", "PR_NUMBER": "42",
        "HEAD_SHA": HEAD_SHA, "GH_TOKEN": "stub-token",
    }
    env.update(extra_env or {})
    proc = _run_step(
        tmp_path, extra_env=env, summary=summary, cwd=cwd, hub=hub,
        run_text=run_text,
    )
    return proc, summary.read_text(encoding="utf-8")


def _shrink_entry_timeout(run):
    """Rewrite the entry timeout literal to 1s, leaving the code path intact."""
    match = re.search(r"ENTRY_TIMEOUT_SECONDS = (\d+)", run)
    assert match, "the entry timeout must stay a named, greppable budget"
    timeout_seconds = int(match.group(1))
    shrunk = run.replace(
        f"ENTRY_TIMEOUT_SECONDS = {timeout_seconds}", "ENTRY_TIMEOUT_SECONDS = 1",
    )
    assert shrunk != run
    return timeout_seconds, shrunk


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
    summary_text = _summary(first_line=first_line) if first_line else ""
    proc, summary = _run_convergence(
        tmp_path, summary_text=summary_text, exit_code=exit_code,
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


@pytest.mark.parametrize(
    "head_line,expect_success",
    [
        (f"CONVERGENCE-HEAD {HEAD_SHA}", True),
        (f"CONVERGENCE-HEAD {OTHER_HEAD_SHA}", False),
        ("", False),  # the entry never reported a head
    ],
)
def test_convergence_job_requires_the_entry_to_report_this_runs_head(
    tmp_path, head_line, expect_success,
):
    """feedback correctness-convergence-entry-head-binding, three states.

    Handing HEAD_SHA to the entry does not prove the entry analysed it: the
    summary's second line must echo this run's head verbatim, and converging
    never survives a missing or foreign head.
    """
    proc, summary = _run_convergence(
        tmp_path, summary_text=_summary(head_line=head_line),
    )
    if expect_success:
        assert proc.returncode == 0, proc.stdout + proc.stderr
        assert "head_unbound" not in summary
        last_line = summary.strip().splitlines()[-1]
        assert last_line == (
            f"CONVERGENCE-RESULT verdict=converging exit=0 head={HEAD_SHA}"
        )
        return
    assert proc.returncode != 0
    bound_line = (
        "CONVERGENCE-JOB-ERROR: reason=head_unbound "
        f"actual={head_line or '-'} expected=CONVERGENCE-HEAD {HEAD_SHA}"
    )
    assert bound_line in summary
    assert bound_line in proc.stdout
    # a converging verdict for an unbound head is never published as success
    last_line = summary.strip().splitlines()[-1]
    assert last_line == (
        f"CONVERGENCE-RESULT verdict=error exit=0 head={HEAD_SHA}"
    )


def test_convergence_job_keeps_the_advisors_verdict_reason_and_evidence(
    tmp_path,
):
    summary_text = _summary(
        first_line="CONVERGENCE-VERDICT patch_chasing",
        extra_lines=(
            "理由: 同一断言连续三轮失败，修复未触及断言",
            "证据: gate-hub run 12345 summary artifact gate-run-12345",
        ),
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
        f"CONVERGENCE-SUMMARY: CONVERGENCE-HEAD {HEAD_SHA}",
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
            "FAKE_SUMMARY_TEXT": _summary(),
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
        summary_text=_summary(),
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


def test_convergence_job_hands_the_run_head_to_the_entry_and_reads_no_pr_head(
    tmp_path,
):
    """The verdict input is HEAD_SHA; the live PR head is never consulted.

    A stuck `gh` on PATH stands in for both failure modes of the removed
    sampling: if the job still read `pulls/<pr>`, this run would end in
    verdict=error (and the entry would never be reached).
    """
    argv_record = tmp_path / "argv.txt"
    env_record = tmp_path / "entry-env.txt"
    summary = tmp_path / "summary.md"
    proc = _run_step(
        tmp_path,
        extra_env={
            "FAKE_SUMMARY_TEXT": _summary(),
            "FAKE_ENTRY_EXIT": "0",
            "FAKE_ERROR_TEXT": "",
            "FAKE_ENTRY_ARGV_RECORD": str(argv_record),
            "FAKE_ENTRY_ENV_RECORD": str(env_record),
            "REPOSITORY": "zlxlabs/caller", "PR_NUMBER": "42",
            "HEAD_SHA": HEAD_SHA, "GH_TOKEN": "stub-token",
        },
        summary=summary,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert argv_record.read_text(encoding="utf-8") == "42"
    # the entry sees this run's head, verbatim, plus the repo/PR it must analyse
    assert env_record.read_text(encoding="utf-8").splitlines() == [
        f"HEAD_SHA={HEAD_SHA}",
        "PR_NUMBER=42",
        "REPOSITORY=zlxlabs/caller",
    ]
    # ... and the PR object was never fetched: the mutable value is gone
    assert not (tmp_path / "gh-endpoints.txt").exists()
    last_line = summary.read_text(encoding="utf-8").strip().splitlines()[-1]
    assert last_line == (
        f"CONVERGENCE-RESULT verdict=converging exit=0 head={HEAD_SHA}"
    )


def test_convergence_job_reads_only_a_bounded_stderr_tail(tmp_path):
    """reliability-convergence-unbounded-stderr."""
    early = "REVIEW-CONVERGENCE-ERROR: early-line\n"
    late = "REVIEW-CONVERGENCE-ERROR: late-line\n"
    proc, summary = _run_convergence(
        tmp_path,
        summary_text=_summary(),
        error_text=late,
        extra_env={
            "FAKE_ERROR_HEAD": early,
            # 1 MiB of noise between the two diagnostics: the tail (64 KiB) can
            # only reach the last one
            "FAKE_ERROR_NOISE_BYTES": str(1024 * 1024),
        },
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    # the tail reaches the last diagnostic line ...
    assert "::warning::REVIEW-CONVERGENCE-ERROR: late-line" in proc.stdout
    assert "REVIEW-CONVERGENCE-ERROR: late-line" in summary
    # ... and a line that fell out of the bounded window is never read at all
    assert "early-line" not in proc.stdout + proc.stderr
    assert "early-line" not in summary


def test_convergence_job_reports_a_hung_entry_within_the_timeout_budget(tmp_path):
    job = _job()
    run = _step()["run"]
    # feedback reliability-convergence-timeout-budget: the entry timeout plus the
    # parse/error margin has to fit inside the job's own timeout, or a hung entry
    # ends as a bare platform job timeout with no CONVERGENCE-JOB-ERROR and no
    # final CONVERGENCE-RESULT line.
    timeout_seconds, shrunk = _shrink_entry_timeout(run)
    assert timeout_seconds + PARSE_MARGIN_SECONDS < job["timeout-minutes"] * 60
    assert "timeout=ENTRY_TIMEOUT_SECONDS" in run
    argv_record = tmp_path / "argv.txt"
    proc, summary = _run_convergence(
        tmp_path,
        summary_text="",
        run_text=shrunk,
        extra_env={"FAKE_ENTRY_ARGV_RECORD": str(argv_record), "FAKE_ENTRY_SLEEP": "10"},
    )
    assert proc.returncode != 0
    # the entry did run — a hang is not resolved by skipping it
    assert argv_record.read_text(encoding="utf-8") == "42"
    assert (
        "CONVERGENCE-JOB-ERROR: reason=advisor_failed type=TimeoutExpired"
    ) in summary
    assert (
        "CONVERGENCE-JOB-ERROR: reason=advisor_failed type=TimeoutExpired"
    ) in proc.stdout
    # the last line still lands, so the check-run carries a reason
    assert summary.strip().splitlines()[-1] == (
        f"CONVERGENCE-RESULT verdict=error exit=1 head={HEAD_SHA}"
    )


def test_convergence_job_kills_the_whole_entry_process_group_on_timeout(tmp_path):
    """reliability-convergence-timeout-descendants."""
    _, shrunk = _shrink_entry_timeout(_step()["run"])
    child_marker = tmp_path / "descendant-alive.txt"
    proc, summary = _run_convergence(
        tmp_path,
        summary_text="",
        run_text=shrunk,
        extra_env={
            "FAKE_ENTRY_SLEEP": "10",
            "FAKE_ENTRY_CHILD_MARKER": str(child_marker),
            "FAKE_ENTRY_CHILD_SLEEP": "2",
        },
    )
    assert proc.returncode != 0
    assert (
        "CONVERGENCE-JOB-ERROR: reason=advisor_failed type=TimeoutExpired"
    ) in summary
    # the descendant would write its marker 2s after the 1s timeout: give it the
    # time it needs and assert the group kill (not just the direct child) got it
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        if child_marker.exists():
            break
        time.sleep(0.2)
    assert not child_marker.exists(), "entry descendant survived the timeout"
