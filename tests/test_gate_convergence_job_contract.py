from pathlib import Path

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/gate-v2.yml"


def test_convergence_handoff_contract():
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    upload = jobs["primary"]["steps"][-1]
    job = jobs["convergence"]
    download, run = job["steps"]
    name = "convergence-input-${{ github.run_id }}-${{ github.run_attempt }}"
    assert upload["if"] == "always()"
    assert upload["uses"].startswith("actions/upload-artifact@")
    assert upload["with"]["name"] == download["with"]["name"] == name
    assert upload["with"]["path"].splitlines() == [
        "${{ runner.temp }}/previous-findings.json",
        "${{ runner.temp }}/primary-review-audit.json",
    ]
    assert upload["with"]["retention-days"] == 1
    assert upload["with"]["if-no-files-found"] == "ignore"
    assert job["needs"] == ["primary"]
    for guard in ("always()", "needs.primary.result == 'failure'", "github.event.pull_request.draft != true", "github.event.pull_request.head.repo.full_name == github.repository", "inputs.runner == 'self'", "dependabot[bot]", "startsWith(toJSON(github.event.pull_request.user.login)", "endsWith(toJSON(github.event.pull_request.user.login)", "!= '\"\"'"):
        assert guard in job["if"]
    assert job["runs-on"] == jobs["advisor"]["runs-on"]
    assert job["timeout-minutes"] == jobs["advisor"]["timeout-minutes"]
    assert "continue-on-error" not in job
    assert all("continue-on-error" not in step for step in job["steps"])
    assert download["uses"].startswith("actions/download-artifact@")
    assert download["with"]["path"] == "${{ runner.temp }}/convergence-input"
    assert run["env"] == {
        "CURRENT_AUDIT_PATH": "${{ runner.temp }}/convergence-input/primary-review-audit.json",
        "PREVIOUS_FINDINGS_PATH": "${{ runner.temp }}/convergence-input/previous-findings.json",
        "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
        "PR_NUMBER": "${{ github.event.pull_request.number }}",
        "GATE_HUB_DIR": "/opt/gate-hub",
    }
    assert 'review-convergence-advisor" "$PR_NUMBER"' in run["run"]
    assert 'sed -n 1p)' in run["run"] and 'CONVERGENCE-VERDICT converging' in run["run"]
    assert 'sed -n 2p)' in run["run"] and 'CONVERGENCE-HEAD ${HEAD_SHA}' in run["run"]
    assert "convergence" not in jobs["gate"]["needs"]
