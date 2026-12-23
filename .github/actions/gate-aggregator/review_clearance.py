#!/usr/bin/env python3
"""Read-only pre-quality entry point. Only aggregate.py publishes the gate verdict."""
from __future__ import annotations

import base64
import gzip
import os
import sys
import zlib
from pathlib import Path
from tempfile import TemporaryDirectory

import aggregate


def _publish(run_quality: bool, reason: str) -> int:
    value = "true" if run_quality else "false"
    print(f"REVIEW-CLEARANCE run_quality={value} reason={reason}")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        output.write(f"run_quality={value}\n")
    return 0


def _finish_clearance(outcome: aggregate.Outcome, _summary_path: str | None, *,
                      primary_result: str | None = None, **_verdict_outputs: object) -> int:
    # The actual verdict is evaluated again by gate, with real quality evidence.
    return _publish(primary_result == "failure" and outcome.gate_result == "pass",
                    outcome.reason_code or "invalid_input")


def main(argv: list[str]) -> int:
    payload = os.environ["AUDIT_B64"]
    if not payload:
        return _publish(False, "audit_missing")
    try:
        audit = gzip.decompress(base64.b64decode(payload, validate=True))
    except (ValueError, EOFError, gzip.BadGzipFile, zlib.error):
        # Invalid wire evidence is a normal denial, not an evaluator crash.
        return _publish(False, "audit_payload_invalid")
    if str(len(audit)) != os.environ["AUDIT_BYTES_DECLARED"]:
        return _publish(False, "audit_length_mismatch")

    with TemporaryDirectory(prefix="review-clearance-") as audit_dir:
        Path(audit_dir, "primary-review-audit.json").write_bytes(audit)
        return aggregate.main([
            *argv, "--audit-dir", audit_dir, "--quality-result", "success",
            "--caller-checks", "passed", "--preflight-result", os.environ.get("PREFLIGHT_RESULT", "success"),
        ], finish=_finish_clearance)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
