"""Contract for the retired gate-shadow-v2 compatibility shell.

Shadow Calibration no longer schedules a runner. These locks keep the
workflow_call input signature, the read-only permissions ceiling, and the
zero-slot job (`github.repository == ''`, never true on a call) so existing fleet callers keep invoking
`.github/workflows/gate-shadow-v2.yml` without a caller PR. Required Gate
coverage stays in test_gate_v2_contract.py / test_gate_v2_primary_contract.py
/ test_classify_step_bound.py / test_gate_checkout_mirror.py / test_gate_source.py;
nothing here asserts against gate-v2.yml internals.
"""
from pathlib import Path

import yaml

from _gha_lint import find_arithmetic_gha_expression_offenders

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-shadow-v2.yml"
CALLER_TEMPLATE = REPO_ROOT / "templates" / "caller-gate-shadow-v2.yml"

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
