"""Regression fixtures and cross-process tests for disposition scan gaps."""
import json
import subprocess
import sys
from urllib.parse import parse_qs, urlsplit

import pytest

from test_gate_aggregator import CONV, MODULE_PATH
from test_gate_aggregator_previous_context import _previous_round_fixture_objects
from test_silo_store import _ACCESS, _SECRET, _run_store, _start_record_server


@pytest.fixture
def scan_s3():
    server = _start_record_server()
    try:
        yield server, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()


def scan_xml(key, *, truncated=False, token_xml=""):
    contents = f"<Contents><Key>{key}</Key></Contents>" if key else ""
    return (f"<ListBucketResult><IsTruncated>{str(truncated).lower()}</IsTruncated>"
            f"{contents}{token_xml}</ListBucketResult>").encode()


def scan_env(endpoint):
    return {"SILO_ENDPOINT": endpoint, "SILO_BUCKET": "ci-artifacts",
            "AWS_ACCESS_KEY_ID": _ACCESS, "AWS_SECRET_ACCESS_KEY": _SECRET}


@pytest.mark.parametrize("token_xml", ["", "<NextContinuationToken/>",
                                       "<NextContinuationToken>  </NextContinuationToken>"])
def test_silo_truncated_cli_publishes_neither_keys_nor_files(tmp_path, scan_s3, token_xml):
    server, endpoint = scan_s3
    key = "d30/123/example/receipt.json"
    server.body = scan_xml(key, truncated=True, token_xml=token_xml)
    server.objects = {f"/ci-artifacts/{key}": b"would have been downloaded"}
    for args in ([], ["--dest", str(tmp_path)]):
        server.received.clear()
        proc = _run_store(["list", "--prefix", "d30/123/", *args], endpoint)
        assert proc.returncode == 1 and proc.stdout == ""
        assert "truncated Silo listing has no continuation token" in proc.stderr
        assert [parse_qs(urlsplit(req["path"]).query) for req in server.received] == [
            {"encoding-type": ["url"], "list-type": ["2"], "prefix": ["d30/123/"]},
        ]
        assert not list(tmp_path.iterdir())


def test_previous_context_retains_blocker_on_truncated_silo_scan(tmp_path, scan_s3):
    server, endpoint = scan_s3
    ledger, receipt, objects = _previous_round_fixture_objects()
    audit = {**ledger["primary_identity"], **ledger["review"]}
    receipt["audit_digest"] = CONV.canonical_audit_digest(audit)
    objects[-1] = (objects[-1][0], json.dumps(receipt).encode())
    server.objects = {f"/ci-artifacts/{key}": value for key, value in objects}
    server.body = scan_xml(objects[-1][0], truncated=True)
    target = tmp_path / "previous.json"
    proc = subprocess.run([
        sys.executable, str(MODULE_PATH), "--render-previous-context",
        "--repository-id", str(ledger["primary_identity"]["repository_id"]),
        "--pr-number", str(ledger["pr_number"]), "--run-id", "35989919390",
        "--run-attempt", "1", "--previous-json", str(target),
    ], env=scan_env(endpoint), capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(target.read_bytes())
    assert payload["available"] and payload["dispositions"] == []
    assert receipt["finding_id"] in {item["id"] for item in payload["open_findings"]}
    assert "GATE-PREVIOUS-DISPOSITIONS-DEGRADED reason=disposition_scan_incomplete issues=silo:list_or_download_failed" in proc.stdout
