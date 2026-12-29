"""Latest-ledger follow-up decisions and their gate-v2 shell contract."""
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from _gate_aggregator_support import _module as _load_aggregate
from test_review_ledger import _live_record_audit
import yaml

ROOT = Path(__file__).resolve().parents[1]
AGGREGATOR_DIR = ROOT / ".github" / "actions" / "gate-aggregator"
WORKFLOW = ROOT / ".github" / "workflows" / "gate-v2.yml"
PRODUCER_FIXTURE = ROOT / "tests" / "fixtures" / "followup_round" / "previous-findings.json"
INJECT_STEP_NAME = "Inject previous-round findings into primary review context"
PREVIOUS_JSON_EXPR = "${RUNNER_TEMP}/previous-findings.json"
REVIEW_JSON_EXPR = "${RUNNER_TEMP}/previous-findings-review.json"
INJECT_DEGRADE_JSON = '{"available": false, "detail": "inject-step-failed", "findings": [], "dispositions": []}'

H3, H4 = (f"{n:02x}" * 20 for n in (3, 4))


def _module(name, path):
    existing = sys.modules.get(name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


if str(AGGREGATOR_DIR) not in sys.path:
    sys.path.insert(0, str(AGGREGATOR_DIR))
CONV = _module("gate_convergence_from_aggregate", AGGREGATOR_DIR / "convergence.py")
FUP = _module("gate_followup_round", AGGREGATOR_DIR / "followup_round.py")


API = "https://api.github.com/repos/example/fixture"
LIST_PAGE = "/actions/runs?event=pull_request&per_page=100&page={}"
LIST = API + LIST_PAGE.format(1)


def _response(payload):
    return io.BytesIO(json.dumps(payload).encode())


def _run(run_id, workflow_id=9, *, attempt=1, pr=42):
    return {"id": run_id, "workflow_id": workflow_id, "run_attempt": attempt, "pull_requests": [
        {"number": pr, "base": {"repo": {"id": 123}}, "head": {"repo": {"id": 123}}},
    ]}


def _jobs(run_id, *names, conclusion="success", url="jobs"):
    return (f"/actions/runs/{run_id}/{url}?per_page=100", {"total_count": len(names), "jobs": [
        {"run_id": run_id, "run_attempt": 1, "status": "completed", "conclusion": conclusion, "name": name}
        for name in names
    ]})


@pytest.fixture
def github(monkeypatch):
    """Runs/Jobs metadata routes for the freshness check; records every path."""
    routes = {LIST: {"total_count": 3, "workflow_runs": [_run(400), _run(300), _run(200)]}}
    requests, timeouts = [], []

    def transport(request, timeout):
        assert request.get_header("Authorization") == "Bearer fixture-token"
        assert "/artifacts" not in request.full_url, request.full_url
        requests.append(request.full_url.removeprefix(API))
        timeouts.append(timeout)
        value = routes[request.full_url]
        if isinstance(value, Exception):
            raise value
        return _response(value)

    monkeypatch.setenv("GITHUB_TOKEN", "fixture-token")
    monkeypatch.setattr(urllib.request, "urlopen", transport)
    return routes, requests, timeouts


def _reviewed_run(routes, run_id):
    """Routes for an intermediate run whose primary job really executed."""
    routes[f"{API}/actions/runs/{run_id}"] = {
        "id": run_id, "event": "pull_request", "status": "completed", "conclusion": "success", "run_attempt": 1,
    }
    # The draft proof reads per-attempt jobs; the name check reads the run's jobs.
    for url in ("attempts/1/jobs", "jobs"):
        path, payload = _jobs(run_id, "gate / primary", url=url)
        routes[API + path] = payload


def _draft_non_producer(routes, run_id):
    routes[f"{API}/actions/runs/{run_id}"] = {
        "id": run_id, "event": "pull_request", "status": "completed", "conclusion": "success", "run_attempt": 1,
    }
    path, payload = _jobs(
        run_id, "gate / gate (draft)", "gate / primary", "gate / quality", conclusion="skipped", url="attempts/1/jobs",
    )
    routes[API + path] = payload


def _resolve(path, *, run_id=400, head_sha=H4, token="fixture-token"):
    return FUP.resolve_followup_round(
        run_id=run_id, head_sha=head_sha, previous_json=str(path),
        repository="example/fixture", pr_number=42, token=token,
    )


def _cli(*, carry, run_id="400", head_sha=H4):
    return FUP.main([
        "--repository", "example/fixture", "--repository-id", "123", "--pr-number", "42",
        "--run-id", run_id, "--tier", "personal", "--head-sha", head_sha,
        "--previous-json", str(carry),
    ])


@pytest.fixture
def latest_carry(tmp_path, monkeypatch):
    aggregate = _load_aggregate()
    output = tmp_path / "previous-findings.json"

    def produce(*, ledger_run_id=300, head_sha=H3, silo_status=0):
        calls = []

        def silo_cli(argv, timeout):
            calls.append(argv[:3])
            if silo_status == 0:
                assert argv[0] == "get"
                Path(argv[argv.index("--dest") + 1]).write_text(json.dumps({
                    "schema_version": 2, "pr_number": 42,
                    "head_sha": head_sha, "run_id": ledger_run_id, "run_attempt": 1,
                    "primary_identity": {
                        "repository_id": 123, "pr": 42, "head_sha": head_sha,
                        "run_id": ledger_run_id, "run_attempt": 1,
                    },
                    "review": {"verdict": "pass", "result": {"findings": []}},
                }), encoding="utf-8")
            return subprocess.CompletedProcess(argv, silo_status, stdout="", stderr="")

        monkeypatch.setattr(aggregate, "_silo_configured", lambda: True)
        monkeypatch.setattr(aggregate, "_silo_cli", silo_cli)
        monkeypatch.setattr(aggregate, "_silo_objects_under", lambda *args: [])
        assert aggregate.main([
            "--render-previous-context", "--repository-id", "123", "--pr-number", "42",
            "--run-id", "400", "--run-attempt", "2", "--previous-json", str(output),
        ]) == 0
        assert calls == [["get", "--key", "d30/123/codex-review-ledger-latest-v1-123-pr42/ledger.jsonl"]]
        return output

    return produce


def test_first_round_uses_real_absent_carry(latest_carry):
    output = latest_carry(silo_status=2)
    payload = json.loads(output.read_bytes())
    assert payload["available"] is False and payload["detail"] == "silo-ledger-latest-absent"
    assert _resolve(output) == "action=none"


def test_followup_uses_real_latest_carry(latest_carry):
    output = latest_carry()
    before = output.read_bytes()
    payload = json.loads(before)
    assert payload["previous_run_id"] == 300 and payload["open_findings"] == []
    assert _resolve(output, head_sha=H3) == "action=skip reason=same_head"
    assert output.read_bytes() == before


def test_same_run_uses_real_prior_attempt_carry(latest_carry):
    output = latest_carry(ledger_run_id=400)
    assert json.loads(output.read_bytes())["previous_run_id"] == 400
    assert _resolve(output) == "action=none"


def test_future_ledger_stays_degraded(latest_carry):
    output = latest_carry(ledger_run_id=401)
    assert json.loads(output.read_bytes())["detail"] == "silo-ledger-latest-not-prior"
    assert _resolve(output) == "action=skip reason=carry_missing"


def test_bad_or_missing_carry_fails_open(latest_carry):
    output = latest_carry(silo_status=1)
    assert json.loads(output.read_bytes())["available"] is False
    assert _resolve(output) == "action=skip reason=carry_missing"
    output.unlink()
    assert _resolve(output) == "action=skip reason=carry_missing"
    for bad in (b"{", b"\xff", b"[]", b"true", b'{"available":false,"detail":[]}',
                b'{"available":1,"open_findings":[]}', b'{"available":true,"open_findings":null}'):
        output.write_bytes(bad)
        assert _resolve(output) == "action=skip reason=carry_missing", bad


@pytest.mark.parametrize("detail", ["no_previous_ledger", "not_found", "same_run"])
def test_first_round_detail_aliases(tmp_path, detail):
    path = tmp_path / "previous-findings.json"
    path.write_text(json.dumps({"available": False, "detail": detail}), encoding="utf-8")
    assert _resolve(path) == "action=none"


def test_invalid_head_and_run_id_alias(latest_carry):
    output = latest_carry(head_sha="invalid")
    assert _resolve(output) == "action=skip reason=prev_head_unavailable"
    payload = json.loads(output.read_bytes())
    payload["run_id"] = payload.pop("previous_run_id")
    payload["run_attempt"] = payload.pop("previous_run_attempt")
    output.write_text(json.dumps(payload), encoding="utf-8")
    assert _resolve(output, run_id=300) == "action=none"


def test_followup_enables_only_the_latest_prior_round(latest_carry, github):
    routes, requests, timeouts = github
    output = latest_carry()
    assert _resolve(output) == f"action=enable prev_head_sha={H3}"
    assert requests == [LIST_PAGE.format(1)]
    assert timeouts and all(0 < timeout <= FUP._MODELS.GITHUB_API_TIMEOUT_SECONDS for timeout in timeouts)


def test_stale_ledger_pointer_fails_open_to_full_review(latest_carry, github):
    # Run 350 reviewed a newer head but never uploaded its ledger, so the
    # pointer still names run 300: its carry cannot stand for round 350.
    routes, requests, _ = github
    output = latest_carry()
    routes[LIST]["workflow_runs"] = [_run(400), _run(350), _run(300)]
    _reviewed_run(routes, 350)
    assert _resolve(output) == "action=skip reason=stale_ledger"
    assert requests == [
        LIST_PAGE.format(1), "/actions/runs/350", "/actions/runs/350/attempts/1/jobs?per_page=100",
        "/actions/runs/350/jobs?per_page=100",
    ]
    assert _resolve(output, head_sha=H3) == "action=skip reason=same_head"


def test_intermediate_draft_non_producer_does_not_make_the_pointer_stale(latest_carry, github):
    routes, requests, _ = github
    output = latest_carry()
    routes[LIST]["workflow_runs"] = [_run(400), _run(350), _run(300), _run(250)]
    _draft_non_producer(routes, 350)
    assert _resolve(output) == f"action=enable prev_head_sha={H3}"
    assert requests == [
        LIST_PAGE.format(1), "/actions/runs/350", "/actions/runs/350/attempts/1/jobs?per_page=100",
    ]


def test_rerun_of_the_ledger_round_makes_the_pointer_stale(latest_carry, github):
    # Attempt 2 of run 300 reviewed again; the snapshot only carries attempt 1.
    routes, requests, _ = github
    output = latest_carry()
    routes[LIST]["workflow_runs"] = [_run(400), _run(300, attempt=2)]
    assert _resolve(output) == "action=skip reason=stale_ledger"
    assert requests == [LIST_PAGE.format(1)]


def test_review_run_from_another_workflow_is_not_hidden(latest_carry, github):
    routes, requests, _ = github
    output = latest_carry()
    # gate-v2.yml carries a different workflow id than the caller's ci.yml.
    routes[LIST]["workflow_runs"] = [_run(400), _run(350, workflow_id=310062982), _run(300)]
    _reviewed_run(routes, 350)
    assert _resolve(output) == "action=skip reason=stale_ledger"


def test_unrelated_ci_run_between_rounds_does_not_make_the_pointer_stale(latest_carry, github):
    routes, requests, _ = github
    output = latest_carry()
    routes[LIST]["workflow_runs"] = [_run(400), _run(350, workflow_id=310062981), _run(300)]
    routes[f"{API}/actions/runs/350"] = {
        "id": 350, "event": "pull_request", "status": "completed", "conclusion": "success", "run_attempt": 1,
    }
    for url in ("attempts/1/jobs", "jobs"):
        path, payload = _jobs(350, "test", "actionlint", url=url)
        routes[API + path] = payload
    assert _resolve(output) == f"action=enable prev_head_sha={H3}"
    assert requests == [
        LIST_PAGE.format(1), "/actions/runs/350", "/actions/runs/350/attempts/1/jobs?per_page=100",
        "/actions/runs/350/jobs?per_page=100",
    ]


@pytest.mark.parametrize("kind", [
    "http-error", "no-token", "no-run-pointer", "no-attempt-pointer", "run-attempt-missing",
    "pointer-not-listed", "page-limit",
])
def test_unverifiable_freshness_fails_open(latest_carry, github, kind, capsys):
    routes, requests, _ = github
    output = latest_carry()
    capsys.readouterr()
    token = "fixture-token"
    expected_requests = [LIST_PAGE.format(1)]
    stderr = ""
    if kind == "http-error":
        routes[LIST] = HTTPError(LIST, 503, "unavailable", None, None)
        stderr = "GATE-FOLLOWUP-FRESHNESS-UNAVAILABLE reason=HTTPError\n"
    elif kind == "page-limit":
        # Five full pages, none reaching run 300: the pointer cannot be confirmed.
        for page in range(1, 6):
            routes[API + LIST_PAGE.format(page)] = {
                "total_count": 600, "workflow_runs": [_run(1000 - 100 * page - n, pr=7) for n in range(100)],
            }
        expected_requests = [LIST_PAGE.format(page) for page in range(1, 6)]
    elif kind == "pointer-not-listed":
        routes[LIST]["workflow_runs"] = [_run(400), _run(250)]
    elif kind == "no-token":
        token, expected_requests = "", []
    elif kind == "no-run-pointer":
        payload = json.loads(output.read_bytes())
        del payload["previous_run_id"]
        output.write_text(json.dumps(payload), encoding="utf-8")
        expected_requests = []
    elif kind == "no-attempt-pointer":
        payload = json.loads(output.read_bytes())
        del payload["previous_run_attempt"]
        output.write_text(json.dumps(payload), encoding="utf-8")
        expected_requests = []
    else:
        run = _run(300)
        del run["run_attempt"]
        routes[LIST]["workflow_runs"] = [_run(400), run]
    assert _resolve(output, token=token) == "action=skip reason=history_unavailable"
    assert requests == expected_requests
    out = capsys.readouterr()
    assert (out.out, out.err) == ("", stderr)


@pytest.mark.parametrize("elapsed_per_request", [7.0, 16.0])
def test_freshness_budget_exhaustion_stops_all_further_requests(
    latest_carry, github, monkeypatch, capsys, elapsed_per_request,
):
    routes, requests, timeouts = github
    output = latest_carry()
    routes[LIST]["workflow_runs"] = [_run(400), _run(350), _run(300)]
    _reviewed_run(routes, 350)
    clock = [100.0]
    monkeypatch.setattr(FUP, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(FUP, "FOLLOWUP_FRESHNESS_BUDGET_SECONDS", 15.0)

    fixture_transport = urllib.request.urlopen

    def slow_transport(request, timeout):
        clock[0] += elapsed_per_request
        return fixture_transport(request, timeout)

    monkeypatch.setattr(urllib.request, "urlopen", slow_transport)
    capsys.readouterr()
    assert _resolve(output) == "action=skip reason=history_unavailable"
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err == "GATE-FOLLOWUP-FRESHNESS-UNAVAILABLE reason=budget_exhausted\n"
    # Every request is capped by the remaining budget; none follows exhaustion.
    assert all(0 < timeout <= 15.0 for timeout in timeouts)
    assert requests == (
        [LIST_PAGE.format(1)] if elapsed_per_request > 15.0
        else [LIST_PAGE.format(1), "/actions/runs/350"] if elapsed_per_request > 7.5
        else [LIST_PAGE.format(1), "/actions/runs/350", "/actions/runs/350/attempts/1/jobs?per_page=100"]
    )


def test_cli_stdout_is_exactly_one_action_line_without_history_io(tmp_path, latest_carry, monkeypatch):
    carry = latest_carry()
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    entry = AGGREGATOR_DIR / "followup_round.py"
    proc = subprocess.run(
        [sys.executable, "-I", "-c", """
import runpy, sys

def guard(event, args):
    if event.startswith(('socket.', 'subprocess.')) or event == 'os.system':
        raise SystemExit(f'unexpected follow-up I/O: {event}')
    if event == 'open' and isinstance(args[0], str) and args[0].endswith('/aggregate.py'):
        raise SystemExit('follow-up tried to load aggregate.py')

sys.addaudithook(guard)
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name='__main__')
""", str(entry), "--repository", "zlxlabs/gate", "--repository-id", "123",
         "--pr-number", "42", "--run-id", "400", "--tier", "personal",
         "--head-sha", H4, "--previous-json", str(carry)],
        capture_output=True, text=True, timeout=60,
    )
    # No token means freshness cannot be checked: no network, full review.
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == "action=skip reason=history_unavailable\n"
    assert proc.stderr == ""


def test_cli_enables_fresh_pointer_from_runs_metadata_only(latest_carry, github, capsys):
    routes, requests, _ = github
    carry = latest_carry()
    capsys.readouterr()
    assert _cli(carry=carry) == 0
    out = capsys.readouterr()
    assert out.out == f"action=enable prev_head_sha={H3}\n" and out.err == ""
    assert requests == [LIST_PAGE.format(1)]


def test_producer_fixture_bytes_carry_open_findings_and_enable_treatment(tmp_path, github):
    # Producer contract: the committed fixture is the actual
    # --render-previous-context output bytes (generated through AGG.main on a
    # synthetic saas blocking-matrix ledger); its top-level open_findings is
    # the merge-blocking subset of findings no approved receipt released
    # (fp releases any covered finding; deferred releases only must_respond;
    # comment never blocks), and it enables follow-up treatment (gate-hub
    # _load_carry reads the same key).
    payload = json.loads(PRODUCER_FIXTURE.read_text(encoding="utf-8"))
    assert set(payload) == {
        "available", "detail", "head_sha", "findings", "dispositions", "open_findings",
    }
    assert payload["available"] is True and isinstance(payload["findings"], list)
    assert all(isinstance(item, dict) for item in payload["open_findings"])
    open_ids = {finding["id"] for finding in payload["open_findings"]}
    expected_open = {
        finding["id"] for finding in payload["findings"]
        if finding.get("gate_action") in {"block", "must_respond"}
    } - {"carry-fp-block", "carry-deferred-mr"}
    assert open_ids == expected_open
    assert "carry-comment-nit" not in open_ids
    assert "carry-mr-minor-open" in open_ids
    assert "carry-deferred-block" in open_ids
    # The committed bytes predate the run pointer, so freshness is unknowable.
    assert _resolve(PRODUCER_FIXTURE) == "action=skip reason=history_unavailable"
    carry = tmp_path / "previous-findings.json"
    carry.write_text(json.dumps({**payload, "previous_run_id": 300, "previous_run_attempt": 1}), encoding="utf-8")
    assert _resolve(carry) == f"action=enable prev_head_sha={payload['head_sha']}"


def _inject_step():
    raw = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return next(
        step for step in raw["jobs"]["primary"]["steps"]
        if step.get("name") == INJECT_STEP_NAME
    )


def _followup_shell_lines():
    lines = _inject_step()["run"].splitlines()
    start = next(i for i, line in enumerate(lines) if line.lstrip().startswith("followup_decision="))
    end = next(i for i, line in enumerate(lines) if line.strip() == "esac")
    return lines[start:end + 1]


def _carry_gate_rerun(head_sha):
    # Compact copy of test_gate_aggregator._gate_rerun: a counterevidence
    # gate_rerun block that passes _counterevidence_reason's allowlist.
    literal, pathspec = "locked-behavior", "src/lock.py"
    argv = ["git", "grep", "-n", "-F", "-e", literal, head_sha, "--", pathspec]
    excerpt = f"{pathspec}:1:{literal}"
    return {
        "argv": argv, "exit_code": 0, "match_count": 1,
        "stdout_sha256": hashlib.sha256(excerpt.encode("utf-8")).hexdigest(),
        "excerpt": excerpt,
    }


def _carry_receipt(repository_id, pr_number, head_sha, disposition, finding_id, **extra):
    payload = {
        "schema_version": CONV.DISPOSITION_RECEIPT_SCHEMA_VERSION, "kind": CONV.DISPOSITION_RECEIPT_KIND,
        "disposition": disposition, "repository_id": str(repository_id), "pr_number": pr_number,
        "head_sha": head_sha, "finding_id": finding_id,
        "reason": "carry fixture", "approver": "owner", "approver_id": 1,
        "approved_at": "2026-11-01T00:00:00Z", "triggering_actor": "owner",
        "triggering_actor_source": "session",
    }
    payload.update(extra)
    return payload


def _carry_producer_output(ledger, receipts, tmp_path, monkeypatch):
    """Run the real --render-previous-context CLI over a fake Silo holding
    ``ledger`` (the ledger-latest object) and ``receipts``; second consumer
    of the fake-silo producer drive (test_gate_aggregator keeps the PR1063
    variant). Returns (returncode, parsed payload)."""
    aggregate = _load_aggregate()
    repository_id = ledger["primary_identity"]["repository_id"]
    identity = aggregate.Identity(repository_id, ledger["head_sha"], ledger["run_id"], ledger["run_attempt"], ledger["pr_number"])
    ledger["primary_identity"] = {
        **_live_record_audit(), **ledger["primary_identity"], "pr": identity.pr, "tier": "saas",
    }
    ledger["primary_identity"].pop("pr_number")
    audit = {**ledger["primary_identity"], **ledger["review"]}
    scope, _ = aggregate._convergence_scope_from_audit(audit, identity)
    objects = [
        (aggregate._ledger_latest_key(repository_id, ledger["pr_number"]),
         json.dumps(ledger, ensure_ascii=False).encode("utf-8")),
    ]
    for receipt in receipts:
        receipt.update(epoch=CONV.derive_epoch(scope), audit_digest=CONV.canonical_audit_digest(audit))
        name = CONV.disposition_receipt_artifact_name(CONV.parse_disposition_receipt(receipt))
        objects.append((
            f"{aggregate.SILO_DISPOSITION_TIER}/{repository_id}/{name}/{name}.json",
            json.dumps(receipt, ensure_ascii=False).encode("utf-8"),
        ))
    by_key = dict(objects)

    def fake_silo_cli(argv, timeout_s):
        if argv[0] == "list":
            raise AssertionError("previous-round findings must not list Silo objects")
        key = argv[argv.index("--key") + 1]
        dest = argv[argv.index("--dest") + 1]
        body = by_key.get(key)
        if body is None:
            return subprocess.CompletedProcess(argv, 2, stdout="", stderr="Silo object not found")
        Path(dest).write_bytes(body)
        return subprocess.CompletedProcess(argv, 0, stdout=dest, stderr="")

    monkeypatch.setattr(aggregate, "_silo_configured", lambda: True)
    monkeypatch.setattr(aggregate, "_silo_cli", fake_silo_cli)
    monkeypatch.setattr(
        aggregate, "_silo_objects_under",
        lambda prefix, timeout_s: [(key, raw) for key, raw in objects if key.startswith(prefix)],
    )
    output = tmp_path / "previous-findings.json"
    rc = aggregate.main([
        "--render-previous-context",
        "--repository-id", str(repository_id),
        "--pr-number", str(ledger["pr_number"]),
        "--run-id", str(ledger["run_id"] + 100),
        "--run-attempt", str(ledger["run_attempt"]),
        "--previous-json", str(output),
    ])
    return rc, json.loads(output.read_text(encoding="utf-8"))


def test_render_previous_context_blocking_matrix_carry_semantics(tmp_path, monkeypatch):
    """Blocking-matrix-v1 carry (gate-hub review-followup-incremental 2.1):
    merge-blocking is gate_action-driven; deferred releases only
    must_respond, false-positive releases any covered finding, and
    comment-level findings never carry."""
    head = "c10f2" * 8
    findings = [
        {"id": "carry-mr-minor-open", "severity": "minor", "file": "src/export.py", "line": 10,
         "category": "correctness", "issue": "saas minor must_respond blocks merge",
         "acceptance": "fix or respond", "gate_action": "must_respond"},
        {"id": "carry-comment-nit", "severity": "nit", "file": "src/style.py", "line": 20,
         "category": "style", "issue": "comment level never blocks", "acceptance": "n/a",
         "gate_action": "comment"},
        {"id": "carry-fp-block", "severity": "major", "file": "src/lock.py", "line": 30,
         "category": "correctness", "issue": "released by false-positive receipt",
         "acceptance": "n/a", "gate_action": "block", "trigger_kind": "inferred"},
        {"id": "carry-deferred-mr", "severity": "minor", "file": "src/queue.py", "line": 40,
         "category": "reliability", "issue": "released by deferred receipt",
         "acceptance": "n/a", "gate_action": "must_respond"},
        {"id": "carry-deferred-block", "severity": "major", "file": "src/lease.py", "line": 50,
         "category": "correctness", "issue": "deferred cannot release a block finding",
         "acceptance": "n/a", "gate_action": "block"},
    ]
    ledger = {
        "schema_version": 2, "pr_number": 77, "run_id": 300, "run_attempt": 1,
        "head_sha": head,
        "primary_identity": {
            "repository_id": 301, "pr_number": 77, "run_id": 300, "run_attempt": 1,
            "head_sha": head,
        },
        "review": {
            "status": "fail", "verdict": "fail",
            "blocking_matrix": {"version": 1, "tier": "saas"},
            "result": {"verdict": "fail", "findings": findings},
        },
    }
    fp = _carry_receipt(
        301, 77, head, "false-positive", "carry-fp-block",
        counterevidence={
            "command": "git grep -n -F -e locked-behavior",
            "output": "src/lock.py:1:locked-behavior", "result": "refuted",
            "pointer": "src/lock.py:1", "gate_rerun": _carry_gate_rerun(head),
        },
    )
    deferred_mr = _carry_receipt(301, 77, head, "deferred", "carry-deferred-mr", tracking_issue="#77")
    deferred_block = _carry_receipt(301, 77, head, "deferred", "carry-deferred-block", tracking_issue="#78")
    rc, payload = _carry_producer_output(ledger, [fp, deferred_mr, deferred_block], tmp_path, monkeypatch)

    assert rc == 0
    assert payload["available"] is True and payload["head_sha"] == head
    assert payload["findings"] == findings  # findings stays verbatim
    open_ids = [finding["id"] for finding in payload["open_findings"]]
    assert "carry-mr-minor-open" in open_ids  # saas minor must_respond blocks merge
    assert "carry-deferred-block" in open_ids  # deferred releases only must_respond
    assert "carry-comment-nit" not in open_ids  # comment level never carries
    assert "carry-fp-block" not in open_ids  # false-positive receipt releases
    assert "carry-deferred-mr" not in open_ids  # deferred receipt releases must_respond
    mr_open = next(f for f in payload["open_findings"] if f["id"] == "carry-mr-minor-open")
    assert mr_open["gate_action"] == "must_respond" and mr_open["severity"] == "minor"
    assert {"id", "severity", "file", "line", "issue", "gate_action"} <= set(mr_open)


def test_render_previous_context_legacy_carry_deferred_does_not_release(tmp_path, monkeypatch, capsys):
    """Legacy audit (no blocking_matrix): carry is P1-severity-only and a
    deferred receipt releases nothing."""
    head = "1e6a" * 10
    findings = [
        {"id": "carry-legacy-blocker-open", "severity": "blocker", "file": "src/core.py", "line": 1,
         "category": "correctness", "issue": "unreleased blocker stays in carry", "acceptance": "fix"},
        {"id": "carry-legacy-minor", "severity": "minor", "file": "src/minor.py", "line": 2,
         "category": "style", "issue": "legacy minor never carries", "acceptance": "n/a"},
        {"id": "carry-legacy-blocker-deferred", "severity": "blocker", "file": "src/old.py", "line": 3,
         "category": "correctness", "issue": "deferred cannot release a legacy P1", "acceptance": "n/a"},
    ]
    ledger = {
        "schema_version": 2, "pr_number": 78, "run_id": 301, "run_attempt": 1,
        "head_sha": head,
        "primary_identity": {
            "repository_id": 301, "pr_number": 78, "run_id": 301, "run_attempt": 1,
            "head_sha": head,
        },
        "review": {"status": "fail", "verdict": "fail",
                   "result": {"verdict": "fail", "findings": findings}},
    }
    deferred = _carry_receipt(301, 78, head, "deferred", "carry-legacy-blocker-deferred", tracking_issue="#79")
    rc, payload = _carry_producer_output(ledger, [deferred], tmp_path, monkeypatch)
    out = capsys.readouterr().out

    assert rc == 0
    assert {finding["id"] for finding in payload["open_findings"]} == {
        "carry-legacy-blocker-open", "carry-legacy-blocker-deferred",
    }
    assert all("gate_action" not in finding for finding in payload["open_findings"])
    assert "GATE-PREVIOUS-DISPOSITIONS: kept=0 dropped=1" in out


def test_inject_step_wires_followup_env_and_skipped_line():
    step = _inject_step()
    run = step["run"]
    assert WORKFLOW.read_text(encoding="utf-8").count("GATE-FOLLOWUP-SKIPPED") >= 1
    assert 'python3 _gate-silo-src/.github/actions/gate-aggregator/followup_round.py' in run
    assert f'--previous-json "{PREVIOUS_JSON_EXPR}"' in run
    # The ledger snapshot stays on previous-findings.json for followup and
    # annotate. review-primary reads the projection file only.
    assert f'--review-previous-json "{REVIEW_JSON_EXPR}"' in run
    assert run.count(PREVIOUS_JSON_EXPR) == 3
    assert run.count(REVIEW_JSON_EXPR) == 5
    assert f"{INJECT_DEGRADE_JSON}' > \"{PREVIOUS_JSON_EXPR}\"" in run
    assert f"{INJECT_DEGRADE_JSON}' > \"{REVIEW_JSON_EXPR}\"" in run
    export = f'echo "REVIEW_PREVIOUS_ROUND_PATH={REVIEW_JSON_EXPR}" >> "$GITHUB_ENV"'
    assert export in run
    assert 'echo "REVIEW_FOLLOWUP_MODE=treatment" >> "$GITHUB_ENV"' in run
    assert 'echo "REVIEW_PREV_HEAD_SHA=${followup_line#*prev_head_sha=}" >> "$GITHUB_ENV"' in run
    assert 'echo "GATE-FOLLOWUP-SKIPPED reason=${followup_line#action=skip reason=}"' in run
    assert "REVIEW_FOLLOWUP_MODE" not in (step.get("env") or {})
    sparse = step["env"]["GATE_CHECKOUT_SPARSE"].splitlines()
    assert any(
        path == ".github/actions/gate-aggregator/followup_round.py"
        or path.rstrip("/") == ".github/actions/gate-aggregator"
        for path in (line.strip() for line in sparse)
    ), sparse
    for key, expr in (
        ("GH_TOKEN", "${{ github.token }}"),
        ("HEAD_SHA", "${{ github.event.pull_request.head.sha }}"),
        ("REPOSITORY", "${{ github.repository }}"),
        ("TIER", "${{ inputs.tier }}"),
    ):
        assert step["env"][key] == expr
    review = next(
        s for s in yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["primary"]["steps"]
        if s.get("name") == "Run review-primary"
    )
    assert "REVIEW_FOLLOWUP_MODE" not in (review.get("env") or {})
    assert "REVIEW_PREV_HEAD_SHA" not in (review.get("env") or {})


def _run_shell_block(tmp_path, *, fake_line, stub_exit=0, name="case"):
    workspace = tmp_path / name
    stub_dir = workspace / "_gate-silo-src" / ".github" / "actions" / "gate-aggregator"
    stub_dir.mkdir(parents=True, exist_ok=True)
    (stub_dir / "followup_round.py").write_text(
        "import os, sys\n"
        "print(os.environ['FOLLOWUP_FAKE_LINE'])\n"
        f"sys.exit({stub_exit})\n",
        encoding="utf-8",
    )
    github_env = workspace / "github-env.txt"
    runner_temp = workspace / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    script = workspace / "block.sh"
    script.write_text(
        "set -euo pipefail\n" + "\n".join(_followup_shell_lines()) + "\n", encoding="utf-8",
    )
    env = {
        **os.environ,
        "GITHUB_ENV": str(github_env), "RUNNER_TEMP": str(runner_temp),
        "REPOSITORY": "zlxlabs/gate", "REPOSITORY_ID": "123", "PR_NUMBER": "42",
        "RUN_ID": "400", "TIER": "personal", "HEAD_SHA": H4,
        "FOLLOWUP_FAKE_LINE": fake_line,
    }
    proc = subprocess.run(["bash", str(script)], cwd=workspace, env=env, capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    exported = github_env.read_text(encoding="utf-8") if github_env.exists() else ""
    return proc.stdout, exported


def test_shell_block_exports_pair_on_enable_and_skips_loudly_otherwise(tmp_path):
    stdout, exported = _run_shell_block(tmp_path, fake_line=f"action=enable prev_head_sha={H3}", name="enable")
    assert stdout == ""
    assert exported == f"REVIEW_FOLLOWUP_MODE=treatment\nREVIEW_PREV_HEAD_SHA={H3}\n"

    stdout, exported = _run_shell_block(tmp_path, fake_line="action=skip reason=carry_missing", name="skip")
    assert stdout == "GATE-FOLLOWUP-SKIPPED reason=carry_missing\n"
    assert exported == ""

    stdout, exported = _run_shell_block(tmp_path, fake_line="action=none", name="none")
    assert stdout == "" and exported == ""

    stdout, exported = _run_shell_block(tmp_path, fake_line="unreachable", stub_exit=1, name="crash")
    assert stdout == "GATE-FOLLOWUP-SKIPPED reason=decision_cli_failed\n"
    assert exported == ""
