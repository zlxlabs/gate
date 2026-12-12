# Sibling module loaded by importlib spec (decision.py). A static import of its
# name would fail the entry-import allowlist, which only knows stdlib + scripts.
"""Classify remaining P1s that should stop blocking after the first full review.

Round 1 stays a full review. From round 2, a non-hard finding that is neither
a still-open previous finding nor anchored on this round's code delta is a
late discovery: it is recorded, but it does not block the merge. Hard findings
(blocker severity, or category security / test_integrity) and still-open
repeats never leave the blocking set. At the cross-head round cap, a
regression introduced by this round's own delta also stops blocking, unless it
is hard or a repeat.

A repeat is the same finding, not the same id string: the previous round's
open findings are matched by id first, then by their anchor (file, category,
and a line inside the ±window). A reviewer that re-labels an id therefore
cannot release a finding it never fixed.

Missing evidence never releases anything. No open-finding list, no readable
delta, or a remaining id with no finding record all keep every finding
blocking; the caller prints ``GATE-LATE-DISCOVERY-SKIPPED:`` for the reason.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

_NEVER_RELEASE_CATEGORIES = frozenset({"security", "test_integrity"})


def _load_neighbor_evidence() -> Any:
    """Reuse the host's neighbor-evidence module, else load the sibling.

    The hunk parser and the git collector live there. A second copy would
    drift the ±line window that receipts already use.
    """
    target = Path(__file__).resolve().with_name("neighbor_evidence.py")
    for module in list(sys.modules.values()):
        module_file = getattr(module, "__file__", None)
        if module_file and Path(module_file).resolve() == target:
            return module
    spec = importlib.util.spec_from_file_location(
        "gate_neighbor_evidence_for_late_discovery", target,
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def anchor_in_fix_delta(
    hunks_by_file: Mapping[str, Any], path: Any, line: Any, tolerance: int,
) -> bool:
    """True when the finding's anchor sits on this round's changed lines.

    A new or deleted file has no hunk headers and still counts: the file is in
    the delta. A finding with no line number counts when its file is in the
    delta. An unknown file does not.
    """
    if not isinstance(path, str) or path not in hunks_by_file:
        return False
    hunks = hunks_by_file[path]
    if hunks is None or type(line) is not int:
        return True
    return _load_neighbor_evidence().anchor_window_touched(hunks, line, tolerance)


def _has_identity(item: Any) -> bool:
    """A prior entry must be nameable: a non-empty id or a real anchor."""
    if not isinstance(item, dict):
        return False
    finding_id = item.get("id")
    if isinstance(finding_id, str) and finding_id:
        return True
    path, category = item.get("file"), item.get("category")
    return (
        isinstance(path, str) and bool(path)
        and isinstance(category, str) and bool(category)
    )


def prior_open_findings(
    relation: Any, current_findings: Sequence[Any],
) -> Optional[tuple[dict[str, Any], ...]]:
    """The previous round's still-open findings.

    ``open_findings`` is the *next* carry set: the relation builder seeds it
    with the previous round's open findings and then appends this round's own.
    An entry this round reported as ``new`` is therefore current, not prior —
    keeping it would make every finding its own repeat and release nothing,
    ever. Repeat and conflict entries stay: their prior row is what is still
    open.

    ``None`` means the evidence cannot be trusted: no relation block, no
    ``open_findings`` key, a value that is not a list, or any entry that is not
    an object with a non-empty id or a usable anchor. A malformed entry could
    be a still-open repeat, so it closes the release instead of being skipped.
    An explicit empty list is a real answer — nothing was left open.
    """
    if not isinstance(relation, dict) or "open_findings" not in relation:
        return None
    open_findings = relation.get("open_findings")
    if not isinstance(open_findings, list):
        return None
    if any(not _has_identity(item) for item in open_findings):
        return None
    items = relation.get("items")
    new_ids = {
        item.get("id") for item in items if isinstance(item, dict)
        and item.get("relation_to_previous") == "new"
    } if isinstance(items, list) else set()
    current_ids = {
        finding["id"] for finding in current_findings
        if isinstance(finding, dict) and isinstance(finding.get("id"), str) and finding["id"]
    }
    return tuple(
        item for item in open_findings
        if not (
            isinstance(item.get("id"), str)
            and item["id"] in current_ids and item["id"] in new_ids
        )
    )


def _same_anchor(
    current: Mapping[str, Any], prior: Mapping[str, Any], tolerance: int,
) -> bool:
    """Same file, same category, line inside the same ±tolerance window."""
    path, category = current.get("file"), current.get("category")
    if not isinstance(path, str) or not path or path != prior.get("file"):
        return False
    if not isinstance(category, str) or not category or category != prior.get("category"):
        return False
    line, prior_line = current.get("line"), prior.get("line")
    if type(line) is not int or type(prior_line) is not int:
        return type(line) is not int and type(prior_line) is not int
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


def _finding_index(findings: Sequence[Any]) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for finding in findings:
        if isinstance(finding, dict) and isinstance(finding.get("id"), str) and finding["id"]:
            indexed.setdefault(finding["id"], finding)
    return indexed


def discovery_context(
    *, audit: Any, head_sha: str, eligible_round: int, fix_delta_hunks: Any,
) -> Optional[dict[str, Any]]:
    """The context ``evaluate`` consumes, or ``None`` when nothing may move.

    Round 1, a missing previous head, a rerun of the same head, and a prior
    round whose open findings were not recorded are all ineligible. An
    unreadable delta (``fix_delta_hunks is None``) is reported by the caller
    before it gets here and also returns ``None``.
    """
    if not isinstance(audit, dict):
        print("GATE-LATE-DISCOVERY-SKIPPED: audit_unavailable", file=sys.stderr)
        return None
    relation = audit.get("finding_relation")
    prev_head = relation.get("previous_head_sha") if isinstance(relation, dict) else None
    if not isinstance(prev_head, str) or not prev_head:
        print("GATE-LATE-DISCOVERY-SKIPPED: prev_head_unavailable", file=sys.stderr)
        return None
    if prev_head == head_sha:
        print("GATE-LATE-DISCOVERY-SKIPPED: same_head", file=sys.stderr)
        return None
    if type(eligible_round) is not int or eligible_round < 2:
        return None
    if fix_delta_hunks is None:
        return None
    prior = prior_open_findings(
        relation, ((audit.get("result") or {}).get("findings") or [])
        if isinstance(audit.get("result"), dict) else [],
    )
    if prior is None:
        print("GATE-LATE-DISCOVERY-SKIPPED: prior_open_findings_unavailable", file=sys.stderr)
        return None
    return {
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
    round_limit: int,
    line_tolerance: int,
) -> tuple[tuple[dict[str, str], ...], Optional[str]]:
    """Return (released, skip_reason).

    ``released`` entries are ``{"finding_id", "classification"}`` with
    classification ``late_discovery`` or ``round_budget``. An empty release
    with a skip reason means the evidence was not good enough to downgrade
    anything; the caller prints that reason and keeps every finding blocking.
    """
    if type(eligible_round) is not int or eligible_round < 2:
        return (), None
    if fix_delta_hunks is None:
        return (), "fix_delta_unavailable"
    if not isinstance(prior_open_findings, (list, tuple)) or any(
        not _has_identity(item) for item in prior_open_findings
    ):
        return (), "prior_open_findings_unavailable"
    prior = tuple(prior_open_findings)
    indexed = _finding_index(findings)
    at_cap = type(round_limit) is int and round_limit > 0 and eligible_round >= round_limit
    released: list[dict[str, str]] = []
    for finding_id in remaining_p1_ids:
        if not isinstance(finding_id, str) or not finding_id:
            continue
        finding = indexed.get(finding_id)
        if finding is None:
            # An id with no finding record cannot be shown to be new or off the
            # delta, so it keeps blocking instead of silently vanishing.
            continue
        if is_still_open(finding_id, finding, prior, line_tolerance):
            continue
        severity = finding.get("severity")
        category = finding.get("category")
        if severity == "blocker" or category in _NEVER_RELEASE_CATEGORIES:
            continue
        on_delta = anchor_in_fix_delta(
            fix_delta_hunks, finding.get("file"), finding.get("line"), line_tolerance,
        )
        if not on_delta:
            classification = "late_discovery"
        elif at_cap:
            classification = "round_budget"
        else:
            continue
        released.append({"finding_id": finding_id, "classification": classification})
    return tuple(released), None
