"""The enforce record reports independent verification provenance only."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reply_arbiter_enforce.py"
HEAD = "c" * 40


def _run_record(tmp_path: Path, extra: list[str]) -> tuple[dict, str]:
    audit = tmp_path / "audit.json"
    audit.write_text(json.dumps({
        "head_sha": HEAD, "base_sha": "b" * 40, "merge_base_sha": "b" * 40,
        "repository": "zlxlabs/gate",
        "result": {"findings": [{"id": "f-1", "gate_action": "must_respond"}]},
    }), encoding="utf-8")
    record_path = tmp_path / "out" / "record.json"
    summary = tmp_path / "summary.md"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "record", "--out", str(record_path),
         "--audit", str(audit), "--audit-attempt", "1", "--head", HEAD,
         "--repository", "zlxlabs/gate", "--pr", "3034", "--run-id", "1",
         "--run-attempt", "1", "--status", "ok", "--summary-path", str(summary), *extra],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(record_path.read_text(encoding="utf-8")), summary.read_text(encoding="utf-8")


def test_record_defaults_the_author_source_to_independent_verify(tmp_path):
    record, summary = _run_record(tmp_path, [])
    assert record["author_source"] == "independent_verify"
    assert "author_source=independent_verify" in summary


def test_record_marks_the_independent_verify_author_source(tmp_path):
    record, summary = _run_record(tmp_path, ["--author-source", "independent_verify"])
    assert record["schema"] == "reply-arbiter-enforce/v1"
    assert record["author_source"] == "independent_verify"
    assert "author_source=independent_verify" in summary
    assert record["entry_failures"] == {}


@pytest.mark.parametrize("source", ["somewhere_else", "agent_comment", "fetch_failed"])
def test_record_refuses_any_other_author_source(tmp_path, source):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "record", "--out", str(tmp_path / "record.json"),
         "--audit", str(tmp_path / "audit.json"), "--head", HEAD,
         "--repository", "zlxlabs/gate", "--pr", "3034", "--run-id", "1",
         "--run-attempt", "1", "--status", "ok", "--author-source", source],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 2
    assert "argument --author-source: invalid choice" in result.stderr
    assert not (tmp_path / "record.json").exists()
