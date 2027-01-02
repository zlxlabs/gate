#!/usr/bin/env python3
"""Preflight and observation record for the independent reply arbiter (#2649 card D2)."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scrub_outbound import runtime_values_from_environment, scrub_outbound_text  # noqa: E402

SCHEMA_NAME = "reply-arbiter-enforce/v1"
PREFLIGHT_MARKER = "REPLY-ARBITER-ENFORCE-PREFLIGHT"
AUTHOR_SOURCE_INDEPENDENT = "independent_verify"

STATUS_OK = "ok"
STATUS_MISSING_AUDIT = "missing_audit"
STATUS_HEAD_MISMATCH = "head_mismatch"
STATUS_NO_MUST_RESPOND = "no_must_respond"
STATUS_SCOPE_PREPARE_FAILED = "scope_prepare_failed"
REASON_ENTRY_FAILED = "entry_failed"
MUST_RESPOND = "must_respond"
BLOCK = "block"
ARBITRABLE_GATE_ACTIONS = (MUST_RESPOND, BLOCK)
VALID_BLOCKING_MATRIX_TIERS = ("personal", "internal", "saas")

ARBITER_RELEASED = "overturn"

STDERR_TAIL_BYTES = 4096

# Preserve the observation schema's counters; there is no author entry to count.
COUNT_KEYS = (
    "must_respond", "block", "concede", "rebut", "unavailable",
    "released", "uphold", "undetermined",
)


def _load_json(path: Path) -> dict | None:
    """Parse a JSON object file; anything unreadable or non-object is None (routed, not raised)."""
    try:
        payload = json.loads(path.read_bytes())
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _arbitrable_findings(audit: dict) -> list[dict]:
    """The audit's arbitrable findings (``must_respond`` / ``block``), in audit order."""
    if "blocking_matrix" in audit:
        matrix = audit["blocking_matrix"]
        tier = matrix.get("tier") if isinstance(matrix, dict) else None
        if (
            not isinstance(matrix, dict)
            or type(matrix.get("version")) is not int
            or matrix.get("version") != 1
            or not isinstance(tier, str)
            or tier not in VALID_BLOCKING_MATRIX_TIERS
        ):
            return []
    result = audit.get("result")
    if not isinstance(result, dict):
        return []
    findings = result.get("findings")
    if not isinstance(findings, list):
        return []
    selected: list[dict] = []
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        finding_id = finding.get("id")
        gate_action = finding.get("gate_action")
        if (
            isinstance(finding_id, str)
            and bool(finding_id)
            and isinstance(gate_action, str)
            and gate_action in ARBITRABLE_GATE_ACTIONS
        ):
            selected.append(finding)
    return selected


def _count_by_action(findings: list[dict]) -> tuple[int, int]:
    must_respond = sum(1 for finding in findings if finding["gate_action"] == MUST_RESPOND)
    block = sum(1 for finding in findings if finding["gate_action"] == BLOCK)
    return must_respond, block


def _audit_bytes_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _emit_kv(marker: str, out: Path, values: dict[str, str]) -> None:
    """Log the preflight result and atomically write the key-value output."""
    print(f"{marker} " + " ".join(f"{key}={value}" for key, value in values.items()))
    lines = "".join(f"{key}={value}\n" for key, value in values.items())
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(lines, encoding="utf-8")
    os.replace(tmp, out)


def cmd_preflight(args: argparse.Namespace) -> int:
    audit_path = Path(args.audit)
    audit = _load_json(audit_path)
    values: dict[str, str] = {
        "status": STATUS_MISSING_AUDIT, "must_respond": "0", "block": "0",
        "audit_sha256": "-", "head": "-", "base": "-", "merge_base": "-",
    }
    head_sha = audit.get("head_sha") if audit else None
    base_sha = audit.get("base_sha") if audit else None
    merge_base = audit.get("merge_base_sha") if audit else None
    scope_ready = all(
        isinstance(sha, str) and len(sha) == 40 and sha.strip("0123456789abcdef") == ""
        for sha in (head_sha, base_sha, merge_base)
    )
    if audit is not None and scope_ready and audit.get("repository"):
        values.update(head=head_sha, base=base_sha, merge_base=merge_base,
                      audit_sha256=_audit_bytes_digest(audit_path))
        arbitrable = _arbitrable_findings(audit)
        must_respond_count, block_count = _count_by_action(arbitrable)
        values["must_respond"] = str(must_respond_count)
        values["block"] = str(block_count)
        values["status"] = (
            STATUS_HEAD_MISMATCH if head_sha != args.head
            else STATUS_NO_MUST_RESPOND if not arbitrable
            else STATUS_OK
        )
    _emit_kv(PREFLIGHT_MARKER, Path(args.out), values)
    return 0


def _scrubbed_stderr_tail(path: str | None) -> str | None:
    """Last STDERR_TAIL_BYTES bytes of an entry's stderr, scrubbed for outbound publication
    (static patterns plus the runner-local runtime values, e.g. RUNNER_TEMP paths)."""
    if not path:
        return None
    try:
        raw = Path(path).read_bytes()[-STDERR_TAIL_BYTES:]
    except OSError:
        return None
    text = raw.decode("utf-8", errors="replace")
    if not text.strip():
        return None
    scrubbed, _categories = scrub_outbound_text(
        text, runtime_values=runtime_values_from_environment())
    return scrubbed


def _entry_failure(code: str, exit_code: int, stderr_tail: str | None) -> dict:
    failure = {"code": code, "exit": exit_code}
    if stderr_tail:
        failure["stderr_tail"] = stderr_tail
    return failure


def _build_entries(arbitrable: list[dict], arbiter: dict | None) -> tuple[list[dict], dict[str, int]]:
    """Join arbitrable findings with the arbiter artifact by finding id."""
    decisions_by_id: dict[str, dict] = {}
    if arbiter:
        decisions = arbiter.get("decisions")
        if isinstance(decisions, list):
            for decision in decisions:
                if isinstance(decision, dict) and isinstance(decision.get("finding_id"), str):
                    decisions_by_id[decision["finding_id"]] = decision

    entries: list[dict] = []
    counts = dict.fromkeys(COUNT_KEYS, 0)
    for finding in arbitrable:
        gate_action = finding["gate_action"]
        counts[gate_action] += 1
        finding_id = finding["id"]
        decision = decisions_by_id.get(finding_id, {})
        arbiter_decision = decision.get("decision")
        entries.append({
            "finding_id": finding_id,
            "gate_action": gate_action,
            "author_decision": None,
            "author_reply_digest": decision.get("author_reply_digest"),
            "arbiter_decision": arbiter_decision,
            "producer_family": decision.get("producer_family"),
            "arbiter_family": decision.get("arbiter_family"),
            "unavailable_reason": (decision.get("reason") or None) if arbiter_decision == "undetermined" else None,
        })
        if arbiter_decision == "uphold":
            counts["uphold"] += 1
        elif arbiter_decision == ARBITER_RELEASED:
            counts["released"] += 1
        elif arbiter_decision == "undetermined":
            counts["undetermined"] += 1
    return entries, counts


def _entry_failures(args: argparse.Namespace, arbiter: dict | None) -> dict:
    """Typed entry-failure rows: non-zero exit, or exit 0 without the promised artifact."""
    if args.arbiter_exit == "":
        return {}
    arbiter_exit = int(args.arbiter_exit)
    if arbiter_exit != 0:
        code = "arbiter_entry_failed"
    elif arbiter is None:
        code = "arbiter_artifact_missing"
    else:
        return {}
    return {"arbiter": _entry_failure(code, arbiter_exit, _scrubbed_stderr_tail(args.arbiter_stderr))}


def _write_summary(path: str, reason: str, counts: dict[str, int],
                   failures: dict[str, dict], arbiter_unavailable: str | None,
                   author_source: str) -> None:
    codes = ",".join(f"{side}:{failure['code']}" for side, failure in sorted(failures.items()))
    line = (
        f"REPLY-ARBITER-ENFORCE-SUMMARY-V1 reason={reason} "
        + " ".join(f"{key}={counts[key]}" for key in COUNT_KEYS)
        + f" entry_failures={codes or 'none'}"
        + f" arbiter_unavailable_reason={arbiter_unavailable or 'none'}"
        + f" author_source={author_source}"
    )
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(f"## reply-arbiter-enforce\n\n```\n{line}\n```\n")


def cmd_record(args: argparse.Namespace) -> int:
    audit_path = Path(args.audit)
    audit = _load_json(audit_path)
    if args.status == STATUS_MISSING_AUDIT:
        audit = None
    if args.status != STATUS_MISSING_AUDIT and audit is None:
        # preflight routed this run as decodable; the audit vanishing since is a bug, not data.
        print(f"reply-arbiter-enforce: audit unreadable for status={args.status}", file=sys.stderr)
        return 2
    # Ignore a half-written artifact from a failed entry, even if it is still on disk.
    arbiter = _load_json(Path(args.arbiter)) if args.arbiter and args.arbiter_exit in ("", "0") else None
    arbitrable = _arbitrable_findings(audit) if audit is not None else []
    if audit is not None and args.status == STATUS_OK:
        entries, counts = _build_entries(arbitrable, arbiter)
    else:
        entries = []
        counts = dict.fromkeys(COUNT_KEYS, 0)
        counts["must_respond"], counts["block"] = _count_by_action(arbitrable)
    failures = _entry_failures(args, arbiter)
    reason = REASON_ENTRY_FAILED if args.status == STATUS_OK and failures else args.status
    arbiter_unavailable = (arbiter or {}).get("unavailable_reason")
    if not isinstance(arbiter_unavailable, str):
        arbiter_unavailable = None
    # Preserve the audit's own must_respond / block id sets on both ok and entry-free terminal states.
    must_respond_ids = [finding["id"] for finding in arbitrable if finding["gate_action"] == MUST_RESPOND]
    block_ids = [finding["id"] for finding in arbitrable if finding["gate_action"] == BLOCK]
    record = {
        "schema": SCHEMA_NAME,
        "repository": args.repository,
        "pr": args.pr,
        "head_sha": args.head,
        "run_id": args.run_id,
        "run_attempt": args.run_attempt,
        "reason": reason,
        "audit": {
            "source_attempt": args.audit_attempt or None,
            "sha256": _audit_bytes_digest(audit_path) if audit else None,
            "bytes": audit_path.stat().st_size if audit else None,
        },
        "must_respond_ids": must_respond_ids,
        "block_ids": block_ids,
        "entries": entries,
        "counts": counts,
        "entry_failures": failures,
        "arbiter_unavailable_reason": arbiter_unavailable,
        "author_source": args.author_source,
    }
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(args.out).with_name(Path(args.out).name + ".tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, args.out)
    if args.summary_path:
        _write_summary(
            args.summary_path, reason, counts, failures, arbiter_unavailable, args.author_source)
    print(f"REPLY-ARBITER-ENFORCE-RECORD path={args.out} reason={reason} "
          + " ".join(f"{key}={counts[key]}" for key in COUNT_KEYS))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    preflight = sub.add_parser("preflight", help="route the enforce run; zero model calls off the ok path")
    preflight.add_argument("--audit", required=True)
    preflight.add_argument("--head", required=True, help="checkout head the audit must match")
    preflight.add_argument("--out", required=True, help="key=value file for GITHUB_OUTPUT")
    preflight.set_defaults(func=cmd_preflight)

    record = sub.add_parser("record", help="build the reply-arbiter-enforce/v1 record")
    record.add_argument("--out", required=True)
    record.add_argument("--audit", required=True)
    record.add_argument("--audit-attempt", default="")
    record.add_argument("--head", required=True)
    record.add_argument("--repository", required=True)
    record.add_argument("--pr", type=int, required=True)
    record.add_argument("--run-id", required=True)
    record.add_argument("--run-attempt", required=True)
    record.add_argument("--status", required=True,
                        choices=[STATUS_OK, STATUS_MISSING_AUDIT, STATUS_HEAD_MISMATCH,
                                 STATUS_NO_MUST_RESPOND, STATUS_SCOPE_PREPARE_FAILED])
    record.add_argument("--arbiter", default="")
    record.add_argument("--arbiter-exit", default="")
    record.add_argument("--arbiter-stderr", default="")
    record.add_argument("--summary-path", default="")
    record.add_argument("--author-source", default=AUTHOR_SOURCE_INDEPENDENT,
                        choices=[AUTHOR_SOURCE_INDEPENDENT])
    record.set_defaults(func=cmd_record)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
