"""Contract for the retired gate-shadow-v2 compatibility shell.

Shadow Calibration no longer schedules a runner. These locks keep the
workflow_call input signature, the read-only permissions ceiling, and the
zero-slot job (`github.repository == ''`, never true on a call).

Callers that track the moving tag @v2 become a zero-slot skip only after
v2-tag-sync.yml moves that tag onto a commit that contains this shell.
Callers pinned to an older immutable commit SHA keep running that older
workflow until they follow @v2 or delete gate-shadow.yml.

This file also keeps the Required Gate locks that used to be asserted by
cross-file comparison with the shadow workflow: gate-v2.yml has no
workflow-level concurrency, does not speak the retired resolved-policy
snapshot protocol, its classify_pr_paths job keeps the routing and the six
outputs, and the primary job keeps its needs / if / runs-on. Those facts
also have authoritative locks in
tests/test_gate_v2_checkout_silo_contract.py,
tests/test_gate_v2_primary_contract.py and
tests/test_gate_v2_extra_runner_label.py, so one shard cannot drop them
unseen.
"""
from pathlib import Path

import yaml

from _gha_lint import find_arithmetic_gha_expression_offenders

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-shadow-v2.yml"
CALLER_TEMPLATE = REPO_ROOT / "templates" / "caller-gate-shadow-v2.yml"
REQUIRED_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"

EXPECTED_INPUTS = {
    "tier": {"type": "string", "default": "personal"},
    "runner": {"type": "string", "default": "self"},
    "design_doc": {"type": "string", "default": ""},
    "max_diff_lines": {"type": "number", "default": 4000},
    "max_review_shards": {"type": "number", "default": 8},
    "shadow_timeout_minutes": {"type": "number", "default": 15},
    "review_exempt_paths": {"type": "string", "default": ""},
}
CONCURRENCY_GROUP = (
    "gate-shadow-v2-${{ github.workflow }}-${{ github.repository_id }}-"
    "${{ github.event.pull_request.number || github.run_id }}"
)


def _load_workflow():
    raw = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    trigger = raw.get("on", raw.get(True))
    return raw, trigger


def _load_caller():
    raw = yaml.safe_load(CALLER_TEMPLATE.read_text(encoding="utf-8"))
    trigger = raw.get("on", raw.get(True))
    return raw, trigger


def test_is_workflow_call_named_gate_shadow():
    raw, trigger = _load_workflow()
    assert "workflow_call" in trigger
    assert raw["name"] == "gate-shadow"


def test_workflow_call_inputs_keep_the_retired_signature():
    _, trigger = _load_workflow()
    inputs = trigger["workflow_call"]["inputs"]
    assert set(inputs) == set(EXPECTED_INPUTS)
    for name, expected in EXPECTED_INPUTS.items():
        assert inputs[name]["type"] == expected["type"], name
        assert inputs[name]["default"] == expected["default"], name
    assert "secrets" not in trigger["workflow_call"]


def test_permissions_stay_read_only():
    raw, _ = _load_workflow()
    assert raw["permissions"] == {"actions": "read", "contents": "read"}
    for value in raw["permissions"].values():
        assert value == "read"
    for job in raw["jobs"].values():
        assert "permissions" not in job


def test_retired_shell_claims_no_runner_slot():
    raw, _ = _load_workflow()
    text = WORKFLOW.read_text(encoding="utf-8")
    assert "self-hosted" not in text
    assert "codex" not in text
    assert set(raw["jobs"]) == {"retired"}
    job = raw["jobs"]["retired"]
    # actionlint rejects a literal `${{ false }}` (if-cond). github.repository
    # is never empty on a workflow_call, so the job is still skipped before a
    # runner is claimed.
    assert job["if"] == "${{ github.repository == '' }}"
    assert job["runs-on"] == "ubuntu-latest"
    assert "self-hosted" not in str(job["runs-on"])
    steps = job["steps"]
    assert len(steps) == 1
    assert steps[0]["run"] == "true"
    assert "uses" not in steps[0]


def test_concurrency_group_stays_defined_once_at_workflow_level():
    raw, _ = _load_workflow()
    concurrency = raw.get("concurrency", {})
    assert concurrency.get("cancel-in-progress") is True
    assert concurrency.get("group") == CONCURRENCY_GROUP
    for job in raw["jobs"].values():
        assert "concurrency" not in job


def test_shadow_workflow_has_no_internal_gate_self_references():
    assert "zlxlabs/gate/" not in WORKFLOW.read_text(encoding="utf-8")


def test_no_gha_expression_anywhere_uses_arithmetic_operators():
    offenders = find_arithmetic_gha_expression_offenders(WORKFLOW)
    assert not offenders, offenders


def test_caller_template_still_calls_the_retired_workflow():
    raw, trigger = _load_caller()
    assert raw["name"] == "gate-shadow"
    assert "gate" not in raw["jobs"]
    types = trigger["pull_request"]["types"]
    assert set(types) == {
        "opened", "synchronize", "reopened", "ready_for_review", "converted_to_draft",
    }
    assert trigger["pull_request"]["paths-ignore"] == ["**.md", "docs/**"]
    job = raw["jobs"]["gate-shadow"]
    assert job["uses"].startswith("zlxlabs/gate/.github/workflows/gate-shadow-v2.yml@")
    assert "__PINNED_GATE_SHA__" in job["uses"]
    assert raw["permissions"] == {"actions": "read", "contents": "read"}
    code = "\n".join(
        line for line in CALLER_TEMPLATE.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    )
    assert "inherit" not in code
    assert "secrets" not in job
    offenders = find_arithmetic_gha_expression_offenders(CALLER_TEMPLATE)
    assert not offenders, offenders
    assert "Retired zero-slot compatibility" in CALLER_TEMPLATE.read_text(encoding="utf-8")


def test_shadow_retirement_preserves_required_gate_classifier_routing_and_outputs():
    """Shard-local copy of the Required Gate locks the retired shadow file used to mirror."""
    from test_gate_v2_contract import assert_workflow_sha_checkout

    required_text = REQUIRED_WORKFLOW.read_text(encoding="utf-8")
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

    # Canonical locks also live in test_gate_v2_primary_contract.py:50 and test_gate_v2_extra_runner_label.py:113.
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

    shell = WORKFLOW.read_text(encoding="utf-8")
    caller = CALLER_TEMPLATE.read_text(encoding="utf-8")
    for text in (shell, caller):
        assert "v2-tag-sync.yml" in text
        assert "immutable commit SHA" in text
