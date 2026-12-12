"""Contract for gate-v2.yml's ``convergence`` job (agent-config#9572).

The job is a pure signal for agent-config's resume gate: when this run's
``primary`` failed, it runs the published gate-hub convergence advisor entry
and lets that entry's exit code BE the job conclusion (the entry exits 0 only
for "converging" and writes ``$GITHUB_STEP_SUMMARY`` itself).

Two properties are load-bearing here and both are locked below:

1. There is no job-side wrapper. gate#547 and gate#548 each produced review
   findings that all landed inside a self-written wrapper (head sampling,
   output caps, process-group management, summary parsing); every hardening
   pass created a new attack surface. The single ``run`` line below therefore
   must stay a single line whose only job is to exec the entry.
2. The job stays out of the required gate: ``gate``'s ``needs`` must not
   contain it, and neither job nor step may carry ``continue-on-error``.
"""
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"

ENTRY = 'python3 "${GATE_HUB_DIR:-/opt/gate-hub}/scripts/review/review-convergence-advisor" "$PR_NUMBER"'
EXPECTED_ENV = {
    "GH_TOKEN": "${{ github.token }}",
    "REPOSITORY": "${{ github.repository }}",
    "PR_NUMBER": "${{ github.event.pull_request.number }}",
    "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
    "GATE_HUB_DIR": "/opt/gate-hub",
}
# Guards copied from the same file's `advisor` job: draft, fork, hosted
# runner, empty/illegal author and dependabot never reach a self-hosted runner.
ADVISOR_GUARDS = (
    "github.event.pull_request.draft != true",
    "github.event.pull_request.head.repo.full_name == github.repository",
    "inputs.runner == 'self'",
    """startsWith(toJSON(github.event.pull_request.user.login), '"')""",
    """toJSON(github.event.pull_request.user.login) != '"dependabot[bot]"'""",
)


def _jobs():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _convergence():
    return _jobs()["convergence"]


def test_convergence_is_a_single_step_that_execs_the_published_entry():
    steps = _convergence()["steps"]
    assert len(steps) == 1
    step = steps[0]
    assert set(step) == {"name", "env", "run"}
    run = step["run"]
    # exactly one executable line, and that line is the entry invocation
    assert run.strip() == ENTRY
    assert run.strip().count("\n") == 0


def test_convergence_step_carries_no_wrapper():
    run = _convergence()["steps"][0]["run"]
    # no heredoc / stdin script, no shell capture, no background process group
    assert "python3 -" not in run
    assert "<<" not in run
    assert "$(" not in run
    assert "|" not in run
    assert "2>" not in run
    assert "timeout " not in run
    assert "set -" not in run
    # no feeding the entry's output back into the job
    assert "GITHUB_STEP_SUMMARY" not in run
    assert "GITHUB_OUTPUT" not in run
    assert "gh api" not in run


def test_convergence_env_is_exactly_the_entry_contract():
    assert _convergence()["steps"][0]["env"] == EXPECTED_ENV


def test_convergence_needs_primary_and_only_fires_on_primary_failure():
    job = _convergence()
    assert job["needs"] == ["primary"]
    condition = job["if"]
    # always(): without it a failed `primary` skips this job instead of running it
    assert condition.startswith("${{ always() && ")
    assert "needs.primary.result == 'failure'" in condition
    for guard in ADVISOR_GUARDS:
        assert guard in condition, guard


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
