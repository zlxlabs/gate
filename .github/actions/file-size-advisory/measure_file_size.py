#!/usr/bin/env python3
"""Non-blocking single-file line-count growth advisory using local Git objects."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = "file-size-advisory/v1"
PROD_SOFT_LINES = 1200
PROD_NET_GROWTH_CAP = 120
TEST_SOFT_LINES = 1500
TEST_NET_GROWTH_CAP = 250
MAX_ALERTS = 20

MIN_DONOR_LOST_LINES = 100
MAX_DONOR_CANDIDATES = 50
MAX_BLOB_BYTES_FOR_SIMILARITY = 2 * 1024 * 1024
MOVE_SIMILARITY_THRESHOLD = 0.5
BINARY_SNIFF_BYTES = 8192

SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")

EXCLUDED_DIR_SEGMENTS = frozenset({
    "fixtures",
    "__fixtures__",
    "testdata",
    "migrations",
    "vendor",
    "node_modules",
    "dist",
    "build",
    "snapshots",
    "__snapshots__",
    "generated",
    "__generated__",
})

EXCLUDED_BASENAMES = frozenset({
    "package-lock.json",
    "yarn.lock",
    "pnpm-lock.yaml",
    "uv.lock",
    "poetry.lock",
    "cargo.lock",
    "gemfile.lock",
    "composer.lock",
    "go.sum",
    "pipfile.lock",
})

EXCLUDED_SUFFIXES = (
    ".json", ".jsonl", ".ndjson",
    ".lock", ".sum",
    ".min.js", ".min.css", ".map", ".snap",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".pdf",
    ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar", ".jar", ".whl",
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".ico", ".icns", ".svg",
    ".mp3", ".mp4", ".mov", ".avi", ".mkv", ".wav",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".pyc", ".pyo", ".so", ".dylib", ".dll", ".exe", ".bin",
    ".db", ".sqlite", ".sqlite3", ".parquet", ".pkl", ".pickle", ".npy", ".npz",
)

TEST_DIR_SEGMENTS = frozenset({
    "tests",
    "test",
    "__tests__",
    "spec",
    "specs",
    "e2e",
})

TEST_BASENAME_RE = re.compile(
    r"^(?:"
    r"test_.*\.py|"
    r".*_test\.py|"
    r"conftest\.py|"
    r".*\.(?:test|spec)\.(?:[cm]?js|jsx|[cm]?ts|tsx)|"
    r".*_test\.(?:go|rs)|"
    r".*Tests?\.(?:java|kt|cs)|"
    r".*_spec\.rb|"
    r".*Test\.php"
    r")$"
)

STATUS_KIND_MAP = {
    "A": "added",
    "M": "modified",
    "R": "renamed",
    "C": "copied",
    "T": "type_changed",
    "D": "deleted",
}


class AdvisoryUnavailable(Exception):
    """Raised when local Git objects cannot be measured safely."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class DiffEntry:
    status: str
    old_path: str | None
    new_path: str | None


@dataclass(frozen=True)
class Donor:
    path: str
    lost_lines: int
    removed_counts: Counter[bytes]


def _thresholds_dict() -> dict[str, int]:
    return {
        "prod_soft_lines": PROD_SOFT_LINES,
        "prod_net_growth_cap": PROD_NET_GROWTH_CAP,
        "test_soft_lines": TEST_SOFT_LINES,
        "test_net_growth_cap": TEST_NET_GROWTH_CAP,
    }


def _unavailable_payload(merge_base_sha: str, head_sha: str, reason: str) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "status": "unavailable",
        "reason": reason,
        "merge_base_sha": merge_base_sha,
        "head_sha": head_sha,
        "thresholds": _thresholds_dict(),
        "alert_count": 0,
        "non_move_alert_count": 0,
        "likely_move_count": 0,
        "truncated": False,
        "alerts": [],
    }


def _run_git(repo: Path, args: list[str], *, reason: str) -> bytes:
    try:
        proc = subprocess.run(
            ["git", "--literal-pathspecs", *args],
            cwd=repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        raise AdvisoryUnavailable(reason) from exc
    if proc.returncode != 0:
        raise AdvisoryUnavailable(reason)
    return proc.stdout


def _verify_commit(repo: Path, sha: str) -> None:
    try:
        proc = subprocess.run(
            ["git", "--literal-pathspecs", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=repo,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except OSError as exc:
        raise AdvisoryUnavailable("git_unavailable") from exc
    if proc.returncode != 0:
        raise AdvisoryUnavailable("commit_missing")


def _parse_name_status_z(raw: bytes) -> list[DiffEntry]:
    if not raw:
        return []
    tokens = raw.split(b"\0")
    entries: list[DiffEntry] = []
    idx = 0
    while idx < len(tokens):
        status_raw = tokens[idx]
        idx += 1
        if not status_raw:
            continue
        code = status_raw[:1].decode("ascii", errors="replace")
        if code in ("R", "C"):
            if idx + 1 >= len(tokens):
                raise AdvisoryUnavailable("git_diff_malformed")
            old_path = os.fsdecode(tokens[idx])
            new_path = os.fsdecode(tokens[idx + 1])
            idx += 2
            entries.append(DiffEntry(status=code, old_path=old_path, new_path=new_path))
        elif code in ("A", "M", "T"):
            if idx >= len(tokens):
                raise AdvisoryUnavailable("git_diff_malformed")
            path = os.fsdecode(tokens[idx])
            idx += 1
            old_path = None if code == "A" else path
            entries.append(DiffEntry(status=code, old_path=old_path, new_path=path))
        elif code == "D":
            if idx >= len(tokens):
                raise AdvisoryUnavailable("git_diff_malformed")
            path = os.fsdecode(tokens[idx])
            idx += 1
            entries.append(DiffEntry(status=code, old_path=path, new_path=None))
        else:
            # Skip unknown statuses conservatively by consuming one path if available.
            if idx < len(tokens):
                idx += 1
    return entries


def _is_excluded_path(path: str) -> bool:
    parts = [p for p in path.split("/") if p]
    if not parts:
        return True
    lower_dirs = {seg.lower() for seg in parts[:-1]}
    if lower_dirs & EXCLUDED_DIR_SEGMENTS:
        return True
    basename = parts[-1].lower()
    if basename in EXCLUDED_BASENAMES:
        return True
    return basename.endswith(EXCLUDED_SUFFIXES)


def _classify_kind(path: str) -> str:
    parts = [p for p in path.split("/") if p]
    if any(seg.lower() in TEST_DIR_SEGMENTS for seg in parts[:-1]):
        return "test"
    if parts and TEST_BASENAME_RE.match(parts[-1]):
        return "test"
    return "prod"


def _is_binary(data: bytes) -> bool:
    return b"\x00" in data[:BINARY_SNIFF_BYTES]


def _count_lines(data: bytes) -> int:
    if not data:
        return 0
    return data.count(b"\n") + (0 if data.endswith(b"\n") else 1)


def _normalized_line_counts(data: bytes) -> Counter[bytes]:
    counts: Counter[bytes] = Counter()
    for raw_line in data.splitlines():
        stripped = raw_line.strip()
        if stripped:
            counts[stripped] += 1
    return counts


def _batch_read_blobs(repo: Path, refs: list[tuple[str, str]]) -> dict[tuple[str, str], bytes | None]:
    """Read (commit_sha, path) blobs in a single git cat-file --batch call.

    Returns None for missing objects or non-blob objects.
    """
    unique_refs = list(dict.fromkeys(refs))
    if not unique_refs:
        return {}
    stdin_payload = "".join(f"{sha}:{path}\n" for sha, path in unique_refs).encode(
        "utf-8", errors="surrogateescape"
    )
    try:
        proc = subprocess.run(
            ["git", "--literal-pathspecs", "cat-file", "--batch"],
            cwd=repo,
            input=stdin_payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        raise AdvisoryUnavailable("git_cat_file_failed") from exc
    if proc.returncode != 0:
        raise AdvisoryUnavailable("git_cat_file_failed")

    out = proc.stdout
    pos = 0
    results: dict[tuple[str, str], bytes | None] = {}
    for ref in unique_refs:
        nl = out.find(b"\n", pos)
        if nl == -1:
            raise AdvisoryUnavailable("git_cat_file_malformed")
        header = out[pos:nl].decode("utf-8", errors="surrogateescape")
        pos = nl + 1
        parts = header.split(" ")
        if len(parts) >= 2 and parts[-1] == "missing":
            results[ref] = None
            continue
        if len(parts) != 3:
            raise AdvisoryUnavailable("git_cat_file_malformed")
        _oid, obj_type, size_str = parts
        try:
            size = int(size_str)
        except ValueError as exc:
            raise AdvisoryUnavailable("git_cat_file_malformed") from exc
        end = pos + size
        if end > len(out):
            raise AdvisoryUnavailable("git_cat_file_malformed")
        content = out[pos:end]
        pos = end + 1  # trailing LF after object payload
        results[ref] = content if obj_type == "blob" else None
    return results


def _build_donors(
    entries: list[DiffEntry],
    blobs: dict[tuple[str, str], bytes | None],
    merge_base_sha: str,
    head_sha: str,
) -> list[Donor]:
    candidates: list[tuple[int, str, bytes, bytes]] = []
    for entry in entries:
        if entry.status not in ("D", "M"):
            continue
        old_path = entry.old_path
        if not old_path or _is_excluded_path(old_path):
            continue
        old_blob = blobs.get((merge_base_sha, old_path))
        if old_blob is None or _is_binary(old_blob):
            continue
        if entry.status == "D":
            new_blob = b""
        else:
            assert entry.new_path is not None
            raw_new = blobs.get((head_sha, entry.new_path))
            if raw_new is None or _is_binary(raw_new):
                continue
            new_blob = raw_new
        old_lines = _count_lines(old_blob)
        new_lines = _count_lines(new_blob)
        lost_lines = old_lines - new_lines
        if lost_lines < MIN_DONOR_LOST_LINES:
            continue
        if len(old_blob) > MAX_BLOB_BYTES_FOR_SIMILARITY or len(new_blob) > MAX_BLOB_BYTES_FOR_SIMILARITY:
            continue
        candidates.append((lost_lines, old_path, old_blob, new_blob))

    candidates.sort(key=lambda item: (-item[0], item[1]))
    donors: list[Donor] = []
    for lost_lines, old_path, old_blob, new_blob in candidates[:MAX_DONOR_CANDIDATES]:
        old_counts = _normalized_line_counts(old_blob)
        new_counts = _normalized_line_counts(new_blob) if new_blob else Counter()
        removed_counts = old_counts - new_counts
        if not removed_counts:
            continue
        donors.append(Donor(path=old_path, lost_lines=lost_lines, removed_counts=removed_counts))
    return donors


def _best_move_donor(new_blob: bytes, donors: list[Donor]) -> tuple[str | None, float | None]:
    if not donors or len(new_blob) > MAX_BLOB_BYTES_FOR_SIMILARITY:
        return None, None
    new_counts = _normalized_line_counts(new_blob)
    total_new = sum(new_counts.values())
    if total_new == 0:
        return None, None
    best_path: str | None = None
    best_sim = 0.0
    for donor in donors:
        overlap = sum((new_counts & donor.removed_counts).values())
        if overlap < MIN_DONOR_LOST_LINES:
            continue
        sim = overlap / total_new
        if sim > best_sim or (sim == best_sim and best_path is not None and donor.path < best_path):
            best_sim = sim
            best_path = donor.path
    if best_path is not None and best_sim >= MOVE_SIMILARITY_THRESHOLD:
        return best_path, round(best_sim, 4)
    return None, None


def _evaluate_rule(
    *,
    is_new: bool,
    old_lines: int,
    new_lines: int,
    soft_lines: int,
    net_growth_cap: int,
) -> str | None:
    if new_lines <= soft_lines:
        return None
    if is_new:
        return "new_over_soft_line"
    if old_lines <= soft_lines:
        return "crossed_soft_line"
    if new_lines - old_lines > net_growth_cap:
        return "existing_over_growth_cap"
    return None


def measure_file_size(repo: Path, merge_base_sha: str, head_sha: str) -> dict[str, Any]:
    mb = merge_base_sha.strip()
    hd = head_sha.strip()
    if not SHA_RE.fullmatch(mb) or not SHA_RE.fullmatch(hd):
        return _unavailable_payload(mb, hd, "invalid_sha")
    mb = mb.lower()
    hd = hd.lower()

    try:
        _verify_commit(repo, mb)
        _verify_commit(repo, hd)
        diff_raw = _run_git(
            repo,
            ["diff", "--name-status", "-z", "-M", "--end-of-options", mb, hd],
            reason="git_diff_failed",
        )
        entries = _parse_name_status_z(diff_raw)

        blob_refs: list[tuple[str, str]] = []
        for entry in entries:
            if entry.old_path and not _is_excluded_path(entry.old_path):
                blob_refs.append((mb, entry.old_path))
            if entry.new_path and not _is_excluded_path(entry.new_path):
                blob_refs.append((hd, entry.new_path))

        blobs = _batch_read_blobs(repo, blob_refs)
    except AdvisoryUnavailable as exc:
        return _unavailable_payload(mb, hd, exc.reason)

    donors: list[Donor] | None = None
    all_alerts: list[dict[str, Any]] = []

    for entry in entries:
        if entry.status == "D" or not entry.new_path:
            continue
        new_path = entry.new_path
        if _is_excluded_path(new_path):
            continue
        new_blob = blobs.get((hd, new_path))
        if new_blob is None or _is_binary(new_blob):
            continue

        is_new = entry.status in ("A", "C")
        old_lines = 0
        if not is_new and entry.old_path and not _is_excluded_path(entry.old_path):
            old_blob = blobs.get((mb, entry.old_path))
            if old_blob is not None and not _is_binary(old_blob):
                old_lines = _count_lines(old_blob)
        elif not is_new and entry.old_path and _is_excluded_path(entry.old_path):
            # Renamed from an excluded path into a non-excluded path: treat as new.
            is_new = True

        new_lines = _count_lines(new_blob)
        kind = _classify_kind(new_path)
        soft_lines = TEST_SOFT_LINES if kind == "test" else PROD_SOFT_LINES
        net_growth_cap = TEST_NET_GROWTH_CAP if kind == "test" else PROD_NET_GROWTH_CAP

        rule = _evaluate_rule(
            is_new=is_new,
            old_lines=old_lines,
            new_lines=new_lines,
            soft_lines=soft_lines,
            net_growth_cap=net_growth_cap,
        )
        if rule is None:
            continue

        likely_move = False
        moved_from: str | None = None
        similarity: float | None = None
        if is_new and rule == "new_over_soft_line":
            if donors is None:
                donors = _build_donors(entries, blobs, mb, hd)
            moved_from, similarity = _best_move_donor(new_blob, donors)
            if moved_from is not None:
                likely_move = True

        all_alerts.append({
            "path": new_path,
            "kind": kind,
            "change": STATUS_KIND_MAP.get(entry.status, "modified"),
            "old_path": entry.old_path if entry.status == "R" else None,
            "old_lines": old_lines,
            "new_lines": new_lines,
            "delta": new_lines - old_lines,
            "soft_lines": soft_lines,
            "net_growth_cap": net_growth_cap,
            "rule": rule,
            "likely_move": likely_move,
            "moved_from": moved_from,
            "similarity": similarity,
        })

    all_alerts.sort(key=lambda item: (item["likely_move"], -item["delta"], item["path"]))
    alert_count = len(all_alerts)
    likely_move_count = sum(1 for item in all_alerts if item["likely_move"])
    non_move_alert_count = alert_count - likely_move_count
    truncated = alert_count > MAX_ALERTS

    return {
        "schema": SCHEMA,
        "status": "alert" if alert_count > 0 else "ok",
        "reason": None,
        "merge_base_sha": mb,
        "head_sha": hd,
        "thresholds": _thresholds_dict(),
        "alert_count": alert_count,
        "non_move_alert_count": non_move_alert_count,
        "likely_move_count": likely_move_count,
        "truncated": truncated,
        "alerts": all_alerts[:MAX_ALERTS],
    }


def _safe_path(value: str) -> str:
    return json.dumps(value, ensure_ascii=True)


def render_summary(result: dict[str, Any]) -> str:
    lines = [
        "### File size advisory (non-blocking)",
        "",
        (
            f"- Status: `{result['status']}` "
            f"(total: {result['alert_count']}, "
            f"non-move: {result['non_move_alert_count']}, "
            f"likely move: {result['likely_move_count']})"
        ),
        (
            f"- Thresholds: prod {PROD_SOFT_LINES}/+{PROD_NET_GROWTH_CAP}, "
            f"test {TEST_SOFT_LINES}/+{TEST_NET_GROWTH_CAP}"
        ),
    ]
    for alert in result["alerts"]:
        entry = (
            f"- {_safe_path(alert['path'])} ({alert['kind']}, `{alert['rule']}`): "
            f"{alert['old_lines']} -> {alert['new_lines']} ({alert['delta']:+d})"
        )
        if alert["likely_move"]:
            entry += (
                f" [likely move from {_safe_path(alert['moved_from'])}, "
                f"sim={alert['similarity']:.2f}]"
            )
        lines.append(entry)
    omitted = result["alert_count"] - len(result["alerts"])
    if omitted > 0:
        lines.append(f"- ... and {omitted} more alert(s) omitted (capped at {MAX_ALERTS}).")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Non-blocking single-file size growth advisory using local Git objects."
    )
    parser.add_argument("--merge-base-sha", default="")
    parser.add_argument("--head-sha", default="")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--repo", default=".", type=Path)
    parser.add_argument("--summary-path", default="", type=str)
    args = parser.parse_args(argv)

    try:
        result = measure_file_size(args.repo, args.merge_base_sha, args.head_sha)
    except Exception:
        result = _unavailable_payload(
            args.merge_base_sha.strip(), args.head_sha.strip(), "unexpected_error"
        )

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(result, ensure_ascii=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )

    summary_target = args.summary_path or os.environ.get("GITHUB_STEP_SUMMARY", "")
    if result["status"] == "alert" and summary_target:
        with open(summary_target, "a", encoding="utf-8") as fh:
            fh.write(render_summary(result))

    print(
        f"FILE-SIZE-ADVISORY status={result['status']} "
        f"alerts={result['alert_count']} "
        f"non_move={result['non_move_alert_count']} "
        f"likely_move={result['likely_move_count']} "
        f"truncated={str(result['truncated']).lower()} "
        f"reason={result['reason'] or 'none'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
