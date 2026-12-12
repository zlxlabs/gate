"""Late discovery stops blocking, and the cross-head cap is a real brake.

Round 1 reviews everything. From round 2 a finding on code this round did not
touch, that is not a still-open repeat and not a hard finding, is recorded and
does not block the merge. A regression this round introduced, a repeat, and a
blocker / security / test-integrity finding keep blocking. At the tier cap
(internal: 3) only repeats and hard findings still block.
"""
import copy
import importlib.util
import json
import subprocess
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
        "open_findings": [_projected(finding) for finding in prior_open],
        "history_status": "available",
        "previous_head_sha": previous_head,
    }


def _projected(finding):
    """The shape the relation block carries for a still-open finding."""
    return {
        "id": finding["id"], "file": finding["file"], "line": finding["line"],
        "severity": finding["severity"], "category": finding["category"],
        "issue": "x", "acceptance": "y",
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
        "prior_open_findings": tuple(prior_open),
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
        findings=[finding], remaining_p1_ids=("fresh-major",), prior_open_findings=(),
        fix_delta_hunks=_delta(TOUCHED), eligible_round=1, round_limit=3,
        line_tolerance=TOLERANCE,
    )
    assert (released, skip) == ((), None)


def test_missing_fix_delta_stays_closed_and_names_the_reason():
    released, skip = LATE.classify_late_discovery(
        findings=[_finding("fresh-major")], remaining_p1_ids=("fresh-major",),
        prior_open_findings=(), fix_delta_hunks=None, eligible_round=2, round_limit=3,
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
    prior = [_finding("still-open", file=OLD_FILE)]
    outcome = _decide(
        _audit(findings, relation=_relation(findings, prior_open=prior)),
        _context(findings, prior_open=prior),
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
            findings=[finding], remaining_p1_ids=(finding["id"],), prior_open_findings=(),
            fix_delta_hunks=hunks, eligible_round=2, round_limit=3, line_tolerance=TOLERANCE,
        )
        assert (released, skip) == ((), None)


def test_round_budget_releases_a_delta_regression_but_never_a_repeat_or_hard_finding():
    findings = [
        _finding("fresh-delta", file=TOUCHED, line=12),
        _finding("untouched", file="scripts/delegate/another_old_scope.py", line=77),
        _finding("still-open"),
        _finding("security-hole", category="security"),
    ]
    prior = [_finding("still-open")]
    outcome = _decide(
        _audit(findings, relation=_relation(findings, prior_open=prior)),
        _context(findings, prior_open=prior, eligible_round=3),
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
    outcome = _decide(audit, {"prior_open_findings": (), "fix_delta_hunks": None, "eligible_round": 6})
    assert outcome.gate_result == "fail"
    assert outcome.late_discovery is None
    assert "GATE-LATE-DISCOVERY-SKIPPED: fix_delta_unavailable" in capsys.readouterr().err


def test_missing_open_findings_evidence_keeps_every_finding_blocking(capsys):
    """Absent prior-open evidence is not "nothing was open": the gate stays closed."""
    finding = _finding("fresh-major")
    relation = _relation([finding])
    relation.pop("open_findings")
    outcome = _decide(
        _audit([finding], relation=relation),
        {"prior_open_findings": None, "fix_delta_hunks": _delta(TOUCHED), "eligible_round": 2},
    )
    assert outcome.gate_result == "fail"
    assert outcome.disposition_audit.remaining_p1_ids == ("fresh-major",)
    assert outcome.late_discovery is None
    assert "GATE-LATE-DISCOVERY-SKIPPED: prior_open_findings_unavailable" in capsys.readouterr().err


def test_context_refuses_a_relation_without_open_findings(capsys):
    finding = _finding("fresh-major")
    relation = _relation([finding])
    relation["open_findings"] = None
    assert LATE.discovery_context(
        audit=_audit([finding], relation=relation), head_sha=HEAD,
        eligible_round=2, fix_delta_hunks=_delta(TOUCHED),
    ) is None
    assert "GATE-LATE-DISCOVERY-SKIPPED: prior_open_findings_unavailable" in capsys.readouterr().err


def test_prior_open_set_drops_this_rounds_own_new_findings():
    """``open_findings`` is the next carry set, not "what the last round left".

    It contains this round's own findings too. Keeping those would make every
    finding its own repeat and release nothing, ever.
    """
    fresh = _finding("fresh-major")
    relation = _relation([fresh])
    relation["open_findings"] = [_projected(fresh)]
    context = LATE.discovery_context(
        audit=_audit([fresh], relation=relation), head_sha=HEAD,
        eligible_round=2, fix_delta_hunks=_delta(TOUCHED),
    )
    assert context["prior_open_findings"] == ()

    still_open = _finding("still-open")
    repeated = _relation([still_open], prior_open=[still_open])
    repeated["counts"] = {"new": 0, "repeat": 1, "conflict": 0}
    repeated["items"][0]["relation_to_previous"] = "repeat"
    kept = LATE.discovery_context(
        audit=_audit([still_open], relation=repeated), head_sha=HEAD,
        eligible_round=2, fix_delta_hunks=_delta(TOUCHED),
    )
    assert kept["prior_open_findings"] == (_projected(still_open),)


def test_renamed_id_is_still_a_repeat_when_the_anchor_is_unchanged():
    """An LLM that re-labels a finding must not release it by renaming the id."""
    prior = [_finding("old-id", file=OLD_FILE, line=421)]
    renamed = _finding("new-id", file=OLD_FILE, line=421 + TOLERANCE)
    outcome = _decide(
        _audit([renamed], relation=_relation([renamed], prior_open=prior)),
        _context([renamed], prior_open=prior),
    )
    assert outcome.gate_result == "fail"
    assert outcome.disposition_audit.remaining_p1_ids == ("new-id",)
    assert outcome.late_discovery is None


def test_a_different_finding_on_the_same_file_is_not_a_repeat():
    prior = [_finding("old-id", file=OLD_FILE, line=421, category="security")]
    other = _finding("new-topic", file=OLD_FILE, line=900, category="correctness")
    released, skip = LATE.classify_late_discovery(
        findings=[other], remaining_p1_ids=("new-topic",), prior_open_findings=prior,
        fix_delta_hunks=_delta(TOUCHED), eligible_round=2, round_limit=3,
        line_tolerance=TOLERANCE,
    )
    assert skip is None
    assert released == ({"finding_id": "new-topic", "classification": "late_discovery"},)


def test_remaining_id_without_a_finding_record_keeps_blocking():
    released, skip = LATE.classify_late_discovery(
        findings=[], remaining_p1_ids=("ghost",), prior_open_findings=(),
        fix_delta_hunks=_delta(TOUCHED), eligible_round=2, round_limit=3,
        line_tolerance=TOLERANCE,
    )
    assert (released, skip) == ((), None)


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


def test_fix_delta_reads_verbatim_paths_and_holds_hunkless_files_whole(
    monkeypatch, tmp_path, capsys,
):
    """Quoted paths, binaries, renames, and empty diffs must not go unseen."""
    unicode_path = "scripts/delegate/中文 名字.py"
    name_status = b"\0".join([
        b"M", unicode_path.encode("utf-8"),
        b"M", b"assets/logo.png",
        b"R100", b"old/name.py", b"new/name.py",
        b"A", b"scripts/added.py",
    ]) + b"\0"
    calls = []

    class _Collector:
        def __init__(self, **_kwargs):
            self._caller_dir = str(tmp_path)

        def _init_caller_repo(self):
            return None

        def _fetch_commit_into(self, _caller_dir, _sha):
            return None

    def fake_run_git(argv, *, cwd=None, timeout_s):
        calls.append(argv)
        if "--name-status" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=name_status, stderr=b"")
        if argv[-1] == unicode_path:
            return subprocess.CompletedProcess(
                argv, 0, stdout=b"@@ -40,0 +40,2 @@\n+x\n+y\n", stderr=b"",
            )
        return subprocess.CompletedProcess(argv, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(AGG._NEIGHBOR_EVIDENCE, "_Collector", _Collector)
    monkeypatch.setattr(AGG._NEIGHBOR_EVIDENCE, "_run_git", fake_run_git)
    hunks = AGG._FIX_DELTA.collect_fix_delta_hunks(
        repository="zlxlabs/gate", prev_head=PREV, head_sha=HEAD, token="t",
    )
    assert hunks[unicode_path] == [(40, 0, 40, 2)]
    assert hunks["assets/logo.png"] is None
    assert hunks["old/name.py"] is None and hunks["new/name.py"] is None
    assert hunks["scripts/added.py"] is None
    # core.quotepath=false on every call: git never escapes a path we then match.
    assert calls and all(
        argv[3:5] == ["-c", "core.quotepath=false"] for argv in calls
    ), calls
    assert "-z" in calls[0]


def test_fix_delta_refuses_a_truncated_name_status_payload(monkeypatch, tmp_path, capsys):
    class _Collector:
        def __init__(self, **_kwargs):
            self._caller_dir = str(tmp_path)

        def _init_caller_repo(self):
            return None

        def _fetch_commit_into(self, _caller_dir, _sha):
            return None

    monkeypatch.setattr(AGG._NEIGHBOR_EVIDENCE, "_Collector", _Collector)
    monkeypatch.setattr(
        AGG._NEIGHBOR_EVIDENCE, "_run_git",
        lambda argv, **_kwargs: subprocess.CompletedProcess(argv, 0, stdout=b"M", stderr=b""),
    )
    assert AGG._FIX_DELTA.collect_fix_delta_hunks(
        repository="zlxlabs/gate", prev_head=PREV, head_sha=HEAD, token="t",
    ) is None
    assert "GATE-LATE-DISCOVERY-SKIPPED: git_name_status_unparsable" in capsys.readouterr().err


def test_context_skips_when_history_or_previous_head_is_missing(capsys):
    audit = _audit([_finding("x")], relation=_relation([_finding("x")]))
    assert AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=(), history_status="history_unavailable", token="t",
    ) is None
    assert LATE.discovery_context(
        audit=_audit([_finding("x")]), head_sha=HEAD, eligible_round=2, fix_delta_hunks={},
    ) is None
    err = capsys.readouterr().err
    assert "GATE-LATE-DISCOVERY-SKIPPED: history_history_unavailable" in err
    assert "GATE-LATE-DISCOVERY-SKIPPED: prev_head_unavailable" in err


def test_context_refuses_a_previous_head_that_is_not_the_eligible_prior_round(
    capsys, monkeypatch,
):
    finding = _finding("x")
    audit = _audit([finding], relation=_relation([finding]))
    monkeypatch.setattr(
        AGG._FIX_DELTA, "collect_fix_delta_hunks",
        lambda **_kwargs: pytest.fail("the delta must not be read without a bound prior head"),
    )
    assert AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=(
            {"_eligible_primary_round": True, "run_id": 20, "run_attempt": 1, "head_sha": "3" * 40},
        ),
        history_status="available", token="t",
    ) is None
    # A history row that carries no usable head binds nothing either.
    assert AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=({"_eligible_primary_round": True, "run_id": 20, "run_attempt": 1},),
        history_status="available", token="t",
    ) is None
    # The bound prior head being this head is a rerun, not a new round.
    rerun = _audit([finding], relation=_relation([finding], previous_head=HEAD))
    assert AGG._late_discovery_context(
        audit=rerun, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=(
            {"_eligible_primary_round": True, "run_id": 20, "run_attempt": 1, "head_sha": HEAD},
        ),
        history_status="available", token="t",
    ) is None
    err = capsys.readouterr().err
    assert "GATE-LATE-DISCOVERY-SKIPPED: prev_head_not_prior_eligible_round" in err
    assert "GATE-LATE-DISCOVERY-SKIPPED: prior_eligible_round_head_unavailable" in err
    assert "GATE-LATE-DISCOVERY-SKIPPED: same_head" in err


def test_context_counts_the_round_from_prior_canonical_rows(monkeypatch):
    prior = _finding("old")
    audit = _audit([_finding("x")], relation=_relation([_finding("x")], prior_open=[prior]))
    monkeypatch.setattr(AGG._FIX_DELTA, "collect_fix_delta_hunks", lambda **_kwargs: _delta(TOUCHED))
    context = AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=(
            {"_eligible_primary_round": True, "run_id": 10, "run_attempt": 1, "head_sha": "3" * 40},
            {"_eligible_primary_round": True, "run_id": 20, "run_attempt": 1, "head_sha": PREV},
            {"_eligible_primary_round": False, "run_id": 30, "run_attempt": 1, "head_sha": "4" * 40},
        ),
        history_status="available", token="t",
    )
    assert context["eligible_round"] == 3
    assert context["prior_open_findings"] == (_projected(prior),)
    assert context["fix_delta_hunks"] == _delta(TOUCHED)


def test_same_head_rerun_does_not_spend_a_cross_head_round(monkeypatch):
    """Three runs on one commit are one reviewed head, not three rounds."""
    prior = _finding("old")
    audit = _audit([_finding("x")], relation=_relation([_finding("x")], prior_open=[prior]))
    monkeypatch.setattr(AGG._FIX_DELTA, "collect_fix_delta_hunks", lambda **_kwargs: _delta(TOUCHED))
    context = AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=tuple(
            {"_eligible_primary_round": True, "run_id": 10 + index, "run_attempt": 1,
             "head_sha": PREV}
            for index in range(3)
        ),
        history_status="available", token="t",
    )
    assert context["eligible_round"] == 2
    # Well under the internal cap, so a delta regression still blocks instead of
    # being released as round_budget.
    on_delta = _finding("on-delta", file=TOUCHED, line=12)
    released, skip = LATE.classify_late_discovery(
        findings=[on_delta], remaining_p1_ids=("on-delta",),
        prior_open_findings=context["prior_open_findings"],
        fix_delta_hunks=context["fix_delta_hunks"],
        eligible_round=context["eligible_round"], round_limit=3,
        line_tolerance=TOLERANCE,
    )
    assert (released, skip) == ((), None)


def test_malformed_prior_open_entries_close_the_downgrade(capsys):
    """An entry that names nothing could be a still-open repeat: fail closed."""
    finding = _finding("fresh-major")
    malformed = (
        "old-id",
        {"file": OLD_FILE},
        {"id": "", "file": OLD_FILE, "category": ""},
        {"id": "", "file": "", "category": "correctness"},
    )
    for entry in malformed:
        relation = _relation([finding])
        relation["open_findings"] = [entry]
        assert LATE.discovery_context(
            audit=_audit([finding], relation=relation), head_sha=HEAD,
            eligible_round=2, fix_delta_hunks=_delta(TOUCHED),
        ) is None
        released, skip = LATE.classify_late_discovery(
            findings=[finding], remaining_p1_ids=("fresh-major",),
            prior_open_findings=(entry,), fix_delta_hunks=_delta(TOUCHED),
            eligible_round=2, round_limit=3, line_tolerance=TOLERANCE,
        )
        assert (released, skip) == ((), "prior_open_findings_unavailable")
    assert capsys.readouterr().err.count(
        "GATE-LATE-DISCOVERY-SKIPPED: prior_open_findings_unavailable"
    ) == len(malformed)

    # An id-less entry with a real anchor is usable evidence, not malformed.
    anchored = {"file": OLD_FILE, "category": "correctness", "line": 421}
    accepted = LATE.discovery_context(
        audit=_audit([finding], relation={**_relation([finding]), "open_findings": [anchored]}),
        head_sha=HEAD, eligible_round=2, fix_delta_hunks=_delta(TOUCHED),
    )
    assert accepted["prior_open_findings"] == (anchored,)


def test_decide_leaves_the_canonical_audit_untouched():
    """The reviewer's bytes are read-only: only the disposition copy moves."""
    fresh = _finding("scope-glob", file="scripts/delegate/scanned_root.py", line=99)
    blocking = _finding("still-open")
    audit = _audit([fresh, blocking], relation=_relation([fresh, blocking], prior_open=[blocking]))
    before = copy.deepcopy(audit)
    outcome = _decide(audit, _context([fresh, blocking], prior_open=[blocking]))
    assert _released(outcome) == {"scope-glob": "late_discovery"}
    assert outcome.disposition_audit.remaining_p1_ids == ("still-open",)
    assert audit == before

    green = _audit([fresh], relation=_relation([fresh]))
    green_before = copy.deepcopy(green)
    green_outcome = _decide(green, _context([fresh]))
    assert (green_outcome.gate_result, green_outcome.reason_code) == (
        "pass", "late_discovery_nonblocking",
    )
    assert green_outcome.disposition_audit.remaining_p1_ids == ()
    assert green == green_before


# --- synthetic replay of the #9555 eight-round loop --------------------------
#
# Each tuple is one canonical round: (run_id, head, findings that round raised).
# R1 finds a real regression on the file the round touched. R2 and R3 keep
# finding new things on code nobody touched that round. R6 is where the real
# loop started: an old scope glob and a stale offline reference, both on files
# the round did not change. The internal cap is 3, so the loop ends there.
#
# The replay carries each round's actually-unclosed findings into the next
# round's open_findings, so the repeat test sees the same evidence production
# sees instead of a hand-picked list.

_SCOPE = "correctness-recursive-scope-glob-misses-root-files"
_STALE = "correctness-stale-remote-tracking-drift"
_REGRESSION = "correctness-handoff-regression"
_STALE_FILE = "scripts/verify/offline_reference.py"


_ROUNDS = (
    (101, "a" * 40, (_finding(_REGRESSION, file=TOUCHED, line=12),)),
    (102, "b" * 40, (_finding("round-2-untouched"),)),
    (103, "c" * 40, (_finding("round-3-untouched"),)),
    (104, "d" * 40, (_finding(_SCOPE), _finding(_STALE, file=_STALE_FILE, line=88))),
    (105, "e" * 40, (_finding(_SCOPE),)),
    (106, "f" * 40, (_finding(_SCOPE), _finding(_STALE, file=_STALE_FILE, line=88))),
    (107, "1" * 40, (_finding(_SCOPE),)),
    (108, "2" * 40, (_finding(_SCOPE), _finding(_STALE, file=_STALE_FILE, line=88))),
)


def _replay_round(index, *, carry=()):
    """Evaluate one round with the carry the previous round actually left."""
    run_id, head, findings = _ROUNDS[index]
    previous = _ROUNDS[index - 1] if index else None
    relation = _relation(
        findings, previous_head=previous[1] if previous else None, prior_open=carry,
    )
    if previous is None:
        relation.pop("previous_head_sha")
    audit = _audit(list(findings), relation=relation)
    audit.update(head_sha=head, run_id=run_id)
    context = None if index == 0 else {
        "prior_open_findings": carry,
        "fix_delta_hunks": {},
        "eligible_round": index + 1,
    }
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


def _replay_all():
    outcomes = []
    carry = ()
    for index, (_run_id, _head, findings) in enumerate(_ROUNDS):
        outcome = _replay_round(index, carry=carry)
        outcomes.append(outcome)
        still_open = set(outcome.disposition_audit.remaining_p1_ids)
        carry = tuple(finding for finding in findings if finding["id"] in still_open)
    return outcomes


def test_pr_9555_replay_stops_by_round_three_and_stays_stopped():
    outcomes = _replay_all()
    first = outcomes[0]
    assert first.gate_result == "fail"
    assert first.disposition_audit.remaining_p1_ids == (_REGRESSION,)
    assert first.convergence_shadow == {
        "history_status": "available", "eligible_rounds": 1, "limit": 3,
        "terminal_decision": "collecting", "eligible_this_round": True,
    }
    assert first.primary_verdict == "fail"

    second = outcomes[1]
    assert (second.gate_result, second.reason_code) == ("pass", "late_discovery_nonblocking")
    assert _released(second) == {"round-2-untouched": "late_discovery"}

    third = outcomes[2]
    assert third.gate_result == "pass"
    assert third.convergence_shadow["eligible_rounds"] == 3
    assert third.convergence_shadow["terminal_decision"] == "arbitration_required"

    fourth = outcomes[3]
    assert fourth.gate_result == "pass"
    assert _released(fourth) == {_SCOPE: "late_discovery", _STALE: "late_discovery"}

    for index in range(3, len(_ROUNDS)):
        outcome = outcomes[index]
        assert outcome.gate_result == "pass", index
        assert outcome.reason_code == "late_discovery_nonblocking"
        assert set(_released(outcome)) <= {_SCOPE, _STALE}
        assert all(value == "late_discovery" for value in _released(outcome).values())


def test_pr_9555_round_six_records_both_stale_findings_as_late_discovery():
    outcome = _replay_all()[5]
    assert outcome.gate_result == "pass"
    assert outcome.reason_code == "late_discovery_nonblocking"
    assert _released(outcome) == {_SCOPE: "late_discovery", _STALE: "late_discovery"}
    rendered = AGG.render_summary(outcome)
    for finding_id in (_SCOPE, _STALE):
        assert finding_id in rendered
    assert "未改动老代码上新发现" in rendered


def test_pr_9555_round_six_keeps_blocking_when_the_finding_lands_on_the_delta():
    """The same stale finding blocks when this round's diff actually touched it."""
    run_id, head, findings = _ROUNDS[5]
    previous = _ROUNDS[4]
    prior = [_finding(_SCOPE)]
    moved = [_finding(_SCOPE, file=TOUCHED, line=12), _finding(_STALE, file=_STALE_FILE, line=88)]
    audit = _audit(moved, relation=_relation(moved, previous_head=previous[1], prior_open=prior))
    audit.update(head_sha=head, run_id=run_id)
    outcome = _decide(
        audit, _context(moved, prior_open=prior, touched=(TOUCHED,), eligible_round=6),
        prior_runs=tuple(row[0] for row in _ROUNDS[:5]),
    )
    assert _SCOPE in outcome.disposition_audit.remaining_p1_ids
    assert outcome.gate_result == "fail"
    assert _released(outcome) == {_STALE: "late_discovery"}


def test_cross_head_limits_are_the_real_brake():
    assert {tier: CONV.pr_round_limit(tier) for tier in ("personal", "internal", "saas")} == {
        "personal": 2, "internal": 3, "saas": 6,
    }
