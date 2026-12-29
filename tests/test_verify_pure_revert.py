"""Deterministic tests for scripts/verify_pure_revert.py and its gate-v2 wiring.

Every git scenario runs against a real temporary `git init` repository (git is
never mocked). Cross-boundary checks execute the script (and the workflow
step's verbatim `run:` body) as real subprocesses and assert the exact lines
written to a temporary `GITHUB_OUTPUT` file.
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml


REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "scripts" / "verify_pure_revert.py"
REAL_GIT = shutil.which("git") or "git"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"
REVIEW_EXPECTED_OUTPUT_EXPR = (
    "${{ (steps.classify.outputs.review_expected == 'false' || "
    "steps.classify-pure-revert.outputs.pure_revert == 'true') && 'false' || 'true' }}"
)


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.pop("GH_TOKEN", None)
    env.pop("GITHUB_TOKEN", None)
    env.pop("GITHUB_OUTPUT", None)
    return env


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args],
        cwd=str(repo),
        env=_env(),
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=30,
    )
    if check and proc.returncode != 0:
        raise AssertionError(f"git {args} failed: {proc.stdout}\n{proc.stderr}")
    return proc


def _init_repo(tmp_path: Path, name: str = "origin") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True)
    _git(repo, "init", "--quiet", "-b", "main")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "test@example.com")
    _write_commit(repo, {"app.py": "print('v1')\n", "README.md": "demo\n"}, "initial commit")
    return repo


def _write_commit(repo: Path, files: dict[str, str], message: str) -> str:
    for rel, content in files.items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    _git(repo, "add", "--all")
    _git(repo, "commit", "--quiet", "-m", message)
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _head(repo: Path) -> str:
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _checkout_new_branch(repo: Path, branch: str, start: str) -> None:
    _git(repo, "checkout", "--quiet", "-b", branch, start)


def _make_revert_branch(
    repo: Path, culprit_sha: str, branch: str = "revert/culprit", start: str | None = None
) -> str:
    _checkout_new_branch(repo, branch, start or _head(repo))
    _git(repo, "revert", "--no-edit", culprit_sha)
    return _head(repo)


def _run_script(
    tmp_path: Path,
    repo: Path | str | None,
    base_sha: str,
    head_sha: str,
    *,
    subcommand: str = "verify",
    extra_args: list[str] | None = None,
    env_extra: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    out_file = tmp_path / "github_output.txt"
    out_file.write_text("", encoding="utf-8")
    argv = [sys.executable, str(SCRIPT)]
    if subcommand == "verify":
        argv += ["verify", "--repo-dir", str(repo)]
    else:
        argv += [subcommand]
    argv += [
        f"--base-sha={base_sha}",
        f"--head-sha={head_sha}",
        "--github-output",
        str(out_file),
    ]
    if extra_args:
        argv += extra_args
    env = _env()
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        argv,
        cwd=str(REPO_ROOT),
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
        check=False,
    )
    outputs: dict[str, str] = {}
    for line in out_file.read_text(encoding="utf-8").splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            outputs[key] = value  # GitHub Actions: last write wins
    return proc, outputs


def _parse_github_output(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            result[key] = value
    return result


def test_squash_pure_revert_verified_and_writes_github_output(tmp_path):
    repo = _init_repo(tmp_path)
    culprit = _write_commit(
        repo,
        {"app.py": "print('bad')\n", "tests/test_feature.py": "def test_x():\n    assert False\n"},
        "Add feature with regression test",
    )
    head = _make_revert_branch(repo, culprit)
    base = _head(repo)

    proc, outputs = _run_script(tmp_path, repo, base, head)
    assert proc.returncode == 0, proc.stderr
    assert outputs == {"pure_revert": "true"}
    assert proc.stdout.splitlines()[-1] == "pure_revert=true"
    assert "PURE-REVERT-VERIFIED" in proc.stderr

    # Also verify the default (no explicit subcommand) invocation form.
    out2 = tmp_path / "out2.txt"
    default_proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--repo-dir",
            str(repo),
            "--base-sha",
            base,
            "--head-sha",
            head,
            "--github-output",
            str(out2),
        ],
        env=_env(),
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert default_proc.returncode == 0
    assert _parse_github_output(out2.read_text(encoding="utf-8")) == {"pure_revert": "true"}


def test_revert_merge_commit_with_m1_verified(tmp_path):
    repo = _init_repo(tmp_path)
    _checkout_new_branch(repo, "feature", _head(repo))
    _write_commit(repo, {"feature.py": "FEATURE = 1\n"}, "feature commit")
    _git(repo, "checkout", "--quiet", "main")
    _git(repo, "merge", "--no-ff", "--no-edit", "feature")
    merge_sha = _head(repo)
    # Advance mainline after the merge so parent_sha != merge_sha.
    _write_commit(repo, {"unrelated.txt": "after merge\n"}, "unrelated main commit")

    _checkout_new_branch(repo, "revert/m1", _head(repo))
    _git(repo, "revert", "-m", "1", "--no-edit", merge_sha)
    head = _head(repo)
    base = _git(repo, "rev-parse", "main").stdout.strip()

    proc, outputs = _run_script(tmp_path, repo, base, head, subcommand="verify")
    assert proc.returncode == 0, proc.stderr
    assert outputs == {"pure_revert": "true"}


def test_base_sha_advanced_past_branch_point_verified(tmp_path):
    repo = _init_repo(tmp_path)
    culprit = _write_commit(repo, {"v.txt": "bad\n"}, "culprit change")
    branch_point = _head(repo)
    head = _make_revert_branch(repo, culprit, start=branch_point)
    _git(repo, "checkout", "--quiet", "main")
    _write_commit(repo, {"a.txt": "a\n"}, "later main commit 1")
    base = _write_commit(repo, {"b.txt": "b\n"}, "later main commit 2")
    assert branch_point != base

    proc, outputs = _run_script(tmp_path, repo, base, head)
    assert proc.returncode == 0, proc.stderr
    assert outputs == {"pure_revert": "true"}


def test_duplicate_same_reverts_trailer_deduped_but_distinct_rejected(tmp_path):
    repo = _init_repo(tmp_path)
    culprit = _write_commit(repo, {"v.txt": "bad\n"}, "culprit")
    base = _head(repo)

    # Same SHA twice (one with trailing period) dedupes to 1 -> pure revert.
    _checkout_new_branch(repo, "revert/dedupe", base)
    _git(repo, "revert", "--no-commit", culprit)
    head = _write_commit(
        repo,
        {},
        f"Revert culprit\n\nThis reverts commit {culprit}.\nThis reverts commit {culprit}\n",
    )
    _, outputs = _run_script(tmp_path, repo, base, head)
    assert outputs == {"pure_revert": "true"}

    other_culprit = "1" * 40
    _checkout_new_branch(repo, "revert/two-distinct", base)
    _git(repo, "revert", "--no-commit", culprit)
    two_head = _write_commit(
        repo,
        {},
        f"Revert\n\nThis reverts commit {culprit}.\nThis reverts commit {other_culprit}\n",
    )
    proc2, outputs2 = _run_script(tmp_path, repo, base, two_head)
    assert outputs2 == {"pure_revert": "false"}
    assert "PURE-REVERT-VERIFY-FAILED" in proc2.stderr


def test_extra_modification_amended_into_revert_rejected(tmp_path):
    repo = _init_repo(tmp_path)
    culprit = _write_commit(repo, {"v.txt": "bad\n"}, "culprit")
    base = _head(repo)
    head = _make_revert_branch(repo, culprit)
    # Amend a single-character extra change into the revert commit itself so it
    # stays a single-parent commit with the original trailer and parent.
    (repo / "v.txt").write_text("v\n", encoding="utf-8")
    _git(repo, "add", "v.txt")
    _git(repo, "commit", "--amend", "--no-edit")
    dirty_head = _head(repo)
    assert dirty_head != head

    proc, outputs = _run_script(tmp_path, repo, base, dirty_head)
    assert outputs == {"pure_revert": "false"}
    assert "PURE-REVERT-VERIFY-FAILED" in proc.stderr
    assert "extra modifications" in proc.stderr


def test_multi_commit_branch_rejected(tmp_path):
    repo = _init_repo(tmp_path)
    culprit = _write_commit(repo, {"v.txt": "bad\n"}, "culprit")
    base = _head(repo)
    branch_start = base
    _checkout_new_branch(repo, "revert/multi", branch_start)
    _write_commit(repo, {"sneaky.txt": "not reviewed on main\n"}, "extra branch commit")
    _git(repo, "revert", "--no-edit", culprit)
    multi_head = _head(repo)

    _, outputs = _run_script(tmp_path, repo, base, multi_head)
    assert outputs == {"pure_revert": "false"}


@pytest.mark.parametrize("mode", ["no_trailer", "non_ancestor_culprit", "merge_commit_head"])
def test_fake_revert_rejected(tmp_path, mode):
    repo = _init_repo(tmp_path)
    culprit = _write_commit(repo, {"v.txt": "bad\n"}, "culprit")
    base = _head(repo)

    if mode == "no_trailer":
        _checkout_new_branch(repo, "revert/manual", base)
        (repo / "v.txt").write_text("1\n", encoding="utf-8")
        fake_head = _write_commit(repo, {}, "Rollback manually without trailer")
    elif mode == "non_ancestor_culprit":
        # A commit living only on a side branch is NOT an ancestor of main/parent.
        _checkout_new_branch(repo, "side", base)
        side_sha = _write_commit(repo, {"side.txt": "side\n"}, "side branch commit")
        _git(repo, "checkout", "--quiet", "main")
        _checkout_new_branch(repo, "revert/fake-sha", base)
        (repo / "v.txt").write_text("1\n", encoding="utf-8")
        fake_head = _write_commit(
            repo, {}, f"Revert\n\nThis reverts commit {side_sha}.\n"
        )
    else:
        # Head itself is a merge commit (2 parents) even if tree matches.
        _checkout_new_branch(repo, "side2", base)
        _write_commit(repo, {"side.txt": "side\n"}, "side2 commit")
        _git(repo, "checkout", "--quiet", "main")
        _git(repo, "merge", "--no-ff", "--no-edit", "side2")
        fake_head = _head(repo)

    _, outputs = _run_script(tmp_path, repo, base, fake_head)
    assert outputs == {"pure_revert": "false"}


@pytest.mark.parametrize(
    "bad_sha",
    ["not-a-sha", "", "a" * 39, "g" * 40, "A" * 41, "--all"],
)
def test_invalid_sha_fail_closed(tmp_path, bad_sha):
    repo = _init_repo(tmp_path)
    base = _head(repo)
    proc, outputs = _run_script(tmp_path, repo, bad_sha, base)
    assert outputs == {"pure_revert": "false"}
    assert proc.stdout.splitlines()[-1] == "pure_revert=false"
    assert "PURE-REVERT-VERIFY-FAILED" in proc.stderr

    proc_head, outputs_head = _run_script(tmp_path, repo, base, bad_sha)
    assert outputs_head == {"pure_revert": "false"}
    assert "PURE-REVERT-VERIFY-FAILED" in proc_head.stderr


def test_missing_objects_root_culprit_and_non_repo_fail_closed(tmp_path):
    repo = _init_repo(tmp_path)
    base = _head(repo)
    root_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    # Valid-format but absent commit SHA.
    _, missing_out = _run_script(tmp_path, repo, base, "f" * 40)
    assert missing_out == {"pure_revert": "false"}

    # Non-git directory.
    plain_dir = tmp_path / "not-a-repo"
    plain_dir.mkdir()
    _, not_repo_out = _run_script(tmp_path, plain_dir, base, base)
    assert not_repo_out == {"pure_revert": "false"}

    # Culprit is the root commit (<culprit>^1 does not exist).
    _checkout_new_branch(repo, "revert/root", base)
    (repo / "README.md").unlink()
    fake_head = _write_commit(
        repo, {}, f"Revert root\n\nThis reverts commit {root_sha}.\n"
    )
    _, root_out = _run_script(tmp_path, repo, base, fake_head)
    assert root_out == {"pure_revert": "false"}


def test_merge_commit_culprit_without_m1_rejected(tmp_path):
    """Plain `git revert` on a merge commit fails / cannot masquerade as -m 1."""
    repo = _init_repo(tmp_path)
    _checkout_new_branch(repo, "feature", _head(repo))
    _write_commit(repo, {"feature.py": "1\n"}, "feature")
    _git(repo, "checkout", "--quiet", "main")
    _git(repo, "merge", "--no-ff", "--no-edit", "feature")
    merge_sha = _head(repo)
    base = _head(repo)

    # Simulate a hand-crafted tree that is NOT the -m 1 revert result: e.g.
    # checking out the pre-merge tree (which equals reverting merge with -m 1? No:
    # checkout -m 1 tree IS revert -m 1; instead drop ONLY the added file while
    # keeping other edits) — simplest wrong tree is reverting feature^1 diff.
    _checkout_new_branch(repo, "revert/wrong", base)
    _write_commit(repo, {"feature.py": "2\n"}, "tweak on branch")
    _git(repo, "revert", "--no-edit", _head(repo))  # reverts tweak, leaves feature.py
    # Rewrite message to claim reverting merge_sha while tree still has feature.py.
    _git(repo, "commit", "--amend", "-m", f"Revert merge\n\nThis reverts commit {merge_sha}.\n")
    wrong_head = _head(repo)
    _, outputs = _run_script(tmp_path, repo, base, wrong_head)
    assert outputs == {"pure_revert": "false"}


def test_fetch_and_verify_remote_success_and_fail_closed(tmp_path):
    origin = _init_repo(tmp_path, "remote-origin")
    culprit = _write_commit(origin, {"app.py": "bad\n"}, "culprit")
    head = _make_revert_branch(origin, culprit)
    base = _head(origin)
    # Bare mirror serves file:// fetches cleanly.
    bare = tmp_path / "remote.git"
    _git(tmp_path, "clone", "--quiet", "--bare", str(origin), str(bare))

    remote_url = bare.as_uri()
    proc, outputs = _run_script(
        tmp_path,
        None,
        base,
        head,
        subcommand="fetch-and-verify",
        extra_args=["--remote-url", remote_url, "--depth", "50"],
    )
    assert proc.returncode == 0, proc.stderr
    assert outputs == {"pure_revert": "true"}

    # Unreachable remote URL fails closed to false and never leaks token.
    secret = "super-secret-token-value"
    fail_proc, fail_out = _run_script(
        tmp_path,
        None,
        base,
        head,
        subcommand="fetch-and-verify",
        extra_args=[
            "--remote-url",
            "file:///nonexistent-pure-revert-remote.git",
            "--fetch-timeout",
            "5",
        ],
        env_extra={"GH_TOKEN": secret},
    )
    assert fail_out == {"pure_revert": "false"}
    assert "PURE-REVERT-VERIFY-FAILED" in fail_proc.stderr
    assert secret not in fail_proc.stderr
    assert secret not in fail_proc.stdout


def _load_classify_steps() -> list[dict]:
    raw = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return raw["jobs"]["classify_pr_paths"]["steps"]


def test_workflow_classify_pure_revert_structure_and_expressions():
    raw = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    job = raw["jobs"]["classify_pr_paths"]
    assert job["outputs"]["review_expected"] == REVIEW_EXPECTED_OUTPUT_EXPR

    steps = job["steps"]
    ids = [s.get("id") for s in steps]
    assert ids.index("classify") < ids.index("classify-pure-revert") < ids.index("classify-declared")

    step = next(s for s in steps if s.get("id") == "classify-pure-revert")
    assert "uses" not in step
    cond = step["if"]
    for atom in (
        "steps.classify.outputs.review_expected != 'false'",
        "github.event_name == 'pull_request'",
        "github.event.pull_request.head.repo.full_name == github.repository",
        "startsWith(github.event.pull_request.head.ref, 'revert/')",
    ):
        assert atom in cond, f"missing prefilter atom: {atom}"
    assert "timeout -k 5s --foreground 45s" in step["run"]
    assert "_gate-classify-src/scripts/verify_pure_revert.py" in step["run"]
    assert "verify_pure_revert.py" in step["run"]
    assert "pure_revert=false" in step["run"]

    declared = next(s for s in steps if s.get("id") == "classify-declared")
    assert "steps.classify-pure-revert.outputs.pure_revert != 'true'" in declared["if"]

    # Existing downstream review_expected consumers stay byte-identical.
    primary = raw["jobs"]["primary"]
    assert "needs.classify_pr_paths.outputs.review_expected != 'false'" in primary["if"]

    # Mapping truth table for the GHA `cond && 'false' || 'true'` expression:
    # 'false' is a truthy non-empty string in GHA, so `true && 'false' || 'true'`
    # evaluates to 'false'. Simulate GHA truthiness explicitly.
    def gha_or(a: object, b: object) -> object:
        return a if a else b

    def gha_and(a: object, b: object) -> object:
        return b if a else a

    def gha_truthy(v: object) -> bool:
        return bool(v)  # non-empty strings (incl. 'false') are truthy; ''/False falsy

    for classify_val, pure_val, expected in (
        ("true", "true", "false"),
        ("true", "false", "true"),
        ("true", "", "true"),
        ("false", "false", "false"),
        ("false", "true", "false"),
    ):
        cond_val = (classify_val == "false") or (pure_val == "true")
        left = gha_and(cond_val, "false")
        result = gha_or(left, "true") if gha_truthy(left) else "true"
        assert result == expected


def test_workflow_classify_pure_revert_step_run_cross_boundary(tmp_path):
    """Run the step's real `run:` block against a real remote and GITHUB_OUTPUT."""
    step = next(s for s in _load_classify_steps() if s.get("id") == "classify-pure-revert")
    run_body = step["run"]

    origin = _init_repo(tmp_path, "pr-origin")
    culprit = _write_commit(origin, {"app.py": "bad\n"}, "culprit")
    good_head = _make_revert_branch(origin, culprit, "revert/good")
    base = _git(origin, "rev-parse", "main").stdout.strip()

    # Dirty branch (extra char) on a second branch for the negative case.
    _checkout_new_branch(origin, "revert/dirty", base)
    _git(origin, "revert", "--no-edit", culprit)
    (origin / "app.py").write_text("dirty\n", encoding="utf-8")
    _git(origin, "add", "app.py")
    _git(origin, "commit", "--quiet", "--amend", "--no-edit")
    dirty_head = _head(origin)

    work = tmp_path / "workspace"
    script_dest = work / "_gate-classify-src" / "scripts" / "verify_pure_revert.py"
    script_dest.parent.mkdir(parents=True)
    shutil.copyfile(SCRIPT, script_dest)
    shutil.copyfile(SCRIPT.with_name("gate_source.py"), script_dest.with_name("gate_source.py"))

    def run_step(head_sha: str, label: str, script_text: str | None = None) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
        if script_text is not None:
            script_dest.write_text(script_text, encoding="utf-8")
        else:
            shutil.copyfile(SCRIPT, script_dest)
        out_file = tmp_path / f"gh_out_{label}.txt"
        out_file.write_text("", encoding="utf-8")
        env = _env()
        env.update(
            {
                "GITHUB_OUTPUT": str(out_file),
                "REMOTE_URL": origin.as_uri(),
                "BASE_SHA": base,
                "HEAD_SHA": head_sha,
                "GH_TOKEN": "",
            }
        )
        proc = subprocess.run(
            ["bash", "-c", run_body],
            cwd=str(work),
            env=env,
            text=True,
            capture_output=True,
            timeout=60,
            check=False,
        )
        return proc, _parse_github_output(out_file.read_text(encoding="utf-8"))

    ok_proc, ok_out = run_step(good_head, "good")
    assert ok_proc.returncode == 0, ok_proc.stderr
    assert ok_out == {"pure_revert": "true"}

    bad_proc, bad_out = run_step(dirty_head, "dirty")
    assert bad_proc.returncode == 0, bad_proc.stderr
    assert bad_out == {"pure_revert": "false"}

    # Step wrapper stays fail-closed (rc=0, pure_revert=false) even if the
    # verifier crashes without writing anything to its output file.
    crash_proc, crash_out = run_step(
        good_head, "crash", script_text="import sys\nsys.exit(3)\n"
    )
    assert crash_proc.returncode == 0, crash_proc.stderr
    assert crash_out == {"pure_revert": "false"}


@pytest.mark.parametrize("protected_path", ["retro/acceptance-log.jsonl", "retro"])
def test_protected_ledger_retro_paths_rejected(tmp_path, protected_path):
    """Finding correctness_pure_revert_protected_ledger: retro/ never exempt."""
    repo = _init_repo(tmp_path)
    _write_commit(repo, {protected_path: "base ledger line\n"}, f"add {protected_path}")
    culprit = _write_commit(
        repo,
        {protected_path: "culprit ledger append\n"},
        f"append ledger {protected_path}",
    )
    base = _head(repo)
    head = _make_revert_branch(repo, culprit)

    proc, outputs = _run_script(tmp_path, repo, base, head)
    assert proc.returncode == 0, proc.stderr
    assert outputs == {"pure_revert": "false"}
    assert "PURE-REVERT-VERIFY-FAILED reason=protected_ledger_path" in proc.stderr


def test_near_miss_ledger_prefix_not_overblocked(tmp_path):
    """Control: paths like retro-notes.md are not the protected retro/ ledger."""
    repo = _init_repo(tmp_path)
    _write_commit(repo, {"retro-notes.md": "v1\n"}, "add retro notes doc")
    culprit = _write_commit(repo, {"retro-notes.md": "v2\n"}, "edit retro notes doc")
    base = _head(repo)
    head = _make_revert_branch(repo, culprit)
    _, outputs = _run_script(tmp_path, repo, base, head)
    assert outputs == {"pure_revert": "true"}


def test_side_branch_culprit_not_on_base_first_parent_rejected(tmp_path):
    """Finding correctness_culprit_not_on_base_first_parent.

    `parent_sha` (P) is a general ancestor of `base_sha` (merge M) and `culprit`
    (C) is on P's first-parent chain, yet neither lies on base's first-parent
    chain because both came in via the merged side branch `topic`.
    """
    repo = _init_repo(tmp_path)
    trunk = _head(repo)
    _checkout_new_branch(repo, "topic", trunk)
    culprit = _write_commit(repo, {"topic.txt": "bad side content\n"}, "side culprit C")
    point = _write_commit(repo, {"topic_extra.txt": "extra on topic\n"}, "side tip P")
    _git(repo, "checkout", "--quiet", "main")
    _git(repo, "merge", "--no-ff", "--no-edit", "topic")
    base = _head(repo)
    base_first_parent = _git(repo, "rev-list", "--first-parent", base).stdout.split()
    assert culprit not in base_first_parent
    assert point not in base_first_parent

    # Revert C starting from side-branch tip P (general ancestor of base).
    branch_head = _make_revert_branch(repo, culprit, branch="revert/side", start=point)

    proc, outputs = _run_script(tmp_path, repo, base, branch_head)
    assert proc.returncode == 0
    assert outputs == {"pure_revert": "false"}
    assert "first-parent chain of base" in proc.stderr


def _build_shallow_remote_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = _init_repo(tmp_path, "shallow-origin")
    for i in range(1, 11):
        _write_commit(repo, {f"pre{i}.txt": f"{i}\n"}, f"pre {i}")
    culprit = _write_commit(repo, {"reverted.txt": "bad\n"}, "culprit add reverted.txt")
    for i in range(1, 21):
        _write_commit(repo, {f"mid{i}.txt": f"{i}\n"}, f"mid {i}")
    branch_point = _head(repo)
    _checkout_new_branch(repo, "revert/old-culprit", branch_point)
    _git(repo, "revert", "--no-edit", culprit)
    head = _head(repo)
    _git(repo, "checkout", "--quiet", "main")
    for i in range(1, 31):
        _write_commit(repo, {f"post{i}.txt": f"{i}\n"}, f"post {i}")
    base = _head(repo)

    bare = tmp_path / "shallow-remote.git"
    _git(tmp_path, "clone", "--quiet", "--bare", str(repo), str(bare))
    return bare, base, head


def test_fetch_and_verify_bounded_deepen_recovers_shallow_chain(tmp_path):
    """Finding correctness_shallow_history_gap_rejects_reverts.

    Initial --depth 3 cannot reach parent/culprit on base's first-parent chain;
    a single bounded --deepen repairs it, while a tiny --deepen cap stays false.
    """
    bare, base, head = _build_shallow_remote_repo(tmp_path)

    ok_proc, ok_out = _run_script(
        tmp_path,
        None,
        base,
        head,
        subcommand="fetch-and-verify",
        extra_args=["--remote-url", bare.as_uri(), "--depth", "3"],
    )
    assert ok_proc.returncode == 0, ok_proc.stderr
    assert ok_out == {"pure_revert": "true"}, ok_proc.stderr

    capped_proc, capped_out = _run_script(
        tmp_path,
        None,
        base,
        head,
        subcommand="fetch-and-verify",
        extra_args=[
            "--remote-url",
            bare.as_uri(),
            "--depth",
            "3",
            "--deepen",
            "5",
        ],
    )
    assert capped_proc.returncode == 0
    assert capped_out == {"pure_revert": "false"}


def _write_git_wrapper(bin_dir: Path, body: str) -> None:
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "git"
    script.write_text(f"#!/bin/bash\nREAL_GIT={REAL_GIT!r}\n{body}\n", encoding="utf-8")
    script.chmod(0o755)


@pytest.mark.parametrize("fault", [None, "pin", "history", "budget"])
def test_fetch_and_verify_uses_locked_mirror_alternates(tmp_path, fault, monkeypatch):
    repo = _init_repo(tmp_path)
    culprit_parent = _head(repo)
    culprit = _write_commit(repo, {"app.py": "bad\n"}, "culprit")
    base = _write_commit(repo, {"side.txt": "keep\n"}, "unrelated change")
    head = _make_revert_branch(repo, culprit)
    root = tmp_path / "mirror:cache"
    mirror = root / "zlxlabs/caller.git"
    mirror.parent.mkdir(parents=True)
    _git(repo, "clone", "--quiet", "--bare", str(repo), str(mirror))
    unreachable = "https://127.0.0.1:1/zlxlabs/caller.git"
    _git(mirror, "remote", "set-url", "origin", unreachable)
    _git(mirror, "update-ref", f"refs/demand/{base}", base)
    _git(mirror, "update-ref", f"refs/demand/{head}", base if fault == "pin" else head)
    if fault == "history":
        (mirror / "objects" / culprit_parent[:2] / culprit_parent[2:]).unlink()
    lock = mirror / "consume.lock"
    lock.touch()
    (root / "SOURCE-MODE").write_text("service\n")
    prepare_log = tmp_path / "prepare-argv"
    prepare = root / "git-source-prepare"
    prepare.write_text(
        "#!/bin/bash\nset -eu\n"
        f"printf '%s\\n' \"$@\" >> {str(prepare_log)!r}\n"
        f"flock -n -x {str(lock)!r} true\n"
        "echo 'GIT-SOURCE-PREPARE-V1 {\"source\":\"hit\"}' >&2\n"
    )
    prepare.chmod(0o755)
    bin_dir = tmp_path / "bin"
    commands = tmp_path / "git-argv"
    merge_env = tmp_path / "merge-env"
    merge_alternates = tmp_path / "merge-alternates"
    _write_git_wrapper(bin_dir, f"""
set -eu
printf '%s\\n' "$@" >> {str(commands)!r}
if flock -n -x {str(lock)!r} true; then exit 93; fi
for arg in "$@"; do
  case "$arg" in
    fetch|remote) exit 94 ;;
    merge-tree)
      printf '%s\\n' "$PWD" "${{GIT_ALTERNATE_OBJECT_DIRECTORIES:-}}" "$GIT_CONFIG_SYSTEM" \\
        > {str(merge_env)!r}
      cp .git/objects/info/alternates {str(merge_alternates)!r}
      ;;
  esac
done
exec "$REAL_GIT" "$@"
""")
    tmp_repos = tmp_path / "work"
    tmp_repos.mkdir()
    env_extra = {"GATE_HUB_GIT_MIRROR_DIR": str(root), "GIT_ALLOW_PROTOCOL": "",
                 "TMPDIR": str(tmp_repos), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
    if fault == "budget":
        spec = importlib.util.spec_from_file_location("budget_revert_verifier", SCRIPT)
        assert spec and spec.loader
        verifier = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(verifier)
        for name, value in env_extra.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(verifier.tempfile, "tempdir", str(tmp_repos))
        elapsed = 0.0
        monkeypatch.setattr(verifier, "time", SimpleNamespace(time=time.time, monotonic=lambda: elapsed))
        run_git = verifier._run_git

        def spend_budget_on_head(cwd, args, **kwargs):
            nonlocal elapsed
            result = run_git(cwd, args, **kwargs)
            if args == ["cat-file", "commit", head]:
                elapsed = 11.0
            return result

        monkeypatch.setattr(verifier, "_run_git", spend_budget_on_head)
        pure, reason = verifier.fetch_and_verify(unreachable, base, head, total_budget=10.0)
        assert not pure and "total budget exhausted" in reason
        assert "rev-list" not in commands.read_text().splitlines()
    else:
        proc, outputs = _run_script(
            tmp_path, None, base, head, subcommand="fetch-and-verify",
            extra_args=["--remote-url", unreachable], env_extra=env_extra,
        )
        assert proc.returncode == 0, proc.stderr
        assert outputs == {"pure_revert": "false" if fault else "true"}, proc.stderr
        if fault:
            reason = "SOURCE-PIN-MISMATCH" if fault == "pin" else "rev-list --first-parent failed"
            assert "PURE-REVERT-VERIFY-FAILED" in proc.stderr and reason in proc.stderr
        else:
            cwd, alternate_env, config_system = merge_env.read_text().splitlines()
            assert Path(cwd).parent == tmp_repos
            assert alternate_env == "" and config_system == os.devnull
            assert merge_alternates.read_bytes() == f"{mirror / 'objects'}\n".encode()
    argv = prepare_log.read_text().splitlines()
    assert len(argv) == 12
    assert argv[:5] == ["--repository", "zlxlabs/caller", "--commit", base, "--deadline-epoch"]
    assert argv[6:11] == ["--repository", "zlxlabs/caller", "--commit", head, "--deadline-epoch"]
    assert argv[5] == argv[11] and int(argv[5]) > 0
    assert not {"fetch", "remote"}.intersection(commands.read_text().splitlines())
    assert (mirror / "objects").is_dir() and lock.is_file()
    assert not list(tmp_repos.iterdir())


def _process_not_running(pid: int) -> bool:
    stat = Path(f"/proc/{pid}/stat")
    if not stat.exists():
        return True
    try:
        fields = stat.read_text(encoding="utf-8").rsplit(")", 1)[1].split()
    except (OSError, IndexError):
        return True
    return bool(fields) and fields[0] in {"Z", "X"}


def test_sigterm_kills_git_group_and_cleans_temp_auth_dir(tmp_path):
    """Finding reliability_outer_timeout_leaves_git_children."""
    bin_dir = tmp_path / "bin"
    markers = tmp_path / "markers"
    markers.mkdir()
    # Wrapper delegates non-fetch calls to real git, and on `fetch` spawns a
    # detached grandchild sleeper in its process group then blocks forever.
    _write_git_wrapper(
        bin_dir,
        f"""is_fetch=0
for arg in "$@"; do
  if [ "$arg" = "fetch" ]; then is_fetch=1; fi
done
if [ "$is_fetch" = "1" ]; then
  echo $$ > {str(markers / 'wrapper.pid')!r}
  sleep 300 &
  echo $! > {str(markers / 'child.pid')!r}
  touch {str(markers / 'started')!r}
  sleep 300
  exit 99
fi
exec "$REAL_GIT" "$@"\n""",
    )
    tmp_sys = tmp_path / "system-tmp"
    tmp_sys.mkdir()
    out_file = tmp_path / "sigterm_github_output"
    out_file.write_text("", encoding="utf-8")

    env = _env()
    env.update(
        {
            "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
            "TMPDIR": str(tmp_sys),
            "GH_TOKEN": "dummy-sigterm-auth-value",
            "MARKER_DIR": str(markers),
        }
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            str(SCRIPT),
            "fetch-and-verify",
            "--remote-url",
            "https://example.invalid/org/repo.git",
            "--base-sha",
            "a" * 40,
            "--head-sha",
            "b" * 40,
            "--github-output",
            str(out_file),
            "--fetch-timeout",
            "60",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    wrapper_pid = child_pid = 0
    try:
        deadline = time.monotonic() + 15
        temp_dirs: list[Path] = []
        while time.monotonic() < deadline:
            started = (markers / "started").exists()
            temp_dirs = [
                d for d in tmp_sys.glob("verify-pure-revert-*") if (d / "git-http.conf").exists()
            ]
            if started and temp_dirs:
                break
            if proc.poll() is not None:
                break
            time.sleep(0.05)

        assert (markers / "started").exists(), "stub git fetch never started"
        assert len(temp_dirs) == 1, f"expected one temp dir, got {temp_dirs}"
        temp_dir = temp_dirs[0]
        cfg_text = (temp_dir / "git-http.conf").read_text(encoding="utf-8")
        assert "extraheader" in cfg_text
        wrapper_pid = int((markers / "wrapper.pid").read_text().strip())
        child_pid = int((markers / "child.pid").read_text().strip())
        assert not _process_not_running(child_pid), "sleeper child should be running"

        proc.send_signal(signal.SIGTERM)
        _, stderr = proc.communicate(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=10)

    assert proc.returncode == -signal.SIGTERM, (proc.returncode, stderr)
    assert "PURE-REVERT-VERIFY-FAILED" in stderr
    assert not temp_dir.exists(), f"temp auth dir survived SIGTERM: {temp_dir}"
    assert not list(tmp_sys.glob("verify-pure-revert-*"))

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if _process_not_running(wrapper_pid) and _process_not_running(child_pid):
            break
        time.sleep(0.05)
    assert _process_not_running(wrapper_pid), f"git wrapper {wrapper_pid} still running"
    assert _process_not_running(child_pid), f"grandchild git child {child_pid} still running"


def test_merge_tree_unknown_option_classified_unsupported(tmp_path):
    """Finding compatibility_merge_tree_option_requires_new_git."""
    repo = _init_repo(tmp_path)
    culprit = _write_commit(repo, {"app.py": "bad\n"}, "culprit")
    base = _head(repo)
    head = _make_revert_branch(repo, culprit)

    bin_dir = tmp_path / "old-git-bin"
    _write_git_wrapper(
        bin_dir,
        """is_mt=0
for arg in "$@"; do
  if [ "$arg" = "merge-tree" ]; then is_mt=1; fi
done
if [ "$is_mt" = "1" ]; then
  printf "error: unknown option 'write-tree'\\nusage: git merge-tree <base-tree> <branch1> <branch2>\\n" >&2
  exit 129
fi
exec "$REAL_GIT" "$@"\n""",
    )
    out_file = tmp_path / "unsupported_out.txt"
    env = _env()
    env["PATH"] = str(bin_dir) + os.pathsep + os.environ["PATH"]
    proc = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "verify",
            "--repo-dir",
            str(repo),
            "--base-sha",
            base,
            "--head-sha",
            head,
            "--github-output",
            str(out_file),
        ],
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert _parse_github_output(out_file.read_text(encoding="utf-8")) == {"pure_revert": "false"}
    assert proc.stdout.splitlines()[-1] == "pure_revert=false"
    assert "PURE-REVERT-VERIFY-FAILED reason=git_merge_tree_unsupported" in proc.stderr
