#!/usr/bin/env python3
"""Issue immutable disposition artifacts from a canonical primary audit.

audit_digest is SHA-256 of the stable audit subset (scope fields + sorted
finding file/line/category/severity + verdict) via convergence.canonical_audit_digest.
The audit file's raw bytes are not stable across reruns (duration/tokens/
timestamps), so they are not hashed here.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET


SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
TRACKING_ISSUE_URL = re.compile(r"https://github\.com/([^/]+)/([^/]+)/issues/([1-9][0-9]*)")
COUNTEREVIDENCE_FIELDS = ("command", "output", "result", "pointer")
DISPOSITIONS = frozenset({"false-positive", "deferred", "rejected", "rebut"})
# gate-hub design 261122 §8.4/§8.9: rejecting a test_integrity or security
# finding requires owner confirmation; no owner-confirmation flow exists yet,
# so issuance refuses these categories outright for rejected.
REJECTED_OWNER_CATEGORIES = frozenset({"test_integrity", "security"})


def _load_convergence():
    path = Path(__file__).resolve().parents[1] / "gate-aggregator" / "convergence.py"
    spec = importlib.util.spec_from_file_location("gate_convergence_from_disposition", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"convergence module is unavailable: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_CONVERGENCE = _load_convergence()
SCHEMA_VERSION = _CONVERGENCE.DISPOSITION_RECEIPT_SCHEMA_VERSION
_RERUN_EXCERPT_MAX = 2000


def _load_behavior():
    path = Path(__file__).resolve().parents[1] / "gate-aggregator" / "behavior_counterevidence.py"
    spec = importlib.util.spec_from_file_location("gate_behavior_from_disposition", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"behavior counterevidence module is unavailable: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_BEHAVIOR = _load_behavior()


def _load_gate_action():
    path = Path(__file__).resolve().parents[1] / "gate-aggregator" / "gate_action.py"
    spec = importlib.util.spec_from_file_location("gate_action_from_disposition", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"gate_action module is unavailable: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_GATE_ACTION = _load_gate_action()


def _require_head_objects(head_sha: str, pathspec: str, repo_dir: Path) -> None:
    """Reject repo_dir that cannot serve the allowlisted grep offline.

    gate#302: a blob-filtered clone holds the commit but defers blobs to the
    promisor remote, so git grep spends its whole budget on one network round
    trip per blob and dies on the rerun timeout with no diagnosis. rev-list
    --missing=print lists those objects instead of fetching them, so a partial
    clone now fails fast with its own reason literal.
    """
    argv = ["git", "rev-list", "--objects", "--missing=print", head_sha, "--", pathspec]
    try:
        completed = subprocess.run(
            argv,
            cwd=repo_dir,
            capture_output=True,
            timeout=_CONVERGENCE.COUNTEREVIDENCE_RERUN_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("counterevidence_rerun_timeout") from exc
    except OSError as exc:
        raise ValueError("counterevidence_rerun_failed") from exc
    if completed.returncode != 0 or any(
        line.startswith(b"?") for line in (completed.stdout or b"").splitlines()
    ):
        raise ValueError("counterevidence_head_object_missing")


def rerun_counterevidence(
    command: str, head_sha: str, repo_dir: Path, *,
    match_expectation: str = "present", base_sha: str | None = None,
) -> dict:
    """Execute the allowlisted git-grep command against repo_dir.

    Returns the gate_rerun object. Raises ValueError with a reason literal
    when the command is not allowlisted, repo_dir lacks base/head objects,
    matches nothing, times out, or fails.
    """
    if match_expectation not in {"present", "absent"}:
        raise ValueError("counterevidence_match_expectation_invalid")
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise ValueError("counterevidence_command_not_allowlisted") from exc
    reason = _CONVERGENCE.counterevidence_argv_reason(argv, head_sha)
    if reason is not None:
        raise ValueError(reason)
    base_rerun = None
    if match_expectation == "absent":
        if not isinstance(base_sha, str) or re.fullmatch(r"[0-9a-f]{40}", base_sha) is None:
            raise ValueError("counterevidence_base_sha_invalid")
        base_argv = [*argv[:6], base_sha, *argv[7:]]
        base_rerun = rerun_counterevidence(
            shlex.join(base_argv), base_sha, repo_dir,
        )
    _require_head_objects(head_sha, argv[-1], repo_dir)
    try:
        completed = subprocess.run(
            argv,
            cwd=repo_dir,
            capture_output=True,
            timeout=_CONVERGENCE.COUNTEREVIDENCE_RERUN_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError("counterevidence_rerun_timeout") from exc
    except OSError as exc:
        raise ValueError("counterevidence_rerun_failed") from exc
    stdout = completed.stdout or b""
    if completed.returncode == 1:
        if match_expectation != "absent":
            raise ValueError("counterevidence_rerun_no_match")
        if stdout:
            raise ValueError("counterevidence_rerun_failed")
        return {
            "argv": argv,
            "exit_code": 1,
            "match_count": 0,
            "stdout_sha256": _sha256_bytes(stdout),
            "excerpt": (
                f"base {base_sha[:12]}: {base_rerun['match_count']} matches; "
                f"head {head_sha[:12]}: 0 matches"
            ),
            "base_rerun": base_rerun,
        }
    if completed.returncode != 0:
        raise ValueError("counterevidence_rerun_failed")
    if match_expectation == "absent":
        raise ValueError("counterevidence_rerun_match_found")
    lines = [line for line in stdout.splitlines() if line]
    if len(lines) < 1:
        raise ValueError("counterevidence_rerun_no_match")
    excerpt = stdout.decode("utf-8", errors="replace")
    if len(excerpt) > _RERUN_EXCERPT_MAX:
        excerpt = excerpt[:_RERUN_EXCERPT_MAX]
    return {
        "argv": argv,
        "exit_code": completed.returncode,
        "match_count": len(lines),
        "stdout_sha256": _sha256_bytes(stdout),
        "excerpt": excerpt,
    }


def _canonical_json(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha256_json(value: Any) -> str:
    return _sha256_bytes(_canonical_json(value))


def _derive_epoch(scope: dict[str, Any]) -> str:
    return _sha256_json(scope)


def _read_stdin_envelope(enabled: bool) -> dict[str, Any]:
    if not enabled:
        return {}
    raw = sys.stdin.buffer.read()
    envelope = json.loads(raw.decode("utf-8"))
    if not isinstance(envelope, dict):
        raise ValueError("stdin envelope must be a JSON object")
    return envelope


def _value(args: argparse.Namespace, envelope: dict[str, Any], name: str, env_name: str | None = None) -> Any:
    value = getattr(args, name, None)
    if value is not None:
        return value
    if name in envelope:
        return envelope[name]
    if env_name:
        return os.environ.get(env_name)
    return None


def _required(args: argparse.Namespace, envelope: dict[str, Any], name: str, env_name: str | None = None) -> Any:
    value = _value(args, envelope, name, env_name)
    if value is None or (isinstance(value, str) and not value):
        raise ValueError(f"{name} is required")
    return value


def _resolve_triggering_actor(args: argparse.Namespace, envelope: dict[str, Any]) -> tuple[str, str]:
    env_actor = _value(argparse.Namespace(), {}, "triggering_actor", "GITHUB_TRIGGERING_ACTOR")
    if env_actor is not None and str(env_actor).strip():
        return str(env_actor).strip(), "env"
    cli_actor = _value(args, {}, "triggering_actor")
    if cli_actor is not None and str(cli_actor).strip():
        return str(cli_actor).strip(), "cli"
    envelope_actor = _value(argparse.Namespace(), envelope, "triggering_actor")
    if envelope_actor is not None and str(envelope_actor).strip():
        return str(envelope_actor).strip(), "envelope"
    raise ValueError("triggering_actor is required")


def _safe_component(name: str, field: str) -> str:
    if not isinstance(name, str) or not SAFE_COMPONENT.fullmatch(name):
        raise ValueError(f"{field} must be a safe artifact-name component")
    return name


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{field} must be a positive integer")
    return value


def _approved_at(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("approved_at is required")
    if "T" not in value:
        raise ValueError("approved_at must include a time-of-day component")
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("approved_at must be an ISO-8601 timestamp") from exc
    return value


def _audit_findings(audit: Any) -> list[dict[str, Any]]:
    if not isinstance(audit, dict) or not isinstance(audit.get("result"), dict):
        raise ValueError("canonical audit result is missing")
    findings = audit["result"].get("findings")
    if not isinstance(findings, list) or not all(isinstance(finding, dict) for finding in findings):
        raise ValueError("canonical audit findings must be an array of objects")
    return findings


def _matching_finding(findings: list[dict[str, Any]], target: str) -> dict[str, Any]:
    """Resolve either the old finding id or the new exact stable key."""

    by_id = [finding for finding in findings if finding.get("id") == target]
    by_key = [
        finding for finding in findings
        if _CONVERGENCE.canonical_finding_key(finding) == target
    ]
    if len(by_id) > 1:
        raise ValueError(
            f"finding target {target!r} matches {len(by_id)} finding ids, "
            "cannot determine the disposition target"
        )
    if len(by_key) > 1:
        raise ValueError(
            f"finding key {target!r} matches {len(by_key)} findings, "
            "cannot determine the disposition target"
        )
    if by_id and by_key:
        if by_id[0] is by_key[0]:
            return by_id[0]
        raise ValueError(
            f"finding target {target!r} matches both a finding id and a different stable key; "
            "cannot determine the disposition target"
        )
    if len(by_id) == 1:
        return by_id[0]
    if len(by_key) == 1:
        return by_key[0]
    raise ValueError("finding_id must identify exactly one canonical audit finding")


def _xml_files(directory: Path) -> list[Path]:
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.rglob("*.xml") if path.is_file())


def _nodeid_identity(nodeid: str) -> tuple[str, str]:
    parts = nodeid.split("::")
    path = parts[0]
    if path.endswith(".py"):
        path = path[:-3]
    module = path.replace("/", ".").replace("\\", ".")
    if len(parts) == 2:
        return module, parts[1]
    if len(parts) >= 3:
        return module + "." + ".".join(parts[1:-1]), parts[-1]
    return module, ""


def _nodeid_matches(case: ET.Element, nodeid: str) -> bool:
    classname = case.get("classname") or ""
    name = case.get("name") or ""
    expected_class, expected_name = _nodeid_identity(nodeid)
    if name != expected_name:
        return False
    if classname == expected_class:
        return True
    if classname.endswith("." + expected_class) or expected_class.endswith("." + classname):
        return True
    return classname.replace(".", "/") + ".py::" + name == nodeid


def _cases_for_nodeid(xml_files: list[Path], nodeid: str) -> list[ET.Element]:
    matches: list[ET.Element] = []
    for path in xml_files:
        root = ET.parse(path).getroot()
        for case in root.iter("testcase"):
            if _nodeid_matches(case, nodeid):
                matches.append(case)
    return matches


def _case_outcome(case: ET.Element) -> str:
    if case.find("failure") is not None:
        return "failure"
    if case.find("error") is not None:
        return "error"
    if case.find("skipped") is not None:
        return "skipped"
    return "passed"


def _contains_env_marker(text: str) -> bool:
    return any(marker in text for marker in _BEHAVIOR.ENVIRONMENT_FAILURE_MARKERS)


def _reported_exception_type(element: ET.Element) -> str:
    # pytest 9 junit omits @type; the exception class is the last "path:line: Type" token.
    attr = element.get("type") or ""
    if attr:
        return attr
    text = (element.text or "").strip()
    if not text:
        return ""
    return text.rsplit(":", 1)[-1].strip()


def _judge_passed(cases: list[ET.Element], *, not_green: str) -> str | None:
    if len(cases) != 1:
        return "behavior_nodeid_not_collected"
    if _case_outcome(cases[0]) != "passed":
        return not_green
    return None


def _judge_red(cases: list[ET.Element]) -> tuple[str | None, str]:
    if len(cases) != 1:
        return "behavior_nodeid_not_collected", ""
    case = cases[0]
    if case.find("error") is not None:
        return "behavior_red_is_error", ""
    if case.find("skipped") is not None:
        return "behavior_red_skipped", ""
    failure = case.find("failure")
    if failure is None:
        return "behavior_red_not_failure", ""
    failure_type = _reported_exception_type(failure)
    message = failure.get("message") or ""
    if failure_type not in _BEHAVIOR.ALLOWED_FAILURE_TYPES:
        return "behavior_red_not_assertion", failure_type
    if _contains_env_marker(failure_type) or _contains_env_marker(message):
        return "behavior_red_not_assertion", failure_type
    return None, failure_type


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _issue_behavior_counterevidence(
    args: argparse.Namespace,
    envelope: dict[str, Any],
    payload: dict[str, Any],
    *,
    finding_id: str,
    head_sha: str,
    matching: dict[str, Any],
) -> dict[str, Any]:
    primary_run_id = str(_required(args, envelope, "primary_run_id", "PRIMARY_RUN_ID"))
    primary_run_attempt = str(_required(args, envelope, "primary_run_attempt", "PRIMARY_RUN_ATTEMPT"))
    reason = _BEHAVIOR.behavior_counterevidence_reason(
        payload, finding_id, primary_run_id, primary_run_attempt, head_sha, matching,
    )
    if reason is not None:
        raise ValueError(reason)
    replay_dir = Path(_required(args, envelope, "behavior_replay_dir", "BEHAVIOR_REPLAY_DIR"))
    canonical_dir_value = _value(
        args, envelope, "behavior_canonical_junit_dir", "BEHAVIOR_CANONICAL_JUNIT_DIR",
    )
    canonical_xmls = _xml_files(Path(canonical_dir_value)) if canonical_dir_value else []
    baseline_xml = replay_dir / "baseline.xml"
    red_xml = replay_dir / "red.xml"
    exit_path = replay_dir / "exit_codes.json"
    if not baseline_xml.is_file() or not red_xml.is_file():
        raise ValueError("behavior_replay_no_junit")
    if not exit_path.is_file():
        raise ValueError("behavior_replay_timeout")
    exit_codes = json.loads(exit_path.read_text(encoding="utf-8"))
    if not isinstance(exit_codes, dict) or exit_codes.get("apply_ok") is not True:
        raise ValueError("behavior_patch_apply_failed")
    nodeid = payload["nodeid"]
    if canonical_xmls:
        canonical_cases = _cases_for_nodeid(canonical_xmls, nodeid)
        canonical_reason = _judge_passed(
            canonical_cases, not_green="behavior_canonical_not_passed",
        )
        if canonical_reason is not None:
            raise ValueError(canonical_reason)
    baseline_cases = _cases_for_nodeid([baseline_xml], nodeid)
    baseline_reason = _judge_passed(
        baseline_cases, not_green="behavior_baseline_not_green",
    )
    if baseline_reason is not None:
        raise ValueError(baseline_reason)
    if exit_codes.get("baseline") != 0:
        raise ValueError("behavior_baseline_not_green")
    red_cases = _cases_for_nodeid([red_xml], nodeid)
    red_reason, failure_type = _judge_red(red_cases)
    if red_reason is not None:
        raise ValueError(red_reason)
    if type(exit_codes.get("red")) is not int or exit_codes["red"] == 0:
        raise ValueError("behavior_red_not_failure")
    replay_run_id = str(_required(args, envelope, "replay_run_id", "GITHUB_RUN_ID"))
    replay_run_attempt = str(_required(args, envelope, "replay_run_attempt", "GITHUB_RUN_ATTEMPT"))
    issued = dict(payload)
    issued["gate_replay"] = {
        "contract_version": _BEHAVIOR.BEHAVIOR_COUNTEREVIDENCE_CONTRACT_VERSION,
        "replay_run_id": replay_run_id,
        "replay_run_attempt": replay_run_attempt,
        "canonical_outcome": "passed" if canonical_xmls else "absent",
        "baseline_outcome": "passed",
        "red_outcome": "failure",
        "red_failure_type": failure_type,
        "canonical_xml_sha256": _sha256_file(canonical_xmls[0]) if canonical_xmls else None,
        "baseline_xml_sha256": _sha256_file(baseline_xml),
        "red_xml_sha256": _sha256_file(red_xml),
        "exit_codes": exit_codes,
    }
    return issued


def _read_scope(args: argparse.Namespace, envelope: dict[str, Any], *, repository_id: str, pr_number: int, head_sha: str) -> dict[str, Any]:
    raw_scope = _required(args, envelope, "scope_json", "DISPOSITION_SCOPE_JSON")
    scope = json.loads(raw_scope) if isinstance(raw_scope, str) else raw_scope
    required = {
        "repository_id", "pr_number", "base_sha", "head_sha", "diff_digest",
        "policy_version", "policy_digest", "caller_sha", "reusable_workflow_sha",
    }
    if not isinstance(scope, dict) or set(scope) not in (required, required | {"tier"}):
        raise ValueError("scope_json must contain the complete canonical Scope fields")
    tier = scope.get("tier")
    scope["tier"] = tier if tier in _CONVERGENCE.SUPPORTED_TIERS else "internal"
    if scope["repository_id"] != int(repository_id) or scope["pr_number"] != pr_number:
        raise ValueError("scope repository/PR does not match current control target")
    if scope["head_sha"] != head_sha:
        raise ValueError("scope head does not match current control target")
    return scope


def _receipt_fields(args: argparse.Namespace, envelope: dict[str, Any]) -> dict[str, Any]:
    audit_path = Path(_required(args, envelope, "audit_path", "DISPOSITION_AUDIT_PATH"))
    raw_audit = audit_path.read_bytes()
    audit = json.loads(raw_audit.decode("utf-8"))
    audit_digest = _CONVERGENCE.canonical_audit_digest(audit)

    repository_id = str(_required(args, envelope, "repository_id", "GITHUB_REPOSITORY_ID"))
    pr_number = _positive_int(_required(args, envelope, "pr_number", "PR_NUMBER"), "pr_number")
    head_sha = str(_required(args, envelope, "head_sha", "DISPOSITION_HEAD_SHA"))
    finding_id = str(_required(args, envelope, "finding_id", "DISPOSITION_FINDING_ID"))
    reason = str(_required(args, envelope, "reason", "DISPOSITION_REASON"))
    disposition = _value(args, envelope, "disposition", "DISPOSITION_KIND") or "false-positive"
    if disposition not in DISPOSITIONS:
        raise ValueError("disposition must be false-positive, deferred, rejected or rebut")
    repository = _value(args, envelope, "repository", "GITHUB_REPOSITORY")
    counterevidence_raw = _value(args, envelope, "counterevidence_json", "DISPOSITION_COUNTEREVIDENCE_JSON")
    tracking_issue = _value(args, envelope, "tracking_issue", "DISPOSITION_TRACKING_ISSUE")
    approver = str(_required(args, envelope, "approver", "DISPOSITION_APPROVER"))
    approver_id = _positive_int(
        _required(args, envelope, "approver_id", "DISPOSITION_APPROVER_ID"), "approver_id",
    )
    approved_at = _approved_at(_required(args, envelope, "approved_at", "DISPOSITION_APPROVED_AT"))
    if not reason.strip():
        raise ValueError("reason must be non-empty")
    if not approver.strip():
        raise ValueError("approver must be non-empty")
    if not head_sha:
        raise ValueError("head_sha must be non-empty")
    triggering_actor, triggering_actor_source = _resolve_triggering_actor(args, envelope)
    scope = _read_scope(
        args, envelope, repository_id=repository_id, pr_number=pr_number,
        head_sha=head_sha,
    )
    matching = _matching_finding(_audit_findings(audit), finding_id)
    stable_key = _CONVERGENCE.canonical_finding_key(matching)
    p1_matches = _CONVERGENCE.narrow_stable_key_matches_by_id(
        _CONVERGENCE.coverable_matches(audit, stable_key),
        finding_id,
    )
    if len(p1_matches) > 1:
        raise ValueError(
            f"finding key {stable_key!r} matches {len(p1_matches)} P1 findings and "
            f"finding_id {finding_id!r} does not single out one of them, "
            "cannot determine the disposition target"
        )
    if (coverage_error := _CONVERGENCE.gate_coverable_error(audit, matching)) is not None:
        raise ValueError(coverage_error)
    if disposition == "false-positive" and matching.get("trigger_kind") != "inferred":
        raise ValueError("finding_id must identify an inferred P1 finding")
    if disposition == "rebut":
        rebuttal_raw = _value(args, envelope, "rebuttal_json", "DISPOSITION_REBUTTAL_JSON")
        if rebuttal_raw is not None and rebuttal_raw != "":
            rebuttal = json.loads(rebuttal_raw) if isinstance(rebuttal_raw, str) else rebuttal_raw
            shape_reason = _GATE_ACTION.rebuttal_shape_reason(rebuttal, finding_id)
            if shape_reason is not None:
                raise ValueError(f"REBUT_INPUT_INVALID:{shape_reason}")
        if matching.get("trigger_kind") != "inferred":
            raise ValueError("rebut_requires_inferred_trigger")
        eligibility_reason = _GATE_ACTION.rebut_eligibility_reason(audit, matching)
        if eligibility_reason is not None:
            raise ValueError(f"REBUT_NOT_ELIGIBLE:{eligibility_reason}")
    if disposition == "rejected":
        # gate-hub design 261122 §8.9: rejected is an evidence-free rejection
        # exit ONLY for sol verifier findings. A primary-review finding (no
        # origin) must never take this exit — it would open an evidence-free
        # backdoor in the existing review gate — so origin is checked first
        # and owner-protected categories second.
        if matching.get("origin") != "sol_verify":
            raise ValueError("rejected_requires_sol_verify_origin")
        if matching.get("category") in REJECTED_OWNER_CATEGORIES:
            raise ValueError("rejected_category_requires_owner")
        # design 261122 §8.9: the soft landing releases only must_respond
        # findings; the shared gate-hub#1072 helper also fails closed for
        # legacy audits without a blocking matrix.
        if _CONVERGENCE.deferred_gate_rejected(audit, matching):
            raise ValueError("rejected_requires_must_respond")
    counterevidence = None
    if disposition == "false-positive":
        if counterevidence_raw is None or counterevidence_raw == "":
            raise ValueError("counterevidence_required")
        counterevidence = json.loads(counterevidence_raw) if isinstance(counterevidence_raw, str) else counterevidence_raw
        if not isinstance(counterevidence, dict):
            raise ValueError("counterevidence_required")
        if counterevidence.get("kind") == "behavior_replay":
            counterevidence = _issue_behavior_counterevidence(
                args, envelope, counterevidence, finding_id=finding_id,
                head_sha=head_sha, matching=matching,
            )
        else:
            if any(
                not isinstance(counterevidence.get(field), str) or not counterevidence[field].strip()
                for field in COUNTEREVIDENCE_FIELDS
            ):
                raise ValueError("counterevidence_required")
            if counterevidence["result"] != "refuted":
                raise ValueError("counterevidence_result_not_refuted")
            match_expectation = counterevidence.get("match_expectation", "present")
            try:
                argv = shlex.split(counterevidence["command"])
            except ValueError as exc:
                raise ValueError("counterevidence_command_not_allowlisted") from exc
            argv_reason = _CONVERGENCE.counterevidence_argv_reason(argv, head_sha)
            if argv_reason is not None:
                raise ValueError(argv_reason)
            repo_dir = Path(_required(args, envelope, "repo_dir", "DISPOSITION_REPO_DIR"))
            counterevidence = dict(counterevidence)
            counterevidence["gate_rerun"] = rerun_counterevidence(
                counterevidence["command"], head_sha, repo_dir,
                match_expectation=match_expectation, base_sha=scope["base_sha"],
            )
    elif disposition == "rebut":
        if counterevidence_raw is None or counterevidence_raw == "":
            raise ValueError("rebut_evidence_required")
        evidence = json.loads(counterevidence_raw) if isinstance(counterevidence_raw, str) else counterevidence_raw
        evidence_reason = _GATE_ACTION.rebut_evidence_reason(evidence)
        if evidence_reason is not None:
            raise ValueError(evidence_reason)
        counterevidence = evidence
    elif disposition == "deferred":
        # deferred's evidence contract is unchanged (gate-hub#1072 ruling 4(a));
        # rejected never enters this branch — it was fully guarded above and
        # its receipt carries just reason and auth fields.
        if not isinstance(tracking_issue, str):
            raise ValueError("tracking_issue_invalid")
        if re.fullmatch(r"#[1-9][0-9]*", tracking_issue) is None:
            match = TRACKING_ISSUE_URL.fullmatch(tracking_issue)
            if match is None:
                raise ValueError("tracking_issue_invalid")
            if not isinstance(repository, str) or f"{match.group(1)}/{match.group(2)}".casefold() != repository.casefold():
                raise ValueError("tracking_issue_repository_mismatch")
        # gate-hub#1072 ruling 4(a): legacy audits reject at every tier; a
        # blocking-matrix-v1 audit allows only a must_respond finding.
        if _CONVERGENCE.deferred_gate_rejected(audit, matching):
            raise ValueError(_CONVERGENCE.DEFERRED_RECEIPT_REJECT_REASON)
    fields = {
        "schema_version": SCHEMA_VERSION,
        "disposition": disposition,
        "repository_id": repository_id,
        "pr_number": pr_number,
        "epoch": _derive_epoch(scope),
        "head_sha": head_sha,
        "audit_digest": audit_digest,
        "finding_id": matching["id"],
        "finding_key": stable_key,
        "reason": reason,
        "approver": approver,
        "approver_id": approver_id,
        "approved_at": approved_at,
        "triggering_actor": triggering_actor,
        "triggering_actor_source": triggering_actor_source,
    }
    if counterevidence is not None:
        fields["counterevidence"] = counterevidence
    if disposition == "deferred":
        fields["tracking_issue"] = tracking_issue
    return fields


_AUTH_FIELDS = frozenset({
    "approver",
    "approver_id",
    "approved_at",
    "triggering_actor",
    "triggering_actor_source",
})


def _payload_without_auth(raw: bytes) -> bytes:
    obj = json.loads(raw.decode("utf-8"))
    if not isinstance(obj, dict):
        raise ValueError("immutable receipt payload must be an object")
    return _canonical_json({key: value for key, value in obj.items() if key not in _AUTH_FIELDS})


def _write_immutable(path: Path, payload: bytes) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        existing = path.read_bytes()
        if existing == payload:
            return False
        try:
            same_body = _payload_without_auth(existing) == _payload_without_auth(payload)
        except (ValueError, json.JSONDecodeError, UnicodeDecodeError):
            same_body = False
        if same_body:
            print(
                "immutable receipt exists with the same non-auth payload; keeping the original",
                file=sys.stderr,
            )
            return False
        raise ValueError(f"immutable artifact conflict: {path.name}")
    with path.open("xb") as output:
        output.write(payload)
    return True


def issue(args: argparse.Namespace, envelope: dict[str, Any]) -> int:
    fields = _receipt_fields(args, envelope)
    payload = {
        **fields,
        "kind": _CONVERGENCE.DISPOSITION_RECEIPT_KIND,
    }
    receipt = _CONVERGENCE.parse_disposition_receipt(payload)
    _safe_component(fields["epoch"], "epoch")
    name = _CONVERGENCE.disposition_receipt_artifact_name(receipt)
    _safe_component(name, "artifact name")
    output = Path(_required(args, envelope, "output_dir", "DISPOSITION_OUTPUT_DIR")) / name
    changed = _write_immutable(output, _canonical_json(payload))
    print(json.dumps({"artifact": name, "path": str(output), "written": changed}, sort_keys=True))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True).add_parser("issue")
    sub.add_argument("--input-stdin", action="store_true")
    sub.add_argument("--output-dir")
    sub.add_argument("--reason")
    sub.add_argument("--audit-path")
    for name in (
        "repository-id", "pr-number", "head-sha", "finding-id", "scope-json",
        "approver", "approver-id", "approved-at", "triggering-actor",
        "repository", "disposition", "counterevidence-json", "tracking-issue",
        "repo-dir", "rebuttal-json",
    ):
        sub.add_argument(f"--{name}", dest=name.replace("-", "_"))
    return parser


def main() -> int:
    args = _parser().parse_args()
    envelope = _read_stdin_envelope(args.input_stdin)
    return issue(args, envelope)


if __name__ == "__main__":
    raise SystemExit(main())
