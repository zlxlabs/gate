"""Validate a single terminal envelope for the current-round panel."""
from __future__ import annotations

import re
from typing import Any

from gate_aggregate_models import (
    GATE_RESULT_DOMAIN, PANEL_HISTORY_ROW_SCHEMA_VERSION,
    TERMINAL_CLASSIFICATION_DOMAIN, TERMINAL_PRIMARY_VERDICT_DOMAIN, _is_strict_int,
)


def _terminal_row(record: Any, *, repository: str, repository_id: int, pr_number: int, _ports: Any) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ValueError("gate terminal artifact is not a JSON object")
    if type(record.get("schema_version")) is not int or record.get("schema_version") != 1 or record.get("kind") != "gate_terminal":
        raise ValueError("gate terminal artifact has an unsupported schema")
    if record.get("repository") != repository or record.get("repository_id") != repository_id or record.get("pr_number") != pr_number:
        raise ValueError("gate terminal artifact identity does not match this PR")
    for field_name in ("run_id", "run_attempt"):
        if not _is_strict_int(record.get(field_name)) or record[field_name] <= 0:
            raise ValueError(f"gate terminal {field_name} must be a positive integer")
    if not isinstance(record.get("head_sha"), str) or not record["head_sha"]:
        raise ValueError("gate terminal head_sha must be a non-empty string")
    if record.get("gate_result") not in GATE_RESULT_DOMAIN:
        raise ValueError("gate terminal gate_result is outside the finite domain")
    if record.get("primary_verdict") not in (None,) + TERMINAL_PRIMARY_VERDICT_DOMAIN:
        raise ValueError("gate terminal primary_verdict is outside the finite domain")
    reason = record.get("reason_code")
    if (record.get("classification") not in TERMINAL_CLASSIFICATION_DOMAIN
            or not isinstance(reason, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", reason)):
        raise ValueError("gate terminal classification/reason_code is outside the finite domain")
    row = {
        "schema_version": PANEL_HISTORY_ROW_SCHEMA_VERSION,
        "repository": repository,
        "run_id": record["run_id"],
        "run_attempt": record["run_attempt"],
        "head_sha": record["head_sha"],
        "gate_result": record["gate_result"],
        "primary_verdict": record.get("primary_verdict"),
        "classification": record["classification"],
        "reason_code": reason,
    }
    if "finding_relation" in record:
        try:
            row["finding_relation"] = _ports._FINDING_RELATIONS.validate_finding_relation_block(record["finding_relation"])
        except _ports._FINDING_RELATIONS.FindingRelationError as exc:
            raise ValueError(str(exc)) from exc
    return row
