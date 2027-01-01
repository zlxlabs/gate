"""The primary verdict survives an unavailable Silo checkout (gate#524)."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/gate-v2.yml"
SAMPLE = ROOT / "tests/fixtures/primary-audit-v2-live-sample.json"
AGGREGATE = ROOT / ".github/actions/gate-aggregator/aggregate.py"


@pytest.mark.parametrize("fault", ["checkout", "silo_transport"])
def test_silo_setup_failure_preserves_verdict_and_reports_deferred_archives(tmp_path, fault):
    workflow_text = WORKFLOW.read_text()
    jobs = yaml.safe_load(workflow_text)["jobs"]
    steps = {s["name"]: s for s in jobs["primary"]["steps"] if "name" in s}
    checkout = "Checkout silo store at this workflow's own commit"
    recovery = "Recover silo store for bookkeeping"
    inject = "Inject previous-round findings into primary review context"
    publish = "Publish canonical primary audit to job output"
    uploads = {
        "Upload canonical primary audit": "primary-audit",
        "Upload primary review diagnostics": "primary-diagnostics",
        "Archive primary review diagnostics permanently": "primary-diagnostics-archive",
        "Archive raw primary review evidence permanently": "primary-raw-evidence",
    }
    for name in [checkout, *uploads]:
        assert steps[name]["if"] == "always()"
    assert steps[recovery]["if"] == "${{ always() && steps.primary-silo-source.outcome != 'success' }}"
    for name in [recovery, inject]:
        assert steps[name]["env"]["EARLY_CHECKOUT_OUTCOME"] == "${{ steps.primary-silo-source.outcome }}"
    for name in [checkout, recovery, inject, *uploads]:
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

    workspace = tmp_path / "caller"
    workspace.mkdir()
    runner_temp = tmp_path / "runner temp"
    runner_temp.mkdir()

    def run(step, env):
        script = step["run"]
        for expression, value in substitutions.items():
            script = script.replace(expression, value)
        return subprocess.run(["bash", "-euo", "pipefail", "-c", script], cwd=workspace,
                              env={**os.environ, **env}, text=True, capture_output=True, timeout=30)

    # Stub the external operations, not the workflow's env producer or its consumers.
    (runner_temp / "gate_bounded_retry.py").write_text(
        "import os, sys\nfrom pathlib import Path\n"
        "assert sys.argv[1:] == ['checkout']\n"
        "dest = Path(os.environ['GITHUB_WORKSPACE']) / os.environ['GATE_CHECKOUT_PATH']\n"
        "dest.mkdir()\n"
        "(dest / 'checkout-started').touch()\n"
        "sys.exit(19 if os.environ['TEST_FAULT'] == 'checkout' else 0)\n"
    )
    github_env = tmp_path / "github-env"
    setup_env = {"GITHUB_WORKSPACE": str(workspace), "RUNNER_TEMP": str(runner_temp),
                 "GITHUB_ENV": str(github_env), "GATE_SOURCE_BOOTSTRAP_SCRIPT": ":",
                 "GATE_CHECKOUT_PATH": steps[checkout]["env"]["GATE_CHECKOUT_PATH"], "TEST_FAULT": fault}
    source = run(steps[checkout], setup_env)
    assert source.returncode == (19 if fault == "checkout" else 0), source.stderr
    silo = runner_temp / "_gate-silo-src" / "scripts"
    assert not (workspace / "_gate-silo-src").exists()
    expected_env = (f"SILO_STORE={silo}/silo_store.py\nSILO_EXEC={silo}/silo_exec.sh\n").encode()
    assert github_env.read_bytes() == expected_env
    silo_env = dict(line.split("=", 1) for line in github_env.read_text().splitlines())
    checkout_outcome = "failure" if source.returncode else "success"
    if fault == "checkout":
        assert not silo.parent.exists(), "a partial checkout must not be reused"
    else:
        assert (silo.parent / "checkout-started").exists()
        silo.mkdir()
        for name in ("scrub_outbound.py", "archive_failure_reason.py", "pack_raw_evidence.py"):
            shutil.copyfile(ROOT / "scripts" / name, silo / name)
        (silo / "silo_store.py").write_text("# fixture\n", encoding="utf-8")
        silo_exec = silo / "silo_exec.sh"
        silo_exec.write_text("#!/bin/sh\necho 'fixture: Silo unavailable' >&2\nexit 1\n")
        silo_exec.chmod(0o755)
        renderer = silo.parent / ".github/actions/gate-aggregator/aggregate.py"
        renderer.parent.mkdir(parents=True)
        renderer.write_text(
            "import sys\nassert sys.argv[1] == '--render-previous-context'\n"
            "sys.exit('fixture: Silo read failed')\n",
            encoding="utf-8",
        )

    injected = run(steps[inject], {**setup_env, **silo_env, "DESIGN_DOC_INPUT": "docs/design.md",
                                  "EARLY_CHECKOUT_OUTCOME": checkout_outcome,
                                  "REPOSITORY_ID": "123", "PR_NUMBER": "42", "RUN_ID": "1", "RUN_ATTEMPT": "1"})
    assert injected.returncode == 0, injected.stderr
    expected_stderr = "" if fault == "checkout" else "fixture: Silo read failed\n"
    assert injected.stderr == expected_stderr
    assert "GATE-FINDING-RELATION-DEGRADED: source=previous-ledger detail=inject-step-failed" in injected.stdout
    degraded = {"available": False, "detail": "inject-step-failed", "findings": [], "dispositions": []}
    assert json.loads((runner_temp / "previous-findings.json").read_bytes()) == degraded
    assert json.loads((runner_temp / "previous-findings-review.json").read_bytes()) == degraded
    assert github_env.read_bytes() == expected_env + (
        f"DESIGN_DOC=docs/design.md\nREVIEW_PREVIOUS_ROUND_PATH={runner_temp}/previous-findings-review.json\n"
    ).encode()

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

    # GitHub Actions absorbs nonzero setup exits only with step-level continue-on-error.
    primary_result = "success" if source.returncode == 0 or steps[checkout]["continue-on-error"] else "failure"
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

    # Persistent failure in the conditional recovery step still preserves the
    # partial-checkout cleanup and leaves the verdict / deferred rows intact.
    if fault == "checkout":
        saved_stub = (runner_temp / "gate_bounded_retry.py").read_text(encoding="utf-8")
        recovery_bootstrap = (
            'test ! -e "${RUNNER_TEMP}/gate_bounded_retry.py"\n'
            "cat > \"${RUNNER_TEMP}/gate_bounded_retry.py\" <<'PY'\n"
            f"{saved_stub}"
            "PY\n"
        )
        recovered = run(
            steps[recovery],
            {**setup_env, "GATE_SOURCE_BOOTSTRAP_SCRIPT": recovery_bootstrap,
             "EARLY_CHECKOUT_OUTCOME": checkout_outcome},
        )
        assert recovered.returncode == 19, recovered.stderr
        assert not silo.parent.exists(), "a partial recovery checkout must not be reused"

    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (evidence / "raw.txt").write_text("evidence")
    upload_env = {**silo_env, "AUDIT_PATH": str(audit_path), "ARTIFACT_NAME": "test-artifact",
                  "DIAGNOSTICS_DIR": str(tmp_path / "diagnostics"), "PRIMARY_RAW_EVIDENCE_DIR": str(evidence),
                  "RUNNER_TEMP": str(runner_temp), "AWS_ACCESS_KEY_ID": "present"}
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


def test_silo_recovery_restores_transient_checkout_failure(tmp_path):
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    recovery = next(s for s in jobs["primary"]["steps"] if s.get("id") == "primary-silo-recovery")
    workspace = tmp_path / "caller"
    workspace.mkdir()
    runner_temp = tmp_path / "runner temp"
    runner_temp.mkdir()
    silo_dir = runner_temp / "_gate-silo-src" / "scripts"
    calls_log = runner_temp / "calls.jsonl"
    names = ("silo_store.py", "silo_exec.sh", "archive_failure_reason.py", "scrub_outbound.py", "pack_raw_evidence.py")
    assert "scripts/pack_raw_evidence.py" in recovery["env"]["GATE_CHECKOUT_SPARSE"].splitlines()

    stub_retry = (
        "import json, os, sys\nfrom pathlib import Path\n"
        "log = Path(os.environ['RUNNER_TEMP'], 'calls.jsonl')\n"
        "with log.open('a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "assert sys.argv[1:] == ['checkout']\n"
        "dest = Path(os.environ['GITHUB_WORKSPACE']) / os.environ['GATE_CHECKOUT_PATH'] / 'scripts'\n"
        "dest.mkdir(parents=True)\n"
        f"for name in {names!r}:\n"
        "    (dest / name).write_text('# recovered\\n', encoding='utf-8')\n"
    )
    # Leave corrupt artifacts from the failed early checkout. Recovery must clear
    # them before bootstrapping the pinned helper and repopulating the source tree.
    retry_path = runner_temp / "gate_bounded_retry.py"
    retry_path.write_text("CORRUPT PARTIAL SCRIPT\n", encoding="utf-8")
    silo_dir.mkdir(parents=True)
    (silo_dir / "partial-checkout").touch()
    bootstrap_script = (
        'test ! -e "${RUNNER_TEMP}/gate_bounded_retry.py"\n'
        'test ! -e "${RUNNER_TEMP}/_gate-silo-src"\n'
        "cat > \"${RUNNER_TEMP}/gate_bounded_retry.py\" <<'PY'\n"
        f"{stub_retry}"
        "PY\n"
    )
    github_env = tmp_path / "github-env"
    env = {
        **os.environ,
        "GITHUB_WORKSPACE": str(workspace),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_ENV": str(github_env),
        "GATE_SOURCE_BOOTSTRAP_SCRIPT": bootstrap_script,
        "GATE_CHECKOUT_PATH": recovery["env"]["GATE_CHECKOUT_PATH"],
        "EARLY_CHECKOUT_OUTCOME": "failure",
    }
    env.pop("SILO_ENDPOINT", None)
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", recovery["run"]],
        cwd=workspace,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()] == [["checkout"]]
    assert not (workspace / "_gate-silo-src").exists()
    assert retry_path.read_text(encoding="utf-8") == stub_retry
    assert not (silo_dir / "partial-checkout").exists()
    for name in names:
        assert (silo_dir / name).read_bytes() == b"# recovered\n"
    assert github_env.read_bytes() == (
        f"SILO_STORE={silo_dir}/silo_store.py\nSILO_EXEC={silo_dir}/silo_exec.sh\n"
    ).encode()
