"""Choose primary-review follow-up from the latest ledger snapshot."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import sys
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

_SHA_RE = re.compile(r"[0-9a-f]{40}")


def _github_json(*, token: str, url: str) -> Any:
    request = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "gate-aggregator",
    }, method="GET")
    with urllib.request.urlopen(request, timeout=_MODELS.GITHUB_API_TIMEOUT_SECONDS) as response:
        return json.loads(response.read())


# Runs/Jobs metadata only: the same PR-scoping and draft non-producer proof
# the terminal history uses, never artifact listings or Silo scans.
_PORTS = SimpleNamespace(_github_json=_github_json)


def _stale_reason(*, token: str, repository: str, pr_number: int, run_id: int, previous_run_id: int) -> str | None:
    """Why the snapshot may not be the latest prior round, or None if it is.

    A run between the ledger's round and this one that is not proven to be a
    draft non-producer may have reviewed findings the snapshot never saw.
    """
    try:
        target_run_ids = _TERMINAL_HISTORY._pr_target_run_ids(
            token=token, repository=repository, pr_number=pr_number, current_run_id=run_id, _ports=_PORTS,
        )
        if target_run_ids is None:
            return "history_unavailable"
        for candidate in target_run_ids:
            if not previous_run_id < candidate < run_id:
                continue
            if not _TERMINAL_HISTORY._gate_skipped_for_draft(
                token=token, repository=repository, run_id=candidate, _ports=_PORTS,
            ):
                return "stale_ledger"
    except Exception as exc:
        print(f"GATE-FOLLOWUP-FRESHNESS-UNAVAILABLE reason={type(exc).__name__}", file=sys.stderr)
        return "history_unavailable"
    return None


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
    if type(previous_run_id) is not int or not token:
        return "action=skip reason=history_unavailable"
    stale = _stale_reason(
        token=token, repository=repository, pr_number=pr_number, run_id=run_id, previous_run_id=previous_run_id,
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
