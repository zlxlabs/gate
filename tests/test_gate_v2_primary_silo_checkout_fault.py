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


@pytest.mark.parametrize("fault", ["checkout", "magicdns"])
def test_silo_setup_failure_preserves_verdict_and_reports_deferred_archives(tmp_path, fault):
    workflow_text = WORKFLOW.read_text()
    jobs = yaml.safe_load(workflow_text)["jobs"]
    steps = {s["name"]: s for s in jobs["primary"]["steps"] if "name" in s}
    checkout = "Checkout silo store at this workflow's own commit"
    dns = "Resolve Silo hostname via MagicDNS"
    recovery = "Recover silo store and MagicDNS for bookkeeping"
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
    assert steps[dns]["if"] == "${{ always() && steps.primary-silo-source.outcome == 'success' }}"
    assert steps[recovery]["if"] == (
        "${{ always() && (steps.primary-silo-source.outcome != 'success' "
        "|| steps.primary-silo-dns.outcome != 'success') }}"
    )
    assert steps[recovery]["env"]["EARLY_CHECKOUT_OUTCOME"] == "${{ steps.primary-silo-source.outcome }}"
    assert steps[recovery]["env"]["EARLY_DNS_OUTCOME"] == "${{ steps.primary-silo-dns.outcome }}"
    assert steps[inject]["env"]["SILO_DNS_OUTCOME"] == "${{ steps.primary-silo-dns.outcome }}"
    for name in [checkout, dns, recovery, inject, *uploads]:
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
        "import json, os, sys\nfrom pathlib import Path\n"
        "if sys.argv[1:] == ['checkout']:\n"
        "    dest = Path(os.environ['GITHUB_WORKSPACE']) / os.environ['GATE_CHECKOUT_PATH']\n"
        "    dest.mkdir()\n"
        "    (dest / 'checkout-started').touch()\n"
        "    sys.exit(19 if os.environ['TEST_FAULT'] == 'checkout' else 0)\n"
        "Path(os.environ['RUNNER_TEMP'], 'magicdns-argv.json').write_text(json.dumps(sys.argv[1:]))\n"
        "sys.exit(20)\n"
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
    if fault == "checkout":
        assert not silo.parent.exists(), "a partial checkout must not be reused"
        dns_outcome = "skipped"
    else:
        silo.mkdir()
        for name in ("scrub_outbound.py", "archive_failure_reason.py"):
            shutil.copyfile(ROOT / "scripts" / name, silo / name)
        (silo / "silo_store.py").write_text("# fixture\n", encoding="utf-8")
        silo_exec = silo / "silo_exec.sh"
        silo_exec.write_text("#!/bin/sh\necho 'fixture: Silo unavailable' >&2\nexit 1\n")
        silo_exec.chmod(0o755)
        unresolved = run(steps[dns], {**setup_env, **silo_env, "SILO_ENDPOINT": "https://fixture.invalid"})
        assert unresolved.returncode == 1
        assert "Silo MagicDNS lookup failed" in unresolved.stderr
        assert (silo.parent / "checkout-started").exists()
        assert json.loads((runner_temp / "magicdns-argv.json").read_bytes()) == [
            "magicdns", "--silo-store", silo_env["SILO_STORE"], "--endpoint", "https://fixture.invalid",
            "--nameserver", "100.100.100.100",
        ]
        dns_outcome = "failure"

    injected = run(steps[inject], {**setup_env, **silo_env, "DESIGN_DOC_INPUT": "docs/design.md",
                                  "SILO_DNS_OUTCOME": dns_outcome})
    assert injected.returncode == 0, injected.stderr
    assert injected.stderr == "", "failed DNS must stop the Silo consumer before it fires"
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
    failed_setup = steps[checkout] if fault == "checkout" else steps[dns]
    primary_result = "success" if failed_setup["continue-on-error"] and published.returncode == 0 else "failure"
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
    early_checkout_outcome = "failure" if fault == "checkout" else "success"
    saved_stub = (runner_temp / "gate_bounded_retry.py").read_text(encoding="utf-8")
    recovery_bootstrap = (
        'test ! -e "${RUNNER_TEMP}/gate_bounded_retry.py"\n'
        "cat > \"${RUNNER_TEMP}/gate_bounded_retry.py\" <<'PY'\n"
        f"{saved_stub}"
        "PY\n"
    )
    recovered = run(
        steps[recovery],
        {
            **setup_env,
            **silo_env,
            "GATE_SOURCE_BOOTSTRAP_SCRIPT": recovery_bootstrap if fault == "checkout" else ":",
            "SILO_ENDPOINT": "https://fixture.invalid",
            "EARLY_CHECKOUT_OUTCOME": early_checkout_outcome,
            "EARLY_DNS_OUTCOME": dns_outcome,
        },
    )
    assert recovered.returncode == (19 if fault == "checkout" else 1), recovered.stderr
    if fault == "checkout":
        assert not silo.parent.exists(), "a partial recovery checkout must not be reused"
        assert not (runner_temp / "magicdns-argv.json").exists(), "failed recovery checkout must not run MagicDNS"
    else:
        assert (silo / "archive_failure_reason.py").is_file()
        assert (silo / "scrub_outbound.py").is_file()
        assert "Silo MagicDNS lookup failed" in recovered.stderr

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


def _eval_recovery_if(expr: str, source_outcome: str, dns_outcome: str) -> bool:
    assert expr == (
        "${{ always() && (steps.primary-silo-source.outcome != 'success' "
        "|| steps.primary-silo-dns.outcome != 'success') }}"
    )
    return source_outcome != "success" or dns_outcome != "success"


@pytest.mark.parametrize(
    "source_outcome,dns_outcome,expect_checkout,expect_dns",
    [
        ("failure", "skipped", True, True),
        ("success", "failure", False, True),
    ],
)
def test_silo_recovery_restores_transient_early_faults_and_skips_happy_path(
    tmp_path, source_outcome, dns_outcome, expect_checkout, expect_dns
):
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    recovery = next(s for s in jobs["primary"]["steps"] if s.get("id") == "primary-silo-recovery")
    assert _eval_recovery_if(recovery["if"], "success", "success") is False
    assert _eval_recovery_if(recovery["if"], source_outcome, dns_outcome) is True

    workspace = tmp_path / "caller"
    workspace.mkdir()
    runner_temp = tmp_path / "runner temp"
    runner_temp.mkdir()
    silo_dir = runner_temp / "_gate-silo-src" / "scripts"
    calls_log = runner_temp / "calls.jsonl"
    hosts_capture = runner_temp / "hosts-capture.txt"

    if source_outcome == "success":
        silo_dir.mkdir(parents=True)
        for name in ("silo_store.py", "silo_exec.sh", "archive_failure_reason.py", "scrub_outbound.py"):
            (silo_dir / name).write_text("# present\n", encoding="utf-8")

    stub_retry = (
        "import json, os, sys\nfrom pathlib import Path\n"
        "log = Path(os.environ['RUNNER_TEMP'], 'calls.jsonl')\n"
        "with log.open('a', encoding='utf-8') as f:\n"
        "    f.write(json.dumps(sys.argv[1:]) + '\\n')\n"
        "if sys.argv[1:] == ['checkout']:\n"
        "    dest = Path(os.environ['GITHUB_WORKSPACE']) / os.environ['GATE_CHECKOUT_PATH'] / 'scripts'\n"
        "    dest.mkdir(parents=True, exist_ok=True)\n"
        "    for name in ('silo_store.py', 'silo_exec.sh', 'archive_failure_reason.py', 'scrub_outbound.py'):\n"
        "        (dest / name).write_text('# recovered\\n', encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "if sys.argv[1] == 'magicdns':\n"
        "    print('100.64.0.42 silo.recovery.invalid')\n"
        "    sys.exit(0)\n"
        "sys.exit(99)\n"
    )
    if expect_checkout:
        # Leave a corrupt/partial bootstrap script from the failed early checkout;
        # recovery must delete it before calling GATE_SOURCE_BOOTSTRAP_SCRIPT.
        (runner_temp / "gate_bounded_retry.py").write_text("CORRUPT PARTIAL SCRIPT\n", encoding="utf-8")
        bootstrap_script = (
            'test ! -e "${RUNNER_TEMP}/gate_bounded_retry.py"\n'
            'echo refreshed > "${RUNNER_TEMP}/bootstrap-refreshed"\n'
            "cat > \"${RUNNER_TEMP}/gate_bounded_retry.py\" <<'PY'\n"
            f"{stub_retry}"
            "PY\n"
        )
    else:
        (runner_temp / "gate_bounded_retry.py").write_text(stub_retry, encoding="utf-8")
        bootstrap_script = ":"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # Intercept non-root /etc/hosts writes without mutating the real host file.
    (bin_dir / "sudo").write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = tee ] && [ \"$2\" = -a ] && [ \"$3\" = /etc/hosts ]; then\n"
        "  cat >> \"$HOSTS_CAPTURE\"\n"
        "  exit 0\n"
        "fi\n"
        "exec \"$@\"\n",
        encoding="utf-8",
    )
    (bin_dir / "sudo").chmod(0o755)
    (bin_dir / "id").write_text("#!/bin/sh\n[ \"$1\" = -u ] && echo 1000 && exit 0\nexec /usr/bin/id \"$@\"\n", encoding="utf-8")
    (bin_dir / "id").chmod(0o755)

    github_env = tmp_path / "github-env"
    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "GITHUB_WORKSPACE": str(workspace),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_ENV": str(github_env),
        "GATE_SOURCE_BOOTSTRAP_SCRIPT": bootstrap_script,
        "GATE_CHECKOUT_PATH": recovery["env"]["GATE_CHECKOUT_PATH"],
        "SILO_ENDPOINT": "https://silo.recovery.invalid:9000",
        "EARLY_CHECKOUT_OUTCOME": source_outcome,
        "EARLY_DNS_OUTCOME": dns_outcome,
        "HOSTS_CAPTURE": str(hosts_capture),
    }
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", recovery["run"]],
        cwd=workspace,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    calls = [json.loads(line) for line in calls_log.read_text(encoding="utf-8").splitlines()]
    checkout_calls = [c for c in calls if c == ["checkout"]]
    dns_calls = [c for c in calls if c[0] == "magicdns"]
    assert len(checkout_calls) == (1 if expect_checkout else 0), calls
    assert len(dns_calls) == (1 if expect_dns else 0), calls
    assert hosts_capture.read_text(encoding="utf-8") == "100.64.0.42 silo.recovery.invalid\n"
    assert not (workspace / "_gate-silo-src").exists()
    if expect_checkout:
        assert (runner_temp / "bootstrap-refreshed").read_text(encoding="utf-8") == "refreshed\n"
        assert (runner_temp / "gate_bounded_retry.py").read_text(encoding="utf-8") == stub_retry
        expected_env = (
            f"SILO_STORE={silo_dir}/silo_store.py\nSILO_EXEC={silo_dir}/silo_exec.sh\n"
        ).encode()
        assert github_env.read_bytes() == expected_env
    else:
        assert not github_env.exists()


def test_silo_recovery_keeps_recovered_tree_when_magicdns_still_fails(tmp_path):
    jobs = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    recovery = next(s for s in jobs["primary"]["steps"] if s.get("id") == "primary-silo-recovery")
    workspace = tmp_path / "caller"
    workspace.mkdir()
    runner_temp = tmp_path / "runner temp"
    runner_temp.mkdir()
    (runner_temp / "gate_bounded_retry.py").write_text("CORRUPT PARTIAL SCRIPT\n", encoding="utf-8")
    bootstrap_script = (
        'test ! -e "${RUNNER_TEMP}/gate_bounded_retry.py"\n'
        "cat > \"${RUNNER_TEMP}/gate_bounded_retry.py\" <<'PY'\n"
        "import os, sys\nfrom pathlib import Path\n"
        "if sys.argv[1:] == ['checkout']:\n"
        "    dest = Path(os.environ['GITHUB_WORKSPACE']) / os.environ['GATE_CHECKOUT_PATH'] / 'scripts'\n"
        "    dest.mkdir(parents=True, exist_ok=True)\n"
        "    for name in ('silo_store.py', 'silo_exec.sh', 'archive_failure_reason.py', 'scrub_outbound.py'):\n"
        "        (dest / name).write_text('# recovered\\n', encoding='utf-8')\n"
        "    sys.exit(0)\n"
        "sys.exit(20)\n"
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
        "SILO_ENDPOINT": "https://fixture.invalid",
        "EARLY_CHECKOUT_OUTCOME": "failure",
        "EARLY_DNS_OUTCOME": "skipped",
    }
    proc = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", recovery["run"]],
        cwd=workspace,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert proc.returncode == 1
    assert "Silo MagicDNS lookup failed" in proc.stderr
    silo_dir = runner_temp / "_gate-silo-src" / "scripts"
    assert (silo_dir / "archive_failure_reason.py").is_file()
    assert (silo_dir / "scrub_outbound.py").is_file()
