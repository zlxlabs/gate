"""Run the workflow shell against controlled archive readback outcomes.

The Silo double records actual argv. Archive bytes and object counts at the S3
boundary are covered by test_gate_v2_diagnostics_upload.py.
"""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"
STEP_NAME = "Archive raw primary review evidence permanently"

REPO_ID = "1326603956"
HEAD_SHA = "b" * 40
RUN_ID = "42446501755"
RUN_ATTEMPT = "3"
ARTIFACT_NAME = f"primary-review-raw-evidence-v1-{REPO_ID}-{HEAD_SHA}-{RUN_ID}-{RUN_ATTEMPT}"
PREFIX = f"archive/{REPO_ID}/{ARTIFACT_NAME}/"

SUBSTITUTIONS = {
    "${{ github.repository_id }}": REPO_ID,
    "${{ github.event.pull_request.head.sha }}": HEAD_SHA,
    "${{ github.run_id }}": RUN_ID,
    "${{ github.run_attempt }}": RUN_ATTEMPT,
}

MANIFEST_NAME = "archive-manifest-v1.json"
MISMATCH = "REVIEW-EVIDENCE-SELF-CLEAN-MISMATCH"
READBACK_FAILED = "REVIEW-EVIDENCE-SELF-CLEAN-READBACK-FAILED"

# 替身按环境变量选场景。put-dir 始终成功（回读之前已上传成功）；
# 回读用 get --prefix 落盘，这是现有 SILO_EXEC 里唯一能同时拿到对象路径与字节数的子命令。
_FAKE_EXEC = r"""#!/bin/bash
set -euo pipefail
printf '%s\n' "$@" >> "$SILO_ARGV_LOG"
printf '\n---\n' >> "$SILO_ARGV_LOG"
cmd="${1:-}"
if [ "$cmd" = "put-dir" ]; then
  dir=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --dir) dir="$2"; shift 2 ;;
      *) shift ;;
    esac
  done
  printf '%s' "$dir" > "$SILO_STAGED_PATH"
  exit 0
fi
if [ "$cmd" != "get" ]; then
  echo "unexpected silo command: $cmd" >&2
  exit 1
fi
case "${SELF_CLEAN_MODE}" in
  readback-fail)
    echo "injected silo get failure" >&2
    exit 1
    ;;
  consistent|missing|size)
    ;;
  *)
    echo "unknown SELF_CLEAN_MODE: ${SELF_CLEAN_MODE}" >&2
    exit 1
    ;;
esac
dest=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dest) dest="$2"; shift 2 ;;
    *) shift ;;
  esac
done
if [ -z "$dest" ]; then
  echo "get without --dest" >&2
  exit 1
fi
mkdir -p "$dest"
python3 - "$dest" <<'PY'
import os
import sys
from pathlib import Path

dest = Path(sys.argv[1])
staged = Path(Path(os.environ["SILO_STAGED_PATH"]).read_text(encoding="utf-8"))
mode = os.environ["SELF_CLEAN_MODE"]
manifest = "archive-manifest-v1.json"
files = sorted(path for path in staged.rglob("*") if path.is_file())
if mode == "missing" and files:
    files = files[:-1]
for path in files:
    relative = path.relative_to(staged)
    target = dest / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = path.read_bytes()
    if mode == "size" and relative.as_posix() == files[0].relative_to(staged).as_posix():
        payload = payload + b"X"
    target.write_bytes(payload)
(dest / manifest).write_text("{\"schema_version\":1}\n", encoding="utf-8")
PY
"""


def _step() -> dict:
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["primary"]["steps"]
    return next(step for step in steps if step.get("name") == STEP_NAME)


def _run_script() -> str:
    run = _step()["run"]
    for expression, replacement in SUBSTITUTIONS.items():
        run = run.replace(expression, replacement)
    return run


def _install_scrubber(cwd: Path) -> None:
    target = cwd / "_gate-silo-src" / "scripts"
    target.mkdir(parents=True)
    for name in ("scrub_outbound.py", "pack_raw_evidence.py"):
        (target / name).write_bytes((REPO_ROOT / "scripts" / name).read_bytes())


def _install_fake_silo(cwd: Path) -> tuple[Path, Path]:
    fake = cwd / "fake-silo-exec.sh"
    fake.write_text(_FAKE_EXEC, encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return fake, cwd / "silo-argv.log"


def _run(tmp_path: Path, mode: str) -> tuple[subprocess.CompletedProcess[str], Path, Path, dict[str, bytes], Path]:
    root = tmp_path / "evidence-root"
    evidence_dir = root / ARTIFACT_NAME
    evidence_dir.mkdir(parents=True)
    files = {
        "invocation.json": b'{"schema_version":1}\n',
        "review.diff": b"diff --git a/x b/x\n+added line\n",
        "nested/notes.txt": b"plain note\n",
    }
    for relative, payload in files.items():
        target = evidence_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    neighbor = root / f"{ARTIFACT_NAME}-neighbor"
    neighbor.mkdir()
    (neighbor / "keep.txt").write_bytes(b"other run")

    _install_scrubber(tmp_path)
    fake, argv_log = _install_fake_silo(tmp_path)
    staged_path = tmp_path / "staged-dir.path"
    env = {
        **os.environ,
        "PATH": os.environ["PATH"],
        "PRIMARY_RAW_EVIDENCE_DIR": str(evidence_dir),
        "RUNNER_TEMP": str(tmp_path),
        "SILO_EXEC": str(fake),
        "SILO_ARGV_LOG": str(argv_log),
        "SILO_STAGED_PATH": str(staged_path),
        "SELF_CLEAN_MODE": mode,
        "AWS_ACCESS_KEY_ID": "test",
        "AWS_SECRET_ACCESS_KEY": "test",
        "ARTIFACT_NAME": ARTIFACT_NAME,
    }
    result = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _run_script()],
        cwd=tmp_path,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    return result, evidence_dir, neighbor, files, argv_log


def _invocations(argv_log: Path) -> list[list[str]]:
    text = argv_log.read_text(encoding="utf-8")
    return [block.splitlines() for block in text.split("\n---\n") if block.strip()]


def _assert_upload_then_readback(argv_log: Path, staged_parent: Path) -> None:
    calls = _invocations(argv_log)
    assert [call[0] for call in calls] == ["put-dir", "get"], calls
    upload, readback = calls
    assert upload[upload.index("--tier") + 1] == "archive"
    assert upload[upload.index("--repo-id") + 1] == REPO_ID
    assert upload[upload.index("--name") + 1] == ARTIFACT_NAME
    staged = Path(upload[upload.index("--dir") + 1])
    assert staged.name == "packed" and staged.parent.parent == staged_parent
    assert staged.parent.name.startswith("primary-raw-evidence.")
    assert Path(readback[readback.index("--dest") + 1]) == staged.parent / "readback"
    assert not staged.parent.exists(), "staging and readback must be removed even on failure"
    assert readback[readback.index("--prefix") + 1] == PREFIX
    assert "--key" not in readback


def test_consistent_readback_deletes_only_this_run_directory(tmp_path):
    result, evidence_dir, neighbor, files, argv_log = _run(tmp_path, "consistent")
    assert result.returncode == 0, result.stdout + result.stderr
    assert MISMATCH not in result.stdout + result.stderr
    assert READBACK_FAILED not in result.stdout + result.stderr
    assert not evidence_dir.exists(), "verified archive must remove this run's host copy"
    assert (neighbor / "keep.txt").read_bytes() == b"other run"
    _assert_upload_then_readback(argv_log, tmp_path)
    assert files["review.diff"] == b"diff --git a/x b/x\n+added line\n"


def test_missing_object_keeps_local_directory_and_reports_mismatch(tmp_path):
    result, evidence_dir, neighbor, files, argv_log = _run(tmp_path, "missing")
    assert result.returncode != 0, result.stdout + result.stderr
    assert MISMATCH in result.stdout + result.stderr
    assert READBACK_FAILED not in result.stdout + result.stderr
    kept = {
        path.relative_to(evidence_dir).as_posix(): path.read_bytes()
        for path in evidence_dir.rglob("*") if path.is_file()
    }
    assert kept == files
    assert (neighbor / "keep.txt").read_bytes() == b"other run"
    _assert_upload_then_readback(argv_log, tmp_path)


def test_size_mismatch_keeps_local_directory_and_reports_mismatch(tmp_path):
    result, evidence_dir, neighbor, files, argv_log = _run(tmp_path, "size")
    assert result.returncode != 0, result.stdout + result.stderr
    assert MISMATCH in result.stdout + result.stderr
    assert READBACK_FAILED not in result.stdout + result.stderr
    kept = {
        path.relative_to(evidence_dir).as_posix(): path.read_bytes()
        for path in evidence_dir.rglob("*") if path.is_file()
    }
    assert kept == files
    assert (neighbor / "keep.txt").read_bytes() == b"other run"
    _assert_upload_then_readback(argv_log, tmp_path)


def test_readback_failure_keeps_local_directory_and_reports_readback_failed(tmp_path):
    result, evidence_dir, neighbor, files, argv_log = _run(tmp_path, "readback-fail")
    assert result.returncode != 0, result.stdout + result.stderr
    assert READBACK_FAILED in result.stdout + result.stderr
    assert MISMATCH not in result.stdout + result.stderr
    kept = {
        path.relative_to(evidence_dir).as_posix(): path.read_bytes()
        for path in evidence_dir.rglob("*") if path.is_file()
    }
    assert kept == files
    assert (neighbor / "keep.txt").read_bytes() == b"other run"
    _assert_upload_then_readback(argv_log, tmp_path)
