"""Run the real v2-tag-sync guard, monotonicity, and publish scripts."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml

from scripts.v2_tag_guard import HOLD_MARKER, UNHOLD_MARKER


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


def _commit_at(repo: Path, message: str, when: str) -> str:
    """Commit with pinned author/committer dates so ``git log`` order is fixed."""

    env = _git_env({"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when})
    _git(repo, "commit", "--allow-empty", "-m", message, env=env)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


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


def _rewrite_git(bin_dir: Path, before: str, hook: str) -> None:
    """A git on PATH that runs ``hook`` once, immediately before ``git <before>``."""

    bin_dir.mkdir()
    (bin_dir / "git").write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "real=/usr/bin/git\n"
        f'if [ "$*" = "{before}" ] && [ ! -f "$GIT_HOOK_MARK" ]; then\n'
        '  touch "$GIT_HOOK_MARK"\n'
        f"  {hook}\n"
        "fi\n"
        'exec "$real" "$@"\n',
        encoding="utf-8",
    )
    (bin_dir / "git").chmod(0o755)


PRE_PUSH_MAIN = "ls-remote --refs origin refs/heads/main"


def _run_guard(work: Path, output: Path, path: str | None = None) -> subprocess.CompletedProcess[str]:
    env = _git_env({
        "V2_TAG_SYNC_ENABLED": "true",
        "GUARD_OUTPUT": str(output),
        "RUNNER_TEMP": str(output.parent / "runner"),
        "PATH": path or os.environ["PATH"],
    })
    (output.parent / "runner").mkdir(exist_ok=True)
    return _run(_guard_script(), work, env)


def _writer_hook(script_path: Path, origin: Path, lines: list[str]) -> None:
    script_path.write_text("#!/bin/bash\nset -euo pipefail\n" + "".join(lines), encoding="utf-8")
    script_path.chmod(0o755)


def _intrude_lines(origin: Path, name: str, commit_message: str) -> list[str]:
    """Clone the bare origin and commit ``commit_message`` on main, then push."""

    return [
        "python3 - <<'PY'\n",
        "import os, subprocess\n",
        "from pathlib import Path\n",
        f"origin = Path({str(origin)!r})\n",
        f"side = origin.parent / {name!r}\n",
        "subprocess.run(['git', 'clone', '--branch', 'main', str(origin), str(side)], check=True, capture_output=True)\n",
        "env = {**os.environ, 'GIT_AUTHOR_NAME': 'test', 'GIT_AUTHOR_EMAIL': 'test@example.com',\n",
        "       'GIT_COMMITTER_NAME': 'test', 'GIT_COMMITTER_EMAIL': 'test@example.com'}\n",
        "subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=side, check=True, env=env)\n",
        "subprocess.run(['git', 'config', 'user.name', 'test'], cwd=side, check=True, env=env)\n",
        "subprocess.run(['git', 'commit', '--allow-empty', '-m', " + repr(commit_message) + "], cwd=side, check=True, capture_output=True, env=env)\n",
        "subprocess.run(['git', 'push', 'origin', 'main'], cwd=side, check=True, capture_output=True, env=env)\n",
        "PY\n",
    ]


def test_hold_landing_before_pre_push_main_check_blocks_v2_promotion(tmp_path):
    """A hold that reaches origin/main between the fetch and the pre-push
    ls-remote is re-scanned on the next attempt and blocks the move."""

    origin, work = _bare(tmp_path)
    current_sha = _git(work, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
    current_oid = _git(work, "rev-parse", "refs/tags/v2").stdout.strip()
    target = _candidate(work)
    injected = tmp_path / "inject.sh"
    _writer_hook(injected, origin, _intrude_lines(origin, "intruder", f"late {HOLD_MARKER}"))
    bin_dir = tmp_path / "bin"
    _rewrite_git(bin_dir, PRE_PUSH_MAIN, str(injected))
    env = _publish_env(tmp_path, target, current_sha, current_oid, f"{bin_dir}:{os.environ['PATH']}")
    env["GIT_HOOK_MARK"] = str(tmp_path / "marker")
    result = _run(_publish_script(), work, env)
    assert result.returncode == 0, result.stderr + result.stdout
    assert (tmp_path / "marker").is_file()
    assert _outputs(tmp_path / "publish.out").get("publish_held") == "true"
    assert _remote_v2(origin) == current_oid

    # A plain commit in that window is re-checked and still promotes.
    plain = tmp_path / "plain"
    origin2, work2 = _bare(plain)
    current2 = _git(work2, "rev-parse", "refs/tags/v2").stdout.strip()
    sha2 = _git(work2, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
    target2 = _candidate(work2)
    inject2 = plain / "inject.sh"
    _writer_hook(inject2, origin2, _intrude_lines(origin2, "plain-intruder", "ordinary follow-up"))
    bin2 = plain / "bin"
    _rewrite_git(bin2, PRE_PUSH_MAIN, str(inject2))
    env2 = _publish_env(plain, target2, sha2, current2, f"{bin2}:{os.environ['PATH']}")
    env2["GIT_HOOK_MARK"] = str(plain / "marker")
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


def test_hold_file_landing_before_pre_push_main_check_blocks_v2_promotion(tmp_path):
    origin, work = _bare(tmp_path)
    current = _git(work, "rev-parse", "refs/tags/v2").stdout.strip()
    sha = _git(work, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
    target = _candidate(work)
    injected = tmp_path / "inject-file.sh"
    _writer_hook(injected, origin, [
        "python3 - <<'PY'\n",
        "import os, subprocess\n",
        "from pathlib import Path\n",
        f"origin = Path({str(origin)!r})\n",
        "side = origin.parent / 'file-intruder'\n",
        "subprocess.run(['git', 'clone', '--branch', 'main', str(origin), str(side)], check=True, capture_output=True)\n",
        "env = {**os.environ, 'GIT_AUTHOR_NAME': 'test', 'GIT_AUTHOR_EMAIL': 'test@example.com',\n",
        "       'GIT_COMMITTER_NAME': 'test', 'GIT_COMMITTER_EMAIL': 'test@example.com'}\n",
        "subprocess.run(['git', 'config', 'user.email', 'test@example.com'], cwd=side, check=True, env=env)\n",
        "subprocess.run(['git', 'config', 'user.name', 'test'], cwd=side, check=True, env=env)\n",
        "(side / '.github').mkdir()\n",
        "(side / '.github' / 'v2-tag-sync.hold').write_text('stop\\n')\n",
        "subprocess.run(['git', 'add', '.github/v2-tag-sync.hold'], cwd=side, check=True, env=env)\n",
        "subprocess.run(['git', 'commit', '-m', 'add hold file'], cwd=side, check=True, capture_output=True, env=env)\n",
        "subprocess.run(['git', 'push', 'origin', 'main'], cwd=side, check=True, capture_output=True, env=env)\n",
        "PY\n",
    ])
    bin_dir = tmp_path / "bin"
    _rewrite_git(bin_dir, PRE_PUSH_MAIN, str(injected))
    env = _publish_env(tmp_path, target, sha, current, f"{bin_dir}:{os.environ['PATH']}")
    env["GIT_HOOK_MARK"] = str(tmp_path / "marker")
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
    guard = _run_guard(work, tmp_path / "guard.out", f"{broken}:{os.environ['PATH']}")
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

    # An unreadable --messages-file is a query failure in every environment,
    # including root: reading a directory raises IsADirectoryError.
    bad_messages = tmp_path / "messages-dir"
    bad_messages.mkdir()
    read_fail = subprocess.run(
        ["python3", str(REPO_ROOT / "scripts" / "v2_tag_guard.py"), "--enabled", "true", "--messages-file", str(bad_messages)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert read_fail.returncode == 2
    assert "query failed" in read_fail.stdout

    # A failing git log inside --git-range must fail the guard step as
    # query_failed instead of reporting a hold.
    broken_log = tmp_path / "broken-log-git"
    broken_log.mkdir()
    (broken_log / "git").write_text(
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "if [ \"${1:-}\" = log ]; then\n"
        "  echo broken-log >&2\n"
        "  exit 17\n"
        "fi\n"
        "exec /usr/bin/git \"$@\"\n",
        encoding="utf-8",
    )
    (broken_log / "git").chmod(0o755)
    log_fail = _run_guard(work, tmp_path / "log.out", f"{broken_log}:{os.environ['PATH']}")
    assert log_fail.returncode != 0, log_fail.stdout + log_fail.stderr
    combined = log_fail.stdout + log_fail.stderr
    assert "query failed" in combined
    assert "advance=false" not in combined
    assert _remote_v2(origin) == before


def test_merged_branch_hold_survives_an_earlier_main_unhold(tmp_path):
    """Date order is not causality: T1 side-branch hold, T2 main unhold,
    T3 --no-ff merge. The unhold predates the merge, so it cannot clear a
    hold that only becomes part of main at T3."""

    origin, work = _bare(tmp_path)
    current_sha = _git(work, "rev-parse", "refs/tags/v2^{commit}").stdout.strip()
    current_oid = _git(work, "rev-parse", "refs/tags/v2").stdout.strip()
    writer = tmp_path / "writer"
    _git(work, "clone", "--branch", "main", str(origin), str(writer))
    _git(writer, "config", "user.email", "test@example.com")
    _git(writer, "config", "user.name", "test")
    _git(writer, "checkout", "-b", "topic")
    hold_sha = _commit_at(writer, f"branch hold {HOLD_MARKER}", "2026-01-01T00:00:00+0000")
    _git(writer, "checkout", "main")
    unhold_sha = _commit_at(writer, f"main unhold {UNHOLD_MARKER}", "2026-01-02T00:00:00+0000")
    _git(writer, "merge", "--no-ff", "topic", "-m", "Merge topic into main")
    _git(writer, "push", "origin", "main")
    ordered = _git(
        writer, "log", "--reverse", "--format=%H", f"{current_sha}..HEAD"
    ).stdout.split()
    assert ordered[:2] == [hold_sha, unhold_sha]
    target = _git(writer, "rev-parse", "HEAD").stdout.strip()

    guard = _run_guard(work, tmp_path / "merged-guard.out")
    assert guard.returncode == 0, guard.stderr
    assert (tmp_path / "merged-guard.out").read_text(encoding="utf-8").strip() == "advance=false"

    published = _run(
        _publish_script(),
        work,
        _publish_env(tmp_path, target, current_sha, current_oid),
    )
    assert published.returncode == 0, published.stderr + published.stdout
    assert _outputs(tmp_path / "publish.out").get("publish_held") == "true"
    assert _remote_v2(origin) == current_oid

    _commit_at(writer, f"lift the breaker {UNHOLD_MARKER}", "2026-01-03T00:00:00+0000")
    _git(writer, "push", "origin", "main")
    cleared = _run_guard(work, tmp_path / "cleared-guard.out")
    assert cleared.returncode == 0, cleared.stderr
    assert (tmp_path / "cleared-guard.out").read_text(encoding="utf-8").strip() == "advance=true"

    # An unhold stacked on top of the hold inside the side branch is its
    # descendant, so merging that branch does clear the breaker.
    lineage_root = tmp_path / "same-lineage"
    origin2, work2 = _bare(lineage_root)
    writer2 = lineage_root / "writer"
    _git(work2, "clone", "--branch", "main", str(origin2), str(writer2))
    _git(writer2, "config", "user.email", "test@example.com")
    _git(writer2, "config", "user.name", "test")
    _git(writer2, "checkout", "-b", "topic")
    _commit_at(writer2, f"branch hold {HOLD_MARKER}", "2026-01-01T00:00:00+0000")
    _commit_at(writer2, f"branch lifts it {UNHOLD_MARKER}", "2026-01-02T00:00:00+0000")
    _git(writer2, "checkout", "main")
    _git(writer2, "merge", "--no-ff", "topic", "-m", "Merge topic into main")
    _git(writer2, "push", "origin", "main")
    lineage = _run_guard(work2, lineage_root / "guard.out")
    assert lineage.returncode == 0, lineage.stderr
    assert (lineage_root / "guard.out").read_text(encoding="utf-8").strip() == "advance=true"


def test_v2_tag_on_the_side_branch_still_scans_the_merged_hold(tmp_path):
    origin, work = _bare(tmp_path)
    writer = tmp_path / "writer"
    _git(work, "clone", "--branch", "main", str(origin), str(writer))
    _git(writer, "config", "user.email", "test@example.com")
    _git(writer, "config", "user.name", "test")
    _git(writer, "checkout", "-b", "topic")
    side_sha = _commit_at(writer, "side branch base", "2025-12-31T00:00:00+0000")
    _git(writer, "tag", "-f", "v2", side_sha)
    _git(writer, "push", "--force", "origin", "refs/tags/v2")
    _commit_at(writer, f"branch hold {HOLD_MARKER}", "2026-01-01T00:00:00+0000")
    _git(writer, "checkout", "main")
    _commit_at(writer, f"main unhold {UNHOLD_MARKER}", "2026-01-02T00:00:00+0000")
    _git(writer, "merge", "--no-ff", "topic", "-m", "Merge topic into main")
    _git(writer, "push", "origin", "main")
    _git(work, "fetch", "--force", "origin", "refs/tags/v2:refs/tags/v2")

    assert _git(work, "rev-parse", "refs/tags/v2^{commit}").stdout.strip() == side_sha
    guard = _run_guard(work, tmp_path / "side-guard.out")
    assert guard.returncode == 0, guard.stderr
    assert (tmp_path / "side-guard.out").read_text(encoding="utf-8").strip() == "advance=false"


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
