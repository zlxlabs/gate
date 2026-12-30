"""Focused terminal history implementation for gate aggregate."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Optional

_MODULE_DIR = str(Path(__file__).resolve().parent)
if _MODULE_DIR not in sys.path:
    sys.path.insert(0, _MODULE_DIR)

from aggregate_models import (
    GATE_RESULT_DOMAIN, HistoryLoad, Identity,
    MAX_TARGETED_HISTORY_RUNS, Outcome, PANEL_HISTORY_ROW_SCHEMA_VERSION,
    PRIMARY_SKIP_REASON_DOMAIN, SILO_CLI_CALL_TIMEOUT_SECONDS, SILO_TERMINAL_TIER,
    TERMINAL_CLASSIFICATION_DOMAIN, TERMINAL_PRIMARY_VERDICT_DOMAIN,
    _ACTIVE_PUBLISH_BUDGET, _PublishBudget, _PublishBudgetExhausted,
    _is_strict_int,
)


def _terminal_row(record: Any, *, repository: str, repository_id: int, pr_number: int, _ports: Any = None) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ValueError("gate terminal artifact is not a JSON object")
    if type(record.get("schema_version")) is not int or record.get("schema_version") != 1 or record.get("kind") != "gate_terminal":
        raise ValueError("gate terminal artifact has an unsupported schema")
    if record.get("repository") != repository or record.get("repository_id") != repository_id or record.get("pr_number") != pr_number:
        raise ValueError("gate terminal artifact identity does not match this PR")
    for field_name in ("run_id", "run_attempt"):
        if not _is_strict_int(record.get(field_name)) or record[field_name] <= 0:
            raise ValueError(f"gate terminal {field_name} must be a positive integer")
    if not isinstance(record.get("head_sha"), str) or not record["head_sha"]:
        raise ValueError("gate terminal head_sha must be a non-empty string")
    if record.get("gate_result") not in GATE_RESULT_DOMAIN:
        raise ValueError("gate terminal gate_result is outside the finite domain")
    primary_verdict = record.get("primary_verdict")
    if primary_verdict is not None and primary_verdict not in TERMINAL_PRIMARY_VERDICT_DOMAIN:
        raise ValueError("gate terminal primary_verdict is outside the finite domain")
    reason = record.get("reason_code")
    if (record.get("classification") not in TERMINAL_CLASSIFICATION_DOMAIN
            or not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", reason)):
        raise ValueError("gate terminal classification/reason_code is outside the finite domain")
    audit = record.get("audit")
    known_primary_skip = (
        record.get("primary_result") == "skipped"
        and record.get("skip_reason") in PRIMARY_SKIP_REASON_DOMAIN
        and not (isinstance(audit, dict) and audit.get("available") is True)
    )
    shadow = record.get("convergence_shadow")
    eligible_primary_round = (
        isinstance(audit, dict)
        and audit.get("available") is True
        and record.get("primary_result") in ("success", "failure")
        and record["gate_result"] in ("pass", "fail")
    )
    if shadow is not None:
        if not isinstance(shadow, dict):
            raise ValueError("gate terminal convergence_shadow is not an object")
        if type(shadow.get("eligible_this_round")) is not bool:
            raise ValueError("gate terminal convergence eligibility is invalid")
        eligible_primary_round = eligible_primary_round and shadow["eligible_this_round"]
    row = {
        "schema_version": PANEL_HISTORY_ROW_SCHEMA_VERSION,
        "repository": repository,
        "run_id": record["run_id"],
        "run_attempt": record["run_attempt"],
        "head_sha": record["head_sha"],
        "gate_result": record["gate_result"],
        "primary_verdict": primary_verdict,
        "_known_primary_skip": known_primary_skip,
        "classification": record["classification"],
        "reason_code": record["reason_code"],
        "_eligible_primary_round": eligible_primary_round,
    }
    if shadow is not None:
        history_status = shadow.get("history_status")
        decision = shadow.get("terminal_decision")
        if history_status not in ("available", "history_unavailable"):
            raise ValueError("gate terminal convergence history_status is invalid")
        if decision not in ("collecting", "arbitration_required", "history_unavailable"):
            raise ValueError("gate terminal convergence terminal_decision is invalid")
        if type(shadow.get("limit")) is not int or shadow["limit"] <= 0:
            raise ValueError("gate terminal convergence limit is invalid")
        projected_shadow = {
            "history_status": history_status,
            "terminal_decision": decision,
            "limit": shadow["limit"],
            "eligible_this_round": shadow["eligible_this_round"],
        }
        rounds = shadow.get("eligible_rounds")
        if history_status == "available":
            if type(rounds) is not int or rounds < 0:
                raise ValueError("gate terminal convergence eligible_rounds is invalid")
            projected_shadow["eligible_rounds"] = rounds
        elif "eligible_rounds" in shadow:
            raise ValueError("unavailable convergence history must not publish an eligible count")
        row["convergence_shadow"] = projected_shadow
    recorded_claims = record.get("recorded_disposition_claims")
    if isinstance(recorded_claims, list) and all(isinstance(item, str) for item in recorded_claims) and recorded_claims:
        row["recorded_disposition_claims"] = list(recorded_claims)
    resolved = record.get("resolved_findings")
    if isinstance(resolved, list) and all(isinstance(item, str) for item in resolved) and resolved:
        row["resolved_findings"] = [item for item in resolved if "resolved by receipt" not in item]
    if "finding_relation" in record:
        try:
            row["finding_relation"] = _ports._FINDING_RELATIONS.validate_finding_relation_block(record.get("finding_relation"))
        except _ports._FINDING_RELATIONS.FindingRelationError as exc:
            raise ValueError(str(exc)) from exc
    return row

def _compute_pr_primary_convergence(
    history: HistoryLoad, *, identity: Identity, primary_result: str, outcome: Outcome,
    _ports: Any = None) -> tuple[Optional[int], Optional[bool]]:
    """Count distinct primary failures across all heads in one PR.

    A known no-review skip contributes zero. The current verdict comes only
    from the validated audit in `Outcome`, even while its run is in progress.
    `run_id` deduplicates runs; `head_sha` identifies a row but does not partition
    PR-wide convergence history.
    """
    target_run_ids = history.target_run_ids
    target_ids = set(target_run_ids or ())
    complete = target_run_ids is not None and not history.incomplete_reasons
    rows_by_run: dict[int, list[dict[str, Any]]] = {}
    observed_run_ids: set[int] = set()
    for row in history.rows:
        run_id = row.get("run_id")
        if not _is_strict_int(run_id) or (
            target_run_ids is not None and run_id not in target_ids and run_id != identity.run_id
        ):
            complete = False
            continue
        observed_run_ids.add(run_id)
        if row.get("head_sha") != identity.head_sha and run_id == identity.run_id:
            complete = False
        rows_by_run.setdefault(run_id, []).append(row)
    if target_run_ids is not None:
        for run_id in target_ids:
            if run_id != identity.run_id and run_id not in observed_run_ids:
                complete = False
    rows_by_run.setdefault(identity.run_id, []).append({
        "run_attempt": identity.run_attempt,
        "primary_verdict": outcome.primary_verdict,
        "_known_primary_skip": (
            primary_result == "skipped"
            and outcome.skip_reason in PRIMARY_SKIP_REASON_DOMAIN
            and not outcome.audit_available
        ),
        "primary_result": primary_result,
        "audit_available": outcome.audit_available,
    })
    failed_run_ids: set[int] = set()
    for run_id, attempts in rows_by_run.items():
        actual_attempts = []
        for attempt in attempts:
            verdict = attempt.get("primary_verdict")
            if verdict in ("pass", "fail"):
                actual_attempts.append(attempt)
            elif verdict in ("unavailable", "not_expected", "waived") or attempt.get("_known_primary_skip") is True:
                continue
            else:
                complete = False
        if actual_attempts and max(actual_attempts, key=lambda row: row["run_attempt"])["primary_verdict"] == "fail":
            failed_run_ids.add(run_id)
    fail_count = len(failed_run_ids) if complete else None
    if outcome.primary_verdict == "pass" or (
        primary_result == "skipped" and outcome.skip_reason in PRIMARY_SKIP_REASON_DOMAIN
    ):
        reconsider: Optional[bool] = False
    elif outcome.primary_verdict == "fail":
        reconsider = True if len(failed_run_ids) >= 3 else (False if complete else None)
    else:
        reconsider = None
    return fail_count, reconsider

def _terminal_artifact_run_id(name: str, repository_id: int, _ports: Any = None) -> Optional[int]:
    prefix = f"gate-terminal-v1-{repository_id}-"
    if not name.startswith(prefix):
        return None
    parts = name[len(prefix) :].rsplit("-", 2)
    if len(parts) != 3:
        return None
    sha, run_id_s, attempt_s = parts
    if len(sha) != 40 or not run_id_s.isdigit() or not attempt_s.isdigit():
        return None
    return int(run_id_s)

def _silo_artifact_name(key: str, _ports: Any = None) -> str:
    parts = key.split("/")
    if len(parts) >= 3 and parts[2]:
        return parts[2]
    return key

def _consume_silo_terminal_json(
    result: HistoryLoad, *, name: str, raw: bytes, repository: str,
    repository_id: int, pr_number: int,
    _ports: Any = None) -> None:
    try:
        record = json.loads(raw)
        result.rows.append(
            _ports._terminal_row(record, repository=repository, repository_id=repository_id, pr_number=pr_number)
        )
    except ValueError as exc:
        reason = f"{type(exc).__name__}: {exc}"
        result.skipped_records.append({"name": name, "reason": reason})
        if "identity does not match" not in str(exc):
            result.incomplete_reasons.append(f"silo object {name}: {reason}")
    except Exception as exc:
        reason = f"{type(exc).__name__}: {exc}"
        result.skipped_records.append({"name": name, "reason": reason})
        result.incomplete_reasons.append(f"silo object {name}: {reason}")

def _fetch_silo_terminal_history(
    *, repository: str, repository_id: int, pr_number: int,
    target_run_ids: Optional[list[int]] = None,
    _ports: Any = None) -> HistoryLoad:
    """Fetch this PR's terminal records from the d30 Silo tier.

    Two hard bounds apply: only objects whose artifact name decodes to a
    targeted run id are ever downloaded (the artifact name does not carry the
    PR number, so the run-id filter is what keeps a busy repo from pulling
    every other PR's records), and each `_silo_cli` call runs against the
    active HISTORY_RECONSTRUCTION deadline — or SILO_CLI_CALL_TIMEOUT_SECONDS
    when no budget is active — so a slow Silo can never stall the job.
    """
    prefix = f"{SILO_TERMINAL_TIER}/{repository_id}/gate-terminal-v1-{repository_id}-"
    result = HistoryLoad()
    budget = _ACTIVE_PUBLISH_BUDGET.get()
    deadline = (
        budget.operation_deadline
        if budget is not None and budget.current_operation == "HISTORY_RECONSTRUCTION"
        else None
    )

    def silo_timeout() -> float:
        if deadline is None:
            return SILO_CLI_CALL_TIMEOUT_SECONDS
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _PublishBudgetExhausted("HISTORY_RECONSTRUCTION")
        return remaining

    allowed: Optional[set[int]] = None
    if target_run_ids is not None:
        unique_run_ids = list(dict.fromkeys(target_run_ids))
        if len(unique_run_ids) > MAX_TARGETED_HISTORY_RUNS:
            unique_run_ids = unique_run_ids[:MAX_TARGETED_HISTORY_RUNS]
        allowed = set(unique_run_ids)
    with tempfile.TemporaryDirectory(prefix="silo-terminal-") as dest:
        proc = _ports._silo_cli(["list", "--prefix", prefix], silo_timeout())
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or "silo list failed").strip())
        keys = [line for line in proc.stdout.splitlines() if line.strip()]
        for key in keys:
            if allowed is not None:
                run_id = _ports._terminal_artifact_run_id(_ports._silo_artifact_name(key), repository_id)
                if run_id is None or run_id not in allowed:
                    continue
            parts = key.split("/", 3)
            if len(parts) != 4:
                raise ValueError(f"silo key is not tier/repo_id/artifact_name/path: {key}")
            target = Path(dest) / parts[2]
            try:
                proc = _ports._silo_cli(["get", "--key", key, "--dest", str(target)], silo_timeout())
            except subprocess.TimeoutExpired as exc:
                if deadline is not None:
                    raise _PublishBudgetExhausted("HISTORY_RECONSTRUCTION") from exc
                raise
            if proc.returncode != 0:
                raise RuntimeError(
                    (proc.stderr or proc.stdout or f"silo get failed: {key}").strip()
                )
            _ports._consume_silo_terminal_json(
                result, name=_ports._silo_artifact_name(key), raw=target.read_bytes(),
                repository=repository, repository_id=repository_id, pr_number=pr_number,
            )
            target.unlink(missing_ok=True)
    return result

def _repo_id(repo: Any) -> int | None:
    value = repo.get("id") if isinstance(repo, dict) else None
    return value if _is_strict_int(value) and value > 0 else None


def _same_repo_pr_numbers(run: dict[str, Any], repo_id: int | None) -> frozenset[int] | None:
    if repo_id is None or any(_repo_id(run.get(key)) != repo_id for key in ("repository", "head_repository")):
        return None
    pulls = run.get("pull_requests")
    if not isinstance(pulls, list) or not pulls:
        return None
    numbers = set()
    for pull in pulls:
        if not isinstance(pull, dict) or not _is_strict_int(pull.get("number")) or pull["number"] <= 0:
            return None
        for key in ("base", "head"):
            side = pull.get(key)
            if not isinstance(side, dict) or _repo_id(side.get("repo")) != repo_id:
                return None
        numbers.add(pull["number"])
    return frozenset(numbers)


def _pr_target_run_ids(
    *, token: str, repository: str, pr_number: int, current_run_id: int | None, _ports: Any = None,
    run_attempts: Optional[dict[int, int]] = None,
) -> Optional[list[int]]:
    """Use the current run in the bounded PR-branch listing to identify its
    caller workflow. Only runs of that workflow can be terminal producers.

    Returns None instead of a partial list whenever the run list is known to
    be incomplete — the API reports more runs than this page holds
    (total_count, or a full page when total_count is absent), or the list
    exceeds MAX_TARGETED_HISTORY_RUNS. INV-A4: a history that cannot be fully
    listed must degrade to history_unavailable, never to a smaller count.
    `run_attempts` (optional out-map) receives the latest attempt number of
    every listed run of the caller workflow, so the history loader can require
    a Silo terminal for each earlier attempt without a second request. A
    caller-workflow run without a strict positive `run_attempt` fails the
    listing; runs of other workflows are ignored and never validated.

    `event=pull_request` matches the only trigger the Required Gate caller
    template declares (terminal records exist for pull_request runs only) and
    keeps unrelated branch runs from triggering the truncation path.
    """
    pull = _ports._github_json(token=token, url=f"https://api.github.com/repos/{repository}/pulls/{pr_number}")
    if not isinstance(pull, dict) or not isinstance(pull.get("head"), dict):
        raise ValueError("PR response has an invalid shape")
    head_ref = pull["head"].get("ref")
    if not isinstance(head_ref, str) or not head_ref:
        raise ValueError("PR head branch is missing")
    payload = _ports._github_json(
        token=token,
        url=(
            f"https://api.github.com/repos/{repository}/actions/runs"
            f"?event=pull_request&branch={urllib.parse.quote(head_ref, safe='')}&per_page=100"
        ),
    )
    if not isinstance(payload, dict) or not isinstance(payload.get("workflow_runs"), list):
        raise ValueError("Actions runs response has an invalid shape")
    workflow_runs = payload["workflow_runs"]
    total_count = payload.get("total_count")
    if isinstance(total_count, int) and total_count > len(workflow_runs):
        return None
    if not isinstance(total_count, int) and len(workflow_runs) >= 100:
        return None
    base = pull.get("base")
    repo_id = _repo_id(base.get("repo")) if isinstance(base, dict) else None
    workflow_by_run: dict[int, int] = {}
    owners_by_run: dict[int, set[frozenset[int] | None]] = {}
    attempts_by_run: dict[int, list[tuple[bool, Any]]] = {}
    for run in workflow_runs:
        if not isinstance(run, dict) or not _is_strict_int(run.get("id")) or run["id"] <= 0:
            raise ValueError("Actions run has an invalid id")
        workflow_id = run.get("workflow_id")
        if not _is_strict_int(workflow_id) or workflow_id <= 0:
            raise ValueError("Actions run has an invalid workflow_id")
        if workflow_by_run.setdefault(run["id"], workflow_id) != workflow_id:
            raise ValueError("Actions run has conflicting workflow identities")
        attempts_by_run.setdefault(run["id"], []).append(("run_attempt" in run, run.get("run_attempt")))
        owners_by_run.setdefault(run["id"], set()).add(_same_repo_pr_numbers(run, repo_id))
    caller_id = workflow_by_run.get(current_run_id)
    if caller_id is None:
        raise ValueError("Current run caller workflow_id is unavailable")
    unique_run_ids = [run_id for run_id, workflow_id in workflow_by_run.items() if workflow_id == caller_id]
    if len(unique_run_ids) > MAX_TARGETED_HISTORY_RUNS:
        return None
    target_attempts: dict[int, int] = {}
    for run_id in unique_run_ids:
        listed = attempts_by_run[run_id]
        if not all(present for present, _ in listed):
            raise ValueError("Actions run is missing run_attempt")
        run_attempt = listed[0][1]
        if not _is_strict_int(run_attempt) or run_attempt <= 0:
            raise ValueError("Actions run has an invalid run_attempt")
        if any(other != run_attempt for _, other in listed[1:]):
            raise ValueError("Actions run has conflicting run_attempt values")
        target_attempts[run_id] = run_attempt
    if run_attempts is not None:
        run_attempts.update(target_attempts)
    # Apply the existing cap before removing non-producers. Duplicate list
    # entries must agree on ownership; unknown ownership is not a vote to drop.
    return [
        run_id for run_id in unique_run_ids
        if run_id == current_run_id or len(owners_by_run[run_id]) != 1
        or any(numbers is None or pr_number in numbers for numbers in owners_by_run[run_id])
    ]


def _gate_skipped_for_draft(
    *, token: str, repository: str, run_id: int, _ports: Any,
) -> bool:
    url = f"https://api.github.com/repos/{repository}/actions/runs/{run_id}"
    run = _ports._github_json(token=token, url=url)
    if (
        not isinstance(run, dict) or run.get("id") != run_id or run.get("event") != "pull_request"
        or run.get("status") != "completed" or run.get("conclusion") not in ("success", "skipped")
        or not _is_strict_int(run.get("run_attempt")) or run["run_attempt"] <= 0
    ):
        return False
    return all(
        _attempt_skipped_for_draft(token=token, run_url=url, run_id=run_id, attempt=attempt, _ports=_ports)
        for attempt in range(1, run["run_attempt"] + 1)
    )


def _attempt_skipped_for_draft(*, token: str, run_url: str, run_id: int, attempt: int, _ports: Any) -> bool:
    # Positive evidence only (agent-config#9689 run 49153653677, whose real
    # Jobs API payload lists gate / primary and gate / quality present and
    # skipped alongside the gate job carrying the unevaluated draft-suffix
    # template): the judgement is "primary did not execute, so this run
    # cannot have produced a terminal artifact", regardless of why primary
    # was skipped. The gate job's draft template name is only the means of
    # locating the gate job, never draft proof by itself; an unevaluated
    # template with no primary/quality jobs present proves nothing. That
    # is why primary and quality must each EXIST and be skipped below —
    # the previous any(...) over present prerequisites passed vacuously
    # when both were absent.
    draft_gate_names = {
        "gate (draft)",
        "gate / gate (draft)",
        "gate${{ ((github.event.pull_request.draft && ' (draft)') || '') }}",
        "gate / gate${{ ((github.event.pull_request.draft && ' (draft)') || '') }}",
    }
    payload = _ports._github_json(token=token, url=f"{run_url}/attempts/{attempt}/jobs?per_page=100")
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if (
        not isinstance(jobs, list) or not _is_strict_int(payload.get("total_count"))
        or payload["total_count"] != len(jobs)
        or any(
            not isinstance(job, dict) or job.get("run_id") != run_id
            or not _is_strict_int(job.get("run_attempt")) or job["run_attempt"] != attempt
            for job in jobs
        )
    ):
        return False
    gate = [job for job in jobs if job.get("name") in draft_gate_names]
    if len(gate) != 1 or gate[0].get("status") != "completed" or gate[0].get("conclusion") != "skipped":
        return False
    for required in ({"primary", "gate / primary"}, {"quality", "gate / quality"}):
        matched = [job for job in jobs if job.get("name") in required]
        if len(matched) != 1 or matched[0].get("status") != "completed" or matched[0].get("conclusion") != "skipped":
            return False
    return True


def _load_pr_convergence_history(
    *, repository: str, repository_id: int, pr_number: int,
    current_run_id: int | None = None,
    current_run_attempt: int | None = None,
    _ports: Any = None) -> tuple[str, tuple[int, ...], HistoryLoad]:
    """Load PR-targeted Silo terminal history under a shared deadline."""
    history = HistoryLoad()
    if not _ports._silo_configured():
        print("GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=silo_not_configured")
        history.incomplete_reasons.append("Silo terminal history unavailable: not configured")
        return "history_unavailable", (), history
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or ""
    if not token:
        # Without a token the load cannot be PR-targeted; an untargeted read
        # would download every terminal record on the repo (gate#290's revert
        # reason), so it fails fast instead.
        print("GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=github_token_missing")
        history.incomplete_reasons.append("history loader needs GITHUB_TOKEN to target this PR's runs")
        return "history_unavailable", (), history
    try:
        budget = _PublishBudget.from_environment()
    except ValueError as exc:
        print("GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=invalid_history_budget")
        history.incomplete_reasons.append(f"invalid history budget configuration: {exc}")
        return "history_unavailable", (), history
    budget_context = _ACTIVE_PUBLISH_BUDGET.set(budget)
    run_attempts: dict[int, int] = {}
    try:
        budget.begin("HISTORY_RECONSTRUCTION")
        try:
            target_run_ids = _ports._pr_target_run_ids(
                token=token, repository=repository, pr_number=pr_number, current_run_id=current_run_id,
                run_attempts=run_attempts,
            )
        except _PublishBudgetExhausted:
            raise
        except Exception as exc:
            print(f"GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason={type(exc).__name__}")
            history.incomplete_reasons.append(f"GitHub run targeting unavailable: {type(exc).__name__}")
            return "history_unavailable", (), history
        if target_run_ids is None:
            # INV-A4: a truncated run list must never shrink to a partial count.
            print("GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=history_truncated")
            history.incomplete_reasons.append(
                "history truncated: this PR's branch has more pull_request runs than one page or the targeted cap"
            )
            return "history_unavailable", (), history
        history.target_run_ids = tuple(target_run_ids)
        try:
            history = _ports._fetch_silo_terminal_history(
                repository=repository, repository_id=repository_id, pr_number=pr_number,
                target_run_ids=target_run_ids,
            )
            history.target_run_ids = tuple(target_run_ids)
        except _PublishBudgetExhausted:
            raise
        except Exception as exc:
            print(f"GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason={type(exc).__name__}")
            history.incomplete_reasons.append(f"Silo terminal history unavailable: {type(exc).__name__}")
            return "history_unavailable", (), history
        if history.incomplete_reasons:
            print("GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=incomplete_terminal_history")
            return "history_unavailable", (), history
        non_producers: set[int] = set()
        try:
            for run_id in target_run_ids:
                if run_id not in run_attempts:
                    # Never guess an attempt number: an unknown one could hide
                    # an earlier attempt that already ran.
                    raise ValueError("Targeted run attempt is unavailable")
                silo_attempts = {row["run_attempt"] for row in history.rows if row["run_id"] == run_id}
                if run_id == current_run_id:
                    # Only the live attempt is exempt from terminal publication.
                    # The run listing reports the latest attempt, so a rerun is
                    # recognised even when the caller did not pass its number.
                    live_attempt = max(current_run_attempt or 0, run_attempts[run_id])
                    if live_attempt <= 1:
                        continue
                    run_url = f"https://api.github.com/repos/{repository}/actions/runs/{run_id}"
                    for attempt in range(1, live_attempt):
                        if attempt in silo_attempts or _attempt_skipped_for_draft(
                            token=token, run_url=run_url, run_id=run_id, attempt=attempt, _ports=_ports,
                        ):
                            continue
                        print("GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=missing_silo_terminal")
                        history.incomplete_reasons.append(f"Silo terminal missing for run {run_id} attempt {attempt}")
                        return "history_unavailable", (), history
                    continue
                # A finished run owes a terminal for every attempt it ran; one
                # Silo row must not hide a missing earlier attempt. Only a run
                # without any Silo row can be a non-producer.
                missing = [attempt for attempt in range(1, run_attempts[run_id] + 1) if attempt not in silo_attempts]
                if not missing:
                    continue
                run_url = f"https://api.github.com/repos/{repository}/actions/runs/{run_id}"
                if silo_attempts:
                    # The run produced a terminal, so its conclusion may be a
                    # failure; only the missing attempts need a draft proof.
                    proven = all(
                        _attempt_skipped_for_draft(
                            token=token, run_url=run_url, run_id=run_id, attempt=attempt, _ports=_ports,
                        )
                        for attempt in missing
                    )
                else:
                    # No Silo record at all: the whole run must prove it never
                    # produced one, including attempts only its detail reports.
                    proven = _gate_skipped_for_draft(token=token, repository=repository, run_id=run_id, _ports=_ports)
                    if proven:
                        non_producers.add(run_id)
                if not proven:
                    print("GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=missing_silo_terminal")
                    history.incomplete_reasons.append(f"Silo terminal missing for run {run_id} attempt {missing[0]}")
                    return "history_unavailable", (), history
        except _PublishBudgetExhausted:
            raise
        except Exception as exc:
            print(f"GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason={type(exc).__name__}")
            history.incomplete_reasons.append(f"GitHub run producer proof unavailable: {type(exc).__name__}")
            return "history_unavailable", (), history
        history.target_run_ids = tuple(run_id for run_id in target_run_ids if run_id not in non_producers)
    except _PublishBudgetExhausted:
        print("GATE-CONVERGENCE-HISTORY-UNAVAILABLE reason=history_budget_exhausted")
        history.incomplete_reasons.append("history budget exhausted")
        return "history_unavailable", (), history
    finally:
        _ACTIVE_PUBLISH_BUDGET.reset(budget_context)
    return "available", tuple(
        row["run_id"] for row in history.rows
        if row.get("_eligible_primary_round") is True and row.get("run_id") != current_run_id
    ), history
