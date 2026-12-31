"""Contract + cross-process fixture for gate-v2's default-branch tip fetch step.

gate-hub#2865: the primary job must deliver refs/remotes/origin/<default> so
gate-hub's scripts/review/review_policy_source.py hits its preferred
rev-parse path instead of a per-turn un-retried `git ls-remote`. The tests
execute the real run script extracted from the workflow YAML against a local
file:// bare origin — no script copy lives here.
"""

import fcntl
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = REPO_ROOT / ".github/workflows/gate-v2.yml"
CHECKOUT_ACTION = "actions/checkout@"
SCRIPT_ENV_KEY = "GATE_POLICY_TIP_FETCH_SCRIPT"
RUN_LINE = 'bash -euo pipefail -c "$GATE_POLICY_TIP_FETCH_SCRIPT"'
STEP_NAME = "Fetch default branch tip for review policy source"
REVIEW_PRIMARY_STEP = "Run review-primary"
FAIL_MARK = "GATE-POLICY-TIP-FETCH-FAILED"
ATTEMPT_MARK = "GATE-POLICY-TIP-FETCH-ATTEMPT"


def _git(*args, cwd):
    # core.hooksPath=/dev/null keeps host-global hooks out of the fixture.
    subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=str(cwd), check=True, capture_output=True, text=True)


def _git_out(*args, cwd):
    return subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", *args], cwd=str(cwd), check=True, capture_output=True, text=True
    ).stdout.strip()


def _workflow():
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def _tip_script():
    script = _workflow()["env"].get(SCRIPT_ENV_KEY)
    if script is None:
        pytest.fail(f"{WORKFLOW}: env.{SCRIPT_ENV_KEY} is missing")
    return script


def _tip_step():
    steps = _workflow()["jobs"]["primary"]["steps"]
    step = next((s for s in steps if s.get("name") == STEP_NAME), None)
    if step is None:
        pytest.fail(f"primary job is missing the {STEP_NAME!r} step")
    return step


def _fixture(tmp_path):
    """Bare origin with a `main` tip + a separate unpushed `pr` branch tip."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git("init", "-b", "main", cwd=seed)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "--allow-empty", "-m", "history", cwd=seed)
    (seed / "f.txt").write_text("main\n")
    _git("add", "f.txt", cwd=seed)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "main tip", cwd=seed)
    main_tip = _git_out("rev-parse", "HEAD", cwd=seed)
    _git("checkout", "-q", "-b", "pr", cwd=seed)
    (seed / "f.txt").write_text("pr\n")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "pr head", cwd=seed)
    pr_sha = _git_out("rev-parse", "HEAD", cwd=seed)
    origin = tmp_path / "origin.git"
    _git("clone", "--bare", str(seed), str(origin), cwd=tmp_path)
    _git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=origin)
    return f"file://{origin}", main_tip, pr_sha


def _shallow_workspace(tmp_path, origin_url, pr_sha):
    """The primary job's post-checkout state: shallow detached workspace, an
    origin remote, and NO origin/* tracking refs (gate-hub#2865 premise)."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    _git("init", cwd=workspace)
    _git("remote", "add", "origin", origin_url, cwd=workspace)
    _git("fetch", "--no-tags", "--depth=1", "origin", pr_sha, cwd=workspace)
    _git("checkout", "--force", "--detach", "FETCH_HEAD", cwd=workspace)
    assert _origin_refs(workspace) == []
    return workspace


def _origin_refs(workspace):
    out = subprocess.run(
        ["git", "-C", str(workspace), "for-each-ref", "--format=%(refname)", "refs/remotes/origin/*"],
        check=True, capture_output=True, text=True,
    ).stdout
    return [line for line in out.splitlines() if line]


def _run_script(script, cwd, env):
    merged = dict(os.environ)
    merged.update(env)
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", script], cwd=str(cwd), env=merged,
        capture_output=True, text=True, timeout=120,
    )


def test_tip_step_sits_between_checkout_and_review_primary_in_primary_job():
    workflow = _workflow()
    steps = workflow["jobs"]["primary"]["steps"]
    tip = _tip_step()
    tip_idx = steps.index(tip)
    checkout_idx = next(i for i, s in enumerate(steps) if str(s.get("uses", "")).startswith(CHECKOUT_ACTION))
    review_idx = next(i for i, s in enumerate(steps) if s.get("name") == REVIEW_PRIMARY_STEP)
    assert checkout_idx < tip_idx < review_idx
    for step in workflow["jobs"]["quality"]["steps"]:
        assert step.get("run") != RUN_LINE, "quality never resolves the policy tip"
    assert tip["env"]["GATE_POLICY_TIP_BRANCH"] == "${{ github.event.repository.default_branch }}"
    assert "${{ " not in tip["run"]
    script = _tip_script()
    assert "${{ " not in script
    for name in ("GATE_NET_RETRY_ATTEMPTS", "GATE_NET_RETRY_BACKOFF_SECS", "GATE_NET_ATTEMPT_TIMEOUT_SECS"):
        assert name in script
    assert checkout_idx >= 0 and "persist-credentials" not in steps[checkout_idx].get("with", {})
    # Allowlist class must stay character-for-character identical to gate-hub
    # review_policy_source.py's _BRANCH_NAME — the class admits '_' (feat_bar
    # is legal), so the rejection list must not "fix" that byte.
    assert "[!A-Za-z0-9._/-]" in script and "*..*" in script and "[!A-Za-z0-9]*" in script




def test_tip_step_writes_default_tracking_ref_on_real_fixture(tmp_path):
    origin_url, main_tip, pr_sha = _fixture(tmp_path)
    workspace = _shallow_workspace(tmp_path, origin_url, pr_sha)
    result = _run_script(_tip_script(), workspace, {"GATE_POLICY_TIP_BRANCH": "main"})
    assert result.returncode == 0, result.stderr
    assert _origin_refs(workspace) == ["refs/remotes/origin/main"]
    assert _git_out("rev-parse", "refs/remotes/origin/main", cwd=workspace) == main_tip


@pytest.mark.parametrize("bad", ["", "../x", "-x", "a..b", "has space", "x\\y", ".dot", "/abs"])
def test_tip_step_rejects_unsafe_branch_names(tmp_path, bad):
    origin_url, _main_tip, pr_sha = _fixture(tmp_path)
    workspace = _shallow_workspace(tmp_path, origin_url, pr_sha)
    result = _run_script(_tip_script(), workspace, {"GATE_POLICY_TIP_BRANCH": bad})
    assert result.returncode != 0
    assert FAIL_MARK in result.stderr
    assert _origin_refs(workspace) == []


def test_tip_step_fails_after_retries_when_origin_unreachable(tmp_path):
    origin_url, _main_tip, pr_sha = _fixture(tmp_path)
    workspace = _shallow_workspace(tmp_path, origin_url, pr_sha)
    _git("remote", "set-url", "origin", "file:///nonexistent-no-such-repo.git", cwd=workspace)
    result = _run_script(_tip_script(), workspace, {
        "GATE_POLICY_TIP_BRANCH": "main",
        "GATE_NET_RETRY_ATTEMPTS": "2",
        "GATE_NET_RETRY_BACKOFF_SECS": "0 0",
        "GATE_NET_ATTEMPT_TIMEOUT_SECS": "5",
    })
    assert result.returncode != 0
    assert result.stderr.count(ATTEMPT_MARK) == 2
    assert result.stderr.count(FAIL_MARK) == 1
    assert _origin_refs(workspace) == []


def test_tip_step_recovers_when_a_transient_attempt_fails(tmp_path):
    origin_url, main_tip, pr_sha = _fixture(tmp_path)
    workspace = _shallow_workspace(tmp_path, origin_url, pr_sha)
    marker = tmp_path / "transient-marker"
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir()
    real_git = shutil.which("git")
    (fakebin / "git").write_text(
        "#!/bin/sh\n"
        'if [ "$1" = fetch ] && [ ! -e "$GATE_FAKE_TRANSIENT_MARKER" ]; then\n'
        '  : > "$GATE_FAKE_TRANSIENT_MARKER"\n'
        '  echo "fake transient fetch failure" >&2\n'
        "  exit 128\n"
        "fi\n"
        f'exec {real_git} "$@"\n'
    )
    (fakebin / "git").chmod(0o755)
    merged_path = f"{fakebin}:{os.environ['PATH']}"
    result = _run_script(_tip_script(), workspace, {
        "GATE_POLICY_TIP_BRANCH": "main",
        "GATE_NET_RETRY_ATTEMPTS": "2",
        "GATE_NET_RETRY_BACKOFF_SECS": "0 0",
        "GATE_NET_ATTEMPT_TIMEOUT_SECS": "5",
        "PATH": merged_path,
        "GATE_FAKE_TRANSIENT_MARKER": str(marker),
    })
    assert result.returncode == 0, result.stderr
    assert marker.exists(), "the first attempt must have failed before recovery"
    assert result.stderr.count(ATTEMPT_MARK) == 1
    assert _git_out("rev-parse", "refs/remotes/origin/main", cwd=workspace) == main_tip


def _workflow_env():
    return _workflow()["env"]


def _mirror_fixture(tmp_path, repository="zlxlabs/demo", *, mode="service", client_body=None):
    """Host mirror root with SOURCE-MODE, bare repo, consume.lock, and stub git-source-prepare."""
    origin_url, main_tip, pr_sha = _fixture(tmp_path)
    mirror_root = tmp_path / "mirror"
    mirror_repo = mirror_root / f"{repository}.git"
    mirror_repo.parent.mkdir(parents=True)
    _git("clone", "--bare", origin_url.removeprefix("file://"), str(mirror_repo), cwd=tmp_path)
    (mirror_repo / "consume.lock").touch()
    (mirror_root / "SOURCE-MODE").write_text(f"{mode}\n", encoding="utf-8")
    client = mirror_root / "git-source-prepare"
    if client_body is None:
        client_body = (
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'repo="" commit=""\n'
            'while [ "$#" -gt 0 ]; do\n'
            '  case "$1" in\n'
            '    --repository) repo="$2"; shift 2 ;;\n'
            '    --commit) commit="$2"; shift 2 ;;\n'
            '    --deadline-epoch) shift 2 ;;\n'
            '    *) shift ;;\n'
            "  esac\n"
            "done\n"
            f'mirror_repo="{mirror_repo}"\n'
            'flock -n -x "$mirror_repo/consume.lock" true || { echo "exclusive lock blocked" >&2; exit 9; }\n'
            'git --git-dir="$mirror_repo" update-ref "refs/demand/$commit" "$commit"\n'
            'printf \'GIT-SOURCE-PREPARE-V1 {"status":"ready","repository":"%s","commit_sha":"%s","source":"hit","elapsed_ms":1}\\n\' "$repo" "$commit" >&2\n'
        )
    client.write_text(client_body, encoding="utf-8")
    client.chmod(0o755)
    return origin_url, main_tip, pr_sha, mirror_root, mirror_repo


def _mirror_env(mirror_root, tmp_path, *, repository="zlxlabs/demo", branch="main"):
    wf_env = _workflow_env()
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    return {
        "GATE_POLICY_TIP_BRANCH": branch,
        "GATE_HUB_GIT_MIRROR_DIR": str(mirror_root),
        "GITHUB_REPOSITORY": repository,
        "RUNNER_TEMP": str(runner_temp),
        "GATE_SOURCE_DECIDE_SCRIPT": wf_env["GATE_SOURCE_DECIDE_SCRIPT"],
        "GATE_SOURCE_PREPARE_SCRIPT": wf_env["GATE_SOURCE_PREPARE_SCRIPT"],
        "GATE_SOURCE_BUDGET_SECS": "30",
        "GATE_NET_RETRY_ATTEMPTS": "2",
        "GATE_NET_RETRY_BACKOFF_SECS": "0 0",
        "GATE_NET_ATTEMPT_TIMEOUT_SECS": "5",
    }


def _promisor_config(workspace):
    proc = subprocess.run(
        ["git", "-C", str(workspace), "config", "--local", "--get", "remote.origin.promisor"],
        capture_output=True, text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def _git_shim(tmp_path, body):
    fakebin = tmp_path / "fakebin"
    fakebin.mkdir(exist_ok=True)
    real_git = shutil.which("git")
    shim = fakebin / "git"
    shim.write_text(f"#!/bin/sh\n{body}\nexec {real_git} \"$@\"\n", encoding="utf-8")
    shim.chmod(0o755)
    return f"{fakebin}:{os.environ['PATH']}"


def test_tip_step_local_object_writes_ref_without_fetch_or_prepare(tmp_path):
    origin_url, main_tip, _pr_sha, mirror_root, _mirror_repo = _mirror_fixture(tmp_path)
    workspace = _shallow_workspace(tmp_path, origin_url, main_tip)
    fetch_log = tmp_path / "fetch.log"
    path = _git_shim(tmp_path, f'if [ "$1" = fetch ]; then echo "$*" >> "{fetch_log}"; exit 99; fi')
    env = _mirror_env(mirror_root, tmp_path)
    env["PATH"] = path
    result = _run_script(_tip_script(), workspace, env)
    assert result.returncode == 0, result.stderr
    assert not fetch_log.exists(), "must not run git fetch when tip commit is already local"
    assert _origin_refs(workspace) == ["refs/remotes/origin/main"]
    assert _git_out("rev-parse", "refs/remotes/origin/main", cwd=workspace) == main_tip
    assert _promisor_config(workspace) is None


def test_tip_step_service_mode_prepares_and_fetches_from_local_mirror(tmp_path):
    origin_url, main_tip, pr_sha, mirror_root, mirror_repo = _mirror_fixture(tmp_path)
    workspace = _shallow_workspace(tmp_path, origin_url, pr_sha)
    ls_remote = tmp_path / "ls-remote.out"
    ls_remote.write_bytes(subprocess.check_output(
        ["git", "ls-remote", "--exit-code", "--refs", "origin", "refs/heads/main"], cwd=workspace,
    ))
    _git("remote", "set-url", "origin", (tmp_path / "absent-origin.git").as_uri(), cwd=workspace)
    fetch_log = tmp_path / "fetch.log"
    path = _git_shim(
        tmp_path,
        f'if [ "$*" = "ls-remote --exit-code --refs origin refs/heads/main" ]; then exec cat "{ls_remote}"; fi\n'
        f'case " $* " in *" fetch "*) printf "%s\\n" "$@" >> "{fetch_log}" ;; esac',
    )
    env = _mirror_env(mirror_root, tmp_path)
    env["PATH"] = path
    result = _run_script(_tip_script(), workspace, env)
    assert result.returncode == 0, result.stderr
    assert _origin_refs(workspace) == ["refs/remotes/origin/main"]
    assert _git_out("rev-parse", "refs/remotes/origin/main", cwd=workspace) == main_tip
    assert _promisor_config(workspace) is None
    assert fetch_log.read_text(encoding="utf-8").splitlines() == [
        "-c", "fetch.unpackLimit=1", "fetch", "--no-tags", "--no-recurse-submodules",
        "--depth=1", str(mirror_repo), f"refs/demand/{main_tip}",
    ]
    assert _git_out("rev-parse", "--is-shallow-repository", cwd=workspace) == "true"
    assert set(_git_out("rev-list", "--all", cwd=workspace).splitlines()) == {main_tip, pr_sha}
    assert set((workspace / ".git" / "shallow").read_text().splitlines()) == {main_tip, pr_sha}
    parent = _git_out(f"--git-dir={mirror_repo}", "rev-parse", f"{main_tip}^", cwd=tmp_path)
    assert subprocess.run(["git", "cat-file", "-e", parent], cwd=workspace).returncode != 0


@pytest.mark.parametrize("bad_stdout", [
    "",
    "abc\trefs/heads/main\n",
    f"{'A' * 40}\trefs/heads/main\n",
    f"{'a' * 40} refs/heads/main\n",
    f"{'a' * 40}\trefs/heads/main-extra\n",
    f"{'a' * 40}\trefs/heads/main\n{'b' * 40}\trefs/heads/main\n",
])
def test_tip_step_rejects_invalid_ls_remote_output_after_retries(tmp_path, bad_stdout):
    origin_url, _main_tip, pr_sha = _fixture(tmp_path)
    workspace = _shallow_workspace(tmp_path, origin_url, pr_sha)
    payload_file = tmp_path / "ls-out"
    payload_file.write_text(bad_stdout, encoding="utf-8")
    path = _git_shim(tmp_path, f'if [ "$1" = ls-remote ]; then cat "{payload_file}"; exit 0; fi')
    result = _run_script(_tip_script(), workspace, {
        "GATE_POLICY_TIP_BRANCH": "main",
        "GATE_NET_RETRY_ATTEMPTS": "2",
        "GATE_NET_RETRY_BACKOFF_SECS": "0 0",
        "GATE_NET_ATTEMPT_TIMEOUT_SECS": "5",
        "PATH": path,
    })
    assert result.returncode != 0
    assert result.stderr.count(ATTEMPT_MARK) == 2
    assert result.stderr.count(FAIL_MARK) == 1
    assert _origin_refs(workspace) == []


def test_tip_step_service_mode_prepare_failure_fails_closed(tmp_path):
    fail_payload = json.dumps({
        "status": "error", "code": "SOURCE-PREPARE-FAILED",
        "repository": "zlxlabs/demo", "commit_sha": "0" * 40, "source": None, "elapsed_ms": 1,
    })
    client_body = (
        "#!/usr/bin/env bash\n"
        f"echo 'GIT-SOURCE-PREPARE-V1 {fail_payload}' >&2\n"
        "exit 4\n"
    )
    origin_url, _main_tip, pr_sha, mirror_root, _mirror_repo = _mirror_fixture(
        tmp_path, client_body=client_body
    )
    workspace = _shallow_workspace(tmp_path, origin_url, pr_sha)
    path = _git_shim(tmp_path, 'if [ "$1" = fetch ]; then exit 99; fi')
    env = _mirror_env(mirror_root, tmp_path)
    env["PATH"] = path
    result = _run_script(_tip_script(), workspace, env)
    assert result.returncode != 0
    assert "SOURCE-CLIENT-FAILED: exit=4" in result.stderr
    assert result.stderr.count(FAIL_MARK) == 1
    assert _origin_refs(workspace) == []


def test_tip_step_service_mode_demand_pin_mismatch_fails_closed(tmp_path):
    origin_url, main_tip, pr_sha, mirror_root, mirror_repo = _mirror_fixture(tmp_path)
    client = mirror_root / "git-source-prepare"
    client.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'repo="" commit=""\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  case "$1" in --repository) repo="$2"; shift 2 ;; --commit) commit="$2"; shift 2 ;; *) shift ;; esac\n'
        "done\n"
        f'git --git-dir="{mirror_repo}" update-ref "refs/demand/$commit" "refs/heads/pr"\n'
        'printf \'GIT-SOURCE-PREPARE-V1 {"status":"ready","repository":"%s","commit_sha":"%s","source":"hit","elapsed_ms":1}\\n\' "$repo" "$commit" >&2\n',
        encoding="utf-8",
    )
    client.chmod(0o755)
    workspace = _shallow_workspace(tmp_path, origin_url, pr_sha)
    result = _run_script(_tip_script(), workspace, _mirror_env(mirror_root, tmp_path))
    assert result.returncode != 0
    assert "SOURCE-PIN-MISMATCH" in result.stderr
    assert result.stderr.count(FAIL_MARK) == 1
    assert _origin_refs(workspace) == []
    assert _git_out("rev-parse", f"refs/demand/{main_tip}", cwd=mirror_repo) == pr_sha


def test_tip_step_service_mode_missing_demand_ref_fails_closed(tmp_path):
    origin_url, _main_tip, pr_sha, mirror_root, _mirror_repo = _mirror_fixture(
        tmp_path,
        client_body=(
            "#!/usr/bin/env bash\n"
            'printf \'GIT-SOURCE-PREPARE-V1 {"status":"ready","source":"hit"}\\n\' >&2\n'
        ),
    )
    workspace = _shallow_workspace(tmp_path, origin_url, pr_sha)
    result = _run_script(_tip_script(), workspace, _mirror_env(mirror_root, tmp_path))
    assert result.returncode != 0
    assert "SOURCE-DEMAND-REF-MISSING" in result.stderr
    assert result.stderr.count(FAIL_MARK) == 1
    assert _origin_refs(workspace) == []


def test_tip_step_service_mode_reports_real_mirror_fetch_exit_code(tmp_path):
    origin_url, main_tip, pr_sha, mirror_root, _mirror_repo = _mirror_fixture(tmp_path)
    workspace = _shallow_workspace(tmp_path, origin_url, pr_sha)
    path = _git_shim(tmp_path, 'case " $* " in *" fetch "*) echo "mirror fetch boom" >&2; exit 17 ;; esac')
    env = _mirror_env(mirror_root, tmp_path)
    env["PATH"] = path
    result = _run_script(_tip_script(), workspace, env)
    assert result.returncode != 0
    assert f"SOURCE-FETCH-FAILED: mirror fetch refs/demand/{main_tip} failed (exit=17)" in result.stderr
    assert result.stderr.count(FAIL_MARK) == 1
    assert _origin_refs(workspace) == []


def test_tip_step_origin_mode_with_mirror_env_keeps_origin_fetch(tmp_path):
    origin_url, main_tip, pr_sha, mirror_root, _mirror_repo = _mirror_fixture(
        tmp_path,
        mode="origin",
        client_body="#!/usr/bin/env bash\necho 'client must not run' >&2\nexit 99\n",
    )
    workspace = _shallow_workspace(tmp_path, origin_url, pr_sha)
    result = _run_script(_tip_script(), workspace, _mirror_env(mirror_root, tmp_path))
    assert result.returncode == 0, result.stderr
    assert _origin_refs(workspace) == ["refs/remotes/origin/main"]
    assert _git_out("rev-parse", "refs/remotes/origin/main", cwd=workspace) == main_tip
    assert _promisor_config(workspace) is None


def test_tip_step_e2e_pr_deletes_large_binary_reads_review_md_offline(tmp_path):
    seed = tmp_path / "seed-e2e"
    seed.mkdir()
    _git("init", "-b", "main", cwd=seed)
    (seed / "REVIEW.md").write_text("base-policy\n", encoding="utf-8")
    (seed / "big.bin").write_bytes(os.urandom(2 * 1024 * 1024))
    _git("add", "REVIEW.md", "big.bin", cwd=seed)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "base", cwd=seed)
    base_sha = _git_out("rev-parse", "HEAD", cwd=seed)
    # Advance main tip ahead of PR base while keeping the large binary.
    (seed / "REVIEW.md").write_text("main-tip-policy\n", encoding="utf-8")
    _git("add", "REVIEW.md", cwd=seed)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "main tip", cwd=seed)
    main_tip = _git_out("rev-parse", "HEAD", cwd=seed)
    # PR branches from base and deletes the large binary.
    _git("checkout", "-q", "-b", "pr", base_sha, cwd=seed)
    (seed / "big.bin").unlink()
    (seed / "REVIEW.md").write_text("pr-modified-policy\n", encoding="utf-8")
    _git("add", "-A", cwd=seed)
    _git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-m", "delete big binary", cwd=seed)
    pr_sha = _git_out("rev-parse", "HEAD", cwd=seed)
    assert main_tip != base_sha and main_tip != pr_sha

    origin = tmp_path / "origin-e2e.git"
    _git("clone", "--bare", str(seed), str(origin), cwd=tmp_path)
    _git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=origin)
    origin_url = f"file://{origin}"

    mirror_root = tmp_path / "mirror-e2e"
    mirror_repo = mirror_root / "zlxlabs/demo.git"
    mirror_repo.parent.mkdir(parents=True)
    _git("clone", "--bare", str(origin), str(mirror_repo), cwd=tmp_path)
    (mirror_repo / "consume.lock").touch()
    (mirror_root / "SOURCE-MODE").write_text("service\n", encoding="utf-8")
    client = mirror_root / "git-source-prepare"
    client.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'repo="" commit=""\n'
        'while [ "$#" -gt 0 ]; do\n'
        '  case "$1" in --repository) repo="$2"; shift 2 ;; --commit) commit="$2"; shift 2 ;; *) shift ;; esac\n'
        "done\n"
        f'git --git-dir="{mirror_repo}" update-ref "refs/demand/$commit" "$commit"\n'
        'printf \'GIT-SOURCE-PREPARE-V1 {"status":"ready","repository":"%s","commit_sha":"%s","source":"hit","elapsed_ms":1}\\n\' "$repo" "$commit" >&2\n',
        encoding="utf-8",
    )
    client.chmod(0o755)

    workspace = _shallow_workspace(tmp_path, origin_url, pr_sha)
    # Block any origin fetch to prove the large binary / main tip comes from host mirror only.
    path = _git_shim(
        tmp_path,
        'case " $* " in *" fetch "*" origin "*) echo "origin fetch forbidden" >&2; exit 99 ;; esac',
    )
    env = _mirror_env(mirror_root, tmp_path)
    env["PATH"] = path
    result = _run_script(_tip_script(), workspace, env)
    assert result.returncode == 0, result.stderr
    assert _git_out("rev-parse", "refs/remotes/origin/main", cwd=workspace) == main_tip
    assert _promisor_config(workspace) is None
    # Make origin unreachable and delete mirror objects to prove REVIEW.md is locally readable offline.
    _git("remote", "set-url", "origin", "file:///nonexistent-offline.git", cwd=workspace)
    shutil.rmtree(origin)
    assert _git_out("cat-file", "-p", "refs/remotes/origin/main:REVIEW.md", cwd=workspace) == "main-tip-policy"
    # Verify consume.lock was released after the fetch completed.
    with (mirror_repo / "consume.lock").open("rb") as lock_fh:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(lock_fh, fcntl.LOCK_UN)
