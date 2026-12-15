"""gate#569: an overlapping same-head gate run must not read as stale history.

Real input: zlxlabs/agent-config PR #9771 (fixture beside gate-hub-pr-928.json).
Run 49357038298 (R) and run 49356273605 (Q) both reviewed head 92a51f30. Q's
ledger ``latest`` was published at 18:17:21Z, after R's primary (18:11:48Z)
had annotated against the older run 49341716718 (P). On rerun-gate the
terminal history lists P and Q as prior eligible rounds, so ``max(prior)``
is Q while ``previous_run_id`` is P.
"""
import copy
import json
from pathlib import Path

import pytest

from test_gate_aggregator import AGG, _cli_args

CONV = AGG._CONVERGENCE
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "convergence_history" / "agent-config-pr-9771-same-head-rerun.json"
P, Q, R = 49341716718, 49356273605, 49357038298
STALE_PREFIX = f"previous history stale: previous_run_id={P} latest_prior_run_id={Q}"


def _fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _envelope(envelopes, run_id):
    return next(e for e in envelopes if e["run_id"] == run_id)


def _rerun_gate(tmp_path, monkeypatch, fixture, *, envelopes, audit, with_receipt=True, prior_ids=None,
                primary_result="failure"):
    """Replay gate / gate attempt 2 against the given Silo terminal rows."""
    rows = [
        AGG._terminal_row(record, repository=fixture["repository"], repository_id=fixture["repository_id"],
                          pr_number=fixture["pr_number"])
        for record in envelopes
    ]
    current = fixture["current_run"]
    if prior_ids is None:
        prior_ids = tuple(row["run_id"] for row in rows
                          if row["_eligible_primary_round"] is True and row["run_id"] != current["run_id"])
    identity = AGG.Identity(fixture["repository_id"], audit["head_sha"], current["run_id"], current["run_attempt"],
                            fixture["pr_number"])
    receipts = ()
    if with_receipt:
        scope, missing = AGG._convergence_scope_from_audit(audit, identity)
        assert not missing and scope is not None
        recorded = dict(fixture["recorded_receipt"], epoch=CONV.derive_epoch(scope),
                        audit_digest=CONV.canonical_audit_digest(audit))
        receipts = (CONV.DispositionReceipt(**recorded),)
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir(parents=True)
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(audit, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "fixture-token")
    monkeypatch.setattr(AGG, "_load_pr_convergence_history",
                        lambda **_: ("available", prior_ids, AGG.HistoryLoad(rows=rows)))
    monkeypatch.setattr(AGG, "_fetch_disposition_receipts", lambda **_: AGG.DispositionScan(receipts))
    summary = tmp_path / "summary.md"
    rc = AGG.main(_cli_args(audit_dir, summary, identity=identity, repository=fixture["repository"],
                            primary_result=primary_result, audit_source_attempt=str(current["audit_source_attempt"])))
    return rc, json.loads(summary.with_name("gate-terminal.json").read_bytes()), summary.read_text(encoding="utf-8")


def test_overlapping_same_head_round_passes_on_rerun_once_receipt_is_consumed(tmp_path, monkeypatch):
    fixture = _fixture()
    audit = fixture["current_audit"]
    assert (audit["finding_relation"]["previous_run_id"], audit["finding_relation"]["history_status"]) == (P, "available")
    # Q reviewed the same head and raised the same major finding under the same id;
    # its minor finding has an id this audit never saw and must not block.
    q_items = {item["id"]: item["severity"] for item in _envelope(fixture["terminal_envelopes"], Q)["finding_relation"]["items"]}
    assert q_items["reliability-readiness-launch-exception"] == "major"
    assert "correctness-revert-branch-sha-ambiguity" not in {item["id"] for item in audit["finding_relation"]["items"]}
    envelopes = fixture["terminal_envelopes"]

    rc, terminal, summary = _rerun_gate(tmp_path / "attempt1", monkeypatch, fixture, envelopes=envelopes,
                                        audit=copy.deepcopy(audit), with_receipt=False)
    assert (terminal["gate_result"], terminal["reason_code"], rc) == ("fail", "primary_findings", 1)

    rc, terminal, summary = _rerun_gate(tmp_path / "attempt2", monkeypatch, fixture, envelopes=envelopes,
                                        audit=copy.deepcopy(audit))
    assert (terminal["gate_result"], terminal["reason_code"], rc) == ("pass", "disposition_resolved", 0)
    assert "previous history" not in summary


@pytest.mark.parametrize("case", ["q_only_major", "q_same_id_other_file", "r_downgrades_same_id", "q_other_head",
                                         "q_relation_missing", "q_row_missing", "p_row_missing"])
def test_later_round_that_adds_anything_stays_stale_and_names_both_run_ids(tmp_path, monkeypatch, case):
    fixture = _fixture()
    envelopes = copy.deepcopy(fixture["terminal_envelopes"])
    audit = copy.deepcopy(fixture["current_audit"])
    prior_ids = None
    primary_result = "failure"
    expected = ""
    q = _envelope(envelopes, Q)
    if case == "q_only_major":
        # Q flagged something this audit did not: R never saw it, so R's pass proves nothing about it.
        q["finding_relation"]["items"].append(
            {"id": "reliability-numeric-pr-readiness-unconfirmed", "severity": "major", "relation_to_previous": "new"})
        q["finding_relation"]["counts"]["new"] += 1
        expected = f"{Q}:unaccounted_findings=reliability-numeric-pr-readiness-unconfirmed"
    elif case == "q_same_id_other_file":
        # An id reused for another file is not the finding Q raised; ids are reviewer-chosen slugs.
        q["finding_relation"]["items"][0]["file"] = "tests/ci/test_main_red_responder_coord_lock.py"
        expected = f"{Q}:unaccounted_findings=reliability-readiness-launch-exception"
    elif case == "r_downgrades_same_id":
        # R kept Q's id and file but calls it minor: R never saw Q, so this is not an informed override.
        for finding in (audit["result"]["findings"] + audit["finding_relation"]["items"]
                        + audit["finding_relation"]["open_findings"]):
            if finding["id"] == "reliability-readiness-launch-exception":
                finding.update(severity="minor", gate_action="comment")
        audit["verdict"] = audit["result"]["verdict"] = "pass"
        primary_result = "success"
        expected = f"{Q}:unaccounted_findings=reliability-readiness-launch-exception"
    elif case == "q_other_head":
        q["head_sha"] = _envelope(envelopes, P)["head_sha"]
        expected = f"{Q}:head_mismatch"
    elif case == "q_relation_missing":
        del q["finding_relation"]
        expected = f"{Q}:relation_unavailable"
    elif case == "q_row_missing":
        # prior ids without a backing row (the shape the loader-level tests use) must stay fail-closed.
        envelopes = [e for e in envelopes if e["run_id"] != Q]
        prior_ids = (P, Q)
        expected = f"{Q}:terminal_row_missing"
    else:
        # The round the primary annotated against is gone from the terminal history.
        envelopes = [e for e in envelopes if e["run_id"] != P]

    rc, terminal, summary = _rerun_gate(tmp_path, monkeypatch, fixture, envelopes=envelopes, audit=audit,
                                        prior_ids=prior_ids, primary_result=primary_result)
    assert (terminal["gate_result"], terminal["reason_code"], rc) == ("unavailable", "previous_history_unavailable", 1)
    assert f"- {STALE_PREFIX}" in summary
    if expected:
        assert f"unaccounted_rounds={expected} convergence_history_status=available" in summary


def test_unknown_history_problem_names_unknown_with_prior_run_ids(tmp_path, monkeypatch):
    fixture = _fixture()
    audit = copy.deepcopy(fixture["current_audit"])
    audit["finding_relation"].update(history_status="unknown", history_detail="silo-ledger-latest-absent")
    del audit["finding_relation"]["previous_run_id"]
    all_rounds = fixture["terminal_envelopes"]

    rc, terminal, summary = _rerun_gate(tmp_path / "history_missing", monkeypatch, fixture,
                                        envelopes=all_rounds, audit=copy.deepcopy(audit))
    assert (terminal["gate_result"], terminal["reason_code"], rc) == ("unavailable", "previous_history_unavailable", 1)
    assert (f"- previous history unknown: history_detail=silo-ledger-latest-absent convergence_history_status=available "
            f"prior_run_ids={P},{Q}") in summary

    # A provably empty first round is not missing history.
    rc, terminal, summary = _rerun_gate(tmp_path / "first_round", monkeypatch, fixture,
                                        envelopes=[e for e in all_rounds if e["run_id"] == R], audit=copy.deepcopy(audit))
    assert (terminal["gate_result"], terminal["reason_code"], rc) == ("pass", "disposition_resolved", 0)
    assert "previous history" not in summary
