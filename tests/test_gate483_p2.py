"""Issue #483: drive real CLI entry points and inspect their boundary payloads."""

from dataclasses import replace
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import urllib.error
import urllib.request

import pytest

from test_followup_round import FUP, PRODUCER_FIXTURE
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


def test_panel_patch_uses_only_current_terminal_not_legacy_history(monkeypatch, tmp_path):
    argv, terminal = _produce(tmp_path, 100)
    _, prior = _produce(tmp_path, 99, fail=True)
    prior_row = AGG._terminal_row(json.loads(prior.read_bytes()), repository=REPO, repository_id=123, pr_number=42)
    cache = terminal.with_name(terminal.name + ".history.json")
    cache.write_text(json.dumps({"schema_version": 1, "rows": [prior_row], "skipped_records": [], "incomplete_reasons": []}))
    comment_body = "\n".join([
        AGG.PANEL_MARKER,
        "#### Gate 历史（v1；来源为持久化 `gate_terminal` 制品）",
        f"| [99](https://github.com/{REPO}/actions/runs/99) | 1 | `aaaaaaa` | `fail` | 要修代码 |",
    ])
    requests, patches, reads, silo_calls = [], [], [], []
    original_read = Path.read_text

    def read(path, *args, **kwargs):
        reads.append(path)
        return original_read(path, *args, **kwargs)

    def silo_cli(*args, **kwargs):
        silo_calls.append(args)
        raise AssertionError("publish-only must not call Silo")

    def transport(request, timeout):
        path = request.full_url.removeprefix(API)
        method = request.get_method()
        requests.append((method, path))
        if path == "https://api.github.com/user":
            return _response(OWNER)
        if method == "GET" and path.startswith("/issues/42/comments?"):
            return _response([{"id": 7, "user": OWNER, "body": comment_body}])
        assert (method, path) == ("PATCH", "/issues/comments/7")
        patches.append(request.data)
        return _response({})

    monkeypatch.setattr(Path, "read_text", read)
    monkeypatch.setattr(AGG, "_silo_cli", silo_cli)
    monkeypatch.setenv("SILO_ENDPOINT", "fixture")
    receipt = _publish(monkeypatch, tmp_path, argv, transport)
    assert requests == [
        ("GET", "https://api.github.com/user"),
        ("GET", "/issues/42/comments?per_page=100&page=1"),
        ("PATCH", "/issues/comments/7"),
    ]
    assert terminal in reads and cache not in reads
    assert silo_calls == []
    [patch] = patches
    body = json.loads(patch)["body"]
    assert body.startswith(AGG.PANEL_MARKER)
    assert "当前裁决：`code_pass` / `primary_pass`" in body
    assert "PR 累计主审轮（影子）：`" in body
    assert f"Run [100](https://github.com/{REPO}/actions/runs/100)" in body
    assert "/actions/runs/99" not in body
    assert "Gate 历史" not in body and "历史可能不完整" not in body
    assert receipt["delivery"] == "updated"
    assert receipt["reason_code"] == "patched"
    assert receipt["comment_body_sha256"] == hashlib.sha256(body.encode()).hexdigest()


@pytest.mark.parametrize("flag,value", [("--run-id", "101"), ("--run-attempt", "2"), ("--head-sha", "b" * 40)])
def test_publish_only_rejects_terminal_for_another_round(monkeypatch, tmp_path, flag, value):
    argv, _ = _produce(tmp_path, 100)
    argv[argv.index(flag) + 1] = value
    requested = []
    receipt = _publish(monkeypatch, tmp_path, argv, lambda request, timeout: requested.append(request))
    assert requested == []
    assert receipt["delivery"] == "not_created"
    assert receipt["reason_code"] == "terminal_unavailable"
    assert receipt["operation"] == "PUBLISH_ONLY"
    assert receipt["exception_type"] == "ValueError"


# The pointer names run 101 while run 102 sits between it and the current run 103.
@pytest.mark.parametrize("ledger_run,expected_action", [
    (102, "enable"),  # Fresh pointer: run 102 is the latest prior round.
    (101, "stale_ledger"),  # Run 102 reviewed a newer head but uploaded no ledger.
    ("draft-gap", "enable"),  # Run 102 is a proven draft non-producer.
    ("http-error", "history_unavailable"),  # Freshness cannot be checked.
    ("not-listed", "history_unavailable"),  # The pointer's run is absent from the PR event runs.
])
def test_gate_workflow_history_controls_terminal_and_followup(
    monkeypatch, tmp_path, capsys, ledger_run, expected_action,
):
    carry_head = json.loads(PRODUCER_FIXTURE.read_bytes())["head_sha"]
    prior_scope = replace(SCOPE, head_sha=carry_head)
    prior = {run: _produce(tmp_path, run, scope=prior_scope)[1] for run in (100, 101, 102)}
    argv, terminal = _produce(tmp_path, 103)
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
    metadata_calls, queried = [], []
    draft = ledger_run == "draft-gap"
    # The variant only reaches the follow-up's own Runs/Jobs requests.
    phase = "aggregate"

    def transport(request, timeout):
        path = request.full_url.removeprefix(API)
        if path == "/pulls/42":
            metadata_calls.append("pull")
            return _response({"head": {"ref": "fixture"}})
        if path.startswith("/actions/runs?"):
            metadata_calls.append("runs")
            if phase == "followup" and ledger_run == "http-error":
                raise urllib.error.HTTPError(request.full_url, 503, "unavailable", None, None)
            listed = [103, 101, 100] if phase == "followup" and ledger_run == "not-listed" else [103, 102, 101, 100]
            return _response({"total_count": len(listed) + 1, "workflow_runs": [
                # Shape and workflow IDs from PR #490's real Actions listing;
                # run IDs here match our local CLI-produced terminal fixtures.
                {"id": 104, "workflow_id": 310062981, "path": ".github/workflows/ci.yml", "run_attempt": 1},
                *({"id": run, "workflow_id": 310062982, "path": ".github/workflows/gate.yml", "run_attempt": 1,
                   "pull_requests": [{"number": 42}]}
                  for run in listed),
            ]})
        queried.append(path)
        if path == "/actions/runs/103/artifacts":
            return _response({"artifacts": []})  # No dispositions.
        if path == "/actions/runs/102":
            return _response({"id": 102, "event": "pull_request", "status": "completed",
                              "conclusion": "success" if draft else "failure", "run_attempt": 1})
        assert phase == "followup" and path in (
            "/actions/runs/102/attempts/1/jobs?per_page=100", "/actions/runs/102/jobs?per_page=100",
        ), path
        return _response({"total_count": 3, "jobs": [
            {"run_id": 102, "run_attempt": 1, "status": "completed",
             "conclusion": "skipped" if draft else "success", "name": name}
            for name in ("gate / gate (draft)", "gate / primary", "gate / quality")
        ]})

    def put(run, source):
        key = tmp_path / "objects" / "d30" / "123" / f"{artifact}-{run}-1" / "gate-terminal.json"
        key.parent.mkdir(parents=True)
        key.write_bytes(source.read_bytes())

    monkeypatch.setattr(urllib.request, "urlopen", transport)
    # Artifact downloads use a separate opener to keep auth off redirects.
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", lambda self, request, timeout: transport(request, timeout))
    for run, source in prior.items():
        put(run, source)

    assert AGG.main(argv) == 0
    shadow = json.loads(terminal.read_bytes())["convergence_shadow"]
    assert not terminal.with_name(terminal.name + ".history.json").exists()
    assert (shadow["history_status"], shadow.get("eligible_rounds")) == ("available", 4)
    assert metadata_calls == ["pull", "runs"]
    assert queried == []  # Dispositions come from Silo; no terminal artifact scan.

    pointer = {"draft-gap": 101, "http-error": 102, "not-listed": 102}.get(ledger_run, ledger_run)
    carry = tmp_path / "previous-findings.json"
    carry.write_text(json.dumps({
        **json.loads(PRODUCER_FIXTURE.read_bytes()), "previous_run_id": pointer, "previous_run_attempt": 1,
    }))
    phase = "followup"
    capsys.readouterr()
    assert FUP.main([
        "--repository", REPO, "--repository-id", "123", "--pr-number", "42",
        "--run-id", "103", "--tier", "personal", "--head-sha", SCOPE.head_sha,
        "--previous-json", str(carry),
    ]) == 0
    out = capsys.readouterr()
    assert out.out == (
        f"action=enable prev_head_sha={carry_head}\n" if expected_action == "enable"
        else f"action=skip reason={expected_action}\n"
    )
    assert out.err == ("GATE-FOLLOWUP-FRESHNESS-UNAVAILABLE reason=HTTPError\n" if ledger_run == "http-error" else "")
    # Aggregate scopes by PR branch; follow-up lists the repo's pull_request runs.
    assert metadata_calls == ["pull", "runs", "runs"]
    assert queried == (
        ["/actions/runs/102", "/actions/runs/102/attempts/1/jobs?per_page=100"] if draft
        # A failed run is not a draft skip before any Jobs request; its jobs still name a gate job.
        else ["/actions/runs/102", "/actions/runs/102/jobs?per_page=100"] if expected_action == "stale_ledger" else []
    )
    assert not any("/artifacts" in path for path in queried)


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
    argv, _ = _produce(tmp_path, 100)
    now = 0.0
    comments = []
    monkeypatch.setattr(AGG.time, "monotonic", lambda: now)
    monkeypatch.setattr(AGG._PublishBudget, "from_environment", lambda **kwargs: AGG._PublishBudget(120.0, started_at=0.0))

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
        raise AssertionError(f"unexpected publish request: {path}")

    receipt = _publish(monkeypatch, tmp_path, argv, transport)
    [comment] = comments
    assert AGG.PANEL_MARKER in comment["body"]
    assert receipt["comment_body_sha256"] == hashlib.sha256(comment["body"].encode()).hexdigest()
    assert (receipt["delivery"], receipt["comment_created"]) == ("created", True)
    assert receipt["completed_operations"][-1] == "COMMENT_PUBLISH"
    assert "POST_VERIFY" in receipt["pending_operations"]
    assert (receipt["reason_code"], receipt["operation"]) == ("publish_budget_exhausted", "POST_VERIFY")
    assert any("POST_VERIFY" in error for error in receipt["self_heal_errors"])
