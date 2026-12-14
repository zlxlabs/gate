#!/usr/bin/env python3
"""Ledger validation of the optional terminal arbiter_release block."""
from __future__ import annotations

import re
from typing import Any

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


_RELEASE_ITEM_FIELDS = (
    "finding_id", "producer_family", "arbiter_family", "author_reply_digest",
    "evidence_check_ids", "audit_sha256", "source_attempt",
)


def validate_arbiter_release(block: Any) -> dict[str, Any]:
    """Validate the optional terminal arbiter_release block before ledgering it."""
    if not isinstance(block, dict):
        raise ValueError("arbiter_release must be an object")
    if set(block) != {"released", "released_count", "rejected"}:
        raise ValueError("arbiter_release has unknown or missing fields")
    released = block["released"]
    if not isinstance(released, list) or not released:
        raise ValueError("arbiter_release.released must be a non-empty array")
    projected: list[dict[str, Any]] = []
    for item in released:
        # Independent-verify releases carry no author_reply_digest key at
        # all (there was no author reply to digest); a missing key projects
        # as None. A present key must still be a legal sha256.
        if not isinstance(item, dict) or set(item) not in (
            set(_RELEASE_ITEM_FIELDS),
            set(_RELEASE_ITEM_FIELDS) - {"author_reply_digest"},
        ):
            raise ValueError("arbiter_release.released item has unknown or missing fields")
        for key in ("finding_id", "producer_family", "arbiter_family"):
            if not isinstance(item[key], str) or not item[key]:
                raise ValueError(f"arbiter_release.released item has invalid {key}")
        digest = item.get("author_reply_digest")
        audit_sha = item["audit_sha256"]
        if (
            ("author_reply_digest" in item
             and (not isinstance(digest, str) or _SHA256_RE.fullmatch(digest) is None))
            or not isinstance(audit_sha, str) or _SHA256_RE.fullmatch(audit_sha) is None
        ):
            raise ValueError("arbiter_release.released item has an invalid digest")
        cited = item["evidence_check_ids"]
        if not isinstance(cited, list) or not cited or any(not isinstance(value, str) or not value for value in cited):
            raise ValueError("arbiter_release.released item has invalid evidence_check_ids")
        if not _strict_int(item["source_attempt"]) or item["source_attempt"] <= 0:
            raise ValueError("arbiter_release.released item source_attempt must be a positive integer")
        projected.append({
            "finding_id": item["finding_id"],
            "producer_family": item["producer_family"],
            "arbiter_family": item["arbiter_family"],
            "author_reply_digest": digest,
            "evidence_check_ids": list(cited),
            "audit_sha256": audit_sha,
            "source_attempt": item["source_attempt"],
        })
    if not _strict_int(block["released_count"]) or block["released_count"] != len(projected):
        raise ValueError("arbiter_release.released_count does not match released")
    rejected = block["rejected"]
    if not isinstance(rejected, list):
        raise ValueError("arbiter_release.rejected must be an array")
    projected_rejected: list[dict[str, str]] = []
    for item in rejected:
        if not isinstance(item, dict) or set(item) != {"finding_id", "reason"}:
            raise ValueError("arbiter_release.rejected item has unknown or missing fields")
        if not isinstance(item["finding_id"], str) or not isinstance(item["reason"], str) or not item["reason"]:
            raise ValueError("arbiter_release.rejected item has an invalid field")
        projected_rejected.append({"finding_id": item["finding_id"], "reason": item["reason"]})
    return {
        "released": projected,
        "released_count": len(projected),
        "rejected": projected_rejected,
    }

