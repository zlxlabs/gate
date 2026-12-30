"""The independent arbiter record has a closed provenance vocabulary."""

import json
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reply_arbiter_enforce.py"
HEAD = "c" * 40


def _record_command(tmp_path):
    audit = tmp_path / "audit.json"
    audit.write_text(json.dumps({
        "head_sha": HEAD, "base_sha": "b" * 40, "merge_base_sha": "b" * 40,
        "repository": "zlxlabs/gate",
        "result": {"findings": [{"id": "f-1", "gate_action": "must_respond"}]},
    }), encoding="utf-8")
    return [
        sys.executable, str(SCRIPT), "record", "--out", str(tmp_path / "record.json"),
        "--audit", str(audit), "--audit-attempt", "1", "--head", HEAD,
        "--repository", "zlxlabs/gate", "--pr", "3034", "--run-id", "1",
        "--run-attempt", "1", "--status", "ok", "--summary-path", str(tmp_path / "summary.md"),
    ]


@pytest.mark.parametrize("source", [None, "independent_verify"])
def test_record_uses_independent_verify_author_source(tmp_path, source):
    args = _record_command(tmp_path)
    if source is not None:
        args += ["--author-source", source]
    result = subprocess.run(args, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    record = json.loads((tmp_path / "record.json").read_bytes())
    assert record["schema"] == "reply-arbiter-enforce/v1"
    assert record["author_source"] == "independent_verify"
    assert record["entry_failures"] == {}
    assert "author_source=independent_verify" in (tmp_path / "summary.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("source", ["somewhere_else", "agent_comment", "fetch_failed", "builtin_reply_author"])
def test_record_refuses_any_other_author_source(tmp_path, source):
    result = subprocess.run(
        _record_command(tmp_path) + ["--author-source", source],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 2
    assert "author-source" in result.stderr
    assert not (tmp_path / "record.json").exists()
