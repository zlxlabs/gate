"""Disposition coverage, canonical scope, and cross-head PR budget contracts."""

import hashlib
import importlib.util
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / ".github" / "actions" / "gate-aggregator" / "convergence.py"
ARGV_MODULE_PATH = ROOT / ".github" / "actions" / "gate-aggregator" / "counterevidence_argv.py"
ARGV_VECTORS_PATH = ROOT / ".github" / "actions" / "gate-aggregator" / "counterevidence_argv_v1_vectors.json"
# Match the aggregate loader so both consumers share the Scope class.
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
    ("disposition", "tier", "expected_remaining", "expected_reason"),
    [
        ("false-positive", "personal", (), "active_false_positive"),
        ("false-positive", "saas", (), "active_false_positive"),
        ("deferred", "personal", ("p1",), "deferred_not_allowed_for_tier"),
        ("deferred", "internal", ("p1",), "deferred_not_allowed_for_tier"),
        ("deferred", "saas", ("p1",), "deferred_not_allowed_for_tier"),
    ],
)
def test_disposition_consumption_changes_only_currently_covered_p1(
    disposition, tier, expected_remaining, expected_reason,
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
    result = CONV.record_dispositions(
        primary.p1_ids, (receipt,), scope=scope, primary=primary, audit_digest=audit_digest,
    )

    assert status.reason_code == expected_reason
    assert result.remaining_p1_ids == expected_remaining


def test_partial_disposition_keeps_uncovered_primary_p1_blocking():
    scope = _scope()
    audit_digest = "b" * 64
    primary = _primary(scope, run_id=8, run_attempt=1, verdict="fail", p1_ids=("covered", "uncovered"))
    receipt = _disposition(
        scope, primary=primary, audit_digest=audit_digest, finding_id="covered",
    )
    result = CONV.record_dispositions(
        primary.p1_ids, (receipt,), scope=scope, primary=primary, audit_digest=audit_digest,
    )
    assert result.remaining_p1_ids == ("uncovered",)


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
    result = CONV.record_dispositions(
        primary.p1_ids, (receipt,), scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert result.remaining_p1_ids == ("a",)
    assert result.primary_p1_ids == primary.p1_ids
    # A receipt is bound to one audit digest, so a new round needs a new one.
    next_primary = _primary(run_id=8, run_attempt=1, p1_ids=("b",))
    next_receipt = _disposition(primary=next_primary, audit_digest="b" * 64, finding_id="b")
    assert CONV.record_dispositions(
        next_primary.p1_ids, (receipt,), scope=SCOPE, primary=next_primary, audit_digest="b" * 64,
    ).remaining_p1_ids == ("b",)
    assert CONV.record_dispositions(
        next_primary.p1_ids, (next_receipt,), scope=SCOPE, primary=next_primary, audit_digest="b" * 64,
    ).remaining_p1_ids == ()


def test_rejected_disposition_claim_does_not_change_current_findings():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    receipts = [
        _disposition(primary=primary, disposition=disposition)
        for disposition in ("accepted", "wont-fix", "garbage", "")
    ] + [CONV.DispositionReceipt()]
    for receipt in receipts:
        result = CONV.record_dispositions(
            primary.p1_ids, (receipt,), scope=SCOPE, primary=primary, audit_digest="a" * 64,
        )
        assert result.recorded_receipts == ()
        assert result.remaining_p1_ids == primary.p1_ids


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

    actual = CONV.record_dispositions(
        primary.p1_ids, receipts, scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    should_consume = bool(p1_ids) and receipt_state in {"valid", "duplicate"}
    assert actual.primary_p1_ids == p1_ids
    assert actual.remaining_p1_ids == (() if should_consume else p1_ids)
    assert actual.recorded_receipts == ((valid,) if should_consume else ())


def test_comment_alone_cannot_release_a_finding():
    primary = _primary(run_id=7, run_attempt=2, p1_ids=("p1",))
    result = CONV.record_dispositions(
        primary.p1_ids, (), scope=SCOPE, primary=primary, audit_digest="a" * 64,
    )
    assert result.recorded_receipts == ()
    assert result.remaining_p1_ids == primary.p1_ids


def test_unknown_tier_fails_closed():
    with pytest.raises(CONV.ScopeValidationError):
        CONV.validate_scope(replace(SCOPE, tier="unknown"))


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


@pytest.mark.parametrize("changed", ["head", "epoch", "digest", "line"])
def test_exact_disposition_cannot_cover_a_changed_audit(changed):
    primary = _stable_primary()
    receipt = _stable_disposition(primary=primary)
    scope, digest = SCOPE, receipt.audit_digest
    if changed == "head":
        scope = replace(scope, head_sha="2" * 40)
        primary = replace(primary, head_sha=scope.head_sha)
    elif changed == "epoch":
        scope = replace(scope, policy_version="another-policy")
    elif changed == "digest":
        digest = "b" * 64
    else:
        finding = primary.p1_findings[0]
        primary = replace(primary, p1_findings=((*finding[:4], finding[4] + 1, finding[5]),))
    recorded = CONV.record_dispositions(
        primary.p1_ids, (receipt,), scope=scope, primary=primary, audit_digest=digest,
    )
    assert recorded.remaining_p1_ids == primary.p1_ids
    assert recorded.statuses[0].reason_code == {
        "head": "head_sha_mismatch", "epoch": "epoch_mismatch_stale",
        "digest": "audit_digest_mismatch", "line": "finding_not_current_p1",
    }[changed]