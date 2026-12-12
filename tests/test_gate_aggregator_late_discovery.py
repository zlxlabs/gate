"""Shadow-only late-discovery classification (never changes gate verdicts).

From round 2 (counted by distinct eligible heads, so same-head reruns never
increment the count), each remaining P1 is classified into one of four shadow
buckets — ``repeat``, ``fix_delta``, ``redline``, ``late_discovery`` — and
written only to the status panel / summary and ``gate_terminal``. Gate
verdicts, reason codes, ``remaining_p1_ids``, and ``convergence.py`` tier
limits are never altered.
"""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
from pathlib import Path

import pytest

from test_gate_aggregator import (
    AGG, CONV, IDENTITY, PR_AUTHOR_REST_FIXTURE, _base_kwargs,
    _valid_scoped_primary_record,
)

LATE = AGG._LATE_DISCOVERY
FIX_DELTA = AGG._FIX_DELTA

PREV = "1" * 40
HEAD = "2" * 40
OLD_FILE = "scripts/delegate/old_scope.py"
TOUCHED = "scripts/delegate/delegate_resume_handoff.py"
TOLERANCE = CONV.NEIGHBOR_LINE_TOLERANCE


def _finding(
    finding_id, *, file=OLD_FILE, line=421, severity="major", category="correctness",
):
    return {
        "id": finding_id, "severity": severity, "trigger_kind": "inferred",
        "file": file, "line": line, "category": category,
        "issue": f"issue-{finding_id}", "acceptance": f"accept-{finding_id}",
    }


def _projected(finding):
    return {
        "id": finding["id"], "file": finding["file"], "line": finding["line"],
        "severity": finding["severity"], "category": finding["category"],
        "issue": finding.get("issue", "x"), "acceptance": finding.get("acceptance", "y"),
    }


def _relation(findings, *, previous_head=PREV, prior_open=()):
    items = [
        {**_projected(finding), "relation_to_previous": "new"}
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


def _audit(findings, *, tier="internal", relation=None):
    audit = _valid_scoped_primary_record(
        verdict="fail", tier=tier, head_sha=HEAD,
        result={"findings": findings},
    )
    if relation is not None:
        audit["finding_relation"] = relation
    return audit


def _delta(*touched):
    """Hunk touching new lines 10..14 of each named file."""
    return {path: [(10, 5, 10, 5)] for path in touched}


def _ready_context(*, prior_open=(), hunks=None, touched=(TOUCHED,), eligible_round=2):
    return {
        "status": "ready",
        "prior_open_findings": tuple(prior_open),
        "fix_delta_hunks": _delta(*touched) if hunks is None else hunks,
        "eligible_round": eligible_round,
    }


def _evaluate(audit, context=None, *, prior_runs=()):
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


def _shadow_map(outcome):
    shadow = outcome.late_discovery_shadow or {}
    return {item["finding_id"]: item["classification"] for item in shadow.get("items", [])}


def _git(repo: Path, *args: str) -> str:
    completed = subprocess.run(
        [
            "git", "-C", str(repo),
            "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            *args,
        ],
        check=True, capture_output=True, text=True,
    )
    return completed.stdout.strip()


# --- 1. Shadow-only contract: ZERO change to verdicts, limits, or audit -----


def test_shadow_never_alters_verdict_remaining_ids_or_canonical_audit():
    """Lock: identical inputs with/without shadow produce field-identical verdicts."""
    findings = [
        _finding("stale-1", file=OLD_FILE, line=421),
        _finding("stale-2", file="scripts/delegate/other.py", line=88),
    ]
    audit = _audit(findings, relation=_relation(findings))
    audit_snapshot = copy.deepcopy(audit)

    baseline = _evaluate(audit, None, prior_runs=(101,))
    shadowed = _evaluate(audit, _ready_context(eligible_round=2), prior_runs=(101,))

    assert shadowed.late_discovery_shadow == {
        "status": "classified",
        "eligible_round": 2,
        "items": [
            {"finding_id": "stale-1", "classification": "late_discovery"},
            {"finding_id": "stale-2", "classification": "late_discovery"},
        ],
        "counts": {"repeat": 0, "fix_delta": 0, "redline": 0, "late_discovery": 2},
    }
    assert baseline.late_discovery_shadow is None
    for field_name in (
        "ok", "gate_result", "classification", "reason_code",
        "notes", "problems", "primary_verdict", "convergence_shadow",
        "convergence_envelope", "arbiter_release",
    ):
        assert getattr(shadowed, field_name) == getattr(baseline, field_name), field_name
    assert shadowed.disposition_audit.remaining_p1_ids == baseline.disposition_audit.remaining_p1_ids
    assert shadowed.disposition_audit.remaining_p1_ids == ("stale-1", "stale-2")
    assert (shadowed.gate_result, shadowed.classification, shadowed.reason_code) == (
        "fail", "code_fail", "primary_findings",
    )
    assert audit == audit_snapshot


def test_reason_domain_and_convergence_limits_remain_unchanged():
    assert LATE.SHADOW_CLASSIFICATIONS == ("repeat", "fix_delta", "redline", "late_discovery")
    assert "late_discovery_nonblocking" not in AGG.TERMINAL_REASON_DOMAIN
    assert "round_budget_nonblocking" not in AGG.TERMINAL_REASON_DOMAIN
    assert CONV._PR_ROUND_LIMIT_BY_TIER == {"personal": 5, "internal": 8, "saas": 12}


# --- 2. Four shadow classifications & precedence ----------------------------


def test_classifies_all_four_buckets_without_changing_verdict():
    findings = [
        _finding("still-open", file=OLD_FILE, line=421),
        _finding("renamed-repeat", file=OLD_FILE, line=100 + TOLERANCE),
        _finding("delta-reg", file=TOUCHED, line=12),
        _finding("sec-issue", file=TOUCHED, line=12, category="security"),
        _finding("test-issue", file=OLD_FILE, line=300, category="test_integrity"),
        _finding("hard-blocker", file=OLD_FILE, line=310, severity="blocker"),
        _finding("untouched-major", file=OLD_FILE, line=500),
    ]
    prior = [
        _finding("still-open", file=OLD_FILE, line=421),
        _finding("prior-other-id", file=OLD_FILE, line=100),
    ]
    audit = _audit(findings, relation=_relation(findings, prior_open=prior))
    outcome = _evaluate(audit, _ready_context(prior_open=prior, eligible_round=2))

    assert (outcome.gate_result, outcome.classification, outcome.reason_code) == (
        "fail", "code_fail", "primary_findings",
    )
    assert set(outcome.disposition_audit.remaining_p1_ids) == {f["id"] for f in findings}
    assert _shadow_map(outcome) == {
        "still-open": "repeat",
        "renamed-repeat": "repeat",
        "delta-reg": "fix_delta",
        "sec-issue": "redline",
        "test-issue": "redline",
        "hard-blocker": "redline",
        "untouched-major": "late_discovery",
    }
    assert outcome.late_discovery_shadow["counts"] == {
        "repeat": 2, "fix_delta": 1, "redline": 3, "late_discovery": 1,
    }


def test_new_file_and_lineless_finding_on_touched_file_classify_as_fix_delta():
    hunks = {"scripts/new.py": None, TOUCHED: []}
    findings = [
        _finding("created", file="scripts/new.py", line=1),
        _finding("no-line", file=TOUCHED, line=None),
    ]
    items, skip = LATE.classify_late_discovery(
        findings=findings,
        remaining_p1_ids=("created", "no-line"),
        prior_open_findings=(),
        fix_delta_hunks=hunks,
        eligible_round=2,
        line_tolerance=TOLERANCE,
    )
    assert skip is None
    assert items == (
        {"finding_id": "created", "classification": "fix_delta"},
        {"finding_id": "no-line", "classification": "fix_delta"},
    )


# --- 3. Three advisor/review bug fixes (positive & negative tests each) -----


def test_fix1_literal_pathspecs_isolates_glob_filenames_in_real_git(
    monkeypatch, tmp_path,
):
    """Files containing *, ?, [ must never pull hunks from matching decoy files."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    base_lines = [f"line {idx}\n" for idx in range(1, 81)]
    files = ("a*b.py", "axb.py", "a?b.py", "ayb.py", "a[0].py", "a0.py")
    for name in files:
        (repo / name).write_text("".join(base_lines), encoding="utf-8")
    _git(repo, "add", "--", *files)
    _git(repo, "commit", "-qm", "base")
    prev_sha = _git(repo, "rev-parse", "HEAD")

    # Modify glob-named files near line 2..4, decoy files far away at line 50..70,
    # and add an extra glob-matching file a1b.py (status A -> NOT passed to unified diff).
    edits = {
        "a*b.py": (2, "glob star changed\n"),
        "axb.py": (50, "decoy star changed\n"),
        "a?b.py": (3, "glob qmark changed\n"),
        "ayb.py": (60, "decoy qmark changed\n"),
        "a[0].py": (4, "glob bracket changed\n"),
        "a0.py": (70, "decoy bracket changed\n"),
    }
    for name, (line_no, content) in edits.items():
        lines = list(base_lines)
        lines[line_no - 1] = content
        (repo / name).write_text("".join(lines), encoding="utf-8")
    (repo / "a1b.py").write_text("added glob decoy\n", encoding="utf-8")
    _git(repo, "add", "--", *files, "a1b.py")
    _git(repo, "commit", "-qm", "head")
    head_sha = _git(repo, "rev-parse", "HEAD")

    neighbor = FIX_DELTA._neighbor()
    real_run_git = neighbor._run_git
    recorded_argvs: list[list[str]] = []
    unified_stdouts: list[str] = []

    class _LocalCollector:
        def __init__(self, **_kwargs):
            self._caller_dir = None

        def _init_caller_repo(self):
            work = tmp_path / "collector-copy"
            shutil.copytree(repo, work)
            self._caller_dir = str(work)
            return None

        def _fetch_commit_into(self, _caller_dir, _sha):
            return None

    def spy_run_git(argv, **kwargs):
        recorded_argvs.append(list(argv))
        result = real_run_git(argv, **kwargs)
        if "--unified=0" in argv:
            unified_stdouts.append(result.stdout.decode("utf-8", errors="replace"))
        return result

    monkeypatch.setattr(neighbor, "_Collector", _LocalCollector)
    monkeypatch.setattr(neighbor, "_run_git", spy_run_git)

    hunks, skip = FIX_DELTA.collect_fix_delta_hunks(
        repository="zlxlabs/gate", prev_head=prev_sha, head_sha=head_sha, token="tok",
    )
    assert skip is None
    assert hunks is not None
    # Every git call carries --literal-pathspecs before diff, and all modified files
    # are diffed in ONE batched --unified=0 call keeping --.
    assert recorded_argvs and all("--literal-pathspecs" in argv for argv in recorded_argvs)
    unified_argvs = [argv for argv in recorded_argvs if "--unified=0" in argv]
    assert len(unified_argvs) == 1
    assert "--" in unified_argvs[0]
    # Because --literal-pathspecs is active, added a1b.py (not in modified paths)
    # is never expanded by glob a*b.py / a?b.py in the batched diff stdout.
    assert len(unified_stdouts) == 1
    assert "diff --git a/a1b.py" not in unified_stdouts[0]
    assert hunks["a1b.py"] is None

    # Positive: each glob-named file gets ONLY its own line hunk, never the decoy's.
    assert hunks["a*b.py"] == [(2, 1, 2, 1)]
    assert hunks["a?b.py"] == [(3, 1, 3, 1)]
    assert hunks["a[0].py"] == [(4, 1, 4, 1)]
    # Positive & negative classification: line 2/3/4 on glob file is fix_delta,
    # whereas line 50/60/70 (changed ONLY in decoy file) is late_discovery!
    findings = [
        _finding("star-own", file="a*b.py", line=2),
        _finding("star-decoy-line", file="a*b.py", line=50),
        _finding("qmark-own", file="a?b.py", line=3),
        _finding("qmark-decoy-line", file="a?b.py", line=60),
        _finding("bracket-own", file="a[0].py", line=4),
        _finding("bracket-decoy-line", file="a[0].py", line=70),
    ]
    items, cskip = LATE.classify_late_discovery(
        findings=findings,
        remaining_p1_ids=tuple(f["id"] for f in findings),
        prior_open_findings=(),
        fix_delta_hunks=hunks,
        eligible_round=2,
        line_tolerance=TOLERANCE,
    )
    assert cskip is None
    assert {i["finding_id"]: i["classification"] for i in items} == {
        "star-own": "fix_delta",
        "star-decoy-line": "late_discovery",
        "qmark-own": "fix_delta",
        "qmark-decoy-line": "late_discovery",
        "bracket-own": "fix_delta",
        "bracket-decoy-line": "late_discovery",
    }


def test_fix2_new_side_hunk_coordinates_for_insertion_shift_and_deletion():
    """Current finding line must be matched against hunk NEW side (+start,count)."""
    # Pure insertion: @@ -568,0 +569,19 @@ -> new lines 569..587.
    insertion_hunks = {TOUCHED: [(568, 0, 569, 19)]}
    findings = [
        _finding("inside-insertion", file=TOUCHED, line=575),
        _finding("upper-boundary", file=TOUCHED, line=587 + TOLERANCE),
        _finding("outside-insertion", file=TOUCHED, line=587 + TOLERANCE + 1),
    ]
    items, skip = LATE.classify_late_discovery(
        findings=findings,
        remaining_p1_ids=tuple(f["id"] for f in findings),
        prior_open_findings=(),
        fix_delta_hunks=insertion_hunks,
        eligible_round=2,
        line_tolerance=TOLERANCE,
    )
    assert skip is None
    assert {i["finding_id"]: i["classification"] for i in items} == {
        "inside-insertion": "fix_delta",
        "upper-boundary": "fix_delta",
        "outside-insertion": "late_discovery",
    }

    # Shifted hunk: @@ -100,3 +200,3 @@ -> new side 200..202 is touched, old 100 is not!
    shifted_hunks = {TOUCHED: [(100, 3, 200, 3)]}
    shifted_findings = [
        _finding("on-new-side", file=TOUCHED, line=201),
        _finding("only-on-old-side", file=TOUCHED, line=100),
    ]
    shifted_items, skip2 = LATE.classify_late_discovery(
        findings=shifted_findings,
        remaining_p1_ids=("on-new-side", "only-on-old-side"),
        prior_open_findings=(),
        fix_delta_hunks=shifted_hunks,
        eligible_round=2,
        line_tolerance=TOLERANCE,
    )
    assert skip2 is None
    assert {i["finding_id"]: i["classification"] for i in shifted_items} == {
        "on-new-side": "fix_delta",
        "only-on-old-side": "late_discovery",
    }

    # Pure deletion: @@ -10,5 +9,0 @@ -> new-side gap [9, 10] ± tolerance.
    deletion_hunks = {TOUCHED: [(10, 5, 9, 0)]}
    del_findings = [
        _finding("adjacent-deletion", file=TOUCHED, line=10 + TOLERANCE),
        _finding("far-from-deletion", file=TOUCHED, line=10 + TOLERANCE + 1),
    ]
    del_items, skip3 = LATE.classify_late_discovery(
        findings=del_findings,
        remaining_p1_ids=("adjacent-deletion", "far-from-deletion"),
        prior_open_findings=(),
        fix_delta_hunks=deletion_hunks,
        eligible_round=2,
        line_tolerance=TOLERANCE,
    )
    assert skip3 is None
    assert {i["finding_id"]: i["classification"] for i in del_items} == {
        "adjacent-deletion": "fix_delta",
        "far-from-deletion": "late_discovery",
    }


def test_fix3_lineless_prior_anchor_matches_same_file_and_category_only():
    """Prior anchor with no line number matches same file + category as repeat."""
    prior = (
        {"id": "old-none", "file": OLD_FILE, "line": None, "category": "correctness"},
        {"file": "scripts/delegate/missing_line_key.py", "category": "maintainability"},
    )
    findings = [
        _finding("same-fc-none", file=OLD_FILE, line=421, category="correctness"),
        _finding(
            "same-fc-missing", file="scripts/delegate/missing_line_key.py",
            line=15, category="maintainability",
        ),
        _finding("diff-category", file=OLD_FILE, line=421, category="performance"),
        _finding("diff-file", file="scripts/delegate/other.py", line=421, category="correctness"),
    ]
    items, skip = LATE.classify_late_discovery(
        findings=findings,
        remaining_p1_ids=tuple(f["id"] for f in findings),
        prior_open_findings=prior,
        fix_delta_hunks=_delta(TOUCHED),
        eligible_round=2,
        line_tolerance=TOLERANCE,
    )
    assert skip is None
    assert {i["finding_id"]: i["classification"] for i in items} == {
        "same-fc-none": "repeat",
        "same-fc-missing": "repeat",
        "diff-category": "late_discovery",
        "diff-file": "late_discovery",
    }


# --- 4. Distinct-head round counting (same-head reruns not counted) ---------


def test_distinct_head_round_count_ignores_same_head_reruns(monkeypatch):
    prior = _finding("old")
    audit = _audit([_finding("fresh")], relation=_relation([_finding("fresh")], prior_open=[prior]))
    monkeypatch.setattr(FIX_DELTA, "collect_fix_delta_hunks", lambda **_kw: (_delta(TOUCHED), None))

    # Three runs on the same prior head PREV count as 1 prior head -> round 2.
    ctx_reruns = AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=tuple(
            {"_eligible_primary_round": True, "run_id": 10 + i, "run_attempt": 1, "head_sha": PREV}
            for i in range(3)
        ),
        history_status="available", token="tok",
    )
    assert ctx_reruns["status"] == "ready"
    assert ctx_reruns["eligible_round"] == 2

    # Two distinct prior heads across four runs (plus an ineligible row) -> round 3.
    ctx_multi = AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=(
            {"_eligible_primary_round": True, "run_id": 10, "run_attempt": 1, "head_sha": "3" * 40},
            {"_eligible_primary_round": True, "run_id": 11, "run_attempt": 2, "head_sha": "3" * 40},
            {"_eligible_primary_round": True, "run_id": 20, "run_attempt": 1, "head_sha": PREV},
            {"_eligible_primary_round": False, "run_id": 30, "run_attempt": 1, "head_sha": "4" * 40},
        ),
        history_status="available", token="tok",
    )
    assert ctx_multi["status"] == "ready"
    assert ctx_multi["eligible_round"] == 3


# --- 5. All six skip conditions + GATE-LATE-DISCOVERY-SKIPPED log -----------


def test_skip_round_lt_2_logs_and_records_skipped_shadow(capsys):
    finding = _finding("fresh")
    audit = _audit([finding], relation=_relation([finding], previous_head=None))
    ctx = AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=(), history_status="available", token="tok",
    )
    assert ctx == {"status": "skipped", "skip_reason": "round_lt_2", "eligible_round": 1}
    assert "GATE-LATE-DISCOVERY-SKIPPED: round_lt_2" in capsys.readouterr().err

    outcome = _evaluate(audit, ctx)
    assert outcome.late_discovery_shadow == ctx
    assert outcome.gate_result == "fail"
    # No duplicate log from evaluate() when context was already skipped.
    assert capsys.readouterr().err == ""

    # Direct evaluate() with eligible_round=1 also logs and skips.
    direct = _evaluate(audit, _ready_context(eligible_round=1))
    assert direct.late_discovery_shadow == {
        "status": "skipped", "skip_reason": "round_lt_2", "eligible_round": 1,
    }
    assert "GATE-LATE-DISCOVERY-SKIPPED: round_lt_2" in capsys.readouterr().err


def test_skip_history_and_head_mismatches_log_exact_reasons(capsys, monkeypatch):
    finding = _finding("fresh")
    audit = _audit([finding], relation=_relation([finding]))
    monkeypatch.setattr(
        FIX_DELTA, "collect_fix_delta_hunks",
        lambda **_kw: pytest.fail("delta must not be fetched when history/head check fails"),
    )

    no_hist = AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=(), history_status="history_unavailable", token="tok",
    )
    assert no_hist == {"status": "skipped", "skip_reason": "history_unavailable", "eligible_round": None}

    bad_prior = AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=({"_eligible_primary_round": True, "run_id": 20, "run_attempt": 1},),
        history_status="available", token="tok",
    )
    assert bad_prior == {
        "status": "skipped", "skip_reason": "eligible_history_malformed", "eligible_round": None,
    }

    wrong_head = AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=({"_eligible_primary_round": True, "run_id": 20, "run_attempt": 1, "head_sha": "3" * 40},),
        history_status="available", token="tok",
    )
    assert wrong_head["skip_reason"] == "prev_head_not_prior_eligible_round"

    rerun_audit = _audit([finding], relation=_relation([finding], previous_head=HEAD))
    same_head = AGG._late_discovery_context(
        audit=rerun_audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=({"_eligible_primary_round": True, "run_id": 20, "run_attempt": 1, "head_sha": HEAD},),
        history_status="available", token="tok",
    )
    assert same_head["skip_reason"] == "same_head"

    err = capsys.readouterr().err
    for marker in (
        "GATE-LATE-DISCOVERY-SKIPPED: history_unavailable",
        "GATE-LATE-DISCOVERY-SKIPPED: eligible_history_malformed",
        "GATE-LATE-DISCOVERY-SKIPPED: prev_head_not_prior_eligible_round",
        "GATE-LATE-DISCOVERY-SKIPPED: same_head",
    ):
        assert marker in err


def test_malformed_eligible_history_skips_instead_of_undercounting(capsys, monkeypatch):
    """Any eligible row with missing/malformed head skips the round; valid rows classify."""
    finding = _finding("fresh", file="scripts/delegate/other.py", line=99)
    audit = _audit([finding], relation=_relation([finding]))
    monkeypatch.setattr(FIX_DELTA, "collect_fix_delta_hunks", lambda **_kw: (_delta(TOUCHED), None))

    # Positive: all eligible rows valid (ineligible row without head_sha is ignored).
    valid_rows = (
        {"_eligible_primary_round": True, "run_id": 10, "run_attempt": 1, "head_sha": "3" * 40},
        {"_eligible_primary_round": True, "run_id": 20, "run_attempt": 1, "head_sha": PREV},
        {"_eligible_primary_round": False, "run_id": 30, "run_attempt": 1},
    )
    ready_ctx = AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=valid_rows, history_status="available", token="tok",
    )
    assert ready_ctx["status"] == "ready"
    assert ready_ctx["eligible_round"] == 3
    valid_outcome = _evaluate(audit, ready_ctx, prior_runs=(10, 20))
    assert valid_outcome.late_discovery_shadow["status"] == "classified"
    assert _shadow_map(valid_outcome) == {"fresh": "late_discovery"}

    # Negative: one valid eligible row plus one eligible row with malformed head_sha
    # must skip with eligible_history_malformed (never undercount or classify partially).
    bad_rows_variants = (
        {"_eligible_primary_round": True, "run_id": 15, "run_attempt": 1},
        {"_eligible_primary_round": True, "run_id": 15, "run_attempt": 1, "head_sha": "not-a-sha"},
        {"_eligible_primary_round": True, "run_id": 15, "run_attempt": 1, "head_sha": ["1" * 40]},
        {"_eligible_primary_round": True, "run_id": "bad", "run_attempt": 1, "head_sha": "4" * 40},
    )
    baseline = _evaluate(audit, None, prior_runs=(10, 20))
    for malformed_row in bad_rows_variants:
        capsys.readouterr()
        mixed_rows = (
            {"_eligible_primary_round": True, "run_id": 20, "run_attempt": 1, "head_sha": PREV},
            malformed_row,
        )
        ctx = AGG._late_discovery_context(
            audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
            prior_rows=mixed_rows, history_status="available", token="tok",
        )
        assert ctx == {
            "status": "skipped", "skip_reason": "eligible_history_malformed", "eligible_round": None,
        }
        assert "GATE-LATE-DISCOVERY-SKIPPED: eligible_history_malformed" in capsys.readouterr().err
        outcome = _evaluate(audit, ctx, prior_runs=(10, 20))
        assert outcome.late_discovery_shadow == ctx
        assert (outcome.gate_result, outcome.classification, outcome.reason_code) == (
            baseline.gate_result, baseline.classification, baseline.reason_code,
        )
        assert outcome.disposition_audit.remaining_p1_ids == baseline.disposition_audit.remaining_p1_ids
        envelope = AGG.build_terminal_envelope(
            repository="zlxlabs/gate",
            identity=IDENTITY.__class__(**{**IDENTITY.__dict__, "head_sha": HEAD, "run_id": audit["run_id"]}),
            quality_result="success", primary_result="failure", review_expected=True,
            is_draft=False, runner="self", outcome=outcome,
        )
        row = AGG._terminal_row(
            envelope, repository="zlxlabs/gate",
            repository_id=IDENTITY.repository_id, pr_number=IDENTITY.pr,
        )
        panel = AGG.render_status_panel([row])
        assert "已跳过（原因：`eligible_history_malformed`）" in panel


def test_skip_fix_delta_failures_and_module_isolated_patching(capsys, monkeypatch, tmp_path):
    """Patch FIX_DELTA._neighbor() directly — stays isolated even after module reloads."""
    assert FIX_DELTA.collect_fix_delta_hunks(repository="", prev_head=PREV, head_sha=HEAD, token="t") == (
        None, "repository_or_token_missing",
    )
    assert FIX_DELTA.collect_fix_delta_hunks(repository="zlxlabs/gate", prev_head=HEAD, head_sha=HEAD, token="t") == (
        None, "same_head",
    )
    assert FIX_DELTA.collect_fix_delta_hunks(repository="zlxlabs/gate", prev_head="abc", head_sha=HEAD, token="t") == (
        None, "round_heads_invalid",
    )

    neighbor = FIX_DELTA._neighbor()

    class _FailingCollector:
        def __init__(self, **_kwargs):
            self._caller_dir = None

        def _init_caller_repo(self):
            return "git_fetch_failed"

    monkeypatch.setattr(neighbor, "_Collector", _FailingCollector)
    assert FIX_DELTA.collect_fix_delta_hunks(
        repository="zlxlabs/gate", prev_head=PREV, head_sha=HEAD, token="t",
    ) == (None, "git_fetch_failed")

    class _OkCollector:
        def __init__(self, **_kwargs):
            work = tmp_path / "trunc-work"
            work.mkdir(exist_ok=True)
            self._caller_dir = str(work)

        def _init_caller_repo(self):
            return None

        def _fetch_commit_into(self, _caller_dir, _sha):
            return None

    monkeypatch.setattr(neighbor, "_Collector", _OkCollector)
    for bad_payload in (b"M", b"M\0", b"M\0partial", b"R100\0old.py\0"):
        monkeypatch.setattr(
            neighbor, "_run_git",
            lambda argv, _p=bad_payload, **_kw: subprocess.CompletedProcess(
                argv, 0, stdout=_p, stderr=b"",
            ),
        )
        assert FIX_DELTA.collect_fix_delta_hunks(
            repository="zlxlabs/gate", prev_head=PREV, head_sha=HEAD, token="t",
        ) == (None, "git_name_status_unparsable")

    # End-to-end context propagates the exact skip reason without double-printing.
    finding = _finding("fresh")
    audit = _audit([finding], relation=_relation([finding]))
    capsys.readouterr()
    ctx = AGG._late_discovery_context(
        audit=audit, repository="zlxlabs/gate", head_sha=HEAD,
        prior_rows=({"_eligible_primary_round": True, "run_id": 10, "run_attempt": 1, "head_sha": PREV},),
        history_status="available", token="t",
    )
    assert ctx == {
        "status": "skipped", "skip_reason": "git_name_status_unparsable", "eligible_round": 2,
    }
    assert capsys.readouterr().err.count("GATE-LATE-DISCOVERY-SKIPPED: git_name_status_unparsable") == 1


def test_fix_delta_reads_unicode_paths_and_holds_hunkless_files_whole(
    monkeypatch, tmp_path,
):
    unicode_path = "scripts/delegate/中文 名字.py"
    tricky_path = "scripts/foo b/bar.py"
    name_status = b"\0".join([
        b"M", unicode_path.encode("utf-8"),
        b"M", tricky_path.encode("utf-8"),
        b"M", b"assets/logo.png",
        b"R100", b"old/name.py", b"new/name.py",
        b"A", b"scripts/added.py",
    ]) + b"\0"
    calls: list[list[str]] = []
    neighbor = FIX_DELTA._neighbor()

    class _Collector:
        def __init__(self, **_kwargs):
            work = tmp_path / "verbatim-work"
            work.mkdir(exist_ok=True)
            self._caller_dir = str(work)

        def _init_caller_repo(self):
            return None

        def _fetch_commit_into(self, _caller_dir, _sha):
            return None

    batched_diff = (
        f"diff --git a/{unicode_path} b/{unicode_path}\n"
        "@@ -40,0 +40,2 @@\n+x\n+y\n"
        f"diff --git a/{tricky_path} b/{tricky_path}\n"
        "@@ -5 +5 @@\n-old\n+new\n"
        "diff --git a/assets/logo.png b/assets/logo.png\n"
        "Binary files a/assets/logo.png and b/assets/logo.png differ\n"
    ).encode("utf-8")

    def fake_run_git(argv, *, cwd=None, timeout_s):
        calls.append(list(argv))
        if "--name-status" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=name_status, stderr=b"")
        return subprocess.CompletedProcess(argv, 0, stdout=batched_diff, stderr=b"")

    monkeypatch.setattr(neighbor, "_Collector", _Collector)
    monkeypatch.setattr(neighbor, "_run_git", fake_run_git)
    hunks, skip = FIX_DELTA.collect_fix_delta_hunks(
        repository="zlxlabs/gate", prev_head=PREV, head_sha=HEAD, token="t",
    )
    assert skip is None
    assert len(calls) == 2
    assert calls[1][-4:] == ["--", unicode_path, tricky_path, "assets/logo.png"]
    assert hunks[unicode_path] == [(40, 0, 40, 2)]
    assert hunks[tricky_path] == [(5, 1, 5, 1)]
    assert hunks["assets/logo.png"] is None
    assert hunks["old/name.py"] is None and hunks["new/name.py"] is None
    assert hunks["scripts/added.py"] is None
    assert calls and all(
        argv[3:6] == ["-c", "core.quotepath=false", "--literal-pathspecs"] for argv in calls
    ), calls


def test_fix_delta_quoted_header_skips_round_instead_of_whole_file(
    monkeypatch, capsys, tmp_path,
):
    """A git C-quoted section header skips the round, never one whole file."""
    repo = tmp_path / "quoted-repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    base_lines = "".join(f"line {idx}\n" for idx in range(1, 41))
    quoted_path = 'x"y.py'
    (repo / "plain.py").write_text(base_lines, encoding="utf-8")
    (repo / quoted_path).write_text(base_lines, encoding="utf-8")
    (repo / "logo.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0d" + b"\x00" * 32)
    _git(repo, "add", "--", "plain.py", quoted_path, "logo.bin")
    _git(repo, "commit", "-qm", "base")
    prev_sha = _git(repo, "rev-parse", "HEAD")

    plain_lines = base_lines.splitlines(keepends=True)
    plain_lines[1] = "line 2 changed\n"
    (repo / "plain.py").write_text("".join(plain_lines), encoding="utf-8")
    (repo / "logo.bin").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\x0d" + b"\x01" * 32)
    _git(repo, "add", "--", "plain.py", "logo.bin")
    _git(repo, "commit", "-qm", "text plus binary only")
    mid_sha = _git(repo, "rev-parse", "HEAD")

    quoted_lines = base_lines.splitlines(keepends=True)
    quoted_lines[2] = "line 3 changed\n"
    (repo / quoted_path).write_text("".join(quoted_lines), encoding="utf-8")
    _git(repo, "add", "--", quoted_path)
    _git(repo, "commit", "-qm", "quoted name only")
    head_sha = _git(repo, "rev-parse", "HEAD")

    neighbor = FIX_DELTA._neighbor()
    real_run_git = neighbor._run_git
    unified_stdouts: list[bytes] = []

    class _LocalCollector:
        def __init__(self, **_kwargs):
            self._caller_dir = None

        def _init_caller_repo(self):
            work = tmp_path / "quoted-copy"
            shutil.copytree(repo, work, dirs_exist_ok=True)
            self._caller_dir = str(work)
            return None

        def _fetch_commit_into(self, _caller_dir, _sha):
            return None

    def spy_run_git(argv, **kwargs):
        result = real_run_git(argv, **kwargs)
        if "--unified=0" in argv:
            unified_stdouts.append(result.stdout)
        return result

    monkeypatch.setattr(neighbor, "_Collector", _LocalCollector)
    monkeypatch.setattr(neighbor, "_run_git", spy_run_git)

    # Positive: a plain text file keeps its own hunk, a binary file stays whole.
    hunks, skip = FIX_DELTA.collect_fix_delta_hunks(
        repository="zlxlabs/gate", prev_head=prev_sha, head_sha=mid_sha, token="tok",
    )
    assert skip is None
    assert hunks == {"plain.py": [(2, 1, 2, 1)], "logo.bin": None}

    # Negative: git really does C-quote that header, so the round must be skipped
    # (with a greppable reason) rather than holding the whole file as touched.
    capsys.readouterr()
    assert FIX_DELTA.collect_fix_delta_hunks(
        repository="zlxlabs/gate", prev_head=mid_sha, head_sha=head_sha, token="tok",
    ) == (None, "fix_delta_header_unparsable")
    assert b'diff --git "a/x\\"y.py" "b/x\\"y.py"' in unified_stdouts[-1]
    assert capsys.readouterr().err.count(
        "GATE-LATE-DISCOVERY-SKIPPED: fix_delta_header_unparsable",
    ) == 1


def test_fix_delta_control_char_content_never_fabricates_sections(
    monkeypatch, tmp_path,
):
    """Content holding \\x0c / \\u2028 must not split payload lines into fake headers."""
    repo = tmp_path / "control-char-repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "other.py").write_text("other\n", encoding="utf-8")
    (repo / "decoy.py").write_text("a\nb\nc\n", encoding="utf-8")
    _git(repo, "add", "--", "other.py", "decoy.py")
    _git(repo, "commit", "-qm", "base")
    prev_sha = _git(repo, "rev-parse", "HEAD")

    payload = (
        "a\n"
        "\x0cdiff --git a/decoy.py b/decoy.py\n"
        "\x0c@@ -99,0 +99,5 @@\n"
        "\u2028diff --git a/other.py b/other.py\n"
        "c\n"
    )
    (repo / "decoy.py").write_text(payload, encoding="utf-8")
    _git(repo, "add", "--", "decoy.py")
    _git(repo, "commit", "-qm", "control characters in content")
    head_sha = _git(repo, "rev-parse", "HEAD")

    neighbor = FIX_DELTA._neighbor()
    real_run_git = neighbor._run_git

    class _LocalCollector:
        def __init__(self, **_kwargs):
            self._caller_dir = None

        def _init_caller_repo(self):
            work = tmp_path / "control-char-copy"
            shutil.copytree(repo, work, dirs_exist_ok=True)
            self._caller_dir = str(work)
            return None

        def _fetch_commit_into(self, _caller_dir, _sha):
            return None

    monkeypatch.setattr(neighbor, "_Collector", _LocalCollector)
    monkeypatch.setattr(neighbor, "_run_git", real_run_git)

    hunks, skip = FIX_DELTA.collect_fix_delta_hunks(
        repository="zlxlabs/gate", prev_head=prev_sha, head_sha=head_sha, token="tok",
    )
    assert skip is None
    assert hunks == {"decoy.py": [(2, 1, 2, 3)]}
    assert "other.py" not in hunks


def test_unhashable_shadow_fields_never_crash_history_or_classification():
    """Unhashable classification/status/category/relation values never raise TypeError."""
    base = {
        "schema_version": 1, "kind": "gate_terminal", "repository": "zlxlabs/gate",
        "repository_id": IDENTITY.repository_id, "pr_number": IDENTITY.pr,
        "run_id": 1, "run_attempt": 1, "head_sha": HEAD, "gate_result": "fail",
        "classification": "code_fail", "reason_code": "primary_findings",
        "primary_result": "failure", "audit": {"available": True},
        "convergence_shadow": {
            "history_status": "available", "eligible_rounds": 2, "limit": 8,
            "terminal_decision": "collecting", "eligible_this_round": True,
        },
    }
    for bad_cls in ({}, [], None):
        malformed_record = {
            **base,
            "late_discovery_shadow": {
                "status": "classified",
                "eligible_round": 2,
                "items": [{"finding_id": "f1", "classification": bad_cls}],
            },
        }
        row = AGG._terminal_row(
            malformed_record, repository="zlxlabs/gate",
            repository_id=IDENTITY.repository_id, pr_number=IDENTITY.pr,
        )
        assert "late_discovery_shadow" not in row
        assert (row["gate_result"], row["classification"], row["reason_code"]) == (
            "fail", "code_fail", "primary_findings",
        )
        # Direct panel render with unprojected unhashable classification also does not crash.
        raw_row = {
            **row,
            "late_discovery_shadow": malformed_record["late_discovery_shadow"],
        }
        assert "f1" in AGG.render_status_panel([raw_row])

    # Unhashable status / finding_id in project_shadow_record returns None cleanly.
    assert LATE.project_shadow_record({"status": {}, "skip_reason": "x"}) is None
    assert LATE.project_shadow_record({
        "status": "classified", "eligible_round": 2,
        "items": [{"finding_id": [], "classification": "repeat"}],
    }) is None

    # Unhashable relation_to_previous in prior_open_findings returns skip cleanly.
    f1 = _finding("f1")
    for bad_rel in ({}, []):
        rel = _relation([f1])
        rel["open_findings"] = [_projected(f1)]
        rel["items"][0]["relation_to_previous"] = bad_rel
        assert LATE.prior_open_findings(rel, [f1]) == (None, "same_id_ambiguity")

    # Unhashable category in classify_late_discovery never raises TypeError.
    weird = _finding("weird", file=OLD_FILE, line=99, category=["security"])
    items, skip = LATE.classify_late_discovery(
        findings=[weird], remaining_p1_ids=("weird",),
        prior_open_findings=(), fix_delta_hunks=_delta(TOUCHED),
        eligible_round=2, line_tolerance=TOLERANCE,
    )
    assert skip is None
    assert items == ({"finding_id": "weird", "classification": "late_discovery"},)


def test_skip_malformed_and_missing_prior_open_entries(capsys):
    finding = _finding("fresh")
    # Missing open_findings -> prior_open_findings_unavailable
    no_open = _relation([finding])
    no_open.pop("open_findings")
    ctx_missing = LATE.discovery_context(
        audit=_audit([finding], relation=no_open), head_sha=HEAD,
        eligible_round=2, fix_delta_hunks=_delta(TOUCHED),
    )
    assert ctx_missing == {
        "status": "skipped", "skip_reason": "prior_open_findings_unavailable", "eligible_round": 2,
    }

    # Malformed entries -> prior_open_findings_malformed
    for bad in (
        "raw-string",
        {"file": OLD_FILE},
        {"id": "", "file": OLD_FILE, "category": ""},
        {"id": "ok-id", "line": True},
        {"id": "ok-id", "file": 123},
    ):
        relation = _relation([finding])
        relation["open_findings"] = [bad]
        ctx = LATE.discovery_context(
            audit=_audit([finding], relation=relation), head_sha=HEAD,
            eligible_round=2, fix_delta_hunks=_delta(TOUCHED),
        )
        assert ctx == {
            "status": "skipped", "skip_reason": "prior_open_findings_malformed", "eligible_round": 2,
        }
        items, skip = LATE.classify_late_discovery(
            findings=[finding], remaining_p1_ids=("fresh",),
            prior_open_findings=(bad,), fix_delta_hunks=_delta(TOUCHED),
            eligible_round=2, line_tolerance=TOLERANCE,
        )
        assert (items, skip) == ((), "prior_open_findings_malformed")

    err = capsys.readouterr().err
    assert "GATE-LATE-DISCOVERY-SKIPPED: prior_open_findings_unavailable" in err
    assert err.count("GATE-LATE-DISCOVERY-SKIPPED: prior_open_findings_malformed") == 5


def test_skip_same_id_ambiguity_including_real_producer_overwrite(capsys):
    """Producer overwriting prior anchor by ID alongside another finding skips."""
    # Real build_finding_relation repro: prior f1 at old_scope.py:421 is overwritten
    # by current f1 at touched.py:12, while current f2 sits on old_scope.py:421!
    prior_f1 = _finding("f1", file=OLD_FILE, line=421)
    curr_f1 = _finding("f1", file=TOUCHED, line=12)
    curr_f2 = _finding("f2", file=OLD_FILE, line=421)
    built = AGG.build_finding_relation(
        [curr_f1, curr_f2], {"available": True, "findings": [prior_f1]},
    )
    built["history_status"] = "available"
    built["previous_head_sha"] = PREV

    ctx = LATE.discovery_context(
        audit=_audit([curr_f1, curr_f2], relation=built),
        head_sha=HEAD, eligible_round=2, fix_delta_hunks=_delta(TOUCHED),
    )
    assert ctx == {
        "status": "skipped", "skip_reason": "same_id_ambiguity", "eligible_round": 2,
    }
    assert "GATE-LATE-DISCOVERY-SKIPPED: same_id_ambiguity" in capsys.readouterr().err

    # Duplicate IDs in current findings or open_findings also skip as same_id_ambiguity.
    dup_rel = _relation([curr_f1])
    dup_rel["open_findings"] = [_projected(prior_f1), _projected(prior_f1)]
    ctx_dup = LATE.discovery_context(
        audit=_audit([curr_f1], relation=dup_rel),
        head_sha=HEAD, eligible_round=2, fix_delta_hunks=_delta(TOUCHED),
    )
    assert ctx_dup["skip_reason"] == "same_id_ambiguity"

    items, dup_skip = LATE.classify_late_discovery(
        findings=[curr_f1, _finding("f1", file=OLD_FILE, line=50)],
        remaining_p1_ids=("f1",),
        prior_open_findings=(),
        fix_delta_hunks=_delta(TOUCHED),
        eligible_round=2, line_tolerance=TOLERANCE,
    )
    assert (items, dup_skip) == ((), "same_id_ambiguity")

    # Anchor mismatch when items marks a shared ID as "new" -> same_id_ambiguity.
    mismatch_rel = _relation([curr_f1], prior_open=[prior_f1])
    ctx_mismatch = LATE.discovery_context(
        audit=_audit([curr_f1], relation=mismatch_rel),
        head_sha=HEAD, eligible_round=2, fix_delta_hunks=_delta(TOUCHED),
    )
    assert ctx_mismatch["skip_reason"] == "same_id_ambiguity"

    # Contrast (positive): real build_finding_relation when prior f1 was fixed and
    # round 2 raises only new finding f2 -> NOT ambiguous, f2 is late_discovery!
    clean_built = AGG.build_finding_relation(
        [_finding("f2", file="scripts/delegate/other.py", line=99)],
        {"available": True, "findings": [prior_f1]},
    )
    clean_built["history_status"] = "available"
    clean_built["previous_head_sha"] = PREV
    clean_ctx = LATE.discovery_context(
        audit=_audit([_finding("f2", file="scripts/delegate/other.py", line=99)], relation=clean_built),
        head_sha=HEAD, eligible_round=2, fix_delta_hunks=_delta(TOUCHED),
    )
    assert clean_ctx["status"] == "ready"
    assert len(clean_ctx["prior_open_findings"]) == 1
    assert clean_ctx["prior_open_findings"][0]["id"] == "f1"

    # Pure single same-ID repeat (no other current findings) -> unambiguous repeat!
    repeat_only = AGG.build_finding_relation(
        [prior_f1], {"available": True, "findings": [prior_f1]},
    )
    repeat_only["history_status"] = "available"
    repeat_only["previous_head_sha"] = PREV
    repeat_ctx = LATE.discovery_context(
        audit=_audit([prior_f1], relation=repeat_only),
        head_sha=HEAD, eligible_round=2, fix_delta_hunks=_delta(TOUCHED),
    )
    assert repeat_ctx["status"] == "ready"
    outcome = _evaluate(_audit([prior_f1], relation=repeat_only), repeat_ctx)
    assert _shadow_map(outcome) == {"f1": "repeat"}


# --- 6. Panel, summary, terminal envelope, and main() wiring ----------------


def test_panel_and_summary_render_shadow_section_and_preserve_existing_shadow_line():
    findings = [
        _finding("r1", file=OLD_FILE, line=421),
        _finding("d1", file=TOUCHED, line=12),
        _finding("s1", file=OLD_FILE, line=50, category="security"),
        _finding("l1", file="scripts/delegate/other.py", line=99),
    ]
    prior = [_finding("r1", file=OLD_FILE, line=421)]
    audit = _audit(findings, relation=_relation(findings, prior_open=prior))
    outcome = _evaluate(audit, _ready_context(prior_open=prior, eligible_round=3), prior_runs=(101, 102))

    summary = AGG.render_summary(outcome)
    assert "PR 累计主审轮（影子）：" in summary
    assert "影子" in summary and "不影响本次结论" in summary
    assert "`3`" in summary
    for fid, cls in (("r1", "repeat"), ("d1", "fix_delta"), ("s1", "redline"), ("l1", "late_discovery")):
        assert f"`{fid}`：`{cls}`" in summary

    envelope = AGG.build_terminal_envelope(
        repository="zlxlabs/gate",
        identity=IDENTITY.__class__(**{**IDENTITY.__dict__, "head_sha": HEAD, "run_id": audit["run_id"]}),
        quality_result="success", primary_result="failure", review_expected=True,
        is_draft=False, runner="self", outcome=outcome,
    )
    assert envelope["classification"] == "code_fail"
    assert envelope["reason_code"] == "primary_findings"
    assert envelope["late_discovery_shadow"]["status"] == "classified"
    assert envelope["late_discovery_shadow"]["eligible_round"] == 3

    row = AGG._terminal_row(
        envelope, repository="zlxlabs/gate",
        repository_id=IDENTITY.repository_id, pr_number=IDENTITY.pr,
    )
    panel = AGG.render_status_panel([row])
    assert "PR 累计主审轮（影子）：`3/8 · collecting`" in panel
    assert "#### 后续轮次发现分类（影子，不影响本次结论）" in panel
    assert "按去重 head 计数，同 head 重跑不计数）：`3`" in panel
    for fid, cls in (("r1", "repeat"), ("d1", "fix_delta"), ("s1", "redline"), ("l1", "late_discovery")):
        assert f"`{fid}`：`{cls}`" in panel


def test_panel_renders_skipped_shadow_reason_and_terminal_row_filters_malformed():
    base = {
        "schema_version": 1, "kind": "gate_terminal", "repository": "zlxlabs/gate",
        "repository_id": IDENTITY.repository_id, "pr_number": IDENTITY.pr,
        "run_id": 1, "run_attempt": 1, "head_sha": HEAD, "gate_result": "fail",
        "classification": "code_fail", "reason_code": "primary_findings",
        "primary_result": "failure", "audit": {"available": True},
        "convergence_shadow": {
            "history_status": "available", "eligible_rounds": 1, "limit": 8,
            "terminal_decision": "collecting", "eligible_this_round": True,
        },
    }
    skipped_record = {
        **base,
        "late_discovery_shadow": {
            "status": "skipped", "skip_reason": "same_id_ambiguity", "eligible_round": 2,
        },
    }
    row = AGG._terminal_row(
        skipped_record, repository="zlxlabs/gate",
        repository_id=IDENTITY.repository_id, pr_number=IDENTITY.pr,
    )
    panel = AGG.render_status_panel([row])
    assert "影子" in panel and "不影响本次结论" in panel
    assert "已跳过（原因：`same_id_ambiguity`）" in panel
    assert "PR 累计主审轮（影子）：`1/8 · collecting`" in panel

    # Absent or malformed shadow blocks are dropped cleanly.
    absent = AGG._terminal_row(
        base, repository="zlxlabs/gate",
        repository_id=IDENTITY.repository_id, pr_number=IDENTITY.pr,
    )
    assert "late_discovery_shadow" not in absent
    malformed = AGG._terminal_row(
        {**base, "late_discovery_shadow": {"status": "classified", "eligible_round": 2, "items": [{"finding_id": "x", "classification": "bogus"}]}},
        repository="zlxlabs/gate",
        repository_id=IDENTITY.repository_id, pr_number=IDENTITY.pr,
    )
    assert "late_discovery_shadow" not in malformed


def test_main_wires_shadow_to_terminal_and_summary_without_changing_exit_code(
    monkeypatch, tmp_path,
):
    prior_f = _finding("old-fixed", file=OLD_FILE, line=10)
    curr_f = _finding("late-new", file="scripts/delegate/other.py", line=99)
    relation = AGG.build_finding_relation([curr_f], {"available": True, "findings": [prior_f]})
    relation["history_status"] = "available"
    relation["previous_head_sha"] = PREV
    audit = _audit([curr_f], relation=relation)
    audit["run_id"] = 200
    audit["run_attempt"] = 1

    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(audit), encoding="utf-8")
    summary_path = tmp_path / "summary.md"
    terminal_path = tmp_path / "gate-terminal.json"

    prior_rows = [
        {"_eligible_primary_round": True, "run_id": 101, "run_attempt": 1, "head_sha": PREV},
        {"_eligible_primary_round": True, "run_id": 102, "run_attempt": 1, "head_sha": PREV},
    ]
    monkeypatch.setattr(
        AGG, "_load_pr_convergence_history",
        lambda **_kw: ("available", (101, 102), AGG.HistoryLoad(rows=prior_rows)),
    )
    monkeypatch.setattr(
        AGG, "_fetch_disposition_receipts", lambda **_kw: AGG.DispositionScan(),
    )
    monkeypatch.setattr(
        FIX_DELTA, "collect_fix_delta_hunks", lambda **_kw: (_delta(TOUCHED), None),
    )
    monkeypatch.setenv("GITHUB_TOKEN", "fixture-token")

    rc = AGG.main([
        "--quality-result", "success", "--caller-checks", "passed", "--preflight-result", "success",
        "--primary-result", "failure", "--runner", "self",
        "--is-draft", "false", "--is-fork", "false", "--review-expected", "true",
        "--repository-id", str(IDENTITY.repository_id), "--repository", "zlxlabs/gate",
        "--head-sha", HEAD, "--run-id", "200", "--run-attempt", "1",
        "--pr-number", str(IDENTITY.pr), "--pr-author-json", json.dumps(PR_AUTHOR_REST_FIXTURE["user"]["login"]),
        "--audit-source-attempt", "1", "--audit-artifact-name", "audit-art",
        "--audit-dir", str(audit_dir),
        "--summary-path", str(summary_path),
        "--terminal-path", str(terminal_path),
    ])
    # Must still exit 1 (fail) — shadow NEVER flips fail to pass!
    assert rc == 1
    terminal = json.loads(terminal_path.read_text(encoding="utf-8"))
    assert (terminal["gate_result"], terminal["classification"], terminal["reason_code"]) == (
        "fail", "code_fail", "primary_findings",
    )
    assert terminal["disposition_receipt_consumption"]["remaining_p1_ids"] == ["late-new"]
    assert terminal["late_discovery_shadow"] == {
        "status": "classified",
        "eligible_round": 2,
        "items": [{"finding_id": "late-new", "classification": "late_discovery"}],
        "counts": {"repeat": 0, "fix_delta": 0, "redline": 0, "late_discovery": 1},
    }
    summary = summary_path.read_text(encoding="utf-8")
    assert "#### 后续轮次发现分类（影子，不影响本次结论）" in summary
    assert "`late-new`：`late_discovery`" in summary
