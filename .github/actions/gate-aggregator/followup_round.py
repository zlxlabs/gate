"""Follow-up treatment gate for primary review rounds (round >= 2).

Prints exactly ONE decision line on stdout for the gate-v2 inject step's
shell block:

    action=enable prev_head_sha=<40-hex>  export REVIEW_FOLLOWUP_MODE=treatment
                                          and REVIEW_PREV_HEAD_SHA
    action=reuse prev_run=<id> head_sha=<40-hex>
                                          same head already reviewed by an
                                          eligible primary round: export
                                          REVIEW_SAME_HEAD_REUSE and materialize
                                          that round's audit instead of calling
                                          the model again
    action=skip reason=<token>            echo GATE-FOLLOWUP-SKIPPED reason=<token>
    action=none                           round 1 only: silent, full review path

Round counting reuses the existing PR round budget unit (canonical primary
rounds deduped by run id) over terminal rows with ``_eligible_primary_round``;
the previous canonical round's head_sha comes from the same rows. The carry
file is only validated here, never rewritten: review-primary receives the
very same path.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import sys
from pathlib import Path
from typing import Any

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
# User lock (gate-hub#2649): round 1 stays full review; follow-up treatment
# starts at r >= 2 now that gate-hub PR #3013 removed the upstream blockers.
MIN_FOLLOWUP_ROUND = 2
# Sibling-aggregator module name for the spec load below. Plain `import
# aggregate` would trip the entry-import allowlist scan (stdlib + scripts
# package only); sibling modules are loaded through importlib specs all over
# this directory (aggregate.py loads convergence.py the same way).
_AGGREGATE_MODULE_NAME = "gate_followup_aggregate"


def _load_aggregate():
    import importlib.util

    existing = sys.modules.get(_AGGREGATE_MODULE_NAME)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(
        _AGGREGATE_MODULE_NAME, Path(__file__).with_name("aggregate.py"),
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _prior_canonical_rows(rows: list[dict[str, Any]], run_id: int) -> list[dict[str, Any]]:
    return sorted(
        (
            row for row in rows
            if row.get("_eligible_primary_round") is True and row.get("run_id") != run_id
        ),
        key=lambda row: (row["run_id"], row["run_attempt"]),
    )


def _load_carry_payload(path: str) -> dict[str, Any] | None:
    """Read the producer bytes; None means unusable carry (see carry_missing)."""
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if (
        not isinstance(payload, dict)
        or payload.get("available") is not True
        or not isinstance(payload.get("open_findings"), list)
    ):
        return None
    return payload


def _previous_round_audit(aggregate: Any, *, repository_id: int, pr_number: int, run_id: int) -> dict[str, Any] | None:
    """Authoritative previous-round audit binding from the ledger-latest GET.

    Same read --render-previous-context uses; the audit carries the previous
    round's base_sha/merge_base_sha identity, which terminal rows do not.
    Any unavailable shape returns None (caller fails closed: no reuse).
    """
    ports_fn = getattr(aggregate, "_previous_context_ports", None)
    previous_context = getattr(aggregate, "_PREVIOUS_CONTEXT", None)
    loader = getattr(previous_context, "_load_previous_round_from_silo", None) if previous_context else None
    if ports_fn is None or loader is None:
        return None
    _previous, audit = loader(
        repository_id=repository_id, pr_number=pr_number, run_id=run_id,
        run_attempt=1, _ports=ports_fn(),
    )
    return audit if isinstance(audit, dict) else None


# Policy fingerprint fields already carried by every canonical audit:
# registry_commit is the gate-hub runtime sha (gate-hub registry_identity
# resolution baked into the runner image), reusable_workflow_sha is
# job.workflow_sha (the commit carrying gate-v2.yml, so its content is
# pinned superset-wise), caller_sha is github.workflow_sha. Together they
# bind the review policy/prompt surface that produced the previous verdict;
# policy_version/policy_digest are additionally required to be present on
# the previous audit (current-round values are only produced later by
# review-primary, so they cannot be compared here). Any missing or
# mismatched side fails closed to a full review (reason=policy_changed).
_POLICY_FINGERPRINT_FIELDS = ("registry_commit", "caller_sha", "reusable_workflow_sha")


def _policy_fingerprint_matches(
    prev_audit: dict[str, Any],
    *,
    registry_commit: str = "",
    caller_sha: str = "",
    reusable_workflow_sha: str = "",
) -> bool:
    current = {
        "registry_commit": registry_commit,
        "caller_sha": caller_sha,
        "reusable_workflow_sha": reusable_workflow_sha,
    }
    for field in _POLICY_FINGERPRINT_FIELDS:
        prev = str(prev_audit.get(field) or "")
        cur = str(current[field] or "")
        if field == "registry_commit":
            # gate-hub's REGISTRY_COMMIT file fallback accepts uppercase hex;
            # compare case-insensitively, shape strictly.
            if not re.fullmatch(r"[0-9a-fA-F]{40}", prev) or not re.fullmatch(r"[0-9a-fA-F]{40}", cur):
                return False
            if prev.lower() != cur.lower():
                return False
        elif not _SHA_RE.fullmatch(prev) or not _SHA_RE.fullmatch(cur) or prev != cur:
            return False
    return bool(str(prev_audit.get("policy_version") or "").strip()) and bool(
        str(prev_audit.get("policy_digest") or "").strip()
    )


def resolve_followup_round(
    *,
    repository: str,
    repository_id: int,
    pr_number: int,
    run_id: int,
    tier: str,
    head_sha: str,
    previous_json: str,
    base_sha: str = "",
    registry_commit: str = "",
    caller_sha: str = "",
    reusable_workflow_sha: str = "",
) -> str:
    aggregate = _load_aggregate()

    # The history loader annotates degradation on stdout; the shell block
    # captures this CLI's stdout as its entire decision protocol, so library
    # prints are diverted to stderr (still greppable in the step log).
    with contextlib.redirect_stdout(sys.stderr):
        status, _prior_ids, history = aggregate._load_pr_convergence_history(
            repository=repository, repository_id=repository_id, pr_number=pr_number,
            current_run_id=run_id,
        )
    if status != "available":
        return "action=skip reason=history_unavailable"
    rows = _prior_canonical_rows(history.rows, run_id)
    budget = aggregate._CONVERGENCE.pr_round_budget(
        prior_run_ids=[row["run_id"] for row in rows],
        current_run_id=run_id, current_eligible=True, tier=tier,
    )
    if budget["eligible_rounds"] < MIN_FOLLOWUP_ROUND:
        return "action=none"
    prev_head = str(rows[-1].get("head_sha") or "")
    if not _SHA_RE.fullmatch(prev_head):
        return "action=skip reason=prev_head_unavailable"
    if prev_head == head_sha:
        # Same head is not the same diff: if the PR base advanced since the
        # previous round, merge-base/diff changed under the same head, so the
        # previous verdict no longer describes this diff. Reuse only when the
        # previous audit proves the same base as this run's PR base; any
        # missing/mismatched proof falls back to the normal full review.
        prev_audit = _previous_round_audit(
            aggregate, repository_id=repository_id, pr_number=pr_number, run_id=run_id,
        )
        if (
            prev_audit is None
            or prev_audit.get("run_id") != rows[-1]["run_id"]
            or not _SHA_RE.fullmatch(str(prev_audit.get("base_sha") or ""))
            or prev_audit.get("base_sha") != base_sha
        ):
            return "action=skip reason=base_changed"
        # Same head + same base is still not the same review if the policy
        # surface changed between rounds: reuse only when the previous
        # audit's policy fingerprint matches this run's, else full review.
        if not _policy_fingerprint_matches(
            prev_audit,
            registry_commit=registry_commit,
            caller_sha=caller_sha,
            reusable_workflow_sha=reusable_workflow_sha,
        ):
            return "action=skip reason=policy_changed"
        return f"action=reuse prev_run={rows[-1]['run_id']} head_sha={head_sha}"
    try:
        payload = _load_carry_payload(previous_json)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    if payload is None:
        return "action=skip reason=carry_missing"
    if payload.get("head_sha") != prev_head:
        return "action=skip reason=head_mismatch"
    return f"action=enable prev_head_sha={prev_head}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repository", required=True)
    parser.add_argument("--repository-id", required=True, type=int)
    parser.add_argument("--pr-number", required=True, type=int)
    parser.add_argument("--run-id", required=True, type=int)
    parser.add_argument("--tier", required=True)
    parser.add_argument("--head-sha", required=True)
    parser.add_argument("--previous-json", required=True)
    parser.add_argument("--base-sha", default="")
    parser.add_argument("--registry-commit", default="")
    parser.add_argument("--caller-sha", default="")
    parser.add_argument("--reusable-workflow-sha", default="")
    args = parser.parse_args(argv)
    try:
        line = resolve_followup_round(
            repository=args.repository, repository_id=args.repository_id,
            pr_number=args.pr_number, run_id=args.run_id, tier=args.tier,
            head_sha=args.head_sha, previous_json=args.previous_json, base_sha=args.base_sha,
            registry_commit=args.registry_commit, caller_sha=args.caller_sha,
            reusable_workflow_sha=args.reusable_workflow_sha,
        )
    except Exception as exc:  # degrade to full review; the reason stays greppable
        line = f"action=skip reason={type(exc).__name__}"
    print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
