#!/usr/bin/env python3
"""Synthesize red-on-base-result/v1 from two tree artifacts.

Junit §1.2: <failure> whose exception class (the `type` attribute, else the
message head — pytest junitxml sets no `type`) is ImportError or
ModuleNotFoundError→error/import; other <failure>→fail/assertion (only hit
shape); <error>+ImportError/No module→error/import; other <error>→
error/collection; <skipped>→skip; no child→pass. <error> is never a hit, and
neither is an import <failure>. Error cases add optional `message`: the first
ImportError/ModuleNotFoundError/No-module line across the node's message attr
and body (leading pytest `E ` prefix stripped), else first non-blank line of
the attr (else body); UTF-8-truncated to ≤500 bytes on a char boundary; omitted
when blank.

§1.3 codes: this script does not produce run_not_found / not_completed (consumer
owns those when no completed run exists). Missing in-run tree dir is
artifact_missing.
"""

from __future__ import annotations

import argparse
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_ID = "red-on-base-result/v1"
PRIORITY = (
    "artifact_missing", "sha_mismatch", "tree_mismatch", "entry_missing",
    "install_failed", "timeout", "cancelled", "junit_unreadable",
    "zero_cases", "all_skipped",
)


@dataclass
class TreeSnapshot:
    role: str = ""
    actual_sha: str = ""
    actual_tree: str = ""
    cases: list[dict[str, Any]] = field(default_factory=list)
    step_insufficient: str | None = None
    artifact_present: bool = True
    junit_unreadable: bool = False


_IMPORT_RE = re.compile(r"ImportError|ModuleNotFoundError|No module")
# Pytest junitxml never sets <failure type>; the class is the message head.
# A present type still wins. The traceback body is not a classification source.
_FAILURE_TYPE_RE = re.compile(
    r"^(?:[\w.]+\.)?(?:ImportError|ModuleNotFoundError)(?=[:\"\s]|$)", re.DOTALL,
)


def _import_error(text: str) -> bool:
    return _IMPORT_RE.search(text) is not None


def _failure_exception(node: ET.Element) -> str:
    declared = node.get("type")
    if declared:
        return declared
    return ((node.get("message") or "").splitlines() or [""])[0]


def _is_import_failure(node: ET.Element) -> bool:
    return _FAILURE_TYPE_RE.match(_failure_exception(node).strip()) is not None


def _error_case(case_id: str, node: ET.Element, kind: str) -> dict[str, Any]:
    case: dict[str, Any] = {"id": case_id, "status": "error", "fail_kind": kind, "channel": "pytest"}
    lines = [node.get("message") or "", *(node.text or "").splitlines()]
    hits = [ln for ln in lines if _IMPORT_RE.search(ln)]
    hit = next((ln for ln in hits if re.match(r"^\s*E\s", ln)), hits[0] if hits else "")
    if hit:
        line = re.sub(r"^E\s+", "", hit.strip()).strip()
    else:
        raw = node.get("message") or node.text or ""
        line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "")
    if line:
        case["message"] = line.encode("utf-8")[:500].decode("utf-8", errors="ignore")
    return case


def map_junit_case(el: ET.Element) -> dict[str, Any]:
    name = el.get("name") or ""
    file, classname = el.get("file"), el.get("classname")
    loc = file or classname or ""
    if file and classname:
        # Pytest uses a dotted module in classname; its rootdir can omit
        # leading path components. Try the longest module match first.
        module_path = Path(file).as_posix().removesuffix(".py")
        while module_path:
            module = module_path.replace("/", ".")
            if classname == module:
                break
            if classname.startswith(module + "."):
                classes = classname[len(module) + 1:].replace(".", "::")
                loc = f"{file}::{classes}"
                break
            module_path = module_path.partition("/")[2]
    case_id = f"{loc}::{name}" if loc else name
    failure = el.find("failure")
    if failure is not None and _is_import_failure(failure):
        return _error_case(case_id, failure, "import")
    if failure is not None:
        return {"id": case_id, "status": "fail", "fail_kind": "assertion", "channel": "pytest"}
    error = el.find("error")
    if error is not None:
        text = f"{error.get('message') or ''}{error.text or ''}"
        return _error_case(case_id, error, "import" if _import_error(text) else "collection")
    if el.find("skipped") is not None:
        return {"id": case_id, "status": "skip", "fail_kind": None, "channel": "pytest"}
    return {"id": case_id, "status": "pass", "fail_kind": None, "channel": "pytest"}


def parse_junit(path: Path) -> list[dict[str, Any]]:
    return [map_junit_case(el) for el in ET.parse(path).getroot().iter("testcase")]


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8").strip() if path.is_file() else ""


def load_tree_dir(path: Path | None) -> TreeSnapshot:
    if path is None or not path.is_dir() or not (path / "role").is_file():
        return TreeSnapshot(artifact_present=False)
    snap = TreeSnapshot(
        role=_read(path / "role"),
        actual_sha=_read(path / "actual_sha"),
        actual_tree=_read(path / "actual_tree"),
        step_insufficient=_read(path / "step_insufficient") or None,
    )
    if snap.step_insufficient is None:
        if (path / "cancelled").is_file():
            snap.step_insufficient = "cancelled"
        elif _read(path / "pytest_requested") == "true" and _read(path / "entry_present") != "true":
            snap.step_insufficient = "entry_missing"
        elif _read(path / "pytest_exit") not in ("", "0") and not (path / "junit.xml").is_file():
            snap.step_insufficient = "install_failed"
    if (path / "junit.xml").is_file():
        try:
            snap.cases.extend(parse_junit(path / "junit.xml"))
        except ET.ParseError:
            snap.junit_unreadable = True
    shell = path / "shell.jsonl"
    if shell.is_file():
        snap.cases.extend(json.loads(line) for line in shell.read_text(encoding="utf-8").splitlines() if line.strip())
    return snap


def _codes_for(snap: TreeSnapshot, expected_sha: str, expected_tree: str) -> list[str]:
    if not snap.artifact_present:
        return ["artifact_missing"]
    codes: list[str] = []
    if snap.step_insufficient:
        codes.append(snap.step_insufficient)
    if snap.junit_unreadable:
        codes.append("junit_unreadable")
    if snap.actual_sha != expected_sha:
        codes.append("sha_mismatch")
    elif snap.actual_tree != expected_tree:
        codes.append("tree_mismatch")
    return codes


def decide_evidence(contrast: TreeSnapshot, tip: TreeSnapshot, c_sha: str, t_sha: str, c_tree: str, t_tree: str, shell_files: list[str]) -> tuple[str, str | None]:
    found = set(_codes_for(contrast, c_sha, c_tree) + _codes_for(tip, t_sha, t_tree))
    for code in PRIORITY:
        if code in found and code not in {"zero_cases", "all_skipped"}:
            return "insufficient", code
    declared = set(shell_files)
    shell_manifest_complete = len(declared) == len(shell_files)
    for snap in (contrast, tip):
        shell_ids = [case["id"] for case in snap.cases if case.get("channel") == "shell"]
        if len(shell_ids) != len(declared) or set(shell_ids) != declared:
            shell_manifest_complete = False
    if not shell_manifest_complete:
        return "insufficient", "artifact_missing"
    cases = contrast.cases + tip.cases
    if not cases:
        return "insufficient", "zero_cases"
    if all(c.get("status") == "skip" for c in cases):
        return "insufficient", "all_skipped"
    return "complete", None


def synthesize(*, dispatch_id: str, run_id: int, run_attempt: int, contrast_sha: str, tip_sha: str, contrast_tree: str, tip_tree: str, pytest_files: list[str], shell_files: list[str], contrast: TreeSnapshot, tip: TreeSnapshot) -> dict[str, Any]:
    status, code = decide_evidence(contrast, tip, contrast_sha, tip_sha, contrast_tree, tip_tree, shell_files)
    doc: dict[str, Any] = {
        "schema": SCHEMA_ID,
        "dispatch_id": dispatch_id,
        "run_id": run_id,
        "run_attempt": run_attempt,
        "contrast_sha": contrast_sha,
        "tip_sha": tip_sha,
        "contrast_tree": contrast_tree,
        "tip_tree": tip_tree,
        "test_files": {"pytest": list(pytest_files), "shell": list(shell_files)},
        "evidence_status": status,
        "trees": {
            "contrast": {"sha": contrast.actual_sha or contrast_sha, "tree": contrast.actual_tree or contrast_tree, "cases": contrast.cases},
            "tip": {"sha": tip.actual_sha or tip_sha, "tree": tip.actual_tree or tip_tree, "cases": tip.cases},
        },
    }
    if code is not None:
        doc["insufficient_code"] = code
    return doc


def _parse_files(raw: str) -> list[str]:
    value = json.loads(raw)
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        raise SystemExit("pytest/shell files must be a JSON array of strings")
    return value


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--dispatch-id", required=True)
    p.add_argument("--run-id", required=True, type=int)
    p.add_argument("--run-attempt", required=True, type=int)
    p.add_argument("--contrast-sha", required=True)
    p.add_argument("--tip-sha", required=True)
    p.add_argument("--contrast-tree", required=True)
    p.add_argument("--tip-tree", required=True)
    p.add_argument("--pytest-files", required=True)
    p.add_argument("--shell-files", required=True)
    p.add_argument("--contrast-dir", type=Path, required=True)
    p.add_argument("--tip-dir", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    a = p.parse_args(argv)
    doc = synthesize(
        dispatch_id=a.dispatch_id, run_id=a.run_id, run_attempt=a.run_attempt,
        contrast_sha=a.contrast_sha, tip_sha=a.tip_sha, contrast_tree=a.contrast_tree, tip_tree=a.tip_tree,
        pytest_files=_parse_files(a.pytest_files), shell_files=_parse_files(a.shell_files),
        contrast=load_tree_dir(a.contrast_dir), tip=load_tree_dir(a.tip_dir),
    )
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
