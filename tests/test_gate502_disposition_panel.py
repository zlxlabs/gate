"""Gate #502: authoritative disposition reads and visible rejected findings."""
import json
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

from test_gate498_disposition_scan import scan_env, scan_s3, scan_xml
from test_gate_aggregator import (
    AGG, CONV, IDENTITY, MODULE_PATH, _RUN_URL, _cli_args, _failing_scoped_audit,
    _false_positive_receipt, _scope_for,
)

_FINDING_ROW = "| major | p1 | src/lock.py:12 | Lost write on retry |"


def _run_gate(tmp_path, scan_s3, *, truncated, file_name="src/lock.py"):
    server, endpoint = scan_s3
    server.body = scan_xml("", truncated=truncated)
    audit = _failing_scoped_audit()
    findings = audit["result"]["findings"]
    findings[0].update(file=file_name, title="Lost write on retry")
    audit["finding_relation"] = AGG.build_finding_relation(findings, {"available": False})
    audit["finding_relation"]["carried_findings"] = [
        {"id": "p1", "carried_from_head_sha": "b" * 40, "evidence_reason": "unresolved prior finding"},
    ]
    audit_path = tmp_path / "primary-review-audit.json"
    audit_path.write_text(json.dumps(audit))
    (tmp_path / "sitecustomize.py").write_text('''
import io, json, os, urllib.error, urllib.parse, urllib.request

def urlopen(request, timeout):
    url = urllib.parse.urlsplit(request.full_url)
    if url.path.endswith("/actions/artifacts"):
        print("UNEXPECTED-REPO-ARTIFACT-LIST", flush=True)
        total = int(os.environ["FIXTURE_ARTIFACT_COUNT"])
        return io.BytesIO(json.dumps({"total_count": total, "artifacts": [
            {"name": f"unrelated-{i}"} for i in range(min(total, 100))
        ]}).encode())
    # History targeting is a separate consumer, unavailable in this fixture.
    raise urllib.error.HTTPError(request.full_url, 503, "fixture", None, None)

urllib.request.urlopen = urlopen
''')
    summary = tmp_path / "summary.md"
    proc = subprocess.run(
        [sys.executable, str(MODULE_PATH), *_cli_args(tmp_path, summary, primary_result="failure")],
        env={**scan_env(endpoint), "GITHUB_TOKEN": "fixture", "PYTHONPATH": str(tmp_path),
             "FIXTURE_ARTIFACT_COUNT": "0" if truncated else "501"},
        capture_output=True, text=True, timeout=10,
    )
    assert proc.returncode == 1, proc.stderr
    terminal = json.loads(summary.with_name("gate-terminal.json").read_bytes())
    row = AGG._terminal_row(terminal, repository="zlxlabs/gate", repository_id=IDENTITY.repository_id,
                            pr_number=IDENTITY.pr)
    row["primary_audit"] = json.loads(audit_path.read_bytes())  # Same input as panel publication.
    assert [parse_qs(urlsplit(req["path"]).query)["prefix"] for req in server.received] == [
        [f"d30/{IDENTITY.repository_id}/{AGG.DISPOSITION_ARTIFACT_PREFIX}"],
    ]
    return proc, terminal, AGG.render_status_panel([row]), summary.read_text()


def test_high_volume_repo_uses_only_silo_for_dispositions(tmp_path, scan_s3):
    proc, terminal, panel, summary = _run_gate(tmp_path, scan_s3, truncated=False)
    assert (terminal["gate_result"], terminal["classification"], terminal["reason_code"]) == (
        "fail", "code_fail", "primary_findings",
    )
    assert "UNEXPECTED-REPO-ARTIFACT-LIST" not in proc.stdout
    assert "disposition_scan_incomplete" not in panel + summary
    assert _FINDING_ROW in panel


def test_silo_scan_failure_preserves_primary_findings(tmp_path, scan_s3):
    _, terminal, panel, summary = _run_gate(tmp_path, scan_s3, truncated=True)
    assert (terminal["gate_result"], terminal["classification"], terminal["reason_code"]) == (
        "unavailable", "review_unavailable", "disposition_scan_incomplete",
    )
    consumption = terminal["disposition_receipt_consumption"]
    assert consumption["scan_complete"] is False
    assert consumption["scan_issues"] == ["silo:list_or_download_failed"]
    assert consumption["remaining_p1_ids"] == ["p1"]
    assert _FINDING_ROW in panel and _FINDING_ROW in summary
    for text in (panel, summary):
        assert "#### 上一轮未处置的 sol 问题（已并入本轮主审）" in text
        assert f"`p1` ← `{'b' * 40}`（unresolved prior finding）" in text
        assert "出口：改代码，或对本轮该条签发 rejected。" in text
    assert "主审已判 fail" in panel and "修基础设施" not in panel
    assert "the primary reviewer returned fail with unresolved blocking findings" in summary
    assert "investigate the receipt source" in summary
    assert f"Run: {_RUN_URL}" in summary
    assert "outcome could not be determined" not in summary


def test_silo_scan_failure_writes_terminal_and_summary_with_empty_finding_file(tmp_path, scan_s3):
    # The audit still has line=12, but there is no file to attach it to.
    proc, terminal, panel, summary = _run_gate(tmp_path, scan_s3, truncated=True, file_name="")
    assert "Traceback" not in proc.stderr
    assert (terminal["primary_verdict"], terminal["reason_code"]) == ("fail", "disposition_scan_incomplete")
    assert "reason_code=`disposition_scan_incomplete`" in summary
    finding_row = "| major | p1 |  | Lost write on retry |"
    assert finding_row in panel and finding_row in summary
