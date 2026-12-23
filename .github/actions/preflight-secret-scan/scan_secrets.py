#!/usr/bin/env python3
"""Scan Git blobs without trusting the PR worktree or printing secret evidence."""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path, PurePosixPath

INLINE_ALLOWLIST = re.compile(rb"#\s*pragma:\s*allowlist\s*secret")
HEX40 = re.compile(r"^[0-9a-f]{40}$")
REGULAR_MODES = {b"100644", b"100755"}
EXPECTED_DETECTOR_VERSION = "1.5.0"


class ScanUnavailable(RuntimeError):
    pass


def _git(args: list[str | bytes], *, stdout: int = subprocess.PIPE) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], check=True, stdout=stdout, stderr=subprocess.PIPE,
    )


def _safe_relative(path: bytes) -> str:
    decoded = os.fsdecode(path)
    pure = PurePosixPath(decoded)
    if pure.is_absolute() or ".." in pure.parts or not decoded or "\x00" in decoded:
        raise ScanUnavailable("unsafe git path")
    return decoded


def _excluded(path: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def _trusted_blob(base_sha: str, path: str) -> bytes | None:
    result = subprocess.run(
        ["git", "show", f"{base_sha}:{path}"], stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, check=False,
    )
    return result.stdout if result.returncode == 0 else None


def _exclude_patterns(base_sha: str) -> tuple[str, ...]:
    raw = _trusted_blob(base_sha, ".gate/secret-scan-exclude")
    if raw is None:
        return ()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ScanUnavailable("invalid trusted exclude file") from exc
    return tuple(
        line.strip() for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    )


def _sanitize_modified_baseline(blob: bytes) -> bytes:
    """Strip only valid 40-hex hashed_secret values so modified baselines stay scannable."""
    try:
        payload = json.loads(blob.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return blob
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), dict):
        return blob
    for entries in payload["results"].values():
        if not isinstance(entries, list):
            return blob
        for entry in entries:
            if not isinstance(entry, dict):
                return blob
            hs = entry.get("hashed_secret")
            if isinstance(hs, str) and HEX40.fullmatch(hs):
                entry["hashed_secret"] = ""
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def export_blobs(base_sha: str, destination: Path) -> tuple[list[str], tuple[str, ...]]:
    """Export index stage-zero regular blobs; symlinks and gitlinks are never opened."""
    try:
        listing = _git([b"ls-files", b"-s", b"-z"]).stdout
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ScanUnavailable("git index unavailable") from exc
    patterns = _exclude_patterns(base_sha)
    trusted_baseline = _trusted_blob(base_sha, ".secrets.baseline")
    exported: list[str] = []
    for record in listing.split(b"\0"):
        if not record:
            continue
        try:
            metadata, raw_path = record.split(b"\t", 1)
            mode, oid, stage = metadata.split(b" ")
        except ValueError as exc:
            raise ScanUnavailable("invalid git index record") from exc
        if stage != b"0" or mode not in REGULAR_MODES:
            continue
        path = _safe_relative(raw_path)
        if _excluded(path, patterns):
            continue
        try:
            blob = _git([b"cat-file", b"blob", oid]).stdout
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ScanUnavailable("git blob unavailable") from exc
        if path == ".secrets.baseline":
            if trusted_baseline is not None and blob == trusted_baseline:
                continue
            blob = _sanitize_modified_baseline(blob)
        target = destination.joinpath(*PurePosixPath(path).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            # detect-secrets otherwise honours this PR-controlled inline bypass.
            target.write_bytes(INLINE_ALLOWLIST.sub(b"", blob))
        except (OSError, subprocess.CalledProcessError) as exc:
            raise ScanUnavailable("git blob unavailable") from exc
        exported.append(path)
    return exported, patterns


def _verify_detector_version(binary: str) -> None:
    try:
        completed = subprocess.run(
            [binary, "--version"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            check=False, timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScanUnavailable("detect-secrets version check failed") from exc
    if completed.returncode != 0:
        raise ScanUnavailable("detect-secrets version check failed")
    version = completed.stdout.decode("utf-8", errors="replace").strip()
    if version != EXPECTED_DETECTOR_VERSION:
        raise ScanUnavailable("detect-secrets version mismatch")


def _detector_command() -> list[str]:
    installed = Path("/opt/gate-hub/preflight-venv/bin/detect-secrets")
    if installed.is_file() and os.access(installed, os.X_OK):
        binary = str(installed)
    else:
        found = shutil.which("detect-secrets")
        if not found:
            raise ScanUnavailable("detect-secrets unavailable")
        binary = found
    _verify_detector_version(binary)
    return [binary]


def _run_detector(root: Path) -> dict:
    command = [*_detector_command(), "scan", "--no-verify", "--all-files", "."]
    try:
        completed = subprocess.run(
            command, cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            check=False, timeout=300,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ScanUnavailable("detector execution failed") from exc
    if completed.returncode != 0:
        raise ScanUnavailable("detector execution failed")
    try:
        payload = json.loads(completed.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ScanUnavailable("detector output invalid") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), dict):
        raise ScanUnavailable("detector output invalid")
    return payload["results"]


def _finding_counter(results: dict) -> Counter:
    findings: Counter = Counter()
    for raw_path, entries in results.items():
        if not isinstance(raw_path, str) or not isinstance(entries, list):
            raise ScanUnavailable("detector findings invalid")
        path = raw_path.replace("\\", "/")
        while path.startswith("./"):
            path = path[2:]
        for entry in entries:
            if not isinstance(entry, dict) or not all(
                isinstance(entry.get(field), str) and entry[field]
                for field in ("type", "hashed_secret")
            ):
                raise ScanUnavailable("detector finding invalid")
            findings[(path, entry["type"], entry["hashed_secret"])] += 1
    return findings


def _baseline_counter(base_sha: str) -> Counter | None:
    raw = _trusted_blob(base_sha, ".secrets.baseline")
    if raw is None:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ScanUnavailable("trusted baseline invalid") from exc
    if not isinstance(payload, dict):
        raise ScanUnavailable("trusted baseline invalid")
    return _finding_counter(payload.get("results", {}))


def _write_added_lines(root: Path, base_sha: str, paths: list[str], patterns: tuple[str, ...]) -> None:
    additions = bytearray()
    try:
        for path in paths:
            if _excluded(path, patterns):
                continue
            completed = subprocess.run(
                ["git", "--literal-pathspecs", "diff", "--text", "--unified=0", "--no-color", base_sha, "--", path],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False,
            )
            if completed.returncode not in (0, 1):
                raise ScanUnavailable("added-line diff unavailable")
            in_hunk = False
            for line in completed.stdout.split(b"\n"):
                if line.startswith(b"diff --git "):
                    in_hunk = False
                elif line.startswith(b"@@ "):
                    in_hunk = True
                elif in_hunk and line.startswith(b"+"):
                    cleaned = INLINE_ALLOWLIST.sub(b"", line[1:]).replace(b"\x00", b"\n").replace(b"\r", b"\n")
                    additions.extend(cleaned.decode("utf-8", errors="replace").encode("utf-8"))
                    additions.extend(b"\n")
        (root / "diff-added-lines.txt").write_bytes(additions)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ScanUnavailable("added-line diff unavailable") from exc


def new_finding_count(base_sha: str, root: Path, paths: list[str], patterns: tuple[str, ...]) -> int:
    baseline = _baseline_counter(base_sha)
    if baseline is None:
        for child in root.iterdir():
            if child.is_dir():
                shutil.rmtree(child)
            else:
                child.unlink()
        _write_added_lines(root, base_sha, paths, patterns)
    current = _finding_counter(_run_detector(root))
    unexpected = current if baseline is None else current - baseline
    return sum(unexpected.values())


def scan(base_sha: str) -> int:
    if not re.fullmatch(r"[0-9a-fA-F]{40}", base_sha):
        raise ScanUnavailable("base sha invalid")
    with tempfile.TemporaryDirectory(prefix="gate-secret-scan-") as temporary:
        root = Path(temporary)
        paths, patterns = export_blobs(base_sha, root)
        return new_finding_count(base_sha, root, paths, patterns)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-sha", required=True)
    args = parser.parse_args(argv)
    try:
        count = scan(args.base_sha)
    except ScanUnavailable:
        print("PREFLIGHT-SECRET-SCAN result=unavailable", file=sys.stderr)
        return 2
    if count:
        print(f"PREFLIGHT-SECRET-SCAN result=blocked findings={count}", file=sys.stderr)
        return 1
    print("PREFLIGHT-SECRET-SCAN result=success")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
