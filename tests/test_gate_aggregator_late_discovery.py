"""Late discovery stops blocking, and the cross-head cap is a real brake.

Round 1 reviews everything. From round 2 a finding on code this round did not
touch, that is not a still-open repeat and not a hard finding, is recorded and
does not block the merge. A regression this round introduced, a repeat, and a
blocker / security / test-integrity finding keep blocking. At the tier cap
(internal: 3) only repeats and hard findings still block.
"""
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from test_gate_aggregator import (
    AGG, CONV, IDENTITY, PR_AUTHOR_REST_FIXTURE, _base_kwargs,
    _valid_scoped_primary_record,
)

ROOT = Path(__file__).resolve().parents[1]
_LATE_PATH = ROOT / ".github" / "actions" / "gate-aggregator" / "late_discovery.py"
_SPEC = importlib.util.spec_from_file_location("gate_late_discovery_under_test", _LATE_PATH)
LATE = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = LATE
_SPEC.loader.exec_module(LATE)

PREV = "1" * 40
HEAD = "2" * 40
OLD_FILE = "scripts/delegate/old_scope.py"
TOUCHED = "scripts/delegate/delegate_resume_handoff.py"
TOLERANCE = CONV.NEIGHBOR_LINE_TOLERANCE


def _finding(finding_id, *, file=OLD_FILE, line=421, severity="major", category="correctness"):
    return {
        "id": finding_id, "severity": severity, "trigger_kind": "inferred",
        "file": file, "line": line, "category": category,
    }


def _relation(findings, *, previous_head=PREV, prior_open=()):
    items = [
        {"id": finding["id"], "file": finding["file"], "line": finding["line"],
         "severity": finding["severity"], "category": finding["category"],
         "issue": "x", "acceptance": "y", "relation_to_previous": "new"}
        for finding in findings
    ]
    return {
        "schema_version": 1,
        "counts": {"new": len(items), "repeat": 0, "conflict": 0},
        "review_terminal": "unchanged",
        "items": items,
        "open_findings": [{"id": item} for item in prior_open],
        "history_status": "available",
        "previous_head_sha": previous_head,
    }


def _audit(findings, *, tier="internal", relation=None):
    audit = _valid_scoped_primary_record(
        verdict="fail", tier=tier, head_sha=HEAD,
        result={"findings": findings},
    )
    if relation is not None:
        audit["finding_relation"] = relation
    return audit


def _delta(*touched):
    """A fix delta whose only changed lines are 10..14 of each named file."""
    return {path: [(10, 5, 10, 5)] for path in touched}


def _context(findings, *, prior_open=(), touched=(TOUCHED,), eligible_round=2):
    return {
        "prior_open_ids": prior_open,
        "fix_delta_hunks": _delta(*touched),
        "eligible_round": eligible_round,
    }


def _decide(audit, context, *, prior_runs=()):
    identity = IDENTITY.__class__(
        **{**IDENTITY.__dict__, "head_sha": audit["head_sha"], "run_id": audit["run_id"]},
    )
    scope, _missing = AGG._convergence_scope_from_audit(audit, identity)
    return AGG.evaluate(
        **_base_kwargs(
            primary_result="failure", audit=audit, scope=scope,
            audit_digest=CONV.canonical_audit_digest(audit),
            identity=identity,
            pr_author=PR_AUTHOR_REST_FIXTURE["user"]["login"],
            late_discovery_context=context,
            prior_eligible_run_ids=prior_runs,
            convergence_history_status="available",
        ),
    )


def _released(outcome):
    block = outcome.late_discovery or {}
    return {item["finding_id"]: item["classification"] for item in block.get("released", [])}


def test_round_one_releases_nothing_even_on_untouched_code():
    finding = _finding("fresh-major")
    released, skip = LATE.classify_late_discovery(
        findings=[finding], remaining_p1_ids=("fresh-major",), prior_open_ids=(),
        fix_delta_hunks=_delta(TOUCHED), eligible_round=1, round_limit=3,
        line_tolerance=TOLERANCE,
    )
    assert (released, skip) == ((), None)


def test_missing_fix_delta_stays_closed_and_names_the_reason():
    released, skip = LATE.classify_late_discovery(
        findings=[_finding("fresh-major")], remaining_p1_ids=("fresh-major",),
        prior_open_ids=(), fix_delta_hunks=None, eligible_round=2, round_limit=3,
        line_tolerance=TOLERANCE,
    )
    assert (released, skip) == ((), "fix_delta_unavailable")


def test_untouched_major_is_late_discovery_and_stops_blocking():
    finding = _finding("scope-glob")
    outcome = _decide(_audit([finding], relation=_relation([finding])), _context([finding]))
    assert outcome.gate_result == "pass"
    assert outcome.reason_code == "late_discovery_nonblocking"
    assert outcome.disposition_audit.remaining_p1_ids == ()
    assert _released(outcome) == {"scope-glob": "late_discovery"}
    assert "scope-glob (late_discovery)" in " ".join(outcome.notes)
    # The audit the reviewer wrote is not rewritten to hide the finding.
    assert outcome.disposition_audit.remaining_p1_ids == ()
    rendered = AGG.render_summary(outcome)
    assert "scope-glob" in rendered and "未改动老代码上新发现" in rendered


def test_repeat_and_fix_delta_regression_and_hard_findings_keep_blocking():
    findings = [
        _finding("still-open", file=OLD_FILE),
        _finding("new-regression", file=TOUCHED, line=12),
        _finding("security-hole", file=OLD_FILE, category="security"),
        _finding("test-hole", file=OLD_FILE, category="test_integrity"),
        _finding("hard-stop", file=OLD_FILE, severity="blocker"),
    ]
    outcome = _decide(
        _audit(findings, relation=_relation(findings, prior_open=("still-open",))),
        _context(findings, prior_open=("still-open",)),
    )
    assert outcome.gate_result == "fail"
    assert outcome.reason_code == "primary_findings"
    assert set(outcome.disposition_audit.remaining_p1_ids) == {
        "still-open", "new-regression", "security-hole", "test-hole", "hard-stop",
    }
    assert outcome.late_discovery is None


def test_anchor_inside_tolerance_counts_as_this_rounds_delta():
    # The delta hunk covers old lines 10..14, so the window reaches 14+4.
    finding = _finding("near-miss", file=TOUCHED, line=14 + TOLERANCE)
    outcome = _decide(_audit([finding], relation=_relation([finding])), _context([finding]))
    assert outcome.gate_result == "fail"
    assert outcome.disposition_audit.remaining_p1_ids == ("near-miss",)
    far = _finding("far", file=TOUCHED, line=14 + TOLERANCE + 1)
    far_outcome = _decide(_audit([far], relation=_relation([far])), _context([far]))
    assert far_outcome.gate_result == "pass"
    assert _released(far_outcome) == {"far": "late_discovery"}


def test_new_file_and_lineless_finding_on_a_touched_file_count_as_delta():
    hunks = {"scripts/new.py": None, TOUCHED: []}
    for finding in (
        _finding("created", file="scripts/new.py", line=1),
        _finding("no-line", file=TOUCHED, line=None),
    ):
        released, skip = LATE.classify_late_discovery(
            findings=[finding], remaining_p1_ids=(finding["id"],), prior_open_ids=(),
            fix_delta_hunks=hunks, eligible_round=2, round_limit=3, line_tolerance=TOLERANCE,
        )
        assert (released, skip) == ((), None)


def test_round_budget_releases_a_delta_regression_but_never_a_repeat_or_hard_finding():
    findings = [
        _finding("fresh-delta", file=TOUCHED, line=12),
        _finding("untouched"),
        _finding("still-open"),
        _finding("security-hole", category="security"),
    ]
    outcome = _decide(
        _audit(findings, relation=_relation(findings, prior_open=("still-open",))),
        _context(findings, prior_open=("still-open",), eligible_round=3),
    )
    assert outcome.gate_result == "fail"
    assert set(outcome.disposition_audit.remaining_p1_ids) == {"still-open", "security-hole"}
    assert _released(outcome) == {"fresh-delta": "round_budget", "untouched": "late_discovery"}
    rendered = AGG.render_summary(outcome)
    assert "fresh-delta" in rendered and "已达跨 head 轮次上限" in rendered
    assert "untouched" in rendered and "未改动老代码上新发现" in rendered


def test_round_budget_alone_turns_the_gate_green():
    finding = _finding("fresh-delta", file=TOUCHED, line=12)
    outcome = _decide(
        _audit([finding], relation=_relation([finding])),
        _context([finding], eligible_round=3),
    )
    assert (outcome.gate_result, outcome.reason_code) == ("pass", "round_budget_nonblocking")
    envelope = AGG.build_terminal_envelope(
        repository="zlxlabs/gate",
        identity=IDENTITY.__class__(**{**IDENTITY.__dict__, "head_sha": HEAD}),
        quality_result="success", primary_result="failure", review_expected=True,
        is_draft=False, runner="self", outcome=outcome,
    )
    assert envelope["reason_code"] == "round_budget_nonblocking"
    assert envelope["late_discovery"]["released"][0]["finding_id"] == "fresh-delta"


def test_decision_prints_the_skip_marker_and_does_not_downgrade(capsys):
    finding = _finding("fresh-major")
    audit = _audit([finding], relation=_relation([finding]))
    outcome = _decide(audit, {"prior_open_ids": (), "fix_delta_hunks": None, "eligible_round": 6})
    assert outcome.gate_result == "fail"
    assert outcome.late_discovery is None
    assert "GATE-LATE-DISCOVERY-SKIPPED: fix_delta_unavailable" in capsys.readouterr().err


def test_panel_lists_a_downgrade_carried_on_the_terminal_row():
    row = {
        "repository": "zlxlabs/gate", "run_id": 1, "run_attempt": 1,
        "head_sha": HEAD, "gate_result": "pass", "classification": "code_pass",
        "reason_code": "late_discovery_nonblocking",
        "late_discovery": {"released": [
            {"finding_id": "scope-glob", "classification": "late_discovery"},
        ]},
    }
    panel = AGG.render_status_panel([row])
    assert "scope-glob" in panel and "未改动老代码上新发现" in panel


def test_terminal_row_forwards_the_downgrade_and_drops_an_empty_one():
    base = {
        "schema_version": 1, "kind": "gate_terminal", "repository": "zlxlabs/gate",
        "repository_id": IDENTITY.repository_id, "pr_number": IDENTITY.pr,
        "run_id": 1, "run_attempt": 1, "head_sha": HEAD, "gate_result": "pass",
        "classification": "code_pass", "reason_code": "late_discovery_nonblocking",
        "primary_result": "failure", "audit": {"available": True},
        "convergence_shadow": {
            "history_status": "available", "eligible_rounds": 2, "limit": 3,
            "terminal_decision": "collecting", "eligible_this_round": True,
        },
    }
    forwarded = AGG._terminal_row(
        {**base, "late_discovery": {"released": [{"finding_id": "scope-glob"}], "released_count": 1}},
        repository="zlxlabs/gate", repository_id=IDENTITY.repository_id, pr_number=IDENTITY.pr,
    )
    assert forwarded["late_discovery"]["released"][0]["finding_id"] == "scope-glob"
    absent = AGG._terminal_row(
        base, repository="zlxlabs/gate", repository_id=IDENTITY.repository_id, pr_number=IDENTITY.pr,
    )
    assert "late_discovery" not in absent


def test_fix_delta_reader_reports_every_refusal(capsys, monkeypatch):
    read = AGG._FIX_DELTA.collect_fix_delta_hunks
    assert read(repository="", prev_head=PREV, head_sha=HEAD, token="t") is None
    assert read(repository="zlxlabs/gate", prev_head=HEAD, head_sha=HEAD, token="t") is None
    assert read(repository="zlxlabs/gate", prev_head="abc", head_sha=HEAD, token="t") is None
    err = capsys.readouterr().err
    assert "GATE-LATE-DISCOVERY-SKIPPED: repository_or_token_missing" in err
    assert "GATE-LATE-DISCOVERY-SKIPPED: same_head" in err
    assert "GATE-LATE-DISCOVERY-SKIPPED: round_heads_invalid" in err

    class _Collector:
        def __init__(self, **_kwargs):
            self._caller_dir = None

        def _init_caller_repo(self):
            return "git_fetch_failed"

    monkeypatch.setattr(AGG._NEIGHBOR_EVIDENCE, "_Collector", _Collector)
    fetched = AGG._FIX_DELTA.collect_fix_delta_hunks(
        repository="zlxlabs/gate", prev_head=PREV, head_sha=HEAD, token="t",
    )
    assert fetched is None
    assert "GATE-LATE-DISCOVERY-SKIPPED: git_fetch_failed" in capsys.readouterr().err


def test_context_skips_when_history_or_previous_head_is_missing(capsys):
    audit = _audit([_finding("x")], relation=_relation([_finding("x")]))
    assert AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD, tier="internal",
        prior_rows=(), history_status="history_unavailable", token="t",
    ) is None
    assert LATE.discovery_context(
        audit=_audit([_finding("x")]), head_sha=HEAD, eligible_round=2, fix_delta_hunks={},
    ) is None
    err = capsys.readouterr().err
    assert "GATE-LATE-DISCOVERY-SKIPPED: history_history_unavailable" in err
    assert "GATE-LATE-DISCOVERY-SKIPPED: prev_head_unavailable" in err


def test_context_counts_the_round_from_prior_canonical_rows(monkeypatch):
    audit = _audit([_finding("x")], relation=_relation([_finding("x")], prior_open=("old",)))
    monkeypatch.setattr(AGG._FIX_DELTA, "collect_fix_delta_hunks", lambda **_kwargs: _delta(TOUCHED))
    context = AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD, tier="internal",
        prior_rows=(
            {"_eligible_primary_round": True, "run_id": 20, "run_attempt": 1},
            {"_eligible_primary_round": True, "run_id": 10, "run_attempt": 1},
            {"_eligible_primary_round": False, "run_id": 30, "run_attempt": 1},
        ),
        history_status="available", token="t",
    )
    assert context["eligible_round"] == 4
    assert context["prior_open_ids"] == ("old",)
    assert context["fix_delta_hunks"] == _delta(TOUCHED)


# --- synthetic replay of the #9555 eight-round loop --------------------------
#
# Each tuple is one canonical round: (run_id, head, findings that round raised).
# R1 finds a real regression on the file the round touched. R2 and R3 keep
# finding new things on code nobody touched that round. R6 is where the real
# loop started: an old scope glob and a stale offline reference, both on files
# the round did not change. The internal cap is 3, so the loop ends there.

_SCOPE = "correctness-recursive-scope-glob-misses-root-files"
_STALE = "correctness-stale-remote-tracking-drift"
_REGRESSION = "correctness-handoff-regression"

_ROUNDS = (
    (101, "a" * 40, (_finding(_REGRESSION, file=TOUCHED, line=12),)),
    (102, "b" * 40, (_finding("round-2-untouched"),)),
    (103, "c" * 40, (_finding("round-3-untouched"),)),
    (104, "d" * 40, (_finding(_SCOPE), _finding(_STALE))),
    (105, "e" * 40, (_finding(_SCOPE),)),
    (106, "f" * 40, (_finding(_SCOPE), _finding(_STALE))),
    (107, "1" * 40, (_finding(_SCOPE),)),
    (108, "2" * 40, (_finding(_SCOPE), _finding(_STALE))),
)


def _replay_round(index):
    run_id, head, findings = _ROUNDS[index]
    previous = _ROUNDS[index - 1] if index else None
    # Only a finding the previous round actually left blocking is a repeat.
    # A late discovery was recorded and did not block, so it is not one.
    prior_open = ()
    if previous and index == 1:
        prior_open = tuple(item["id"] for item in previous[2])
    relation = _relation(
        findings, previous_head=previous[1] if previous else None, prior_open=prior_open,
    )
    if previous is None:
        relation.pop("previous_head_sha")
    audit = _audit(list(findings), relation=relation)
    audit.update(head_sha=head, run_id=run_id)
    touched = (TOUCHED,) if index == 0 else ()
    context = None if index == 0 else _context(
        findings, prior_open=prior_open, touched=touched, eligible_round=index + 1,
    )
    scope, _missing = AGG._convergence_scope_from_audit(
        audit, IDENTITY.__class__(**{**IDENTITY.__dict__, "head_sha": head}),
    )
    return AGG.evaluate(
        **_base_kwargs(
            primary_result="failure", audit=audit, scope=scope,
            audit_digest=CONV.canonical_audit_digest(audit),
            identity=IDENTITY.__class__(
                **{**IDENTITY.__dict__, "head_sha": head, "run_id": run_id},
            ),
            pr_author=PR_AUTHOR_REST_FIXTURE["user"]["login"],
            late_discovery_context=context,
            prior_eligible_run_ids=tuple(row[0] for row in _ROUNDS[:index]),
            convergence_history_status="available",
        ),
    )


def test_pr_9555_replay_stops_by_round_three_and_stays_stopped():
    first = _replay_round(0)
    assert first.gate_result == "fail"
    assert first.disposition_audit.remaining_p1_ids == (_REGRESSION,)
    assert first.convergence_shadow == {
        "history_status": "available", "eligible_rounds": 1, "limit": 3,
        "terminal_decision": "collecting", "eligible_this_round": True,
    }
    assert first.primary_verdict == "fail"

    second = _replay_round(1)
    assert (second.gate_result, second.reason_code) == ("pass", "late_discovery_nonblocking")
    assert _released(second) == {"round-2-untouched": "late_discovery"}

    third = _replay_round(2)
    assert third.gate_result == "pass"
    assert third.convergence_shadow["eligible_rounds"] == 3
    assert third.convergence_shadow["terminal_decision"] == "arbitration_required"

    for index in range(3, len(_ROUNDS)):
        outcome = _replay_round(index)
        assert outcome.gate_result == "pass", index
        assert outcome.reason_code == "late_discovery_nonblocking"
        assert set(_released(outcome)) <= {_SCOPE, _STALE}
        assert all(value == "late_discovery" for value in _released(outcome).values())


def test_pr_9555_round_six_keeps_blocking_when_the_finding_lands_on_the_delta():
    """The same stale finding blocks when this round's diff actually touched it."""
    run_id, head, findings = _ROUNDS[5]
    previous = _ROUNDS[4]
    relation = _relation(
        findings, previous_head=previous[1],
        prior_open=tuple(item["id"] for item in previous[2]),
    )
    moved = [_finding(_SCOPE, file=TOUCHED, line=12), _finding(_STALE)]
    audit = _audit(moved, relation=relation)
    audit.update(head_sha=head, run_id=run_id)
    outcome = _decide(
        audit, _context(moved, prior_open=(_SCOPE,), touched=(TOUCHED,), eligible_round=6),
        prior_runs=tuple(row[0] for row in _ROUNDS[:5]),
    )
    assert "correctness-recursive-scope-glob-misses-root-files" in outcome.disposition_audit.remaining_p1_ids
    assert outcome.gate_result == "fail"
    assert _released(outcome) == {_STALE: "late_discovery"}


def test_cross_head_limits_are_the_real_brake():
    assert {tier: CONV.pr_round_limit(tier) for tier in ("personal", "internal", "saas")} == {
        "personal": 2, "internal": 3, "saas": 6,
    }
