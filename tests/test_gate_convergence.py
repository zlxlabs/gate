"""Pure reducer contract tests for canonical clean-streak convergence.

Input credibility matrix (the dispatch report has the full table): state
None/non-state/tampered/legal -> fail-closed/fail-closed/fail-closed/replay;
processing keys with bad shape/old epoch/legal -> fail-closed/fail-closed/
new epoch/legal; audit digests conflicting/new/replayed -> fail-closed/new/
no-op; findings with missing, non-string, unknown, known non-P1, P1 severity
-> fail-closed/fail-closed/fail-closed/ignore/reset.
"""

import hashlib
import importlib.util
import json
import sys
from dataclasses import fields, replace
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / ".github" / "actions" / "gate-aggregator" / "convergence.py"
ARGV_MODULE_PATH = ROOT / ".github" / "actions" / "gate-aggregator" / "counterevidence_argv.py"
ARGV_VECTORS_PATH = ROOT / ".github" / "actions" / "gate-aggregator" / "counterevidence_argv_v1_vectors.json"
# Must match aggregate.py's spec name. neighbor_evidence.py reuses the first
# sys.modules entry whose __file__ is convergence.py so Scope dataclass
# identity matches end to end (gate#297 / gate#321). A second name here
# leaves two copies in one process and breaks that identity assert.
_CONV_MODULE_NAME = "gate_convergence_from_aggregate"


def _module():
    existing = sys.modules.get(_CONV_MODULE_NAME)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(_CONV_MODULE_NAME, MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


CONV = _module()


def _scope(*, tier="personal", **changes):
    values = dict(
        repository_id=123,
        pr_number=42,
        base_sha="b" * 40,
        head_sha="h" * 40,
        diff_digest="d" * 64,
        policy_version="policy-v1",
        policy_digest="p" * 64,
        tier=tier,
        caller_sha="c" * 40,
        reusable_workflow_sha="w" * 40,
    )
    values.update(changes)
    return CONV.Scope(**values)


SCOPE = _scope()


def _primary(scope=SCOPE, *, run_id=1, run_attempt=1, verdict="pass", p1_ids=()):
    return CONV.CanonicalPrimary(
        schema_version=1,
        repository_id=scope.repository_id,
        pr_number=scope.pr_number,
        head_sha=scope.head_sha,
        run_id=run_id,
        run_attempt=run_attempt,
        verdict=verdict,
        p1_ids=tuple(p1_ids),
        p1_findings=tuple(
            (finding_id, "major", "inferred", "src/lock.py", line, "correctness")
            for line, finding_id in enumerate(p1_ids, start=12)
        ),
    )


def _key(scope=SCOPE, *, run_id=1, run_attempt=1):
    return CONV.ProcessingKey(scope.repository_id, scope.pr_number, run_id, run_attempt)


def _round(state, scope=SCOPE, *, run_id=1, run_attempt=1, digest="1", verdict="pass", p1_ids=(), waiver=()):
    return CONV.evaluate_round(
        state=state,
        scope=scope,
        primary=_primary(scope, run_id=run_id, run_attempt=run_attempt, verdict=verdict, p1_ids=p1_ids),
        audit_digest=digest * 64 if len(digest) == 1 else digest,
        waiver_receipts=waiver,
        processing_key=_key(scope, run_id=run_id, run_attempt=run_attempt),
    )


def _receipt(scope=SCOPE, *, run_id=1, run_attempt=1, digest="1", verdict="pass", p1_ids=(), artifact=None, source_attempt=None, reported=None):
    audit_digest = digest * 64 if len(digest) == 1 else digest
    epoch = CONV.derive_epoch(scope)
    processing = _key(scope, run_id=run_id, run_attempt=run_attempt)
    round_key = CONV.RoundKey(epoch, run_id, audit_digest)
    artifact = artifact or f"primary-audit-{run_id}-{run_attempt}"
    receipt = CONV.Receipt(
        schema_version=1,
        scope=scope,
        epoch=epoch,
        processing_key=processing,
        round_key=round_key,
        event_id=CONV._event_id(epoch=epoch, run_id=run_id, run_attempt=run_attempt, audit_digest=audit_digest),
        run_id=run_id,
        run_attempt=run_attempt,
        audit_digest=audit_digest,
        verdict=verdict,
        p1_ids=tuple(p1_ids),
        p1_findings=tuple((finding_id, "major", "inferred") for finding_id in p1_ids),
        source_attempt=run_attempt if source_attempt is None else source_attempt,
        artifact_id=artifact,
        coverage_status="complete",
        reported_decision=reported,
    )
    return receipt


def test_receipt_for_round_copies_decision_identity_and_validates():
    primary = _primary(run_id=11, run_attempt=2, p1_ids=())
    decision = CONV.evaluate_round(
        state=CONV.initial_state(SCOPE),
        scope=SCOPE,
        primary=primary,
        audit_digest="a" * 64,
        waiver_receipts=(),
        processing_key=_key(run_id=11, run_attempt=2),
    )
    receipt = CONV.receipt_for_round(
        scope=SCOPE,
        primary=primary,
        audit_digest="a" * 64,
        decision=decision,
        source_attempt=1,
        artifact_id="artifact-123",
    )

    CONV.validate_receipt(receipt, SCOPE)
    assert receipt.event_id == decision.event_id
    assert receipt.processing_key == decision.processing_key
    assert receipt.round_key == decision.round_key
    assert receipt.schema_version == CONV.RECEIPT_SCHEMA_VERSION
    assert receipt.receipt_kind == CONV.RECEIPT_KIND
    assert receipt.source_attempt == 1
    assert receipt.artifact_id == "artifact-123"


def _allowlisted_counterevidence(head_sha, **changes):
    literal = "locked-behavior"
    pathspec = "src/lock.py"
    argv = ["git", "grep", "-n", "-F", "-e", literal, head_sha, "--", pathspec]
    excerpt = f"{pathspec}:1:{literal}"
    evidence = {
        "command": f"git grep -n -F -e {literal} {head_sha} -- {pathspec}",
        "output": "1 passed",
        "result": "refuted",
        "pointer": "tests/test_example.py::test_regression",
        "gate_rerun": {
            "argv": argv,
            "exit_code": 0,
            "match_count": 1,
            "stdout_sha256": hashlib.sha256(excerpt.encode("utf-8")).hexdigest(),
            "excerpt": excerpt,
        },
    }
    evidence.update(changes)
    return evidence


def _disposition(scope=SCOPE, *, primary=None, audit_digest=None, **changes):
    primary = primary or _primary(scope, run_id=7, run_attempt=2, p1_ids=("p1",))
    audit_digest = audit_digest or "a" * 64
    receipt = CONV.DispositionReceipt(
        schema_version=CONV.DISPOSITION_RECEIPT_SCHEMA_VERSION,
        disposition="false-positive",
        repository_id=str(scope.repository_id),
        pr_number=scope.pr_number,
        epoch=CONV.derive_epoch(scope),
        head_sha=scope.head_sha,
        audit_digest=audit_digest,
        finding_id=primary.p1_ids[0],
        reason="locked upstream behavior",
        counterevidence=_allowlisted_counterevidence(scope.head_sha),
        approver="octocat",
        approver_id=1,
        approved_at="2026-08-30T12:00:00Z",
    )
    return replace(receipt, **changes)


def _stable_primary(scope=SCOPE, *, run_id=7, run_attempt=2, verdict="fail", ids=("p1",), line=12):
    findings = tuple(
        (finding_id, "major", "inferred", "src/lock.py", line, "correctness")
        for finding_id in ids
    )
    return CONV.CanonicalPrimary(
        schema_version=1,
        repository_id=scope.repository_id,
        pr_number=scope.pr_number,
        head_sha=scope.head_sha,
        run_id=run_id,
        run_attempt=run_attempt,
        verdict=verdict,
        p1_ids=tuple(ids),
        p1_findings=findings,
    )


def _stable_disposition(scope=SCOPE, *, primary=None, audit_digest=None, **changes):
    primary = primary or _stable_primary(scope)
    audit_digest = audit_digest or "a" * 64
    finding = primary.p1_findings[0]
    key = CONV.canonical_finding_key(
        {"file": finding[3], "line": finding[4], "category": finding[5], "severity": finding[1]}
    )
    receipt = CONV.DispositionReceipt(
        schema_version=CONV.DISPOSITION_RECEIPT_SCHEMA_VERSION,
        disposition="false-positive",
        repository_id=str(scope.repository_id),
        pr_number=scope.pr_number,
        epoch=CONV.derive_epoch(scope),
        head_sha=scope.head_sha,
        audit_digest=audit_digest,
        finding_id=finding[0],
        finding_key=key,
        reason="locked upstream behavior",
        counterevidence=_allowlisted_counterevidence(scope.head_sha),
        approver="octocat",
        approver_id=1,
        approved_at="2026-08-30T12:00:00Z",
    )
    return replace(receipt, **changes)


def _state_for(name):
    state = CONV.initial_state(SCOPE)
    if name == "C":
        return state
    if name == "U":
        return _round(state, run_id=900, verdict="unavailable", digest="9").state
    if name == "T":
        return _round(state, run_id=900, digest="9").state
    if name == "M":
        for run_id in (900, 901, 902):
            state = _round(state, run_id=run_id, digest=str(run_id % 10), p1_ids=(f"f-{run_id}",)).state
        return state
    if name == "F":
        return _round(state, digest="not-a-digest").state
    raise AssertionError(name)


def test_derive_epoch_is_canonical_and_scope_changes_are_guards():
    assert CONV.derive_epoch(SCOPE) == CONV.derive_epoch(replace(SCOPE))
    assert CONV.derive_epoch(SCOPE) != CONV.derive_epoch(replace(SCOPE, head_sha="x" * 40))


def test_disposition_receipt_is_bound_to_the_current_round():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    receipt = _disposition(primary=primary)
    status = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert (status.valid, status.active, status.reason) == (True, True, "active_false_positive")


@pytest.mark.parametrize(
    ("disposition", "tier", "expected_remaining", "expected_streak", "expected_reason"),
    [
        ("false-positive", "personal", (), 1, "active_false_positive"),
        ("false-positive", "saas", (), 1, "active_false_positive"),
        ("deferred", "personal", ("p1",), 0, "deferred_not_allowed_for_tier"),
        ("deferred", "internal", ("p1",), 0, "deferred_not_allowed_for_tier"),
        ("deferred", "saas", ("p1",), 0, "deferred_not_allowed_for_tier"),
    ],
)
def test_disposition_consumption_changes_only_currently_covered_p1(
    disposition, tier, expected_remaining, expected_streak, expected_reason,
):
    scope = _scope(tier=tier)
    audit_digest = "a" * 64
    primary = _primary(scope, run_id=7, run_attempt=2, verdict="fail", p1_ids=("p1",))
    receipt = _disposition(
        scope, primary=primary, audit_digest=audit_digest,
        disposition=disposition,
        tracking_issue="#12" if disposition == "deferred" else None,
    )

    status = CONV.validate_disposition_receipt(
        receipt, scope=scope, primary=primary, audit_digest=audit_digest,
    )
    decision = CONV.evaluate_round(
        state=CONV.initial_state(scope), scope=scope, primary=primary,
        audit_digest=audit_digest, waiver_receipts=(receipt,),
        processing_key=_key(scope, run_id=7, run_attempt=2),
    )

    assert status.reason_code == expected_reason
    assert decision.remaining_p1_ids == expected_remaining
    assert decision.clean_streak == expected_streak


def test_partial_disposition_keeps_uncovered_primary_p1_blocking():
    scope = _scope()
    audit_digest = "b" * 64
    primary = _primary(scope, run_id=8, run_attempt=1, verdict="fail", p1_ids=("covered", "uncovered"))
    receipt = _disposition(
        scope, primary=primary, audit_digest=audit_digest, finding_id="covered",
    )
    decision = CONV.evaluate_round(
        state=CONV.initial_state(scope), scope=scope, primary=primary,
        audit_digest=audit_digest, waiver_receipts=(receipt,),
        processing_key=_key(scope, run_id=8, run_attempt=1),
    )

    assert decision.remaining_p1_ids == ("uncovered",)
    assert decision.clean_streak == 0


def test_disposition_binding_rejects_head_epoch_digest_and_finding_mismatch():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    receipt = _disposition(primary=primary)
    changed_scope = replace(SCOPE, head_sha="x" * 40)
    stale = CONV.validate_disposition_receipt(
        receipt, scope=changed_scope, primary=replace(primary, head_sha=changed_scope.head_sha),
        audit_digest="a" * 64,
    )
    assert stale.reason_code == "head_sha_mismatch"
    assert receipt.finding_id in stale.reason
    assert changed_scope.head_sha in stale.reason
    stale_epoch = CONV.validate_disposition_receipt(
        replace(receipt, epoch="stale-epoch"), scope=SCOPE, primary=primary,
        audit_digest="a" * 64,
    )
    assert stale_epoch.reason_code == "epoch_mismatch_stale"
    mismatched_digest = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest="b" * 64,
    )
    assert mismatched_digest.reason_code == "audit_digest_mismatch"
    assert receipt.finding_id in mismatched_digest.reason
    assert SCOPE.head_sha in mismatched_digest.reason
    missing = CONV.validate_disposition_receipt(
        replace(receipt, finding_id="other"), scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert missing.reason_code == "finding_not_current_p1"
    assert "other" in missing.reason
    assert SCOPE.head_sha in missing.reason
    assert "p1" in missing.reason


@pytest.mark.parametrize(
    "changes,reason",
    [
        ({"approver": ""}, "malformed_receipt"),
        ({"approver": "   "}, "malformed_receipt"),
        ({"approver_id": 0}, "malformed_receipt"),
        ({"approver_id": -3}, "malformed_receipt"),
        ({"approver_id": True}, "malformed_receipt"),
        ({"approver_id": "1"}, "malformed_receipt"),
        ({"approver_id": 1.0}, "malformed_receipt"),
        ({"approved_at": ""}, "malformed_receipt"),
        ({"approved_at": "2026-08-30"}, "malformed_receipt"),
        ({"approved_at": "2026-08-30Tnot-a-time"}, "malformed_receipt"),
        ({"approver": 12}, "malformed_receipt"),
        ({"schema_version": 2}, "schema_version_mismatch"),
    ],
    ids=[
        "approver-empty",
        "approver-whitespace",
        "approver-id-zero",
        "approver-id-negative",
        "approver-id-bool",
        "approver-id-digit-string",
        "approver-id-float",
        "approved-at-empty",
        "approved-at-bare-date",
        "approved-at-invalid-time",
        "approver-non-string",
        "schema-version-v2",
    ],
)
def test_disposition_v2_auth_fields_are_rejected_as_claims_only(changes, reason):
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    receipt = _disposition(primary=primary, **changes)
    status = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert status.reason == reason
    assert status.active is False
    audit = CONV.record_dispositions(
        primary.p1_ids, (receipt,), scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert audit.primary_p1_ids == primary.p1_ids
    assert audit.recorded_receipts == ()
    assert audit.rejected_receipts == ((receipt, reason),)


def test_old_disposition_schemas_are_rejected_even_with_counterevidence():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    receipt = _disposition(primary=primary)
    v1_kind_payload = {
        "schema_version": 1,
        "disposition": receipt.disposition,
        "repository_id": receipt.repository_id,
        "pr_number": receipt.pr_number,
        "epoch": receipt.epoch,
        "head_sha": receipt.head_sha,
        "audit_digest": receipt.audit_digest,
        "finding_id": receipt.finding_id,
        "reason": receipt.reason,
        "kind": "gate-disposition-receipt-v1",
    }
    with pytest.raises(CONV.ReceiptValidationError, match="unexpected disposition receipt kind"):
        CONV.parse_disposition_receipt(v1_kind_payload)
    old_payload = {**receipt.as_dict(), "kind": CONV.DISPOSITION_RECEIPT_KIND, "schema_version": 2}
    parsed_old = CONV.parse_disposition_receipt(old_payload)
    assert parsed_old.schema_version == 2
    old_status = CONV.validate_disposition_receipt(
        parsed_old, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert old_status.reason_code == "schema_version_mismatch"
    bare = CONV.parse_disposition_receipt({**v1_kind_payload, "kind": CONV.DISPOSITION_RECEIPT_KIND})
    assert bare.schema_version == 1
    assert CONV.validate_disposition_receipt(
        bare, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    ).reason == "schema_version_mismatch"


def test_validate_disposition_receipt_requires_current_schema():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    v2 = _disposition(primary=primary)
    status = CONV.validate_disposition_receipt(
        v2, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert (status.valid, status.active, status.reason) == (True, True, "active_false_positive")
    for old_version in (1, 2, 4):
        rejected = CONV.validate_disposition_receipt(
            replace(v2, schema_version=old_version), scope=SCOPE,
            primary=primary, audit_digest="a" * 64,
        )
        assert rejected.reason == "schema_version_mismatch"
    assert rejected.active is False


def test_parse_disposition_receipt_preserves_triggering_actor_fields():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    receipt = _disposition(primary=primary)
    payload = {
        **receipt.as_dict(),
        "kind": CONV.DISPOSITION_RECEIPT_KIND,
        "triggering_actor": "env-owner",
        "triggering_actor_source": "env",
    }
    parsed = CONV.parse_disposition_receipt(payload)
    assert parsed.triggering_actor == "env-owner"
    assert parsed.triggering_actor_source == "env"
    assert parsed.schema_version == CONV.DISPOSITION_RECEIPT_SCHEMA_VERSION
    old_v2 = receipt.as_dict()
    old_v2.pop("triggering_actor", None)
    old_v2.pop("triggering_actor_source", None)
    parsed_old = CONV.parse_disposition_receipt({**old_v2, "kind": CONV.DISPOSITION_RECEIPT_KIND})
    assert parsed_old.triggering_actor == ""
    assert parsed_old.triggering_actor_source == ""
    old_status = CONV.validate_disposition_receipt(
        parsed_old, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert (old_status.valid, old_status.active, old_status.reason) == (
        True, True, "active_false_positive",
    )


def test_parse_v2_missing_or_empty_auth_fields_are_malformed():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    receipt = _disposition(primary=primary)
    base = {**receipt.as_dict(), "kind": CONV.DISPOSITION_RECEIPT_KIND}
    missing_approver = dict(base)
    del missing_approver["approver"]
    parsed = CONV.parse_disposition_receipt(missing_approver)
    assert parsed.approver == ""
    assert CONV.validate_disposition_receipt(
        parsed, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    ).reason == "malformed_receipt"
    empty_id = dict(base, approver_id=0)
    assert CONV.validate_disposition_receipt(
        CONV.parse_disposition_receipt(empty_id),
        scope=SCOPE, primary=primary, audit_digest="a" * 64,
    ).reason == "malformed_receipt"
    bare = dict(base, approved_at="2026-08-30")
    assert CONV.validate_disposition_receipt(
        CONV.parse_disposition_receipt(bare),
        scope=SCOPE, primary=primary, audit_digest="a" * 64,
    ).reason == "malformed_receipt"
    missing_id = dict(base)
    del missing_id["approver_id"]
    assert CONV.validate_disposition_receipt(
        CONV.parse_disposition_receipt(missing_id),
        scope=SCOPE, primary=primary, audit_digest="a" * 64,
    ).reason == "malformed_receipt"
    missing_at = dict(base)
    del missing_at["approved_at"]
    assert CONV.validate_disposition_receipt(
        CONV.parse_disposition_receipt(missing_at),
        scope=SCOPE, primary=primary, audit_digest="a" * 64,
    ).reason == "malformed_receipt"
    invalid_time = dict(base, approved_at="2026-08-30Tnot-a-time")
    assert CONV.validate_disposition_receipt(
        CONV.parse_disposition_receipt(invalid_time),
        scope=SCOPE, primary=primary, audit_digest="a" * 64,
    ).reason == "malformed_receipt"
    non_string = dict(base, approver=12)
    parsed_non_string = CONV.parse_disposition_receipt(non_string)
    assert parsed_non_string.approver == 12
    assert CONV.validate_disposition_receipt(
        parsed_non_string, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    ).reason == "malformed_receipt"


def test_recorded_disposition_lines_label_claim_and_truncate_reason():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    reason = "locked\n  upstream\tbehavior " + ("x" * 600)
    receipt = _disposition(primary=primary, reason=reason)
    audit = CONV.record_dispositions(
        primary.p1_ids, (receipt,), scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert audit.primary_p1_ids == primary.p1_ids
    assert audit.recorded_receipts == (receipt,)
    name = CONV.disposition_receipt_artifact_name(receipt)
    expected_reason = " ".join(reason.split())[:CONV.DISPOSITION_REASON_DISPLAY_MAX]
    evidence = receipt.counterevidence
    excerpt = evidence["gate_rerun"]["excerpt"]
    assert CONV.recorded_disposition_lines(audit) == (
        f"disposition=false-positive finding=p1 pointer={evidence['pointer']}; "
        f"command={evidence['command']}; output={excerpt} receipt={name} reason={expected_reason}",
    )
    assert "\n" not in CONV.recorded_disposition_lines(audit)[0]
    assert len(expected_reason) == CONV.DISPOSITION_REASON_DISPLAY_MAX


def _runtime_audit(*, verdict="fail", findings=None, **noise):
    findings = findings or [{"id": "p1", "severity": "major", "file": "lock.py", "line": 12}]
    audit = {
        "kind": "primary_review", "schema_version": 1,
        "repository_id": SCOPE.repository_id, "pr": SCOPE.pr_number,
        "head_sha": SCOPE.head_sha, "base_sha": SCOPE.base_sha,
        "diff_digest": SCOPE.diff_digest, "policy_version": SCOPE.policy_version,
        "policy_digest": SCOPE.policy_digest, "tier": SCOPE.tier,
        "caller_sha": SCOPE.caller_sha, "reusable_workflow_sha": SCOPE.reusable_workflow_sha,
        "verdict": verdict, "result": {"findings": findings},
        "run_id": 77, "run_attempt": 2, "reviewer": "codex-sub",
        "duration_ms": 111, "total_tokens": 9, "started_at": "2026-08-27T01:00:00Z",
    }
    audit.update(noise)
    return audit


def test_canonical_audit_digest_ignores_runtime_noise():
    first = _runtime_audit(duration_ms=11, total_tokens=3, started_at="t1", run_attempt=2)
    second = _runtime_audit(duration_ms=9999, total_tokens=88, started_at="t2", run_attempt=4)
    canonical = CONV.canonical_audit_digest(first)
    assert canonical == CONV.canonical_audit_digest(second)
    first_bytes = json.dumps(first, indent=2, sort_keys=True).encode()
    second_bytes = json.dumps(second, indent=2, sort_keys=True).encode()
    # Red-proof: hashing file bytes would diverge; this assert goes red if the
    # implementation silently falls back to sha256(raw audit bytes).
    assert hashlib.sha256(first_bytes).hexdigest() != hashlib.sha256(second_bytes).hexdigest()
    assert canonical != hashlib.sha256(first_bytes).hexdigest()
    payload = CONV.canonical_audit_binding(first)
    assert set(payload) == {"findings", "scope", "verdict"}
    assert tuple(payload["scope"]) == CONV.CANONICAL_AUDIT_DIGEST_SCOPE_FIELDS
    assert tuple(payload["findings"][0]) == CONV.CANONICAL_AUDIT_DIGEST_FINDING_FIELDS


def test_canonical_audit_digest_changes_with_findings_or_verdict():
    base = _runtime_audit()
    moved = _runtime_audit(findings=[{"id": "p1", "severity": "major", "file": "lock.py", "line": 13}])
    other = _runtime_audit(findings=[{"id": "p2", "severity": "major", "file": "other.py", "line": 12}])
    passed = _runtime_audit(verdict="pass")
    digest = CONV.canonical_audit_digest(base)
    assert digest != CONV.canonical_audit_digest(moved)
    assert digest != CONV.canonical_audit_digest(other)
    assert digest != CONV.canonical_audit_digest(passed)


def test_canonical_audit_digest_ignores_finding_id_and_trigger_kind():
    base = _runtime_audit(findings=[{"id": "p1", "severity": "major", "trigger_kind": "inferred"}])
    measured = _runtime_audit(findings=[{"id": "p1", "severity": "major", "trigger_kind": "measured"}])
    renamed = _runtime_audit(findings=[{"id": "renamed", "severity": "major", "trigger_kind": "inferred"}])
    assert CONV.canonical_audit_digest(base) == CONV.canonical_audit_digest(measured)
    assert CONV.canonical_audit_digest(base) == CONV.canonical_audit_digest(renamed)


def test_canonical_finding_key_distinguishes_missing_null_and_empty_values():
    base = {"file": "src/lock.py", "line": 12, "category": "correctness", "severity": "major"}
    assert CONV.canonical_finding_key(base) != CONV.canonical_finding_key({**base, "category": ""})
    assert CONV.canonical_finding_key(base) != CONV.canonical_finding_key({**base, "category": None})
    assert CONV.canonical_finding_key(base) != CONV.canonical_finding_key({key: value for key, value in base.items() if key != "category"})


def test_stable_disposition_survives_finding_id_change_but_not_line_change():
    first = _stable_primary()
    receipt = _stable_disposition(primary=first)
    renamed = _stable_primary(ids=("model-renamed",))
    active = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=renamed, audit_digest="a" * 64,
    )
    assert (active.valid, active.active, active.reason) == (True, True, "active_false_positive")
    recorded = CONV.record_dispositions(
        renamed.p1_ids, (receipt,), scope=SCOPE, primary=renamed, audit_digest="a" * 64,
    )
    assert recorded.primary_p1_ids == renamed.p1_ids
    assert recorded.recorded_finding_ids == ("model-renamed",)
    moved = _stable_primary(ids=("model-renamed",), line=13)
    stale = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=moved, audit_digest="a" * 64,
    )
    assert stale.reason_code == "finding_not_current_p1"
    assert receipt.finding_key in stale.reason


def test_stable_disposition_uses_finding_key_when_human_id_differs():
    primary = _stable_primary(ids=("current-id",))
    receipt = _stable_disposition(primary=primary)
    assert receipt.finding_id == "current-id"
    assert receipt.finding_id != receipt.finding_key
    status = CONV.validate_disposition_receipt(
        replace(receipt, finding_id="display-id"),
        scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert (status.valid, status.active, status.reason) == (True, True, "active_false_positive")


def test_disposition_status_finding_id_is_human_readable_id():
    primary = _stable_primary(ids=("current-id",))
    receipt = _stable_disposition(primary=primary)
    status = CONV.disposition_status(
        receipt, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert status.finding_id == "current-id"
    assert status.finding_id != receipt.finding_key


def test_stable_primary_with_null_line_is_consumable():
    primary = _stable_primary(line=None)
    receipt = _stable_disposition(primary=primary)
    status = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert (status.valid, status.active, status.reason) == (True, True, "active_false_positive")


def test_legacy_id_disposition_remains_usable_with_stable_primary_projection():
    primary = _stable_primary()
    receipt = _disposition(primary=primary)
    status = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert (status.valid, status.active, status.reason) == (True, True, "active_false_positive")


def test_legacy_id_disposition_rejects_ambiguous_stable_primary_and_consumption_fails_closed():
    primary = _stable_primary(ids=("p1", "p2"), line=None)
    receipts = tuple(
        _disposition(primary=primary, finding_id=finding_id)
        for finding_id in primary.p1_ids
    )

    statuses = tuple(
        CONV.validate_disposition_receipt(
            receipt, scope=SCOPE, primary=primary, audit_digest="a" * 64,
        )
        for receipt in receipts
    )
    assert all(
        (status.valid, status.active, status.reason_code)
        == (False, False, "finding_key_ambiguous")
        for status in statuses
    )

    audit = CONV.record_dispositions(
        primary.p1_ids, receipts, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert audit.primary_p1_ids == primary.p1_ids
    assert audit.recorded_receipts == ()
    assert len(audit.rejected_receipts) == len(receipts)


@pytest.mark.parametrize(
    "primary, receipt, with_key_expected, without_key_expected",
    [
        # gate#240: the exact finding_id resolves the collision for the
        # stable-key path; the legacy no-key path keeps failing closed.
        (
            _stable_primary(ids=("p1", "p2"), line=None),
            _stable_disposition(primary=_stable_primary(ids=("p1", "p2"), line=None)),
            (True, True),
            (False, False),
        ),
        (
            _stable_primary(ids=("p1",), line=13),
            _stable_disposition(
                primary=_stable_primary(ids=("p1",), line=12),
                finding_id="missing",
            ),
            (False, False),
            (False, False),
        ),
        (
            _stable_primary(ids=("p1",), line=12),
            _stable_disposition(primary=_stable_primary(ids=("p1",), line=12)),
            (True, True),
            (True, True),
        ),
    ],
)
def test_legacy_path_is_never_more_permissive_than_stable_key_path(
    primary, receipt, with_key_expected, without_key_expected,
):
    with_key = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    without_key = CONV.validate_disposition_receipt(
        replace(receipt, finding_key=""),
        scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )

    assert (with_key.valid, with_key.active) == with_key_expected
    assert (without_key.valid, without_key.active) == without_key_expected
    assert (without_key.valid and without_key.active) <= (with_key.valid and with_key.active)


def test_primary_errors_describe_legacy_and_stable_finding_shapes():
    malformed = replace(
        _stable_primary(),
        p1_findings=(("p1", "major", "inferred", "src/lock.py", "12", "correctness"),),
    )
    errors = CONV._primary_errors(scope=SCOPE, primary=malformed)
    assert (
        "primary p1_findings must contain either legacy v2 "
        "(id, P1 severity, trigger_kind) or stable-key "
        "(id, P1 severity, trigger_kind, file, line, category)"
    ) in errors


def test_stable_disposition_rejects_ambiguous_current_key():
    primary = _stable_primary(ids=("p1", "p2"))
    receipt = _stable_disposition(primary=primary, finding_id="id-outside-collision-set")
    status = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert status.reason_code == "finding_key_ambiguous"
    assert "2" in status.reason
    assert receipt.finding_key in status.reason


def test_same_key_p1s_disambiguate_by_exact_receipt_finding_id():
    primary = _stable_primary(ids=("p1", "p2"), line=None)
    receipt = _stable_disposition(primary=primary)
    status = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert (status.valid, status.active, status.reason_code) == (True, True, "active_false_positive")
    recorded = CONV.record_dispositions(
        primary.p1_ids, (receipt,), scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert recorded.recorded_finding_ids == ("p1",)
    assert recorded.remaining_p1_ids == ("p2",)


@pytest.mark.parametrize("tier", ["personal", "internal", "saas"])
def test_same_key_p1_deferred_receipt_is_rejected_at_every_tier(tier):
    scope = _scope(tier=tier)
    primary = _stable_primary(scope, ids=("p1", "p2"), line=None)
    receipt = _stable_disposition(
        scope, primary=primary, disposition="deferred", counterevidence=None, tracking_issue="#12",
    )
    status = CONV.validate_disposition_receipt(
        receipt, scope=scope, primary=primary, audit_digest="a" * 64,
    )
    assert (status.valid, status.active, status.reason_code) == (
        False, False, "deferred_not_allowed_for_tier",
    )


def test_same_key_p1s_stay_fail_closed_when_receipt_id_hits_none_of_them():
    primary = _stable_primary(ids=("p1", "p2"), line=None)
    receipt = _stable_disposition(primary=primary, finding_id="id-outside-collision-set")
    status = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert (status.valid, status.active, status.reason_code) == (False, False, "finding_key_ambiguous")
    assert "finding_id does not resolve the collision" in status.reason
    audit = CONV.record_dispositions(
        primary.p1_ids, (receipt,), scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert audit.recorded_receipts == ()
    assert [reason for _, reason in audit.rejected_receipts] == ["finding_key_ambiguous"]
    assert audit.remaining_p1_ids == ("p1", "p2")


def test_single_null_line_p1_survives_receipt_id_drift():
    primary = _stable_primary(line=None)
    receipt = _stable_disposition(primary=primary, finding_id="rerun-drifted-id")
    status = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert (status.valid, status.active, status.reason_code) == (True, True, "active_false_positive")


def test_legacy_raw_bytes_digest_still_consumes_current_file():
    audit = _runtime_audit()
    canonical = CONV.canonical_audit_digest(audit)
    legacy = hashlib.sha256(json.dumps(audit, indent=2).encode()).hexdigest()
    assert canonical != legacy
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",), verdict="fail")
    receipt = _disposition(primary=primary, audit_digest=legacy)
    matched = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest=canonical,
        legacy_raw_audit_digest=legacy,
    )
    rejected = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest=canonical,
    )
    assert (matched.active, matched.reason) == (True, "active_false_positive")
    assert rejected.reason_code == "audit_digest_mismatch"
    assert receipt.finding_id in rejected.reason
    assert SCOPE.head_sha in rejected.reason


def test_false_positive_claim_releases_only_its_matching_primary_finding():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("a", "b"))
    receipt = _disposition(primary=primary)
    receipt = replace(receipt, finding_id="b")
    result = CONV.evaluate_round(
        state=CONV.initial_state(SCOPE), scope=SCOPE, primary=primary,
        audit_digest="a" * 64, waiver_receipts=(receipt,),
        processing_key=_key(run_id=7, run_attempt=2),
    )
    assert result.decision == "collecting" and result.clean_streak == 0
    assert result.remaining_p1_ids == ("a",)
    assert result.state.event_records[-1][2][2] == primary.p1_ids
    # A receipt is bound to one audit digest, so a new round needs a new one.
    next_primary = _primary(run_id=8, run_attempt=1, p1_ids=("b",))
    next_receipt = _disposition(primary=next_primary, audit_digest="b" * 64, finding_id="b")
    next_result = CONV.evaluate_round(
        state=result.state, scope=SCOPE, primary=next_primary,
        audit_digest="b" * 64, waiver_receipts=(next_receipt,),
        processing_key=_key(run_id=8),
    )
    assert next_result.clean_streak == 1 and next_result.remaining_p1_ids == ()


def test_rejected_disposition_claim_does_not_change_primary_round():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    for disposition in ("accepted", "wont-fix", "garbage", ""):
        receipt = _disposition(primary=primary, disposition=disposition)
        result = CONV.evaluate_round(
            state=CONV.initial_state(SCOPE), scope=SCOPE, primary=primary,
            audit_digest="a" * 64, waiver_receipts=(receipt,),
            processing_key=_key(run_id=7, run_attempt=2),
        )
        assert (
            result.clean_streak,
            result.eligible_rounds,
            result.decision,
            result.reason,
        ) == (0, 1, "collecting", "eligible round consumed")

    empty_result = _round(
        CONV.initial_state(SCOPE),
        run_id=31,
        digest="3",
        p1_ids=("a",),
        waiver=(CONV.DispositionReceipt(),),
    )
    assert empty_result.clean_streak == 0


def test_duplicate_disposition_is_idempotent():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    receipt = _disposition(primary=primary)
    first = CONV.record_dispositions(
        primary.p1_ids, (receipt,), scope=SCOPE, primary=primary,
        audit_digest="a" * 64,
    )
    replay = CONV.record_dispositions(
        primary.p1_ids, (receipt, receipt), scope=SCOPE, primary=primary,
        audit_digest="a" * 64,
    )
    assert len(first.recorded_receipts) == 1
    assert len(replay.recorded_receipts) == 1
    assert first.primary_p1_ids == replay.primary_p1_ids == primary.p1_ids
    assert [(status.valid, status.active, status.reason_code) for status in replay.statuses] == [
        (True, True, "active_false_positive"),
        (True, True, "duplicate_receipt_noop"),
    ]


def test_duplicate_invalid_disposition_remains_rejected_each_time():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    receipt = _disposition(primary=primary, disposition="accepted")
    audit = CONV.record_dispositions(
        primary.p1_ids, (receipt, receipt), scope=SCOPE, primary=primary,
        audit_digest="a" * 64,
    )

    assert [(status.valid, status.active, status.reason_code) for status in audit.statuses] == [
        (False, False, "unknown_disposition"),
        (False, False, "unknown_disposition"),
    ]
    assert audit.recorded_receipts == ()
    assert audit.recorded_finding_ids == ()
    assert audit.rejected_receipts == (
        (receipt, "unknown_disposition"),
        (receipt, "unknown_disposition"),
    )


def test_invalid_and_valid_same_finding_are_order_independent():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    valid = _disposition(primary=primary)
    invalid = replace(valid, disposition="accepted")

    for receipts in ((invalid, valid), (valid, invalid)):
        audit = CONV.record_dispositions(
            primary.p1_ids, receipts, scope=SCOPE, primary=primary,
            audit_digest="a" * 64,
        )
        assert audit.primary_p1_ids == primary.p1_ids
        assert audit.recorded_receipts == (valid,)
        assert audit.recorded_finding_ids == ("p1",)
        assert audit.rejected_receipts == ((invalid, "unknown_disposition"),)
        assert [(status.valid, status.active, status.reason_code) for status in audit.statuses] == [
            (False, False, "unknown_disposition") if receipts[0] is invalid else (True, True, "active_false_positive"),
            (True, True, "active_false_positive") if receipts[1] is valid else (False, False, "unknown_disposition"),
        ]


@pytest.mark.parametrize("inactive_kind", ["expired", "trigger"], ids=["expired-epoch", "inactive-trigger"])
def test_repeated_non_active_disposition_is_never_activated_by_deduplication(inactive_kind):
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    receipt = _disposition(primary=primary)
    if inactive_kind == "expired":
        receipt = replace(receipt, epoch="expired-epoch")
        expected_reason = "epoch_mismatch_stale"
    else:
        primary = replace(primary, p1_findings=(("p1", "major", "measured", "src/lock.py", 12, "correctness"),))
        receipt = _disposition(primary=primary)
        expected_reason = "finding_trigger_not_inferred"

    audit = CONV.record_dispositions(
        primary.p1_ids, (receipt, receipt), scope=SCOPE, primary=primary,
        audit_digest="a" * 64,
    )

    assert [(status.valid, status.active, status.reason_code) for status in audit.statuses] == [
        (False, False, expected_reason),
        (False, False, expected_reason),
    ]
    assert audit.primary_p1_ids == primary.p1_ids
    assert audit.recorded_receipts == ()
    assert audit.recorded_finding_ids == ()
    assert audit.rejected_receipts == (
        (receipt, expected_reason),
        (receipt, expected_reason),
    )


def test_malformed_disposition_input_preserves_typed_rejection():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    malformed = {"finding_id": "p1"}
    result = CONV.record_dispositions(
        primary.p1_ids, (malformed,), scope=SCOPE, primary=primary,
        audit_digest="a" * 64,
    )
    assert result.primary_p1_ids == primary.p1_ids
    assert result.rejected_receipts == ((CONV.DispositionReceipt(), "malformed_receipt"),)


@pytest.mark.parametrize("p1_ids, verdict", [(('p1',), "fail"), ((), "pass")], ids=["primary-p1", "primary-clean"])
@pytest.mark.parametrize("receipt_state", ["none", "valid", "duplicate", "stale", "invalid"])
def test_disposition_receipt_state_changes_only_covered_current_p1(p1_ids, verdict, receipt_state):
    primary = _primary(run_id=71, run_attempt=1, p1_ids=p1_ids, verdict=verdict)
    receipt_primary = primary if p1_ids else _primary(run_id=71, run_attempt=1, p1_ids=("p1",))
    valid = _disposition(primary=receipt_primary)
    receipts = {
        "none": (),
        "valid": (valid,),
        "duplicate": (valid, valid),
        "stale": (replace(valid, epoch="stale-epoch"),),
        "invalid": (replace(valid, disposition="invalid-claim"),),
    }[receipt_state]

    expected = CONV.evaluate_round(
        state=CONV.initial_state(SCOPE), scope=SCOPE, primary=primary,
        audit_digest="a" * 64, waiver_receipts=(),
        processing_key=_key(run_id=71, run_attempt=1),
    )
    actual = CONV.evaluate_round(
        state=CONV.initial_state(SCOPE), scope=SCOPE, primary=primary,
        audit_digest="a" * 64, waiver_receipts=receipts,
        processing_key=_key(run_id=71, run_attempt=1),
    )

    should_consume = bool(p1_ids) and receipt_state in {"valid", "duplicate"}
    assert actual.remaining_p1_ids == (() if should_consume else p1_ids)
    assert (actual.decision, actual.clean_streak, actual.eligible_rounds) == (
        ("converged", 1, 1) if should_consume
        else (expected.decision, expected.clean_streak, expected.eligible_rounds)
    )
    assert actual.state.event_records[-1][2][2] == p1_ids
    assert (actual.state.as_dict() == expected.state.as_dict()) is not should_consume


def test_comment_alone_cannot_change_required_decision():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    result = CONV.evaluate_round(
        state=CONV.initial_state(SCOPE), scope=SCOPE, primary=primary,
        audit_digest="a" * 64, waiver_receipts=(),
        processing_key=_key(run_id=7, run_attempt=2),
    )
    assert result.decision == "collecting" and result.clean_streak == 0


def test_policy_for_personal_tier():
    policy = CONV.policy_for(_scope(tier="personal"))
    assert (policy.tier, policy.clean_rounds, policy.max_rounds, policy.unavailable_budget) == ("personal", 1, 3, 3)


def test_policy_for_internal_tier():
    policy = CONV.policy_for(_scope(tier="internal"))
    assert (policy.tier, policy.clean_rounds, policy.max_rounds, policy.unavailable_budget) == ("internal", 2, 5, 5)


def test_policy_for_saas_tier():
    policy = CONV.policy_for(_scope(tier="saas"))
    assert (policy.tier, policy.clean_rounds, policy.max_rounds, policy.unavailable_budget) == ("saas", 2, 8, 8)


def test_unknown_tier_fails_closed():
    with pytest.raises(CONV.ScopeValidationError):
        CONV.validate_scope(replace(SCOPE, tier="unknown"))


def test_invalid_policy_cap_fails_closed():
    original = CONV._POLICY_BY_TIER["personal"]
    CONV._POLICY_BY_TIER["personal"] = (0, 0)
    try:
        with pytest.raises(CONV.ConvergenceError):
            CONV.policy_for(SCOPE)
    finally:
        CONV._POLICY_BY_TIER["personal"] = original


def test_nonempty_p1_resets_streak_even_when_finding_ids_repeat():
    scope = _scope(tier="internal")
    state = _round(CONV.initial_state(scope), scope, run_id=1, digest="1").state
    result = _round(state, scope, run_id=2, digest="2", p1_ids=("same-finding",))
    assert (result.clean_streak, result.eligible_rounds, result.decision) == (0, 2, "collecting")


def test_clean_threshold_wins_over_max_rounds_on_same_event():
    scope = _scope(tier="internal")
    state = CONV.initial_state(scope)
    state = _round(state, scope, run_id=1, digest="1", p1_ids=("f",)).state
    state = _round(state, scope, run_id=2, digest="2", p1_ids=("f",)).state
    state = _round(state, scope, run_id=3, digest="3", p1_ids=("f",)).state
    state = _round(state, scope, run_id=4, digest="4").state
    result = _round(state, scope, run_id=5, digest="5")
    assert (result.clean_streak, result.eligible_rounds, result.decision) == (2, 5, "converged")


def test_unavailable_budget_is_independent_and_bounded():
    scope = _scope(tier="personal")
    state = CONV.initial_state(scope)
    state = _round(state, scope, run_id=1, verdict="unavailable", digest="1").state
    state = _round(state, scope, run_id=2, verdict="unavailable", digest="2").state
    assert (state.unavailable_streak, state.eligible_rounds, state.clean_streak, state.decision) == (2, 0, 0, "collecting")
    result = _round(state, scope, run_id=3, verdict="unavailable", digest="3")
    assert (result.unavailable_streak, result.eligible_rounds, result.decision) == (3, 0, "manual_required")


def test_scope_digest_change_starts_zero_generation():
    state = _round(CONV.initial_state(SCOPE), run_id=1, digest="1").state
    changed = replace(SCOPE, diff_digest="e" * 64)
    result = _round(state, changed, run_id=1, run_attempt=1, digest="2")
    assert result.state.epoch == CONV.derive_epoch(changed)
    assert (result.clean_streak, result.eligible_rounds) == (1, 1)


def test_duplicate_round_is_idempotent_and_conflicting_payload_fails_closed():
    state = CONV.initial_state(SCOPE)
    first = _round(state, run_id=10, run_attempt=1, digest="a")
    duplicate = _round(first.state, run_id=10, run_attempt=2, digest="a")
    assert duplicate.no_op and duplicate.state.as_dict() == first.state.as_dict()
    one = _receipt(run_id=11, run_attempt=1, digest="b")
    conflicting = _receipt(run_id=11, run_attempt=1, digest="b", p1_ids=("new",))
    replayed = CONV.replay_receipts(scope=SCOPE, receipts=[one, conflicting])
    assert replayed.decision == "fail_closed"


def test_same_processing_key_with_new_audit_fails_closed_without_counting():
    first = _round(CONV.initial_state(SCOPE), run_id=10, run_attempt=1, digest="a")
    conflict = _round(first.state, run_id=10, run_attempt=1, digest="b")
    assert (conflict.decision, conflict.accepted, conflict.no_op) == ("fail_closed", False, False)
    assert (conflict.state.clean_streak, conflict.state.eligible_rounds, conflict.state.unavailable_streak) == (first.clean_streak, first.eligible_rounds, first.unavailable_streak)


def test_tampered_derived_state_is_fail_closed():
    forged = replace(CONV.initial_state(SCOPE), clean_streak=1)
    result = _round(forged, run_id=11, digest="b")
    assert (result.decision, result.accepted, result.no_op) == ("fail_closed", False, False)
    assert result.state.clean_streak == 1


@pytest.mark.parametrize("bad_p1", [[["nested"]], {"nested": []}, [{"deep": {"value": []}}]])
def test_unhashable_p1_ids_are_controlled_fail_closed(bad_p1):
    state = CONV.initial_state(SCOPE)
    result = CONV.evaluate_round(
        state=state,
        scope=SCOPE,
        primary=_primary(run_id=12, p1_ids=(bad_p1,)),
        audit_digest="c" * 64,
        waiver_receipts=(),
        processing_key=_key(run_id=12),
    )
    assert (result.decision, result.accepted, result.no_op) == ("fail_closed", False, False)
    assert (result.state.clean_streak, result.state.eligible_rounds, result.state.unavailable_streak) == (0, 0, 0)


@pytest.mark.parametrize(
    "field,value",
    [
        ("processing_keys", ((1, 2, 3, 4), ("heterogeneous",))),
        ("round_keys", (("epoch", 1, "a" * 64), (1, "heterogeneous"))),
    ],
)
def test_heterogeneous_state_indexes_are_controlled_fail_closed(field, value):
    state = replace(CONV.initial_state(SCOPE), **{field: value})
    result = _round(state, run_id=13, digest="d")
    assert (result.decision, result.accepted, result.no_op) == ("fail_closed", False, False)
    assert (result.state.clean_streak, result.state.eligible_rounds, result.state.unavailable_streak) == (
        state.clean_streak,
        state.eligible_rounds,
        state.unavailable_streak,
    )


@pytest.mark.parametrize("bad_state,bad_key", [(None, _key()), (object(), _key()), (CONV.initial_state(SCOPE), object())])
def test_untrusted_round_inputs_are_controlled_fail_closed(bad_state, bad_key):
    result = CONV.evaluate_round(state=bad_state, scope=SCOPE, primary=_primary(), audit_digest="c" * 64, waiver_receipts=(), processing_key=bad_key)
    assert result.decision == "fail_closed" and not result.accepted and not result.no_op


def test_duplicate_status_rejects_untrusted_state_and_key_shapes():
    state = replace(CONV.initial_state(SCOPE), event_records=(("broken", "event", "fingerprint"),))
    assert CONV._duplicate_status(state, processing_key=object(), round_key=object(), event_id="", fingerprint="") == (False, True)


def test_manual_reinitialize_is_explicit_and_zero_based():
    manual = _state_for("M")
    changed = replace(SCOPE, head_sha="z" * 40)
    assert _round(manual, changed, run_id=99, digest="9").decision == "fail_closed"
    fresh = CONV.initial_state(changed)
    result = _round(fresh, changed, run_id=99, digest="9")
    assert (result.clean_streak, result.eligible_rounds, result.decision) == (1, 1, "converged")


def test_rerun_same_audit_is_not_a_second_round():
    first = _round(CONV.initial_state(SCOPE), run_id=20, run_attempt=1, digest="c")
    second = _round(first.state, run_id=20, run_attempt=2, digest="c")
    assert second.no_op
    assert second.state.eligible_rounds == first.state.eligible_rounds


def test_eligible_round_resets_unavailable_budget():
    state = _state_for("U")
    result = _round(state, run_id=901, digest="1", p1_ids=("blocked",))
    assert (result.unavailable_streak, result.eligible_rounds, result.clean_streak) == (0, 1, 0)


def test_clean_round_resets_unavailable_budget():
    result = _round(_state_for("U"), run_id=901, digest="1")
    assert (result.unavailable_streak, result.eligible_rounds, result.decision) == (0, 1, "converged")


def test_waiver_and_unavailable_counters_are_independent():
    result = _round(_state_for("U"), run_id=901, digest="1", p1_ids=("blocked",), waiver=(CONV.DispositionReceipt(),))
    assert (result.unavailable_streak, result.clean_streak, result.decision) == (0, 0, "collecting")


def test_partial_disposition_stays_blocked():
    result = _round(CONV.initial_state(SCOPE), run_id=30, digest="3", p1_ids=("a", "b"), waiver=(CONV.DispositionReceipt(),))
    assert (result.clean_streak, result.decision) == (0, "collecting")


def test_duplicate_unavailable_receipt_is_idempotent():
    receipt = _receipt(run_id=32, digest="3", verdict="unavailable")
    state = CONV.replay_receipts(scope=SCOPE, receipts=[receipt, receipt])
    assert (state.unavailable_streak, state.eligible_rounds) == (1, 0)


def test_new_epoch_drops_unavailable_history():
    changed = replace(SCOPE, head_sha="n" * 40)
    result = _round(_state_for("U"), changed, run_id=33, digest="3")
    assert (result.unavailable_streak, result.eligible_rounds, result.clean_streak) == (0, 1, 1)


def test_terminal_replay_with_new_finding_requires_manual():
    result = _round(_state_for("T"), run_id=34, digest="4", p1_ids=("new",))
    assert result.decision == "manual_required"


def test_terminal_replay_does_not_consume_round():
    state = _state_for("T")
    result = _round(state, run_id=900, digest="9")
    assert result.no_op and result.state.as_dict() == state.as_dict()


def test_terminal_replay_records_disposition_without_changing_terminal_state():
    result = _round(_state_for("T"), run_id=35, digest="5", p1_ids=("not-current",), waiver=(CONV.DispositionReceipt(),))
    assert result.decision == "manual_required"


def test_terminal_replay_ignores_invalid_disposition_claim():
    result = _round(_state_for("T"), run_id=36, digest="6", p1_ids=("f",), waiver=(_disposition(primary=_primary(run_id=36, p1_ids=("f",)), disposition="accepted"),))
    assert result.decision == "manual_required"


def test_converged_state_cannot_be_extended_by_rerun():
    state = _state_for("T")
    result = _round(state, run_id=900, run_attempt=2, digest="9")
    assert result.no_op and result.decision == "converged"


def test_converged_state_resets_on_head_change():
    changed = replace(SCOPE, head_sha="q" * 40)
    result = _round(_state_for("T"), changed, run_id=37, digest="7")
    assert result.state.epoch == CONV.derive_epoch(changed)
    assert (result.clean_streak, result.eligible_rounds) == (1, 1)


def test_manual_required_is_terminal_for_epoch():
    result = _round(_state_for("M"), run_id=38, digest="8")
    assert result.no_op and result.decision == "manual_required"


def test_manual_required_rejects_late_clean_round():
    result = _round(_state_for("M"), run_id=39, digest="9")
    assert result.state.clean_streak == _state_for("M").clean_streak


def test_manual_required_rejects_waiver_shortcut():
    result = _round(_state_for("M"), run_id=40, digest="a", waiver=(CONV.DispositionReceipt(),))
    assert result.decision == "manual_required"


def test_manual_required_is_idempotent():
    state = _state_for("M")
    one = _round(state, run_id=41, digest="a")
    two = _round(one.state, run_id=41, run_attempt=2, digest="a")
    assert two.no_op and two.state.as_dict() == one.state.as_dict()


def test_fail_closed_never_consumes_primary():
    state = _state_for("F")
    result = _round(state, run_id=42, digest="a")
    assert result.decision == "fail_closed" and result.state.eligible_rounds == state.eligible_rounds


def test_fail_closed_never_treats_missing_as_clean():
    result = _round(CONV.initial_state(SCOPE), run_id=43, digest="")
    assert result.decision == "fail_closed" and result.state.clean_streak == 0


def test_fail_closed_rejects_waiver():
    result = _round(_state_for("F"), run_id=44, digest="a", waiver=(_disposition(primary=_primary(run_id=44, p1_ids=("f",)), disposition="accepted"),))
    assert result.decision == "fail_closed"


def test_fail_closed_is_sticky_until_reinitialize():
    state = _state_for("F")
    result = _round(state, run_id=45, digest="a")
    assert result.decision == "fail_closed"
    assert _round(CONV.initial_state(SCOPE), run_id=45, digest="a").decision == "converged"


def test_fail_closed_replay_is_deterministic():
    bad = _receipt(run_id=46, digest="b", verdict="not_expected")
    first = CONV.replay_receipts(scope=SCOPE, receipts=[bad])
    second = CONV.replay_receipts(scope=SCOPE, receipts=[bad])
    assert first.as_dict() == second.as_dict()


def test_untrusted_state_cannot_auto_reset_on_new_head():
    changed = replace(SCOPE, head_sha="r" * 40)
    result = _round(_state_for("F"), changed, run_id=47, digest="b")
    assert result.decision == "fail_closed" and result.state.clean_streak == 0


def test_not_expected_and_reviewer_waived_never_count_clean():
    for verdict in ("not_expected", "waived"):
        result = _round(CONV.initial_state(SCOPE), run_id=48, digest="c", verdict=verdict)
        assert result.decision == "fail_closed"


def test_line_null_and_repeated_findings_remain_current_round_evidence():
    result = _round(CONV.initial_state(SCOPE), run_id=49, digest="d", p1_ids=("finding-line-null",))
    assert result.clean_streak == 0


def test_replay_ignores_reported_derived_counters():
    receipts = [_receipt(run_id=50, digest="e", reported="converged")]
    receipts[0] = replace(receipts[0], reported_clean_streak=999, reported_eligible_rounds=999)
    state = CONV.replay_receipts(scope=SCOPE, receipts=receipts)
    assert (state.clean_streak, state.eligible_rounds) == (1, 1)


def test_all_state_event_cells_are_callable():
    """Every cell asserts exact counters and flags; named tests add scenario detail."""
    cells = [
        (state, event)
        for state in "CUTMF"
        for event in ("major", "clean", "waiver_pass", "waiver_reject", "rerun", "new_digest")
    ]
    assert len(cells) == 30
    assert {(state, event) for state, event in cells} == set(cells)
    for state_name, event in cells:
        state = _state_for(state_name)
        waiver = (CONV.DispositionReceipt(),) if "waiver" in event else ()
        if event == "rerun":
            run_id, digest = (900, "9") if state_name in "UT" else ((902, "2") if state_name == "M" else (1, "1"))
            verdict = "unavailable" if state_name == "U" else "pass"
            rerun_p1 = ("f-902",) if state_name == "M" else ()
            first = _round(state, run_id=run_id, digest=digest, verdict=verdict, p1_ids=rerun_p1, waiver=waiver)
            result = _round(first.state, run_id=run_id, run_attempt=2, digest=digest, waiver=waiver)
        elif event == "new_digest":
            changed = replace(SCOPE, head_sha=f"{state_name.lower()}" * 40)
            result = _round(state, changed, run_id=800, digest="8", waiver=waiver)
        else:
            p1 = (f"{state_name}-finding",) if event in {"major", "waiver_pass", "waiver_reject"} else ()
            result = _round(state, run_id=800, digest="8", p1_ids=p1, waiver=waiver)
        expected = {
            "C": {"major": ("collecting", 0, 1, 0, True, False), "clean": ("converged", 1, 1, 0, True, False), "waiver_pass": ("collecting", 0, 1, 0, True, False), "waiver_reject": ("collecting", 0, 1, 0, True, False), "rerun": ("converged", 1, 1, 0, True, True), "new_digest": ("converged", 1, 1, 0, True, False)},
            "U": {"major": ("collecting", 0, 1, 0, True, False), "clean": ("converged", 1, 1, 0, True, False), "waiver_pass": ("collecting", 0, 1, 0, True, False), "waiver_reject": ("collecting", 0, 1, 0, True, False), "rerun": ("collecting", 0, 0, 1, True, True), "new_digest": ("converged", 1, 1, 0, True, False)},
            "T": {event: ("manual_required", 1, 1, 0, True, False) for event in ("major", "clean", "waiver_pass", "waiver_reject")},
            "M": {event: ("manual_required", 0, 3, 0, False, True) for event in ("major", "clean", "waiver_pass", "waiver_reject", "rerun")},
            "F": {event: ("fail_closed", 0, 0, 0, False, True) for event in ("major", "clean", "waiver_pass", "waiver_reject", "rerun")},
        }
        expected["T"].update({"rerun": ("converged", 1, 1, 0, True, True), "new_digest": ("converged", 1, 1, 0, True, False)})
        expected["M"].update({"rerun": ("manual_required", 0, 3, 0, True, True), "new_digest": ("fail_closed", 0, 3, 0, False, False)})
        expected["F"]["new_digest"] = ("fail_closed", 0, 0, 0, False, False)
        assert (result.decision, result.clean_streak, result.eligible_rounds, result.unavailable_streak, result.accepted, result.no_op) == expected[state_name][event]


def test_pr_round_budget_uses_tier_specific_cross_head_limits():
    expected_limits = {"personal": 5, "internal": 5, "saas": 12}
    for tier, limit in expected_limits.items():
        before_limit = CONV.pr_round_budget(
            prior_run_ids=range(1, limit - 1),
            current_run_id=limit - 1,
            current_eligible=True,
            tier=tier,
        )
        assert before_limit["eligible_rounds"] == limit - 1
        assert before_limit["terminal_decision"] == "collecting"
        result = CONV.pr_round_budget(
            prior_run_ids=range(1, limit),
            current_run_id=limit,
            current_eligible=True,
            tier=tier,
        )
        assert result == {
            "history_status": "available",
            "eligible_rounds": limit,
            "limit": limit,
            "terminal_decision": "arbitration_required",
        }


def test_pr_round_budget_deduplicates_run_attempts_and_counts_across_heads():
    result = CONV.pr_round_budget(
        prior_run_ids=(10, 10, 11, 12),
        current_run_id=12,
        current_eligible=True,
        tier="personal",
    )
    assert result["eligible_rounds"] == 3
    assert result["terminal_decision"] == "collecting"


def test_pr_round_budget_unavailable_history_never_becomes_zero():
    result = CONV.pr_round_budget(
        prior_run_ids=(),
        current_run_id=50,
        current_eligible=True,
        tier="personal",
        history_status="history_unavailable",
    )
    assert result["history_status"] == "history_unavailable"
    assert "eligible_rounds" not in result
    assert result["terminal_decision"] == "history_unavailable"


def test_pr_round_budget_unavailable_primary_does_not_increment():
    result = CONV.pr_round_budget(
        prior_run_ids=(10, 11),
        current_run_id=12,
        current_eligible=False,
        tier="personal",
    )
    assert result["eligible_rounds"] == 2
    assert result["terminal_decision"] == "collecting"


_HEAD = "h" * 40
_ALLOWLISTED_ARGV = ["git", "grep", "-n", "-F", "-e", "locked-behavior", _HEAD, "--", "src/lock.py"]
_ARGV_REJECT_CODE = "counterevidence_command_not_allowlisted"
_ARGV_TEMPLATE_LITERAL = (
    'expected allowlisted argv is exactly 9 items: '
    '["git", "grep", "-n", "-F", "-e", <literal>, <head_sha>, "--", <pathspec>] '
    '(head_sha at index 6)'
)


def test_counterevidence_argv_reason_accepts_allowlisted_shape():
    assert CONV.counterevidence_argv_reason(_ALLOWLISTED_ARGV, _HEAD) is None
    assert CONV.COUNTEREVIDENCE_RERUN_TIMEOUT_S == 30


def test_counterevidence_argv_template_constant_matches_literal():
    assert CONV.COUNTEREVIDENCE_ARGV_TEMPLATE == _ARGV_TEMPLATE_LITERAL


@pytest.mark.parametrize(
    "case",
    json.loads(ARGV_VECTORS_PATH.read_text(encoding="utf-8"))["cases"],
    ids=lambda case: case["id"],
)
def test_versioned_argv_vectors_match_public_and_aggregator_validation(case):
    payload = json.loads(ARGV_VECTORS_PATH.read_text(encoding="utf-8"))
    assert payload["contract_version"] == CONV.COUNTEREVIDENCE_ARGV_CONTRACT_VERSION
    spec = importlib.util.spec_from_file_location("gate_public_counterevidence_argv", ARGV_MODULE_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.COUNTEREVIDENCE_ARGV_CONTRACT_VERSION == payload["contract_version"]

    if case["reason_detail"] is None:
        expected_reason = None
    else:
        expected_reason = (
            f"{payload['reason_code']}: {case['reason_detail']}; "
            f"{module.COUNTEREVIDENCE_ARGV_TEMPLATE}"
        )
    head_sha = case.get("head_sha", payload["head_sha"])
    public_reason = module.counterevidence_argv_reason(case["argv"], head_sha)
    assert public_reason == CONV.counterevidence_argv_reason(case["argv"], head_sha) == expected_reason

    if case["id"] in {"allowed_simple_path", "parent_pathspec"}:
        scope = _scope(head_sha=payload["head_sha"])
        primary = _primary(scope, run_id=7, run_attempt=2, p1_ids=("p1",))
        receipt = _disposition(scope, primary=primary)
        evidence = dict(receipt.counterevidence)
        evidence["gate_rerun"] = {
            "argv": case["argv"], "exit_code": 0, "match_count": 1,
        }
        status = CONV.validate_disposition_receipt(
            replace(receipt, counterevidence=evidence),
            scope=scope, primary=primary, audit_digest="a" * 64,
        )
        assert status.active is (expected_reason is None)
        assert status.reason_code == (
            "active_false_positive" if expected_reason is None
            else "counterevidence_command_not_allowlisted"
        )


@pytest.mark.parametrize(
    "argv, head_sha, detail",
    [
        pytest.param(
            ["git", "grep", "-n", "-F", "-e", "locked-behavior", _HEAD, "--"],
            _HEAD,
            "argv length is not 9",
            id="length_not_9",
        ),
        pytest.param(
            ["hg", "grep", "-n", "-F", "-e", "locked-behavior", _HEAD, "--", "src/lock.py"],
            _HEAD,
            "argv[0] is not git",
            id="not_git",
        ),
        pytest.param(
            ["git", "log", "-n", "-F", "-e", "locked-behavior", _HEAD, "--", "src/lock.py"],
            _HEAD,
            "argv[1] is not grep",
            id="wrong_subcommand",
        ),
        pytest.param(
            ["git", "grep", "-n", "-F", "-e", "locked-behavior", "b" * 40, "--", "src/lock.py"],
            _HEAD,
            "argv[6] is not the current head_sha",
            id="head_not_at_index_6",
        ),
        pytest.param(
            ["git", "grep", "-n", "-F", "-e", "locked-behavior", "abc1234", "--", "src/lock.py"],
            _HEAD,
            "argv[6] is not the current head_sha",
            id="short_sha",
        ),
        pytest.param(
            ["git", "grep", "-n", "-F", "-e", "locked-behavior", _HEAD, "--", "src/lock.py", "extra"],
            _HEAD,
            "argv length is not 9",
            id="extra_argument",
        ),
        pytest.param(
            ["git", "grep", "-n", "-P", "-e", "locked-behavior", _HEAD, "--", "src/lock.py"],
            _HEAD,
            "argv flags must be -n -F -e with -- at index 7",
            id="other_flag_perl",
        ),
        pytest.param(
            ["git", "grep", "-n", "-E", "-e", "locked-behavior", _HEAD, "--", "src/lock.py"],
            _HEAD,
            "argv flags must be -n -F -e with -- at index 7",
            id="other_flag_extended",
        ),
        pytest.param(
            ["git", "grep", "-n", "-F", "-e", "-n", _HEAD, "--", "src/lock.py"],
            _HEAD,
            "argv[5] literal is empty or starts with -",
            id="literal_starting_with_dash",
        ),
        pytest.param(
            ["git", "grep", "-n", "-F", "-e", "locked-behavior", _HEAD, "--", "src/../lock.py"],
            _HEAD,
            "argv[8] pathspec must not contain ..",
            id="pathspec_contains_dotdot",
        ),
        pytest.param(
            ["git", "grep", "-n", "-F", "-e", "locked-behavior", _HEAD, "--", "/abs/lock.py"],
            _HEAD,
            "argv[8] pathspec must be relative, not absolute",
            id="pathspec_absolute",
        ),
        pytest.param(
            ["git", "grep", "-n", "-F", "-e", "locked-behavior", _HEAD, "--", ":(literal)src/lock.py"],
            _HEAD,
            "argv[8] pathspec is empty or starts with - or :",
            id="pathspec_magic_colon",
        ),
        pytest.param(
            ["git", 1, "-n", "-F", "-e", "locked-behavior", _HEAD, "--", "src/lock.py"],
            _HEAD,
            "argv items must be strings",
            id="non_string_item",
        ),
        pytest.param(
            _ALLOWLISTED_ARGV,
            "",
            "head_sha is missing",
            id="missing_head_sha",
        ),
    ],
)
def test_counterevidence_argv_reason_rejects_unallowlisted_shape(argv, head_sha, detail):
    got = CONV.counterevidence_argv_reason(argv, head_sha)
    assert got is not None
    assert got.startswith(_ARGV_REJECT_CODE + ":")
    assert detail in got
    assert _ARGV_TEMPLATE_LITERAL in got


def test_old_receipt_without_gate_rerun_is_counterevidence_not_rerun():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    evidence = dict(_allowlisted_counterevidence(SCOPE.head_sha))
    evidence.pop("gate_rerun")
    receipt = _disposition(primary=primary, counterevidence=evidence)
    status = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert status.reason == "counterevidence_not_rerun"
    assert status.active is False


def test_gate_rerun_argv_not_allowlisted_is_counterevidence_command_not_allowlisted():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    argv = ["git", "grep", "-n", "-F", "-e", "locked-behavior", "b" * 40, "--", "src/lock.py"]
    evidence = _allowlisted_counterevidence(
        SCOPE.head_sha,
        gate_rerun={
            "argv": argv,
            "exit_code": 0,
            "match_count": 1,
            "stdout_sha256": "a" * 64,
            "excerpt": "src/lock.py:1:locked-behavior",
        },
    )
    receipt = _disposition(primary=primary, counterevidence=evidence)
    status = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert (status.valid, status.active, status.reason_code) == (
        False, False, _ARGV_REJECT_CODE,
    )
    assert _ARGV_TEMPLATE_LITERAL in status.reason


_REPLAY_FILE = "accept_precheck_ci.py"
_OLD_HEAD, _NEW_HEAD = "1" * 40, "2" * 40
_OLD_DIGEST, _NEW_DIGEST = "a" * 64, "b" * 64
_DRIFT_P1 = (("new-id", "major", "inferred", _REPLAY_FILE, 190, "compatibility"),)


def _replay_finding(line, *, file=_REPLAY_FILE, severity="major", category="correctness"):
    return {"file": file, "line": line, "severity": severity, "category": category}


def _neighbor_same(left, right):
    first, second = CONV.neighbor_finding_key(left), CONV.neighbor_finding_key(right)
    return first and second and first[0] == second[0] and abs(first[1] - second[1]) <= CONV.NEIGHBOR_LINE_TOLERANCE


def _six_primary(scope, findings):
    return CONV.CanonicalPrimary(
        schema_version=1, repository_id=scope.repository_id, pr_number=scope.pr_number,
        head_sha=scope.head_sha, run_id=7, run_attempt=2, verdict="fail",
        p1_ids=tuple(item[0] for item in findings), p1_findings=tuple(findings),
    )


def _replay_pair(current_findings=_DRIFT_P1):
    old_scope = _scope(head_sha=_OLD_HEAD)
    new_scope = _scope(
        head_sha=_NEW_HEAD, base_sha="3" * 40, diff_digest="e" * 64,
        caller_sha="4" * 40, reusable_workflow_sha="5" * 40,
    )
    receipt = _stable_disposition(
        scope=old_scope, audit_digest=_OLD_DIGEST,
        primary=_six_primary(old_scope, (("old-id", "major", "inferred", _REPLAY_FILE, 187, "correctness"),)),
    )
    return new_scope, receipt, _six_primary(new_scope, current_findings)


def _neighbor_evidence(scope, receipt, **changes):
    argv = list(receipt.counterevidence["gate_rerun"]["argv"])
    argv[6] = scope.head_sha
    payload = dict(
        current_head_sha=scope.head_sha, anchor_line_current=187, anchor_window_touched=False,
        rerun_argv=argv, rerun_exit_code=0, rerun_match_count=1,
        receipt_scope=_scope(head_sha=receipt.head_sha),
    )
    payload.update(changes)
    return CONV.NeighborEvidence(**payload)


def _replay_status(current_findings=_DRIFT_P1, *, receipt=None, digest=_NEW_DIGEST, evidence_changes=None):
    new_scope, built, current = _replay_pair(current_findings)
    receipt = built if receipt is None else receipt
    mapping = {receipt.finding_key: _neighbor_evidence(new_scope, built, **(evidence_changes or {}))}
    status = CONV.validate_disposition_receipt(
        receipt, scope=new_scope, primary=current, audit_digest=digest, neighbor_evidence=mapping,
    )
    return new_scope, receipt, current, mapping, status


@pytest.mark.parametrize("left,right", [(187, 190), (116, 118), (37, 40), (187, 183), (187, 191)])
def test_neighbor_finding_key_matches_replay_pairs_and_tolerance_edge(left, right):
    assert CONV.NEIGHBOR_LINE_TOLERANCE == 4
    assert _neighbor_same(_replay_finding(left), _replay_finding(right, category="compatibility", severity="blocker"))


def test_neighbor_finding_key_rejects_delta_5_null_line_minor_and_empty_file():
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert "187↔190" in source and "116↔118" in source and "37↔40" in source
    encoded = CONV.canonical_finding_key(_replay_finding(187))
    decoded = CONV._decode_canonical_finding_key(encoded)
    assert decoded["file"] == _REPLAY_FILE and decoded["line"] == 187
    assert not _neighbor_same(_replay_finding(187), _replay_finding(192))
    assert CONV.neighbor_finding_key(_replay_finding(None)) is None
    assert CONV.neighbor_finding_key({"file": _REPLAY_FILE, "severity": "major"}) is None
    assert CONV.neighbor_finding_key(_replay_finding(190, severity="minor")) is None
    assert CONV.neighbor_finding_key(_replay_finding(190, file="")) is None
    assert not _neighbor_same(_replay_finding(187), _replay_finding(190, file="other.py"))


def test_absent_receipt_expires_when_neighbor_head_matches_again():
    new_scope, receipt, _current = _replay_pair()
    new_scope = replace(new_scope, base_sha=_scope(head_sha=receipt.head_sha).base_sha)
    current = _six_primary(new_scope, _DRIFT_P1)
    counterevidence = dict(receipt.counterevidence)
    counterevidence["match_expectation"] = "absent"
    rerun = dict(counterevidence["gate_rerun"])
    rerun.update(exit_code=1, match_count=0)
    base_argv = list(rerun["argv"])
    base_argv[6] = new_scope.base_sha
    rerun["base_rerun"] = {
        "argv": base_argv, "exit_code": 0, "match_count": 1, "excerpt": "src/lock.py:1:locked-behavior",
    }
    counterevidence["gate_rerun"] = rerun
    receipt = replace(receipt, counterevidence=counterevidence)
    neighbor = _neighbor_evidence(new_scope, receipt)
    status = CONV.validate_disposition_receipt(
        receipt, scope=new_scope, primary=current, audit_digest=_NEW_DIGEST,
        neighbor_evidence={receipt.finding_key: neighbor},
    )
    assert status.reason_code == "counterevidence_expired" and status.active is False


def test_replay_neighbor_consumes_drifted_head_id_category_and_digest():
    new_scope, receipt, current, mapping, status = _replay_status()
    issued = mapping[receipt.finding_key].receipt_scope
    assert issued.base_sha != new_scope.base_sha
    assert issued.head_sha != new_scope.head_sha
    assert issued.diff_digest != new_scope.diff_digest
    assert issued.caller_sha != new_scope.caller_sha
    assert (status.reason_code, status.matched_by, status.audit_digest_drift, status.matched_finding_id) == (
        "active_false_positive", "neighbor", True, "new-id",
    )
    recorded = CONV.record_dispositions(
        current.p1_ids, (receipt,), scope=new_scope, primary=current,
        audit_digest=_NEW_DIGEST, neighbor_evidence=mapping,
    )
    assert recorded.remaining_p1_ids == () and recorded.recorded_finding_ids == ("new-id",)
    second = CONV.record_dispositions(
        current.p1_ids, (receipt, replace(receipt, finding_id="also-old", reason="second")),
        scope=new_scope, primary=current, audit_digest=_NEW_DIGEST, neighbor_evidence=mapping,
    )
    assert second.remaining_p1_ids == () and "new-id" in second.recorded_finding_ids


@pytest.mark.parametrize(
    "change",
    [
        {"anchor_window_touched": True},
        {"rerun_match_count": 0},
        {"current_head_sha": "9" * 40},
        {"rerun_exit_code": 1},
    ],
)
def test_replay_neighbor_evidence_gates_expire(change):
    *_rest, status = _replay_status(evidence_changes=change)
    assert status.reason_code == "counterevidence_expired" and status.active is False


def test_replay_epoch_stale_ambiguous_minor_null_and_argv_change():
    new_scope, receipt, current, mapping, _status = _replay_status()
    stale = CONV.validate_disposition_receipt(
        replace(receipt, epoch="stale-epoch"), scope=new_scope, primary=current,
        audit_digest=_NEW_DIGEST, neighbor_evidence=mapping,
    )
    assert stale.reason_code == "epoch_mismatch_stale"
    two = _DRIFT_P1 + (("other-id", "major", "inferred", _REPLAY_FILE, 187, "correctness"),)
    scope_a, receipt_a, current_a, mapping_a, ambiguous = _replay_status(two)
    assert ambiguous.reason_code == "finding_key_neighbor_ambiguous"
    recorded = CONV.record_dispositions(
        current_a.p1_ids, (receipt_a,), scope=scope_a, primary=current_a,
        audit_digest=_NEW_DIGEST, neighbor_evidence=mapping_a,
    )
    assert recorded.remaining_p1_ids == current_a.p1_ids
    *_rest, minor_kept = _replay_status(_DRIFT_P1 + (("minor-id", "minor", "inferred", _REPLAY_FILE, 188, "correctness"),))
    assert minor_kept.reason_code == "active_false_positive" and minor_kept.matched_finding_id == "new-id"
    codes = {
        _replay_status((("minor-id", "minor", "inferred", _REPLAY_FILE, 190, "compatibility"),))[-1].reason_code,
        _replay_status((("null-id", "major", "inferred", _REPLAY_FILE, None, "compatibility"),))[-1].reason_code,
        _replay_status((("old-id", "major", "inferred", "other.py", 187, "correctness"),))[-1].reason_code,
    }
    assert codes == {"finding_not_current_p1"}
    evidence = _neighbor_evidence(new_scope, receipt)
    argv = list(evidence.rerun_argv)
    argv[5] = "different-literal"
    argv_status = CONV.validate_disposition_receipt(
        receipt, scope=new_scope, primary=current, audit_digest=_NEW_DIGEST,
        neighbor_evidence={receipt.finding_key: replace(evidence, rerun_argv=argv)},
    )
    assert argv_status.reason_code == "counterevidence_expired"


def test_deferred_and_legacy_receipts_never_take_neighbor_path():
    new_scope, fp_receipt, current, mapping, _status = _replay_status()
    deferred = replace(fp_receipt, disposition="deferred", tracking_issue="#12", counterevidence=None)
    deferred_status = CONV.validate_disposition_receipt(
        deferred, scope=new_scope, primary=current, audit_digest=_NEW_DIGEST, neighbor_evidence=mapping,
    )
    assert deferred_status.reason_code == CONV.DEFERRED_RECEIPT_REJECT_REASON
    legacy = _disposition(
        scope=_scope(head_sha=_OLD_HEAD), primary=_primary(p1_ids=("old-id",)),
        finding_id="old-id", head_sha=_OLD_HEAD, audit_digest=_OLD_DIGEST,
    )
    legacy_status = CONV.validate_disposition_receipt(
        legacy, scope=new_scope, primary=current, audit_digest=_NEW_DIGEST, neighbor_evidence=mapping,
    )
    assert legacy_status.reason_code == "head_sha_mismatch"


def test_head_mismatch_without_evidence_and_exact_path_ignore_injection():
    new_scope, receipt, current, _mapping, _status = _replay_status()
    omitted = CONV.validate_disposition_receipt(
        receipt, scope=new_scope, primary=current, audit_digest=_NEW_DIGEST,
    )
    empty = CONV.validate_disposition_receipt(
        receipt, scope=new_scope, primary=current, audit_digest=_NEW_DIGEST, neighbor_evidence={},
    )
    assert omitted.reason_code == "head_sha_mismatch" and omitted == empty
    assert receipt.finding_key in omitted.reason and new_scope.head_sha in omitted.reason
    primary = _stable_primary()
    exact = _stable_disposition(primary=primary)
    injected = CONV.validate_disposition_receipt(
        exact, scope=SCOPE, primary=primary, audit_digest="a" * 64,
        neighbor_evidence={exact.finding_key: _neighbor_evidence(SCOPE, exact, anchor_line_current=12)},
    )
    assert injected == CONV.validate_disposition_receipt(exact, scope=SCOPE, primary=primary, audit_digest="a" * 64)
    assert injected.matched_by == "" and injected.matched_finding_id == ""


@pytest.mark.parametrize(
    "kind",
    ["active_stable", "head_mismatch", "epoch_stale", "digest_mismatch", "deferred", "legacy_no_key", "not_current_p1"],
)
def test_neighbor_evidence_none_equals_omitted_status_fields(kind):
    primary = _stable_primary()
    receipt = _stable_disposition(primary=primary)
    scope, digest = SCOPE, "a" * 64
    if kind == "head_mismatch":
        scope = replace(SCOPE, head_sha="x" * 40)
        primary = replace(primary, head_sha=scope.head_sha)
    elif kind == "epoch_stale":
        receipt = replace(receipt, epoch="stale-epoch")
    elif kind == "digest_mismatch":
        digest = "b" * 64
    elif kind == "deferred":
        receipt = replace(receipt, disposition="deferred", tracking_issue="#12", counterevidence=None)
    elif kind == "legacy_no_key":
        receipt = _disposition(primary=primary)
    elif kind == "not_current_p1":
        receipt = replace(receipt, finding_key=CONV.canonical_finding_key(
            {"file": "missing.py", "line": 1, "category": "correctness", "severity": "major"}
        ))
    kwargs = dict(scope=scope, primary=primary, audit_digest=digest)
    omitted = CONV.validate_disposition_receipt(receipt, **kwargs)
    explicit = CONV.validate_disposition_receipt(receipt, neighbor_evidence=None, **kwargs)
    assert omitted == explicit
    assert all(getattr(omitted, field.name) == getattr(explicit, field.name) for field in fields(omitted))


def test_neighbor_receipt_scope_epoch_tamper_is_stale():
    new_scope, receipt, current, _mapping, _status = _replay_status()
    issued = replace(_scope(head_sha=receipt.head_sha), reusable_workflow_sha="z" * 40)
    assert CONV.derive_epoch(issued) != receipt.epoch
    status = CONV.validate_disposition_receipt(
        receipt, scope=new_scope, primary=current, audit_digest=_NEW_DIGEST,
        neighbor_evidence={receipt.finding_key: _neighbor_evidence(new_scope, receipt, receipt_scope=issued)},
    )
    assert status.reason_code == "epoch_mismatch_stale"


def test_neighbor_receipt_scope_head_mismatch_is_stale():
    new_scope, receipt, current, _mapping, _status = _replay_status()
    issued = replace(_scope(head_sha=receipt.head_sha), head_sha="9" * 40)
    receipt = replace(receipt, epoch=CONV.derive_epoch(issued))
    status = CONV.validate_disposition_receipt(
        receipt, scope=new_scope, primary=current, audit_digest=_NEW_DIGEST,
        neighbor_evidence={receipt.finding_key: _neighbor_evidence(new_scope, receipt, receipt_scope=issued)},
    )
    assert status.reason_code == "epoch_mismatch_stale"


@pytest.mark.parametrize(
    "field,value",
    [
        ("repository_id", 999),
        ("pr_number", 7),
        ("policy_version", "policy-v2"),
        ("policy_digest", "q" * 64),
        ("tier", "saas"),
    ],
)
def test_neighbor_policy_subset_mismatch_is_epoch_stale(field, value):
    new_scope, receipt, current, _mapping, _status = _replay_status()
    issued = replace(_scope(head_sha=receipt.head_sha), **{field: value})
    receipt = replace(receipt, epoch=CONV.derive_epoch(issued))
    status = CONV.validate_disposition_receipt(
        receipt, scope=new_scope, primary=current, audit_digest=_NEW_DIGEST,
        neighbor_evidence={receipt.finding_key: _neighbor_evidence(new_scope, receipt, receipt_scope=issued)},
    )
    assert status.reason_code == "epoch_mismatch_stale"


def test_same_head_digest_drift_still_neighbors_by_anchor_line():
    old_primary = _six_primary(SCOPE, (("old-id", "major", "inferred", _REPLAY_FILE, 187, "correctness"),))
    receipt = _stable_disposition(scope=SCOPE, primary=old_primary, audit_digest=_OLD_DIGEST)
    current = _six_primary(SCOPE, _DRIFT_P1)
    status = CONV.validate_disposition_receipt(
        receipt, scope=SCOPE, primary=current, audit_digest=_NEW_DIGEST,
        neighbor_evidence={receipt.finding_key: _neighbor_evidence(SCOPE, receipt)},
    )
    assert (status.reason_code, status.matched_by, status.audit_digest_drift, status.matched_finding_id) == (
        "active_false_positive", "neighbor", True, "new-id",
    )
