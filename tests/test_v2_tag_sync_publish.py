"""Run the real v2-tag-sync guard, monotonicity, and publish scripts."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml

from scripts.v2_tag_guard import HOLD_MARKER


REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "v2-tag-sync.yml"


def _load():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _step(job: str, step_id: str) -> str:
    raw = _load()
    return next(step["run"] for step in raw["jobs"][job]["steps"] if step.get("id") == step_id)


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "PYTHONPATH": str(REPO_ROOT),
    }
    if extra:
        env.update(extra)
    return env


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env=env or _git_env(),
    )


def _init(repo: Path) -> None:
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "test")


def _commit(repo: Path, message: str) -> str:
    _git(repo, "commit", "--allow-empty", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _bare(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)
    work = tmp_path / "work"
    _init(work)
    base = _commit(work, "v2 base")
    _git(work, "tag", "v2", base)
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "origin", "main")
    _git(work, "push", "origin", "refs/tags/v2")
    _git(work, "fetch", "--force", "origin", "refs/tags/v2:refs/tags/v2")
    _git(work, "fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    return origin, work


def _candidate(work: Path) -> str:
    sha = _commit(work, "canary verified candidate")
    _git(work, "push", "origin", "main")
    _git(work, "fetch", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main")
    return sha


def _outputs(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        values[key] = value
    return values


def _remote_v2(origin: Path) -> str:
    listed = subprocess.check_output(["git", "ls-remote", str(origin), "refs/tags/v2"], text=True)
    return listed.split()[0]


def _run(script: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _guard_script() -> str:
    script = _step("sync", "guard")
    start = script.index("if ! git fetch --force origin")
    body = script[start:].replace('>> "$GITHUB_OUTPUT"', "> \"$GUARD_OUTPUT\"")
    return body.replace("python3 scripts/v2_tag_guard.py", f"python3 {REPO_ROOT / 'scripts' / 'v2_tag_guard.py'}")


def _monotonicity_script() -> str:
    body = _step("sync", "monotonicity")
    body = body.replace("python3 scripts/v2_tag_promotion_evidence.py", f"python3 {REPO_ROOT / 'scripts' / 'v2_tag_promotion_evidence.py'}")
    return body.replace('>> "$GITHUB_OUTPUT"', ">> \"$MONO_OUTPUT\"")


def _publish_script() -> str:
    body = _step("publish", "move")
    body = body.replace("python3 scripts/v2_tag_guard.py", f"python3 {REPO_ROOT / 'scripts' / 'v2_tag_guard.py'}")
    body = body.replace(
        "from scripts.v2_tag_guard import verify_remote_tag",
        "import sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "from scripts.v2_tag_guard import verify_remote_tag",
    )
    return body.replace('>> "$GITHUB_OUTPUT"', ">> \"$PUBLISH_OUTPUT\"")


def _publish_env(tmp_path: Path, target: str, current_sha: str, current_tag_oid: str, path: str | None = None) -> dict[str, str]:
    runner = tmp_path / "runner"
    runner.mkdir(exist_ok=True)
    return _git_env({
        "TARGET_SHA": target,
        "CURRENT_SHA": current_sha,
        "CURRENT_TAG_OID": current_tag_oid,
        "V2_TAG_SYNC_ENABLED": "true",
        "PUBLISH_OUTPUT": str(tmp_path / "publish.out"),
        "RUNNER_TEMP": str(runner),
        "PATH": path or os.environ["PATH"],
    })


def _rewrite_git(bin_dir: Path, before_push: str) -> None:
    """A git on PATH that runs ``before_push`` once, immediately before push."""

    bin_dir.mkdir()
    (bin_dir / "git").write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "real=/usr/bin/git\n"
        "if [ \"${1:-}\" = push ] && [ ! -f \"$GIT_PUSH_MARK\" ]; then\n"
        "  touch \"$GIT_PUSH_MARK\"\n"
        f"  {before_push}\n"
        "fi\n"
        "exec \"$real\" \"$@\"\n",
        encoding="utf-8",
    )
    (bin_dir / "git").chmod(0o755)


def test_hold_between_fetch_and_push_blocks_v2_promotion(tmp_path):
    origin, work = _bare(tmp_path)
    current_sha = _git(work, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
    current_oid = _git(work, "rev-parse", "refs/tags/v2").stdout.strip()
    target = _candidate(work)
    marker = tmp_path / "pushed"
    injected = tmp_path / "inject.sh"
    injected.write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "python3 - <<'PY'\n"
        "import os, subprocess\n"
        "from pathlib import Path\n"
        f"origin = Path({str(origin)!r})\n"
        "side = origin.parent / 'intruder'\n"
        "subprocess.run(['git', 'clone', '--branch', 'main', str(origin), str(side)], check=True, capture_output=True)\n"
        "env = {**os.environ, 'GIT_AUTHOR_NAME': 'test', 'GIT_AUTHOR_EMAIL': 'test@example.com',\n"
        "       'GIT_COMMITTER_NAME': 'test', 'GIT_COMMITTER_EMAIL': 'test@example.com'}\n"
        "subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=side, check=True, env=env)\n"
        "subprocess.run(['git', 'config', 'user.name', 'test'], cwd=side, check=True, env=env)\n"
        f"subprocess.run(['git', 'commit', '--allow-empty', '-m', 'late {HOLD_MARKER}'], cwd=side, check=True, capture_output=True, env=env)\n"
        "subprocess.run(['git', 'push', 'origin', 'main'], cwd=side, check=True, capture_output=True, env=env)\n"
        "PY\n",
        encoding="utf-8",
    )
    injected.chmod(0o755)
    bin_dir = tmp_path / "bin"
    _rewrite_git(bin_dir, str(injected))
    env = _publish_env(tmp_path, target, current_sha, current_oid, f"{bin_dir}:{os.environ['PATH']}")
    env["GIT_PUSH_MARK"] = str(marker)
    result = _run(_publish_script(), work, env)
    assert result.returncode == 0, result.stderr + result.stdout
    assert marker.is_file()
    assert _outputs(tmp_path / "publish.out").get("publish_held") == "true"
    assert _remote_v2(origin) == current_oid

    # A plain commit between fetch and push is rechecked and still promotes.
    plain = tmp_path / "plain"
    origin2, work2 = _bare(plain)
    current2 = _git(work2, "rev-parse", "refs/tags/v2").stdout.strip()
    sha2 = _git(work2, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
    target2 = _candidate(work2)
    marker2 = plain / "pushed"
    inject2 = plain / "inject.sh"
    inject2.write_text(
        "#!/bin/bash\nset -euo pipefail\n"
        "python3 - <<'PY'\n"
        "import os, subprocess\n"
        "from pathlib import Path\n"
        f"origin = Path({str(origin2)!r})\n"
        "side = origin.parent / 'plain-intruder'\n"
        "subprocess.run(['git', 'clone', '--branch', 'main', str(origin), str(side)], check=True, capture_output=True)\n"
        "env = {**os.environ, 'GIT_AUTHOR_NAME': 'test', 'GIT_AUTHOR_EMAIL': 'test@example.com',\n"
        "       'GIT_COMMITTER_NAME': 'test', 'GIT_COMMITTER_EMAIL': 'test@example.com'}\n"
        "subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=side, check=True, env=env)\n"
        "subprocess.run(['git', 'config', 'user.name', 'test'], cwd=side, check=True, env=env)\n"
        "subprocess.run(['git', 'commit', '--allow-empty', '-m', 'ordinary follow-up'], cwd=side, check=True, capture_output=True, env=env)\n"
        "subprocess.run(['git', 'push', 'origin', 'main'], cwd=side, check=True, capture_output=True, env=env)\n"
        "PY\n",
        encoding="utf-8",
    )
    inject2.chmod(0o755)
    bin2 = plain / "bin"
    _rewrite_git(bin2, str(inject2))
    env2 = _publish_env(plain, target2, sha2, current2, f"{bin2}:{os.environ['PATH']}")
    env2["GIT_PUSH_MARK"] = str(marker2)
    env2["PUBLISH_OUTPUT"] = str(plain / "publish.out")
    promoted = _run(_publish_script(), work2, env2)
    assert promoted.returncode == 0, promoted.stderr + promoted.stdout
    assert _outputs(plain / "publish.out").get("publish_held") == "false"
    assert _remote_v2(origin2) == target2

    # No concurrent writer: the first push moves v2.
    quiet = tmp_path / "quiet"
    origin3, work3 = _bare(quiet)
    oid3 = _git(work3, "rev-parse", "refs/tags/v2").stdout.strip()
    sha3 = _git(work3, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
    target3 = _candidate(work3)
    env3 = _publish_env(quiet, target3, sha3, oid3)
    env3["PUBLISH_OUTPUT"] = str(quiet / "publish.out")
    direct = _run(_publish_script(), work3, env3)
    assert direct.returncode == 0, direct.stderr + direct.stdout
    assert _outputs(quiet / "publish.out").get("publish_held") == "false"
    assert _remote_v2(origin3) == target3


def test_hold_file_between_fetch_and_push_blocks_v2_promotion(tmp_path):
    origin, work = _bare(tmp_path)
    current = _git(work, "rev-parse", "refs/tags/v2").stdout.strip()
    sha = _git(work, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
    target = _candidate(work)
    injected = tmp_path / "inject-file.sh"
    injected.write_text(
        "#!/bin/bash\nset -euo pipefail\n"
        "python3 - <<'PY'\n"
        "import os, subprocess\n"
        "from pathlib import Path\n"
        f"origin = Path({str(origin)!r})\n"
        "side = origin.parent / 'file-intruder'\n"
        "subprocess.run(['git', 'clone', '--branch', 'main', str(origin), str(side)], check=True, capture_output=True)\n"
        "env = {**os.environ, 'GIT_AUTHOR_NAME': 'test', 'GIT_AUTHOR_EMAIL': 'test@example.com',\n"
        "       'GIT_COMMITTER_NAME': 'test', 'GIT_COMMITTER_EMAIL': 'test@example.com'}\n"
        "subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=side, check=True, env=env)\n"
        "subprocess.run(['git', 'config', 'user.name', 'test'], cwd=side, check=True, env=env)\n"
        "(side / '.github').mkdir()\n"
        "(side / '.github' / 'v2-tag-sync.hold').write_text('stop\\n')\n"
        "subprocess.run(['git', 'add', '.github/v2-tag-sync.hold'], cwd=side, check=True, env=env)\n"
        "subprocess.run(['git', 'commit', '-m', 'add hold file'], cwd=side, check=True, capture_output=True, env=env)\n"
        "subprocess.run(['git', 'push', 'origin', 'main'], cwd=side, check=True, capture_output=True, env=env)\n"
        "PY\n",
        encoding="utf-8",
    )
    injected.chmod(0o755)
    bin_dir = tmp_path / "bin"
    _rewrite_git(bin_dir, str(injected))
    env = _publish_env(tmp_path, target, sha, current, f"{bin_dir}:{os.environ['PATH']}")
    env["GIT_PUSH_MARK"] = str(tmp_path / "mark")
    result = _run(_publish_script(), work, env)
    assert result.returncode == 0, result.stderr + result.stdout
    assert _outputs(tmp_path / "publish.out").get("publish_held") == "true"
    assert _remote_v2(origin) == current


def test_hold_query_error_fails_closed_in_sync_and_publish(tmp_path):
    origin, work = _bare(tmp_path)
    side = tmp_path / "held-main"
    _git(work, "clone", "--branch", "main", str(origin), str(side))
    hold = side / ".github"
    hold.mkdir()
    (hold / "v2-tag-sync.hold").write_text("stop\n", encoding="utf-8")
    _git(side, "add", ".github/v2-tag-sync.hold")
    _commit(side, "hold file is present")
    _git(side, "push", "origin", "main")
    before = _remote_v2(origin)
    broken = tmp_path / "broken-git"
    broken.mkdir()
    (broken / "git").write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "if [ \"${1:-}\" = cat-file ] || [ \"${1:-}\" = ls-tree ]; then\n"
        "  echo broken-object-read >&2\n"
        "  exit 17\n"
        "fi\n"
        "exec /usr/bin/git \"$@\"\n",
        encoding="utf-8",
    )
    (broken / "git").chmod(0o755)
    runner = tmp_path / "runner"
    runner.mkdir()
    guard = _run(
        _guard_script(),
        work,
        _git_env({
            "V2_TAG_SYNC_ENABLED": "true",
            "GUARD_OUTPUT": str(tmp_path / "guard.out"),
            "RUNNER_TEMP": str(runner),
            "PATH": f"{broken}:{os.environ['PATH']}",
        }),
    )
    assert guard.returncode != 0
    assert "could not read origin/main tree" in guard.stdout + guard.stderr
    assert not (tmp_path / "guard.out").exists()
    sha = _git(work, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
    publish = _run(
        _publish_script(),
        work,
        _publish_env(tmp_path, _git(work, "rev-parse", "HEAD").stdout.strip(), sha, before, f"{broken}:{os.environ['PATH']}"),
    )
    assert publish.returncode != 0
    assert "publish_held=true" not in (tmp_path / "publish.out").read_text(encoding="utf-8") if (tmp_path / "publish.out").exists() else True
    assert _remote_v2(origin) == before

    unreadable = tmp_path / "unreadable-messages"
    unreadable.write_bytes(b"held\n")
    unreadable.chmod(0)
    read_fail = subprocess.run(
        ["python3", str(REPO_ROOT / "scripts" / "v2_tag_guard.py"), "--enabled", "true", "--messages-file", str(unreadable)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert read_fail.returncode == 2
    assert "query failed" in read_fail.stdout
    denied = tmp_path / "runner" / "denied"
    denied.mkdir()
    script = _guard_script().replace(
        'git log --reverse -z --format=%B "refs/tags/v2^{commit}..refs/remotes/origin/main" > "${messages_file}"',
        f"rm -f \"${{messages_file}}\"\n          ln -s {denied} \"${{messages_file}}\"",
    )
    denied_run = _run(
        script,
        work,
        _git_env({
            "V2_TAG_SYNC_ENABLED": "true",
            "GUARD_OUTPUT": str(tmp_path / "denied.out"),
            "RUNNER_TEMP": str(tmp_path / "runner"),
        }),
    )
    assert denied_run.returncode != 0, denied_run.stdout + denied_run.stderr
    combined = denied_run.stdout + denied_run.stderr
    assert "query failed" in combined
    assert "advance=false" not in combined
    assert _remote_v2(origin) == before


def test_lightweight_and_annotated_v2_tag_lease(tmp_path):
    for kind in ("lightweight", "annotated"):
        root = tmp_path / kind
        origin, work = _bare(root)
        if kind == "annotated":
            _git(work, "tag", "-d", "v2")
            _git(work, "tag", "-a", "v2", "-m", "annotated v2", "HEAD")
            _git(work, "push", "--force", "origin", "refs/tags/v2")
            _git(work, "fetch", "--force", "origin", "refs/tags/v2:refs/tags/v2")
        mono = root / "mono.out"
        target = _candidate(work)
        peeled = _git(work, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
        tag_oid = _git(work, "rev-parse", "refs/tags/v2").stdout.strip()
        if kind == "annotated":
            assert tag_oid != peeled
        else:
            assert tag_oid == peeled
        ran = _run(
            _monotonicity_script(),
            work,
            _git_env({"TARGET_SHA": target, "MONO_OUTPUT": str(mono)}),
        )
        assert ran.returncode == 0, ran.stderr
        recorded = _outputs(mono)
        assert recorded["current_sha"] == peeled
        assert recorded["current_tag_oid"] == tag_oid
        assert recorded["move"] == "true"
        published = _run(
            _publish_script(),
            work,
            _publish_env(root, target, recorded["current_sha"], recorded["current_tag_oid"]),
        )
        assert published.returncode == 0, published.stderr + published.stdout
        assert _remote_v2(origin) == target

    # A concurrent move of either tag shape keeps the intruder's value.
    for kind in ("lightweight", "annotated"):
        root = tmp_path / f"raced-{kind}"
        origin, work = _bare(root)
        if kind == "annotated":
            _git(work, "tag", "-d", "v2")
            _git(work, "tag", "-a", "v2", "-m", "annotated v2", "HEAD")
            _git(work, "push", "--force", "origin", "refs/tags/v2")
            _git(work, "fetch", "--force", "origin", "refs/tags/v2:refs/tags/v2")
        peeled = _git(work, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
        tag_oid = _git(work, "rev-parse", "refs/tags/v2").stdout.strip()
        target = _candidate(work)
        other = root / "other"
        _git(work, "clone", str(origin), str(other))
        _commit(other, "intruder")
        if kind == "annotated":
            _git(other, "tag", "-f", "-a", "v2", "-m", "moved annotated", "HEAD")
        else:
            _git(other, "tag", "-f", "v2", "HEAD")
        _git(other, "push", "--force", "origin", "refs/tags/v2")
        intruder = _git(other, "rev-parse", "refs/tags/v2").stdout.strip()
        assert intruder != tag_oid
        raced = _run(
            _publish_script(),
            work,
            _publish_env(root, target, peeled, tag_oid),
        )
        assert raced.returncode != 0
        assert _remote_v2(origin) == intruder
