"""The primary verdict survives an unavailable Silo checkout (gate#524)."""

import json
import os
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/gate-v2.yml"
SAMPLE = ROOT / "tests/fixtures/primary-audit-v2-live-sample.json"
AGGREGATE = ROOT / ".github/actions/gate-aggregator/aggregate.py"


def test_checkout_failure_preserves_verdict_and_reports_deferred_archives(tmp_path):
    workflow_text = WORKFLOW.read_text()
    jobs = yaml.safe_load(workflow_text)["jobs"]
    steps = {s["name"]: s for s in jobs["primary"]["steps"] if "name" in s}
    checkout = "Checkout silo store at this workflow's own commit"
    publish = "Publish canonical primary audit to job output"
    uploads = {
        "Upload canonical primary audit": "primary-audit",
        "Upload primary review diagnostics": "primary-diagnostics",
        "Archive raw primary review evidence permanently": "primary-raw-evidence",
    }
    for name in [checkout, "Resolve Silo hostname via MagicDNS", *uploads]:
        assert steps[name]["if"] == "always()"
        assert steps[name].get("continue-on-error") is True
        assert f"# gate-silo-region: bookkeeping\n      - name: {name}" in workflow_text
    assert steps[publish]["if"] == "always()"
    assert not steps[publish].get("continue-on-error", False)

    audit = json.loads(SAMPLE.read_text())
    assert audit["result"]["verdict"] == "pass"
    substitutions = {
        "${{ github.repository_id }}": str(audit["repository_id"]),
        "${{ github.event.pull_request.head.sha }}": audit["head_sha"],
        "${{ github.run_id }}": str(audit["run_id"]),
        "${{ github.run_attempt }}": str(audit["run_attempt"]),
        "${{ needs.primary.result }}": "success",
    }

    def run(step, env):
        script = step["run"]
        for expression, value in substitutions.items():
            script = script.replace(expression, value)
        return subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=tmp_path,
                              env={**os.environ, **env}, text=True, capture_output=True, timeout=30)

    audit_path = tmp_path / "primary-review-audit.json"
    audit_path.write_bytes(SAMPLE.read_bytes())
    output = tmp_path / "output"
    output.write_text("")
    key = f"primary-audit-v2-{audit['repository_id']}-{audit['head_sha']}-{audit['run_id']}-{audit['run_attempt']}"
    env = {"AUDIT_PATH": str(audit_path), "AUDIT_KEY": key,
           "MAX_PAYLOAD_CHARS": "120000", "GITHUB_OUTPUT": str(output)}
    published = run(steps[publish], env)
    assert published.returncode == 0, published.stderr
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())

    # GitHub Actions absorbs the failed checkout only when continue-on-error is set.
    checkout_exit = 1
    primary_result = "failure" if (checkout_exit and not steps[checkout].get("continue-on-error")) or published.returncode else "success"
    assert primary_result == "success"
    audit_dir = tmp_path / "consumed"
    reader = next(s for s in jobs["gate"]["steps"] if s.get("name") == "Read canonical primary audit from primary job output")
    read = run(reader, {"AUDIT_B64": outputs["audit_json_gz_b64"], "AUDIT_BYTES_DECLARED": outputs["audit_bytes"],
                        "AUDIT_DIR": str(audit_dir), "AUDIT_FILENAME": audit_path.name})
    assert read.returncode == 0, read.stderr
    assert (audit_dir / audit_path.name).read_bytes() == SAMPLE.read_bytes()
    args = ["--quality-result", "success", "--primary-result", primary_result, "--preflight-result", "success",
            "--runner", "self", "--is-draft", "false", "--is-fork", "false",
            "--classify-review-expected", "true", "--review-expected", "true",
            "--repository-id", str(audit["repository_id"]), "--repository", audit["repository"],
            "--head-sha", audit["head_sha"], "--run-id", str(audit["run_id"]),
            "--run-attempt", str(audit["run_attempt"]), "--pr-number", str(audit["pr"]),
            "--pr-author-json", json.dumps(audit.get("reviewer") or "live-sample-author"),
            "--audit-source-attempt", outputs["audit_attempt"], "--audit-artifact-name", outputs["audit_key"],
            "--audit-dir", str(audit_dir), "--summary-path", str(tmp_path / "summary"),
            "--terminal-path", str(tmp_path / "terminal.json")]
    aggregated = subprocess.run([sys.executable, str(AGGREGATE), *args], capture_output=True, text=True, timeout=30)
    assert aggregated.returncode == 0, aggregated.stdout + aggregated.stderr
    verdict = next(line for line in aggregated.stdout.splitlines() if line.startswith("AGENT-GATE-VERDICT-V1 "))
    verdict = json.loads(verdict.split(" ", 1)[1])
    assert (verdict["classification"], verdict["reason_code"]) == ("code_pass", "primary_pass")

    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "raw.txt").write_text("evidence")
    silo = tmp_path / "_gate-silo-src/scripts"
    assert not silo.exists()
    upload_env = {"AUDIT_PATH": str(audit_path), "ARTIFACT_NAME": "test-artifact",
                  "DIAGNOSTICS_DIR": str(tmp_path / "diagnostics"), "PRIMARY_RAW_EVIDENCE_DIR": str(evidence),
                  "RUNNER_TEMP": str(tmp_path), "SILO_EXEC": str(silo / "silo_exec.sh"),
                  "SILO_STORE": str(silo / "silo_store.py"), "AWS_ACCESS_KEY_ID": "present"}
    for name, kind in uploads.items():
        result = run(steps[name], upload_env)
        assert result.returncode != 0, name
        assert f"::warning::GATE-ARCHIVE-DEFERRED kind={kind} " in result.stdout, name
    # A missing audit and an unwritable output are distinct fail-loud producer failures.
    for broken_env in ({**env, "AUDIT_PATH": str(tmp_path / "missing")},
                       {**env, "GITHUB_OUTPUT": str(tmp_path)}):
        failed = run(steps[publish], broken_env)
        assert failed.returncode != 0
        assert "failure" == ("failure" if failed.returncode and not steps[publish].get("continue-on-error") else "success")
