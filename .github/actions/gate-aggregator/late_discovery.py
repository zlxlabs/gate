# Sibling module loaded by importlib spec (aggregate.py / decision.py). A
# static import of its name would fail the entry-import allowlist.
"""Shadow-only classification of remaining P1 findings on round 2+.

This module NEVER changes a gate verdict, reason code, or blocking list. It
only classifies each remaining P1 finding for the shadow panel and structured
``gate_terminal`` record into one of four buckets:

- ``repeat``: still open from the previous round (matched by id, or by
  ``file + category`` with ``±tolerance`` line window; a lineless anchor
  matches any line with the same file and category).
- ``redline``: ``severity == "blocker"`` or category in ``security`` /
  ``test_integrity``.
- ``fix_delta``: newly surfaced non-redline finding whose anchor sits on this
  round's changed lines using hunk **new-side** coordinates (``+start,count``)
  within ``±tolerance`` (or a whole-file change / lineless finding on a
  touched file).
- ``late_discovery``: newly surfaced non-redline finding on code this round
  did not change.

Missing, malformed, or ambiguous evidence (``round < 2``, missing history,
same head, unreadable diff, malformed prior entries, or same-id ambiguity)
marks the whole shadow section as skipped instead of guessing.
"""
from __future__ import annotations

import re
import sys
from typing import Any, Mapping, Optional, Sequence

SHADOW_CLASSIFICATIONS = ("repeat", "fix_delta", "redline", "late_discovery")
_SHADOW_CLASSIFICATION_SET = frozenset(SHADOW_CLASSIFICATIONS)
_REDLINE_CATEGORIES = frozenset({"security", "test_integrity"})
_SHA40_RE = re.compile(r"[0-9a-f]{40}")


def analyze_eligible_prior_rows(
    prior_rows: Sequence[Any], head_sha: str,
) -> tuple[Optional[str], Optional[set[str]], Optional[str]]:
    """Validate eligible prior rows and return ``(latest_head, prior_heads, skip_reason)``.

    Every row marked ``_eligible_primary_round is True`` must carry a valid
    40-hex ``head_sha`` and positive integer ``run_id`` / ``run_attempt``.
    A malformed eligible row returns ``(None, None, "eligible_history_malformed")``
    rather than undercounting rounds or choosing the wrong baseline head.
    Cross-commit round counting deduplicates by head SHA and excludes ``head_sha``.
    """
    latest: Optional[tuple[int, int]] = None
    latest_head: Optional[str] = None
    heads: set[str] = set()
    for row in prior_rows:
        if not isinstance(row, dict) or row.get("_eligible_primary_round") is not True:
            continue
        row_head = row.get("head_sha")
        run_id = row.get("run_id")
        attempt = row.get("run_attempt")
        if (
            type(row_head) is not str
            or not _SHA40_RE.fullmatch(row_head)
            or type(run_id) is not int or run_id <= 0
            or type(attempt) is not int or attempt <= 0
        ):
            return None, None, "eligible_history_malformed"
        key = (run_id, attempt)
        if latest is None or key > latest:
            latest, latest_head = key, row_head
        if row_head != head_sha:
            heads.add(row_head)
    return latest_head, heads, None


def skipped_shadow(reason: str, *, eligible_round: Optional[int] = None) -> dict[str, Any]:
    """Build a structured shadow record representing a skipped classification."""
    return {
        "status": "skipped",
        "skip_reason": reason,
        "eligible_round": eligible_round if type(eligible_round) is int and eligible_round >= 1 else None,
    }


def build_shadow_record(
    *, eligible_round: int, items: Sequence[Mapping[str, str]],
) -> dict[str, Any]:
    """Build a structured shadow record with per-finding buckets and counts."""
    normalized = [
        {"finding_id": item["finding_id"], "classification": item["classification"]}
        for item in items
    ]
    counts = {
        name: sum(item["classification"] == name for item in normalized)
        for name in SHADOW_CLASSIFICATIONS
    }
    return {
        "status": "classified",
        "eligible_round": eligible_round,
        "items": normalized,
        "counts": counts,
    }


def project_shadow_record(raw: Any) -> Optional[dict[str, Any]]:
    """Validate and project a terminal ``late_discovery_shadow`` block for panel rows."""
    if not isinstance(raw, dict):
        return None
    status = raw.get("status")
    if type(status) is not str:
        return None
    eligible_round = raw.get("eligible_round")
    if status == "skipped":
        reason = raw.get("skip_reason")
        if type(reason) is not str or not reason:
            return None
        if eligible_round is not None and (type(eligible_round) is not int or eligible_round < 1):
            return None
        return skipped_shadow(reason, eligible_round=eligible_round)
    if status == "classified":
        if type(eligible_round) is not int or eligible_round < 2:
            return None
        raw_items = raw.get("items")
        if not isinstance(raw_items, list):
            return None
        projected: list[dict[str, str]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                return None
            finding_id, classification = item.get("finding_id"), item.get("classification")
            if type(finding_id) is not str or not finding_id:
                return None
            if type(classification) is not str or classification not in _SHADOW_CLASSIFICATION_SET:
                return None
            projected.append({"finding_id": finding_id, "classification": classification})
        return build_shadow_record(eligible_round=eligible_round, items=projected)
    return None


def _new_side_window_touched(
    hunks: Sequence[tuple[int, int, int, int]], new_line: int, tolerance: int,
) -> bool:
    """Whether any hunk's new side (``+start,count``) intersects ``[new_line-t, new_line+t]``.

    A pure deletion on the new side (``+a,0``) sits between new lines ``a`` and
    ``a+1``; treated as the closed interval ``[a, a+1]`` so an adjacent finding
    counts as touching this round's delta.
    """
    lo = new_line - tolerance
    hi = new_line + tolerance
    for _old_start, _old_count, new_start, new_count in hunks:
        if new_count == 0:
            if lo - 1 <= new_start <= hi:
                return True
        elif new_start <= hi and new_start + new_count - 1 >= lo:
            return True
    return False


def anchor_in_fix_delta(
    hunks_by_file: Mapping[str, Any], path: Any, line: Any, tolerance: int,
) -> bool:
    """True when the finding's anchor sits on this round's changed new-side lines.

    A created/deleted/binary/rename file maps to ``None`` and counts whole-file.
    A lineless finding on a touched file also counts as on the delta.
    """
    if type(path) is not str or path not in hunks_by_file:
        return False
    hunks = hunks_by_file[path]
    if hunks is None or type(line) is not int:
        return True
    return _new_side_window_touched(hunks, line, tolerance)


def _has_identity(item: Any) -> bool:
    """A prior entry must be a dict with valid field types and an id or anchor."""
    if not isinstance(item, dict):
        return False
    for key in ("id", "file", "category"):
        value = item.get(key)
        if value is not None and not isinstance(value, str):
            return False
    line = item.get("line")
    if line is not None and type(line) is not int:
        return False
    finding_id = item.get("id")
    if isinstance(finding_id, str) and finding_id:
        return True
    path, category = item.get("file"), item.get("category")
    return (
        isinstance(path, str) and bool(path)
        and isinstance(category, str) and bool(category)
    )


def _anchor_key(item: Mapping[str, Any]) -> tuple[str, Optional[int], str]:
    line = item.get("line")
    return (
        item.get("file") if isinstance(item.get("file"), str) else "",
        line if type(line) is int else None,
        item.get("category") if isinstance(item.get("category"), str) else "",
    )


def prior_open_findings(
    relation: Any, current_findings: Sequence[Any],
) -> tuple[Optional[tuple[dict[str, Any], ...]], Optional[str]]:
    """Extract the previous round's still-open findings or return a skip reason.

    Because ``finding_relations.build_finding_relation`` merges prior and
    current findings into ``open_findings`` by ID (overwriting a prior anchor
    in place when a current finding shares its ID), this helper rejects:

    - missing / non-list ``open_findings`` (``prior_open_findings_unavailable``);
    - any malformed entry (``prior_open_findings_malformed``);
    - duplicate non-empty IDs in ``current_findings``, ``open_findings``, or
      ``relation["items"]`` (``same_id_ambiguity``);
    - an ID shared by ``open_findings`` and ``current_findings`` whose relation
      is missing/inconsistent or whose overwritten prior anchor could affect
      another current finding's anchor match (``same_id_ambiguity``).
    """
    if not isinstance(relation, dict) or "open_findings" not in relation:
        return None, "prior_open_findings_unavailable"
    open_findings = relation.get("open_findings")
    if not isinstance(open_findings, list):
        return None, "prior_open_findings_unavailable"
    if any(not _has_identity(item) for item in open_findings):
        return None, "prior_open_findings_malformed"

    current_by_id: dict[str, dict[str, Any]] = {}
    for finding in current_findings:
        if not isinstance(finding, dict):
            continue
        finding_id = finding.get("id")
        if isinstance(finding_id, str) and finding_id:
            if finding_id in current_by_id:
                return None, "same_id_ambiguity"
            current_by_id[finding_id] = finding

    open_by_id: dict[str, dict[str, Any]] = {}
    for item in open_findings:
        finding_id = item.get("id")
        if isinstance(finding_id, str) and finding_id:
            if finding_id in open_by_id:
                return None, "same_id_ambiguity"
            open_by_id[finding_id] = item

    items = relation.get("items")
    items_by_id: dict[str, dict[str, Any]] = {}
    referenced_prior_ids: set[str] = set()
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            finding_id = item.get("id")
            if isinstance(finding_id, str) and finding_id:
                if finding_id in items_by_id:
                    return None, "same_id_ambiguity"
                items_by_id[finding_id] = item
            prev_id = item.get("previous_finding_id")
            if isinstance(prev_id, str) and prev_id:
                referenced_prior_ids.add(prev_id)

    shared_ids = set(open_by_id) & set(current_by_id)
    if shared_ids and not isinstance(items, list):
        return None, "same_id_ambiguity"

    drop_ids: set[str] = set()
    same_id_overwritten: set[str] = set()
    for finding_id in shared_ids:
        rel_item = items_by_id.get(finding_id)
        if rel_item is None:
            return None, "same_id_ambiguity"
        rel = rel_item.get("relation_to_previous")
        if type(rel) is not str:
            return None, "same_id_ambiguity"
        if rel == "new":
            if finding_id in referenced_prior_ids:
                return None, "same_id_ambiguity"
            if _anchor_key(open_by_id[finding_id]) != _anchor_key(current_by_id[finding_id]):
                return None, "same_id_ambiguity"
            drop_ids.add(finding_id)
        elif rel in {"repeat", "conflict"}:
            if rel_item.get("previous_finding_id") != finding_id:
                return None, "same_id_ambiguity"
            same_id_overwritten.add(finding_id)
        else:
            return None, "same_id_ambiguity"

    if same_id_overwritten:
        has_conflict = any(
            items_by_id[fid].get("relation_to_previous") != "repeat"
            for fid in same_id_overwritten
        )
        has_other_current = any(
            isinstance(finding, dict) and (
                not isinstance(finding.get("id"), str)
                or not finding["id"]
                or finding["id"] not in same_id_overwritten
            )
            for finding in current_findings
        )
        if has_conflict or has_other_current:
            return None, "same_id_ambiguity"

    return (
        tuple(
            item for item in open_findings
            if not (isinstance(item.get("id"), str) and item["id"] in drop_ids)
        ),
        None,
    )


def _same_anchor(
    current: Mapping[str, Any], prior: Mapping[str, Any], tolerance: int,
) -> bool:
    """Same file and category, with line inside ±tolerance when both have lines.

    When the prior anchor (or current finding) has no line number, matching
    file and category counts as a repeat.
    """
    path, category = current.get("file"), current.get("category")
    if not isinstance(path, str) or not path or path != prior.get("file"):
        return False
    if not isinstance(category, str) or not category or category != prior.get("category"):
        return False
    line, prior_line = current.get("line"), prior.get("line")
    if type(line) is not int or type(prior_line) is not int:
        return True
    return abs(line - prior_line) <= tolerance


def is_still_open(
    finding_id: str, finding: Mapping[str, Any],
    prior: Sequence[Mapping[str, Any]], tolerance: int,
) -> bool:
    """True when the previous round left this same finding open."""
    for item in prior:
        if item.get("id") == finding_id or _same_anchor(finding, item, tolerance):
            return True
    return False


def _index_unique_findings(
    findings: Sequence[Any],
) -> tuple[Optional[dict[str, dict[str, Any]]], Optional[str]]:
    indexed: dict[str, dict[str, Any]] = {}
    for finding in findings:
        if isinstance(finding, dict) and isinstance(finding.get("id"), str) and finding["id"]:
            finding_id = finding["id"]
            if finding_id in indexed:
                return None, "same_id_ambiguity"
            indexed[finding_id] = finding
    return indexed, None


def _skip_context(reason: str, *, eligible_round: Optional[int] = None) -> dict[str, Any]:
    print(f"GATE-LATE-DISCOVERY-SKIPPED: {reason}", file=sys.stderr)
    return skipped_shadow(reason, eligible_round=eligible_round)


def discovery_context(
    *, audit: Any, head_sha: str, eligible_round: int, fix_delta_hunks: Any,
) -> dict[str, Any]:
    """Build the shadow context consumed by ``decision.evaluate``.

    Returns either ``{"status": "ready", ...}`` or a skipped shadow record
    after printing ``GATE-LATE-DISCOVERY-SKIPPED: <reason>``.
    """
    round_num = eligible_round if type(eligible_round) is int and eligible_round >= 1 else None
    if not isinstance(audit, dict):
        return _skip_context("audit_unavailable", eligible_round=round_num)
    relation = audit.get("finding_relation")
    prev_head = relation.get("previous_head_sha") if isinstance(relation, dict) else None
    if isinstance(prev_head, str) and prev_head == head_sha:
        return _skip_context("same_head", eligible_round=round_num)
    if type(eligible_round) is not int or eligible_round < 2:
        return _skip_context("round_lt_2", eligible_round=round_num)
    if not isinstance(prev_head, str) or not prev_head:
        return _skip_context("prev_head_unavailable", eligible_round=eligible_round)
    if fix_delta_hunks is None:
        return _skip_context("fix_delta_unavailable", eligible_round=eligible_round)
    findings = (
        ((audit.get("result") or {}).get("findings") or [])
        if isinstance(audit.get("result"), dict) else []
    )
    prior, skip_reason = prior_open_findings(relation, findings)
    if skip_reason is not None or prior is None:
        return _skip_context(
            skip_reason or "prior_open_findings_unavailable",
            eligible_round=eligible_round,
        )
    return {
        "status": "ready",
        "prior_open_findings": prior,
        "fix_delta_hunks": fix_delta_hunks,
        "eligible_round": eligible_round,
    }


def classify_late_discovery(
    *,
    findings: Sequence[Any],
    remaining_p1_ids: Sequence[str],
    prior_open_findings: Optional[Sequence[Any]],
    fix_delta_hunks: Optional[Mapping[str, Any]],
    eligible_round: int,
    line_tolerance: int,
) -> tuple[tuple[dict[str, str], ...], Optional[str]]:
    """Return ``(items, skip_reason)`` for every remaining P1 finding.

    Each item is ``{"finding_id", "classification"}`` where classification is
    one of ``repeat``, ``redline``, ``fix_delta``, ``late_discovery``.
    """
    if type(eligible_round) is not int or eligible_round < 2:
        return (), "round_lt_2"
    if fix_delta_hunks is None or not isinstance(fix_delta_hunks, Mapping):
        return (), "fix_delta_unavailable"
    if not isinstance(prior_open_findings, (list, tuple)):
        return (), "prior_open_findings_unavailable"
    if any(not _has_identity(item) for item in prior_open_findings):
        return (), "prior_open_findings_malformed"

    seen_prior_ids: set[str] = set()
    for item in prior_open_findings:
        pid = item.get("id")
        if isinstance(pid, str) and pid:
            if pid in seen_prior_ids:
                return (), "same_id_ambiguity"
            seen_prior_ids.add(pid)

    indexed, index_skip = _index_unique_findings(findings)
    if index_skip is not None or indexed is None:
        return (), index_skip or "same_id_ambiguity"

    prior = tuple(prior_open_findings)
    classified: list[dict[str, str]] = []
    for finding_id in remaining_p1_ids:
        if not isinstance(finding_id, str) or not finding_id:
            return (), "finding_record_missing"
        finding = indexed.get(finding_id)
        if finding is None:
            return (), "finding_record_missing"
        category = finding.get("category")
        if is_still_open(finding_id, finding, prior, line_tolerance):
            classification = "repeat"
        elif finding.get("severity") == "blocker" or (
            type(category) is str and category in _REDLINE_CATEGORIES
        ):
            classification = "redline"
        elif anchor_in_fix_delta(
            fix_delta_hunks, finding.get("file"), finding.get("line"), line_tolerance,
        ):
            classification = "fix_delta"
        else:
            classification = "late_discovery"
        classified.append({"finding_id": finding_id, "classification": classification})
    return tuple(classified), None
