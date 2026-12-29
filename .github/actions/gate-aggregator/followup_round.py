"""Choose incremental review from the validated latest-ledger snapshot."""
from __future__ import annotations

import argparse
import json
import re
from pathlib import Path

_SHA_RE = re.compile(r"[0-9a-f]{40}")


def resolve_followup_round(*, run_id: int, head_sha: str, previous_json: str) -> str:
    # render-previous-context already read and bound the per-PR Silo pointer.
    # Reuse the same snapshot the primary review receives, without a second GET.
    try:
        payload = json.loads(Path(previous_json).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return "action=skip reason=carry_missing"
    if (
        not isinstance(payload, dict) or payload.get("available") is not True
        or not isinstance(payload.get("open_findings"), list)
        or type(payload.get("previous_run_id")) is not int
        or not 0 < payload["previous_run_id"] < run_id
    ):
        return "action=skip reason=latest_unavailable"
    prev_head = payload.get("head_sha")
    if not isinstance(prev_head, str) or not _SHA_RE.fullmatch(prev_head) or not _SHA_RE.fullmatch(head_sha):
        return "action=skip reason=head_mismatch"
    if prev_head == head_sha:
        return "action=skip reason=same_head"
    return f"action=enable prev_head_sha={prev_head}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--previous-json", required=True)
    args = parser.parse_args(argv)
    print(resolve_followup_round(**vars(args)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
