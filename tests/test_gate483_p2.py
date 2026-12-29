"""Issue #483: drive real CLI entry points and inspect boundary payloads."""
import hashlib
import io
import json
import subprocess
import sys
import urllib.request

from test_gate_convergence_artifact import (
    AGG, AGGREGATE_PATH, ROOT, _producer_env, _scope, _scoped_audit,
)

REPO = "example/fixture"
SCOPE = _scope(head_sha="a" * 40, policy_digest="e" * 64, reusable_workflow_sha="f" * 40, tier="personal")
OWNER = {"id": 7, "login": "fixture-bot"}
API = f"https://api.github.com/repos/{REPO}"


def _produce(tmp_path, run, *, fail=False, scope=SCOPE):
    work = tmp_path / str(run)
    audit_dir = work / "audit"
    audit_dir.mkdir(parents=True)
    audit = _scoped_audit(scope, run_id=run)
    (audit_dir / "primary-review-audit.json").write_text(json.dumps(audit))
    terminal = work / "terminal.json"
    argv = [
        "--quality-result", "failure" if fail else "success", "--caller-checks", "failed" if fail else "passed",
        "--preflight-result", "success", "--primary-result", "success", "--runner", "self",
        "--is-draft", "false", "--review-expected", "true", "--pr-author-json", '"fixture"',
        "--repository", REPO, "--repository-id", "123", "--pr-number", "42", "--head-sha", scope.head_sha,
        "--run-id", str(run), "--run-attempt", "1", "--audit-source-attempt", "1",
        "--audit-artifact-name", f"primary-audit-v2-123-{scope.head_sha}-{run}-1", "--audit-dir", str(audit_dir),
        "--terminal-path", str(terminal),
    ]
    result = subprocess.run(
        [sys.executable, str(AGGREGATE_PATH), *argv], env=_producer_env(), capture_output=True, timeout=15,
    )
    assert result.returncode == int(fail), (result.stdout, result.stderr)
    return argv, terminal


def _response(payload):
    return io.BytesIO(json.dumps(payload).encode())


def _publish(monkeypatch, tmp_path, argv, transport):
    receipt = tmp_path / "panel-delivery.json"
    monkeypatch.setenv("GITHUB_TOKEN", "fixture")
    monkeypatch.setattr(urllib.request, "urlopen", transport)
    assert AGG.main([*argv, "--publish-only", "--panel-delivery-path", str(receipt)]) == 0
    return json.loads(receipt.read_bytes())


def test_panel_patch_uses_real_current_terminal_not_old_comment(monkeypatch, tmp_path):
    _, old_terminal = _produce(tmp_path, 100)
    argv, new_terminal = _produce(tmp_path, 101, fail=True)
    row = AGG._terminal_row(json.loads(old_terminal.read_bytes()), repository=REPO, repository_id=123, pr_number=42)
    assert json.loads(new_terminal.read_bytes())["reason_code"] == "quality_failure"
    comment_body = AGG.render_status_panel(row)
    patches = []

    def transport(request, timeout):
        path = request.full_url.removeprefix(API)
        if path == "https://api.github.com/user":
            return _response(OWNER)
        if request.get_method() == "GET" and path.startswith("/issues/42/comments?"):
            return _response([{"id": 7, "user": OWNER, "body": comment_body}])
        assert (request.get_method(), path) == ("PATCH", "/issues/comments/7")
        patches.append(request.data)
        return _response({})

    receipt = _publish(monkeypatch, tmp_path, argv, transport)
    [patch] = patches
    body = json.loads(patch)["body"]
    assert "当前裁决：`ci_failure` / `quality_failure`" in body
    assert "/actions/runs/101" in body and "/actions/runs/100" not in body
    assert "PR 累计主审轮" not in body
    assert receipt["delivery"] == "updated"
    assert receipt["history_incomplete_reasons"] == []
    assert receipt["comment_body_sha256"] == hashlib.sha256(body.encode()).hexdigest()


def test_retention_cli_accepts_only_positive_integer_before_yaml_comment(tmp_path):
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    workflow = workflows / "quality.yml"
    lint = ROOT / ".github/actions/artifact-retention-lint/lint_retention.py"
    for raw, code in [("3 # note", 0), ("3\t# note", 0), ("3# note", 1), ("0 # note", 1), ("3.5 # note", 1), ('3" # note', 1)]:
        workflow.write_text(f"jobs:\n  test:\n    steps:\n      - uses: actions/upload-artifact@v4\n        with:\n          retention-days: {raw}\n")
        result = subprocess.run([sys.executable, str(lint), str(tmp_path)], capture_output=True, timeout=10)
        assert result.returncode == code, (raw, result.stdout, result.stderr)
        if code:
            assert b"::error file=.github/workflows/quality.yml,line=6::" in result.stdout


def test_confirmed_post_survives_verification_budget_expiry(monkeypatch, tmp_path):
    argv, _ = _produce(tmp_path, 100)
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
        raise AssertionError(path)

    receipt = _publish(monkeypatch, tmp_path, argv, transport)
    [comment] = comments
    assert AGG.PANEL_MARKER in comment["body"]
    assert receipt["comment_body_sha256"] == hashlib.sha256(comment["body"].encode()).hexdigest()
    assert (receipt["delivery"], receipt["comment_created"]) == ("created", True)
    assert receipt["completed_operations"][-1] == "COMMENT_PUBLISH"
    assert "POST_VERIFY" in receipt["pending_operations"]
    assert (receipt["reason_code"], receipt["operation"]) == ("publish_budget_exhausted", "POST_VERIFY")
    assert any("POST_VERIFY" in error for error in receipt["self_heal_errors"])
