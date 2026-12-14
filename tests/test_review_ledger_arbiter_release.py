"""Ledger projection of the optional arbiter_release block (#2649 card D2)."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / ".github" / "actions" / "review-ledger" / "build_ledger.py"


def _module():
    spec = importlib.util.spec_from_file_location("review_ledger_arbiter_release", MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    return module


def _envelope(**extra):
    envelope = {
        "schema_version": 1,
        "kind": "gate_terminal",
        "repository": "zlxlabs/gate",
        "pr_number": 42,
        "run_id": 999,
        "run_attempt": 1,
        "head_sha": "a" * 40,
        "disposition_receipt_consumption": {
            "recorded": [],
            "resolved": [],
            "consumed_count": 0,
            "rejected_count": 0,
            "rejected_reasons": {},
            "fail_closed": False,
            "remaining_p1_ids": [],
        },
    }
    envelope.update(extra)
    return envelope


def _release_item(**changes):
    item = {
        "finding_id": "p1",
        "producer_family": "openai",
        "arbiter_family": "deepseek",
        "author_reply_digest": "c" * 64,
        "evidence_check_ids": ["p1:1"],
        "audit_sha256": "d" * 64,
        "source_attempt": 1,
    }
    item.update(changes)
    return item


def _block(*items, rejected=None, count=None):
    released = list(items) or [_release_item()]
    return {
        "released": released,
        "released_count": len(released) if count is None else count,
        "rejected": [] if rejected is None else rejected,
    }


def _entry(module, envelope):
    return module.build_entry(
        repository="zlxlabs/gate", pr_number=42, run_id=999, run_attempt=1,
        head_sha="a" * 40, preflight={"base_sha": "b" * 40}, audit=None,
        terminal_envelope=envelope,
    )


def test_old_terminal_without_the_block_still_ledgers():
    module = _module()
    entry = _entry(module, _envelope())
    assert "arbiter_release" not in entry
    assert entry["disposition_receipt_consumption"]["remaining_p1_ids"] == []


def test_valid_block_is_copied_and_remaining_is_the_effective_value():
    module = _module()
    block = _block(rejected=[{"finding_id": "blocked", "reason": "not_must_respond"}])
    envelope = _envelope(
        arbiter_release=block,
        disposition_receipt_consumption={
            **_envelope()["disposition_receipt_consumption"],
            "remaining_p1_ids": ["still-open"],
        },
    )
    entry = _entry(module, envelope)
    assert entry["arbiter_release"] == block
    assert entry["disposition_receipt_consumption"]["remaining_p1_ids"] == ["still-open"]


def test_same_family_release_item_is_ledgered_with_both_families_as_written():
    """Ruling 2026-12-08: the same family is a legitimate arbiter; the ledger copies it."""
    module = _module()
    block = _block(_release_item(arbiter_family="openai"))
    entry = _entry(module, _envelope(arbiter_release=block))
    assert entry["arbiter_release"] == block
    assert entry["arbiter_release"]["released"][0]["producer_family"] == "openai"
    assert entry["arbiter_release"]["released"][0]["arbiter_family"] == "openai"


def test_independent_shape_item_without_digest_key_ledgers_as_none():
    """Independent-verify releases carry no author_reply_digest key; the
    ledger accepts the missing key and projects it as None."""
    module = _module()
    item = _release_item()
    item.pop("author_reply_digest")
    entry = _entry(module, _envelope(arbiter_release=_block(item)))
    assert entry["arbiter_release"]["released"][0]["author_reply_digest"] is None


@pytest.mark.parametrize("bad", [None, "", "short"])
def test_present_but_invalid_digest_key_still_fails_the_ledger_row(bad):
    module = _module()
    with pytest.raises(ValueError, match="arbiter_release"):
        _entry(module, _envelope(arbiter_release=_block(_release_item(author_reply_digest=bad))))


@pytest.mark.parametrize("block", [
    {"released": [], "released_count": 0, "rejected": []},
    {"released": [_release_item()], "released_count": 2, "rejected": []},
    {"released": [_release_item(evidence_check_ids=[])], "released_count": 1, "rejected": []},
    {"released": [_release_item(author_reply_digest="short")], "released_count": 1, "rejected": []},
    {"released": [_release_item()], "released_count": 1, "rejected": [{"finding_id": 1, "reason": "x"}]},
    {"released": [_release_item()], "released_count": 1, "rejected": [], "extra": True},
    {"released": [_release_item(source_attempt=True)], "released_count": 1, "rejected": []},
])
def test_invalid_block_fails_the_ledger_row(block):
    module = _module()
    with pytest.raises(ValueError, match="arbiter_release"):
        _entry(module, _envelope(arbiter_release=block))


def test_unknown_reason_code_degrades_history_instead_of_failing_the_fetch(monkeypatch):
    """Item 9: a reason_code outside the domain is a skipped record, not a raised fetch."""
    spec = importlib.util.spec_from_file_location(
        "gate_aggregate_history_release", ROOT / ".github/actions/gate-aggregator/aggregate.py",
    )
    aggregate = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(aggregate)
    record = {
        "schema_version": 1, "kind": "gate_terminal", "repository": "zlxlabs/gate",
        "repository_id": 123, "pr_number": 42, "run_id": 9, "run_attempt": 1,
        "head_sha": "a" * 40, "gate_result": "pass", "classification": "code_pass",
        "reason_code": "not_a_reason",
    }
    archive = __import__("io").BytesIO()
    with __import__("zipfile").ZipFile(archive, "w") as bundle:
        bundle.writestr("gate-terminal.json", json.dumps(record))
    monkeypatch.setattr(
        aggregate, "_github_json",
        lambda **kwargs: {"artifacts": [{
            "name": "gate-terminal-v1-123-bad", "expired": False,
            "archive_download_url": "bad",
        }]},
    )
    monkeypatch.setattr(aggregate, "_download_terminal_zip", lambda **kwargs: archive.getvalue())
    result = aggregate._fetch_terminal_history(
        token="tok", repository="zlxlabs/gate", repository_id=123, pr_number=42,
    )
    assert result.rows == []
    assert result.skipped_records and result.incomplete_reasons
