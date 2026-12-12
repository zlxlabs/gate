"""Contract for gate-v2.yml's ``convergence`` job (agent-config#9572).

The job is a pure signal for agent-config's resume gate: when this run's
``primary`` failed, it runs the published gate-hub convergence advisor entry
and accepts success only when the entry's exit code AND the summary the entry
itself wrote agree — the same success 口径 the sibling ``advisor`` job uses
("exit 0 plus a parsable verdict line").

Three properties are load-bearing and all are locked below:

1. There is no Python wrapper. gate#547 and gate#548 each produced review
   findings that all landed inside a self-written wrapper (head sampling,
   output caps, process-group management, summary parsing). What stays is one
   entry invocation plus two bash comparisons against the summary head.
2. Success is fail-closed (gate#550 correctness-convergence-unvalidated-verdict):
   a non-zero entry must fail the job, and an exit-0 entry whose summary does
   not say ``CONVERGENCE-VERDICT converging`` must fail too. Every branch is
   exercised through the real ``run:`` text below.
3. The verdict is bound to THIS run's head (gate#550
   correctness-convergence-unbound-pr-head): the summary's second line must be
   ``CONVERGENCE-HEAD <HEAD_SHA>``, and HEAD_SHA is the run's own pull_request
   head — never a value re-read from the API at job time.
"""
import os
import subprocess
from pathlib import Path

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"

ENTRY = 'python3 "${GATE_HUB_DIR:-/opt/gate-hub}/scripts/review/review-convergence-advisor" "$PR_NUMBER"'
FIRST_LINE_CHECK = (
    '[ "$(printf \'%s\\n\' "$summary_head" | sed -n 1p)" = "CONVERGENCE-VERDICT converging" ]'
    ' || { echo "::error::CONVERGENCE-SUMMARY-MISMATCH: first line"; exit 1; }'
)
HEAD_LINE_CHECK = (
    '[ "$(printf \'%s\\n\' "$summary_head" | sed -n 2p)" = "CONVERGENCE-HEAD ${HEAD_SHA}" ]'
    ' || { echo "::error::CONVERGENCE-SUMMARY-MISMATCH: head line"; exit 1; }'
)
SUMMARY_HEAD = 'summary_head=$(head -n 2 "$GITHUB_STEP_SUMMARY" | head -c 4096)'

EXPECTED_ENV = {
    "GH_TOKEN": "${{ github.token }}",
    "REPOSITORY": "${{ github.repository }}",
    "PR_NUMBER": "${{ github.event.pull_request.number }}",
    "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
    "GATE_HUB_DIR": "/opt/gate-hub",
}

# The trigger condition, verbatim. The guards are copied from the same file's
# `advisor` job: draft, fork, hosted runner, empty/illegal author and
# dependabot never reach a self-hosted runner.
EXPECTED_IF = (
    "${{ always() && needs.primary.result == 'failure' && "
    "github.event.pull_request.draft != true && "
    "github.event.pull_request.head.repo.full_name == github.repository && "
    "inputs.runner == 'self' && "
    '''startsWith(toJSON(github.event.pull_request.user.login), '"') && '''
    '''endsWith(toJSON(github.event.pull_request.user.login), '"') && '''
    '''toJSON(github.event.pull_request.user.login) != '""' && '''
    """toJSON(github.event.pull_request.user.login) != '"dependabot[bot]"' }}"""
)

# Each guard as its own assertion, so a dropped/weakened clause names itself.
GUARD_CLAUSES = (
    ("status-function", "always()"),
    ("primary-failed", "needs.primary.result == 'failure'"),
    ("not-draft", "github.event.pull_request.draft != true"),
    ("same-repo", "github.event.pull_request.head.repo.full_name == github.repository"),
    ("self-runner", "inputs.runner == 'self'"),
    ("author-quoted", '''startsWith(toJSON(github.event.pull_request.user.login), '"')'''),
    ("author-quoted-end", '''endsWith(toJSON(github.event.pull_request.user.login), '"')'''),
    ("author-non-empty", '''toJSON(github.event.pull_request.user.login) != '""\''''),
    ("not-dependabot", """toJSON(github.event.pull_request.user.login) != '"dependabot[bot]"'"""),
)

HEAD_SHA = "a" * 40


def _jobs():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _convergence():
    return _jobs()["convergence"]


def _run_text():
    steps = _convergence()["steps"]
    assert len(steps) == 1
    return steps[0]["run"]


# ── structural contracts ─────────────────────────────────────────────────


def test_convergence_is_one_step_that_invokes_the_entry_then_rechecks_the_summary():
    steps = _convergence()["steps"]
    assert len(steps) == 1
    assert set(steps[0]) == {"name", "env", "run"}
    lines = _run_text().strip().splitlines()
    # the entry invocation is the FIRST line: nothing runs (and nothing can be
    # swallowed) before it, and its non-zero exit aborts the step under bash -e
    assert lines[0] == ENTRY
    assert lines[1] == SUMMARY_HEAD
    assert lines[2:4] == [FIRST_LINE_CHECK, HEAD_LINE_CHECK]
    assert len(lines) == 4


def test_convergence_step_carries_no_python_wrapper():
    run = _run_text()
    # no heredoc / stdin script, no background process group, no output capping
    assert "python3 -" not in run
    assert "<<" not in run
    assert "&" not in run
    assert "setsid" not in run
    assert "trap " not in run
    assert "timeout " not in run
    assert "set -" not in run
    # the entry's own stdout is never captured, truncated or re-published
    assert "GITHUB_OUTPUT" not in run
    assert "GITHUB_ENV" not in run
    assert "gh api" not in run
    # only the summary head is read, exactly once, with a hard byte ceiling
    assert run.count("$GITHUB_STEP_SUMMARY") == 1
    assert "head -c 4096" in run


def test_convergence_env_is_exactly_the_entry_contract():
    assert _convergence()["steps"][0]["env"] == EXPECTED_ENV


def test_convergence_if_is_exactly_the_declared_trigger_condition():
    assert _convergence()["if"] == EXPECTED_IF


@pytest.mark.parametrize("label,clause", GUARD_CLAUSES, ids=[g[0] for g in GUARD_CLAUSES])
def test_convergence_if_keeps_each_scheduling_guard(label, clause):
    condition = _convergence()["if"]
    assert clause in condition, f"{label} guard is missing: {clause}"


def test_convergence_needs_primary_and_only_fires_on_primary_failure():
    job = _convergence()
    assert job["needs"] == ["primary"]
    assert job["if"].startswith("${{ always() && ")


def test_convergence_has_no_continue_on_error_and_stays_out_of_the_gate():
    jobs = _jobs()
    job = jobs["convergence"]
    assert "continue-on-error" not in job
    assert job["steps"][0].get("continue-on-error") is not True
    assert "convergence" not in jobs["gate"]["needs"]


def test_convergence_reuses_the_advisor_scheduling_template():
    jobs = _jobs()
    assert jobs["convergence"]["runs-on"] == jobs["advisor"]["runs-on"]
    assert jobs["convergence"]["timeout-minutes"] == jobs["advisor"]["timeout-minutes"]


# ── execution contracts: the real run text against a stub entry ───────────

STUB = '''import os
import sys

summary_path = os.environ["GITHUB_STEP_SUMMARY"]
with open(summary_path, "a", encoding="utf-8") as summary:
    summary.write(os.environ.get("FAKE_SUMMARY_TEXT", ""))
sys.exit(int(os.environ.get("FAKE_ENTRY_EXIT", "0")))
'''


def _run_job_step(tmp_path, *, entry_exit, summary_text=""):
    hub = tmp_path / "hub"
    review = hub / "scripts" / "review"
    review.mkdir(parents=True)
    entry = review / "review-convergence-advisor"
    entry.write_text(STUB, encoding="utf-8")
    entry.chmod(0o755)
    summary = tmp_path / "summary.md"
    summary.write_text("", encoding="utf-8")
    env = {
        **os.environ,
        "GATE_HUB_DIR": str(hub),
        "GITHUB_STEP_SUMMARY": str(summary),
        "PR_NUMBER": "550",
        "HEAD_SHA": HEAD_SHA,
        "REPOSITORY": "zlxlabs/gate",
        "GH_TOKEN": "stub-token",
        "FAKE_ENTRY_EXIT": str(entry_exit),
        "FAKE_SUMMARY_TEXT": summary_text,
    }
    # GitHub's default shell for a `run:` block is `bash -e {0}` — no -u, no pipefail.
    return subprocess.run(
        ["bash", "-e", "-c", _run_text()], env=env, capture_output=True, text=True, check=False
    )


CONVERGING_SUMMARY = (
    "CONVERGENCE-VERDICT converging\n"
    f"CONVERGENCE-HEAD {HEAD_SHA}\n"
    "\n## 收敛顾问\n正文\n"
)


def test_convergence_job_succeeds_on_converging_summary_and_exit_zero(tmp_path):
    proc = _run_job_step(tmp_path, entry_exit=0, summary_text=CONVERGING_SUMMARY)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "CONVERGENCE-SUMMARY-MISMATCH" not in proc.stdout + proc.stderr


@pytest.mark.parametrize(
    "summary_text,error_anchor",
    [
        ("", "first line"),
        (f"CONVERGENCE-VERDICT diverging\nCONVERGENCE-HEAD {HEAD_SHA}\n", "first line"),
        (f"CONVERGENCE-VERDICT converging\nCONVERGENCE-HEAD {'b' * 40}\n", "head line"),
        ("CONVERGENCE-VERDICT converging\n", "head line"),
        (f"CONVERGENCE-HEAD {HEAD_SHA}\nCONVERGENCE-VERDICT converging\n", "first line"),
    ],
)
def test_convergence_job_fails_closed_when_the_summary_disagrees_with_exit_zero(
    tmp_path, summary_text, error_anchor,
):
    proc = _run_job_step(tmp_path, entry_exit=0, summary_text=summary_text)
    assert proc.returncode != 0
    assert f"::error::CONVERGENCE-SUMMARY-MISMATCH: {error_anchor}" in proc.stdout


@pytest.mark.parametrize("summary_text", ["", CONVERGING_SUMMARY])
def test_convergence_job_fails_when_the_entry_exits_non_zero(tmp_path, summary_text):
    proc = _run_job_step(tmp_path, entry_exit=1, summary_text=summary_text)
    assert proc.returncode != 0
