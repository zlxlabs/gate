"""Choose primary-review follow-up from the latest ledger snapshot."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

_SHA_RE = re.compile(r"[0-9a-f]{40}")


def resolve_followup_round(*, run_id: int, head_sha: str, previous_json: str) -> str:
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
    return f"action=enable prev_head_sha={prev_head}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    # Keep the workflow's argument contract even though its snapshot is pre-scoped.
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
    ))
    return 0


if __name__ == "__main__":
    sys.exit(main())
