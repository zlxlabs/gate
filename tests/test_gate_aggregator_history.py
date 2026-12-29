from test_gate_aggregator import _cli_args
from test_gate_aggregator import (
    AGG,
    CONV,
    IDENTITY,
    Path,
    _CANARY_REPO_ID,
    _CANARY_RUN_ID,
    _CANARY_TERMINAL_KEY,
    _DIGEST_A,
    _DIGEST_B,
    _TERMINAL_GOLDEN,
    _base_kwargs,
    _canary_terminal_bytes,
    _evaluate_failing_primary,
    _failing_scoped_audit,
    _false_positive_receipt,
    _real_convergence_history_silo_objects,
    _relation_audit,
    _resolved_line,
    _scope_for,
    _terminal_for,
    _valid_primary_record,
    _valid_scoped_primary_record,
    json,
    pytest,
    subprocess,
)

PR9771_FIXTURE = (Path(__file__).resolve().parent / "fixtures" / "convergence_history"
                  / "agent-config-pr-9771-same-head-rerun.json")


def test_terminal_reason_domain_lock():
    assert AGG.TERMINAL_REASON_DOMAIN == (
        "preflight_failed", "preflight_infra",
        "previous_history_unavailable", "primary_pass", "primary_findings", "disposition_resolved", "arbiter_release_resolved", "disposition_scan_incomplete", "review_not_expected", "primary_unavailable", "primary_cancelled",
        "quality_failure", "quality_infra", "quality_cancelled", "quality_skipped", "audit_missing", "audit_invalid",
        "audit_source_mismatch", "job_audit_mismatch", "unexpected_primary_skip",
    )
def test_terminal_publish_barrier_failures(tmp_path, monkeypatch):
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(_valid_primary_record()))
    terminal_path = tmp_path / "gate-terminal.json"
    summary_path = tmp_path / "summary.md"
    summary_path.mkdir()
    with pytest.raises(OSError):
        AGG.main(_cli_args(audit_dir, summary_path, terminal_path=str(terminal_path)))
    assert not terminal_path.exists()
    original_write_text = Path.write_text
    def partial_write_then_fail(path, data, **kwargs):
        if path.name == ".gate-terminal.json.tmp":
            path.write_bytes(data.encode())
            raise OSError("simulated partial terminal write")
        return original_write_text(path, data, **kwargs)
    monkeypatch.setattr(Path, "write_text", partial_write_then_fail)
    with pytest.raises(OSError, match="simulated partial terminal write"):
        AGG.main(_cli_args(audit_dir, tmp_path / "summary.txt", terminal_path=str(terminal_path)))
    assert not terminal_path.exists()
def test_terminal_envelope_bytes_unchanged_by_rendering_work():
    # gate-terminal.json is a cross-job publish boundary. Receipt audit stays
    # present even when no receipt could be recorded.
    outcome = AGG.Outcome(
        ok=True, classification="code_pass", reason_code="primary_pass", gate_result="pass",
        audit_available=True, audit_source_attempt=1, audit_artifact_name="primary-audit-v2-1",
    )
    envelope = AGG.build_terminal_envelope(
        repository="zlxlabs/gate", identity=IDENTITY, quality_result="success",
        primary_result="success", review_expected=True, is_draft=False, runner="self", outcome=outcome,
    )
    assert json.dumps(envelope, ensure_ascii=False, indent=2) + "\n" == _TERMINAL_GOLDEN
@pytest.mark.parametrize("include_null", [False, True], ids=["legacy-missing", "legacy-null"])
def test_terminal_history_keeps_missing_or_null_primary_verdict_unknown(include_null):
    record = json.loads(_canary_terminal_bytes())
    if include_null:
        record["primary_verdict"] = None

    row = AGG._terminal_row(
        record, repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
    )

    assert row["primary_verdict"] is None
@pytest.mark.parametrize("verdict", ["not_expected", "waived"])
def test_terminal_rejects_nonreview_primary_verdicts(verdict):
    outcome = AGG.Outcome(
        ok=False, classification="integration_error", reason_code="audit_invalid",
        gate_result="unavailable", primary_verdict=verdict,
    )
    with pytest.raises(ValueError, match="terminal primary_verdict"):
        _terminal_for(outcome)
def test_terminal_envelope_publishes_shadow_budget_bytes_without_changing_gate_result(tmp_path):
    audit = _valid_scoped_primary_record()
    terminal_path = tmp_path / "gate-terminal.json"
    summary_path = tmp_path / "summary.md"
    outcome = AGG.evaluate(
        **_base_kwargs(
            primary_result="success", audit=audit, scope=_scope_for(audit), audit_digest=_DIGEST_A,
        ),
        prior_eligible_run_ids=(101, 102, 103, 104),
        convergence_history_status="available",
    )
    assert AGG._finish(
        outcome, str(summary_path), terminal_path=str(terminal_path),
        repository="zlxlabs/gate", identity=IDENTITY,
        quality_result="success", primary_result="success", review_expected=True,
        is_draft=False, runner="self", primary_audit=audit,
    ) == 0
    published = json.loads(terminal_path.read_bytes())
    assert published["gate_result"] == "pass"
    assert published["convergence_shadow"] == {
        "history_status": "available",
        "eligible_rounds": 5,
        "limit": 5,
        "terminal_decision": "arbitration_required",
        "eligible_this_round": True,
    }
    summary = summary_path.read_text()
    assert "5/5" in summary and "arbitration_required" in summary
    row = AGG._terminal_row(
        published, repository="zlxlabs/gate", repository_id=IDENTITY.repository_id,
        pr_number=IDENTITY.pr,
    )
    panel = AGG.render_status_panel([row])
    assert "5/5 · arbitration_required" in panel
@pytest.mark.parametrize("reason,valid", [("future_preflight_code", True), ("", False), (None, False), ("bad-code", False), ("Upper", False)])
def test_terminal_history_reason_forward_compatibility(reason, valid):
    record = {
        "schema_version": 1, "kind": "gate_terminal", "repository": "zlxlabs/gate",
        "repository_id": 123, "pr_number": 42, "run_id": 9, "run_attempt": 1,
        "head_sha": "a" * 40, "gate_result": "pass", "classification": "code_pass",
        "reason_code": reason,
    }
    if valid:
        assert AGG._terminal_row(record, repository="zlxlabs/gate", repository_id=123, pr_number=42)["reason_code"] == reason
    else:
        with pytest.raises(ValueError):
            AGG._terminal_row(record, repository="zlxlabs/gate", repository_id=123, pr_number=42)


def test_unavailable_shadow_does_not_count_as_review_round():
    record = {
        "schema_version": 1, "kind": "gate_terminal", "repository": "zlxlabs/gate",
        "repository_id": 123, "pr_number": 42, "run_id": 9, "run_attempt": 2,
        "head_sha": "a" * 40, "gate_result": "unavailable", "classification": "review_unavailable",
        "reason_code": "previous_history_unavailable", "primary_result": "success",
        "audit": {"available": True}, "convergence_shadow": {
            "eligible_this_round": True, "history_status": "available", "terminal_decision": "collecting",
            "eligible_rounds": 1, "limit": 5,
        },
    }
    row = AGG._terminal_row(record, repository="zlxlabs/gate", repository_id=123, pr_number=42)
    assert row["_eligible_primary_round"] is False


def test_contaminated_fail_shadow_does_not_count_as_review_round():
    record = {
        "schema_version": 1, "kind": "gate_terminal", "repository": "zlxlabs/gate",
        "repository_id": 123, "pr_number": 42, "run_id": 9, "run_attempt": 2,
        "head_sha": "a" * 40, "gate_result": "fail", "classification": "code_fail",
        "reason_code": "primary_fail", "primary_result": "skipped",
        "audit": {"available": False}, "convergence_shadow": {
            "eligible_this_round": True, "history_status": "available", "terminal_decision": "collecting",
            "eligible_rounds": 1, "limit": 5,
        },
    }
    row = AGG._terminal_row(record, repository="zlxlabs/gate", repository_id=123, pr_number=42)
    assert row["_eligible_primary_round"] is False


def test_history_loader_skips_other_pr_and_bad_records_individually():
    valid = {
        "schema_version": 1, "kind": "gate_terminal", "repository": "zlxlabs/gate",
        "repository_id": 123, "pr_number": 42, "run_id": 9, "run_attempt": 1,
        "head_sha": "a" * 40, "gate_result": "pass", "classification": "code_pass",
        "reason_code": "primary_pass",
    }
    other_pr = dict(valid, pr_number=77, run_id=8)
    bad_schema = dict(valid, schema_version=True, run_id=7)
    result = AGG.HistoryLoad()
    for name, record in (("valid", valid), ("other", other_pr), ("bad", bad_schema)):
        AGG._consume_silo_terminal_json(
            result, name=name, raw=json.dumps(record).encode(),
            repository="zlxlabs/gate", repository_id=123, pr_number=42,
        )
    assert [row["run_id"] for row in result.rows] == [9]
    assert [entry["name"] for entry in result.skipped_records] == ["other", "bad"]
    assert result.incomplete_reasons == ["silo object bad: ValueError: gate terminal artifact has an unsupported schema"]
def test_cross_head_shadow_cap_records_arbitration_without_changing_gate_result():
    audit = _valid_scoped_primary_record(
        verdict="fail",
        tier="personal",
        result={"findings": [{
            "id": "p1", "severity": "major", "trigger_kind": "inferred",
            "file": "src/lock.py", "line": 12, "category": "correctness",
        }]},
    )
    kwargs = _base_kwargs(primary_result="failure", audit=audit, scope=_scope_for(audit), audit_digest=_DIGEST_A)
    before = AGG.evaluate(**kwargs)
    after = AGG.evaluate(
        **kwargs,
        prior_eligible_run_ids=(101, 102, 103),
        convergence_history_status="available",
    )
    assert (after.ok, after.classification, after.reason_code, after.gate_result) == (
        before.ok, before.classification, before.reason_code, before.gate_result,
    ) == (False, "code_fail", "primary_findings", "fail")
    assert after.convergence_shadow == {
        "history_status": "available",
        "eligible_rounds": 4,
        "limit": 5,
        "terminal_decision": "collecting",
        "eligible_this_round": True,
    }
def test_cross_head_shadow_cap_marks_arbitration_for_current_p1_round():
    audit = _valid_scoped_primary_record(
        verdict="fail",
        tier="personal",
        result={"findings": [{
            "id": "p1", "severity": "major", "trigger_kind": "inferred",
            "file": "src/lock.py", "line": 12, "category": "correctness",
        }]},
    )
    outcome = AGG.evaluate(
        **_base_kwargs(primary_result="failure", audit=audit, scope=_scope_for(audit), audit_digest=_DIGEST_A),
        prior_eligible_run_ids=(101, 102, 103, 104),
        convergence_history_status="available",
    )
    assert outcome.gate_result == "fail"
    assert outcome.convergence_shadow["eligible_rounds"] == 5
    assert outcome.convergence_shadow["terminal_decision"] == "arbitration_required"
def test_cross_head_shadow_rerun_same_run_attempt_is_idempotent():
    audit = _valid_scoped_primary_record(
        verdict="fail", tier="personal",
        result={"findings": [{
            "id": "p1", "severity": "major", "trigger_kind": "inferred",
            "file": "src/lock.py", "line": 12, "category": "correctness",
        }]},
    )
    outcome = AGG.evaluate(
        **_base_kwargs(primary_result="failure", audit=audit, scope=_scope_for(audit), audit_digest=_DIGEST_A),
        prior_eligible_run_ids=(101, IDENTITY.run_id),
        convergence_history_status="available",
    )
    assert outcome.convergence_shadow["eligible_rounds"] == 2
    assert outcome.convergence_shadow["eligible_this_round"] is True
def test_terminal_projects_structured_audit_from_record_dispositions_objects():
    audit = _failing_scoped_audit()
    scope = _scope_for(audit)
    receipt = _false_positive_receipt(scope)
    outcome = _evaluate_failing_primary(audit, waiver_receipts=(receipt,))
    block = _terminal_for(outcome)["disposition_receipt_consumption"]
    assert block["recorded"][0]["finding_id"] == "p1"
    assert block["recorded"][0]["disposition_claim"] == "false-positive"
    assert block["recorded"][0]["evidence_pointer"] == "tests/test_regression.py::test_regression"
    assert block["recorded"][0]["counterevidence_command"] == "pytest -q tests/test_regression.py"
    assert block["recorded"][0]["counterevidence_output"] == "1 passed"
    assert block["resolved"][0]["disposition"] == "false-positive"
    assert block["resolved"][0]["evidence_pointer"] == "tests/test_regression.py::test_regression"
    assert block["consumed_count"] == 1
    assert block["remaining_p1_ids"] == []
    assert outcome.recorded_disposition_claims == [_resolved_line(receipt)]
    assert "receipt claim" not in json.dumps(block)
def test_terminal_structured_block_does_not_parse_g4_display_strings():
    audit = _failing_scoped_audit()
    scope = _scope_for(audit)
    receipt = _false_positive_receipt(scope, finding_id="p1")
    g4 = _resolved_line(receipt)
    consumption = CONV.DispositionAudit(
        primary_p1_ids=(),
        recorded_receipts=(receipt,),
        rejected_receipts=(),
        recorded_finding_ids=("p1",),
    )
    outcome = AGG.Outcome(
        ok=False, classification="code_fail", reason_code="primary_findings", gate_result="fail",
        recorded_disposition_claims=[g4],
        disposition_audit=consumption,
    )
    block = _terminal_for(outcome, primary_result="success")["disposition_receipt_consumption"]
    assert block["resolved"][0]["evidence_pointer"] == "tests/test_regression.py::test_regression"
    assert block["recorded"][0]["finding_id"] == "p1"
    assert isinstance(block["recorded"][0], dict)
    assert block["recorded"][0]["triggering_actor"] == "octocat"
    assert g4 != block["recorded"][0]
def test_terminal_stable_audit_separates_human_id_and_finding_key():
    audit = _failing_scoped_audit()
    scope = _scope_for(audit)
    stable_key = CONV.canonical_finding_key(audit["result"]["findings"][0])
    receipt = _false_positive_receipt(
        scope, finding_id="p1", finding_key=stable_key,
    )
    outcome = _evaluate_failing_primary(audit, waiver_receipts=(receipt,))
    claims = _terminal_for(outcome)["disposition_receipt_consumption"]["recorded"]
    assert claims[0]["finding_id"] == "p1"
    assert claims[0]["finding_key"] == stable_key
def test_terminal_empty_audit_when_evaluate_sees_no_receipts():
    audit = _failing_scoped_audit()
    outcome = _evaluate_failing_primary(audit, waiver_receipts=())
    block = _terminal_for(outcome)["disposition_receipt_consumption"]
    assert {**block, "remaining_p1_ids": []} == AGG.empty_disposition_receipt_audit()
    assert block["remaining_p1_ids"] == ["p1"]
    assert outcome.disposition_audit is not None
    assert outcome.disposition_audit.recorded_receipts == ()
def test_terminal_rejected_receipts_project_reason_counts_without_fail_closed():
    audit = _failing_scoped_audit()
    scope = _scope_for(audit)
    mismatched = _false_positive_receipt(scope, audit_digest=_DIGEST_B)
    unknown = _false_positive_receipt(scope, finding_id="other-finding")
    outcome = _evaluate_failing_primary(audit, waiver_receipts=(mismatched, unknown))
    block = _terminal_for(outcome)["disposition_receipt_consumption"]
    assert block["resolved"] == []
    assert block["consumed_count"] == 0
    assert block["rejected_count"] == 2
    assert block["rejected_reasons"] == {
        "audit_digest_mismatch": 1,
        "finding_not_current_p1": 1,
    }
    assert block["fail_closed"] is False
    assert outcome.recorded_disposition_claims == []
def test_convergence_history_without_silo_configuration_is_greppable(monkeypatch, capsys):
    monkeypatch.setattr(AGG, "_silo_configured", lambda: False)
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
    )
    assert (status, run_ids) == ("history_unavailable", ())
    assert history.incomplete_reasons == ["Silo terminal history unavailable: not configured"]
    assert "GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=silo_not_configured" in capsys.readouterr().out
@pytest.mark.parametrize(
    "error",
    [RuntimeError("Silo list denied"), subprocess.TimeoutExpired(["silo_store.py", "list"], 15)],
    ids=["listing-error", "listing-timeout"],
)
def test_convergence_history_silo_failure_is_greppable_and_unavailable(monkeypatch, capsys, error):
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(AGG, "_pr_target_run_ids", _targeted(501))

    def fail_listing(**kwargs):
        raise error

    monkeypatch.setattr(AGG, "_fetch_silo_terminal_history", fail_listing)
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
    )
    assert (status, run_ids) == ("history_unavailable", ())
    assert history.incomplete_reasons == [f"Silo terminal history unavailable: {type(error).__name__}"]
    assert f"GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason={type(error).__name__}" in capsys.readouterr().out
def test_convergence_history_empty_silo_with_prior_producer_is_unavailable(monkeypatch, capsys):
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(AGG, "_pr_target_run_ids", _targeted(_CANARY_RUN_ID))
    monkeypatch.setattr(AGG, "_fetch_silo_terminal_history", lambda **kwargs: AGG.HistoryLoad())
    calls = []

    def run_metadata(*, token, url):
        calls.append(url)
        return {"id": _CANARY_RUN_ID, "event": "pull_request", "status": "completed",
                "conclusion": "failure", "run_attempt": 1}

    monkeypatch.setattr(AGG, "_github_json", run_metadata)
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
    )
    assert calls == [f"https://api.github.com/repos/zlxlabs/gate/actions/runs/{_CANARY_RUN_ID}"]
    assert (status, run_ids) == ("history_unavailable", ())
    assert history.incomplete_reasons == [f"Silo terminal missing for run {_CANARY_RUN_ID} attempt 1"]
    assert "GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=missing_silo_terminal" in capsys.readouterr().out
def test_convergence_history_malformed_silo_terminal_is_unavailable(monkeypatch, capsys):
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(AGG, "_pr_target_run_ids", _targeted(_CANARY_RUN_ID))

    def fake_silo_cli(argv, timeout_s):
        if argv[0] == "list":
            return subprocess.CompletedProcess(argv, 0, stdout=f"{_CANARY_TERMINAL_KEY}\n", stderr="")
        Path(argv[argv.index("--dest") + 1]).write_bytes(b"{")
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    monkeypatch.setattr(AGG, "_silo_cli", fake_silo_cli)
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
    )
    assert (status, run_ids) == ("history_unavailable", ())
    assert history.incomplete_reasons
    assert "GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=incomplete_terminal_history" in capsys.readouterr().out
@pytest.mark.parametrize("current_attempt", [None, 1])
def test_convergence_history_empty_first_run_is_available_zero(monkeypatch, current_attempt):
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(AGG, "_pr_target_run_ids", _targeted(501))
    monkeypatch.setattr(AGG, "_fetch_silo_terminal_history", lambda **kwargs: AGG.HistoryLoad())
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42, current_run_id=501,
        current_run_attempt=current_attempt,
    )
    assert (status, run_ids, history.rows, history.incomplete_reasons) == ("available", (), [], [])


@pytest.mark.parametrize(
    "current_attempt,silo_attempts,draft_skipped,proved_attempt,expected_status",
    [
        (2, (), False, 1, "history_unavailable"),
        (2, (1,), False, None, "available"),
        (2, (), True, 1, "available"),
        (3, (2,), False, 1, "history_unavailable"),
        (3, (1,), False, 2, "history_unavailable"),
    ],
    ids=["missing-first", "silo-first", "draft-first", "later-row-hides-gap", "missing-second"],
)
def test_convergence_history_checks_prior_attempts_of_current_run(
    monkeypatch, capsys, current_attempt, silo_attempts, draft_skipped, proved_attempt, expected_status,
):
    run_id = _CANARY_RUN_ID
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setattr(AGG, "_pr_target_run_ids", _targeted(run_id))
    rows = [AGG._terminal_row(
        json.loads(_canary_terminal_bytes(run_attempt=attempt)),
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
    ) for attempt in silo_attempts]
    monkeypatch.setattr(AGG, "_fetch_silo_terminal_history", lambda **kwargs: AGG.HistoryLoad(rows=rows))
    requests = []

    def github_json(*, token, url):
        requests.append(url)
        jobs = [{"name": name, "status": "completed", "run_id": run_id, "run_attempt": proved_attempt,
                 "conclusion": "skipped" if draft_skipped or name != "gate / primary" else "success"}
                for name in ("gate / gate (draft)", "gate / primary", "gate / quality")]
        return {"total_count": len(jobs), "jobs": jobs}

    monkeypatch.setattr(AGG, "_github_json", github_json)
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
        current_run_id=run_id, current_run_attempt=current_attempt,
    )
    assert (status, run_ids, history.target_run_ids, history.rows) == (expected_status, (), (run_id,), rows)
    run_url = f"https://api.github.com/repos/zlxlabs/gate/actions/runs/{run_id}"
    assert requests == ([] if proved_attempt is None else [f"{run_url}/attempts/{proved_attempt}/jobs?per_page=100"])
    if expected_status == "history_unavailable":
        assert history.incomplete_reasons == [f"Silo terminal missing for run {run_id} attempt {proved_attempt}"]
        assert "GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=missing_silo_terminal" in capsys.readouterr().out
    else:
        assert history.incomplete_reasons == []


_ABSENT = object()
_RUNS_URL = "https://api.github.com/repos/zlxlabs/gate/actions/runs?event=pull_request&branch=feature%2Fx&per_page=100"


def _targeting(run_attempts):
    """Stand-in for the run listing that reports each run's latest attempt."""
    def target(**kwargs):
        kwargs["run_attempts"].update(run_attempts)
        return list(run_attempts)
    return target


def _targeted(*run_ids):
    """Stand-in for a run listing where every targeted run is on attempt 1."""
    def target(**kwargs):
        kwargs["run_attempts"].update({run_id: 1 for run_id in run_ids})
        return list(run_ids)
    return target


def _draft_proof(requests, *, draft, conclusion="success", detail_attempts=2):
    """GitHub metadata for one run: `detail_attempts` on the run resource and
    Jobs where `draft` (bool, or the set of attempts) names draft skips."""
    skipped = set(draft) if isinstance(draft, (set, frozenset)) else set(range(1, detail_attempts + 1) if draft else ())

    def github_json(*, token, url):
        requests.append(url)
        run_id = int(url.split("/actions/runs/")[1].split("/")[0])
        if "/attempts/" not in url:
            return {"id": run_id, "event": "pull_request", "status": "completed",
                    "conclusion": conclusion, "run_attempt": detail_attempts}
        attempt = int(url.split("/attempts/")[1].split("/")[0])
        jobs = [{"name": name, "status": "completed", "run_id": run_id, "run_attempt": attempt,
                 "conclusion": "skipped" if attempt in skipped or name != "gate / primary" else "success"}
                for name in ("gate / gate (draft)", "gate / primary", "gate / quality")]
        return {"total_count": len(jobs), "jobs": jobs}

    return github_json


def _silo_rows(silo_attempts):
    return [AGG._terminal_row(
        json.loads(_canary_terminal_bytes(run_id=run_id, run_attempt=attempt)),
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
    ) for run_id, attempt in silo_attempts]


def _load_history(monkeypatch, *, run_attempts, silo_attempts, github_json, current_attempt=None):
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    if run_attempts is not None:
        monkeypatch.setattr(AGG, "_pr_target_run_ids", _targeting(run_attempts))
    rows = _silo_rows(silo_attempts)
    monkeypatch.setattr(AGG, "_fetch_silo_terminal_history", lambda **kwargs: AGG.HistoryLoad(rows=rows))
    requests = []
    monkeypatch.setattr(AGG, "_github_json", github_json([]))
    return AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
        current_run_id=_CANARY_RUN_ID, current_run_attempt=current_attempt,
    ), requests


@pytest.mark.parametrize(
    "run_attempts,silo_attempts,draft,current_attempt,expected_status,expected_reason",
    [
        ({_CANARY_RUN_ID: 2}, (), False, None, "history_unavailable", f"run {_CANARY_RUN_ID} attempt 1"),
        ({_CANARY_RUN_ID: 2}, ((_CANARY_RUN_ID, 1),), False, None, "available", None),
        ({_CANARY_RUN_ID: 2}, (), True, None, "available", None),
        ({_CANARY_RUN_ID: 2, 502: 2}, ((_CANARY_RUN_ID, 1),), False, None, "history_unavailable", "run 502 attempt 1"),
        ({_CANARY_RUN_ID: 2, 502: 2}, ((_CANARY_RUN_ID, 1), (502, 2)), False, None, "history_unavailable", "run 502 attempt 1"),
        ({_CANARY_RUN_ID: 2, 502: 2}, ((_CANARY_RUN_ID, 1), (502, 1), (502, 2)), False, None, "available", None),
        ({_CANARY_RUN_ID: 2, 502: 2}, ((_CANARY_RUN_ID, 1), (502, 2)), True, None, "available", None),
        ({_CANARY_RUN_ID: 3}, ((_CANARY_RUN_ID, 1),), False, 2, "history_unavailable", f"run {_CANARY_RUN_ID} attempt 2"),
    ],
    ids=[
        "current-rerun-without-attempt-arg", "current-rerun-attempt-one-in-silo", "current-rerun-draft-first",
        "prior-run-without-silo-records", "prior-run-only-latest-in-silo", "all-attempts-in-silo",
        "prior-gap-proven-draft", "listing-attempt-above-passed-attempt",
    ],
)
def test_convergence_history_requires_every_attempt_reported_by_run_listing(
    monkeypatch, capsys, run_attempts, silo_attempts, draft, current_attempt, expected_status, expected_reason,
):
    # The run listing reports each run's latest attempt. Every earlier attempt
    # already executed, so each owes a Silo terminal or a draft-skip proof,
    # whether or not the caller passed current_run_attempt.
    (status, run_ids, history), _ = _load_history(
        monkeypatch, run_attempts=run_attempts, silo_attempts=silo_attempts,
        github_json=lambda requests: _draft_proof(requests, draft=draft), current_attempt=current_attempt,
    )
    targets = (_CANARY_RUN_ID,) + ((502,) if 502 in run_attempts else ())
    prior = tuple(row["run_id"] for row in history.rows if row["run_id"] == 502) if expected_status == "available" else ()
    assert (status, run_ids, history.target_run_ids, history.rows) == (expected_status, prior, targets, _silo_rows(silo_attempts))
    if expected_status == "history_unavailable":
        assert history.incomplete_reasons == [f"Silo terminal missing for {expected_reason}"]
        assert "GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=missing_silo_terminal" in capsys.readouterr().out
    else:
        assert history.incomplete_reasons == []


@pytest.mark.parametrize(
    "conclusion,draft,listed_attempts,silo_attempts,expected_status,expected_reason",
    [
        ("success", True, 2, ((502, 2),), "available", None),
        ("failure", True, 2, ((502, 2),), "available", None),
        ("failure", False, 2, ((502, 2),), "history_unavailable", "run 502 attempt 1"),
        ("success", {1}, 1, (), "history_unavailable", "run 502 attempt 1"),
    ],
    ids=[
        "prior-gap-draft-run-success", "prior-gap-draft-run-failure",
        "prior-gap-not-draft-run-failure", "no-silo-detail-reports-extra-attempt",
    ],
)
def test_convergence_history_prior_run_proof_depends_on_silo_records(
    monkeypatch, capsys, conclusion, draft, listed_attempts, silo_attempts, expected_status, expected_reason,
):
    # A prior run that already produced a Silo terminal only owes a draft
    # proof for its missing attempts, whatever its overall conclusion. A run
    # with no Silo record must prove every attempt, including one that only
    # the run detail (not the listing) reports.
    requests = []
    (status, run_ids, history), _ = _load_history(
        monkeypatch, run_attempts={_CANARY_RUN_ID: 1, 502: listed_attempts}, silo_attempts=silo_attempts,
        github_json=lambda _: _draft_proof(requests, draft=draft, conclusion=conclusion),
    )
    assert status == expected_status
    assert history.target_run_ids == (_CANARY_RUN_ID, 502)
    if expected_status == "history_unavailable":
        assert run_ids == ()
        assert history.incomplete_reasons == [f"Silo terminal missing for {expected_reason}"]
        assert "GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=missing_silo_terminal" in capsys.readouterr().out
    else:
        assert run_ids == (502,)
        assert history.incomplete_reasons == []
    assert history.rows == _silo_rows(silo_attempts)
    prior_url = f"https://api.github.com/repos/zlxlabs/gate/actions/runs/502"
    if silo_attempts:
        # Only the gap is proven; the run resource is not consulted.
        assert requests == [f"{prior_url}/attempts/1/jobs?per_page=100"]
    else:
        assert requests[0] == prior_url
        assert f"{prior_url}/attempts/2/jobs?per_page=100" in requests


def _listing(requests, runs):
    """Real `_pr_target_run_ids` over a mocked PR + run listing."""
    def github_json(*, token, url):
        requests.append(url)
        if url.endswith("/pulls/42"):
            return {"head": {"ref": "feature/x"}, "base": {"repo": {"id": _CANARY_REPO_ID}}}
        if url == _RUNS_URL:
            return {"total_count": len(runs), "workflow_runs": runs}
        assert "/attempts/" in url, f"unexpected request {url}"
        run_id = int(url.split("/actions/runs/")[1].split("/")[0])
        jobs = [{"name": name, "status": "completed", "run_id": run_id, "run_attempt": 1,
                 "conclusion": "skipped" if name != "gate / primary" else "success"}
                for name in ("gate / primary", "gate / quality")]
        return {"total_count": len(jobs), "jobs": jobs}

    return github_json




@pytest.mark.parametrize(
    "current_attempt,other_run,expected_status,expected_reason",
    [
        (2, None, "history_unavailable", f"Silo terminal missing for run {_CANARY_RUN_ID} attempt 1"),
        (_ABSENT, None, "history_unavailable", "GitHub run targeting unavailable: ValueError"),
        (2, {"id": 9, "workflow_id": 11, "run_attempt": "2"}, "history_unavailable",
         f"Silo terminal missing for run {_CANARY_RUN_ID} attempt 1"),
        (2, {"id": 9, "workflow_id": 11}, "history_unavailable", f"Silo terminal missing for run {_CANARY_RUN_ID} attempt 1"),
        (1, {"id": 9, "workflow_id": 11, "run_attempt": True}, "available", None),
    ],
    ids=[
        "rerun-without-attempt-argument", "current-run-missing-run_attempt",
        "unrelated-run-malformed-run_attempt", "unrelated-run-missing-run_attempt",
        "unrelated-run-bool-run_attempt-first-attempt",
    ],
)
def test_convergence_history_run_listing_attempts_reach_loader(
    monkeypatch, capsys, current_attempt, other_run, expected_status, expected_reason,
):
    # followup_round.py loads history without current_run_attempt; the real
    # run listing is the only source that can reveal the rerun there. A
    # missing run_attempt is never defaulted to 1 for the caller workflow,
    # while runs of other workflows are ignored.
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    requests = []
    monkeypatch.setattr(AGG, "_github_json", _listing(requests, [r for r in (
        {"id": _CANARY_RUN_ID, "workflow_id": 10, **({} if current_attempt is _ABSENT else {"run_attempt": current_attempt})},
        other_run,
    ) if r is not None]))
    monkeypatch.setattr(AGG, "_fetch_silo_terminal_history", lambda **kwargs: AGG.HistoryLoad())
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42, current_run_id=_CANARY_RUN_ID,
        **({} if current_attempt is _ABSENT else {"current_run_attempt": current_attempt}),
    )
    assert (status, run_ids) == (expected_status, ())
    assert history.incomplete_reasons == ([] if expected_reason is None else [expected_reason])
    assert not any("/actions/runs/9" in url for url in requests)
    if expected_status == "history_unavailable" and "attempt" in expected_reason:
        assert requests[-1].endswith(f"/actions/runs/{_CANARY_RUN_ID}/attempts/1/jobs?per_page=100")
    else:
        assert requests == [f"https://api.github.com/repos/zlxlabs/gate/pulls/42", _RUNS_URL]


@pytest.mark.parametrize("bad_attempt", [_ABSENT, None, 0, -1, True, "2", 1.0],
                         ids=["absent", "null", "zero", "negative", "bool", "string", "float"])
def test_pr_target_run_ids_rejects_invalid_run_attempt_of_target_workflow(bad_attempt):
    with pytest.raises(ValueError, match="run_attempt"):
        def fake_github_json(*, token, url):
            if "/pulls/42" in url:
                return {"head": {"ref": "main"}}
            run = {"id": 7, "workflow_id": 10, **({} if bad_attempt is _ABSENT else {"run_attempt": bad_attempt})}
            # The unrelated workflow (11) carries the same defect and is ignored.
            return {"total_count": 2, "workflow_runs": [run, {**run, "id": 3, "workflow_id": 11}]}

        original = AGG._github_json
        AGG._github_json = fake_github_json
        try:
            AGG._pr_target_run_ids(token="tok", repository="zlxlabs/gate", pr_number=42, current_run_id=7)
        finally:
            AGG._github_json = original


def test_pr_target_run_ids_conflicting_run_attempt_fails_closed():
    def fake_github_json(*, token, url):
        if "/pulls/42" in url:
            return {"head": {"ref": "main"}}
        return {"total_count": 3, "workflow_runs": [
            {"id": 7, "workflow_id": 10, "run_attempt": 1}, {"id": 7, "workflow_id": 10, "run_attempt": 2},
            {"id": 3, "workflow_id": 11, "run_attempt": 1}, {"id": 3, "workflow_id": 11, "run_attempt": 2},
        ]}

    original = AGG._github_json
    AGG._github_json = fake_github_json
    try:
        with pytest.raises(ValueError, match="conflicting run_attempt"):
            AGG._pr_target_run_ids(token="tok", repository="zlxlabs/gate", pr_number=42, current_run_id=7)
    finally:
        AGG._github_json = original


def test_pr_target_run_ids_reports_latest_attempt_per_run():
    def fake_github_json(*, token, url):
        if "/pulls/42" in url:
            return {"head": {"ref": "main"}}
        return {"total_count": 4, "workflow_runs": [
            {"id": 8, "workflow_id": 10, "run_attempt": 2}, {"id": 7, "workflow_id": 11, "run_attempt": 3},
            {"id": 7, "workflow_id": 11, "run_attempt": 3}, {"id": 3, "workflow_id": 11, "run_attempt": 1},
        ]}

    original = AGG._github_json
    AGG._github_json = fake_github_json
    try:
        run_attempts = {}
        assert AGG._pr_target_run_ids(
            token="tok", repository="zlxlabs/gate", pr_number=42, current_run_id=7, run_attempts=run_attempts,
        ) == [7, 3]
        assert run_attempts == {7: 3, 3: 1}
    finally:
        AGG._github_json = original


def test_convergence_history_loader_excludes_current_run_from_prior_eligible(monkeypatch):
    # rerun-gate (attempt >= 2) reuses attempt 1's audit, and attempt 1 may
    # already have written its gate_terminal to Silo under the same run_id.
    # That row is the current run, not a prior round, so it must not enter
    # prior_eligible_run_ids (otherwise aggregate compares previous_run_id
    # against the current run itself and reports stale history). The row
    # stays in history.rows for the PR-wide convergence projection.
    rows = [
        {"run_id": 10, "run_attempt": 1, "_eligible_primary_round": True},
        {"run_id": 11, "run_attempt": 1, "_eligible_primary_round": True},
        {"run_id": 12, "run_attempt": 1, "_eligible_primary_round": False},
    ]
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(AGG, "_pr_target_run_ids", _targeted(10, 11, 12))
    monkeypatch.setattr(AGG, "_fetch_silo_terminal_history", lambda **kwargs: AGG.HistoryLoad(rows=list(rows)))
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42, current_run_id=11,
    )
    assert status == "available"
    assert run_ids == (10,)
    assert [row["run_id"] for row in history.rows] == [10, 11, 12]
def test_history_loader_without_token_fails_fast_before_silo_scan(monkeypatch, capsys):
    # gate#290 教训：没有 token 就无法按 PR 定向，无定向的 Silo/GitHub 全仓
    # 下载正是拖垮汇总 job 的路径，必须 fail-fast 而不是退回全仓扫描。
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)

    def must_not_run(**kwargs):
        raise AssertionError("untargeted silo scan must not run without a token")

    monkeypatch.setattr(AGG, "_fetch_silo_terminal_history", must_not_run)
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
    )
    assert (status, run_ids) == ("history_unavailable", ())
    assert history.incomplete_reasons == ["history loader needs GITHUB_TOKEN to target this PR's runs"]
    assert "GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=github_token_missing" in capsys.readouterr().out
def test_history_loader_run_targeting_failure_is_greppable(monkeypatch, capsys):
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")

    def fail_targeting(**kwargs):
        raise ValueError("Actions runs response has an invalid shape")

    monkeypatch.setattr(AGG, "_pr_target_run_ids", fail_targeting)

    def must_not_run(**kwargs):
        raise AssertionError("silo scan must not run when targeting failed")

    monkeypatch.setattr(AGG, "_fetch_silo_terminal_history", must_not_run)
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
    )
    assert (status, run_ids) == ("history_unavailable", ())
    assert history.incomplete_reasons == ["GitHub run targeting unavailable: ValueError"]
    assert "GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=ValueError" in capsys.readouterr().out
def test_history_loader_silo_empty_with_no_targeted_runs_needs_no_producer_proof(monkeypatch):
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(AGG, "_pr_target_run_ids", lambda **kwargs: [])
    monkeypatch.setattr(AGG, "_fetch_silo_terminal_history", lambda **kwargs: AGG.HistoryLoad())

    def must_not_run(**kwargs):
        pytest.fail("no metadata request is needed without a prior run")

    monkeypatch.setattr(AGG, "_github_json", must_not_run)
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
    )
    assert (status, run_ids, history.rows, history.incomplete_reasons) == ("available", (), [], [])
def test_history_loader_budget_exhaustion_during_producer_proof_is_greppable(monkeypatch, capsys):
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    monkeypatch.setattr(AGG, "_pr_target_run_ids", _targeted(501))
    monkeypatch.setattr(AGG, "_fetch_silo_terminal_history", lambda **kwargs: AGG.HistoryLoad())

    def exhaust_budget(*, token, url):
        assert url == "https://api.github.com/repos/zlxlabs/gate/actions/runs/501"
        raise AGG._PublishBudgetExhausted("HISTORY_RECONSTRUCTION")

    monkeypatch.setattr(AGG, "_github_json", exhaust_budget)
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
    )
    assert (status, run_ids) == ("history_unavailable", ())
    assert history.incomplete_reasons == ["history budget exhausted"]
    assert "GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=history_budget_exhausted" in capsys.readouterr().out
def test_pr_target_run_ids_narrows_to_pr_branch(monkeypatch):
    urls = []

    def fake_github_json(*, token, url):
        urls.append(url)
        if "/pulls/42" in url:
            return {"head": {"ref": "feature/分支"}}
        return {"total_count": 3, "workflow_runs": [
            {"id": 8, "workflow_id": 10, "run_attempt": 1}, {"id": 7, "workflow_id": 11, "run_attempt": 1},
            {"id": 3, "workflow_id": 11, "run_attempt": 1}, {"id": 7, "workflow_id": 11, "run_attempt": 1},
        ]}

    monkeypatch.setattr(AGG, "_github_json", fake_github_json)
    run_ids = AGG._pr_target_run_ids(token="tok", repository="zlxlabs/gate", pr_number=42, current_run_id=7)
    assert run_ids == [7, 3]
    assert sum("/pulls/42" in url for url in urls) == 1
    assert any("branch=feature%2F%E5%88%86%E6%94%AF" in url for url in urls)
    # terminal 记录只由 pull_request 触发的 gate run 产生（caller 模板 on: 仅
    # pull_request），过滤掉 push/dispatch 类 run 既降噪又降低截断概率。
    assert any("event=pull_request" in url for url in urls)
def test_pr_target_run_ids_returns_none_when_more_runs_than_one_page(monkeypatch):
    def fake_github_json(*, token, url):
        if "/pulls/42" in url:
            return {"head": {"ref": "main"}}
        return {
            "total_count": 150,
            "workflow_runs": [{"id": run_id, "workflow_id": 10, "run_attempt": 1} for run_id in range(2000, 2000 + 100)],
        }

    monkeypatch.setattr(AGG, "_github_json", fake_github_json)
    assert AGG._pr_target_run_ids(token="tok", repository="zlxlabs/gate", pr_number=42, current_run_id=2000) is None
def test_pr_target_run_ids_returns_none_when_page_full_without_total_count(monkeypatch):
    def fake_github_json(*, token, url):
        if "/pulls/42" in url:
            return {"head": {"ref": "main"}}
        return {"workflow_runs": [{"id": run_id, "workflow_id": 10, "run_attempt": 1} for run_id in range(2000, 2000 + 100)]}

    monkeypatch.setattr(AGG, "_github_json", fake_github_json)
    assert AGG._pr_target_run_ids(token="tok", repository="zlxlabs/gate", pr_number=42, current_run_id=2000) is None
def test_pr_target_run_ids_returns_none_when_targeted_cap_reached(monkeypatch):
    def fake_github_json(*, token, url):
        if "/pulls/42" in url:
            return {"head": {"ref": "main"}}
        return {
            "total_count": 60,
            "workflow_runs": [{"id": run_id, "workflow_id": 10, "run_attempt": 1} for run_id in range(1000, 1000 + 60)],
        }

    monkeypatch.setattr(AGG, "_github_json", fake_github_json)
    assert AGG._pr_target_run_ids(token="tok", repository="zlxlabs/gate", pr_number=42, current_run_id=1000) is None
def test_history_loader_run_list_truncation_is_history_unavailable(monkeypatch, capsys):
    """F1 / INV-A4 锁：runs 列表截断（total_count 超过本页，或超过定向 cap）时
    不得返回部分列表少算 eligible_rounds，必须整体判 history_unavailable 且打
    reason=history_truncated。红验：去掉 `_pr_target_run_ids` 的截断判定后，
    本测试必须以断言失败转红（打桩无 sleep，不存在挂起）。"""
    def fake_github_json(*, token, url):
        if "/pulls/42" in url:
            return {"head": {"ref": "card/long-lived"}}
        return {
            "total_count": 150,
            "workflow_runs": [{"id": run_id} for run_id in range(3000, 3000 + 100)],
        }

    monkeypatch.setattr(AGG, "_github_json", fake_github_json)
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    silo_calls = []

    def fake_silo(**kwargs):
        silo_calls.append(kwargs)
        return AGG.HistoryLoad()

    monkeypatch.setattr(AGG, "_fetch_silo_terminal_history", fake_silo)
    status, run_ids, history = AGG._load_pr_convergence_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
    )
    assert (status, run_ids) == ("history_unavailable", ())
    assert silo_calls == []
    assert history.incomplete_reasons == [
        "history truncated: this PR's branch has more pull_request runs than one page or the targeted cap"
    ]
    assert "GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=history_truncated" in capsys.readouterr().out
def test_fetch_silo_terminal_history_downloads_only_targeted_runs(monkeypatch):
    other_run_key = (
        f"d30/{_CANARY_REPO_ID}/gate-terminal-v1-{_CANARY_REPO_ID}-"
        f"{'9' * 40}-999-1/gate-terminal.json"
    )
    keys = [_CANARY_TERMINAL_KEY, other_run_key]
    gets = []

    def fake_silo_cli(argv, timeout_s):
        if argv[0] == "list":
            return subprocess.CompletedProcess(
                argv, 0, stdout="".join(f"{key}\n" for key in keys), stderr="",
            )
        gets.append(argv[argv.index("--key") + 1])
        run_id = _CANARY_RUN_ID if len(gets) == 1 else 999
        Path(argv[argv.index("--dest") + 1]).write_bytes(
            _canary_terminal_bytes("pass", run_id=run_id)
        )
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    monkeypatch.setattr(AGG, "_silo_cli", fake_silo_cli)
    result = AGG._fetch_silo_terminal_history(
        repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
        target_run_ids=[_CANARY_RUN_ID],
    )
    assert gets == [_CANARY_TERMINAL_KEY]
    assert [(row["run_id"], row["gate_result"]) for row in result.rows] == [(_CANARY_RUN_ID, "pass")]
    assert result.incomplete_reasons == []
def test_real_silo_d30_terminal_fixture_drives_terminal_row_and_history_loader(monkeypatch):
    fixture, objects = _real_convergence_history_silo_objects()
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    monkeypatch.setenv("GITHUB_TOKEN", "tok")
    targeted_ids = [record["run_id"] for record in fixture["terminal_envelopes"]]
    monkeypatch.setattr(AGG, "_pr_target_run_ids", _targeted(*targeted_ids))

    def fake_silo_cli(argv, timeout_s):
        if argv[0] == "list":
            return subprocess.CompletedProcess(
                argv, 0, stdout="".join(f"{key}\n" for key, _body in objects), stderr="",
            )
        key = argv[argv.index("--key") + 1]
        Path(argv[argv.index("--dest") + 1]).write_bytes(dict(objects)[key])
        return subprocess.CompletedProcess(argv, 0, stdout="ok", stderr="")

    monkeypatch.setattr(AGG, "_silo_cli", fake_silo_cli)
    rows = [
        AGG._terminal_row(
            record, repository=fixture["repository"], repository_id=fixture["repository_id"],
            pr_number=fixture["pr_number"],
        )
        for record in fixture["terminal_envelopes"]
    ]
    status, run_ids, _history = AGG._load_pr_convergence_history(
        repository=fixture["repository"], repository_id=fixture["repository_id"],
        pr_number=fixture["pr_number"],
    )
    assert len(fixture["source_keys"]) >= 2
    assert all("findings" not in record and "result" not in record for record in fixture["terminal_envelopes"])
    assert all(row["_eligible_primary_round"] is True for row in rows)
    assert (status, run_ids) == ("available", (35424466527, 35423752741))
@pytest.mark.parametrize("case", ["pass", "fail", "manual_conflict"])
def test_shadow_budget_preserves_existing_verdict_contract(case):
    if case == "pass":
        audit = _valid_scoped_primary_record(verdict="pass", result={"findings": []})
        primary_result = "success"
        previous_round = {"available": True, "findings": []}
    elif case == "fail":
        audit = _valid_scoped_primary_record(
            verdict="fail",
            result={"findings": [{
                "id": "p1", "severity": "major", "trigger_kind": "inferred",
                "file": "src/lock.py", "line": 12, "category": "correctness",
            }]},
        )
        primary_result = "failure"
        previous_round = {"available": True, "findings": []}
    else:
        current = {
            "id": "round-b", "severity": "major", "file": "src/lock.py", "line": 12,
            "category": "correctness", "issue": "must not advance the lease",
            "acceptance": "leave the lease at evidence",
        }
        previous = {
            "id": "round-a", "severity": "major", "file": "src/lock.py", "line": 12,
            "category": "correctness", "issue": "must advance the lease",
            "acceptance": "advance the lease to closed",
        }
        audit = _relation_audit(**current)
        previous_round = {"available": True, "findings": [previous]}
        primary_result = "success"

    kwargs = _base_kwargs(
        primary_result=primary_result,
        audit=audit,
        scope=_scope_for(audit),
        audit_digest=_DIGEST_A,
    )
    baseline = AGG.evaluate(**kwargs)
    shadow = AGG.evaluate(
        **kwargs,
        prior_eligible_run_ids=(101, 102, 103, 104),
        convergence_history_status="available",
    )
    for outcome in (baseline, shadow):
        findings = json.loads(json.dumps(audit["result"]["findings"]))
        AGG.apply_finding_relation(outcome, findings, previous_round)
    assert (shadow.ok, shadow.classification, shadow.reason_code, shadow.gate_result) == (
        baseline.ok, baseline.classification, baseline.reason_code, baseline.gate_result,
    )
    assert shadow.convergence_shadow["terminal_decision"] == "arbitration_required"
    if case == "manual_conflict":
        assert shadow.finding_relation["review_terminal"] == "manual_required"


def test_previous_history_stale_problem_names_both_overlapping_rounds_from_pr9771_fixture(tmp_path, monkeypatch):
    fixture = json.loads(PR9771_FIXTURE.read_text(encoding="utf-8"))
    audit = fixture["current_audit"]
    rows = [
        AGG._terminal_row(record, repository=fixture["repository"], repository_id=fixture["repository_id"],
                          pr_number=fixture["pr_number"])
        for record in fixture["terminal_envelopes"]
    ]
    current = fixture["current_run"]
    prior_ids = tuple(row["run_id"] for row in rows
                      if row["_eligible_primary_round"] is True and row["run_id"] != current["run_id"])
    identity = AGG.Identity(fixture["repository_id"], audit["head_sha"], current["run_id"],
                            current["run_attempt"], fixture["pr_number"])
    scope, missing = AGG._convergence_scope_from_audit(audit, identity)
    assert not missing and scope is not None
    recorded = dict(fixture["recorded_receipt"], epoch=CONV.derive_epoch(scope),
                    audit_digest=CONV.canonical_audit_digest(audit))
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(audit, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "fixture-token")
    monkeypatch.setattr(AGG, "_load_pr_convergence_history",
                        lambda **_: ("available", prior_ids, AGG.HistoryLoad(rows=rows)))
    monkeypatch.setattr(AGG, "_fetch_disposition_receipts",
                        lambda **_: AGG.DispositionScan((CONV.DispositionReceipt(**recorded),)))
    summary = tmp_path / "summary.md"
    rc = AGG.main(_cli_args(
        audit_dir, summary, identity=identity, repository=fixture["repository"],
        primary_result="failure", audit_source_attempt=str(current["audit_source_attempt"]),
    ))
    terminal = json.loads(summary.with_name("gate-terminal.json").read_bytes())
    assert (terminal["gate_result"], terminal["reason_code"], rc) == (
        "pass", "disposition_resolved", 0,
    )
    text = summary.read_text(encoding="utf-8")
    assert "previous history stale:" not in text
    assert "previous history unknown:" not in text


@pytest.mark.parametrize("previous_run_id", [102, None], ids=["unknown-only", "stale-and-unknown"])
def test_previous_history_unknown_problem_names_detail_and_prior_run_ids(tmp_path, monkeypatch, previous_run_id):
    audit = _valid_scoped_primary_record(verdict="pass", result={"findings": []})
    relation = {
        "schema_version": 1, "counts": {"new": 0, "repeat": 0, "conflict": 0},
        "review_terminal": "unchanged", "items": [], "history_status": "unknown",
        "history_detail": "silo-ledger-unreadable:RuntimeError",
    }
    if previous_run_id is not None:
        relation["previous_run_id"] = previous_run_id
    audit["finding_relation"] = relation
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(audit), encoding="utf-8")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setattr(AGG, "_load_pr_convergence_history",
                        lambda **_: ("available", (101, 102), AGG.HistoryLoad()))
    summary = tmp_path / "summary.md"
    rc = AGG.main(_cli_args(audit_dir, summary))
    terminal = json.loads(summary.with_name("gate-terminal.json").read_bytes())
    assert (terminal["gate_result"], terminal["reason_code"], rc) == ("pass", "primary_pass", 0)
    text = summary.read_text(encoding="utf-8")
    assert "GATE-PREVIOUS-HISTORY-DEGRADED: history_detail=silo-ledger-unreadable:RuntimeError" in text
    assert "prior_run_ids=[101, 102]" in text


def test_clean_pass_drops_unavailable_history_round(tmp_path, monkeypatch):
    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    audit = _valid_scoped_primary_record(
        verdict="pass", result={"findings": []}, run_id=12, pr=42,
    )
    audit.update(repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID)
    audit_path = audit_dir / "primary-review-audit.json"
    audit_path.write_text(json.dumps(audit), encoding="utf-8")
    previous = tmp_path / "previous.json"
    previous.write_text(json.dumps({"available": False, "detail": "silo-ledger-latest-absent"}))
    unavailable = json.loads(_canary_terminal_bytes("unavailable", run_id=11))
    unavailable["run_attempt"] = 2
    unavailable["convergence_shadow"] = {"eligible_this_round": True, "history_status": "available", "terminal_decision": "collecting", "eligible_rounds": 1, "limit": 5}
    history_row = AGG._terminal_row(
        unavailable, repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42,
    )
    assert history_row["_eligible_primary_round"] is False
    first = json.loads(_canary_terminal_bytes("fail", run_id=11))
    first.update(run_attempt=1, classification="ci_failure", reason_code="preflight_failed",
                 primary_result="skipped", primary_verdict=None, audit={"available": False})
    first_row = AGG._terminal_row(first, repository="zlxlabs/gate", repository_id=_CANARY_REPO_ID, pr_number=42)
    assert first_row["_eligible_primary_round"] is False
    identity = AGG.Identity(_CANARY_REPO_ID, audit["head_sha"], 12, 1, 42)
    monkeypatch.setattr(
        AGG, "_load_pr_convergence_history",
        lambda **_: ("available", (), AGG.HistoryLoad(rows=[first_row, history_row])),
    )
    monkeypatch.setattr(AGG, "_silo_configured", lambda: True)
    assert AGG.main([
        "--annotate-primary-audit", "--audit-path", str(audit_path),
        "--previous-findings-path", str(previous),
    ]) == 0
    summary = tmp_path / "summary.md"
    assert AGG.main(_cli_args(
        audit_dir, summary, identity=identity, repository="zlxlabs/gate",
    )) == 0
    terminal = json.loads(summary.with_name("gate-terminal.json").read_bytes())
    assert (terminal["gate_result"], terminal["reason_code"]) == ("pass", "primary_pass")


def test_terminal_row_ignores_historical_late_discovery_shadow():
    """Retired late_discovery_shadow blocks in d30 gate_terminal records stay read-tolerant."""
    fixture = json.loads(PR9771_FIXTURE.read_text(encoding="utf-8"))
    record = {
        **fixture["terminal_envelopes"][0],
        "late_discovery_shadow": {
            "status": "classified",
            "eligible_round": 2,
            "items": [{"finding_id": "f1", "classification": "late_discovery"}],
            "counts": {"repeat": 0, "fix_delta": 0, "redline": 0, "late_discovery": 1},
        },
    }
    row = AGG._terminal_row(
        record,
        repository=fixture["repository"],
        repository_id=fixture["repository_id"],
        pr_number=fixture["pr_number"],
    )
    assert row["run_id"] == record["run_id"]
    assert "late_discovery_shadow" not in row
