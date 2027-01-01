"""G2：raw evidence 一律脱敏后上传（design C 段，gate#348）。

跨边界测试：实际执行 workflow YAML 里该步骤的 run 脚本（打桩 $SILO_EXEC 为
记录参数并拷贝 --dir 内容的假命令），断言被上传目录的真实字节。
"""

from __future__ import annotations

import os
import stat
import subprocess
import tarfile
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"
STEP_NAME = "Archive raw primary review evidence permanently"

REPO_ID = "1326603956"
HEAD_SHA = "a" * 40
RUN_ID = "32446501755"
RUN_ATTEMPT = "1"
ARTIFACT_NAME = f"primary-review-raw-evidence-v1-{REPO_ID}-{HEAD_SHA}-{RUN_ID}-{RUN_ATTEMPT}"

SUBSTITUTIONS = {
    "${{ github.repository_id }}": REPO_ID,
    "${{ github.event.pull_request.head.sha }}": HEAD_SHA,
    "${{ github.run_id }}": RUN_ID,
    "${{ github.run_attempt }}": RUN_ATTEMPT,
}


def _step():
    steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["primary"]["steps"]
    step = next(s for s in steps if s.get("name") == STEP_NAME)
    return step


def _run_script():
    run = _step()["run"]
    for expression, replacement in SUBSTITUTIONS.items():
        run = run.replace(expression, replacement)
    return run


def _install_silo_src(cwd: Path, *, broken: bool = False):
    scripts = cwd / "_gate-silo-src" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("scrub_outbound.py", "pack_raw_evidence.py"):
        (scripts / name).write_bytes((REPO_ROOT / "scripts" / name).read_bytes())
    if broken:
        (scripts / "scrub_outbound.py").write_bytes(b"this is not valid python !!!\n")


def _install_fake_silo_exec(cwd: Path):
    """Record every invocation, keep the staged bytes, and serve them back on get.

    The archive step reads the prefix back before it deletes the host copy, so a
    double that only understands put-dir makes the step fail before any assertion.
    The readback includes the manifest object put-dir writes and the step ignores.
    """
    fake = cwd / "fake-silo-exec.sh"
    args_log = cwd / "silo-args.log"
    dest = cwd / "uploaded"
    fake.write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        f'printf \'%s\\n\' "$@" >> "{args_log}"\n'
        'printf \'\\n---\\n\' >> "' + str(args_log) + '"\n'
        'cmd="${1:-}"\n'
        'dir=""\n'
        'dest_dir=""\n'
        'while [ $# -gt 0 ]; do\n'
        '  case "$1" in\n'
        '    --dir) dir="$2"; shift 2;;\n'
        '    --dest) dest_dir="$2"; shift 2;;\n'
        '    *) shift;;\n'
        '  esac\n'
        'done\n'
        'if [ "$cmd" = "put-dir" ]; then\n'
        f'  mkdir -p "{dest}"\n'
        '  cp -a "$dir/." "' + str(dest) + '/"\n'
        '  exit 0\n'
        'fi\n'
        'if [ "$cmd" = "get" ]; then\n'
        '  mkdir -p "$dest_dir"\n'
        '  cp -a "' + str(dest) + '/." "$dest_dir/"\n'
        '  printf \'{{"schema_version":1}}\\n\' > "$dest_dir/archive-manifest-v1.json"\n'
        '  exit 0\n'
        'fi\n'
        'echo "unexpected silo command: $cmd" >&2\n'
        'exit 1\n',
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return fake, args_log, dest


def _run_archive(tmp_path: Path, files: dict[str, bytes], *, broken_scrub: bool = False):
    evidence_dir = tmp_path / "evidence"
    evidence_dir.mkdir(exist_ok=True)
    for relative, payload in files.items():
        target = evidence_dir / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(payload)
    original = {
        p.relative_to(evidence_dir).as_posix(): p.read_bytes()
        for p in evidence_dir.rglob("*") if p.is_file()
    }
    _install_silo_src(tmp_path, broken=broken_scrub)
    fake, args_log, dest = _install_fake_silo_exec(tmp_path)
    env = {
        **os.environ,
        "PATH": os.environ["PATH"],
        "PRIMARY_RAW_EVIDENCE_DIR": str(evidence_dir),
        "RUNNER_TEMP": str(tmp_path),
        "SILO_EXEC": str(fake),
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
    uploaded = {}
    if dest.exists():
        assert {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()} == {"raw-evidence.tar.gz"}
        with tarfile.open(dest / "raw-evidence.tar.gz", "r:gz") as archive:
            uploaded = {member.name: archive.extractfile(member).read() for member in archive}
    called = args_log.exists() and args_log.read_text(encoding="utf-8").strip() != ""
    after = {
        p.relative_to(evidence_dir).as_posix(): p.read_bytes()
        for p in evidence_dir.rglob("*") if p.is_file()
    } if evidence_dir.exists() else None
    return result, uploaded, called, original, after, args_log


def evidence_dir_after_success(tmp_path: Path) -> bool:
    return (tmp_path / "evidence").exists()


TOKEN_HUNK = (
    b"diff --git a/x b/x\n"
    b"@@ -10,7 +10,7 @@ token: synthetic-owner-token-abcdefghijklmnop123456\n"
    b"+added line\n"
)


def test_token_hunk_is_scrubbed_before_upload(tmp_path):
    files = {"review.diff": TOKEN_HUNK, "clean.json": b'{"ok": true}\n'}
    result, uploaded, called, original, after, _ = _run_archive(tmp_path, files)
    assert result.returncode == 0, result.stderr + result.stdout
    assert called, "scrubbed copy must reach put-dir"
    assert "raw-evidence-scrubbed categories=TOKEN files=1/2" in result.stdout
    assert set(uploaded) == {"review.diff", "clean.json"}
    assert b"[REDACTED:TOKEN]" in uploaded["review.diff"]
    assert b"synthetic-owner-token" not in uploaded["review.diff"]
    assert uploaded["clean.json"] == b'{"ok": true}\n'
    assert b"synthetic-owner-token" in original["review.diff"]
    assert not evidence_dir_after_success(tmp_path), "verified archive removes the host copy"


def test_clean_files_upload_byte_identical(tmp_path):
    files = {"a.txt": b"hello world\n", "sub/b.txt": b'{"ok": true}\n'}
    result, uploaded, called, original, after, _ = _run_archive(tmp_path, files)
    assert result.returncode == 0, result.stderr + result.stdout
    assert called
    assert "raw-evidence-scrubbed categories=none files=0/2" in result.stdout
    assert uploaded == original
    assert not evidence_dir_after_success(tmp_path), "verified archive removes the host copy"


def test_sol_scratch_clones_are_not_staged(tmp_path):
    # Match the cancelled SOL producer layout; Git itself emits the checkout and binary index.
    slug = "zlxlabs__example.repo-pr123"
    sol = f"sol-verify/{slug}"
    replay = f"{sol}/replay/{slug}"
    verifier = f"{sol}/verifier-session"
    clone_paths = (f"{sol}/origin", f"{replay}/scratch-clone", f"{verifier}/scratch-clone")
    source = tmp_path / "local-repo"
    git_env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}
    subprocess.run(["git", "init", "-q", str(source)], env=git_env, check=True)
    (source / "checkout.txt").write_bytes(b"temporary working tree\n")
    subprocess.run(["git", "add", "checkout.txt"], cwd=source, env=git_env, check=True)
    subprocess.run(
        ["git", "-c", "user.name=Fixture", "-c", "user.email=fixture@example.com",
         "commit", "-qm", "fixture"],
        cwd=source, env=git_env, check=True,
    )
    for relative in clone_paths:
        dest = tmp_path / "evidence" / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", str(source), str(dest)], env=git_env, check=True)

    diff = f"{verifier}/session-A/evidence/review-primary-sol/diff.patch"
    files = {
        diff: TOKEN_HUNK,
        f"{verifier}/session-A/audit.json": b'{"ok": true}\n',
        f"{replay}/session-A/metrics.json": b'{"seconds": 1}\n',
        f"{sol}/origin-notes/audit.json": b'{}\n',
        f"{sol}/replay/zlxlabs__other-pr123/scratch-clone/notes.txt": b"different replay\n",
        f"nested/{sol}/origin/notes.txt": b"not at evidence root\n",
        "sol-verify/notes/origin/notes.txt": b"outside a PR directory\n",
        f"{replay}/session-A/scratch-clone/notes.txt": b"different depth\n",
        "unrelated/.git/notes.txt": b"not a SOL clone\n",
    }
    result, uploaded, called, original, after, args_log = _run_archive(tmp_path, files)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "reason=non_utf8_file" not in result.stdout + result.stderr
    assert called
    assert not evidence_dir_after_success(tmp_path), "verified archive removes the host copy"
    args = args_log.read_text(encoding="utf-8").splitlines()
    staged = Path(args[args.index("--dir") + 1])
    assert staged.name == "packed" and staged.parent.parent == tmp_path
    assert staged.parent.name.startswith("primary-raw-evidence.")
    assert not staged.parent.exists(), "the shell must clean up the staging directory"
    for relative in clone_paths:
        assert original[f"{relative}/.git/index"].startswith(b"DIRC")
        assert original[f"{relative}/checkout.txt"] == b"temporary working tree\n"
    assert uploaded.pop(diff) == (
        b"diff --git a/x b/x\n"
        b"@@ -10,7 +10,7 @@ [REDACTED:TOKEN]\n"
        b"+added line\n"
    )
    assert uploaded == {path: data for path, data in files.items() if path != diff}


def test_non_utf8_file_fails_loud_without_upload(tmp_path):
    files = {"good.txt": b"hello\n", "bad.bin": b"producer bytes\n\xff\xfe"}
    result, uploaded, called, original, after, _ = _run_archive(tmp_path, files)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "reason=non_utf8_file" in result.stdout + result.stderr
    assert "GATE-ARCHIVE-DEFERRED kind=primary-raw-evidence" in result.stdout + result.stderr
    assert not called, "unscrubbed bytes must never reach SILO_EXEC"
    assert uploaded == {}
    assert after == original


def test_unloadable_scrubber_fails_loud_without_upload(tmp_path):
    files = {"a.txt": b"hello world\n"}
    result, uploaded, called, original, after, _ = _run_archive(
        tmp_path, files, broken_scrub=True
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "reason=scrub_failed" in result.stdout + result.stderr
    assert "GATE-ARCHIVE-DEFERRED kind=primary-raw-evidence" in result.stdout + result.stderr
    assert not called, "unscrubbed bytes must never reach SILO_EXEC"
    assert uploaded == {}
    assert after == original
