"""Regression for Runs/Jobs evidence and the terminal-to-follow-up boundary (#491)."""
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from urllib.error import HTTPError

import pytest
import yaml

from test_followup_round import PRODUCER_FIXTURE
from test_gate_aggregator import AGG, IDENTITY, MODULE_PATH, _cli_args, _valid_scoped_primary_record

WORKFLOW = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "gate-v2.yml"
REPO = "zlxlabs/gate"
REPO_ID = IDENTITY.repository_id
PR = IDENTITY.pr
CURRENT = IDENTITY.run_id
API = f"https://api.github.com/repos/{REPO}"
RUNS = f"{API}/actions/runs"
LIST = f"{RUNS}?event=pull_request&branch=topic&per_page=100"
FOLLOWUP_LIST = f"{RUNS}?event=pull_request&per_page=100&page=1"
REPOSITORY = {"id": REPO_ID}


def _association(number, *, head_repo=REPOSITORY):
    return {"number": number, "base": {"repo": REPOSITORY}, "head": {"repo": head_repo}}


def _run(run_id, *pulls):
    return {"id": run_id, "workflow_id": 70, "run_attempt": 1, "repository": REPOSITORY,
            "head_repository": REPOSITORY, "pull_requests": list(pulls)}


def _jobs(run_id, *, attempt=1, **updates):
    job = {"run_id": run_id, "run_attempt": attempt, "name": "gate / gate (draft)",
           "status": "completed", "conclusion": "skipped"}
    return {"total_count": 1, "jobs": [{**job, **updates}]}


def _routes(*runs):
    return {
        f"{API}/pulls/{PR}": {"head": {"ref": "topic"}, "base": {"repo": REPOSITORY}},
        LIST: {"total_count": len(runs), "workflow_runs": list(runs)},
        # followup_round.py lists repo-wide pull_request runs instead of the branch.
        FOLLOWUP_LIST: {"total_count": len(runs), "workflow_runs": list(runs)},
    }


@pytest.fixture
def load_history(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("SILO_ENDPOINT", "test-endpoint")
    monkeypatch.setattr(AGG, "_silo_cli", lambda argv, timeout: subprocess.CompletedProcess(argv, 0, "", ""))

    def load(routes):
        def github_json(*, token, url):
            assert token == "test-token"
            budget = AGG._ACTIVE_PUBLISH_BUDGET.get()
            assert budget.current_operation == "HISTORY_RECONSTRUCTION" and budget.timeout() > 0
            assert "/artifacts" not in url
            value = routes[url]
            if isinstance(value, Exception):
                raise value
            return value

        monkeypatch.setattr(AGG, "_github_json", github_json)
        return AGG._load_pr_convergence_history(
            repository=REPO, repository_id=REPO_ID, pr_number=PR, current_run_id=CURRENT,
        )

    return load


@pytest.mark.parametrize("kind", ["other", "empty", "missing", "fork", "head-conflict", "includes-current", "duplicate-conflict"])
def test_history_requires_unambiguous_same_repo_other_pr(load_history, kind):
    other = _run(501, _association(PR + 1))
    # Establish that dropping is possible before checking every reason to keep.
    status, _, history = load_history(_routes(_run(CURRENT), other))
    assert (status, history.target_run_ids) == ("available", (CURRENT,))

    variants = {
        "other": [other, other],
        "empty": [_run(501)],
        "missing": [{key: value for key, value in other.items() if key != "pull_requests"}],
        "fork": [_run(501, _association(PR + 1, head_repo={"id": 987}))],
        "head-conflict": [{**other, "head_repository": {"id": 987}}],
        "includes-current": [_run(501, _association(PR + 1), _association(PR))],
        "duplicate-conflict": [other, _run(501, _association(PR + 2))],
    }
    routes = _routes(_run(CURRENT), *variants[kind])
    routes[f"{RUNS}/501"] = {"id": 501, "status": "completed", "conclusion": "failure"}
    status, _, history = load_history(routes)
    expected = ("available", (CURRENT,)) if kind == "other" else ("history_unavailable", (CURRENT, 501))
    assert (status, history.target_run_ids) == expected

    capped = _routes(_run(CURRENT), *(_run(600 + n, _association(PR + 1)) for n in range(50)))
    assert load_history(capped)[2].incomplete_reasons[0].startswith("history truncated:")
    partial = _routes(_run(CURRENT), other)
    partial[LIST]["total_count"] = 3
    assert load_history(partial)[2].incomplete_reasons[0].startswith("history truncated:")


@pytest.mark.parametrize("name", [
    "gate (draft)", "gate / gate (draft)",
    # agent-config#9689 run 49153653677: Jobs API reported the caller job
    # name with the draft suffix expression still unevaluated.
    "gate / gate${{ ((github.event.pull_request.draft && ' (draft)') || '') }}",
])
def test_history_excludes_only_proven_skipped_aggregate_attempts(load_history, name):
    routes = _routes(_run(CURRENT), _run(501, _association(PR)))
    run_url = f"{RUNS}/501"
    jobs_url = f"{run_url}/attempts/1/jobs?per_page=100"
    routes[run_url] = {"id": 501, "event": "pull_request", "status": "completed",
                       "conclusion": "success", "run_attempt": 1}
    # Positive non-producer proof: primary and quality must also be present
    # and skipped; the gate draft/template name alone only locates the job.
    routes[jobs_url] = {"total_count": 3, "jobs": [
        *_jobs(501, name=name)["jobs"],
        *_jobs(501, name="gate / primary")["jobs"],
        *_jobs(501, name="gate / quality")["jobs"],
    ]}
    status, ids, history = load_history(routes)
    assert (status, ids, history.target_run_ids) == ("available", (), (CURRENT,))

    for bad in (
        _jobs(501, conclusion="success"), _jobs(501, conclusion="cancelled"),
        _jobs(501, conclusion="failure"), _jobs(501, status="in_progress"),
        _jobs(501, name="gate / primary"), _jobs(501, run_attempt=2), _jobs(502),
        {**_jobs(501), "total_count": 2}, {"jobs": _jobs(501)["jobs"]}, {"total_count": 0, "jobs": []},
        {"total_count": 2, "jobs": [*_jobs(501)["jobs"], *_jobs(501, name="gate (draft)")["jobs"]]},
        HTTPError(jobs_url, 404, "not found", None, None),
        HTTPError(jobs_url, 503, "unavailable", None, None),
    ):
        status, _, history = load_history({**routes, jobs_url: bad})
        assert (status, history.target_run_ids) == ("history_unavailable", (CURRENT, 501)), bad
    for conclusion in ("cancelled", "failure"):
        assert load_history({**routes, run_url: {**routes[run_url], "conclusion": conclusion}})[0] == "history_unavailable"
    skipped_jobs = [
        _jobs(501, attempt=2, name=job_name)["jobs"][0] for job_name in (name, "quality", "gate / primary")
    ]
    rerun = {**routes, run_url: {**routes[run_url], "run_attempt": 2},
             f"{run_url}/attempts/2/jobs?per_page=100": {"total_count": len(skipped_jobs), "jobs": skipped_jobs}}
    assert load_history(rerun)[0] == "available"
    assert load_history({**rerun, jobs_url: _jobs(501, conclusion="success")})[0] == "history_unavailable"


@pytest.mark.parametrize("gate_name, prerequisite, status, conclusion", [
    ("gate", None, "completed", "skipped"),
    ("gate / gate", None, "completed", "skipped"),
    *(("gate (draft)", job_name, status, conclusion)
      for job_name in ("quality", "gate / quality", "primary", "gate / primary")
      for status, conclusion in (("completed", "success"), ("completed", "failure"),
                                 ("completed", "cancelled"), ("in_progress", "skipped"))),
])
def test_inconsistent_draft_jobs_keep_history_unavailable(
    load_history, capsys, gate_name, prerequisite, status, conclusion,
):
    routes = _routes(_run(CURRENT), _run(501, _association(PR)))
    run_url = f"{RUNS}/501"
    routes[run_url] = {"id": 501, "event": "pull_request", "status": "completed",
                       "conclusion": "success", "run_attempt": 1}
    jobs = _jobs(501, name=gate_name)["jobs"]
    if prerequisite is not None:
        jobs.extend(_jobs(501, name=prerequisite, status=status, conclusion=conclusion)["jobs"])
    routes[f"{run_url}/attempts/1/jobs?per_page=100"] = {"total_count": len(jobs), "jobs": jobs}

    result, ids, history = load_history(routes)
    assert (result, ids, history.target_run_ids) == ("history_unavailable", (), (CURRENT, 501))
    assert "GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=missing_silo_terminal" in capsys.readouterr().out


def test_gate_job_skip_condition_is_only_converted_to_draft():
    # Locks the reasoning in terminal_history._gate_skipped_for_draft: the
    # gate job runs under always() for every pull_request action except
    # converted_to_draft, so a skipped gate job (whose name is then the
    # unevaluated template) can only mean the draft conversion. If another
    # skip cause is ever added to this if, the template name stops being
    # draft proof and _gate_skipped_for_draft must be revisited.
    raw = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    gate_if = raw["jobs"]["gate"]["if"]
    assert gate_if == "${{ always() && (github.event_name != 'pull_request' || github.event.action != 'converted_to_draft') }}"
    assert "cancelled()" not in gate_if


TEMPLATE_GATE_NAME = "gate / gate${{ ((github.event.pull_request.draft && ' (draft)') || '') }}"


def _draft_job(name, *, conclusion="skipped", status="completed"):
    return {"run_id": 501, "run_attempt": 1, "name": name, "status": status, "conclusion": conclusion}


def _gate_skipped_for_draft(jobs):
    run_url = "https://api.github.com/repos/zlxlabs/agent-config/actions/runs/501"
    routes = {
        run_url: {"id": 501, "event": "pull_request", "status": "completed",
                  "conclusion": "success", "run_attempt": 1},
        f"{run_url}/attempts/1/jobs?per_page=100": {"total_count": len(jobs), "jobs": jobs},
    }

    class _Ports:
        @staticmethod
        def _github_json(*, token, url):
            return routes[url]

    return AGG._TERMINAL_HISTORY._gate_skipped_for_draft(
        token="t", repository="zlxlabs/agent-config", run_id=501, _ports=_Ports,
    )


def test_draft_non_producer_requires_present_skipped_primary_and_quality():
    # correctness-draft-template-is-not-draft-proof: the template name only
    # locates the gate job. Without a present, skipped primary (and
    # quality) job — missing, or executed with any non-skipped conclusion —
    # there is no positive proof the run could not produce a terminal
    # artifact, so it must stay history_incomplete. Positive shape first:
    # agent-config#9689 run 49153653677's real Jobs API payload (gate job
    # with the unevaluated template name, primary and quality present and
    # skipped) is a non-producer.
    jobs = [
        _draft_job("gate / classify_pr_paths", conclusion="success"),
        _draft_job(TEMPLATE_GATE_NAME),
        _draft_job("gate / quality"),
        _draft_job("gate / primary"),
    ]
    assert _gate_skipped_for_draft(jobs) is True
    bare = [_draft_job("gate (draft)"), _draft_job("quality"), _draft_job("primary")]
    assert _gate_skipped_for_draft(bare) is True
    assert _gate_skipped_for_draft([_draft_job(TEMPLATE_GATE_NAME), _draft_job("gate / quality")]) is False
    assert _gate_skipped_for_draft([_draft_job(TEMPLATE_GATE_NAME), _draft_job("gate / primary")]) is False
    jobs = [_draft_job(TEMPLATE_GATE_NAME), _draft_job("gate / quality"), _draft_job("gate / primary", conclusion="success")]
    assert _gate_skipped_for_draft(jobs) is False
    jobs = [_draft_job(TEMPLATE_GATE_NAME), _draft_job("gate / quality", conclusion="success"), _draft_job("gate / primary")]
    assert _gate_skipped_for_draft(jobs) is False


@pytest.mark.parametrize("result,quality,exit_code", [("pass", "success", 0), ("fail", "failure", 1)])
def test_real_terminal_producer_and_followup_consumer_keep_rounds_and_gate(tmp_path, monkeypatch, result, quality, exit_code):
    # Aggregate reads its unmodified terminal producer bytes back from Silo.
    # Follow-up shares only the Runs/Jobs metadata, not the Silo history: a
    # draft non-producer between the ledger round and this one keeps the carry
    # usable, while a run that may have reviewed a newer head makes it stale.
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    monkeypatch.setenv("SILO_ENDPOINT", "test-endpoint")
    monkeypatch.setenv("SILO_STORE", str(tmp_path / "silo.py"))
    monkeypatch.setenv("GATE491_TEST_ROOT", str(tmp_path))
    (tmp_path / "sitecustomize.py").write_text('''
import io, json, os, urllib.request
from pathlib import Path

def urlopen(request, *, timeout):
    assert request.get_header("Authorization") == "Bearer test-token"
    routes = json.loads((Path(os.environ["GATE491_TEST_ROOT"]) / "routes.json").read_bytes())
    return io.BytesIO(json.dumps(routes[request.full_url]).encode())

urllib.request.urlopen = urlopen
''')
    (tmp_path / "silo.py").write_text('''
import os, sys
from pathlib import Path
root = Path(os.environ["GATE491_TEST_ROOT"]) / "silo"
argv = sys.argv[1:]
if argv[0] == "list":
    prefix = argv[argv.index("--prefix") + 1]
    for path in sorted(root.glob("*/*/*/*")):
        key = path.relative_to(root).as_posix()
        if key.startswith(prefix):
            print(key)
else:
    assert argv[0] == "get"
    source = root / argv[argv.index("--key") + 1]
    Path(argv[argv.index("--dest") + 1]).write_bytes(source.read_bytes())
''')

    def route(*runs):
        (tmp_path / "routes.json").write_text(json.dumps(_routes(*runs)))

    def produce(identity, quality_result, expected_exit):
        audit = _valid_scoped_primary_record(head_sha=identity.head_sha, run_id=identity.run_id)
        prior_ids = [run["id"] for run in prior_runs if run["id"] < identity.run_id]
        audit["finding_relation"] = AGG.build_finding_relation([], {"available": bool(prior_ids), "findings": []})
        if prior_ids:
            audit["finding_relation"].update(history_status="available", previous_run_id=max(prior_ids))
        else:
            audit["finding_relation"].update(history_status="unknown", history_detail="silo-ledger-latest-absent")
        (audit_dir / "primary-review-audit.json").write_text(json.dumps(audit))
        proc = subprocess.run(
            [sys.executable, str(MODULE_PATH), *_cli_args(
                audit_dir, tmp_path / "summary.md", identity=identity, quality_result=quality_result,
                caller_checks="failed" if quality_result == "failure" else None,
            )], capture_output=True, text=True, timeout=30,
        )
        assert proc.returncode == expected_exit, proc.stdout + proc.stderr
        return (tmp_path / "gate-terminal.json").read_bytes()

    audit_dir = tmp_path / "audit"
    audit_dir.mkdir()
    prior_runs = []
    prev_head = json.loads(PRODUCER_FIXTURE.read_bytes())["head_sha"]
    for run_id, sha in zip((901, 902, 903), ("1" * 40, "2" * 40, prev_head), strict=True):
        prior_runs.append(_run(run_id, _association(PR)))
        route(*prior_runs)
        raw = produce(replace(IDENTITY, run_id=run_id, head_sha=sha), "success", 0)
        row = json.loads(raw)
        assert (row["kind"], row["run_id"], row["head_sha"], row["gate_result"]) == ("gate_terminal", run_id, sha, "pass")
        path = tmp_path / "silo" / "d30" / str(REPO_ID) / f"gate-terminal-v1-{REPO_ID}-{sha}-{run_id}-1" / "gate-terminal.json"
        path.parent.mkdir(parents=True)
        path.write_bytes(raw)

    baseline = _routes(*prior_runs, _run(CURRENT))
    mixed = _routes(*prior_runs, _run(CURRENT), _run(951, _association(PR + 1)), _run(952, _association(PR)))
    mixed[f"{RUNS}/952"] = {"id": 952, "event": "pull_request", "status": "completed", "conclusion": "success", "run_attempt": 1}
    mixed[f"{RUNS}/952/attempts/1/jobs?per_page=100"] = {"total_count": 3, "jobs": [
        *_jobs(952)["jobs"], *_jobs(952, name="gate / primary")["jobs"],
        *_jobs(952, name="gate / quality")["jobs"],
    ]}
    gap = {**mixed, LIST: _routes(*mixed[LIST]["workflow_runs"], _run(953, _association(PR)))[LIST],
           FOLLOWUP_LIST: _routes(*mixed[LIST]["workflow_runs"], _run(953, _association(PR)))[FOLLOWUP_LIST],
           # Not a draft non-producer: its gate job ran, so it may have reviewed.
           f"{RUNS}/953/jobs?per_page=100": _jobs(953, conclusion="success"),
           f"{RUNS}/953": {"id": 953, "event": "pull_request", "status": "completed", "conclusion": "success", "run_attempt": 1},
           f"{RUNS}/953/attempts/1/jobs?per_page=100": _jobs(953, conclusion="success")}
    carry = tmp_path / "previous-findings.json"
    carry.write_text(json.dumps({
        **json.loads(PRODUCER_FIXTURE.read_bytes()), "previous_run_id": 903, "previous_run_attempt": 1,
    }))
    for routes, rounds, action in (
        (baseline, 4, "enable"), (mixed, 4, "enable"), (gap, None, "stale_ledger"),
    ):
        (tmp_path / "routes.json").write_text(json.dumps(routes))
        terminal = json.loads(produce(IDENTITY, quality, exit_code))
        assert terminal["gate_result"] == result
        shadow = terminal["convergence_shadow"]
        assert shadow["history_status"] == ("available" if rounds else "history_unavailable")
        assert shadow.get("eligible_rounds") == rounds
        proc = subprocess.run(
            [sys.executable, str(MODULE_PATH.with_name("followup_round.py")), "--repository", REPO,
             "--repository-id", str(REPO_ID), "--pr-number", str(PR), "--run-id", str(CURRENT),
             "--tier", "personal", "--head-sha", IDENTITY.head_sha, "--previous-json", str(carry)],
            check=True, capture_output=True, text=True, timeout=30,
        )
        assert proc.stderr == ""
        assert proc.stdout == (
            f"action=enable prev_head_sha={prev_head}\n" if action == "enable"
            else f"action=skip reason={action}\n"
        )
