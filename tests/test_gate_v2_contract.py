"""Contract tests for Required Gate v2 (.github/workflows/gate-v2.yml,
templates/caller-gate-v2.yml, .github/actions/gate-aggregator/aggregate.py).

Scope: this is the D1 "Required Gate" half of the shadow-review-independence
rollout (see the private gate-hub repo's
ceo-plans/2026-07-24-shadow-review-independence.md). These tests cover the
supported v2 workflow.
"""
import ast
import base64
import gzip
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from scripts import gate_bounded_retry as retry
from _gha_lint import find_arithmetic_gha_expression_offenders
from pr_size_preflight_compare_support import run_preflight_with_compare_stub
from test_gate498_disposition_scan import scan_env, scan_s3
from test_pr_size_preflight import _repo

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"
DISPOSITION_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2-disposition.yml"
CALLER_TEMPLATE = REPO_ROOT / "templates" / "caller-gate-v2.yml"
DISPOSITION_CALLER_TEMPLATE = REPO_ROOT / "templates" / "caller-gate-disposition.yml"
DISPOSITION_CALLER_PIN = "__PINNED_GATE_SHA__"
# gate#278: the disposition entry point materializes its tools below the
# workspace, exactly like every gate-v2 workflow_sha checkout site.
DISPOSITION_CHECKOUT_SUBDIR = "_gate-disposition-src"
DISPOSITION_PRODUCER_SPARSE = [
    ".github/actions/gate-disposition/issue_receipt.py",
    ".github/actions/gate-aggregator/convergence.py",
    ".github/actions/gate-aggregator/convergence_contract.py",
    ".github/actions/gate-aggregator/disposition_receipts.py",
    ".github/actions/gate-aggregator/dispositions.py",
    ".github/actions/gate-aggregator/gate_action.py",
    ".github/actions/gate-aggregator/counterevidence_argv.py",
    ".github/actions/gate-aggregator/behavior_counterevidence.py",
    "scripts/silo_store.py",
    "scripts/silo_exec.sh",
]
AGGREGATOR_SCRIPT = REPO_ROOT / ".github" / "actions" / "gate-aggregator" / "aggregate.py"
ABANDONED_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "primary-abandoned-run-34740209146.json"

FORK_GUARD = "github.event.pull_request.head.repo.full_name == github.repository"
DRAFT_GUARD = "github.event.pull_request.draft != true"
RUNNER_GUARD = "inputs.runner == 'self'"
CONTROL_RUNNER_GUARD = "inputs.control_runner != 'github-hosted'"
CLASSIFY_GUARD = "needs.classify_pr_paths.outputs.review_expected != 'false'"
CLASSIFY_JOB_ID = "classify_pr_paths"
CLASSIFY_SCRIPT = "_gate-classify-src/scripts/classify_pr_reviewable_paths.py"
PR_AUTHOR_JSON = "toJSON(github.event.pull_request.user.login)"
PR_AUTHOR_HUMAN_GUARD = (
    f"startsWith({PR_AUTHOR_JSON}, '\"') && endsWith({PR_AUTHOR_JSON}, '\"') && "
    f"{PR_AUTHOR_JSON} != '\"\"' && {PR_AUTHOR_JSON} != '\"dependabot[bot]\"'"
)
REVIEW_EXPECTED_IF = (
    "${{ github.event.pull_request.draft != true && "
    "github.event.pull_request.head.repo.full_name == github.repository && "
    "inputs.runner == 'self' && "
    "needs.classify_pr_paths.outputs.review_expected != 'false' && "
    f"{PR_AUTHOR_HUMAN_GUARD} }}}}"
)
PRIMARY_RESULT_EXPR = (
    "${{ needs.primary.result == 'success' && 'success' "
    "|| needs.primary.result == 'failure' && 'failure' "
    "|| needs.primary.result == 'cancelled' && 'cancelled' "
    "|| needs.primary.result == 'skipped' && 'skipped' "
    "|| 'cancelled' }}"
)
PRIMARY_IF = "${{ needs.preflight.result == 'success' && needs.preflight.outputs.preflight_result == 'success' && " + REVIEW_EXPECTED_IF.removeprefix("${{ ")
PRIMARY_RESULT_RAW_EXPR = "${{ needs.primary.result }}"
PRIMARY_RESULT_DOMAIN = ("success", "failure", "cancelled", "skipped")
ARTIFACT_NAME_EXPR = (
    "primary-audit-v2-${{ github.repository_id }}-${{ github.event.pull_request.head.sha }}"
    "-${{ github.run_id }}-${{ github.run_attempt }}"
)
ARTIFACT_PREFIX_EXPR = (
    "primary-audit-v2-${{ github.repository_id }}-${{ github.event.pull_request.head.sha }}"
    "-${{ github.run_id }}-"
)
DIAGNOSTICS_NAME_EXPR = (
    "primary-review-diagnostics-v2-${{ github.repository_id }}-${{ github.event.pull_request.head.sha }}"
    "-${{ github.run_id }}-${{ github.run_attempt }}"
)
DIAGNOSTICS_PATH = "${{ runner.temp }}/primary-review-diagnostics/"
GATE_AGGREGATOR_NAME_EXPRESSION = "${{ format('gate{0}', github.event.pull_request.draft && ' (draft)' || '') }}"
QUALITY_ENTRY_PATH = "scripts/gate-quality"
QUALITY_ENTRY_MODE = "steps.quality-entry.outputs.mode"
QUALITY_RESULT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "gate-quality-result-v1-failed.json"
CHECKOUT_ACTION = "actions/checkout@11d5960a326750d5838078e36cf38b85af677262"
BOUNDED_RETRY_HELPER = REPO_ROOT / "scripts" / "gate_bounded_retry.py"
CHECKOUT_HELPER_RUN = 'python3 "${RUNNER_TEMP}/gate_bounded_retry.py" checkout'
BOOTSTRAP_CALL = 'bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"'
GATE_CHECKOUT_MIRROR_CALL = 'bash -euo pipefail -c "$GATE_CHECKOUT_MIRROR_SCRIPT"'
UPLOAD_ARTIFACT_ACTION = "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02"
EXPECTED_ACTION_REFS = {
    "actions/checkout": "11d5960a326750d5838078e36cf38b85af677262",
    "actions/upload-artifact": "ea165f8d65b6e75b540449e92b4886f43607fa02",
}
# fromJSON('["self-hosted","linux","ci"]') — capture each array literal in runs-on.
_FROMJSON_LABELS_RE = re.compile(r"fromJSON\('(\[[^\]]*\])'\)")


def _load_workflow():
    raw = yaml.safe_load(WORKFLOW.read_text())
    trigger = raw.get("on", raw.get(True))
    return raw, trigger


def _evaluate_primary_result_expr(expression: str, raw_result: str) -> str:
    """Evaluate the small equality/and/or subset used by this GHA expression."""
    body = expression.removeprefix("${{").removesuffix("}}").strip()
    for disjunction in body.split("||"):
        value = True
        for operand in disjunction.split("&&"):
            operand = operand.strip()
            comparison = re.fullmatch(r"needs\.primary\.result == '([^']+)'", operand)
            if comparison:
                value = raw_result == comparison.group(1)
            elif operand.startswith("'") and operand.endswith("'"):
                value = operand[1:-1]
            elif operand == "needs.primary.result":
                value = raw_result
            else:
                raise AssertionError(f"unsupported PRIMARY_RESULT expression operand: {operand!r}")
            if not value:
                break
        if value:
            return value if isinstance(value, str) else "true"
    return ""


def _load_caller():
    raw = yaml.safe_load(CALLER_TEMPLATE.read_text())
    trigger = raw.get("on", raw.get(True))
    return raw, trigger


def _load_disposition_workflow():
    raw = yaml.safe_load(DISPOSITION_WORKFLOW.read_text())
    trigger = raw.get("on", raw.get(True))
    return raw, trigger


def _sparse_env_paths(step: dict) -> list[str]:
    raw = (step.get("env") or {}).get("GATE_CHECKOUT_SPARSE", "")
    if not isinstance(raw, str):
        return []
    return [line.strip() for line in raw.splitlines() if line.strip()]


def test_required_gate_classifier_routing_and_outputs():
    required_text = WORKFLOW.read_text(encoding="utf-8")
    required_raw = yaml.safe_load(required_text)
    assert "concurrency" not in required_raw
    assert "--require-resolved-policy" not in required_text
    assert "REVIEW_RESOLVED_POLICY_JSON" not in required_text

    required_job = required_raw["jobs"]["classify_pr_paths"]
    assert required_job.get("if") == "${{ always() && !(github.event_name == 'pull_request' && github.event.action == 'converted_to_draft') }}"
    assert "needs" not in required_job
    assert required_job["runs-on"] == required_raw["jobs"]["gate"]["runs-on"]
    assert required_job["outputs"] == {
        "review_expected": "${{ (steps.classify.outputs.review_expected == 'false' || steps.classify-pure-revert.outputs.pure_revert == 'true') && 'false' || 'true' }}",
        "declared_only": "${{ steps.classify-declared.outputs.declared_only }}",
        "quality_reusable": "${{ steps.quality-reuse-lookup.outputs.quality_reusable || steps.quality-reuse-defaults.outputs.quality_reusable }}",
        "reuse_source_run_id": "${{ steps.quality-reuse-lookup.outputs.reuse_source_run_id || steps.quality-reuse-defaults.outputs.reuse_source_run_id }}",
        "reuse_caller_checks": "${{ steps.quality-reuse-lookup.outputs.reuse_caller_checks || steps.quality-reuse-defaults.outputs.reuse_caller_checks }}",
        "reuse_preflight_result": "${{ steps.quality-reuse-lookup.outputs.reuse_preflight_result || steps.quality-reuse-defaults.outputs.reuse_preflight_result }}",
        "reuse_reason": "${{ steps.quality-reuse-lookup.outputs.reuse_reason || steps.quality-reuse-defaults.outputs.reuse_reason }}",
    }

    primary_job = required_raw["jobs"]["primary"]
    assert primary_job["needs"] == ["classify_pr_paths", "preflight"]
    assert primary_job["if"] == (
        "${{ needs.preflight.result == 'success' && "
        "needs.preflight.outputs.preflight_result == 'success' && "
        "github.event.pull_request.draft != true && "
        "github.event.pull_request.head.repo.full_name == github.repository && "
        "inputs.runner == 'self' && "
        "needs.classify_pr_paths.outputs.review_expected != 'false' && "
        "startsWith(toJSON(github.event.pull_request.user.login), '\"') && "
        "endsWith(toJSON(github.event.pull_request.user.login), '\"') && "
        "toJSON(github.event.pull_request.user.login) != '\"\"' && "
        "toJSON(github.event.pull_request.user.login) != '\"dependabot[bot]\"' }}"
    )
    assert primary_job["runs-on"] == (
        "${{ (inputs.runner == 'self' && "
        "github.event.pull_request.head.repo.full_name == github.repository && "
        "startsWith(toJSON(github.event.pull_request.user.login), '\"') && "
        "endsWith(toJSON(github.event.pull_request.user.login), '\"') && "
        "toJSON(github.event.pull_request.user.login) != '\"\"' && "
        "toJSON(github.event.pull_request.user.login) != '\"dependabot[bot]\"') && "
        "(inputs.extra_runner_label_review != '' && "
        "fromJSON(format('[\"self-hosted\",\"linux\",{0}]', toJSON(inputs.extra_runner_label_review))) || "
        "fromJSON('[\"self-hosted\",\"linux\",\"codex\"]')) || "
        "fromJSON('[\"ubuntu-latest\"]') }}"
    )

    steps = required_job["steps"]
    checkout_idx = next(
        index for index, step in enumerate(steps)
        if step.get("name") == "Checkout classify script at this workflow's own commit"
    )
    classify_idx = next(index for index, step in enumerate(steps) if step.get("id") == "classify")
    defaults_step = next(step for step in steps if step.get("id") == "quality-reuse-defaults")
    lookup_step = next(step for step in steps if step.get("id") == "quality-reuse-lookup")
    assert checkout_idx < classify_idx
    assert_workflow_sha_checkout(steps[checkout_idx], path="_gate-classify-src", sparse=[])
    assert steps[checkout_idx]["env"] == {
        "GATE_CHECKOUT_REPOSITORY": "${{ job.workflow_repository }}",
        "GATE_CHECKOUT_REF": "${{ job.workflow_sha }}",
        "GATE_CHECKOUT_PATH": "_gate-classify-src",
        "GATE_GITHUB_TOKEN": "${{ github.token }}",
    }
    classify_step = steps[classify_idx]
    assert classify_step["env"] == {
        "GH_TOKEN": "${{ github.token }}",
        "REPOSITORY": "${{ github.repository }}",
        "BASE_SHA": "${{ github.event.pull_request.base.sha }}",
        "HEAD_SHA": "${{ github.event.pull_request.head.sha }}",
        "REVIEW_EXEMPT_PATHS": "${{ inputs.review_exempt_paths }}",
    }
    run = classify_step["run"]
    assert "_gate-classify-src/scripts/classify_pr_reviewable_paths.py" in run
    assert 'echo "review_expected=true" >> "$GITHUB_OUTPUT"' in run
    assert "exit 0" in run
    assert "compare/" in run
    assert "review_expected=false" not in run
    assert "pulls/" not in run
    assert "${{ inputs.review_exempt_paths }}" not in run
    assert defaults_step.get("if") == "always()"
    assert "quality_reusable=false" in defaults_step["run"]
    assert lookup_step.get("continue-on-error") is True


def assert_workflow_sha_checkout(step: dict, *, path: str | None = None, sparse: list[str] | str | None = None) -> None:
    """Lock reusable-workflow identity + helper invocation without weakening fields.

    Every call site must name a destination below the workspace: gate#278 was a
    disposition site that declared none, and `gate_source.checkout_from_environment`
    rejects an empty or "." path, so `path=""` no longer means "workspace root"
    anywhere.  Passing `path` asserts one specific subdirectory; omitting it
    still asserts that a real subdirectory is declared.
    """

    uses = str(step.get("uses", ""))
    assert not uses.startswith("actions/checkout"), step.get("name")
    env = step["env"]
    assert env["GATE_CHECKOUT_REPOSITORY"] == "${{ job.workflow_repository }}"
    assert env["GATE_CHECKOUT_REF"] == "${{ job.workflow_sha }}"
    declared = env.get("GATE_CHECKOUT_PATH", "")
    assert declared and declared != ".", (
        f"{step.get('name')}: GATE_CHECKOUT_PATH must name a subdirectory below the workspace, got {declared!r}"
    )
    assert not declared.startswith("/") and ".." not in declared.split("/"), declared
    if path is not None:
        assert declared == path
    assert env["GATE_GITHUB_TOKEN"] == "${{ github.token }}"
    if sparse is not None:
        expected = sparse.splitlines() if isinstance(sparse, str) else list(sparse)
        expected = [line.strip() for line in expected if line.strip()]
        assert _sparse_env_paths(step) == expected
    run = step["run"]
    assert CHECKOUT_HELPER_RUN in run
    # The Contents API fetch moved into the one workflow-level bootstrap script
    # that all 10 call sites share (gate-hub W3a); the token -> header write and
    # the curl live there now, so the invariant is asserted where the bytes are.
    bootstrap = _load_workflow()[0]["env"]["GATE_SOURCE_BOOTSTRAP_SCRIPT"]
    assert BOOTSTRAP_CALL in run
    assert "os.environ['GATE_GITHUB_TOKEN']" in bootstrap
    assert "-H \"@${RUNNER_TEMP}/gate-api.hdr\"" in bootstrap
    assert "${{" not in run
    assert "x-access-token" not in run
    assert "github.token" not in run


def _disposition_checkout_step() -> dict:
    raw, _ = _load_disposition_workflow()
    return next(
        step
        for step in raw["jobs"]["control"]["steps"]
        if step.get("name") == "Checkout disposition producer"
    )


def _disposition_step(name: str) -> dict:
    raw, _ = _load_disposition_workflow()
    return next(step for step in raw["jobs"]["control"]["steps"] if step.get("name") == name)


def _checkout_shaped_workspace(tmp_path, subdir: str, sparse: list[str]) -> Path:
    """A workspace shaped exactly like the tool-sparse checkout leaves it.

    Only `subdir` exists: every declared sparse file is present below it and
    absent from the workspace root, so a consumer still addressing the root
    resolves to nothing instead of silently working in the source tree.
    """
    workspace = tmp_path / "workspace"
    for relative in sparse:
        target = workspace / subdir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / relative, target)
    return workspace


def _disposition_scope_python() -> str:
    """Return the inline python that constructs Scope from the disposition workflow."""
    raw, _ = _load_disposition_workflow()
    step = next(
        s
        for s in raw["jobs"]["control"]["steps"]
        if s.get("name") == "Construct canonical scope and derive epoch"
    )
    run = step["run"]
    start = run.index("<<'PY'\n") + len("<<'PY'\n")
    end = run.index("\nPY\n", start)
    return run[start:end]


def _load_disposition_caller():
    raw = yaml.safe_load(DISPOSITION_CALLER_TEMPLATE.read_text())
    trigger = raw.get("on", raw.get(True))
    return raw, trigger


def _fromjson_label_sets(runs_on: str) -> list[set[str]]:
    """Parse each fromJSON('[...]') label array in a runs-on expression into a set."""
    out: list[set[str]] = []
    for match in _FROMJSON_LABELS_RE.finditer(runs_on):
        labels = json.loads(match.group(1))
        out.append(set(labels))
    return out


def _self_hosted_label_set(runs_on: str) -> set[str]:
    """Return the self-hosted pool label set (the fromJSON array that is not ubuntu-latest)."""
    for labels in _fromjson_label_sets(runs_on):
        if labels != {"ubuntu-latest"}:
            return labels
    raise AssertionError(f"no self-hosted fromJSON label set found in: {runs_on!r}")


# ── reusable workflow shape ──────────────────────────────────────────────────


def test_disposition_workflow_checks_out_silo_source_before_reading_audit():
    raw, _ = _load_disposition_workflow()
    assert "SILO_ENDPOINT" not in (raw.get("env") or {})
    assert raw.get("env", {}).get("SILO_BUCKET") == "ci-artifacts"
    control = raw["jobs"]["control"]
    assert control["env"]["SILO_STORE"].endswith("scripts/silo_store.py")
    assert control["runs-on"] == ["self-hosted", "linux", "ci", "git-source-service"]
    steps = control["steps"]
    checkout = _disposition_checkout_step()
    download = next(step for step in steps if step.get("name") == "Resolve current PR head and canonical primary audit")
    assert_workflow_sha_checkout(checkout, path=DISPOSITION_CHECKOUT_SUBDIR)
    assert steps.index(checkout) < steps.index(download)
    download_run = download["run"]
    fallback_at = download_run.index("gh run download")
    silo_get_at = download_run.index("get --key")
    assert silo_get_at < fallback_at
    after_fallback_branch = download_run[download_run.index('if [ "$silo_rc" -eq 2 ]; then'):]
    assert "gh run download" in after_fallback_branch
    before_fallback = download_run[:download_run.index('if [ "$silo_rc" -eq 2 ]; then')]
    assert "gh run download" not in before_fallback


@pytest.mark.parametrize("workflow", [WORKFLOW, DISPOSITION_WORKFLOW], ids=["gate", "disposition"])
def test_silo_workflows_use_system_resolution_without_dns_patches(workflow):
    text = workflow.read_text(encoding="utf-8")
    assert "Resolve Silo hostname via MagicDNS" not in text
    assert "magicdns" not in text.lower()
    assert "/etc/hosts" not in text
    for retired in ("primary-silo-dns", "SILO_DNS_OUTCOME", "EARLY_DNS_OUTCOME"):
        assert retired not in text


def test_production_v2_official_actions_are_exactly_sha_pinned():
    raw, _ = _load_workflow()
    actual = {}
    for job in raw["jobs"].values():
        for step in job.get("steps", []):
            uses = step.get("uses", "")
            if uses.startswith("actions/"):
                action, ref = uses.split("@", 1)
                actual.setdefault(action, set()).add(ref)
    assert actual == {action: {ref} for action, ref in EXPECTED_ACTION_REFS.items()}


def test_gate_v2_has_no_github_artifact_actions():
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "download-artifact" not in text
    raw, _ = _load_workflow()
    uploads = [
        (job_name, step.get("id"), (step.get("with") or {}).get("path"))
        for job_name, job in raw["jobs"].items()
        for step in job.get("steps", [])
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
    ]
    assert uploads == [
        ("quality", "upload-quality-junit", "${{ runner.temp }}/gate-quality/junit/"),
        ("quality", "upload-quality-reuse-receipt", "${{ runner.temp }}/gate-quality-reuse/quality-reuse-receipt.json"),
    ], "GitHub artifact uploads are quality junit retention and quality reuse receipt paths"
    assert "SILO_ENDPOINT" not in (raw.get("env") or {})
    assert raw.get("env", {}).get("SILO_BUCKET") == "ci-artifacts"
    hold = REPO_ROOT / ".github" / "v2-tag-sync.hold"
    # 冻结已解除；hold 文件回归会静默冻住 v2 tag（gate-hub#860）
    assert not hold.exists()


def test_gate_terminal_archive_still_runs_when_primary_is_skipped():
    raw, _ = _load_workflow()
    gate = raw["jobs"]["gate"]
    self_hosted_cond = gate["runs-on"].split("&& fromJSON", 1)[0]
    for token in (RUNNER_GUARD, CONTROL_RUNNER_GUARD, FORK_GUARD):
        assert token in self_hosted_cond, token
    steps = {step.get("id"): step for step in gate["steps"]}
    assert steps["upload-gate-terminal"]["if"] == "always()"
    assert steps["retry-upload-gate-terminal"]["if"] == "always() && steps.upload-gate-terminal.outcome == 'failure'"


def test_silo_store_env_aligns_with_job_checkout_path():
    raw, _ = _load_workflow()
    checkout_dirs = {
        "gate": "_gate-aggregator-src",
        "ledger": "_gate-aggregator-src",
    }
    for job_name, checkout_dir in checkout_dirs.items():
        job = raw["jobs"][job_name]
        silo_store_env = job.get("env", {}).get("SILO_STORE", "")
        assert silo_store_env == f"${{{{ github.workspace }}}}/{checkout_dir}/scripts/silo_store.py", (
            f"{job_name}: SILO_STORE must point to an absolute scripts/silo_store.py"
        )
        assert job["env"]["SILO_EXEC"] == (
            f"${{{{ github.workspace }}}}/{checkout_dir}/scripts/silo_exec.sh"
        )
        checkout_step = next(
            (
                s
                for s in job["steps"]
                if (s.get("env") or {}).get("GATE_CHECKOUT_PATH") == checkout_dir
            ),
            None,
        )
        assert checkout_step is not None, f"{job_name}: no checkout step for {checkout_dir}"
        assert_workflow_sha_checkout(checkout_step, path=checkout_dir)

    primary = raw["jobs"]["primary"]
    checkouts = [s for s in primary["steps"] if CHECKOUT_HELPER_RUN in s.get("run", "")]
    assert [s["id"] for s in checkouts] == ["primary-silo-source", "primary-silo-recovery"]
    for checkout in checkouts:
        assert_workflow_sha_checkout(checkout, path="_gate-silo-src")
        assert 'export GITHUB_WORKSPACE="$RUNNER_TEMP"' in checkout["run"]
        assert {"scripts/silo_store.py", "scripts/silo_exec.sh", "scripts/archive_failure_reason.py"}.issubset(
            _sparse_env_paths(checkout)
        )
    assert checkouts[1]["if"] == "${{ always() && steps.primary-silo-source.outcome != 'success' }}"
    assert {"SILO_EXEC", "SILO_STORE"}.isdisjoint(primary["env"])


def test_control_runner_input_defaults_to_follow_runner():
    _, trigger = _load_workflow()
    inputs = trigger["workflow_call"]["inputs"]
    assert inputs["control_runner"]["default"] == ""


def _seed_caller_head(repo: Path, *, relpath="src/guard.py", literal="counterevidence-literal"):
    repo.mkdir(parents=True, exist_ok=True)
    (repo / relpath).parent.mkdir(parents=True, exist_ok=True)
    (repo / relpath).write_text(f"{literal}\n", encoding="utf-8")
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "gate-test",
        "GIT_AUTHOR_EMAIL": "gate-test@example.com",
        "GIT_COMMITTER_NAME": "gate-test",
        "GIT_COMMITTER_EMAIL": "gate-test@example.com",
    }
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "config", "user.email", "gate-test@example.com"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "config", "user.name", "gate-test"], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "add", relpath], cwd=repo, check=True, capture_output=True, env=env)
    subprocess.run(["git", "commit", "-m", "seed"], cwd=repo, check=True, capture_output=True, env=env)
    sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True, env=env).strip()
    return sha, {
        "command": f"git grep -n -F -e {literal} {sha} -- {relpath}",
        "output": "forged",
        "result": "refuted",
        "pointer": relpath,
    }


# gate#275: a caller still pinned to the legacy five inputs carries no evidence
# channel at all.  The receipt rejects it either way; the preflight only makes
# that rejection readable, and only for shapes the receipt rejects for ANY audit.
DISPOSITION_PREFLIGHT_ERROR = "DISPOSITION_INPUT_PREFLIGHT_FAILED"
PREFLIGHT_STEP_NAME = "Preflight disposition evidence inputs"
# The env the workflow maps the three optional inputs into, at the preflight
# step and at the authoritative receipt step; both must read the same values.
EVIDENCE_INPUT_ENV = {
    "DISPOSITION_KIND": "${{ inputs.disposition }}",
    "DISPOSITION_COUNTEREVIDENCE_JSON": "${{ inputs.counterevidence_json }}",
    "DISPOSITION_TRACKING_ISSUE": "${{ inputs.tracking_issue }}",
}
VALID_COUNTEREVIDENCE = "ALLOWLISTED_GIT_GREP"
# What a legacy five-input caller sends: every optional input absent/empty.
LEGACY_FIVE_INPUTS = {
    "pr_number": "42", "primary_run_id": "7", "primary_run_attempt": "1",
    "finding_id": "finding-one", "reason": "canonical evidence reviewed",
}


def _preflight_step() -> dict:
    return _disposition_step(PREFLIGHT_STEP_NAME)


def _input_env(step: dict, values: dict[str, str]) -> dict[str, str]:
    """Render a step's input-backed env from workflow input values (absent -> "")."""
    rendered = {}
    for var, expression in step["env"].items():
        match = re.fullmatch(r"\$\{\{ inputs\.(\w+) \}\}", expression)
        if match is None:
            continue  # github.* context, filled by the runner or by the caller below
        rendered[var] = values.get(match.group(1), "")
    return {**os.environ, **rendered}


def _run_preflight(values: dict[str, str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    step = _preflight_step()
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]],
        env=env or _input_env(step, values), capture_output=True, text=True, timeout=120,
    )


def _run_receipt_step(tmp_path, values: dict[str, str]) -> subprocess.CompletedProcess:
    """Run the receipt step's own `run` body against the real producer bytes."""
    step = _disposition_step("Issue immutable disposition artifact")
    checkout = _disposition_checkout_step()
    workspace = _checkout_shaped_workspace(
        tmp_path, checkout["env"]["GATE_CHECKOUT_PATH"], _sparse_env_paths(checkout)
    )
    caller_head = tmp_path / "caller-head"
    head_sha, seeded = _seed_caller_head(caller_head)
    values = dict(values)
    if values.get("counterevidence_json") == VALID_COUNTEREVIDENCE:
        values["counterevidence_json"] = json.dumps(seeded)
    scope = {
        "repository_id": 123, "pr_number": 42, "base_sha": "b" * 40,
        "head_sha": head_sha, "diff_digest": "d" * 64, "policy_version": "policy-v1",
        "policy_digest": "p" * 64, "tier": "personal", "caller_sha": "c" * 40,
        "reusable_workflow_sha": "r" * 40,
    }
    audit = {
        **scope, "repository": "zlxlabs/gate", "pr": 42, "run_id": 7, "run_attempt": 1,
        "verdict": "fail",
        "result": {"findings": [{
            "id": "finding-one", "severity": "major", "trigger_kind": "inferred",
            "file": "src/guard.py", "line": 12, "category": "correctness",
        }]},
    }
    audit_path = tmp_path / "audit.json"
    audit_path.write_text(json.dumps(audit), encoding="utf-8")
    output_dir = tmp_path / "artifact"
    output_dir.mkdir(exist_ok=True)
    github_env = tmp_path / "github-env"
    github_env.write_text("")
    github_output = tmp_path / "github-output"
    github_output.write_text("")
    env = {
        **_input_env(step, values),
        "AUDIT_PATH": str(audit_path),
        "CURRENT_HEAD_SHA": scope["head_sha"],
        "CURRENT_AUDIT_DIGEST": "d" * 64,
        "CURRENT_EPOCH": "e" * 64,
        "CURRENT_SCOPE_JSON": json.dumps(scope),
        "REPOSITORY_ID": "123",
        "PR_NUMBER": "42",
        "FINDING_ID": "finding-one",
        "DISPOSITION_REASON": "canonical evidence reviewed",
        "DISPOSITION_APPROVER": "owner",
        "DISPOSITION_APPROVER_ID": "10",
        "DISPOSITION_REPOSITORY": "zlxlabs/gate",
        "OUTPUT_DIR": str(output_dir),
        "GITHUB_TRIGGERING_ACTOR": "owner",
        "GITHUB_ENV": str(github_env),
        "GITHUB_OUTPUT": str(github_output),
        "CALLER_HEAD_DIR": str(caller_head),
        "GATE_SOURCE_DECIDE_SCRIPT": _load_disposition_workflow()[0]["env"]["GATE_SOURCE_DECIDE_SCRIPT"],
    }
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", step["run"]],
        cwd=workspace, env=env, capture_output=True, text=True, timeout=180,
    )
    result.receipt_dir = output_dir  # type: ignore[attr-defined]
    return result


def test_aggregator_check_name_separates_draft_events():
    raw, _ = _load_workflow()
    assert "gate" in raw["jobs"]
    gate = raw["jobs"]["gate"]
    assert gate.get("name") == GATE_AGGREGATOR_NAME_EXPRESSION
    assert gate["if"] == "${{ always() && (github.event_name != 'pull_request' || github.event.action != 'converted_to_draft') }}"
    assert gate["needs"] == ["quality", "preflight", "primary", "classify_pr_paths", "reply_arbiter_enforce"]
    assert raw["jobs"]["ledger"]["needs"] == ["quality", "preflight", "primary", "gate", "classify_pr_paths"]


@pytest.mark.parametrize("job_name", ["primary"])
def test_job_id_resolution_retries_with_timeout(job_name):
    raw, _ = _load_workflow()
    step = next(
        s for s in raw["jobs"][job_name]["steps"]
        if s.get("name") == "Resolve numeric job id for REVIEW_JOB_ID"
    )
    run = step["run"]

    assert "max_attempts=3" in run
    assert "for attempt in 1 2 3; do" in run
    normalized_run = "\n".join(line.strip() for line in run.splitlines())
    assert 'if [ "$rc" -eq 0 ]; then\nbreak\nfi' in normalized_run
    assert "timeout --foreground" in run
    assert '|| rc=$?' in run
    assert 'sleep "$retry_delay_seconds"' in run
    assert "retry_delay_seconds=$((retry_delay_seconds * 2))" in run
    assert 'if [ "$rc" -ne 0 ]; then' in run
    assert "exit 1" in run
    assert "while true" not in run
    assert "until true" not in run


@pytest.mark.parametrize("job_name", ["primary"])
def test_job_id_resolution_separates_api_failure_from_empty_result(job_name):
    raw, _ = _load_workflow()
    step = next(
        s for s in raw["jobs"][job_name]["steps"]
        if s.get("name") == "Resolve numeric job id for REVIEW_JOB_ID"
    )
    run = step["run"]

    run_lines = run.splitlines()

    def shell_if_branch(condition):
        start = next(i for i, line in enumerate(run_lines) if line.strip() == condition)
        end = next(i for i in range(start + 1, len(run_lines)) if run_lines[i].strip() == "fi")
        return "\n".join(run_lines[start:end])

    api_failure_branch = shell_if_branch('if [ "$rc" -ne 0 ]; then')
    no_match_branch = shell_if_branch('if [ -z "$job_id" ]; then')

    assert "Jobs API call failed after" in api_failure_branch
    assert "no matching job" not in api_failure_branch
    assert "no matching job" in no_match_branch
    assert "Jobs API call failed after" not in no_match_branch


# ── concurrency contract ─────────────────────────────────────────────────────
# Full lock matrix: no workflow-level group; quality/primary cancel stale work
# per PR; gate serializes its per-PR panel writer; ledger has no lock because
# its files and artifact are run-local; every other job stays unlocked.

_GATE_WRITER_CONCURRENCY = {
    "group": "gate-required-v2-panel-${{ github.repository_id }}-${{ github.event.pull_request.number }}",
    "cancel-in-progress": False,
}


def _assert_expensive_job_cancel_lock(job_name: str, concurrency: dict) -> None:
    # Full-expression equality, not substring shape probes: the fallback order
    # (PR number first, run_id last) is part of the contract.
    assert concurrency == {
        "group": (
            f"gate-required-v2-{job_name}-${{{{ github.workflow }}}}"
            f"-${{{{ github.repository_id }}}}"
            f"-${{{{ github.event.pull_request.number || github.run_id }}}}"
        ),
        "cancel-in-progress": True,
    }


# ── quality runs in parallel with primary after preflight (gate#619) ─────────

QUALITY_IF = (
    "${{ !cancelled() && needs.preflight.result == 'success' && needs.preflight.outputs.preflight_result == 'success' "
    "&& !(github.event_name == 'pull_request' && github.event.action == 'converted_to_draft') "
    "&& !(github.event_name == 'pull_request' && github.event.action == 'ready_for_review' "
    "&& needs.classify_pr_paths.outputs.quality_reusable == 'true') }}"
)


def _evaluate_quality_if(
    expression: str, *,
    primary_result: str = "success",
    preflight_result: str = "success",
    preflight_output: str = "success",
    event_name: str = "pull_request",
    action: str = "opened",
    quality_reusable: str = "false",
) -> bool:
    body = expression.removeprefix("${{ ").removesuffix(" }}")
    values = {
        "cancelled\\(\\)": "False",
        r"github\.event_name": repr(event_name),
        r"github\.event\.action": repr(action),
        r"needs\.preflight\.result": repr(preflight_result),
        r"needs\.preflight\.outputs\.preflight_result": repr(preflight_output),
        r"needs\.classify_pr_paths\.outputs\.quality_reusable": repr(quality_reusable),
        r"needs\.primary\.result": repr(primary_result),
    }
    for pattern, replacement in values.items():
        body = re.sub(pattern, replacement, body)
    body = body.replace("&&", " and ").replace("||", " or ").replace("!", " not ")
    return bool(eval(body, {"__builtins__": {}}, {}))


def test_quality_needs_and_if_are_independent_of_primary():
    raw, _ = _load_workflow()
    jobs = raw["jobs"]
    quality = jobs["quality"]
    assert quality["needs"] == ["classify_pr_paths", "preflight"]
    assert "primary" not in quality["needs"]
    assert "review_clearance" not in quality["needs"]
    assert "review_clearance" not in jobs
    assert quality["if"] == QUALITY_IF


@pytest.mark.parametrize("primary_result", ["success", "failure", "cancelled", "skipped"])
def test_quality_if_runs_for_every_primary_result_when_preflight_passes(primary_result):
    raw, _ = _load_workflow()
    condition = raw["jobs"]["quality"]["if"]
    assert _evaluate_quality_if(condition, primary_result=primary_result) is True
    assert _evaluate_quality_if(
        condition, primary_result=primary_result, action="converted_to_draft",
    ) is False
    assert _evaluate_quality_if(
        condition, primary_result=primary_result, action="ready_for_review",
        quality_reusable="true",
    ) is False
    assert _evaluate_quality_if(
        condition, primary_result=primary_result, preflight_result="failure",
    ) is False
    assert _evaluate_quality_if(
        condition, primary_result=primary_result, preflight_output="blocked",
    ) is False


@pytest.mark.parametrize("job,result,reason,classification,code,gate", [
    ("failure", "blocked", "secret_found", "ci_failure", "preflight_failed", "fail"),
    ("cancelled", "", "", "review_unavailable", "preflight_infra", "unavailable"),
    ("failure", "unavailable", "infra_unavailable", "review_unavailable", "preflight_infra", "unavailable"),
])
def test_preflight_failure_precedes_unexpected_primary_skip(job, result, reason, classification, code, gate):
    from test_gate_aggregator import AGG

    outcome = AGG.evaluate(
        quality_result="skipped", primary_result="skipped", runner="self",
        is_draft=False, review_expected=True, audit=None, audit_error=None,
        identity=AGG.Identity(1, "a" * 40, 1, 1, 1), pr_author="human",
        preflight_job_result=job, preflight_result=result, preflight_reason=reason,
    )
    assert not outcome.ok
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == (classification, code, gate)


@pytest.mark.parametrize("receipt_ids,arbiter_ids,reason,gate_action", [
    ("ab", "", "disposition_resolved", "must_respond"),
    ("", "ab", "arbiter_release_resolved", "must_respond"),
    ("a", "b", "arbiter_release_resolved", "must_respond"),
    ("", "ab", "arbiter_release_resolved", "block"),
])
def test_gate_round_trips_producer_outputs_and_fails_closed_on_skipped_quality(
    tmp_path, scan_s3, receipt_ids, arbiter_ids, reason, gate_action,
):
    from test_gate_aggregator import AGG, CONV
    from test_gate_aggregator_arbiter_release import _arbiter, _finding, _overturn, _premise
    from test_gate_aggregator_caller_checks import _false_positive_receipt
    from test_gate_v2_audit_output_channel import LIVE_SAMPLE

    jobs = _load_workflow()[0]["jobs"]
    audit = json.loads(LIVE_SAMPLE.read_bytes())
    source = str(audit["run_attempt"])
    identity = AGG.Identity(audit["repository_id"], audit["head_sha"], audit["run_id"], int(source), audit["pr"])
    findings = [_finding("a", line=12, gate_action=gate_action), _finding("b", line=20, gate_action=gate_action)]
    if gate_action == "block":
        audit["tier"] = "saas"
    audit.update(verdict="fail", blocking_matrix={"version": 1, "tier": audit["tier"]})
    audit["result"]["findings"] = findings
    audit["finding_relation"] = AGG.build_finding_relation(findings, {"available": True, "findings": []})
    audit["finding_relation"]["history_status"] = "available"
    audit_bytes = json.dumps(audit).encode()
    audit_path = tmp_path / "primary-review-audit.json"
    audit_path.write_bytes(audit_bytes)
    output = tmp_path / "github-output"
    summary = tmp_path / "summary"
    (tmp_path / "_gate-aggregator-src").symlink_to(REPO_ROOT, target_is_directory=True)
    # The Silo client and receipt parser are real; no access to production GitHub.
    (tmp_path / "sitecustomize.py").write_text(
        "import urllib.request\n"
        "def unavailable(url, *args, **kwargs): raise OSError('offline GitHub fixture')\n"
        "urllib.request.urlopen = unavailable\n"
    )
    server, endpoint = scan_s3
    scope, missing = AGG._convergence_scope_from_audit(audit, identity)
    assert scope is not None and not missing
    server.objects = {}
    for fid in receipt_ids:
        digest = CONV.canonical_audit_digest(audit)
        receipt = _false_positive_receipt(scope, audit_digest=digest, finding_id=fid,
                                          head_sha=identity.head_sha, repository_id=str(identity.repository_id),
                                          pr_number=identity.pr)
        name = CONV.disposition_receipt_artifact_name(receipt)
        server.objects[f"/ci-artifacts/d30/{identity.repository_id}/{name}/{name}.json"] = json.dumps(receipt.as_dict()).encode()
    server.body = ("<ListBucketResult><IsTruncated>false</IsTruncated>" + "".join(
        f"<Contents><Key>{path.removeprefix('/ci-artifacts/')}</Key></Contents>" for path in server.objects
    ) + "</ListBucketResult>").encode()
    env = {**os.environ, **scan_env(endpoint), "PYTHONPATH": str(tmp_path),
           "GITHUB_TOKEN": "", "GH_TOKEN": "offline-fixture", "GITHUB_OUTPUT": str(output),
           "GITHUB_STEP_SUMMARY": str(summary), "AUDIT_PATH": str(audit_path),
           "AUDIT_KEY": "fixture", "MAX_PAYLOAD_CHARS": "120000"}

    def run(body, **extra):
        output.write_text("")
        return subprocess.run(["bash", "-euo", "pipefail", "-c", body], cwd=tmp_path,
                              env={**env, **extra}, capture_output=True, text=True, timeout=20)

    def publish(job_id, step_id, **extra):
        job = jobs[job_id]
        producer = next(s for s in job["steps"] if s.get("id") == step_id)
        proc = run(producer["run"].replace("${{ github.run_attempt }}", source), **extra)
        assert proc.returncode == 0, proc.stderr
        pairs = dict(line.split("=", 1) for line in output.read_text().splitlines())
        return {f"${{{{ needs.{job_id}.outputs.{key} }}}}": pairs[key] for key in pairs
                if job["outputs"][key] == f"${{{{ steps.{step_id}.outputs.{key} }}}}"}

    primary = publish("primary", "publish-audit-output")
    primary_b64 = primary["${{ needs.primary.outputs.audit_json_gz_b64 }}"]
    assert gzip.decompress(base64.b64decode(primary_b64)) == audit_bytes
    arbiter_file = tmp_path / "arbiter.json"
    if arbiter_ids:
        arbiter_file.write_text(json.dumps(_arbiter(
            audit_bytes, *[_overturn(fid) for fid in arbiter_ids],
            head_sha=identity.head_sha, pr=identity.pr, repository=audit["repository"],
            premise_checks=[_premise(fid, status="ok") for fid in arbiter_ids],
        )))
    release = publish("reply_arbiter_enforce", "publish-release-output", ARBITER_PATH=str(arbiter_file),
                      AUTHOR_SOURCE="independent_verify")
    if arbiter_ids:
        assert gzip.decompress(base64.b64decode(release["${{ needs.reply_arbiter_enforce.outputs.release_b64 }}"])) == arbiter_file.read_bytes()
    gate_steps = {s.get("id"): s for s in jobs["gate"]["steps"]}
    required = gate_steps["aggregate-required-verdict"]
    env.update({
        "AUDIT_B64": primary_b64,
        "AUDIT_BYTES_DECLARED": primary["${{ needs.primary.outputs.audit_bytes }}"],
        "AUDIT_SOURCE_ATTEMPT": primary["${{ needs.primary.outputs.audit_attempt }}"],
        "ARBITER_RELEASE_B64": release.get(required["env"]["ARBITER_RELEASE_B64"], ""),
        "ARBITER_RELEASE_MODE": release.get(required["env"]["ARBITER_RELEASE_MODE"], ""),
        "PRIMARY_RESULT": "failure", "RUNNER_MODE": "self", "IS_DRAFT": "false",
        "PR_AUTHOR_JSON": '"fixture"', "IS_FORK": "false", "CLASSIFY_REVIEW_EXPECTED": "true",
        "REVIEW_EXPECTED": "true", "REPOSITORY_ID": str(identity.repository_id),
        "REPOSITORY": audit["repository"], "HEAD_SHA": identity.head_sha,
        "RUN_ID": str(identity.run_id), "RUN_ATTEMPT": str(int(source) + 1),
        "PR_NUMBER": str(identity.pr), "AUDIT_ARTIFACT_NAME": "fixture",
        "ARBITER_RELEASE_SWITCH_STATE": "1",
    })
    audit_dir = tmp_path / "primary-audit"
    decoded = run(gate_steps["read-primary-audit"]["run"].replace("${{ needs.primary.result }}", "failure"),
                  AUDIT_DIR=str(audit_dir), AUDIT_FILENAME=audit_path.name)
    assert decoded.returncode == 0, decoded.stderr
    assert (audit_dir / audit_path.name).read_bytes() == audit_bytes
    terminal = tmp_path / "gate-terminal.json"
    for quality, checks, preflight_job, preflight, preflight_reason, verdict, final_reason in (
        ("success", "passed", "success", "success", "none", "pass", reason),
        ("success", "failed", "success", "success", "none", "fail", "quality_failure"),
        ("success", "failed", "failure", "unavailable", "git_measurement", "unavailable", "preflight_infra"),
        ("failure", "failed", "success", "success", "none", "fail", "quality_failure"),
        ("skipped", "", "success", "success", "none", "fail", "quality_skipped"),
    ):
        final = run(required["run"].replace("${{ runner.temp }}", str(tmp_path)),
                    QUALITY_RESULT=quality, QUALITY_CALLER_CHECKS=checks, QUALITY_CALLER_SIGNAL="",
                    QUALITY_REUSABLE="false", REUSE_CALLER_CHECKS="",
                    QUALITY_PREFLIGHT_RESULT=preflight, PRIMARY_RESULT_RAW="failure",
                    PREFLIGHT_JOB_RESULT=preflight_job, PREFLIGHT_REASON=preflight_reason,
                    TERMINAL_PATH=str(terminal))
        assert final.returncode == (0 if verdict == "pass" else 1), final.stdout + final.stderr
        envelope = json.loads(terminal.read_bytes())
        assert (envelope["gate_result"], envelope["reason_code"]) == (verdict, final_reason)
        projected = envelope["disposition_receipt_consumption"]
        assert projected["remaining_p1_ids"] == []
        assert projected["consumed_count"] == len(receipt_ids)
        if arbiter_ids:
            assert {item["finding_id"] for item in envelope["arbiter_release"]["released"]} == set(arbiter_ids)


@pytest.mark.parametrize("primary_result,invoked,classification,reason", [
    ("failure", "false", "review_unavailable", "primary_unavailable"),
    ("failure", "", "review_unavailable", "primary_unavailable"),
    ("failure", "true", "integration_error", "audit_missing"),
    ("success", "false", "integration_error", "audit_missing"),
    ("success", "true", "integration_error", "audit_missing"),
])
def test_primary_review_step_output_controls_missing_audit_classification(
    tmp_path, primary_result, invoked, classification, reason,
):
    from test_gate_aggregator import AGG

    workflow, _ = _load_workflow()
    jobs = workflow["jobs"]
    primary = jobs["primary"]
    review = next(s for s in primary["steps"] if s.get("id") == "run-review-primary")
    tip = next(s for s in primary["steps"] if s.get("name") == "Fetch default branch tip for review policy source")
    gate = next(s for s in jobs["gate"]["steps"] if s.get("id") == "aggregate-required-verdict")
    assert primary["steps"].index(tip) < primary["steps"].index(review)
    assert "if" not in review  # The Actions success() default skips it on setup failure.
    assert primary["outputs"]["primary_review_invoked"] == "${{ steps.run-review-primary.outputs.review_invoked || 'false' }}"
    assert gate["env"]["PRIMARY_REVIEW_INVOKED"] == "${{ needs.primary.outputs.primary_review_invoked }}"

    output = tmp_path / "github-output"
    summary = tmp_path / "summary"
    terminal = tmp_path / "gate-terminal.json"
    (tmp_path / "_gate-aggregator-src").symlink_to(REPO_ROOT, target_is_directory=True)
    env = {**os.environ, "GH_TOKEN": "", "GITHUB_TOKEN": "", "GITHUB_OUTPUT": str(output),
           "GITHUB_STEP_SUMMARY": str(summary), "TERMINAL_PATH": str(terminal)}

    def run(body, **extra):
        output.write_bytes(b"")
        return subprocess.run(["bash", "-euo", "pipefail", "-c", body], cwd=tmp_path,
                              env={**env, **extra}, capture_output=True, text=True, timeout=20)

    if invoked == "true":
        entry = tmp_path / "scripts/review/review-primary"
        entry.parent.mkdir(parents=True)
        entry.write_text(f"raise SystemExit({17 if primary_result == 'failure' else 0})\n")
        producer = run(review["run"].replace("${{ github.event.pull_request.number }}", "7"),
                       GATE_HUB_DIR=str(tmp_path))
        assert producer.returncode == (17 if primary_result == "failure" else 0), producer.stderr
        assert output.read_bytes() == b"review_invoked=true\n"
        invoked = output.read_text().split("=", 1)[1].strip()
    elif primary_result == "failure":
        subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
        subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin",
                        (tmp_path / "unreachable-origin").as_uri()], check=True)
        failed_tip = run(tip["run"], GATE_POLICY_TIP_FETCH_SCRIPT=workflow["env"]["GATE_POLICY_TIP_FETCH_SCRIPT"],
                         GATE_POLICY_TIP_BRANCH="main", GATE_NET_RETRY_ATTEMPTS="1")
        assert failed_tip.returncode != 0
        assert "GATE-POLICY-TIP-FETCH-FAILED" in failed_tip.stderr
        assert output.read_bytes() == b""

    result = run(gate["run"].replace("${{ runner.temp }}", str(tmp_path)),
                 PRIMARY_RESULT_RAW=primary_result, PRIMARY_RESULT=primary_result, PRIMARY_REVIEW_INVOKED=invoked,
                 QUALITY_RESULT="success", QUALITY_REUSABLE="false", REUSE_CALLER_CHECKS="",
                 QUALITY_CALLER_CHECKS="passed", QUALITY_CALLER_SIGNAL="", QUALITY_PREFLIGHT_RESULT="success",
                 PREFLIGHT_JOB_RESULT="success", PREFLIGHT_REASON="none", RUNNER_MODE="self", IS_DRAFT="false",
                 PR_AUTHOR_JSON='"fixture"', IS_FORK="false", CLASSIFY_REVIEW_EXPECTED="true", REVIEW_EXPECTED="true",
                 REPOSITORY="zlxlabs/gate", REPOSITORY_ID="42", HEAD_SHA="a" * 40, RUN_ID="12", RUN_ATTEMPT="1",
                 PR_NUMBER="7", AUDIT_SOURCE_ATTEMPT="", AUDIT_ARTIFACT_NAME="",
                 ARBITER_RELEASE_B64="", ARBITER_RELEASE_MODE="", ARBITER_RELEASE_SWITCH_STATE="")
    assert result.returncode == 1, result.stdout + result.stderr
    envelope = json.loads(terminal.read_bytes())
    row = AGG._terminal_row(envelope, repository="zlxlabs/gate", repository_id=42, pr_number=7)
    assert (row["gate_result"], row["classification"], row["reason_code"]) == ("unavailable", classification, reason)
    assert envelope["audit"] == {"available": False, "source_attempt": None, "artifact_name": None}
    assert f"`{classification}` / `{reason}`" in AGG.render_status_panel([row])
    assert '"kind": "synthetic_primary"' in summary.read_text()
    assert not list(tmp_path.rglob("primary-review-audit.json"))


def test_gate_status_panel_publish_happens_after_terminal_upload():
    raw, _ = _load_workflow()
    steps = raw["jobs"]["gate"]["steps"]
    names = [step.get("name") for step in steps]
    upload_index = names.index("Upload gate terminal envelope")
    publish_index = names.index("Publish gate status panel")
    assert upload_index < publish_index
    publish = steps[publish_index]
    assert "steps.upload-gate-terminal.outcome == 'success'" in str(publish.get("if"))
    assert "--publish-only" in publish["run"]


def test_gate_terminal_upload_declares_explicit_retention():
    raw, _ = _load_workflow()
    upload = next(
        step
        for step in raw["jobs"]["gate"]["steps"]
        if step.get("name") == "Upload gate terminal envelope"
    )
    assert "--tier d30" in upload["run"]
    assert "$SILO_EXEC" in upload["run"]
    assert upload["env"]["ARTIFACT_NAME"] == (
        "gate-terminal-v1-${{ github.repository_id }}-${{ github.event.pull_request.head.sha }}"
        "-${{ github.run_id }}-${{ github.run_attempt }}"
    )


def test_gate_aggregates_before_terminal_upload_and_panel_publication():
    raw, _ = _load_workflow()
    steps = raw["jobs"]["gate"]["steps"]
    names = [step.get("name") for step in steps]
    aggregate_index = names.index("Aggregate required verdict")
    terminal_index = names.index("Upload gate terminal envelope")
    panel_index = names.index("Publish gate status panel")
    assert aggregate_index < terminal_index < panel_index
    aggregate = steps[aggregate_index]
    assert aggregate["id"] == "aggregate-required-verdict"
    assert "|| true" not in aggregate["run"]
    assert "continue-on-error" not in aggregate
    assert aggregate["run"].rstrip().endswith('--arbiter-release-switch "$ARBITER_RELEASE_SWITCH_STATE"')


def test_gate_does_not_publish_retired_silo_inputs():
    raw, _ = _load_workflow()
    retired = {
        "Upload convergence receipt", "Archive convergence receipt permanently",
        "Upload gate status panel delivery diagnostic", "Archive gate status panel delivery diagnostic permanently",
        "Upload v2 review ledger inputs", "Retry upload v2 review ledger inputs",
    }
    names = {step.get("name") for job in raw["jobs"].values() for step in job.get("steps", ())}
    assert retired.isdisjoint(names)


# ── gate aggregator job: required-check identity + always() ─────────────────


def _evaluate_ledger_if(expression: str, outcomes: dict[str, str], *, job_success: bool) -> bool:
    expression = re.sub(
        r"steps\.([a-z0-9-]+)\.outcome",
        lambda match: repr(outcomes[match.group(1)]),
        expression,
    )
    expression = re.sub(r"\bsuccess\(\)", str(job_success), expression)
    expression = expression.replace("&&", " and ").replace("||", " or ")
    tree = ast.parse(expression, mode="eval")

    def evaluate(node):
        if isinstance(node, ast.Expression):
            return evaluate(node.body)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.BoolOp):
            values = [evaluate(value) for value in node.values]
            if isinstance(node.op, ast.And):
                return all(values)
            if isinstance(node.op, ast.Or):
                return any(values)
        if isinstance(node, ast.Compare) and len(node.ops) == len(node.comparators) == 1:
            left, right = evaluate(node.left), evaluate(node.comparators[0])
            if isinstance(node.ops[0], ast.Eq):
                return left == right
        raise AssertionError(f"unsupported ledger if expression node: {ast.dump(node)}")

    return bool(evaluate(tree))


def _assert_ledger_scheduling_contract(workflow: dict) -> None:
    ledger = workflow["jobs"]["ledger"]
    assert ledger["timeout-minutes"] == 10
    assert "concurrency" not in ledger


def _run_ledger_resolver(tmp_path, *, current, review_expected="false", extra_env=None):
    raw, _ = _load_workflow()
    step = next(s for s in raw["jobs"]["ledger"]["steps"] if s.get("id") == "resolve-ledger-artifacts")
    output = tmp_path / "github_output"
    env = {
        "PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(output),
        "CURRENT_ATTEMPT": str(current), "REVIEW_EXPECTED": review_expected,
        "QUALITY_RESULT": "success", "QUALITY_LEDGER_INPUT_UPLOAD": "success",
        "INPUT_PREFIX": "review-ledger-input-v2-", "REPO_ID": "1",
        **(extra_env or {}),
    }
    result = subprocess.run(["bash", "-c", step["run"]], capture_output=True, text=True, env=env, timeout=10)
    return result, output.read_text(encoding="utf-8") if output.exists() else ""


# ── gate#105 A (PR #119 r1): short-circuited quality has no input BY DESIGN ──
# With quality needs primary + `if: != 'failure'`, a primary failure skips
# quality, so the review-ledger-input artifact legitimately does not exist and
# needs.quality.outputs.ledger_input_upload is empty. The ledger job (if:
# always()) must still write its row — the resolver makes the input optional
# ONLY for this exact combination; every other missing-input case stays fatal.


# ── primary job: draft/fork/hosted skip + fail-closed upload ─────────────────


# Regression guard for the P1 above: GitHub Actions expressions can never contain
# `+ - * / %` as operators anywhere in this file (not just in the one spot that broke).
# The scan/regex logic itself now lives in _gha_lint.py (2026-07-26, extracted for the D2
# gate-shadow-v2 task so the same guard covers that file too, without a second hand-kept
# copy of this regex) — this test just points the shared helper at THIS workflow file.


def test_no_gha_expression_anywhere_uses_arithmetic_operators():
    offenders = find_arithmetic_gha_expression_offenders(WORKFLOW)
    assert not offenders, f"found arithmetic-looking operator(s) inside GHA expression(s): {offenders!r}"


SHARED_ACTION_MODULES = ("scripts/gate_source.py", "scripts/scrub_outbound.py", "scripts/install_result_telemetry.py")


from _gate_v2_contract_support import _run_quality_result_render

def _quality_result(**overrides):
    result = {
        "schema": "gate-quality-result/v1",
        "mode": "full",
        "stage": "tests",
        "outcome": "failed",
        "failed_nodeids": None,
        "evidence": "junit_missing",
        "flake_signal": "undetermined",
    }
    result.update(overrides)
    return (json.dumps(result, separators=(",", ":")) + "\n").encode()


# ── caller template ──────────────────────────────────────────────────────────


# ── gate#199 根治：quality 自带 caller_checks 证据链 ─────────────────────
#
# 跨发布边界接线（producer → consumer）必须读仓库内真实的 gate-v2.yml 断言，
# 自造 fixture 只做单元测试，不证明接线落地。

# 业务检查相：name → 记录步引用的 id。PR size preflight 单算一相；
# Diff coverage advisory 是 advisory 性质（continue-on-error），不计入。
CALLER_CHECKS_BUSINESS_STEPS = {
    "Detect repository quality entry": "quality-entry",
    "Run scripts/gate-quality": "run-quality",
    "Artifact retention lint": "artifact-retention-lint",
    "Python acyclicity lint": "python-acyclicity-lint",
}
CALLER_CHECKS_PREFLIGHT_STEP = ("PR size preflight", "pr-size-preflight")


def _quality_steps(raw):
    return raw["jobs"]["quality"]["steps"]


LEDGER_INPUT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "quality-ledger-input"


def _quality_job_blob():
    raw, _ = _load_workflow()
    return raw["jobs"]["quality"]


def test_ledger_resolver_binds_quality_input_to_current_attempt(tmp_path):
    result, output = _run_ledger_resolver(tmp_path, current=2, extra_env={
        "TERMINAL_RESOLVE": "invalid stale terminal listing", "INPUT_RESOLVE": "review-ledger-input-v2-oldhead",
    })
    assert result.returncode == 0, result.stderr + result.stdout
    assert "review-ledger-input-v2-oldhead" not in output
    assert "input_artifact_id=d1/1/review-ledger-input-v2-2\n" in output
    assert "input_source_attempt=2\n" in output

    missing = _run_ledger_resolver(
        tmp_path, current=1,
        extra_env={"INPUT_PREFIX": "", "REPO_ID": "1"},
    )[0]
    assert missing.returncode != 0
    assert "INPUT_PREFIX and REPO_ID are required to bind ledger input identity" in missing.stderr + missing.stdout


def test_preflight_shallow_checkout_and_merge_base_wiring():
    workflow = yaml.safe_load(WORKFLOW.read_text())
    steps = workflow["jobs"]["preflight"]["steps"]
    assert [s.get("id") for s in steps if s.get("id")] == [
        "defaults", "pr-size-preflight", "file-size-advisory", "python-acyclicity-lint", "secret-scan", "security-contract", "result",
    ]
    checkout = next(s for s in steps if s.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"]["fetch-depth"] == 1
    size = next(i for i, s in enumerate(steps) if s.get("id") == "pr-size-preflight")
    scan = next(i for i, s in enumerate(steps) if s.get("id") == "secret-scan")
    assert size < scan
    assert steps[scan]["with"] == {
        "base-sha": "${{ github.event.pull_request.base.sha }}",
        "head-sha": "${{ github.event.pull_request.head.sha }}",
        "merge-base-sha": "${{ steps.pr-size-preflight.outputs.merge-base-sha }}",
    }
    action = yaml.safe_load((WORKFLOW.parents[1] / "actions/pr-size-preflight/action.yml").read_text())
    assert action["outputs"]["merge-base-sha"]["value"] == "${{ steps.measure.outputs.merge-base-sha }}"
