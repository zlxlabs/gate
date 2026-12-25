#!/usr/bin/env python3
"""Producer-side carry projection for `--render-previous-context` (card
dlg-20261121-113103-7af1cd, gate-hub review-followup-incremental §2.1).

The top-level ``open_findings`` array is the merge-blocking subset of the
carried previous findings that no already-approved disposition receipt has
released. Blocking follows the previous audit's own semantics: a finding
carrying a ``gate_action`` (blocking-matrix-v1 projection) blocks when it
is ``block`` or ``must_respond`` — a ``comment`` finding never blocks; a
legacy finding without ``gate_action`` blocks on P1 severity only. A
false-positive receipt releases any covered finding; a deferred receipt
releases only a ``must_respond`` finding (legacy audits reject deferred
outright). This is deliberately NOT ``build_finding_relation``'s union:
the source is the previous round's own carried findings, filtered.

stdlib-only; loaded by aggregate.py via importlib spec (sibling-module
pattern) — not a CLI entrypoint.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Callable

_BLOCKING_GATE_ACTIONS = frozenset({"block", "must_respond"})
_KNOWN_GATE_ACTIONS = frozenset({"block", "must_respond", "comment"})
_P1_SEVERITIES = frozenset({"major", "blocker"})
# review-primary accepts exactly these keys when history is available
# (gate-hub previous_round_context.py: required findings/dispositions plus
# optional head_sha/open_findings). Ledger metadata stays off this file.
_REVIEW_PREVIOUS_KEYS = (
    "available", "detail", "head_sha", "findings", "open_findings", "dispositions",
)
def _blocks_merge(finding: dict[str, Any]) -> bool:
    """Merge-blocking under the finding's own blocking semantics."""
    action = finding.get("gate_action")
    if isinstance(action, str) and action in _KNOWN_GATE_ACTIONS:
        return action in _BLOCKING_GATE_ACTIONS
    return finding.get("severity") in _P1_SEVERITIES


def _released_targets(
    findings: list[Any], dispositions: list[Any],
    canonical_finding_key: Callable[[dict[str, Any]], str] | None = None,
    *, head_sha: str | None = None,
) -> set[tuple[str, str]]:
    """Release exact same-head targets validated by the projection."""
    if canonical_finding_key is None:
        return set()
    # #590 stopped issuing rejected receipts; #3034 keeps historical ones
    # as read-only context, not as a release for open_findings.
    same_head = {
        (item["finding_id"], item["finding_key"], item["disposition"])
        for item in dispositions
        if isinstance(head_sha, str) and head_sha and isinstance(item, dict)
        and item.get("head_sha") == head_sha
        and item.get("disposition") in ("false-positive", "deferred")
        and isinstance(item.get("finding_id"), str) and isinstance(item.get("finding_key"), str)
    }
    released: set[tuple[str, str]] = set()
    for finding in findings:
        finding_id = finding.get("id") if isinstance(finding, dict) else None
        if not isinstance(finding_id, str):
            continue
        key = canonical_finding_key(finding)
        if (finding_id, key, "false-positive") in same_head or (
            (finding_id, key, "deferred") in same_head and finding.get("gate_action") == "must_respond"
        ):
            released.add((finding_id, key))
    return released


def _publish_text_files(outputs: list[tuple[str, str]]) -> None:
    """Publish every body only after each temp write has succeeded.

    One writer, two destinations: the ledger snapshot and the review-primary
    projection. A failure removes temps and any destination already replaced
    in this call so neither file is left as a partial JSON.
    """
    staged: list[tuple[Path, Path]] = []
    published: list[Path] = []
    try:
        for index, (path, body) in enumerate(outputs):
            destination = Path(path)
            temporary = destination.with_name(f".{destination.name}.{os.getpid()}.{index}.tmp")
            staged.append((destination, temporary))
            temporary.write_text(body, encoding="utf-8")
        for destination, temporary in staged:
            temporary.replace(destination)
            published.append(destination)
    except OSError:
        for destination in published:
            destination.unlink(missing_ok=True)
        for _destination, temporary in staged:
            temporary.unlink(missing_ok=True)
        raise


def _review_previous_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Project the ledger snapshot onto the review-primary contract."""
    if payload.get("available") is True:
        return {key: payload[key] for key in _REVIEW_PREVIOUS_KEYS}
    detail = payload.get("detail")
    if not isinstance(detail, str):
        raise TypeError("unavailable previous detail must be a string")
    return {"available": False, "detail": detail, "findings": [], "dispositions": []}


def write_previous_context(
    previous: dict[str, Any], dispositions: list[Any], path: str,
    *, canonical_finding_key: Callable[[dict[str, Any]], str] | None = None,
    review_path: str | None = None,
) -> None:
    """Attach ``open_findings`` and persist the producer bytes.

    ``path`` keeps the full snapshot, including same-repo metadata such as
    ``previous_run_id`` and ``previous_run_attempt``. ``review_path``, when
    set, receives only the review-primary keys. Both files are published
    together.
    """
    payload = {
        **previous,
        "dispositions": [
            {key: value for key, value in disposition.items() if key != "finding_key"}
            for disposition in dispositions
        ],
    }
    findings = payload.get("findings")
    if not isinstance(findings, list):
        findings = []
    released = _released_targets(
        findings, dispositions, canonical_finding_key, head_sha=previous.get("head_sha"),
    )
    payload["open_findings"] = [
        finding for finding in findings
        if isinstance(finding, dict) and _blocks_merge(finding)
        and (not released or (finding.get("id"), canonical_finding_key(finding)) not in released)
    ]
    outputs = [(path, json.dumps(payload, ensure_ascii=False) + "\n")]
    if review_path is not None:
        outputs.append((review_path, json.dumps(_review_previous_payload(payload), ensure_ascii=False) + "\n"))
    _publish_text_files(outputs)
