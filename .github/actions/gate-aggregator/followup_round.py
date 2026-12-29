"""Choose primary-review follow-up from the latest ledger snapshot."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any


def _sibling(name: str, filename: str) -> Any:
    module = sys.modules.get(name)
    if module is None:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return module


_MODELS = _sibling("gate_aggregate_models", "aggregate_models.py")
_TERMINAL_HISTORY = _sibling("gate_terminal_history", "terminal_history.py")
_is_strict_int = _MODELS._is_strict_int

_SHA_RE = re.compile(r"[0-9a-f]{40}")


FOLLOWUP_FRESHNESS_BUDGET_SECONDS = 15.0

# Job names (gate-v2.yml) that can review a head or write the ledger pointer.
_GATE_JOB_NAMES = {"gate", "primary", "quality", "ledger"}
_PR_RUNS_URL = "https://api.github.com/repos/{repository}/actions/runs?event=pull_request&per_page=100&page={page}"


class _BudgetExhausted(Exception):
    pass


def _github_json(*, token: str, url: str) -> Any:
    remaining = _DEADLINE - time.monotonic()
    if remaining <= 0:
        raise _BudgetExhausted
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "gate-aggregator",
    }, method="GET")
    with urllib.request.urlopen(request, timeout=min(_MODELS.GITHUB_API_TIMEOUT_SECONDS, remaining)) as response:
        return json.loads(response.read())


# Runs/Jobs metadata only; the draft non-producer proof is shared with the
# terminal history. Never artifact listings or Silo scans.
_PORTS = SimpleNamespace(_github_json=_github_json)
_DEADLINE = float("inf")


def _is_gate_job(name: Any) -> bool:
    bare = name.removeprefix("gate / ") if isinstance(name, str) else ""
    return bare in _GATE_JOB_NAMES or bare.startswith(("gate (", "gate${{"))


def _may_have_reviewed(*, token: str, repository: str, run_id: int) -> bool:
    """Whether an intermediate run has a job that could review or ledger."""
    if _TERMINAL_HISTORY._gate_skipped_for_draft(token=token, repository=repository, run_id=run_id, _ports=_PORTS):
        return False
    payload = _github_json(token=token, url=f"https://api.github.com/repos/{repository}/actions/runs/{run_id}/jobs?per_page=100")
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    if not isinstance(jobs, list) or any(not isinstance(job, dict) for job in jobs):
        raise ValueError("run jobs response has an invalid shape")
    return any(_is_gate_job(job.get("name")) for job in jobs)


def _stale_reason(
    *, token: str, repository: str, pr_number: int, run_id: int, previous_run_id: int, previous_run_attempt: int,
) -> str | None:
    """Why the snapshot may not be the latest prior round, or None if it is.

    Every workflow's pull_request run on this PR counts: any of them may write
    the shared ledger pointer. The ledger's own run must not have been rerun
    since, and no unproven-draft run may sit between its round and this one.
    """
    global _DEADLINE
    _DEADLINE = time.monotonic() + FOLLOWUP_FRESHNESS_BUDGET_SECONDS
    try:
        for page in range(1, _MODELS.MAX_REPO_WIDE_HISTORY_PAGES + 1):
            payload = _github_json(token=token, url=_PR_RUNS_URL.format(repository=repository, page=page))
            runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
            if not isinstance(runs, list) or any(not isinstance(run, dict) or not _is_strict_int(run.get("id")) for run in runs):
                raise ValueError("Actions runs response has an invalid shape")
            # Listing order is creation time, so judge the whole page before
            # trusting the pointer: every unproven run between it and this one counts.
            for run in runs:
                if not previous_run_id < run["id"] < run_id:
                    continue
                pulls = run.get("pull_requests")
                if not isinstance(pulls, list) or not any(isinstance(p, dict) and p.get("number") == pr_number for p in pulls):
                    continue
                if _may_have_reviewed(token=token, repository=repository, run_id=run["id"]):
                    return "stale_ledger"
            for run in runs:
                if run["id"] != previous_run_id:
                    continue
                attempt = run.get("run_attempt")
                if not _is_strict_int(attempt) or attempt < 1:
                    return "history_unavailable"
                return None if attempt == previous_run_attempt else "stale_ledger"
            # Runs are listed newest first: once ids drop below the pointer
            # (or the listing ends) without it, it is not in this event's runs.
            if not runs or any(run["id"] < previous_run_id for run in runs):
                return "history_unavailable"
        return "history_unavailable"
    except _BudgetExhausted:
        reason = "budget_exhausted"
    except Exception as exc:
        reason = type(exc).__name__
    print(f"GATE-FOLLOWUP-FRESHNESS-UNAVAILABLE reason={reason}", file=sys.stderr)
    return "history_unavailable"


def resolve_followup_round(
    *, run_id: int, head_sha: str, previous_json: str,
    repository: str = "", pr_number: int = 0, token: str = "",
) -> str:
    try:
        payload = json.loads(Path(previous_json).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return "action=skip reason=carry_missing"
    if not isinstance(payload, dict):
        return "action=skip reason=carry_missing"
    if payload.get("available") is False and payload.get("detail") in (
        "silo-ledger-latest-absent", "no_previous_ledger", "not_found", "same_run",
    ):
        return "action=none"
    if payload.get("available") is not True or not isinstance(payload.get("open_findings"), list):
        return "action=skip reason=carry_missing"
    if payload.get("previous_run_id") == run_id or payload.get("run_id") == run_id:
        return "action=none"
    prev_head = str(payload.get("head_sha") or "")
    if not _SHA_RE.fullmatch(prev_head):
        return "action=skip reason=prev_head_unavailable"
    if prev_head == head_sha:
        return "action=skip reason=same_head"
    previous_run_id = payload.get("previous_run_id", payload.get("run_id"))
    previous_run_attempt = payload.get("previous_run_attempt", payload.get("run_attempt"))
    if type(previous_run_id) is not int or not _is_strict_int(previous_run_attempt) or previous_run_attempt < 1 or not token:
        return "action=skip reason=history_unavailable"
    stale = _stale_reason(
        token=token, repository=repository, pr_number=pr_number, run_id=run_id,
        previous_run_id=previous_run_id, previous_run_attempt=previous_run_attempt,
    )
    if stale is not None:
        return f"action=skip reason={stale}"
    return f"action=enable prev_head_sha={prev_head}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--repository-id", required=True, type=int)
    parser.add_argument("--pr-number", required=True, type=int)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--tier", required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--previous-json", required=True)
    args = parser.parse_args(argv)
    print(resolve_followup_round(
        run_id=args.run_id, head_sha=args.head_sha, previous_json=args.previous_json,
        repository=args.repository, pr_number=args.pr_number,
        token=os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN") or "",
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
