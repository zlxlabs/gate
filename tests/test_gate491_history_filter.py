"""Live gate behavior after retiring workflow-run history reconstruction."""
import json
import os
import subprocess
import sys

import pytest
import yaml

from test_followup_round import WORKFLOW
from test_gate_aggregator import IDENTITY, MODULE_PATH, _cli_args, _valid_scoped_primary_record


def test_gate_job_skip_condition_is_only_converted_to_draft():
    raw = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    gate_if = raw["jobs"]["gate"]["if"]
    assert gate_if == "${{ always() && (github.event_name != 'pull_request' || github.event.action != 'converted_to_draft') }}"
    assert "cancelled()" not in gate_if


@pytest.mark.parametrize("result,quality,exit_code", [("pass", "success", 0), ("fail", "failure", 1)])
def test_real_terminal_verdict_does_not_require_previous_history(tmp_path, result, quality, exit_code):
    audit = _valid_scoped_primary_record()
    audit["finding_relation"] = {
        "schema_version": 1, "counts": {"new": 0, "repeat": 0, "conflict": 0},
        "items": [], "review_terminal": "unchanged", "history_status": "unknown",
        "history_detail": "silo-ledger-latest-absent",
    }
    (tmp_path / "primary-review-audit.json").write_text(json.dumps(audit))
    proc = subprocess.run(
        [sys.executable, str(MODULE_PATH), *_cli_args(
            tmp_path, tmp_path / "summary.md", quality_result=quality,
            caller_checks="failed" if quality == "failure" else "passed",
        )],
        env={**os.environ, "GITHUB_TOKEN": "", "GH_TOKEN": "", "SILO_ENDPOINT": "", "SILO_STORE": ""},
        capture_output=True, text=True, timeout=30,
    )
    assert proc.returncode == exit_code, proc.stdout + proc.stderr
    terminal = json.loads((tmp_path / "gate-terminal.json").read_bytes())
    assert (terminal["kind"], terminal["run_id"], terminal["head_sha"], terminal["gate_result"]) == (
        "gate_terminal", IDENTITY.run_id, IDENTITY.head_sha, result,
    )
    assert terminal["primary_verdict"] == "pass"
    assert terminal["finding_relation"]["history_status"] == "unknown"
    assert "convergence_shadow" not in terminal
