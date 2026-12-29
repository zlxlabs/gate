"""Focused previous context implementation for gate aggregate."""
from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from functools import cache, partial
from pathlib import Path
from typing import Any, Optional, Sequence

from gate_aggregate_decision import _convergence_scope_from_audit
from gate_aggregate_models import Identity, Outcome, SILO_CLI_CALL_TIMEOUT_SECONDS, SILO_TERMINAL_TIER
from gate_finding_relations import (
    PREVIOUS_FINDING_LIMIT, _LATEST_LEDGER_DEGRADE, _LEDGER_LATEST_OBJECT,
    _LEDGER_LATEST_PREFIX, _clip_text, _consume_explicit_withdrawals,
    _degrade_previous_round, apply_finding_relation,
)

_MODELS_NAME = "gate_aggregate_models"
_MODELS = sys.modules.get(_MODELS_NAME)
if _MODELS is None:
    _MODELS_SPEC = importlib.util.spec_from_file_location(
        _MODELS_NAME, Path(__file__).with_name("aggregate_models.py")
    )
    assert _MODELS_SPEC and _MODELS_SPEC.loader
    _MODELS = importlib.util.module_from_spec(_MODELS_SPEC)
    sys.modules[_MODELS_NAME] = _MODELS
    _MODELS_SPEC.loader.exec_module(_MODELS)

_FINDING_RELATIONS_NAME = "gate_finding_relations"
_FINDING_RELATIONS = sys.modules.get(_FINDING_RELATIONS_NAME)
if _FINDING_RELATIONS is None:
    _FINDING_RELATIONS_SPEC = importlib.util.spec_from_file_location(
        _FINDING_RELATIONS_NAME, Path(__file__).with_name("finding_relations.py")
    )
    assert _FINDING_RELATIONS_SPEC and _FINDING_RELATIONS_SPEC.loader
    _FINDING_RELATIONS = importlib.util.module_from_spec(_FINDING_RELATIONS_SPEC)
    sys.modules[_FINDING_RELATIONS_NAME] = _FINDING_RELATIONS
    _FINDING_RELATIONS_SPEC.loader.exec_module(_FINDING_RELATIONS)

_CONVERGENCE_NAME = "gate_convergence_from_aggregate"
_CONVERGENCE = sys.modules.get(_CONVERGENCE_NAME)
if _CONVERGENCE is None:
    _CONVERGENCE_SPEC = importlib.util.spec_from_file_location(
        _CONVERGENCE_NAME, Path(__file__).with_name("convergence.py")
    )
    assert _CONVERGENCE_SPEC and _CONVERGENCE_SPEC.loader
    _CONVERGENCE = importlib.util.module_from_spec(_CONVERGENCE_SPEC)
    sys.modules[_CONVERGENCE_NAME] = _CONVERGENCE
    _CONVERGENCE_SPEC.loader.exec_module(_CONVERGENCE)

_GATE_IO_NAME = "gate_aggregate_io"
_GATE_IO = sys.modules.get(_GATE_IO_NAME)
if _GATE_IO is None:
    _GATE_IO_SPEC = importlib.util.spec_from_file_location(
        _GATE_IO_NAME, Path(__file__).with_name("gate_io.py")
    )
    assert _GATE_IO_SPEC and _GATE_IO_SPEC.loader
    _GATE_IO = importlib.util.module_from_spec(_GATE_IO_SPEC)
    sys.modules[_GATE_IO_NAME] = _GATE_IO
    _GATE_IO_SPEC.loader.exec_module(_GATE_IO)

_TERMINAL_HISTORY_NAME = "gate_terminal_history"
_TERMINAL_HISTORY = sys.modules.get(_TERMINAL_HISTORY_NAME)
if _TERMINAL_HISTORY is None:
    _TERMINAL_HISTORY_SPEC = importlib.util.spec_from_file_location(
        _TERMINAL_HISTORY_NAME, Path(__file__).with_name("terminal_history.py")
    )
    assert _TERMINAL_HISTORY_SPEC and _TERMINAL_HISTORY_SPEC.loader
    _TERMINAL_HISTORY = importlib.util.module_from_spec(_TERMINAL_HISTORY_SPEC)
    sys.modules[_TERMINAL_HISTORY_NAME] = _TERMINAL_HISTORY
    _TERMINAL_HISTORY_SPEC.loader.exec_module(_TERMINAL_HISTORY)

_CARRY_FINDINGS_NAME = "gate_carry_findings_from_aggregate"
_CARRY_FINDINGS = sys.modules.get(_CARRY_FINDINGS_NAME)
if _CARRY_FINDINGS is None:
    _CARRY_FINDINGS_SPEC = importlib.util.spec_from_file_location(
        _CARRY_FINDINGS_NAME, Path(__file__).with_name("carry_findings.py")
    )
    assert _CARRY_FINDINGS_SPEC and _CARRY_FINDINGS_SPEC.loader
    _CARRY_FINDINGS = importlib.util.module_from_spec(_CARRY_FINDINGS_SPEC)
    sys.modules[_CARRY_FINDINGS_NAME] = _CARRY_FINDINGS
    _CARRY_FINDINGS_SPEC.loader.exec_module(_CARRY_FINDINGS)

GATE_ROOT = Path(__file__).resolve().parents[3]
_GIT_SETUP_TIMEOUT_S = 30
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+\d+(?:,(\d+))? @@", re.MULTILINE)


class _CallerGitUnavailable(RuntimeError):
    """Caller Git evidence could not be read."""


@cache
def _load_gate_source(path: Path):
    spec = importlib.util.spec_from_file_location("gate_source", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except FileNotFoundError as error:
        raise _CallerGitUnavailable(f"source_module_unavailable: {error.filename}") from error
    return module


def _run_git(argv, *, timeout_s, cwd, env=None):
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, timeout=timeout_s)


@contextmanager
def _anchor_git(repository, token, shas, remaining):
    if os.environ.get("GATE_HUB_GIT_MIRROR_DIR", "").strip():
        gate_source = _load_gate_source(GATE_ROOT / "scripts" / "gate_source.py")
        try:
            if gate_source.declared_mode() == gate_source.MODE_SERVICE:
                with gate_source.consume_mirror(
                    repository, shas, deadline_epoch=int(time.time() + remaining()), prepared=set(),
                ) as mirror:
                    env = dict(gate_source.mirror_git_env(mirror), GIT_DIR=str(mirror))
                    yield partial(_run_git, cwd=mirror, env=env), True
                return
        except gate_source.SourceError as error:
            raise _CallerGitUnavailable(str(error)) from error

    auth = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    with tempfile.TemporaryDirectory(prefix="gate-anchor-caller-") as repo:
        run_git = partial(_run_git, cwd=Path(repo))
        setup = [
            ["init", "--quiet"], ["remote", "add", "origin", f"https://github.com/{repository}.git"],
            ["config", "http.extraheader", f"AUTHORIZATION: basic {auth}"],
        ]
        for sha in shas:
            setup.extend((["fetch", "--depth", "1", "origin", sha], ["cat-file", "-e", f"{sha}^{{commit}}"]))
        for args in setup:
            try:
                proc = run_git(["git", *args], timeout_s=remaining())
            except subprocess.TimeoutExpired as error:
                raise _CallerGitUnavailable("git_fetch_timeout") from error
            except OSError as error:
                raise _CallerGitUnavailable("git_fetch_failed") from error
            if proc.returncode:
                raise _CallerGitUnavailable("git_fetch_failed")
        yield run_git, False


def collect_anchor_updates(
    *, findings: Sequence[Any], repository: str, previous_head_sha: str,
    current_head_sha: str, token: str,
) -> Optional[dict[str, Optional[int]]]:
    """Remap exact old-source anchors; None values mark replaced/deleted lines."""
    candidates = {}
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        finding_id, path, line, quote = (finding.get(k) for k in ("id", "file", "line", "quote"))
        if (
            isinstance(finding_id, str) and finding_id and isinstance(path, str)
            and "\0" not in path and "\\" not in path
            and not {"", ".", "..", ".git"}.intersection(path.lower().split("/"))
            and type(line) is int and line > 0 and isinstance(quote, str) and quote
        ):
            candidates.setdefault(path, []).append((finding_id, line, quote))
    if not candidates:
        return {}
    heads = (previous_head_sha, current_head_sha)
    if heads[0] == heads[1] or not all(re.fullmatch(r"[0-9a-f]{40}", sha) for sha in heads):
        print("GATE-ANCHOR-CLOSURE-UNAVAILABLE reason=round_heads_invalid_or_unchanged")
        return None
    if not repository or not token:
        print("GATE-ANCHOR-CLOSURE-UNAVAILABLE reason=repository_or_token_missing")
        return None
    deadline = time.monotonic() + _GIT_SETUP_TIMEOUT_S

    def remaining():
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise subprocess.TimeoutExpired("GATE-ANCHOR-CLOSURE deadline", _GIT_SETUP_TIMEOUT_S)
        return budget

    try:
        with _anchor_git(repository, token, heads, remaining) as (run_git, from_mirror):
            return _project_anchor_updates(run_git, from_mirror, heads, candidates, remaining)
    except _CallerGitUnavailable as error:
        reason = str(error)
    except subprocess.TimeoutExpired:
        reason = "git_diff_timeout"
    except OSError:
        reason = "git_diff_failed"
    print(f"GATE-ANCHOR-CLOSURE-UNAVAILABLE reason={reason}")
    return None


def _project_anchor_updates(run_git, from_mirror, heads, candidates, remaining):
    def git(*argv):
        return run_git(["git", *argv], timeout_s=remaining())

    def tree(sha, *paths):
        return git("--literal-pathspecs", "ls-tree", "--full-tree", "-z", sha, "--", *paths)

    updates = {}
    for path, anchors in candidates.items():
        ancestors = [path[:i] for i, char in enumerate(path) if char == "/"]
        if ancestors:
            parents = tree(heads[1], *ancestors)
            if from_mirror and parents.returncode:
                raise _CallerGitUnavailable("git_tree_lookup_failed")
            raw = parents.stdout
            if parents.returncode or (raw and not raw.endswith(b"\0")) or any(
                not entry.startswith(b"040000 tree ") for entry in raw.split(b"\0")[:-1]
            ):
                continue
        diff = git("--literal-pathspecs", "diff", "--unified=0", *heads, "--", path)
        if diff.returncode:
            raise _CallerGitUnavailable("git_diff_failed")
        hunks = [(int(start), int(old or 1), int(new or 1))
                 for start, old, new in _HUNK_RE.findall(diff.stdout.decode("utf-8", errors="replace"))]
        old_file = git("show", f"{heads[0]}:{path}")
        if old_file.returncode:
            if from_mirror:
                entry = tree(heads[0], path)
                if entry.returncode or entry.stdout:
                    raise _CallerGitUnavailable("git_show_failed")
            continue
        try:
            old_lines = old_file.stdout.decode("utf-8").splitlines()
        except UnicodeDecodeError:
            continue
        for finding_id, line, quote in anchors:
            if line <= len(old_lines) and old_lines[line - 1] == quote:
                replaced = any(old > 0 and start <= line < start + old for start, old, _ in hunks)
                updates[finding_id] = None if replaced else line + sum(
                    new - old for start, old, new in hunks if start + max(0, old - 1) < line
                )
    return updates

def _ledger_latest_key(repository_id: int, pr_number: int, _ports: Any = None) -> str:
    return (
        f"{SILO_TERMINAL_TIER}/{repository_id}/"
        f"{_LEDGER_LATEST_PREFIX}{repository_id}-pr{pr_number}/"
        f"{_LEDGER_LATEST_OBJECT}"
    )

def _read_previous_round_from_silo(
    *, repository_id: int, pr_number: int, run_id: int, run_attempt: int,
    _ports: Any) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Read both the carry and its authoritative audit binding in one latest GET."""
    import tempfile

    key = _ports._ledger_latest_key(repository_id, pr_number)
    with tempfile.TemporaryDirectory(prefix="silo-ledger-latest-") as dest:
        target = Path(dest) / _LEDGER_LATEST_OBJECT
        proc = _ports._silo_cli(["get", "--key", key, "--dest", str(target)], SILO_CLI_CALL_TIMEOUT_SECONDS)
        if proc.returncode == 2: raise RuntimeError("silo-ledger-latest-absent")
        if proc.returncode != 0:
            raise RuntimeError((proc.stderr or proc.stdout or f"silo get failed: {key}").strip())
        raw = target.read_text(encoding="utf-8")
    try:
        entry = json.loads(raw.splitlines()[0])
    except (IndexError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RuntimeError("silo-ledger-latest-unreadable") from exc
    if not isinstance(entry, dict) or entry.get("pr_number") != pr_number:
        raise RuntimeError("silo-ledger-latest-unreadable")
    try:
        parsed = (int(entry["run_id"]), int(entry["run_attempt"]))
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("silo-ledger-latest-unreadable") from exc
    if parsed >= (run_id, run_attempt): raise RuntimeError("silo-ledger-latest-not-prior")
    review = entry.get("review") if isinstance(entry.get("review"), dict) else {}
    result = review.get("result") if isinstance(review.get("result"), dict) else {}
    findings = result.get("findings") if isinstance(result.get("findings"), list) else []
    finding_relation = entry.get("finding_relation")
    if finding_relation is not None and not isinstance(finding_relation, dict):
        raise RuntimeError("silo-ledger-latest-unreadable")
    if isinstance(finding_relation, dict) and "open_findings" in finding_relation:
        carried = finding_relation["open_findings"]
        if not isinstance(carried, list) or any(not isinstance(item, dict) for item in carried):
            raise RuntimeError("silo-ledger-latest-unreadable")
    else:
        carried = findings
    head_sha = entry.get("head_sha")
    head_sha = head_sha if isinstance(head_sha, str) and head_sha else None
    primary_identity = entry.get("primary_identity")
    audit = None
    if isinstance(primary_identity, dict) and head_sha and type(primary_identity.get("run_attempt")) is int and all(
        primary_identity.get(key) == expected for key, expected in (
            ("repository_id", repository_id), ("pr", pr_number),
            ("head_sha", head_sha), ("run_id", parsed[0]),
        )
    ):
        # The ledger keeps the original result and primary identity verbatim.
        # Never hash the carried findings: they can come from older audits.
        audit = {**primary_identity, "verdict": review.get("verdict"), "result": result}
    if (audit is None or review.get("verdict") not in {"pass", "fail"}
            or not 1 <= primary_identity["run_attempt"] <= parsed[1]):
        raise RuntimeError("silo-ledger-latest-unreviewed")
    return {
        "available": True, "detail": "", "head_sha": head_sha, "previous_run_id": parsed[0], "previous_run_attempt": parsed[1],
        "findings": [item for item in carried if isinstance(item, dict)],
    }, audit


def _load_previous_round_from_silo(
    *, repository_id: int, pr_number: int, run_id: int, run_attempt: int, _ports: Any,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    if not _ports._silo_configured():
        return _degrade_previous_round("silo-not-configured"), None
    try:
        return _read_previous_round_from_silo(
            repository_id=repository_id, pr_number=pr_number, run_id=run_id,
            run_attempt=run_attempt, _ports=_ports,
        )
    except Exception as exc:
        detail = str(exc)
        if detail in _LATEST_LEDGER_DEGRADE or detail == "silo-ledger-latest-unreviewed": return _degrade_previous_round(detail), None
        return _degrade_previous_round(f"silo-ledger-unreadable:{type(exc).__name__}"), None

def load_previous_round_findings(
    *, path: Optional[str], repository_id: int, pr_number: int, run_id: int, run_attempt: int,
    _ports: Any = None) -> dict[str, Any]:
    if path:
        file = Path(path)
        if not file.is_file() or file.stat().st_size == 0:
            return _degrade_previous_round("previous-findings-file-missing")
        try:
            payload = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return _degrade_previous_round("previous-findings-file-invalid")
        if isinstance(payload, dict) and payload.get("available") is False:
            detail = payload.get("detail")
            return _degrade_previous_round(detail if isinstance(detail, str) and detail else "previous-findings-unavailable")
        if isinstance(payload, dict) and payload.get("available") is True and isinstance(payload.get("findings"), list):
            open_findings = payload.get("open_findings", payload["findings"])
            if not isinstance(open_findings, list) or any(not isinstance(item, dict) for item in open_findings):
                return _degrade_previous_round("previous-findings-file-invalid")
            head_sha = payload.get("head_sha")
            return {
                "available": True,
                "detail": "",
                "head_sha": head_sha if isinstance(head_sha, str) and head_sha else None,
                "findings": payload["findings"],
                "open_findings": open_findings,
                **({"previous_run_id": payload["previous_run_id"]} if type(payload.get("previous_run_id")) is int else {}),
                **({"previous_run_attempt": payload["previous_run_attempt"]} if type(payload.get("previous_run_attempt")) is int else {}),
            }
        return _degrade_previous_round("previous-findings-file-invalid")
    previous, _ = _load_previous_round_from_silo(
        repository_id=repository_id, pr_number=pr_number, run_id=run_id,
        run_attempt=run_attempt, _ports=_ports,
    )
    return previous


def _project_previous_dispositions(
    *, repository_id: int, pr_number: int, audit: dict[str, Any] | None, _ports: Any,
) -> list[dict[str, Any]]:
    scan = _ports._fetch_silo_disposition_receipts(repository_id=repository_id, pr_number=pr_number)
    if not scan.complete:
        print(f"GATE-PREVIOUS-DISPOSITIONS-DEGRADED reason=disposition_scan_incomplete issues={','.join(scan.issues)}")
        return []
    receipts = scan.receipts
    if not receipts:
        print("GATE-PREVIOUS-DISPOSITIONS: kept=0 dropped=0")
        return []
    if audit is None or audit["verdict"] not in ("pass", "fail"):
        print(f"GATE-PREVIOUS-DISPOSITIONS: kept=0 dropped={len(receipts)} reason=audit_binding_missing")
        return []

    head_sha = audit["head_sha"]
    identity = Identity(repository_id, head_sha, audit["run_id"], audit["run_attempt"], pr_number)
    scope, _ = _convergence_scope_from_audit(audit, identity)
    findings = audit["result"].get("findings", [])
    if scope is None or not isinstance(findings, list):
        print(f"GATE-PREVIOUS-DISPOSITIONS: kept=0 dropped={len(receipts)} reason=audit_binding_invalid")
        return []
    # The ledger doesn't retain the top-level matrix marker, but its result
    # retains the producer's finding-level actions. These aren't digest inputs.
    if any(isinstance(item, dict) and "gate_action" in item for item in findings):
        audit = {**audit, "blocking_matrix": {"version": 1, "tier": scope.tier}}
    finding_tuples = _ports._GATE_ACTION.p1_findings(audit)
    if finding_tuples is None:
        print(f"GATE-PREVIOUS-DISPOSITIONS: kept=0 dropped={len(receipts)} reason=audit_binding_invalid")
        return []
    ids = tuple(item[0] for item in finding_tuples)
    primary = _CONVERGENCE.CanonicalPrimary(
        schema_version=1, repository_id=repository_id, pr_number=pr_number,
        head_sha=head_sha, run_id=identity.run_id, run_attempt=identity.run_attempt,
        verdict=audit["verdict"], p1_ids=ids, p1_findings=finding_tuples,
    )
    projection = _ports._GATE_ACTION.disposition_projection(audit, primary)
    disposition_ids, primary, gate_actions, _ = (
        projection if projection is not None else (ids, primary, None, None)
    )
    repository = audit.get("repository")
    audit_digest = _CONVERGENCE.canonical_audit_digest(audit)
    disposition_audit = _CONVERGENCE.record_dispositions(
        disposition_ids, receipts, scope=scope, primary=primary,
        audit_digest=audit_digest, repository=repository, gate_actions=gate_actions,
    )
    for reason in sorted({reason for _, reason in disposition_audit.rejected_receipts}):
        print(f"GATE-PREVIOUS-DISPOSITION-DROPPED reason={reason}", file=sys.stderr)
    findings_by_id = {finding["id"]: finding for finding in findings}
    projected: list[tuple[str, dict[str, Any]]] = []
    # #590 stopped issuing rejected receipts; #3034 retains historical ones
    # only as read-only context, never to release open_findings.
    recorded = zip(disposition_audit.recorded_receipts, disposition_audit.recorded_finding_ids)
    for receipt, finding_id in recorded:
        counterevidence = None
        tracking_issue = None
        if receipt.disposition == "false-positive":
            evidence = receipt.counterevidence
            if evidence.get("kind") == "behavior_replay":
                counterevidence = {
                    field: _clip_text(evidence[field])
                    for field in ("kind", "result", "pointer", "runner", "nodeid")
                }
            else:
                counterevidence = {
                    field: _clip_text(evidence[field])
                    for field in ("command", "output", "result", "pointer")
                }
                if evidence.get("match_expectation") == "absent":
                    counterevidence["match_expectation"] = "absent"
        elif receipt.disposition == "deferred":
            tracking_issue = _clip_text(receipt.tracking_issue)
        elif not receipt.reason.strip():
            continue

        approved_at = receipt.approved_at
        projected.append((approved_at, {
            "finding_id": finding_id,
            "finding_key": receipt.finding_key or _ports._GATE_ACTION.canonical_finding_key(findings_by_id[finding_id]),
            "disposition": _clip_text(receipt.disposition),
            "head_sha": receipt.head_sha,
            "approved_at": _clip_text(approved_at),
            "reason": _clip_text(receipt.reason),
            "counterevidence": counterevidence,
            "tracking_issue": tracking_issue,
        }))

    projected.sort(key=lambda item: item[0], reverse=True)
    result = [item for _approved_at, item in projected[:PREVIOUS_FINDING_LIMIT]]
    print(f"GATE-PREVIOUS-DISPOSITIONS: kept={len(result)} dropped={len(receipts) - len(result)}")
    return result

def _render_previous_context_cli(argv: list[str], _ports: Any = None) -> int:
    parser = argparse.ArgumentParser()
    for name in ("--repository-id", "--pr-number", "--run-id", "--run-attempt"):
        parser.add_argument(name, required=True, type=int)
    parser.add_argument("--previous-json", required=True)
    parser.add_argument("--review-previous-json")
    args = parser.parse_args(argv)
    previous, audit = _load_previous_round_from_silo(
        repository_id=args.repository_id, pr_number=args.pr_number,
        run_id=args.run_id, run_attempt=args.run_attempt, _ports=_ports,
    )
    dispositions = _project_previous_dispositions(
        repository_id=args.repository_id, pr_number=args.pr_number, audit=audit, _ports=_ports,
    ) if previous["available"] else []
    _ports._CARRY.write_previous_context(
        previous, dispositions, args.previous_json,
        canonical_finding_key=_ports._GATE_ACTION.canonical_finding_key,
        review_path=args.review_previous_json,
    )
    return 0

def _annotate_primary_audit_cli(argv: list[str], _ports: Any = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--audit-path", required=True)
    parser.add_argument("--previous-findings-path", required=True)
    args = parser.parse_args(argv)
    audit_path = Path(args.audit_path)
    if not audit_path.is_file(): return 0
    previous = _ports.load_previous_round_findings(
        path=args.previous_findings_path, repository_id=0, pr_number=0, run_id=0, run_attempt=0,
    )
    audit = json.loads(audit_path.read_text(encoding="utf-8"))
    result = audit.get("result") if isinstance(audit, dict) else None
    findings = result.get("findings") if isinstance(result, dict) else None
    if isinstance(findings, list):
        relation_previous = {
            **previous,
            "findings": previous.get("open_findings", previous.get("findings", [])),
        }
        annotation = Outcome(ok=True)
        apply_finding_relation(annotation, findings, relation_previous)
        relation = annotation.finding_relation
        assert relation is not None
        relation = _consume_explicit_withdrawals(
            relation, relation_previous,
            result.get("withdrawals") if isinstance(result, dict) else None,
        )
        if (
            previous.get("available") is True
            and audit.get("verdict") in {"pass", "fail"}
            and result.get("verdict") == audit.get("verdict")
            and all(isinstance(item, dict) for item in findings)
        ):
            try:
                identity = Identity(
                    repository_id=int(os.environ["REPOSITORY_ID"]), head_sha=os.environ["HEAD_SHA"],
                    run_id=int(os.environ["RUN_ID"]), run_attempt=int(os.environ["RUN_ATTEMPT"]),
                    pr=int(os.environ["PR_NUMBER"]),
                )
            except (KeyError, ValueError):
                print("GATE-ANCHOR-CLOSURE-UNAVAILABLE reason=current_identity_missing")
            else:
                if _ports.validate_audit_identity(audit, identity):
                    print("GATE-ANCHOR-CLOSURE-UNAVAILABLE reason=current_audit_invalid")
                else:
                    anchor_updates = collect_anchor_updates(
                        findings=relation_previous["findings"], repository=os.environ.get("GITHUB_REPOSITORY", ""),
                        previous_head_sha=previous.get("head_sha") or "",
                        current_head_sha=identity.head_sha,
                        token=os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN", ""),
                    )
                    reported = {
                        pointer for item in relation.get("items", []) if isinstance(item, dict)
                        for pointer in (item.get("id"), item.get("previous_finding_id"))
                        if isinstance(pointer, str)
                    }
                    if anchor_updates is not None:
                        open_findings = []
                        for item in relation.get("open_findings", []):
                            finding_id = item.get("id") if isinstance(item, dict) else None
                            if finding_id not in reported and finding_id in anchor_updates:
                                current_line = anchor_updates[finding_id]
                                # The collector only closes exact anchors on verified Git paths.
                                if current_line is None:
                                    continue
                                item["line"] = current_line
                            open_findings.append(item)
                        relation["open_findings"] = open_findings
        # gate-hub#3034 intentionally retires cross-head sol_verify carry-blocking.
        # Unresolved legacy findings stay read-only context and never flip this audit.
        relation["history_status"] = "available" if previous["available"] else "unknown"
        relation["history_detail"] = previous.get("detail", "")
        if previous["available"] and type(previous.get("previous_run_id")) is int:
            relation["previous_run_id"] = previous["previous_run_id"]
        if previous["available"] and type(previous.get("previous_run_attempt")) is int:
            relation["previous_run_attempt"] = previous["previous_run_attempt"]
        relation["previous_head_sha"] = previous.get("head_sha")
        audit["finding_relation"] = relation
        audit_path.write_text(json.dumps(audit, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return 0
