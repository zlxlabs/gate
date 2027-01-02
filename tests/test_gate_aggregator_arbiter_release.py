"""Consumer-side arbiter release (#2649 card D2).

The release is applied after ``record_dispositions``. Receipt rows stay the
receipt rows; only ``remaining_p1_ids`` shrinks, and the terminal envelope
gains ``arbiter_release`` only when at least one overturn is consumed.
"""
from __future__ import annotations

import base64
import copy
from dataclasses import replace
import gzip
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from test_gate_aggregator import (
    AGG,
    IDENTITY,
    _DIGEST_A,
    _base_kwargs,
    _cli_args,
    _scope_for,
    _valid_scoped_primary_record,
)
from test_gate_aggregator_caller_checks import (
    _evaluate_failing_primary,
    _false_positive_receipt,
    _terminal_for,
)

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = (
    ROOT / "tests" / "fixtures" / "reply_arbiter_enforce" / "terminal-switch-off-golden.json"
)
CLI_AUDIT = ROOT / "tests" / "fixtures" / "reply_arbiter_enforce" / "arbiter-audit-cli.json"
REPO = "zlxlabs/gate"


def _finding(finding_id, *, gate_action="must_respond", **changes):
    finding = {
        "id": finding_id, "severity": "major", "trigger_kind": "inferred",
        "file": "src/lock.py", "line": 12, "category": "correctness",
        "gate_action": gate_action,
    }
    finding.update(changes)
    return finding


def _audit(*findings, verdict="fail"):
    return _valid_scoped_primary_record(
        verdict=verdict,
        blocking_matrix={"version": 1, "tier": "personal"},
        result={"findings": list(findings) or [_finding("p1")]},
    )


def _arbiter(audit_bytes, *decisions, premise_checks=None, unavailable=None, **changes):
    """Shape transcribed from gate-hub review-arbiter's real CLI output
    (tests/fixtures/reply_arbiter_enforce/arbiter-audit-cli.json)."""
    record = {
        "schema": "arbiter-audit/v1",
        "repository": REPO,
        "pr": IDENTITY.pr,
        "head_sha": IDENTITY.head_sha,
        "prior_rounds": 0,
        "primary_audit_digest": hashlib.sha256(audit_bytes).hexdigest(),
        "primary_reviewer": "primary-leg",
        "primary_family": "openai",
        "arbiter_reviewer": "arbiter-leg",
        "arbiter_family": "deepseek",
        "unavailable_reason": unavailable,
        "decisions": list(decisions),
        "premise_checks": [] if premise_checks is None else premise_checks,
        "arbiter_audit_digest": "b" * 64,
    }
    record.update(changes)
    return record


def _overturn(finding_id="p1", **changes):
    decision = {
        "finding_id": finding_id,
        "finding_key": finding_id,
        "severity": "major",
        "redline": "none",
        "decision": "overturn",
        "reason": "核查输出证明引用代码与 finding 描述不符",
        "evidence_check_ids": [f"{finding_id}:1"],
        "producer_family": "openai",
        "arbiter_family": "deepseek",
    }
    decision.update(changes)
    return decision


def _premise(finding_id="p1", *, status="ok", output_bytes=72, check_id=None):
    return {
        "id": finding_id,
        "severity": "major",
        "file": "src/lock.py",
        "line": 12,
        "checks": [{
            "id": check_id or f"{finding_id}:1",
            "kind": "read_range",
            "params": {"file": "src/lock.py", "start_line": 1, "end_line": 5},
            "status": status,
            "output_bytes": output_bytes,
        }],
    }


def _b64(record) -> str:
    raw = json.dumps(record, ensure_ascii=False).encode("utf-8")
    return base64.b64encode(gzip.compress(raw)).decode("ascii")


def _release(audit, record, *, switch="1", attempt="1", tier=None, release_mode="independent_verify"):
    audit_bytes = json.dumps(audit, ensure_ascii=False).encode("utf-8")
    return AGG._RELEASE.consume_arbiter_release(
        payload_b64=_b64(record),
        release_mode=release_mode,
        switch_state=switch,
        audit=audit,
        audit_bytes=audit_bytes,
        identity=IDENTITY,
        repository=REPO,
        audit_source_attempt=int(attempt) if attempt.isdigit() else 1,
        tier=tier,
    )


def _bound_record(audit, *decisions, **changes):
    audit_bytes = json.dumps(audit, ensure_ascii=False).encode("utf-8")
    premises = changes.pop("premise_checks", None)
    if premises is None:
        premises = [_premise(decision["finding_id"]) for decision in decisions]
    return _arbiter(audit_bytes, *decisions, premise_checks=premises, **changes)


def _evaluate(audit, release):
    return AGG.evaluate(**_base_kwargs(
        primary_result="failure",
        audit=audit,
        scope=_scope_for(audit),
        audit_digest=_DIGEST_A,
        repository=REPO,
        arbiter_release=release,
    ))


def _golden_terminal(audit, consumed):
    """Today's envelope for ``audit``, built the way the golden was captured.

    ``_terminal_for`` uses a different default artifact name, so a byte
    comparison goes through the same builder the golden was captured with.
    """
    outcome = _evaluate(audit, consumed)
    outcome.audit_artifact_name = "audit-artifact"
    terminal = AGG.build_terminal_envelope(
        repository=REPO, identity=IDENTITY, quality_result="success",
        primary_result="failure", review_expected=True, is_draft=False,
        runner="self", outcome=outcome,
    )
    return json.dumps(terminal, ensure_ascii=False, indent=2) + "\n"


@pytest.mark.parametrize("tier", ("personal", "internal", "saas"))
@pytest.mark.parametrize("category,severity", [("correctness", "major"), ("test_integrity", "blocker")])
def test_cli_forwards_tier_and_releases_qualified_block(tier, category, severity, tmp_path, monkeypatch):
    for name in ("GITHUB_TOKEN", "GH_TOKEN", "SILO_ACCESS_KEY", "AWS_ACCESS_KEY_ID"):
        monkeypatch.delenv(name, raising=False)
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    audit_path = audit_dir / "primary-review-audit.json"
    summary_path = tmp_path / "summary"
    terminal_path = tmp_path / "gate-terminal.json"
    audit = _valid_scoped_primary_record(
        verdict="fail", tier=tier,
        blocking_matrix={"version": 1, "tier": tier},
        result={"findings": [_finding("p1", gate_action="block", category=category, severity=severity)]},
    )
    audit_path.write_text(json.dumps(audit, ensure_ascii=False), encoding="utf-8")
    payload = _b64(_bound_record(
        audit, _overturn(severity=severity), premise_checks=[{**_premise(), "severity": severity}],
    ))

    with patch.object(
        AGG._RELEASE, "consume_arbiter_release", wraps=AGG._RELEASE.consume_arbiter_release,
    ) as consume:
        rc = AGG.main(_cli_args(audit_dir, summary_path, primary_result="failure") + [
            "--arbiter-release-b64", payload,
            "--arbiter-release-mode", "independent_verify",
            "--arbiter-release-switch", "1",
        ])
    consume.assert_called_once()
    assert consume.call_args.kwargs["tier"] == tier
    assert consume.call_args.kwargs["payload_b64"] == payload

    terminal = json.loads(terminal_path.read_bytes())
    assert rc == 0
    assert terminal["gate_result"] == "pass"
    assert terminal["reason_code"] == "arbiter_release_resolved"
    release = terminal["arbiter_release"]
    assert release["released_count"] == 1
    assert [item["finding_id"] for item in release["released"]] == ["p1"]
    summary = summary_path.read_text(encoding="utf-8")
    assert "Eligible `block` findings can be released this way." in summary
    assert "This can include eligible `block` findings." in summary
    assert "可包括符合条件的 `block`" in summary
    assert "qualified arbiter releases cleared the remaining blocking findings" in summary


def test_short_circuited_quality_cannot_ride_arbiter_release_to_pass():
    """gate#578: an arbiter-cleared primary must not pass while quality never ran."""
    audit = _audit()
    release = _release(audit, _bound_record(audit, _overturn()))
    outcome = AGG.evaluate(**_base_kwargs(
        quality_result="skipped",
        primary_result="failure",
        audit=audit,
        scope=_scope_for(audit),
        audit_digest=_DIGEST_A,
        repository=REPO,
        arbiter_release=release,
    ))
    assert outcome.ok is False
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == (
        "ci_failure", "quality_skipped", "fail",
    )
    assert any("quality" in problem and "skipped" in problem for problem in outcome.problems)


def test_switch_off_terminal_matches_the_pre_change_golden_byte_for_byte():
    """Item 2: a closed switch (including a present payload) emits today's envelope.

    The golden was captured from the aggregator before this card, with the
    audit-artifact name the workflow publishes.
    """
    audit = _audit()
    for switch, record in (
        ("", None),
        ("0", _bound_record(audit, _overturn())),
        ("true", _bound_record(audit, _overturn())),
    ):
        consumed = _release(audit, record, switch=switch) if record is not None else None
        assert consumed is None
        assert _golden_terminal(audit, consumed) == GOLDEN.read_text(encoding="utf-8")


# Top-level turn_failure of arbiter-audit/v1, transcribed from the real review-arbiter
# write in gate-hub tests/test_review_arbiter_turn_failure.py
# ::test_killed_plan_turn_announces_the_timeout_with_its_exit_code.
TURN_FAILURE = {"stage": "arbiter-plan", "adapter_exit_code": 22, "reason": "评审超时且根因未知"}


def test_top_level_turn_failure_releases_nothing_even_beside_a_qualified_overturn():
    """gate-hub #2985: a failed adapter turn leaves ``turn_failure`` at the top level.

    The producer voids that round, but the consumer must not rely on it. An
    overturn next to a failed turn releases nothing, and the terminal envelope is
    today's, byte for byte.
    """
    audit = _audit()
    record = _bound_record(audit, _overturn(), turn_failure=TURN_FAILURE)
    assert AGG._RELEASE._audit_unavailable(record) == "arbiter_turn_failure"
    consumed = _release(audit, record)
    assert consumed is None
    assert _golden_terminal(audit, consumed) == GOLDEN.read_text(encoding="utf-8")


def test_qualified_overturn_releases_one_must_respond_and_flips_green():
    audit = _audit()
    record = _bound_record(audit, _overturn())
    consumed = _release(audit, record)
    assert consumed is not None and consumed["released_count"] == 1
    # The published bytes round-trip through the same gzip+base64 the job uses.
    again = AGG._RELEASE.consume_arbiter_release(
        payload_b64=_b64(record), release_mode="independent_verify", switch_state="1",
        audit=audit, audit_bytes=json.dumps(audit, ensure_ascii=False).encode(),
        identity=IDENTITY, repository=REPO, audit_source_attempt=1,
    )
    assert again == consumed
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "pass"
    assert outcome.reason_code == "arbiter_release_resolved"
    assert outcome.disposition_audit.remaining_p1_ids == ()
    terminal = _terminal_for(outcome)
    assert terminal["disposition_receipt_consumption"]["remaining_p1_ids"] == []
    assert terminal["arbiter_release"]["released"][0]["finding_id"] == "p1"
    assert terminal["arbiter_release"]["released"][0]["source_attempt"] == 1
    assert "arbiter_release_resolved" in AGG.render_summary(outcome)


def test_one_release_leaves_the_other_finding_in_remaining():
    audit = _audit(_finding("p1"), _finding("p2", line=13))
    consumed = _release(audit, _bound_record(audit, _overturn("p1")))
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "fail"
    assert outcome.reason_code == "primary_findings"
    assert outcome.disposition_audit.remaining_p1_ids == ("p2",)
    assert _terminal_for(outcome)["disposition_receipt_consumption"]["remaining_p1_ids"] == ["p2"]


def test_block_overturn_never_releases_without_a_tier_and_keeps_the_gate_red():
    """Callers that omit ``tier`` keep the strictest policy (must_respond only)."""
    audit = _audit(_finding("p1", gate_action="block"), _finding("p2"))
    record = _bound_record(audit, _overturn("p1"), _overturn("p2"))
    consumed = _release(audit, record)
    assert [item["finding_id"] for item in consumed["released"]] == ["p2"]
    assert consumed["rejected"] == [{"finding_id": "p1", "reason": "not_must_respond"}]
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "fail"
    assert "p1" in outcome.disposition_audit.remaining_p1_ids


@pytest.mark.parametrize("tier", ["personal", "internal", "saas"])
def test_all_block_release_tiers_release_a_fully_evidenced_block(tier):
    """gate-hub#3057 + #3110 (2026-12-14 user ruling): saas also releases a block on replayable evidence."""
    audit = _audit(_finding("p1", gate_action="block"))
    record = _bound_record(audit, _overturn("p1"))
    consumed = _release(audit, record, tier=tier)
    assert [item["finding_id"] for item in consumed["released"]] == ["p1"]
    assert consumed["rejected"] == []
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "pass"
    assert outcome.reason_code == "arbiter_release_resolved"


@pytest.mark.parametrize("tier", [None, "unknown"])
def test_unset_or_unknown_tier_still_refuses_a_block(tier):
    audit = _audit(_finding("p1", gate_action="block"))
    consumed = _release(audit, _bound_record(audit, _overturn("p1")), tier=tier)
    assert consumed is None


@pytest.mark.parametrize("tier", [None, "unknown", "personal", "internal", "saas"])
@pytest.mark.parametrize("severity", ["major", "blocker"])
@pytest.mark.parametrize("gate_action", ["block", "must_respond"])
def test_inferred_test_integrity_releases_with_evidence_when_tier_allows(tier, severity, gate_action):
    audit = _audit(_finding("p1", gate_action=gate_action, category="test_integrity", severity=severity))
    record = _bound_record(audit, _overturn(severity=severity))
    consumed = _release(audit, record, tier=tier)
    outcome = _evaluate(audit, consumed)
    if gate_action == "block" and tier in (None, "unknown"):
        assert consumed is None
        assert outcome.gate_result == "fail"
        assert outcome.disposition_audit.remaining_p1_ids == ("p1",)
        return
    assert consumed["released_count"] == 1
    assert consumed["rejected"] == []
    item, = consumed["released"]
    assert item["finding_id"] == "p1"
    assert item["evidence_check_ids"] == ["p1:1"]
    assert "author_reply_digest" not in item
    assert outcome.gate_result == "pass"
    assert outcome.reason_code == "arbiter_release_resolved"
    assert outcome.disposition_audit.remaining_p1_ids == ()


@pytest.mark.parametrize("tier", [None, "unknown", "personal", "internal", "saas"])
@pytest.mark.parametrize("severity", ["blocker", "major", "minor", "nit"])
@pytest.mark.parametrize("gate_action", ["block", "must_respond"])
@pytest.mark.parametrize("status", ["ok", "fail"])
def test_security_never_releases_on_any_tier(tier, severity, gate_action, status):
    audit = _audit(_finding("p1", gate_action=gate_action, category="security", severity=severity), _finding("p2"))
    record = _bound_record(
        audit, _overturn("p1", severity=severity), _overturn("p2"),
        premise_checks=[_premise("p1", status=status), _premise("p2")],
    )
    consumed = _release(audit, record, tier=tier)
    assert [item["finding_id"] for item in consumed["released"]] == ["p2"]
    assert consumed["rejected"] == [{"finding_id": "p1", "reason": "owner_protected_category"}]
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "fail"
    assert "p1" in outcome.disposition_audit.remaining_p1_ids


@pytest.mark.parametrize("severity", ["major", "blocker"])
@pytest.mark.parametrize("cited,status,output_bytes", [
    pytest.param(None, "ok", 72, id="missing-ids"),
    pytest.param([], "ok", 72, id="empty-ids"),
    pytest.param("p1:1", "ok", 72, id="invalid-ids"),
    pytest.param(["p1:2"], "ok", 72, id="unknown-id"),
    pytest.param(["p2:1"], "ok", 72, id="different-finding"),
    pytest.param(["p1:1"], "fail", 72, id="failed-check"),
    pytest.param(["p1:1"], "ok", 0, id="empty-output"),
    pytest.param(["p1:1"], "ok", True, id="non-integer-output"),
])
def test_test_integrity_needs_its_own_verified_evidence(severity, cited, status, output_bytes):
    audit = _audit(_finding("p1", category="test_integrity", severity=severity), _finding("p2"))
    decision = _overturn("p1", severity=severity)
    if cited is None:
        del decision["evidence_check_ids"]
    else:
        decision["evidence_check_ids"] = cited
    # A valid companion release keeps the first finding's typed rejection visible.
    record = _bound_record(
        audit, decision, _overturn("p2"),
        premise_checks=[_premise("p1", status=status, output_bytes=output_bytes), _premise("p2")],
    )
    consumed = _release(audit, record, tier="personal")
    assert [item["finding_id"] for item in consumed["released"]] == ["p2"]
    assert consumed["rejected"] == [{"finding_id": "p1", "reason": "evidence_gate_failed"}]
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "fail"
    assert outcome.disposition_audit.remaining_p1_ids == ("p1",)


@pytest.mark.parametrize("changes,reason", [
    ({"severity": "blocker"}, "blocker_not_releasable"),
    ({"trigger_kind": "measured"}, "measured_not_releasable"),
    ({"category": "test_integrity", "trigger_kind": "measured"}, "measured_not_releasable"),
    ({"category": "test_integrity", "trigger_kind": "measured", "severity": "blocker"}, "measured_not_releasable"),
])
@pytest.mark.parametrize("companion", [False, True])
def test_hard_locked_finding_rejects_evidenced_overturn(changes, reason, companion):
    findings = [_finding("p1", **changes)]
    decisions = [_overturn("p1", reason="[downgrade_to_p2:已核查]")]
    if companion:
        findings.append(_finding("p2"))
        decisions.append(_overturn("p2", reason="[downgrade_to_p2:已核查]"))
    audit = _audit(*findings)
    consumed = _release(audit, _bound_record(audit, *decisions), tier="personal")
    assert [item["finding_id"] for item in consumed["released"]] == (["p2"] if companion else [])
    assert consumed["rejected"] == [{"finding_id": "p1", "reason": reason}]
    assert _evaluate(audit, consumed).gate_result == "fail"


@pytest.mark.parametrize("category", [None, ["security"], " \t", " security"])
def test_invalid_category_rejects_instead_of_crashing(category):
    finding = _finding("p1", gate_action="block", category=category)
    if category is None:
        del finding["category"]
    audit = _audit(finding, _finding("p2"))
    consumed = _release(audit, _bound_record(audit, _overturn("p1"), _overturn("p2")), tier="saas")
    assert [item["finding_id"] for item in consumed["released"]] == ["p2"]
    assert consumed["rejected"] == [{"finding_id": "p1", "reason": "owner_protected_category"}]


@pytest.mark.parametrize("category,severity", [("correctness", "major"), ("test_integrity", "blocker")])
def test_block_release_still_demands_the_full_evidence_gate(category, severity):
    """Widening eligibility must not loosen any other binding check."""
    audit = _audit(_finding("p1", gate_action="block", category=category, severity=severity))
    record = _bound_record(audit, _overturn("p1", author_reply_digest="c" * 64))
    consumed = _release(audit, record, tier="internal")
    assert consumed is not None and consumed["released_count"] == 0
    assert consumed["rejected"] == [{"finding_id": "p1", "reason": "release_mode_mismatch"}]
    record = _bound_record(audit, _overturn("p1"))
    record["decisions"][0].update(producer_family="")
    assert _release(audit, record, tier="internal") is None
    record = _bound_record(audit, _overturn("p1"))
    record["premise_checks"][0]["checks"][0].update(status="fail")
    assert _release(audit, record, tier="personal") is None


def test_independent_mode_overturn_without_author_reply_digest_releases():
    audit = _audit()
    record = _bound_record(audit, _overturn())
    assert "author_reply_digest" not in record["decisions"][0]
    consumed = _release(audit, record, release_mode="independent_verify")
    assert consumed is not None and consumed["released_count"] == 1
    # Independent-verify items carry no digest key at all (ledger: missing = None).
    assert "author_reply_digest" not in consumed["released"][0]
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "pass"
    assert outcome.reason_code == "arbiter_release_resolved"


@pytest.mark.parametrize("decision", ["uphold", "undetermined"])
def test_independent_mode_non_overturn_decisions_do_not_release(decision):
    audit = _audit()
    record = _bound_record(audit, _overturn(decision=decision))
    assert _release(audit, record, release_mode="independent_verify") is None
    outcome = _evaluate(audit, _release(audit, record, release_mode="independent_verify"))
    assert outcome.gate_result == "fail" and outcome.reason_code == "primary_findings"


def test_independent_mode_still_demands_the_evidence_gate_and_block_policy():
    """Absent digest releases nothing on its own: invariant 5 and the block
    tier policy are unchanged for independent-mode overturns."""
    audit = _audit()
    record = _bound_record(audit, _overturn())
    record["premise_checks"][0]["checks"][0].update(status="fail")
    assert _release(audit, record, release_mode="independent_verify") is None
    record = _bound_record(audit, _overturn())
    record["premise_checks"][0]["checks"][0].update(output_bytes=0)
    assert _release(audit, record, release_mode="independent_verify") is None
    block_audit = _audit(_finding("p1", gate_action="block"))
    block_record = _bound_record(block_audit, _overturn("p1"))
    # No tier (strictest) still refuses a block, digest or not; saas releases
    # it like personal/internal (gate-hub#3110).
    assert _release(block_audit, block_record, release_mode="independent_verify") is None
    saas_consumed = _release(block_audit, block_record, tier="saas", release_mode="independent_verify")
    assert [item["finding_id"] for item in saas_consumed["released"]] == ["p1"]


@pytest.mark.parametrize("digest", [None, "", "not-a-sha256", "c" * 64])
@pytest.mark.parametrize("category,severity", [("correctness", "major"), ("test_integrity", "blocker")])
def test_retired_agent_comment_mode_releases_nothing_whatever_the_digest(digest, category, severity):
    audit = _audit(_finding("p1", category=category, severity=severity))
    changes = {} if digest is None else {"author_reply_digest": digest}
    record = _bound_record(audit, _overturn(**changes))
    consumed = _release(audit, record, release_mode="agent_comment")
    assert consumed is not None and consumed["released_count"] == 0
    assert consumed["rejected"] == [{"finding_id": "p1", "reason": "release_mode_unknown"}]
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "fail" and outcome.reason_code == "primary_findings"
    assert "arbiter_release" not in _terminal_for(outcome)


@pytest.mark.parametrize("digest", [None, "c" * 64])
def test_independent_verify_mode_rejects_any_digest_bearing_decision(digest):
    """Any decision with a digest poisons the whole payload in independent
    mode, even a non-overturn decision beside a clean overturn."""
    audit = _audit(_finding("p1"), _finding("p2", line=13))
    clean = _overturn("p1")
    dirty_uphold = _overturn("p2", decision="uphold", author_reply_digest=digest)
    record = _bound_record(audit, clean, dirty_uphold)
    consumed = _release(audit, record, release_mode="independent_verify")
    assert consumed is not None and consumed["released_count"] == 0
    assert consumed["rejected"] == [{"finding_id": "p2", "reason": "release_mode_mismatch"}]
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "fail" and outcome.reason_code == "primary_findings"


@pytest.mark.parametrize("mode", ["", "bogus", "AGENT_COMMENT", "independent", "fetch_failed"])
@pytest.mark.parametrize("with_digest", [True, False])
def test_unknown_or_empty_release_mode_releases_nothing(mode, with_digest):
    audit = _audit()
    record = _bound_record(audit, _overturn())
    if with_digest:
        record["decisions"][0]["author_reply_digest"] = "c" * 64
    consumed = _release(audit, record, release_mode=mode)
    assert consumed is not None and consumed["released_count"] == 0
    assert consumed["rejected"] == [{"finding_id": "p1", "reason": "release_mode_unknown"}]
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "fail" and outcome.reason_code == "primary_findings"
    assert "arbiter_release" not in _terminal_for(outcome)


def test_omitted_release_mode_rejects_instead_of_raising():
    """Pre-existing callers that pass no release_mode stay fail-closed:
    the default "" is unknown, so the whole payload rejects, no TypeError."""
    audit = _audit()
    record = _bound_record(audit, _overturn())
    consumed = AGG._RELEASE.consume_arbiter_release(
        payload_b64=_b64(record), switch_state="1",
        audit=audit, audit_bytes=json.dumps(audit, ensure_ascii=False).encode(),
        identity=IDENTITY, repository=REPO, audit_source_attempt=1,
    )
    assert consumed is not None and consumed["released_count"] == 0
    assert consumed["rejected"] == [{"finding_id": "p1", "reason": "release_mode_unknown"}]
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "fail" and outcome.reason_code == "primary_findings"


def _ledger_validate():
    import importlib.util
    path = ROOT / ".github" / "actions" / "review-ledger" / "arbiter_release_ledger.py"
    spec = importlib.util.spec_from_file_location("gate_arbiter_release_ledger", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    spec.loader.exec_module(module)
    return module.validate_arbiter_release


def test_independent_consumer_output_ledgers_end_to_end():
    """Cross-module (gate-hub#3110): the consumer's real independent-verify
    output (no author_reply_digest key) must pass ledger validation, with
    the projected digest None."""
    validate = _ledger_validate()
    audit = _audit()
    record = _bound_record(audit, _overturn())
    consumed = _release(audit, record, release_mode="independent_verify")
    assert consumed is not None and consumed["released_count"] == 1
    assert "author_reply_digest" not in consumed["released"][0]
    projected = validate(consumed)
    assert projected["released"][0]["author_reply_digest"] is None
    assert projected["released"][0]["finding_id"] == "p1"
    # A present-but-invalid digest key still fails ledger validation.
    bad = copy.deepcopy(consumed)
    bad["released"][0]["author_reply_digest"] = "short"
    with pytest.raises(ValueError, match="arbiter_release"):
        validate(bad)


def test_same_family_overturn_is_released_with_both_families_recorded_as_is():
    """Ruling 2026-12-08: another family is preferred, the same family is allowed.

    No cross-family leg can be available (the model pool then picks a same-family
    arbiter), so an equal-family overturn is released like any other and the
    terminal block carries both families exactly as the producer wrote them.
    """
    audit = _audit()
    consumed = _release(audit, _bound_record(audit, _overturn(arbiter_family="openai")))
    assert consumed is not None and consumed["rejected"] == []
    assert consumed["released"][0]["producer_family"] == "openai"
    assert consumed["released"][0]["arbiter_family"] == "openai"
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "pass" and outcome.reason_code == "arbiter_release_resolved"
    assert _terminal_for(outcome)["arbiter_release"] == consumed


@pytest.mark.parametrize("mutator,label", [
    (lambda record: record.update(schema="arbiter-audit/v0"), "schema"),
    (lambda record: record.update(head_sha="b" * 40), "head"),
    (lambda record: record.update(repository="other/repo"), "repository"),
    (lambda record: record.update(pr=IDENTITY.pr + 1), "pr"),
    (lambda record: record.update(primary_audit_digest="d" * 64), "digest"),
    (lambda record: record.update(unavailable_reason="arbiter_plan_turn_failed"), "unavailable"),
    (lambda record: record["decisions"][0].update(reason="arbiter_decide_turn_failed"), "turn_failure"),
    (lambda record: record["decisions"][0].update(producer_family=""), "producer_family_missing"),
    (lambda record: record["decisions"][0].update(arbiter_family=""), "arbiter_family_missing"),
    (lambda record: record["decisions"][0].update(author_reply_digest=""), "digest_empty"),
    (lambda record: record["decisions"][0].update(author_reply_digest="not-a-sha256"), "digest_malformed"),
    (lambda record: record["decisions"][0].update(decision="undetermined"), "undetermined"),
    (lambda record: record["premise_checks"][0]["checks"][0].update(status="fail"), "evidence_status"),
    (lambda record: record["premise_checks"][0]["checks"][0].update(output_bytes=0), "evidence_empty"),
    (lambda record: record["decisions"][0].update(evidence_check_ids=[]), "evidence_absent"),
])
def test_audit_level_or_item_failure_releases_nothing(mutator, label):
    audit = _audit()
    record = _bound_record(audit, _overturn())
    mutator(record)
    attempt = "1"
    consumed = _release(audit, record, attempt=attempt)
    # Mode rejects return a zero-release record carrying the reason; every
    # other failure still returns None. Either way nothing is released.
    assert consumed is None or consumed["released_count"] == 0, label
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "fail" and outcome.reason_code == "primary_findings"
    assert "arbiter_release" not in _terminal_for(outcome)


def test_single_job_rerun_consumes_primary_attempt_one():
    audit = _audit()
    record = _bound_record(audit, _overturn())
    consumed = AGG._RELEASE.consume_arbiter_release(
        payload_b64=_b64(record), release_mode="independent_verify", switch_state="1",
        audit=audit, audit_bytes=json.dumps(audit, ensure_ascii=False).encode(),
        identity=replace(IDENTITY, run_attempt=2), repository=REPO, audit_source_attempt=1,
    )
    assert consumed["released_count"] == 1
    assert consumed["released"][0]["source_attempt"] == 1


def test_primary_rerun_rejects_old_release_digest():
    audit = _audit()
    record = _bound_record(audit, _overturn())
    audit["run_attempt"] = 2
    audit["job_id"] = "new-primary-job"
    consumed = AGG._RELEASE.consume_arbiter_release(
        payload_b64=_b64(record), release_mode="independent_verify", switch_state="1",
        audit=audit, audit_bytes=json.dumps(audit, ensure_ascii=False).encode(),
        identity=replace(IDENTITY, run_attempt=2), repository=REPO, audit_source_attempt=2,
    )
    assert consumed is None


def test_unreadable_payload_and_duplicate_or_unknown_ids_do_not_release():
    audit = _audit()
    assert AGG._RELEASE.consume_arbiter_release(
        payload_b64="not-base64", release_mode="independent_verify", switch_state="1",
        audit=audit, audit_bytes=b"{}", identity=IDENTITY, repository=REPO,
        audit_source_attempt=1,
    ) is None
    unknown = _bound_record(audit, _overturn("missing"))
    assert _release(audit, unknown) is None
    duplicate = _bound_record(audit, _overturn(), _overturn())
    consumed = _release(audit, duplicate)
    assert consumed["released_count"] == 1
    assert consumed["rejected"] == [{"finding_id": "p1", "reason": "duplicate_finding_id"}]


@pytest.mark.parametrize("label", [
    "corrupt_deflate", "premise_checks_not_a_list", "checks_not_a_list", "deeply_nested_json",
])
def test_malformed_payload_is_a_reject_not_a_crash(label):
    """A payload off the happy path releases nothing and never raises.

    The job-output bytes cross a job boundary. A traceback here would take the
    required gate job down instead of emitting today's verdict (this PR's own
    primary review: reliability.malformed-release-crash).
    """
    audit = _audit()
    record = _bound_record(audit, _overturn())
    if label == "corrupt_deflate":
        # A valid gzip header (FLG=0) over a reserved deflate block: zlib.error,
        # which is neither an OSError nor a ValueError.
        payload = base64.b64encode(
            b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\x03" + b"\xff" * 64
        ).decode("ascii")
    elif label == "premise_checks_not_a_list":
        payload = _b64({**record, "premise_checks": 5})
    elif label == "checks_not_a_list":
        payload = _b64({**record, "premise_checks": [{"id": "p1", "checks": 5}]})
    else:
        payload = base64.b64encode(gzip.compress(b"[" * 200000 + b"]" * 200000)).decode("ascii")
    consumed = AGG._RELEASE.consume_arbiter_release(
        payload_b64=payload, release_mode="independent_verify", switch_state="1",
        audit=audit, audit_bytes=json.dumps(audit, ensure_ascii=False).encode(),
        identity=IDENTITY, repository=REPO, audit_source_attempt=1,
    )
    assert consumed is None
    assert _golden_terminal(audit, consumed) == GOLDEN.read_text(encoding="utf-8")


def test_high_ratio_payload_over_the_cap_is_a_reject_not_a_release():
    """A payload that inflates past the cap releases nothing and never crashes.

    The padded document is valid JSON, so a cap-less consumer inflates the whole
    stream and releases the finding (this PR's primary review:
    reliability.unbounded-release-decompression). The padding is zero bytes, so
    the job-output-sized payload stays a few KB while the inflated text is
    several times the cap.
    """
    audit = _audit()
    record = _bound_record(audit, _overturn())
    record["padding"] = "\u0000" * 1_000_000
    padded = json.dumps(record, ensure_ascii=False).encode("utf-8")
    payload = base64.b64encode(gzip.compress(padded)).decode("ascii")
    assert len(payload) < 64 * 1024
    assert AGG._RELEASE._decode_arbiter_release(payload) == (None, "release_payload_invalid")
    consumed = AGG._RELEASE.consume_arbiter_release(
        payload_b64=payload, release_mode="independent_verify", switch_state="1",
        audit=audit, audit_bytes=json.dumps(audit, ensure_ascii=False).encode(),
        identity=IDENTITY, repository=REPO, audit_source_attempt=1,
    )
    assert consumed is None
    outcome = _evaluate(audit, consumed)
    assert outcome.gate_result == "fail" and outcome.reason_code == "primary_findings"
    assert "arbiter_release" not in _terminal_for(outcome)
    # The inflated text really is over the cap, and the same cap covers a raw
    # zero-byte bomb that is not JSON at all.
    assert len(padded) > AGG._RELEASE._MAX_RELEASE_PAYLOAD_BYTES
    zeros = base64.b64encode(
        gzip.compress(b"\0" * (AGG._RELEASE._MAX_RELEASE_PAYLOAD_BYTES + 1))
    ).decode("ascii")
    assert AGG._RELEASE._decode_arbiter_release(zeros) == (None, "release_payload_invalid")


def test_receipt_rows_stay_byte_identical_when_a_release_is_also_applied():
    """Item 5: recorded/rejected/statuses do not move; a receipt for a released id still counts."""
    audit = _audit()
    scope = _scope_for(audit)
    receipt = _false_positive_receipt(scope, audit_digest=_DIGEST_A)
    without = _evaluate_failing_primary(audit, waiver_receipts=(receipt,))
    release = _release(audit, _bound_record(audit, _overturn()))
    with_release = AGG.evaluate(**_base_kwargs(
        primary_result="failure", audit=audit, scope=scope, audit_digest=_DIGEST_A,
        repository=REPO, waiver_receipts=(receipt,), arbiter_release=release,
    ))
    before = without.disposition_audit
    after = with_release.disposition_audit
    assert after.recorded_receipts == before.recorded_receipts
    assert after.rejected_receipts == before.rejected_receipts
    assert after.statuses == before.statuses
    assert before.remaining_p1_ids == ()
    assert after.remaining_p1_ids == ()
    # The receipt path alone still uses disposition_resolved; a release changes the code.
    assert without.reason_code == "disposition_resolved"
    assert with_release.reason_code == "arbiter_release_resolved"


def test_effective_remaining_is_what_the_gate_adjudicates():
    audit = _audit()
    blocked = _evaluate(audit, None)
    released = _evaluate(audit, _release(audit, _bound_record(audit, _overturn())))
    assert blocked.disposition_audit.remaining_p1_ids == ("p1",)
    assert blocked.gate_result == "fail"
    assert released.disposition_audit.remaining_p1_ids == ()
    assert released.gate_result == "pass"
    two = _audit(_finding("p1"), _finding("p2", line=20))
    partial = _evaluate(two, _release(two, _bound_record(two, _overturn("p1"))))
    assert partial.disposition_audit.remaining_p1_ids == ("p2",)
    assert partial.gate_result == "fail"


def test_release_stays_bound_to_audit_digest():
    """A different audit byte digest (new head's audit) does not consume the old release."""
    from decision import _applied_arbiter_release

    audit = _audit()
    other = copy.deepcopy(audit)
    other["diff_digest"] = "e" * 64
    stale = _bound_record(audit, _overturn())
    assert _release(other, stale) is None
    assert _applied_arbiter_release(None) is None


def test_cli_fixture_from_the_real_producer_decodes_when_bound():
    """The checked-in bytes are a real review-arbiter write, not a hand-built shape."""
    produced = json.loads(CLI_AUDIT.read_bytes())
    assert produced["schema"] == "arbiter-audit/v1"
    assert produced["decisions"][0]["decision"] == "overturn"
    assert produced["premise_checks"][0]["checks"][0]["status"] == "ok"
    assert produced["premise_checks"][0]["checks"][0]["output_bytes"] > 0


def _followup_audit(finding, *, followup_mode="treatment", coverage=None):
    audit = _audit(finding)
    if followup_mode is not None:
        audit["result"]["followup_mode"] = followup_mode
    audit["result"]["coverage"] = coverage
    return audit


def _cli_shaped_release(audit):
    produced = json.loads(CLI_AUDIT.read_bytes())
    produced["decisions"][0].pop("author_reply_digest", None)
    audit_bytes = json.dumps(audit, ensure_ascii=False).encode("utf-8")
    produced.update(
        repository=REPO,
        pr=IDENTITY.pr,
        head_sha=IDENTITY.head_sha,
        primary_audit_digest=hashlib.sha256(audit_bytes).hexdigest(),
    )
    return _release(audit, produced, release_mode="independent_verify")


def test_treatment_carry_unreadable_blocks_disposition_receipt_and_keeps_audit():
    audit = _followup_audit(
        _finding("p1"),
        coverage={"status": "incomplete", "reasons": ["carry_unreadable"]},
    )
    scope = _scope_for(audit)
    receipt = _false_positive_receipt(scope, audit_digest=_DIGEST_A)
    outcome = _evaluate_failing_primary(audit, waiver_receipts=(receipt,))
    assert outcome.ok is False
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == (
        "code_fail", "primary_findings", "fail",
    )
    assert any("carry_unreadable" in problem for problem in outcome.problems)
    terminal = json.loads(json.dumps(_terminal_for(outcome)))
    assert terminal["gate_result"] == "fail"
    assert terminal["reason_code"] == "primary_findings"
    consumption = terminal["disposition_receipt_consumption"]
    assert [row["finding_id"] for row in consumption["recorded"]] == ["p1"]
    assert [row["finding_id"] for row in consumption["resolved"]] == ["p1"]


def test_treatment_carry_unreadable_blocks_cli_shaped_arbiter_release_and_keeps_envelope():
    finding = _finding("correctness.data-loss", file="app.py", line=1)
    audit = _followup_audit(
        finding,
        coverage={"status": "incomplete", "reasons": ["carry_unreadable"]},
    )
    release = _cli_shaped_release(audit)
    assert release is not None and release["released_count"] == 1
    outcome = _evaluate(audit, release)
    assert outcome.ok is False
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == (
        "code_fail", "primary_findings", "fail",
    )
    assert any("carry_unreadable" in problem for problem in outcome.problems)
    terminal = json.loads(json.dumps(_terminal_for(outcome)))
    assert terminal["gate_result"] == "fail"
    assert terminal["reason_code"] == "primary_findings"
    assert terminal["arbiter_release"]["released_count"] == 1
    assert terminal["arbiter_release"]["released"][0]["finding_id"] == "correctness.data-loss"


def test_treatment_carry_unreadable_blocks_combined_receipt_and_arbiter_release():
    audit = _followup_audit(
        _finding("p1"),
        coverage={"status": "incomplete", "reasons": ["carry_unreadable"]},
    )
    scope = _scope_for(audit)
    receipt = _false_positive_receipt(scope, audit_digest=_DIGEST_A)
    release = _release(audit, _bound_record(audit, _overturn("p1")))
    outcome = AGG.evaluate(**_base_kwargs(
        primary_result="failure", audit=audit, scope=scope, audit_digest=_DIGEST_A,
        repository=REPO, waiver_receipts=(receipt,), arbiter_release=release,
    ))
    assert outcome.ok is False
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == (
        "code_fail", "primary_findings", "fail",
    )
    assert any("carry_unreadable" in problem for problem in outcome.problems)
    terminal = json.loads(json.dumps(_terminal_for(outcome)))
    assert terminal["gate_result"] == "fail"
    assert terminal["reason_code"] == "primary_findings"
    assert [row["finding_id"] for row in terminal["disposition_receipt_consumption"]["recorded"]] == ["p1"]
    assert terminal["arbiter_release"]["released_count"] == 1


@pytest.mark.parametrize("followup_mode,coverage", [
    pytest.param("treatment", {"status": "incomplete", "reasons": ["inter_round_diff_unavailable"]}, id="other-reason"),
    pytest.param(None, {"status": "incomplete", "reasons": ["carry_unreadable"]}, id="no-followup-mode"),
    pytest.param("full_diff_fallback", {"status": "incomplete", "reasons": ["carry_unreadable"]}, id="full-diff-fallback"),
    pytest.param("treatment", None, id="coverage-none"),
    pytest.param("treatment", "bad", id="coverage-str"),
    pytest.param("treatment", {"status": "incomplete", "reasons": None}, id="reasons-none"),
    pytest.param("treatment", {"status": "incomplete", "reasons": "carry_unreadable"}, id="reasons-str"),
])
@pytest.mark.parametrize("channel", ["receipt", "arbiter"])
def test_non_carry_unreadable_and_malformed_coverage_still_release(followup_mode, coverage, channel):
    audit = _followup_audit(_finding("p1"), followup_mode=followup_mode, coverage=coverage)
    scope = _scope_for(audit)
    if channel == "receipt":
        receipt = _false_positive_receipt(scope, audit_digest=_DIGEST_A)
        outcome = _evaluate_failing_primary(audit, waiver_receipts=(receipt,))
        expected_reason = "disposition_resolved"
    else:
        release = _release(audit, _bound_record(audit, _overturn("p1")))
        outcome = _evaluate(audit, release)
        expected_reason = "arbiter_release_resolved"
    assert outcome.ok is True
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == (
        "code_pass", expected_reason, "pass",
    )


def test_quality_failure_takes_precedence_over_carry_unreadable():
    audit = _followup_audit(
        _finding("p1"),
        coverage={"status": "incomplete", "reasons": ["carry_unreadable"]},
    )
    release = _release(audit, _bound_record(audit, _overturn("p1")))
    outcome = AGG.evaluate(**_base_kwargs(
        quality_result="failure", caller_checks="failed", primary_result="failure",
        audit=audit, scope=_scope_for(audit), audit_digest=_DIGEST_A,
        repository=REPO, arbiter_release=release,
    ))
    assert outcome.ok is False
    assert (outcome.classification, outcome.reason_code, outcome.gate_result) == (
        "ci_failure", "quality_failure", "fail",
    )
