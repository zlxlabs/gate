"""gate#486: replay the ready_for_review ledger producer and its consumers."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from test_gate_v2_contract import PRIMARY_RESULT_EXPR, REVIEW_EXPECTED_IF, _evaluate_ledger_if
from test_silo_store import _start_record_server

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / ".github/actions/review-ledger"
# Issue #486 / run 46129267245: whitelist from the run metadata, Jobs API,
# and classify/resolve logs. The success case varies the primary verdict only.
REPO = "zlxlabs/agent-config"
REPO_ID = 1309811311
PR = 8587
HEAD = "7764e3202a6b6bab55a013701fdc70d9336a677a"
RUN = 46129267245
ATTEMPT = 1
SOURCE_RUN = "46126272164"
D30_KEY = f"d30/{REPO_ID}/codex-review-ledger-v2-{REPO_ID}-{HEAD}-{RUN}-{ATTEMPT}/ledger.jsonl"


def _render(text, values):
    for expression, value in values.items():
        text = text.replace("${{ " + expression + " }}", str(value))
    assert "${{" not in text, text
    return text


def _bash(step, env, values, *, cwd=None):
    step_env = {key: _render(value, values) for key, value in step.get("env", {}).items()}
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _render(step["run"], values)],
        env={**env, **step_env}, cwd=cwd, capture_output=True, timeout=15,
    )


def _outputs(path):
    return dict(line.split("=", 1) for line in path.read_text().splitlines())


@pytest.fixture
def ledger_replay(tmp_path):
    jobs = yaml.safe_load((ROOT / ".github/workflows/gate-v2.yml").read_text())["jobs"]
    steps = {step.get("id", step["name"]): step for step in jobs["ledger"]["steps"]}
    server = _start_record_server()
    env = {
        "PATH": os.environ["PATH"], "RUNNER_TEMP": str(tmp_path),
        "GITHUB_ACTION_PATH": str(ACTION), "GITHUB_REPOSITORY": REPO,
        "GITHUB_RUN_ID": str(RUN), "GITHUB_RUN_ATTEMPT": str(ATTEMPT),
        "GITHUB_OUTPUT": str(tmp_path / "resolve.out"),
        "AWS_ACCESS_KEY_ID": "fixture", "AWS_SECRET_ACCESS_KEY": "fixture",
        "SILO_BUCKET": "ci-artifacts", "SILO_ENDPOINT": f"http://127.0.0.1:{server.server_port}",
        "SILO_EXEC": str(ROOT / "scripts/silo_exec.sh"), "SILO_STORE": str(ROOT / "scripts/silo_store.py"),
    }
    values = {
        "github.token": "fixture", "github.repository": REPO, "github.repository_id": REPO_ID,
        "github.event.pull_request.head.sha": HEAD, "github.event.pull_request.number": PR,
        "github.run_id": RUN, "github.run_attempt": ATTEMPT, "runner.temp": tmp_path,
        REVIEW_EXPECTED_IF[4:-3]: "true",  # observed REVIEW_EXPECTED and codex-expected
        "needs.preflight.result": "success",
        "needs.preflight.outputs.preflight_result": "success",
    }
    try:
        yield jobs, steps, env, values, server
    finally:
        server.shutdown()
        server.server_close()


def _resolve(steps, env, values, *, reusable="true", source=SOURCE_RUN, quality="skipped", upload=""):
    return _bash(steps["resolve-ledger-artifacts"], env, values | {
        "needs.classify_pr_paths.outputs.quality_reusable": reusable,
        "needs.classify_pr_paths.outputs.reuse_source_run_id": source,
        "needs.quality.result": quality,
        "needs.quality.outputs.ledger_input_upload": upload,
    })


@pytest.mark.parametrize(("primary", "verdict", "audit_fixture"), [
    ("failure", "fail", "primary_security_stage_producer_audit.json"),
    ("success", "pass", "primary_review_v2_with_tier.json"),
])
def test_verified_reuse_writes_current_ledger_bytes(ledger_replay, tmp_path, primary, verdict, audit_fixture):
    jobs, steps, env, values, server = ledger_replay
    resolved = _resolve(steps, env, values)
    assert resolved.returncode == 0, resolved.stderr + resolved.stdout
    output = Path(env["GITHUB_OUTPUT"])
    assert output.read_bytes() == (
        b"input_artifact_id=\ninput_source_attempt=\ninput_short_circuited=true\nreview_expected=true\n"
    )
    values |= {f"steps.resolve-ledger-artifacts.outputs.{key}": val for key, val in _outputs(output).items()}

    identity = dict(repository=REPO, run_id=RUN, run_attempt=ATTEMPT, head_sha=HEAD)
    # Keep actual canonical producer fixtures; rebind only the target identity.
    audit = json.loads((ROOT / "tests/data" / audit_fixture).read_bytes())
    audit.update(identity, repository_id=REPO_ID, pr=PR)
    source_bytes = json.dumps(audit, ensure_ascii=False).encode()
    (tmp_path / "primary-review-audit.json").write_bytes(source_bytes)
    publish = next(step for step in jobs["primary"]["steps"] if step.get("id") == "publish-audit-output")
    audit_output = tmp_path / "audit.out"
    published = _bash(publish, env | {"GITHUB_OUTPUT": str(audit_output)}, values)
    assert published.returncode == 0, published.stderr
    values |= {f"needs.primary.outputs.{key}": val for key, val in _outputs(audit_output).items()}
    values |= {"needs.primary.result": primary, PRIMARY_RESULT_EXPR[4:-3]: primary}
    read = _bash(steps["read-primary-audit-for-ledger"], env, values)
    assert read.returncode == 0, read.stderr
    assert (tmp_path / "primary-audit/primary-review-audit.json").read_bytes() == source_bytes

    gate_steps = {step.get("id"): step for step in jobs["gate"]["steps"]}
    (tmp_path / "_gate-aggregator-src").symlink_to(ROOT, target_is_directory=True)
    # The local server has no disposition receipts for this PR.
    server.body = b"<ListBucketResult><IsTruncated>false</IsTruncated></ListBucketResult>"
    aggregated = _bash(gate_steps["aggregate-required-verdict"], env | {
        "GITHUB_STEP_SUMMARY": str(tmp_path / "gate-summary.md"),
    }, values | {
        "needs.quality.result": "skipped",
        "needs.classify_pr_paths.outputs.quality_reusable || 'false'": "true",
        "needs.classify_pr_paths.outputs.reuse_caller_checks": "passed",
        "needs.quality.outputs.caller_checks": "", "needs.quality.outputs.caller_signal": "",
        "needs.preflight.outputs.preflight_reason": "none", "inputs.runner": "self",
        "github.event.pull_request.draft": "false", "toJSON(github.event.pull_request.user.login)": '"owner"',
        "github.event.pull_request.head.repo.full_name != github.repository": "false",
        "needs.classify_pr_paths.outputs.review_expected": "true",
        "needs.primary.outputs.audit_attempt": ATTEMPT,
        "needs.primary.outputs.primary_review_invoked": "true",
        "needs.reply_arbiter_enforce.result": "skipped",
        "needs.reply_arbiter_enforce.outputs.release_b64": "",
        "needs.reply_arbiter_enforce.outputs.release_mode": "",
        "inputs.tier == 'personal' && vars.REPLY_ARBITER_ENFORCE_PERSONAL || inputs.tier == 'internal' && vars.REPLY_ARBITER_ENFORCE_INTERNAL || inputs.tier == 'saas' && vars.REPLY_ARBITER_ENFORCE_SAAS || ''": "",
        "github.token": "",
    }, cwd=tmp_path)
    assert aggregated.returncode == (1 if primary == "failure" else 0), aggregated.stderr
    terminal_bytes = (tmp_path / "gate-terminal.json").read_bytes()
    terminal = json.loads(terminal_bytes)
    assert (terminal["quality_result"], terminal["gate_result"], terminal["reason_code"]) == (
        "skipped", verdict, "primary_findings" if primary == "failure" else "primary_pass",
    )
    encoded_output = tmp_path / "encode.out"
    encoder = gate_steps["encode-gate-terminal"]
    assert encoder["if"] == "always() && steps.aggregate-required-verdict.outcome != 'skipped'"
    encoded = _bash(encoder, env | {"GITHUB_OUTPUT": str(encoded_output)}, values)
    assert encoded.returncode == 0, encoded.stderr
    gate_outputs = _outputs(encoded_output)
    values["needs.gate.outputs.terminal_json_gz_b64"] = _render(
        jobs["gate"]["outputs"]["terminal_json_gz_b64"],
        {f"steps.encode-gate-terminal.outputs.{key}": val for key, val in gate_outputs.items()},
    )
    read_output = tmp_path / "terminal-read.out"
    received = _bash(steps["read-gate-terminal-for-ledger"], env | {"GITHUB_OUTPUT": str(read_output)}, values)
    assert received.returncode == 0, received.stderr
    assert (tmp_path / "gate-terminal/gate-terminal.json").read_bytes() == terminal_bytes
    assert read_output.read_text() == f"terminal_artifact_name=gate-terminal-v1-{REPO_ID}-{HEAD}-{RUN}-{ATTEMPT}\n"
    assert [(item["method"], item["path"].split("?")[0], item["path"].split("prefix=")[1]) for item in server.received] == [
        ("GET", "/ci-artifacts/", f"d30%2F{REPO_ID}%2Fgate-disposition-receipt-v3-"),
    ]

    build = steps["build-review-ledger"]
    assert _evaluate_ledger_if(build["if"], {
        "resolve-ledger-artifacts": "success", "read-primary-audit-for-ledger": "success",
        "read-gate-terminal-for-ledger": "success",
    }, job_success=True)
    values |= {
        "github.event.pull_request.base.sha": audit["base_sha"],
        "github.workflow_sha": audit["caller_sha"], "job.workflow_sha": audit["reusable_workflow_sha"],
        "steps.read-gate-terminal-for-ledger.outputs.terminal_artifact_name != '' && "
        "format('{0}/gate-terminal/gate-terminal.json', runner.temp) || ''":
            str(tmp_path / "gate-terminal/gate-terminal.json"),
    }
    inputs = {f"inputs.{key}": _render(str(val).lower() if isinstance(val, bool) else val, values)
              for key, val in build["with"].items()}
    action_step = yaml.safe_load((ACTION / "action.yml").read_text())["runs"]["steps"][0]
    built = _bash(action_step, env, values | inputs)
    assert built.returncode == 0, built.stderr
    payload = (tmp_path / "review-ledger/ledger.jsonl").read_bytes()
    # The CLI prints the row unsorted; the on-disk protocol sorts its keys.
    expected_payload = (json.dumps(json.loads(built.stdout), ensure_ascii=False, sort_keys=True) + "\n").encode()
    assert payload == expected_payload
    assert payload.count(b"\n") == 1 and payload.endswith(b"\n")
    row = json.loads(payload)
    assert {key: row[key] for key in identity} == identity
    assert row["pr_number"] == PR
    assert row["review"]["verdict"] == verdict
    assert row["preflight"] is row["install"] is row["review"]["coverage"] is None
    assert row["disposition_receipt_consumption"] == terminal["disposition_receipt_consumption"]
    assert SOURCE_RUN.encode() not in payload

    upload = steps["Upload v2 review effectiveness ledger"]
    assert _evaluate_ledger_if(upload["if"], {"build-review-ledger": "success"}, job_success=True)
    uploaded = _bash(upload, env, values)
    assert uploaded.returncode == 0, uploaded.stderr
    assert [(item["path"], item["body"]) for item in server.received if item["method"] == "PUT"] == [
        (f"/ci-artifacts/{D30_KEY}", payload),
    ]
    assert server.objects[f"/ci-artifacts/{D30_KEY}"] == payload


@pytest.mark.parametrize(("reusable", "source", "quality", "upload"), [
    ("false", SOURCE_RUN, "skipped", ""),
    ("", SOURCE_RUN, "skipped", ""),
    ("true", "", "skipped", ""),
    ("true", SOURCE_RUN, "success", ""),
    ("true", SOURCE_RUN, "skipped", "failure"),
])
def test_unverified_reuse_or_failed_upload_does_not_open_build(ledger_replay, tmp_path, reusable, source, quality, upload):
    _, steps, env, values, _ = ledger_replay
    resolved = _resolve(steps, env, values, reusable=reusable, source=source,
                        quality=quality, upload=upload)
    assert resolved.returncode == 1
    assert f"No matching required ledger input artifact found (quality upload outcome: {upload or 'unknown'})".encode() in resolved.stderr
    assert not Path(env["GITHUB_OUTPUT"]).exists()
    assert not _evaluate_ledger_if(steps["build-review-ledger"]["if"], {
        "resolve-ledger-artifacts": "failure", "read-primary-audit-for-ledger": "success",
        "read-gate-terminal-for-ledger": "success",
    }, job_success=True)
    assert not (tmp_path / "review-ledger/ledger.jsonl").exists()


def test_verified_reuse_still_requires_current_run_terminal(ledger_replay):
    _, steps, env, values, server = ledger_replay
    resolved = _resolve(steps, env, values)
    assert resolved.returncode == 0, resolved.stderr
    values |= {f"steps.resolve-ledger-artifacts.outputs.{key}": val
               for key, val in _outputs(Path(env["GITHUB_OUTPUT"])).items()}
    values["needs.gate.outputs.terminal_json_gz_b64"] = ""
    terminal_read = _bash(steps["read-gate-terminal-for-ledger"], env, values)
    assert terminal_read.returncode == 1
    assert b"Required gate terminal job output missing" in terminal_read.stderr
    assert "terminal_artifact_name" not in _outputs(Path(env["GITHUB_OUTPUT"]))
    assert not _evaluate_ledger_if(steps["build-review-ledger"]["if"], {
        "resolve-ledger-artifacts": "success", "read-primary-audit-for-ledger": "success",
        "read-gate-terminal-for-ledger": "failure",
    }, job_success=True)
    assert server.received == []
