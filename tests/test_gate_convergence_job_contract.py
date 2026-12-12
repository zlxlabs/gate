from pathlib import Path

import yaml


WORKFLOW = Path(__file__).resolve().parents[1] / ".github/workflows/gate-v2.yml"


def test_convergence_handoff_contract():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    jobs = workflow["jobs"]
    primary_steps = {step["name"]: step for step in jobs["primary"]["steps"] if "name" in step}
    job = jobs["convergence"]
    checkout, dns, download, run, diagnostic = job["steps"]
    assert diagnostic["if"] == "failure()"
    for primary_name, key, filename in (
        ("Upload canonical primary audit", "AUDIT_NAME", "primary-review-audit.json"),
        ("Upload previous findings", "FINDINGS_NAME", "previous-findings.json"),
    ):
        upload = primary_steps[primary_name]
        assert upload["if"] == "always()"
        assert upload["continue-on-error"] is True
        producer_name = upload["env"]["ARTIFACT_NAME"]
        assert "${{ github.run_id }}" in producer_name
        assert "${{ github.run_attempt }}" in producer_name
        assert download["env"][key] == producer_name.replace("${{ github.run_attempt }}", "${{ needs.primary.outputs.audit_attempt }}")
        assert f'--key "d14/${{{{ github.repository_id }}}}/${key}" --dest "$INPUT_DIR/{filename}"' in download["run"]
    assert 'reason=source_file_missing' in primary_steps["Upload previous findings"]["run"]
    assert all(not str(step.get("uses", "")).startswith(("actions/upload-artifact@", "actions/download-artifact@")) for step in job["steps"])
    assert not str(primary_steps["Upload previous findings"].get("uses", "")).startswith("actions/upload-artifact@")
    assert job["env"] == jobs["gate"]["env"]
    assert checkout["env"]["GATE_CHECKOUT_REF"] == "${{ job.workflow_sha }}"
    assert "magicdns" in dns["run"]
    assert download["env"]["INPUT_DIR"] == "${{ runner.temp }}/convergence-input"
    assert job["needs"] == ["primary"]
    for guard in ("always()", "needs.primary.result == 'failure'", "github.event.pull_request.draft != true", "github.event.pull_request.head.repo.full_name == github.repository", "inputs.runner == 'self'", "dependabot[bot]", "startsWith(toJSON(github.event.pull_request.user.login)", "endsWith(toJSON(github.event.pull_request.user.login)", "!= '\"\"'"):
        assert guard in job["if"]
    assert job["runs-on"] == jobs["advisor"]["runs-on"]
    assert job["timeout-minutes"] == jobs["advisor"]["timeout-minutes"]
    assert "continue-on-error" not in job
    assert all("continue-on-error" not in step for step in job["steps"])
    # The token and repository allow comparing two fixed commits, not fetching review history.
    assert job.get("permissions", workflow["permissions"])["contents"] == "read"
    assert run["env"] == {
        "REPOSITORY": "${{ github.repository }}",
        "GH_TOKEN": "${{ github.token }}",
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
