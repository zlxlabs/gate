"""Issue #483: drive real CLI entry points and inspect their boundary payloads."""

import hashlib
import io
import json
import subprocess
import sys
import urllib.request
import zipfile

from test_gate_convergence_artifact import (
    AGG, AGGREGATE_PATH, CONV, ROOT, _producer_env, _scope, _scoped_audit,
)


REPO = "example/fixture"
SCOPE = _scope(head_sha="a" * 40, policy_digest="e" * 64, reusable_workflow_sha="f" * 40, tier="personal")
OWNER = {"id": 7, "login": "fixture-bot"}
API = f"https://api.github.com/repos/{REPO}"


def _produce(tmp_path, run, *, fail=False, coverage=None):
    work = tmp_path / str(run)
    audit_dir = work / "audit"
    audit_dir.mkdir(parents=True)
    audit = _scoped_audit(SCOPE, run_id=run)
    if coverage is not None:
        audit["result"]["coverage"] = {"status": coverage, "reasons": []}
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(audit))
    terminal, receipt = work / "terminal.json", work / "convergence.json"
    argv = [
        "--quality-result", "failure" if fail else "success", "--caller-checks", "failed" if fail else "passed",
        "--preflight-result", "success", "--primary-result", "success", "--runner", "self",
        "--is-draft", "false", "--review-expected", "true", "--pr-author-json", '"fixture"',
        "--repository", REPO, "--repository-id", "123", "--pr-number", "42", "--head-sha", SCOPE.head_sha,
        "--run-id", str(run), "--run-attempt", "1", "--audit-source-attempt", "1",
        "--audit-artifact-name", f"primary-audit-v2-123-{SCOPE.head_sha}-{run}-1", "--audit-dir", str(audit_dir),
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


def _replay(payload):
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
    state = CONV.replay_receipts(scope=SCOPE, receipts=[receipt])
    return state.decision, state.clean_streak


def test_receipt_replays_producer_coverage_not_reported_decision(tmp_path):
    for run, status, expected in [(100, "incomplete", ("collecting", 0)), (101, "complete", ("converged", 1))]:
        _, _, path = _produce(tmp_path, run, coverage=status)
        payload = json.loads(path.read_bytes())
        assert (payload["decision"], payload["clean_streak"]) == expected
        assert _replay(payload) == expected
        assert payload["coverage_status"] == status
        assert _replay(dict(payload, decision="manual_required", clean_streak=999, eligible_rounds=999)) == expected
    del payload["coverage_status"]  # Legacy shape of the otherwise clean receipt.
    assert _replay(payload) == ("collecting", 0)


def test_partial_silo_checks_missing_runs_before_publishing_shadow(monkeypatch, tmp_path):
    _, old, _ = _produce(tmp_path, 100)
    _, new, _ = _produce(tmp_path, 101)
    argv, terminal, _ = _produce(tmp_path, 102)
    artifact = f"gate-terminal-v1-123-{SCOPE.head_sha}"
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
    with zipfile.ZipFile(bundle, "w") as archive:
        archive.writestr("gate-terminal.json", new.read_bytes())
    queried = []
    download = "https://api.github.com/artifacts/101/zip"
    github_has_101 = True

    def transport(request, timeout):
        path = request.full_url.removeprefix(API)
        if path == "/pulls/42":
            return _response({"head": {"ref": "fixture"}})
        if path.startswith("/actions/runs?"):
            return _response({"total_count": 3, "workflow_runs": [{"id": run} for run in (102, 101, 100)]})
        if path.startswith("/actions/artifacts?"):
            return _response({"artifacts": []})  # No dispositions.
        queried.append(path)
        if path == download:
            return io.BytesIO(bundle.getvalue())
        if path == "/actions/runs/101/artifacts" and github_has_101:
            return _response({"artifacts": [{
                "name": f"{artifact}-101-1", "expired": False, "archive_download_url": download,
            }]})
        assert path in ("/actions/runs/101/artifacts", "/actions/runs/102/artifacts")
        return _response({"artifacts": []})

    def put(run, source):
        key = tmp_path / "objects" / "d30" / "123" / f"{artifact}-{run}-1" / "gate-terminal.json"
        key.parent.mkdir(parents=True)
        key.write_bytes(source.read_bytes())

    monkeypatch.setattr(urllib.request, "urlopen", transport)
    # Artifact downloads use a separate opener to keep auth off redirects.
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", lambda self, request, timeout: transport(request, timeout))
    put(100, old)
    for github_has_101 in (True, False):
        queried.clear()
        assert AGG.main(argv) == 0
        shadow = json.loads(terminal.read_bytes())["convergence_shadow"]
        assert shadow["history_status"] == "history_unavailable" and "eligible_rounds" not in shadow
        assert queried == ["/actions/runs/102/artifacts", "/actions/runs/101/artifacts"] + ([download] if github_has_101 else [])
        assert json.loads(AGG._terminal_history_cache_path(terminal).read_bytes())["incomplete_reasons"]
    put(101, new)
    queried.clear()
    assert AGG.main(argv) == 0
    shadow = json.loads(terminal.read_bytes())["convergence_shadow"]
    assert (shadow["history_status"], shadow["eligible_rounds"]) == ("available", 3)
    assert queried == ["/actions/runs/102/artifacts"]  # Current run has not uploaded yet.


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
