"""Issue #483: drive real CLI entry points and inspect their boundary payloads."""

from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import urllib.request
import zipfile

import pytest

from test_followup_round import FUP, PRODUCER_FIXTURE
from test_gate_convergence_artifact import (
    AGG, AGGREGATE_PATH, CONV, ROOT, _producer_env, _scope, _scoped_audit,
)


REPO = "example/fixture"
SCOPE = _scope(head_sha="a" * 40, policy_digest="e" * 64, reusable_workflow_sha="f" * 40, tier="personal")
OWNER = {"id": 7, "login": "fixture-bot"}
API = f"https://api.github.com/repos/{REPO}"
# Exact receipt bytes emitted by _produce(tmp_path, 100, coverage="complete")
# with AGGREGATE_PATH in an archive of 8f2694a59dfdb115d50ca1cce7bcb56b73d6d534.
LEGACY_RECEIPT = b'{"artifact_id":null,"artifact_name":"primary-audit-v2-123-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-100-1","audit_digest":"94f269c003b3f4c1ead5749b7c0221b8dc3ebf15ea6aa4cd2bffa79534e2362b","clean_streak":1,"decision":"converged","eligible_rounds":1,"epoch":"1b18a326730b121aa32c3593855c0c26363acc22347b7e618adf6c7c05299666","event_id":"164d80b9af4044e12768fe8e89bbd33e968493658d4761723476bd037f0b4c8b","p1_findings":[],"p1_ids":[],"processing_key":[123,42,100,1],"receipt_kind":"canonical_primary","round_key":["1b18a326730b121aa32c3593855c0c26363acc22347b7e618adf6c7c05299666",100,"94f269c003b3f4c1ead5749b7c0221b8dc3ebf15ea6aa4cd2bffa79534e2362b"],"run_attempt":1,"run_id":100,"schema_version":1,"scope":{"base_sha":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb","caller_sha":"cccccccccccccccccccccccccccccccccccccccc","diff_digest":"dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd","head_sha":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","policy_digest":"eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee","policy_version":"policy-v1","pr_number":42,"repository_id":123,"reusable_workflow_sha":"ffffffffffffffffffffffffffffffffffffffff","tier":"personal"},"source_attempt":1,"verdict":"pass"}'


def _produce(tmp_path, run, *, fail=False, coverage=None, scope=SCOPE):
    work = tmp_path / str(run)
    audit_dir = work / "audit"
    audit_dir.mkdir(parents=True)
    audit = _scoped_audit(scope, run_id=run)
    if coverage is not None:
        audit["result"]["coverage"] = {"status": coverage, "reasons": []}
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(audit))
    terminal, receipt = work / "terminal.json", work / "convergence.json"
    argv = [
        "--quality-result", "failure" if fail else "success", "--caller-checks", "failed" if fail else "passed",
        "--preflight-result", "success", "--primary-result", "success", "--runner", "self",
        "--is-draft", "false", "--review-expected", "true", "--pr-author-json", '"fixture"',
        "--repository", REPO, "--repository-id", "123", "--pr-number", "42", "--head-sha", scope.head_sha,
        "--run-id", str(run), "--run-attempt", "1", "--audit-source-attempt", "1",
        "--audit-artifact-name", f"primary-audit-v2-123-{scope.head_sha}-{run}-1", "--audit-dir", str(audit_dir),
        "--terminal-path", str(terminal), "--convergence-receipt-path", str(receipt),
    ]
    result = subprocess.run(
        [sys.executable, str(AGGREGATE_PATH), *argv], env=_producer_env(), capture_output=True, timeout=15,
    )
    assert result.returncode == int(fail), (result.stdout, result.stderr)
    return argv, terminal, receipt


def _response(payload):
    return io.BytesIO(json.dumps(payload).encode())


def _publish(monkeypatch, tmp_path, argv, transport):
    receipt = tmp_path / "panel-delivery.json"
    monkeypatch.setenv("GITHUB_TOKEN", "fixture")
    monkeypatch.setattr(urllib.request, "urlopen", transport)
    assert AGG.main([*argv, "--publish-only", "--panel-delivery-path", str(receipt)]) == 0
    return json.loads(receipt.read_bytes())


def test_panel_patch_prefers_terminal_and_keeps_comment_only_row(monkeypatch, tmp_path):
    argv, old_terminal, _ = _produce(tmp_path, 100)
    _, new_terminal, _ = _produce(tmp_path, 101, fail=True)
    durable_row = AGG._terminal_row(json.loads(new_terminal.read_bytes()), repository=REPO, repository_id=123, pr_number=42)
    comment_body = AGG.render_status_panel([{**durable_row, "run_id": 99}, durable_row])
    AGG._write_terminal_history_cache(old_terminal, AGG.HistoryLoad(rows=[durable_row]))
    patches = []

    def transport(request, timeout):
        path = request.full_url.removeprefix(API)
        if path == "https://api.github.com/user":
            return _response(OWNER)
        if request.get_method() == "GET" and path.startswith("/issues/42/comments?"):
            return _response([{"id": 7, "user": OWNER, "body": comment_body}])
        if request.get_method() == "GET" and path in ("/actions/runs/99/artifacts", "/actions/runs/101/artifacts"):
            return _response({"artifacts": []})
        assert (request.get_method(), path) == ("PATCH", "/issues/comments/7")
        patches.append(request.data)
        return _response({})

    receipt = _publish(monkeypatch, tmp_path, argv, transport)
    [patch] = patches
    body = json.loads(patch)["body"]
    assert "当前裁决：`ci_failure` / `quality_failure`" in body
    assert "PR 累计主审轮（影子）：`" in body
    assert [row["run_id"] for row in AGG._parse_panel_history(body)] == [99, 100, 101]
    assert receipt["delivery"] == "updated"
    assert "artifact history does not contain cached rows: 99/1" in receipt["history_incomplete_reasons"]
    assert receipt["comment_body_sha256"] == hashlib.sha256(body.encode()).hexdigest()


def _unpack_receipt(payload):
    fields = dict(payload)
    fields["scope"] = CONV.Scope(**fields["scope"])
    fields["processing_key"] = CONV.ProcessingKey(*fields["processing_key"])
    fields["round_key"] = CONV.RoundKey(*fields["round_key"])
    fields["p1_ids"] = tuple(fields["p1_ids"])
    fields["p1_findings"] = tuple(map(tuple, fields["p1_findings"]))
    for name in ("decision", "clean_streak", "eligible_rounds"):
        fields[f"reported_{name}"] = fields.pop(name)
    receipt = CONV.Receipt(**fields)
    CONV.validate_receipt(receipt, SCOPE)
    return receipt


def _replay(payload):
    state = CONV.replay_receipts(scope=SCOPE, receipts=[_unpack_receipt(payload)])
    return state.decision, state.clean_streak


def test_receipt_replays_producer_coverage_not_reported_decision(tmp_path):
    for run, status, expected in [(100, "incomplete", ("collecting", 0)), (101, "complete", ("converged", 1))]:
        _, _, path = _produce(tmp_path, run, coverage=status)
        payload = json.loads(path.read_bytes())
        assert (payload["decision"], payload["clean_streak"]) == expected
        assert _replay(payload) == expected
        assert payload["coverage_status"] == status
        assert _replay(dict(payload, decision="manual_required", clean_streak=999, eligible_rounds=999)) == expected


def test_legacy_receipt_preserves_archived_conclusion_separately_from_counts():
    assert hashlib.sha256(LEGACY_RECEIPT).hexdigest() == "f242ccd1fc12b5df2ea77b9dfd9666799d7ac0a72c69717c01ad0db46cbb84c8"
    payload = json.loads(LEGACY_RECEIPT)
    assert "coverage_status" not in payload and payload["decision"] == "converged"
    legacy = _unpack_receipt(payload)
    replay = CONV.replay_receipts(scope=SCOPE, receipts=[legacy]).as_dict()
    assert replay["terminal_decision"] == "coverage_evidence_incomplete"
    assert replay["coverage_evidence_gaps"] == [{"run_id": 100, "run_attempt": 1, "archived_decision": "converged"}]
    assert (replay["recomputed_decision"], replay["clean_streak"]) == ("collecting", 0)


def test_legacy_receipt_never_adds_clean_to_later_round(tmp_path):
    legacy = _unpack_receipt(json.loads(LEGACY_RECEIPT))
    _, _, path = _produce(tmp_path, 101, coverage="complete")
    current = _unpack_receipt(json.loads(path.read_bytes()))
    for archived in (legacy, replace(legacy, reported_decision="manual_required", reported_clean_streak=999)):
        replay = CONV.replay_receipts(scope=SCOPE, receipts=[current, archived])
        assert (replay.clean_streak, replay.eligible_rounds) == (1, 2)
        assert replay.decision == "coverage_evidence_incomplete"
        assert replay.terminal_decision == "converged"  # Only the known clean round counts.


@pytest.mark.parametrize("archive", ["complete", "missing", "github-only"])
def test_gate_workflow_history_controls_terminal_and_followup(monkeypatch, tmp_path, capsys, archive):
    carry_head = json.loads(PRODUCER_FIXTURE.read_bytes())["head_sha"]
    prior_scope = replace(SCOPE, head_sha=carry_head)
    prior = {run: _produce(tmp_path, run, scope=prior_scope)[1] for run in (100, 101, 102)}
    argv, terminal, _ = _produce(tmp_path, 103)
    audit_path = Path(argv[argv.index("--audit-dir") + 1]) / "primary-review-audit.json"
    audit = json.loads(audit_path.read_bytes())
    audit["finding_relation"] = AGG.build_finding_relation([], {"available": True, "findings": []})
    audit["finding_relation"].update(history_status="available", previous_run_id=102)
    audit_path.write_text(json.dumps(audit))
    artifact = f"gate-terminal-v1-123-{carry_head}"
    store = tmp_path / "silo.py"
    store.write_text('''from pathlib import Path
import sys
argv = sys.argv[1:]
root = Path(__file__).with_name("objects")
arg = lambda flag: argv[argv.index(flag) + 1]
if argv[0] == "list":
    for path in sorted(root.rglob("gate-terminal.json")):
        key = path.relative_to(root).as_posix()
        if key.startswith(arg("--prefix")):
            print(key)
elif argv[0] == "get":
    Path(arg("--dest")).write_bytes((root / arg("--key")).read_bytes())
else:
    raise AssertionError(argv)
''')
    monkeypatch.setenv("SILO_STORE", str(store))
    monkeypatch.setenv("SILO_ENDPOINT", "fixture")
    monkeypatch.setenv("GITHUB_TOKEN", "fixture")
    bundle = io.BytesIO()
    with zipfile.ZipFile(bundle, "w") as zipped:
        zipped.writestr("gate-terminal.json", prior[101].read_bytes())
    metadata_calls, queried = [], []
    download = "https://api.github.com/artifacts/101/zip"

    def transport(request, timeout):
        path = request.full_url.removeprefix(API)
        if path == "/pulls/42":
            metadata_calls.append("pull")
            return _response({"head": {"ref": "fixture"}})
        if path.startswith("/actions/runs?"):
            metadata_calls.append("runs")
            return _response({"total_count": 5, "workflow_runs": [
                # Shape and workflow IDs from PR #490's real Actions listing;
                # run IDs here match our local CLI-produced terminal fixtures.
                {"id": 104, "workflow_id": 310062981, "path": ".github/workflows/ci.yml"},
                *({"id": run, "workflow_id": 310062982, "path": ".github/workflows/gate.yml"}
                  for run in (103, 102, 101, 100)),
            ]})
        if path.startswith("/actions/artifacts?"):
            return _response({"artifacts": []})  # No dispositions.
        queried.append(path)
        if path == download:
            return io.BytesIO(bundle.getvalue())
        if path == "/actions/runs/101/artifacts" and archive == "github-only":
            return _response({"artifacts": [{
                "name": f"{artifact}-101-1", "expired": False, "archive_download_url": download,
            }]})
        if path == "/actions/runs/101" and archive == "missing":
            # A failed run is not a proven draft skip, so the history gap remains.
            return _response({"id": 101, "event": "pull_request", "status": "completed",
                              "conclusion": "failure", "run_attempt": 1})
        assert path in tuple(f"/actions/runs/{run}/artifacts" for run in (101, 103, 104))
        return _response({"artifacts": []})

    def put(run, source):
        key = tmp_path / "objects" / "d30" / "123" / f"{artifact}-{run}-1" / "gate-terminal.json"
        key.parent.mkdir(parents=True)
        key.write_bytes(source.read_bytes())

    monkeypatch.setattr(urllib.request, "urlopen", transport)
    # Artifact downloads use a separate opener to keep auth off redirects.
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", lambda self, request, timeout: transport(request, timeout))
    for run, source in prior.items():
        if run != 101 or archive == "complete":
            put(run, source)
    expected_queries = ["/actions/runs/103/artifacts"]
    if archive != "complete":
        expected_queries.append("/actions/runs/101/artifacts")
    if archive == "missing":
        expected_queries.append("/actions/runs/101")
    elif archive == "github-only":
        expected_queries.append(download)

    assert AGG.main(argv) == 0
    shadow = json.loads(terminal.read_bytes())["convergence_shadow"]
    sidecar = json.loads(AGG._terminal_history_cache_path(terminal).read_bytes())
    assert metadata_calls == ["pull", "runs"]
    if archive == "complete":
        assert (shadow["history_status"], shadow.get("eligible_rounds")) == ("available", 4)
        assert not sidecar["incomplete_reasons"]
        expected_action = f"action=enable prev_head_sha={carry_head}"
    else:
        assert shadow["history_status"] == "history_unavailable" and "eligible_rounds" not in shadow
        assert sidecar["incomplete_reasons"]
        expected_action = "action=skip reason=history_unavailable"

    capsys.readouterr()
    assert FUP.main([
        "--repository", REPO, "--repository-id", "123", "--pr-number", "42",
        "--run-id", "103", "--tier", "personal", "--head-sha", SCOPE.head_sha,
        "--previous-json", str(PRODUCER_FIXTURE),
    ]) == 0
    assert capsys.readouterr().out.strip() == expected_action
    assert queried == expected_queries * 2  # Same candidates in both consumers; never independent CI.
    assert metadata_calls == ["pull", "runs"] * 2


def test_retention_cli_accepts_only_positive_integer_before_yaml_comment(tmp_path):
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    workflow = workflows / "quality.yml"
    lint = ROOT / ".github/actions/artifact-retention-lint/lint_retention.py"
    for raw, code in [("3 # note", 0), ("3\t# note", 0), ("3# note", 1), ("0 # note", 1), ("3.5 # note", 1), ('"3" # note', 1)]:
        workflow.write_text(f"jobs:\n  test:\n    steps:\n      - uses: actions/upload-artifact@v4\n        with:\n          retention-days: {raw}\n")
        result = subprocess.run([sys.executable, str(lint), str(tmp_path)], capture_output=True, timeout=10)
        assert result.returncode == code, (raw, result.stdout, result.stderr)
        if code:
            assert b"::error file=.github/workflows/quality.yml,line=6::" in result.stdout


def test_confirmed_post_survives_verification_budget_expiry(monkeypatch, tmp_path):
    argv, _, _ = _produce(tmp_path, 100)
    now = 0.0
    comments = []
    monkeypatch.setattr(AGG.time, "monotonic", lambda: now)
    monkeypatch.setattr(AGG._PublishBudget, "from_environment", lambda: AGG._PublishBudget(120.0, started_at=0.0))

    def transport(request, timeout):
        nonlocal now
        path = request.full_url.removeprefix(API)
        if path == "https://api.github.com/user":
            return _response(OWNER)
        if request.get_method() == "POST" and path == "/issues/42/comments":
            comments.append({"id": 9, "user": OWNER, **json.loads(request.data)})
            return _response({"id": 9})
        if request.get_method() == "GET" and path.startswith("/issues/42/comments?"):
            if comments:
                now = 121.0
            return _response(comments)
        assert path.startswith("/actions/artifacts?")
        return _response({"artifacts": []})

    receipt = _publish(monkeypatch, tmp_path, argv, transport)
    [comment] = comments
    assert AGG.PANEL_MARKER in comment["body"]
    assert receipt["comment_body_sha256"] == hashlib.sha256(comment["body"].encode()).hexdigest()
    assert (receipt["delivery"], receipt["comment_created"]) == ("created", True)
    assert receipt["completed_operations"][-1] == "COMMENT_PUBLISH"
    assert "POST_VERIFY" in receipt["pending_operations"]
    assert (receipt["reason_code"], receipt["operation"]) == ("publish_budget_exhausted", "POST_VERIFY")
    assert any("POST_VERIFY" in error for error in receipt["self_heal_errors"])
