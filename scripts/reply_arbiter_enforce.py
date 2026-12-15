#!/usr/bin/env python3
"""reply-arbiter-enforce record builder (#2649 card D2).

Observation record for the ``reply_arbiter_enforce`` job. Routing (``preflight``)
and recording (``record``) match the shadow channel's contract — missing or
unreadable audits, head mismatch, and audits without ``must_respond`` end with
zero model calls — but the schema is ``reply-arbiter-enforce/v1`` and the Silo
prefix is ``reply-arbiter-enforce-v1-``. The job publishes the arbiter artifact
itself (gzip+base64 job output) only when both legs exit 0; this script does
not decide the gate. A non-zero entry is recorded and the process still exits 0
so the job stays green and the gate sees an empty release output.

``extract-agent-replies`` is the downstream-agent channel: the PR author (an agent) can
answer ``must_respond`` findings with a fenced ``gate-author-replies-v1`` block in a PR
comment. Only comments whose ``author_association`` is trusted (OWNER / MEMBER /
COLLABORATOR) count, the payload must name the current head and carry
``schema=author-replies/v1`` with a non-empty ``replies`` list, and the newest matching
comment wins. A hit skips the simulated author leg entirely; a miss is fail-open
(status=miss, exit 0) so the job runs the arbiter in independent-verify mode
(no author replies; ``author_source=independent_verify``, gate-hub#3110), while
a fetch failure is status=error, which still runs the arbiter for the audit
trail but publishes ``author_source=fetch_failed`` — not a legal release mode,
so the aggregator releases nothing.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from scrub_outbound import runtime_values_from_environment, scrub_outbound_text  # noqa: E402

SCHEMA_NAME = "reply-arbiter-enforce/v1"
PREFLIGHT_MARKER = "REPLY-ARBITER-ENFORCE-PREFLIGHT"
AGENT_REPLIES_MARKER = "REPLY-ARBITER-ENFORCE-AGENT-REPLIES"
BLOCKING_RELEASE_MARKER = "REPLY-ARBITER-ENFORCE-RELEASE-SIGNAL"

# Downstream-agent author replies channel (gate-hub#3034).
AGENT_REPLIES_SCHEMA = "author-replies/v1"
AGENT_REPLIES_FENCE = re.compile(
    r"^```gate-author-replies-v1[ \t]*\r?\n(.*?)^```[ \t]*\r?$", re.MULTILINE | re.DOTALL)
AGENT_REPLIES_STATUS_HIT = "hit"
AGENT_REPLIES_STATUS_MISS = "miss"
AGENT_REPLIES_STATUS_ERROR = "error"
AGENT_REPLIES_OK = "ok"
AGENT_REPLIES_NO_MATCHING_COMMENT = "no_matching_comment"
AGENT_REPLIES_FETCH_FAILED = "fetch_failed"
TRUSTED_AUTHOR_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
COMMENTS_FETCH_TIMEOUT_S = 120
AUTHOR_SOURCE_AGENT = "agent_comment"
AUTHOR_SOURCE_BUILTIN = "builtin_reply_author"
AUTHOR_SOURCE_INDEPENDENT = "independent_verify"
AUTHOR_SOURCE_FETCH_FAILED = "fetch_failed"

STATUS_OK = "ok"
STATUS_MISSING_AUDIT = "missing_audit"
STATUS_HEAD_MISMATCH = "head_mismatch"
STATUS_NO_MUST_RESPOND = "no_must_respond"
STATUS_SCOPE_PREPARE_FAILED = "scope_prepare_failed"
REASON_ENTRY_FAILED = "entry_failed"
MUST_RESPOND = "must_respond"

AUTHOR_UNAVAILABLE = "unavailable"
ARBITER_RELEASED = "overturn"

STDERR_TAIL_BYTES = 4096

COUNT_KEYS = (
    "must_respond", "concede", "rebut", "unavailable",
    "released", "uphold", "undetermined",
)


def _load_json(path: Path) -> dict | None:
    """Parse a JSON object file; anything unreadable or non-object is None (routed, not raised)."""
    try:
        payload = json.loads(path.read_bytes())
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _must_respond_findings(audit: dict) -> list[dict]:
    """The audit's ``gate_action=must_respond`` findings, in audit order (reply scope)."""
    findings = (audit.get("result") or {}).get("findings")
    if not isinstance(findings, list):
        return []
    return [
        finding for finding in findings
        if isinstance(finding, dict) and finding.get("gate_action") == MUST_RESPOND
        and isinstance(finding.get("id"), str)
    ]


def _audit_bytes_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _reply_digest(reply: dict) -> str:
    """Same rule as gate-hub review.arbiter_replies.reply_digest (canonical JSON sha256)."""
    canonical = json.dumps(reply, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _emit_kv(marker: str, out: Path | None, values: dict[str, str]) -> None:
    """Print one ``MARKER k=v ...`` line and, when a path is given, atomically write it."""
    print(f"{marker} " + " ".join(f"{key}={value}" for key, value in values.items()))
    if out is None:
        return
    lines = "".join(f"{key}={value}\n" for key, value in values.items())
    tmp = out.with_name(out.name + ".tmp")
    tmp.write_text(lines, encoding="utf-8")
    os.replace(tmp, out)


def cmd_preflight(args: argparse.Namespace) -> int:
    audit_path = Path(args.audit)
    audit = _load_json(audit_path)
    values: dict[str, str] = {
        "status": STATUS_MISSING_AUDIT, "must_respond": "0",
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
        must_respond = _must_respond_findings(audit)
        values["must_respond"] = str(len(must_respond))
        values["status"] = (
            STATUS_HEAD_MISMATCH if head_sha != args.head
            else STATUS_NO_MUST_RESPOND if not must_respond
            else STATUS_OK
        )
    _emit_kv(PREFLIGHT_MARKER, Path(args.out), values)
    return 0


def _is_agent_replies(candidate: object, head: str) -> bool:
    """Schema, head, and a non-empty reply list: the three fields the arbiter leg needs."""
    if not isinstance(candidate, dict):
        return False
    if candidate.get("schema") != AGENT_REPLIES_SCHEMA or candidate.get("head") != head:
        return False
    replies = candidate.get("replies")
    return isinstance(replies, list) and len(replies) > 0


def _agent_replies_payload(body: str, head: str) -> dict | None:
    """Newest valid ``gate-author-replies-v1`` payload inside one comment body, else None."""
    payload = None
    for match in AGENT_REPLIES_FENCE.finditer(body):
        try:
            candidate = json.loads(match.group(1))
        except ValueError:
            continue
        if _is_agent_replies(candidate, head):
            payload = candidate
    return payload


def _parse_comments(text: str) -> list[dict] | None:
    """Comment list from gh output; ``--paginate`` emits one JSON array per page."""
    decoder = json.JSONDecoder()
    comments: list[dict] = []
    index = 0
    while index < len(text):
        while index < len(text) and text[index] in " \t\r\n":
            index += 1
        if index >= len(text):
            break
        try:
            document, index = decoder.raw_decode(text, index)
        except ValueError:
            return None
        for comment in document if isinstance(document, list) else [document]:
            if not isinstance(comment, dict):
                return None
            comments.append(comment)
    return comments


def _fetch_comments(repository: str, pr: int) -> list[dict] | None:
    """PR issue comments through gh; None on any failure so the caller stays fail-open."""
    try:
        completed = subprocess.run(
            ["gh", "api", "--paginate", f"repos/{repository}/issues/{pr}/comments"],
            capture_output=True, text=True, timeout=COMMENTS_FETCH_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return _parse_comments(completed.stdout)


def _comment_source(args: argparse.Namespace) -> list[dict] | None:
    if not args.comments_file:
        return _fetch_comments(args.repo, args.pr)
    try:
        text = Path(args.comments_file).read_text(encoding="utf-8")
    except OSError:
        return None
    return _parse_comments(text)


def cmd_extract_agent_replies(args: argparse.Namespace) -> int:
    """Fail-closed extraction: trusted authors only, newest match wins, a miss still exits 0."""
    out = Path(args.out)
    comments = _comment_source(args)
    # Fetch failure is error, not miss: a miss proves there was no reply,
    # an error proves nothing, so the job must not release on it.
    status = AGENT_REPLIES_STATUS_MISS if comments is not None else AGENT_REPLIES_STATUS_ERROR
    reason = AGENT_REPLIES_FETCH_FAILED
    payload = None
    untrusted = 0
    if comments is not None:
        reason = AGENT_REPLIES_NO_MATCHING_COMMENT
        for comment in comments:
            user = comment.get("user")
            if (comment.get("author_association") not in TRUSTED_AUTHOR_ASSOCIATIONS
                    and not (args.pr_author and isinstance(user, dict)
                             and user.get("login") == args.pr_author)):
                untrusted += 1
                continue
            body = comment.get("body")
            if not isinstance(body, str):
                continue
            candidate = _agent_replies_payload(body, args.head)
            if candidate is not None:
                payload = candidate
    if payload is None:
        # Nothing trustworthy to publish: leftover bytes must never reach the arbiter leg.
        out.unlink(missing_ok=True)
    else:
        status = AGENT_REPLIES_STATUS_HIT
        reason = AGENT_REPLIES_OK
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_name(out.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, out)
    _emit_kv(
        AGENT_REPLIES_MARKER, Path(args.status_out) if args.status_out else None,
        {"status": status, "reason": reason, "comments": len(comments) if comments is not None else 0,
         "untrusted": untrusted})
    return 0


def _load_aggregator_module(name: str):
    """Load one gate-aggregator module from this workflow's sparse checkout."""
    root = Path(__file__).resolve().parents[1] / ".github" / "actions" / "gate-aggregator"
    spec = importlib.util.spec_from_file_location(f"gate_enforce_{name}", root / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _blocking_ids(audit: dict) -> set[str] | None:
    """Audit findings the aggregator requires to be cleared before a green flip."""
    gate_action = _load_aggregator_module("gate_action")
    projection = gate_action.blocking_projection(audit)
    if projection is None:
        findings = gate_action.p1_findings(audit)
        if findings is None:
            return None
        return {item[0] for item in findings}
    return {item[0] for item in projection[0]}


def _int_or_none(value: str) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def cmd_blocking_release_signal(args: argparse.Namespace) -> int:
    """Publish whether this round's arbiter payload releases every blocking finding."""
    audit_path = Path(args.audit) if args.audit else None
    audit = _load_json(audit_path) if audit_path and audit_path.is_file() else None
    result = False
    payload_b64 = sys.stdin.read().strip() if args.payload_stdin else ""
    audit_source_attempt = _int_or_none(args.audit_attempt)
    if isinstance(audit, dict) and payload_b64 and audit_source_attempt is not None:
        arbiter_release = _load_aggregator_module("arbiter_release")
        identity = SimpleNamespace(
            repository_id=_int_or_none(args.repository_id), head_sha=args.head,
            run_id=_int_or_none(args.run_id), run_attempt=_int_or_none(args.run_attempt),
            pr=_int_or_none(args.pr),
        )
        release = arbiter_release.consume_arbiter_release(
            payload_b64=payload_b64,
            release_attempt=args.release_attempt,
            release_mode=args.release_mode,
            switch_state=args.switch_state,
            audit=audit,
            audit_bytes=audit_path.read_bytes(),
            identity=identity,
            repository=args.repository,
            audit_source_attempt=audit_source_attempt,
        )
        if release is not None:
            blocking_ids = _blocking_ids(audit)
            released_ids = {item.get("finding_id") for item in release.get("released", [])}
            result = bool(blocking_ids) and blocking_ids <= released_ids
    _emit_kv(BLOCKING_RELEASE_MARKER, Path(args.out) if args.out else None,
             {"all_blocking_released": "true" if result else "false"})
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


def _entry_failure(code: str, exit_code: int | None, stderr_tail: str | None) -> dict:
    failure = {"code": code, "exit": exit_code}
    if stderr_tail:
        failure["stderr_tail"] = stderr_tail
    return failure


def _build_entries(
    audit: dict, replies: dict | None, arbiter: dict | None,
) -> tuple[list[dict], dict[str, int]]:
    """Join must_respond findings with producer artifacts by finding id; derive counters."""
    replies_by_id: dict[str, dict] = {}
    if replies:
        for reply in replies.get("replies") or []:
            if isinstance(reply, dict) and isinstance(reply.get("finding_id"), str):
                replies_by_id[reply["finding_id"]] = reply
    decisions_by_id: dict[str, dict] = {}
    if arbiter:
        for decision in arbiter.get("decisions") or []:
            if isinstance(decision, dict) and isinstance(decision.get("finding_id"), str):
                decisions_by_id[decision["finding_id"]] = decision

    entries: list[dict] = []
    counts = dict.fromkeys(COUNT_KEYS, 0)
    for finding in _must_respond_findings(audit):
        counts["must_respond"] += 1
        finding_id = finding["id"]
        reply = replies_by_id.get(finding_id)
        decision = decisions_by_id.get(finding_id)
        author_decision = reply.get("decision") if reply else None
        arbiter_decision = decision.get("decision") if decision else None
        digest = (decision or {}).get("author_reply_digest")
        if digest is None and reply is not None:
            digest = _reply_digest(reply)
        unavailable_reason = None
        if decision is not None:
            if decision.get("decision") == "undetermined" and decision.get("reason"):
                unavailable_reason = decision["reason"]
        entries.append({
            "finding_id": finding_id,
            "author_decision": author_decision,
            "author_reply_digest": digest,
            "arbiter_decision": arbiter_decision,
            "producer_family": (decision or {}).get("producer_family"),
            "arbiter_family": (decision or {}).get("arbiter_family"),
            "unavailable_reason": unavailable_reason,
        })
        if author_decision in ("concede", "rebut", AUTHOR_UNAVAILABLE):
            counts[author_decision] += 1
        if arbiter_decision == "uphold":
            counts["uphold"] += 1
        elif arbiter_decision == ARBITER_RELEASED:
            counts["released"] += 1
        elif arbiter_decision == "undetermined":
            counts["undetermined"] += 1
    return entries, counts


def _entry_failures(args: argparse.Namespace, replies: dict | None, arbiter: dict | None) -> dict:
    """Typed entry-failure rows: non-zero exit, or exit 0 without the promised artifact."""
    failures: dict[str, dict] = {}
    author_exit = None if args.author_exit == "" else int(args.author_exit)
    arbiter_exit = None if args.arbiter_exit == "" else int(args.arbiter_exit)
    if author_exit is not None:
        if author_exit != 0:
            failures["author"] = _entry_failure(
                "author_entry_failed", author_exit, _scrubbed_stderr_tail(args.author_stderr))
        elif replies is None and args.author_source not in (
                AUTHOR_SOURCE_INDEPENDENT, AUTHOR_SOURCE_FETCH_FAILED):
            # Independent-verify (and fetch-failed, which also ran the arbiter
            # without an author leg) has no author artifact to be missing.
            failures["author"] = _entry_failure(
                "author_artifact_missing", author_exit, _scrubbed_stderr_tail(args.author_stderr))
    if arbiter_exit is not None:
        if arbiter_exit != 0:
            failures["arbiter"] = _entry_failure(
                "arbiter_entry_failed", arbiter_exit, _scrubbed_stderr_tail(args.arbiter_stderr))
        elif arbiter is None:
            failures["arbiter"] = _entry_failure(
                "arbiter_artifact_missing", arbiter_exit, _scrubbed_stderr_tail(args.arbiter_stderr))
    return failures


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
    # Residue guard: an entry that exited non-zero must not contribute artifacts — the
    # caller removes them, and this side additionally ignores the paths so a stale or
    # half-written file can never be joined into the record as if the leg succeeded.
    author_leg_ok = args.author_exit in ("", "0")
    arbiter_leg_ok = author_leg_ok and args.arbiter_exit in ("", "0")
    replies = _load_json(Path(args.replies)) if args.replies and author_leg_ok else None
    arbiter = _load_json(Path(args.arbiter)) if args.arbiter and arbiter_leg_ok else None
    # Only the ok path ran the entries; head_mismatch / no_must_respond stay entry-free and
    # report the audit's must_respond count informationally (zero model calls either way).
    if audit is not None and args.status == STATUS_OK:
        entries, counts = _build_entries(audit, replies, arbiter)
    else:
        entries = []
        counts = dict.fromkeys(COUNT_KEYS, 0)
        counts["must_respond"] = len(_must_respond_findings(audit)) if audit else 0
    failures = _entry_failures(args, replies, arbiter)
    # An ok-routed run whose entries failed is recorded as entry_failed: the reason field
    # answers "did this enforce run produce a complete observation".
    reason = args.status
    if args.status == STATUS_OK and failures:
        reason = REASON_ENTRY_FAILED
    arbiter_unavailable = (arbiter or {}).get("unavailable_reason")
    if not isinstance(arbiter_unavailable, str):
        arbiter_unavailable = None
    must_respond_ids = [entry["finding_id"] for entry in entries]
    if audit is not None and args.status != STATUS_OK:
        # entry-free terminal states still report the audit's own must_respond id set.
        must_respond_ids = [finding["id"] for finding in _must_respond_findings(audit)]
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
        "entries": entries,
        "counts": counts,
        "entry_failures": failures,
        "arbiter_unavailable_reason": arbiter_unavailable,
        "author_source": args.author_source,
    }
    # out/ is created only by the model-leg step, which non-ok routes skip
    # (no_must_respond, head_mismatch, scope_prepare_failed, missing_audit).
    # Record is the sole writer of --out, so it creates the parent itself.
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
    record.add_argument("--replies", default="")
    record.add_argument("--arbiter", default="")
    record.add_argument("--author-exit", default="")
    record.add_argument("--arbiter-exit", default="")
    record.add_argument("--author-stderr", default="")
    record.add_argument("--arbiter-stderr", default="")
    record.add_argument("--summary-path", default="")
    record.add_argument("--author-source", default=AUTHOR_SOURCE_INDEPENDENT,
                        choices=[AUTHOR_SOURCE_AGENT, AUTHOR_SOURCE_BUILTIN,
                                 AUTHOR_SOURCE_INDEPENDENT, AUTHOR_SOURCE_FETCH_FAILED])
    record.set_defaults(func=cmd_record)

    extract = sub.add_parser(
        "extract-agent-replies",
        help="extract a trusted downstream-agent author-replies/v1 comment (miss is exit 0)")
    extract.add_argument("--repo", required=True)
    extract.add_argument("--pr", type=int, required=True)
    extract.add_argument("--pr-author", default="", help="only pass for same-repository PRs (head.repo.full_name == repository); never pass for fork PRs")
    extract.add_argument("--head", required=True, help="current PR head the payload must name")
    extract.add_argument("--out", required=True,
                         help="author-replies/v1 file, written only on a hit")
    extract.add_argument("--status-out", default="", help="key=value file for GITHUB_OUTPUT")
    extract.add_argument("--comments-file", default="",
                         help="offline comment JSON instead of gh api (tests)")
    extract.set_defaults(func=cmd_extract_agent_replies)

    signal = sub.add_parser(
        "blocking-release-signal",
        help="emit all_blocking_released when the arbiter payload releases every blocking finding",
    )
    signal.add_argument("--audit", default="")
    signal.add_argument("--payload-stdin", action="store_true")
    signal.add_argument("--audit-attempt", default="")
    signal.add_argument("--release-attempt", default="")
    signal.add_argument("--release-mode", default="")
    signal.add_argument("--switch-state", default="")
    signal.add_argument("--repository", default="")
    signal.add_argument("--repository-id", default="")
    signal.add_argument("--pr", default="")
    signal.add_argument("--head", default="")
    signal.add_argument("--run-id", default="")
    signal.add_argument("--run-attempt", default="")
    signal.add_argument("--out", default="")
    signal.set_defaults(func=cmd_blocking_release_signal)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
