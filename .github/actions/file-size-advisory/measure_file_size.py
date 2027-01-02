#!/usr/bin/env python3
"""Non-blocking single-file line-count growth advisory using local Git objects."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

SCHEMA = "file-size-advisory/v1"
PROD_SOFT_LINES = 1200
PROD_NET_GROWTH_CAP = 120
TEST_SOFT_LINES = 1500
TEST_NET_GROWTH_CAP = 250
MAX_ALERTS = 20

MIN_DONOR_LOST_LINES = 100
MAX_DONOR_CANDIDATES = 50
MAX_BLOB_BYTES_FOR_SIMILARITY = 4 * 1024 * 1024
MOVE_SIMILARITY_THRESHOLD = 0.70
BINARY_SNIFF_BYTES = 8192
STREAM_CHUNK_BYTES = 64 * 1024
# Keep each batch stdin payload below POSIX PIPE_BUF (4096 B) to avoid deadlock
# without spawning a writer thread (96 * 41 = 3936 bytes).
CAT_FILE_CHUNK_OIDS = 96
GIT_TIMEOUT_SECONDS = 30.0

SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
OID_RE = re.compile(r"^[0-9a-f]{40}$")
ZERO_OID = "0" * 40
REGULAR_FILE_MODES = frozenset({"100644", "100755"})

EXCLUDED_DIR_SEGMENTS = frozenset({
    b"fixtures",
    b"__fixtures__",
    b"testdata",
    b"migrations",
    b"vendor",
    b"node_modules",
    b"dist",
    b"build",
    b"snapshots",
    b"__snapshots__",
    b"generated",
    b"__generated__",
})

EXCLUDED_BASENAMES = frozenset({
    b"package-lock.json",
    b"yarn.lock",
    b"pnpm-lock.yaml",
    b"uv.lock",
    b"poetry.lock",
    b"cargo.lock",
    b"gemfile.lock",
    b"composer.lock",
    b"go.sum",
    b"pipfile.lock",
})

EXCLUDED_SUFFIXES = (
    b".json", b".jsonl", b".ndjson",
    b".lock", b".sum",
    b".min.js", b".min.css", b".map", b".snap",
    b".doc", b".docx", b".xls", b".xlsx", b".ppt", b".pptx", b".pdf",
    b".zip", b".tar", b".gz", b".tgz", b".bz2", b".xz", b".7z", b".rar", b".jar", b".whl",
    b".png", b".jpg", b".jpeg", b".gif", b".bmp", b".webp", b".ico", b".icns", b".svg",
    b".mp3", b".mp4", b".mov", b".avi", b".mkv", b".wav",
    b".woff", b".woff2", b".ttf", b".otf", b".eot",
    b".pyc", b".pyo", b".so", b".dylib", b".dll", b".exe", b".bin",
    b".db", b".sqlite", b".sqlite3", b".parquet", b".pkl", b".pickle", b".npy", b".npz",
)

TEST_DIR_SEGMENTS = frozenset({
    b"tests",
    b"test",
    b"__tests__",
    b"spec",
    b"specs",
    b"e2e",
})

TEST_BASENAME_RE = re.compile(
    rb"^(?:"
    rb"test_.*\.py|"
    rb".*_test\.py|"
    rb"conftest\.py|"
    rb".*\.(?:test|spec)\.(?:[cm]?js|jsx|[cm]?ts|tsx)|"
    rb".*_test\.(?:go|rs)|"
    rb".*Tests?\.(?:java|kt|cs)|"
    rb".*_spec\.rb|"
    rb".*Test\.php"
    rb")$"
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
    old_oid: str | None
    new_oid: str | None
    old_path: bytes | None
    new_path: bytes | None


@dataclass(frozen=True)
class BlobMeta:
    size: int
    lines: int
    is_binary: bool


@dataclass
class Donor:
    path: bytes
    lost_lines: int
    remaining_counts: Counter[bytes]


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


def _display_path(raw: bytes) -> str:
    """Decode raw Git path bytes into strictly valid UTF-8 (never lone surrogates)."""
    return raw.decode("utf-8", errors="replace")


def _run_git(
    repo: Path,
    args: list[str],
    *,
    reason: str,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> bytes:
    try:
        proc = subprocess.run(
            ["git", "--literal-pathspecs", *args],
            cwd=repo,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AdvisoryUnavailable("timeout") from exc
    except OSError as exc:
        raise AdvisoryUnavailable(reason) from exc
    if proc.returncode != 0:
        raise AdvisoryUnavailable(reason)
    return proc.stdout


def _verify_commit(repo: Path, sha: str, timeout: float = GIT_TIMEOUT_SECONDS) -> None:
    try:
        proc = subprocess.run(
            ["git", "--literal-pathspecs", "cat-file", "-e", f"{sha}^{{commit}}"],
            cwd=repo,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AdvisoryUnavailable("timeout") from exc
    except OSError as exc:
        raise AdvisoryUnavailable("git_unavailable") from exc
    if proc.returncode != 0:
        raise AdvisoryUnavailable("commit_missing")


def _normalize_blob_oid(raw_oid: bytes, raw_mode: bytes) -> str | None:
    try:
        oid = raw_oid.decode("ascii").lower()
        mode = raw_mode.decode("ascii")
    except UnicodeDecodeError as exc:
        raise AdvisoryUnavailable("git_diff_malformed") from exc
    if not OID_RE.fullmatch(oid):
        raise AdvisoryUnavailable("git_diff_malformed")
    if oid == ZERO_OID or mode not in REGULAR_FILE_MODES:
        return None
    return oid


def _parse_diff_raw_z(raw: bytes) -> list[DiffEntry]:
    """Parse `git diff --raw --no-abbrev -z -M` output into entries with raw byte paths."""
    if not raw:
        return []
    tokens = raw.split(b"\0")
    entries: list[DiffEntry] = []
    idx = 0
    while idx < len(tokens):
        header = tokens[idx]
        idx += 1
        if not header:
            continue
        if not header.startswith(b":"):
            raise AdvisoryUnavailable("git_diff_malformed")
        fields = header[1:].split(b" ")
        if len(fields) != 5:
            raise AdvisoryUnavailable("git_diff_malformed")
        old_mode, new_mode, old_oid_raw, new_oid_raw, status_raw = fields
        if not status_raw:
            raise AdvisoryUnavailable("git_diff_malformed")
        code = status_raw[:1].decode("ascii", errors="replace")
        old_oid = _normalize_blob_oid(old_oid_raw, old_mode)
        new_oid = _normalize_blob_oid(new_oid_raw, new_mode)
        if code in ("R", "C"):
            if idx + 1 >= len(tokens):
                raise AdvisoryUnavailable("git_diff_malformed")
            old_path = tokens[idx]
            new_path = tokens[idx + 1]
            idx += 2
            entries.append(DiffEntry(
                status=code,
                old_oid=old_oid,
                new_oid=new_oid,
                old_path=old_path,
                new_path=new_path,
            ))
        elif code in ("A", "M", "T"):
            if idx >= len(tokens):
                raise AdvisoryUnavailable("git_diff_malformed")
            path = tokens[idx]
            idx += 1
            entries.append(DiffEntry(
                status=code,
                old_oid=None if code == "A" else old_oid,
                new_oid=new_oid,
                old_path=None if code == "A" else path,
                new_path=path,
            ))
        elif code == "D":
            if idx >= len(tokens):
                raise AdvisoryUnavailable("git_diff_malformed")
            path = tokens[idx]
            idx += 1
            entries.append(DiffEntry(
                status=code,
                old_oid=old_oid,
                new_oid=None,
                old_path=path,
                new_path=None,
            ))
        else:
            if idx < len(tokens):
                idx += 1
    return entries


def _is_excluded_path(path: bytes) -> bool:
    parts = [p for p in path.split(b"/") if p]
    if not parts:
        return True
    lower_dirs = {seg.lower() for seg in parts[:-1]}
    if lower_dirs & EXCLUDED_DIR_SEGMENTS:
        return True
    basename = parts[-1].lower()
    if basename in EXCLUDED_BASENAMES:
        return True
    return basename.endswith(EXCLUDED_SUFFIXES)


def _classify_kind(path: bytes) -> str:
    parts = [p for p in path.split(b"/") if p]
    if any(seg.lower() in TEST_DIR_SEGMENTS for seg in parts[:-1]):
        return "test"
    if parts and TEST_BASENAME_RE.match(parts[-1]):
        return "test"
    return "prod"


def _drain_stream(stream: BinaryIO, size: int, deadline: float) -> None:
    remaining = size
    while remaining > 0:
        if time.monotonic() >= deadline:
            raise AdvisoryUnavailable("timeout")
        chunk = stream.read(min(STREAM_CHUNK_BYTES, remaining))
        if not chunk:
            raise AdvisoryUnavailable("git_cat_file_malformed")
        remaining -= len(chunk)
    if stream.read(1) != b"\n":
        raise AdvisoryUnavailable("git_cat_file_malformed")


def _stream_cat_file_batch(
    repo: Path,
    oids: list[str],
    on_object: Callable[[str, str | None, int, BinaryIO | None, float], None],
    *,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> None:
    """Stream validated 40-hex blob OIDs through `git cat-file --batch`."""
    unique_oids = list(dict.fromkeys(oids))
    if not unique_oids:
        return
    for oid in unique_oids:
        if not OID_RE.fullmatch(oid):
            raise AdvisoryUnavailable("git_diff_malformed")

    deadline = time.monotonic() + timeout
    for start in range(0, len(unique_oids), CAT_FILE_CHUNK_OIDS):
        chunk_oids = unique_oids[start : start + CAT_FILE_CHUNK_OIDS]
        if time.monotonic() >= deadline:
            raise AdvisoryUnavailable("timeout")
        try:
            proc = subprocess.Popen(
                ["git", "--literal-pathspecs", "cat-file", "--batch"],
                cwd=repo,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise AdvisoryUnavailable("git_cat_file_failed") from exc

        try:
            assert proc.stdin is not None and proc.stdout is not None
            payload = "".join(f"{oid}\n" for oid in chunk_oids).encode("ascii")
            proc.stdin.write(payload)
            proc.stdin.close()

            for oid in chunk_oids:
                if time.monotonic() >= deadline:
                    raise AdvisoryUnavailable("timeout")
                header_raw = proc.stdout.readline()
                if not header_raw:
                    raise AdvisoryUnavailable("git_cat_file_malformed")
                header = header_raw.rstrip(b"\n").decode("ascii", errors="replace")
                parts = header.split(" ")
                if len(parts) >= 2 and parts[-1] == "missing":
                    on_object(oid, None, 0, None, deadline)
                    continue
                if len(parts) != 3:
                    raise AdvisoryUnavailable("git_cat_file_malformed")
                _resolved_oid, obj_type, size_str = parts
                try:
                    size = int(size_str)
                except ValueError as exc:
                    raise AdvisoryUnavailable("git_cat_file_malformed") from exc
                if size < 0:
                    raise AdvisoryUnavailable("git_cat_file_malformed")
                if obj_type != "blob":
                    _drain_stream(proc.stdout, size, deadline)
                    on_object(oid, obj_type, size, None, deadline)
                    continue
                on_object(oid, obj_type, size, proc.stdout, deadline)

            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                raise AdvisoryUnavailable("timeout")
            rc = proc.wait(timeout=remaining_time)
            if rc != 0:
                raise AdvisoryUnavailable("git_cat_file_failed")
        except subprocess.TimeoutExpired as exc:
            proc.kill()
            proc.wait()
            raise AdvisoryUnavailable("timeout") from exc
        except AdvisoryUnavailable:
            proc.kill()
            proc.wait()
            raise
        except OSError as exc:
            proc.kill()
            proc.wait()
            raise AdvisoryUnavailable("git_cat_file_failed") from exc
        finally:
            if proc.stdout is not None:
                proc.stdout.close()


def _read_blob_metadata(
    repo: Path,
    oids: list[str],
    *,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> dict[str, BlobMeta]:
    """Pass 1: compute size, binary flag, and line count with O(64 KiB) peak memory."""
    meta_by_oid: dict[str, BlobMeta] = {}

    def _consume(
        oid: str,
        obj_type: str | None,
        size: int,
        stream: BinaryIO | None,
        deadline: float,
    ) -> None:
        if obj_type != "blob" or stream is None:
            return
        remaining = size
        sniffed = 0
        is_binary = False
        line_count = 0
        last_byte = b""
        while remaining > 0:
            if time.monotonic() >= deadline:
                raise AdvisoryUnavailable("timeout")
            chunk = stream.read(min(STREAM_CHUNK_BYTES, remaining))
            if not chunk:
                raise AdvisoryUnavailable("git_cat_file_malformed")
            remaining -= len(chunk)
            if sniffed < BINARY_SNIFF_BYTES:
                head_slice = chunk[: BINARY_SNIFF_BYTES - sniffed]
                if b"\x00" in head_slice:
                    is_binary = True
                sniffed += len(head_slice)
            if not is_binary:
                line_count += chunk.count(b"\n")
                last_byte = chunk[-1:]
        if stream.read(1) != b"\n":
            raise AdvisoryUnavailable("git_cat_file_malformed")
        if size > 0 and not is_binary and last_byte != b"\n":
            line_count += 1
        meta_by_oid[oid] = BlobMeta(size=size, lines=line_count, is_binary=is_binary)

    _stream_cat_file_batch(repo, oids, _consume, timeout=timeout)
    return meta_by_oid


def _read_line_counts(
    repo: Path,
    oids: list[str],
    *,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> dict[str, Counter[bytes]]:
    """Pass 2: stream normalized non-empty line multisets for bounded similarity candidates."""
    counts_by_oid: dict[str, Counter[bytes]] = {}

    def _consume(
        oid: str,
        obj_type: str | None,
        size: int,
        stream: BinaryIO | None,
        deadline: float,
    ) -> None:
        if obj_type != "blob" or stream is None:
            return
        if size > MAX_BLOB_BYTES_FOR_SIMILARITY:
            _drain_stream(stream, size, deadline)
            return
        remaining = size
        carry = b""
        counts: Counter[bytes] = Counter()
        while remaining > 0:
            if time.monotonic() >= deadline:
                raise AdvisoryUnavailable("timeout")
            chunk = stream.read(min(STREAM_CHUNK_BYTES, remaining))
            if not chunk:
                raise AdvisoryUnavailable("git_cat_file_malformed")
            remaining -= len(chunk)
            buf = carry + chunk
            parts = buf.split(b"\n")
            carry = parts.pop()
            for raw_line in parts:
                stripped = raw_line.strip()
                if stripped:
                    counts[stripped] += 1
        if stream.read(1) != b"\n":
            raise AdvisoryUnavailable("git_cat_file_malformed")
        if carry:
            stripped = carry.strip()
            if stripped:
                counts[stripped] += 1
        counts_by_oid[oid] = counts

    _stream_cat_file_batch(repo, oids, _consume, timeout=timeout)
    return counts_by_oid


def _build_donors(
    repo: Path,
    entries: list[DiffEntry],
    meta_by_oid: dict[str, BlobMeta],
    *,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> list[Donor]:
    candidates: list[tuple[int, bytes, str, str | None]] = []
    for entry in entries:
        if entry.status not in ("D", "M"):
            continue
        if not entry.old_path or not entry.old_oid or _is_excluded_path(entry.old_path):
            continue
        old_meta = meta_by_oid.get(entry.old_oid)
        if old_meta is None or old_meta.is_binary or old_meta.size > MAX_BLOB_BYTES_FOR_SIMILARITY:
            continue
        if entry.status == "D":
            new_oid: str | None = None
            new_lines = 0
        else:
            if not entry.new_oid:
                continue
            new_meta = meta_by_oid.get(entry.new_oid)
            if new_meta is None or new_meta.is_binary or new_meta.size > MAX_BLOB_BYTES_FOR_SIMILARITY:
                continue
            new_oid = entry.new_oid
            new_lines = new_meta.lines
        lost_lines = old_meta.lines - new_lines
        if lost_lines < MIN_DONOR_LOST_LINES:
            continue
        candidates.append((lost_lines, entry.old_path, entry.old_oid, new_oid))

    candidates.sort(key=lambda item: (-item[0], item[1]))
    selected = candidates[:MAX_DONOR_CANDIDATES]
    if not selected:
        return []

    needed_oids: list[str] = []
    for _lost, _path, old_oid, new_oid in selected:
        needed_oids.append(old_oid)
        if new_oid is not None:
            needed_oids.append(new_oid)
    counts_by_oid = _read_line_counts(repo, needed_oids, timeout=timeout)

    donors: list[Donor] = []
    for lost_lines, old_path, old_oid, new_oid in selected:
        old_counts = counts_by_oid.get(old_oid)
        if old_counts is None:
            continue
        new_counts = counts_by_oid.get(new_oid, Counter()) if new_oid is not None else Counter()
        removed_counts = old_counts - new_counts
        if not removed_counts:
            continue
        donors.append(Donor(path=old_path, lost_lines=lost_lines, remaining_counts=removed_counts))
    return donors


def _consume_best_move_donor(
    new_counts: Counter[bytes],
    donors: list[Donor],
) -> tuple[str | None, float | None]:
    """Match a target against donors and deduct consumed shared lines on hit."""
    if not donors or not new_counts:
        return None, None
    total_new = sum(new_counts.values())
    if total_new == 0:
        return None, None
    best_donor: Donor | None = None
    best_overlap_counts: Counter[bytes] | None = None
    best_sim = 0.0
    for donor in donors:
        overlap_counts = new_counts & donor.remaining_counts
        overlap_total = sum(overlap_counts.values())
        if overlap_total < MIN_DONOR_LOST_LINES:
            continue
        sim = overlap_total / total_new
        if sim > best_sim or (
            sim == best_sim and best_donor is not None and donor.path < best_donor.path
        ):
            best_sim = sim
            best_donor = donor
            best_overlap_counts = overlap_counts
    if best_donor is not None and best_overlap_counts is not None and best_sim >= MOVE_SIMILARITY_THRESHOLD:
        best_donor.remaining_counts -= best_overlap_counts
        return _display_path(best_donor.path), round(best_sim, 4)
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


def measure_file_size(
    repo: Path,
    merge_base_sha: str,
    head_sha: str,
    *,
    timeout: float = GIT_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    mb = merge_base_sha.strip()
    hd = head_sha.strip()
    if not SHA_RE.fullmatch(mb) or not SHA_RE.fullmatch(hd):
        return _unavailable_payload(mb, hd, "invalid_sha")
    mb = mb.lower()
    hd = hd.lower()

    try:
        _verify_commit(repo, mb, timeout=timeout)
        _verify_commit(repo, hd, timeout=timeout)
        diff_raw = _run_git(
            repo,
            ["diff", "--raw", "--no-abbrev", "-z", "-M", "--end-of-options", mb, hd],
            reason="git_diff_failed",
            timeout=timeout,
        )
        entries = _parse_diff_raw_z(diff_raw)

        blob_oids: list[str] = []
        for entry in entries:
            if entry.old_path and entry.old_oid and not _is_excluded_path(entry.old_path):
                blob_oids.append(entry.old_oid)
            if entry.new_path and entry.new_oid and not _is_excluded_path(entry.new_path):
                blob_oids.append(entry.new_oid)

        meta_by_oid = _read_blob_metadata(repo, blob_oids, timeout=timeout)
    except AdvisoryUnavailable as exc:
        return _unavailable_payload(mb, hd, exc.reason)

    pending_alerts: list[tuple[bytes, str | None, dict[str, Any]]] = []
    for entry in entries:
        if entry.status == "D" or not entry.new_path or not entry.new_oid:
            continue
        new_path = entry.new_path
        if _is_excluded_path(new_path):
            continue
        new_meta = meta_by_oid.get(entry.new_oid)
        if new_meta is None or new_meta.is_binary:
            continue

        is_new = entry.status in ("A", "C")
        old_lines = 0
        if not is_new and entry.old_path and not _is_excluded_path(entry.old_path):
            if entry.old_oid:
                old_meta = meta_by_oid.get(entry.old_oid)
                if old_meta is not None and not old_meta.is_binary:
                    old_lines = old_meta.lines
        elif not is_new and entry.old_path and _is_excluded_path(entry.old_path):
            # Renamed from an excluded path into a non-excluded path: treat as new.
            is_new = True

        new_lines = new_meta.lines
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

        move_oid = (
            entry.new_oid
            if (is_new and rule == "new_over_soft_line" and new_meta.size <= MAX_BLOB_BYTES_FOR_SIMILARITY)
            else None
        )
        alert: dict[str, Any] = {
            "path": _display_path(new_path),
            "kind": kind,
            "change": STATUS_KIND_MAP.get(entry.status, "modified"),
            "old_path": _display_path(entry.old_path) if entry.status == "R" and entry.old_path else None,
            "old_lines": old_lines,
            "new_lines": new_lines,
            "delta": new_lines - old_lines,
            "soft_lines": soft_lines,
            "net_growth_cap": net_growth_cap,
            "rule": rule,
            "likely_move": False,
            "moved_from": None,
            "similarity": None,
        }
        pending_alerts.append((new_path, move_oid, alert))

    # Pass 2: match new_over_soft_line alerts in deterministic path order,
    # consuming donor remaining line counts on each match so duplicates cannot
    # reuse the same deleted/shrunk source file.
    move_candidates = [item for item in pending_alerts if item[1] is not None]
    if move_candidates:
        try:
            donors = _build_donors(repo, entries, meta_by_oid, timeout=timeout)
            if donors:
                move_candidates.sort(key=lambda item: item[0])
                for _raw_path, move_oid, alert in move_candidates:
                    assert move_oid is not None
                    counts = _read_line_counts(repo, [move_oid], timeout=timeout).get(move_oid)
                    if counts is None:
                        continue
                    moved_from, similarity = _consume_best_move_donor(counts, donors)
                    if moved_from is not None:
                        alert["likely_move"] = True
                        alert["moved_from"] = moved_from
                        alert["similarity"] = similarity
        except AdvisoryUnavailable as exc:
            return _unavailable_payload(mb, hd, exc.reason)

    pending_alerts.sort(key=lambda item: (item[2]["likely_move"], -item[2]["delta"], item[0]))
    all_alerts = [item[2] for item in pending_alerts]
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
