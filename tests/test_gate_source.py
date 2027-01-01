"""Service-path contracts for the host-declared git source (gate-hub W3b-1).

The fixtures here are real git repositories, a real read-only-style mirror, and
a fake `git-source-prepare` client that implements the documented contract:

    argv:   --repository <owner/repo> --commit <40hex> --deadline-epoch <int>
    stderr: exactly one `GIT-SOURCE-PREPARE-V1 {...}` line
    exit:   0 = ready (source hit|cold), 2-9 = SOURCE-* failure

Every git invocation on PATH is recorded, so a service-path test can prove the
job never reached GitHub (no `origin` argv, no https/git:// URL, no curl).
"""

from __future__ import annotations

import fcntl
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest
import yaml

from scripts import gate_bounded_retry
from scripts import gate_source

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github/workflows/gate-v2.yml"
DISPOSITION_WORKFLOW = REPO_ROOT / ".github/workflows/gate-v2-disposition.yml"
BOUNDED_RETRY = REPO_ROOT / "scripts/gate_bounded_retry.py"
PREFLIGHT = REPO_ROOT / ".github/actions/pr-size-preflight/preflight.py"
ADVISORY = REPO_ROOT / ".github/actions/diff-coverage-advisory/advisory.py"
REPOSITORY = "zlxlabs/repo"
GATE_REPOSITORY = "zlxlabs/gate"

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Gate Fixture",
    "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Gate Fixture",
    "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_SYSTEM": "/dev/null",
}

CLIENT = '''#!/usr/bin/env python3
"""Fake host source client (contract: gate-hub W1/W2 runner/git_source_prepare.py).

Failure lines carry the real producer shape — status "error", source null, and
a code from the real exit-code table (3 SERVICE-UNAVAILABLE, 4 PREPARE-FAILED,
7 LOCK-TIMEOUT, 8 DEADLINE-EXCEEDED, 9 PROTOCOL-ERROR).  Never invent a failed
status or a code the producer cannot send."""
import json
import os
import subprocess
import sys
import time

options = dict(zip(sys.argv[1::2], sys.argv[2::2]))
repository = options["--repository"]
commit = options["--commit"]
mirror = os.path.join(os.environ["GATE_HUB_GIT_MIRROR_DIR"], repository + ".git")
upstream = os.path.join(os.environ["GATE_FAKE_UPSTREAM"], repository + ".git")


def emit(status, code, source="cold"):
    payload = {
        "status": status, "code": code, "repository": repository,
        "commit_sha": commit, "source": source, "elapsed_ms": 0,
    }
    sys.stderr.write("GIT-SOURCE-PREPARE-V1 " + json.dumps(payload, sort_keys=True) + chr(10))


time.sleep(float(os.environ.get("GATE_FAKE_CLIENT_SLEEP", "0")))
if os.environ.get("GATE_FAKE_CLIENT_NOISE") == "1":
    sys.stderr.write("fetch progress: fixture noise is allowed" + chr(10))

mode = os.environ.get("GATE_FAKE_CLIENT", "ok")
if mode == "hang":
    time.sleep(3600)
if mode == "garbage":
    sys.stderr.write("git-source-prepare: unparseable answer" + chr(10))
    sys.exit(0)
if mode == "unready":
    # A producer breach: an error-shaped line but exit 0.  The consumer must
    # reject it on `source` alone, without reading `status`.
    emit("error", "SOURCE-PROTOCOL-ERROR", source=None)
    sys.exit(0)
if mode == "crash":
    sys.exit(1)
if mode == "deadline":
    emit("error", "SOURCE-DEADLINE-EXCEEDED", source=None)
    sys.exit(8)
if mode == "fail":
    # Byte-shape of a real producer failure (gate-hub runner/git_source_prepare.py).
    emit("error", "SOURCE-SERVICE-UNAVAILABLE", source=None)
    sys.exit(3)
if mode == "long":
    # Real failure shape plus one key the producer never sends: the extra key
    # exercises "no field validation on failure" and the 512-char truncation.
    payload = {
        "status": "error", "code": "SOURCE-SERVICE-UNAVAILABLE",
        "repository": repository, "commit_sha": commit, "source": None,
        "elapsed_ms": 0, "detail": "p" * 600,
    }
    sys.stderr.write("GIT-SOURCE-PREPARE-V1 " + json.dumps(payload, sort_keys=True) + chr(10))
    sys.exit(3)
reply = os.environ.get("GATE_FAKE_CLIENT_REPLY")
if reply:
    payload = {
        "status": "ready", "code": None, "repository": repository,
        "commit_sha": commit, "source": "cold", "elapsed_ms": 0,
    }
    if reply == "error-status":
        payload["status"] = "error"
    elif reply == "wrong-repository":
        payload["repository"] = "zlxlabs/other"
    elif reply == "wrong-commit":
        payload["commit_sha"] = "f" * 40
    elif reply == "invalid-source":
        payload["source"] = "unknown"
    if reply == "invalid-json":
        sys.stderr.write("GIT-SOURCE-PREPARE-V1 {not-json}" + chr(10))
    else:
        line = "GIT-SOURCE-PREPARE-V1 " + json.dumps(payload, sort_keys=True) + chr(10)
        sys.stderr.write(line * (2 if reply == "duplicate" else 1))
    sys.exit(0)
if not os.path.isdir(os.path.join(mirror, "objects")):
    subprocess.run(["git", "init", "--bare", "--quiet", mirror], check=True)
    open(os.path.join(mirror, "consume.lock"), "a").close()
if os.environ.get("GATE_FAKE_CLIENT_PROBE_LOCK") == "1":
    # The host writer needs the exclusive side of consume.lock to publish, so a
    # consumer that calls us while holding the shared side is a real deadlock.
    import fcntl
    probe = os.open(os.path.join(mirror, "consume.lock"), os.O_RDONLY)
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        emit("error", "SOURCE-LOCK-TIMEOUT", source=None)
        sys.exit(7)
    fcntl.flock(probe, fcntl.LOCK_UN)
    os.close(probe)
reachable = subprocess.run(
    ["git", "--git-dir", upstream, "rev-list", "--all"],
    check=True, capture_output=True, text=True,
).stdout.split()
if commit not in reachable:
    emit("error", "SOURCE-PREPARE-FAILED", source=None)
    sys.exit(4)
demand = "refs/demand/" + commit
warm = subprocess.run(
    ["git", "--git-dir", mirror, "rev-parse", "--verify", "--quiet", demand],
    capture_output=True,
).returncode == 0
subprocess.run(
    ["git", "-c", "advice.detachedHead=false", "--git-dir", mirror, "fetch", "--no-tags",
     upstream, os.environ.get("GATE_FAKE_DEMAND_REF_TARGET", commit) + ":" + demand],
    check=True, capture_output=True,
)
emit("ready", None, source="hit" if warm else "cold")
'''

GIT_WRAPPER = '''#!/usr/bin/env python3
"""Record every git argv the job runs, then exec the real git."""
import os
import sys

with open(os.environ["GATE_ARGV_LOG"], "a", encoding="utf-8") as log:
    log.write("git " + " ".join(sys.argv[1:]) + chr(10))
os.execv("{real_git}", ["git", *sys.argv[1:]])
'''

CURL_WRAPPER = '''#!/bin/sh
echo "curl $*" >> "$GATE_ARGV_LOG"
exit 1
'''


def _git(*args: str, cwd: Path | None = None) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=cwd, env={**os.environ, **GIT_ENV},
        check=True, capture_output=True, text=True,
    )
    return completed.stdout.strip()


@pytest.fixture
def source_host(tmp_path):
    """Caller repo + gate repo upstream, a mirror root, a fake client, an argv log."""
    work = tmp_path / "work"
    work.mkdir()
    _git("init", "-q", "-b", "main", cwd=work)
    (work / "README.md").write_text("caller base\n")
    (work / "app.py").write_text("value = 1\n")
    _git("add", "-A", cwd=work)
    _git("commit", "-qm", "base", cwd=work)
    base_sha = _git("rev-parse", "HEAD", cwd=work)
    _git("checkout", "-q", "-b", "feature", cwd=work)
    (work / "feature.txt").write_text("feature payload\n")
    _git("add", "-A", cwd=work)
    _git("commit", "-qm", "feature", cwd=work)
    head_sha = _git("rev-parse", "HEAD", cwd=work)
    # A GitHub-style synthetic `refs/pull/N/merge` commit: two parents, head first.
    tree = _git("rev-parse", f"{head_sha}^{{tree}}", cwd=work)
    merge_sha = _git("commit-tree", tree, "-p", head_sha, "-p", base_sha, "-m", "merge", cwd=work)
    _git("checkout", "-q", "--orphan", "sibling", cwd=work)
    _git("rm", "-rq", "--cached", ".", cwd=work)
    for path in work.iterdir():
        if path.name != ".git":
            shutil.rmtree(path) if path.is_dir() else path.unlink()
    (work / "sibling.txt").write_text("unrelated base\n")
    _git("add", "-A", cwd=work)
    _git("commit", "-qm", "sibling", cwd=work)
    sibling_sha = _git("rev-parse", "HEAD", cwd=work)

    upstream = tmp_path / "upstream"
    caller_bare = upstream / f"{REPOSITORY}.git"
    caller_bare.parent.mkdir(parents=True)
    _git("init", "--bare", "--quiet", "-b", "main", caller_bare)
    _git("remote", "add", "fixture", str(caller_bare), cwd=work)
    _git(
        "push", "--quiet", "fixture",
        f"{base_sha}:refs/heads/base",
        f"{head_sha}:refs/heads/feature",
        f"{merge_sha}:refs/heads/pr-1-merge",
        f"{sibling_sha}:refs/heads/sibling",
        cwd=work,
    )

    gate_work = tmp_path / "gate-work"
    gate_work.mkdir()
    _git("init", "-q", "-b", "main", cwd=gate_work)
    (gate_work / "scripts").mkdir()
    shutil.copy(REPO_ROOT / "scripts/gate_source.py", gate_work / "scripts/gate_source.py")
    shutil.copy(REPO_ROOT / "scripts/gate_bounded_retry.py", gate_work / "scripts/gate_bounded_retry.py")
    shutil.copy(REPO_ROOT / "scripts/scrub_outbound.py", gate_work / "scripts/scrub_outbound.py")
    shutil.copy(REPO_ROOT / "scripts/pack_raw_evidence.py", gate_work / "scripts/pack_raw_evidence.py")
    (gate_work / "scripts/unrelated.py").write_text("# not fetched\n")
    # The disposition sparse list names five more files; checkout_from_environment
    # fails the step when a declared sparse path is absent after checkout, so the
    # fixture repo has to carry them for the disposition entry point to run.
    shutil.copy(REPO_ROOT / "scripts/silo_store.py", gate_work / "scripts/silo_store.py")
    shutil.copy(REPO_ROOT / "scripts/silo_exec.sh", gate_work / "scripts/silo_exec.sh")
    shutil.copy(REPO_ROOT / "scripts/archive_failure_reason.py", gate_work / "scripts/archive_failure_reason.py")
    (gate_work / ".github/actions/gate-disposition").mkdir(parents=True)
    (gate_work / ".github/actions/gate-aggregator").mkdir(parents=True)
    shutil.copy(
        REPO_ROOT / ".github/actions/gate-disposition/issue_receipt.py",
        gate_work / ".github/actions/gate-disposition/issue_receipt.py",
    )
    for name in ("aggregate.py", "aggregate_models.py", "disposition_projection.py", "finding_relations.py", "decision.py", "gate_io.py", "terminal_history.py", "previous_context.py", "convergence.py", "convergence_contract.py", "disposition_receipts.py", "dispositions.py", "gate_action.py", "counterevidence_argv.py", "behavior_counterevidence.py", "carry_findings.py", "rendering.py", "panel_publish.py", "arbiter_release.py"):
        shutil.copy(
            REPO_ROOT / ".github/actions/gate-aggregator" / name,
            gate_work / ".github/actions/gate-aggregator" / name,
        )
    _git("add", "-A", cwd=gate_work)
    _git("commit", "-qm", "gate tools", cwd=gate_work)
    gate_sha = _git("rev-parse", "HEAD", cwd=gate_work)
    gate_bare = upstream / f"{GATE_REPOSITORY}.git"
    _git("init", "--bare", "--quiet", "-b", "main", gate_bare)
    _git("push", "--quiet", gate_bare, f"{gate_sha}:refs/heads/main", cwd=gate_work)
    gate_tree = _git("rev-parse", f"{gate_sha}^{{tree}}", cwd=gate_work)
    gate_other_sha = _git("commit-tree", gate_tree, "-m", "other gate commit", cwd=gate_work)
    _git("push", "--quiet", gate_bare, f"{gate_other_sha}:refs/heads/other", cwd=gate_work)

    mirror_root = tmp_path / "cache/git"
    mirror_root.mkdir(parents=True)
    (mirror_root / "SOURCE-MODE").write_text("service\n")
    client = mirror_root / "git-source-prepare"
    client.write_text(CLIENT)
    client.chmod(0o755)

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    real_git = shutil.which("git")
    (bin_dir / "git").write_text(GIT_WRAPPER.format(real_git=real_git))
    (bin_dir / "curl").write_text(CURL_WRAPPER)
    for name in ("git", "curl"):
        (bin_dir / name).chmod(0o755)

    return {
        "tmp_path": tmp_path,
        "work": work,
        "upstream": upstream,
        "caller_bare": caller_bare,
        "gate_bare": gate_bare,
        "mirror_root": mirror_root,
        "bin": bin_dir,
        "argv_log": tmp_path / "argv.log",
        "runner_temp": tmp_path / "runner-temp",
        "base_sha": base_sha,
        "head_sha": head_sha,
        "merge_sha": merge_sha,
        "sibling_sha": sibling_sha,
        "gate_sha": gate_sha,
        "gate_other_sha": gate_other_sha,
    }


def _env(host, workspace: Path, **overrides: str) -> dict[str, str]:
    env = os.environ.copy()
    env.update(GIT_ENV)
    env.update({
        "PATH": f"{host['bin']}{os.pathsep}{env['PATH']}",
        "GATE_ARGV_LOG": str(host["argv_log"]),
        "GATE_HUB_GIT_MIRROR_DIR": str(host["mirror_root"]),
        "GATE_FAKE_UPSTREAM": str(host["upstream"]),
        "RUNNER_TEMP": str(host["runner_temp"]),
        "GITHUB_WORKSPACE": str(workspace),
        "GITHUB_REPOSITORY": REPOSITORY,
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_API_URL": "https://api.github.com",
        "GITHUB_SHA": host["merge_sha"],
        "GITHUB_REF": "refs/pull/1/merge",
        "GITHUB_OUTPUT": str(host["tmp_path"] / "github-output"),
        "GATE_GITHUB_TOKEN": "fixture-token",
        "GATE_SOURCE_BUDGET_SECS": "20",
        "GATE_NET_RETRY_ATTEMPTS": "3",
        "GATE_NET_RETRY_BACKOFF_SECS": "5 15",
        "GATE_NET_ATTEMPT_TIMEOUT_SECS": "25",
    })
    env.update(overrides)
    host["runner_temp"].mkdir(parents=True, exist_ok=True)
    return env


def _run_bash(script: str, env: dict[str, str], *extra_env_script: str) -> subprocess.CompletedProcess:
    prelude = "\n".join(extra_env_script)
    return subprocess.run(
        ["bash", "-euo", "pipefail", "-c", f"{prelude}\n{script}"],
        env=env, capture_output=True, text=True, timeout=180,
    )


def _script(name: str, workflow: str = "gate-v2") -> str:
    raw = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    return raw["env"][name]


def _script_env(env: dict[str, str]) -> None:
    for name in (
        "GATE_SOURCE_DECIDE_SCRIPT",
        "GATE_SOURCE_PREPARE_SCRIPT",
        "GATE_SOURCE_BOOTSTRAP_SCRIPT",
        "GATE_CHECKOUT_MIRROR_SCRIPT",
    ):
        env[name] = _script(name)


def _disposition_env() -> dict:
    return yaml.safe_load(DISPOSITION_WORKFLOW.read_text(encoding="utf-8"))["env"]


def _disposition_step(name: str) -> dict:
    raw = yaml.safe_load(DISPOSITION_WORKFLOW.read_text(encoding="utf-8"))
    return next(s for s in raw["jobs"]["control"]["steps"] if s.get("name") == name)


def _disposition_checkout(source_host, workspace: Path, **overrides: str) -> tuple[subprocess.CompletedProcess, dict[str, str]]:
    """Run the disposition workflow's real checkout step.

    The step's own `env` block and its own `run` body are the producer: nothing
    here re-derives the sparse list, the helper invocation or the script text.
    Only the GitHub expressions are resolved to fixture values, and the
    workflow-level env is injected the way the runner injects it.
    """
    step = _disposition_step("Checkout disposition producer")
    env = _env(
        source_host, workspace,
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
    )
    for key, value in (step.get("env") or {}).items():
        if not str(value).startswith("${{"):
            env[key] = value
    workflow_env = _disposition_env()
    env["GATE_SOURCE_DECIDE_SCRIPT"] = workflow_env["GATE_SOURCE_DECIDE_SCRIPT"]
    env["GATE_SOURCE_BOOTSTRAP_SCRIPT"] = workflow_env["GATE_SOURCE_BOOTSTRAP_SCRIPT"]
    env.update(overrides)
    return _run_bash(step["run"], env), env


def _marker(stdout: str) -> dict:
    line = next(line for line in stdout.splitlines() if line.startswith("GATE-SOURCE-V1 "))
    return json.loads(line.removeprefix("GATE-SOURCE-V1 "))


def _argv(host) -> list[str]:
    if not host["argv_log"].exists():
        return []
    return host["argv_log"].read_text(encoding="utf-8").splitlines()


def _network_argv(host) -> list[str]:
    """Anything that could have talked to GitHub: a fetch/pull over the network,
    or a Contents API curl.  `git remote add origin <url>` is a local config write
    and is deliberately not counted."""
    mirror = str(host["mirror_root"])
    return [
        line for line in _argv(host)
        if line.startswith(("curl", "git pull"))
        or ("fetch" in line and mirror not in line)
    ]


def _source_mode(host, value: str | None) -> None:
    path = host["mirror_root"] / "SOURCE-MODE"
    if value is None:
        path.unlink()
    else:
        path.write_text(value)


def _extraheader(workspace: Path) -> str | None:
    completed = subprocess.run(
        ["git", "config", "--local", "--get", "http.https://github.com/.extraheader"],
        cwd=workspace, env={**os.environ, **GIT_ENV}, capture_output=True, text=True,
    )
    return completed.stdout.strip() if completed.returncode == 0 else None


def test_sparse_tool_checkout_service_clears_a_stale_dest(source_host):
    """Non-workspace-root dests owe the same guarantee (e.g. `_gate-classify-src`)."""
    workspace = source_host["tmp_path"] / "workspace"
    stale_dest = workspace / "_gate-action-src"
    stale_dest.mkdir(parents=True)
    (stale_dest / "leftover.txt").write_text("stale\n")
    (stale_dest / "stale-dir").mkdir()
    (stale_dest / "stale-dir" / "nested.txt").write_text("stale\n")
    env = _env(
        source_host, workspace,
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
        GATE_CHECKOUT_PATH="_gate-action-src",
        GATE_CHECKOUT_SPARSE="scripts/gate_source.py\nscripts/gate_bounded_retry.py\n",
    )
    _script_env(env)

    run = _run_bash(
        'bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"\n'
        'python3 "${RUNNER_TEMP}/gate_bounded_retry.py" checkout',
        env,
    )

    assert run.returncode == 0, f"{run.stderr}\n{run.stdout}"
    assert not (stale_dest / "leftover.txt").exists()
    assert not (stale_dest / "stale-dir").exists()
    assert _git("rev-parse", "HEAD", cwd=stale_dest) == source_host["gate_sha"]
    assert _network_argv(source_host) == []


def test_disposition_checkout_service_materializes_the_declared_subdirectory(source_host):
    """gate#278: the disposition entry point must name a dest below the workspace.

    `gate_source.checkout_from_environment` rejects an empty or "." path, so a
    disposition step without GATE_CHECKOUT_PATH fails the whole job before any
    Silo work happens.  This runs the workflow's real step against a real
    service-mode mirror and asserts where the files actually land.
    """
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()

    run, env = _disposition_checkout(source_host, workspace)

    # Fail on the step's own exit status first: that is what names the real
    # SOURCE-* code the runner would print.
    assert run.returncode == 0, f"{run.stderr}\n{run.stdout}"
    declared = env.get("GATE_CHECKOUT_PATH", "")
    assert declared and declared != ".", "disposition checkout must declare a subdirectory"
    dest = workspace / declared
    assert _git("rev-parse", "HEAD", cwd=dest) == source_host["gate_sha"]
    for line in env["GATE_CHECKOUT_SPARSE"].splitlines():
        sparse_path = line.strip()
        assert sparse_path and (dest / sparse_path).is_file(), sparse_path
    producer_probe = subprocess.run(
        [sys.executable, str(dest / ".github/actions/gate-disposition/issue_receipt.py"), "--help"],
        cwd=workspace, capture_output=True, text=True, timeout=30,
    )
    assert producer_probe.returncode == 0, producer_probe.stderr
    # The workspace root stays the domain of actions/checkout.
    assert not (workspace / "scripts" / "silo_store.py").exists()
    assert not (workspace / ".github").exists()
    assert _network_argv(source_host) == []


def test_aggregator_loads_argv_contract_from_real_sparse_checkout(source_host):
    raw = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    step = next(
        item
        for item in raw["jobs"]["primary"]["steps"]
        if item.get("id") == "primary-silo-source"
    )
    workspace = source_host["tmp_path"] / "aggregator-workspace"
    workspace.mkdir()
    github_env = source_host["tmp_path"] / "github-env"
    env = _env(
        source_host, workspace,
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
        GATE_CHECKOUT_PATH=step["env"]["GATE_CHECKOUT_PATH"],
        GATE_CHECKOUT_SPARSE=step["env"]["GATE_CHECKOUT_SPARSE"],
        GITHUB_ENV=str(github_env),
    )
    _script_env(env)
    checkout = _run_bash(step["run"], env)
    assert checkout.returncode == 0, f"{checkout.stderr}\n{checkout.stdout}"
    sparse_root = source_host["runner_temp"] / "_gate-silo-src"
    assert not (workspace / "_gate-silo-src").exists()
    assert _git("rev-parse", "HEAD", cwd=sparse_root) == source_host["gate_sha"]
    assert github_env.read_bytes() == (
        f"SILO_STORE={sparse_root}/scripts/silo_store.py\n"
        f"SILO_EXEC={sparse_root}/scripts/silo_exec.sh\n"
    ).encode()
    aggregate_probe = subprocess.run(
        [sys.executable, str(sparse_root / ".github/actions/gate-aggregator/aggregate.py"), "--help"],
        cwd=workspace, env=env, capture_output=True, text=True, timeout=30,
    )
    assert aggregate_probe.returncode == 0, aggregate_probe.stderr
    packed_script = sparse_root / "scripts/pack_raw_evidence.py"
    assert packed_script.read_bytes() == (REPO_ROOT / "scripts/pack_raw_evidence.py").read_bytes()
    assert _network_argv(source_host) == []


def test_disposition_checkout_origin_mode_materializes_the_same_subdirectory(source_host):
    """The same declared subdirectory has to work on a host that never declared
    `service`: the origin branch must not fall back to the workspace root."""
    _source_mode(source_host, "origin\n")
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    # On an origin host the bootstrap script's `curl` is the only way the helper
    # reaches RUNNER_TEMP, and the fixture's curl refuses to reach the network;
    # put the real helper where the step's own argv expects it.
    runner_temp = source_host["tmp_path"] / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    shutil.copy(BOUNDED_RETRY, runner_temp / "gate_bounded_retry.py")

    run, env = _disposition_checkout(
        source_host, workspace,
        GATE_CHECKOUT_ORIGIN_URL=str(source_host["gate_bare"]),
    )

    # Fail on the step's own exit status first: that is what names the real
    # SOURCE-* code the runner would print.
    assert run.returncode == 0, f"{run.stderr}\n{run.stdout}"
    declared = env.get("GATE_CHECKOUT_PATH", "")
    assert declared and declared != ".", "disposition checkout must declare a subdirectory"
    dest = workspace / declared
    assert _git("rev-parse", "HEAD", cwd=dest) == source_host["gate_sha"]
    for line in env["GATE_CHECKOUT_SPARSE"].splitlines():
        sparse_path = line.strip()
        assert sparse_path and (dest / sparse_path).is_file(), sparse_path
    assert not (workspace / ".git").exists()
    assert not (workspace / "scripts" / "silo_store.py").exists()


def test_workflow_sha_tool_bootstrap_never_persists_credentials(source_host):
    """The ten workflow_sha tool bootstraps never had credentials in `.git/config`
    (gate_bounded_retry fetches through a temporary GIT_CONFIG_GLOBAL it deletes),
    so the service path must not add one there."""
    workspace = source_host["tmp_path"] / "workspace"
    env = _env(
        source_host, workspace,
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
        GATE_CHECKOUT_PATH="_gate-action-src",
    )
    _script_env(env)

    run = _run_bash(
        'bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"\n'
        'python3 "${RUNNER_TEMP}/gate_bounded_retry.py" checkout',
        env,
    )

    assert run.returncode == 0, f"{run.stderr}\n{run.stdout}"
    assert _extraheader(workspace / "_gate-action-src") is None
    assert "fixture-token" not in run.stdout
    assert "fixture-token" not in run.stderr


def test_workflow_sha_sparse_checkout_service_pins_and_keeps_paths(source_host):
    workspace = source_host["tmp_path"] / "workspace"
    env = _env(
        source_host, workspace,
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
        GATE_CHECKOUT_PATH="_gate-action-src",
        GATE_CHECKOUT_SPARSE="scripts/gate_source.py\nscripts/gate_bounded_retry.py\n",
    )
    _script_env(env)

    run = _run_bash(
        'bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"\n'
        'python3 "${RUNNER_TEMP}/gate_bounded_retry.py" checkout',
        env,
    )

    assert run.returncode == 0, f"{run.stderr}\n{run.stdout}"
    dest = workspace / "_gate-action-src"
    assert _git("rev-parse", "HEAD", cwd=dest) == source_host["gate_sha"]
    assert not (dest / "scripts/unrelated.py").exists()
    for name in ("gate_source.py", "gate_bounded_retry.py"):
        assert (dest / "scripts" / name).read_bytes() == (REPO_ROOT / "scripts" / name).read_bytes()
        assert (source_host["runner_temp"] / name).read_bytes() == (REPO_ROOT / "scripts" / name).read_bytes()
    assert _network_argv(source_host) == []


def test_tool_bootstrap_service_reads_pinned_scripts_from_the_mirror(source_host):
    env = _env(
        source_host, source_host["tmp_path"] / "workspace",
        GATE_FAKE_CLIENT_NOISE="1",
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
    )
    _script_env(env)

    run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"', env)

    assert run.returncode == 0, f"{run.stderr}\n{run.stdout}"
    pinned = subprocess.run(
        ["git", "--git-dir", str(source_host["gate_bare"]), "cat-file", "blob",
         f"{source_host['gate_sha']}:scripts/gate_source.py"],
        env={**os.environ, **GIT_ENV}, check=True, capture_output=True,
    ).stdout
    assert (source_host["runner_temp"] / "gate_source.py").read_bytes() == pinned
    assert (source_host["runner_temp"] / "gate_bounded_retry.py").is_file()
    assert not _network_argv(source_host)


def test_advisory_and_preflight_service_fetch_absent_base_from_the_mirror(source_host):
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    _git("init", "-q", cwd=workspace)
    _git("remote", "add", "origin", str(source_host["caller_bare"]), cwd=workspace)
    _git("fetch", "--no-tags", str(source_host["caller_bare"]),
         f"{source_host['merge_sha']}:refs/demand/merge", cwd=workspace)
    _git("checkout", "-q", "--force", "FETCH_HEAD", cwd=workspace)
    assert not (workspace / ".git/shallow").exists()
    env = _env(source_host, workspace, GITHUB_REPOSITORY=REPOSITORY)
    _script_env(env)

    advisory_run = subprocess.run(
        ["python3", str(ADVISORY),
         "--base-sha", source_host["sibling_sha"],
         "--head-sha", source_host["merge_sha"],
         "--lcov-path", "coverage/lcov.info"],
        env=env, cwd=workspace, capture_output=True, text=True, timeout=180,
    )
    assert advisory_run.returncode == 0, f"{advisory_run.stderr}\n{advisory_run.stdout}"
    assert _git("cat-file", "-e", f"{source_host['sibling_sha']}^{{commit}}", cwd=workspace) == ""
    assert any(str(source_host["mirror_root"]) in line for line in _argv(source_host))
    assert _network_argv(source_host) == []


def test_advisory_service_pulls_base_into_a_shallow_checkout(source_host):
    """Caller checkout is `actions/checkout` fetch-depth 1 again, so the workspace
    is a SHALLOW repo whose HEAD is the synthetic merge commit and whose base is
    absent.  The advisory's service 补拉 must supply the missing objects so
    `git diff base head` matches the upstream diff — no origin fetch, no curl."""
    workspace = source_host["tmp_path"] / "workspace"
    subprocess.run(
        ["git", "clone", "--quiet", "--depth", "1", "--no-local", "--branch", "pr-1-merge",
         str(source_host["caller_bare"]), str(workspace)],
        env={**os.environ, **GIT_ENV}, check=True, capture_output=True, text=True,
    )
    _git("remote", "set-url", "origin", f"https://github.com/{REPOSITORY}", cwd=workspace)
    assert _git("rev-parse", "HEAD", cwd=workspace) == source_host["merge_sha"]
    assert _git("rev-parse", "--is-shallow-repository", cwd=workspace) == "true"
    env = _env(source_host, workspace, GITHUB_REPOSITORY=REPOSITORY)
    _script_env(env)

    advisory_run = subprocess.run(
        ["python3", str(ADVISORY),
         "--base-sha", source_host["base_sha"],
         "--head-sha", source_host["merge_sha"],
         "--lcov-path", "coverage/lcov.info"],
        env=env, cwd=workspace, capture_output=True, text=True, timeout=180,
    )

    assert advisory_run.returncode == 0, f"{advisory_run.stderr}\n{advisory_run.stdout}"
    names = _git("diff", "--name-only", source_host["base_sha"], source_host["merge_sha"],
                 cwd=workspace).splitlines()
    upstream = subprocess.run(
        ["git", "--git-dir", str(source_host["caller_bare"]), "diff", "--name-only",
         source_host["base_sha"], source_host["merge_sha"]],
        env={**os.environ, **GIT_ENV}, check=True, capture_output=True, text=True,
    ).stdout.splitlines()
    assert names == upstream
    assert _network_argv(source_host) == []


def test_ensure_commits_borrows_mirror_objects_without_a_fetch(source_host, monkeypatch):
    """ensure_commits borrows the mirror's objects through alternates instead of
    fetching (gate-hub#1422 G1): a local fetch's cost is upload-pack re-deltaing
    the whole closure when the checkout shares no history.  Locked here: both
    endpoints resolvable and the diff matches upstream, the workspace is not
    shallow, the removed production fetch's argv fingerprint is gone, and the
    alternates line stays a single idempotent entry across repeated calls."""
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    _git("init", "-q", cwd=workspace)
    _git("remote", "add", "origin", str(source_host["caller_bare"]), cwd=workspace)
    _git("fetch", "--no-tags", str(source_host["caller_bare"]),
         f"{source_host['merge_sha']}:refs/demand/merge", cwd=workspace)
    _git("checkout", "-q", "--force", "FETCH_HEAD", cwd=workspace)
    assert not (workspace / ".git/shallow").exists()
    env = _env(source_host, workspace, GITHUB_REPOSITORY=REPOSITORY)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    gate_source.ensure_commits(
        workspace, REPOSITORY, source_host["base_sha"], source_host["sibling_sha"]
    )
    gate_source.ensure_commits(
        workspace, REPOSITORY, source_host["base_sha"], source_host["sibling_sha"]
    )

    alternates_path = workspace / ".git/objects/info/alternates"
    alternates = alternates_path.read_text(encoding="utf-8") if alternates_path.exists() else ""
    mirror_objects = str(source_host["mirror_root"] / f"{REPOSITORY}.git" / "objects")
    assert alternates.splitlines().count(mirror_objects) == 1
    for sha in (source_host["base_sha"], source_host["sibling_sha"]):
        _git("cat-file", "-e", f"{sha}^{{commit}}", cwd=workspace)
    names = _git("diff", "--name-only", source_host["base_sha"],
                 source_host["sibling_sha"], cwd=workspace).splitlines()
    upstream = subprocess.run(
        ["git", "--git-dir", str(source_host["caller_bare"]), "diff", "--name-only",
         source_host["base_sha"], source_host["sibling_sha"]],
        env={**os.environ, **GIT_ENV}, check=True, capture_output=True, text=True,
    ).stdout.splitlines()
    assert names == upstream
    assert _git("rev-parse", "--is-shallow-repository", cwd=workspace) == "false"
    assert not any(
        "fetch --no-tags --no-recurse-submodules" in line for line in _argv(source_host)
    )
    assert _network_argv(source_host) == []


def test_ensure_commits_fails_loud_when_mirror_objects_cannot_be_borrowed(source_host, monkeypatch):
    """An unwritable alternates path is FETCH_FAILED, not a silent half-success."""
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    _git("init", "-q", cwd=workspace)
    (workspace / ".git/objects/info/alternates").mkdir(parents=True)
    env = _env(source_host, workspace, GITHUB_REPOSITORY=REPOSITORY)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(gate_source.SourceError) as error:
        gate_source.ensure_commits(
            workspace, REPOSITORY, source_host["base_sha"], source_host["sibling_sha"]
        )

    assert error.value.code == gate_source.FETCH_FAILED
    assert _network_argv(source_host) == []


def test_preflight_action_uses_the_service_for_an_absent_base(source_host, monkeypatch):
    base_sha = source_host["base_sha"]
    tree = _git("rev-parse", f"{base_sha}^{{tree}}", cwd=source_host["work"])
    advanced_base = _git("commit-tree", tree, "-p", base_sha, "-m", "base advanced", cwd=source_host["work"])
    _git("push", "--quiet", str(source_host["caller_bare"]), f"{advanced_base}:refs/heads/base", cwd=source_host["work"])
    assert _git("--git-dir", str(source_host["caller_bare"]), "for-each-ref", "--points-at", base_sha, "--format=%(refname)", "refs/heads") == ""
    workspace = source_host["tmp_path"] / "workspace"
    _git("clone", "--quiet", "--depth", "1", "--no-local", "--branch", "pr-1-merge", str(source_host["caller_bare"]), str(workspace))
    _git("remote", "set-url", "origin", f"https://github.com/{REPOSITORY}", cwd=workspace)
    assert _git("rev-parse", "--is-shallow-repository", cwd=workspace) == "true"
    assert subprocess.run(["git", "cat-file", "-e", f"{base_sha}^{{commit}}"], cwd=workspace, check=False).returncode != 0
    env = _env(source_host, workspace)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(workspace)
    spec = importlib.util.spec_from_file_location("preflight_service", PREFLIGHT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    import unittest.mock
    ensure = unittest.mock.Mock(wraps=module.ensure_commits)
    monkeypatch.setattr(module, "ensure_commits", ensure)
    module.ensure_review_commits(workspace, source_host["head_sha"], base_sha, advanced_base)
    assert ensure.call_args_list[0].args == (workspace, REPOSITORY, source_host["head_sha"], base_sha)
    assert ensure.call_args_list[1].args == (workspace, REPOSITORY, advanced_base, source_host["head_sha"])
    for sha in (base_sha, advanced_base, source_host["head_sha"]):
        assert _git("cat-file", "-e", f"{sha}^{{commit}}", cwd=workspace) == ""
    assert _network_argv(source_host) == []


@pytest.mark.parametrize(
    ("declaration", "expected_code"),
    (
        (None, gate_source.MODE_UNREADABLE),
        ("", gate_source.MODE_INVALID),
        ("service\norigin\n", gate_source.MODE_INVALID),
        ("mirror\n", gate_source.MODE_INVALID),
        ("service \n", gate_source.MODE_INVALID),
    ),
)
def test_broken_source_mode_declaration_is_a_hard_failure(source_host, declaration, expected_code):
    _source_mode(source_host, declaration)
    env = _env(
        source_host, source_host["tmp_path"] / "workspace",
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
    )
    _script_env(env)

    run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"', env)

    assert run.returncode != 0
    assert expected_code in run.stderr
    assert _argv(source_host) == []


def test_service_mode_is_required_for_every_service_operation(source_host, monkeypatch):
    monkeypatch.setenv("GATE_HUB_GIT_MIRROR_DIR", str(source_host["mirror_root"]))
    _source_mode(source_host, "origin\n")
    with pytest.raises(gate_source.SourceError) as error:
        gate_source.checkout(REPOSITORY, source_host["merge_sha"], source_host["tmp_path"] / "nope")
    assert error.value.code == gate_source.MODE_NOT_SERVICE


def test_client_failure_is_fatal_and_never_reaches_origin(source_host):
    """A failed client (rc!=0) is reported as CLIENT-FAILED with its real exit
    code and the raw protocol line; the failure reply's own fields are the
    producer's business, so no SOURCE-CLIENT-CONTRACT may appear."""
    env = _env(
        source_host, source_host["tmp_path"] / "workspace",
        GATE_FAKE_CLIENT="fail",
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
    )
    _script_env(env)

    run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"', env)

    assert run.returncode != 0
    assert gate_source.CLIENT_FAILED in run.stderr
    assert "exit=3" in run.stderr
    assert "SOURCE-SERVICE-UNAVAILABLE" in run.stderr
    assert gate_source.CLIENT_CONTRACT not in run.stderr
    assert _network_argv(source_host) == []
    assert not (source_host["runner_temp"] / "gate_source.py").exists()
    assert not (source_host["runner_temp"] / "gate_bounded_retry.py").exists()


def test_client_contract_violation_is_rejected(source_host):
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    env = _env(source_host, workspace, GATE_FAKE_CLIENT="garbage",
               GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
               GATE_CHECKOUT_REF=source_host["gate_sha"])
    _script_env(env)

    run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"', env)

    assert run.returncode != 0
    assert gate_source.CLIENT_CONTRACT in run.stderr
    assert not (source_host["runner_temp"] / "gate_source.py").exists()


# Success-path (rc=0) replies this repo rejects: broken protocol framing or an
# unusable `source`.  status/repository/commit_sha are NOT on the list — the
# client verified them and the demand-ref fetch below is the real guard — so
# those mismatches moved to the accepted-replies test.
BAD_CLIENT_REPLIES = ("duplicate", "invalid-json", "invalid-source")

# Producer breaches that the consumer deliberately does not police: the exit
# code already said success and the consumer only reads `source`.
UNCONSUMED_FIELD_REPLIES = ("error-status", "wrong-repository", "wrong-commit")


@pytest.mark.parametrize("reply", BAD_CLIENT_REPLIES)
def test_bootstrap_rejects_untrusted_success_replies(source_host, reply):
    env = _env(
        source_host, source_host["tmp_path"] / "workspace",
        GATE_FAKE_CLIENT_REPLY=reply,
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
    )
    _script_env(env)

    run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"', env)

    assert run.returncode != 0
    assert gate_source.CLIENT_CONTRACT in run.stderr
    assert not (source_host["runner_temp"] / "gate_source.py").exists()
    assert not (source_host["runner_temp"] / "gate_bounded_retry.py").exists()


@pytest.mark.parametrize("reply", BAD_CLIENT_REPLIES)
def test_python_client_reader_rejects_untrusted_success_replies(source_host, monkeypatch, reply):
    env = _env(
        source_host, source_host["tmp_path"] / "workspace",
        GATE_FAKE_CLIENT_REPLY=reply,
    )
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(gate_source.SourceError) as error:
        gate_source.run_client(GATE_REPOSITORY, source_host["gate_sha"], int(time.time()) + 60)

    assert error.value.code == gate_source.CLIENT_CONTRACT


@pytest.mark.parametrize("reply", UNCONSUMED_FIELD_REPLIES)
def test_python_client_reader_ignores_fields_it_does_not_consume(source_host, monkeypatch, reply):
    """rc=0 is the verdict: a contradictory `status` or an echo mismatch on
    repository/commit_sha cannot turn a successful client into a failure."""
    env = _env(
        source_host, source_host["tmp_path"] / "workspace",
        GATE_FAKE_CLIENT_REPLY=reply,
    )
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    payload = gate_source.run_client(GATE_REPOSITORY, source_host["gate_sha"], int(time.time()) + 60)

    assert payload["source"] == "cold"


@pytest.mark.parametrize("reply", UNCONSUMED_FIELD_REPLIES)
def test_bootstrap_ignores_fields_it_does_not_consume(source_host, reply):
    """The inline shell fragment is bound by the same consumer principle."""
    env = _env(
        source_host, source_host["tmp_path"] / "workspace",
        GATE_FAKE_CLIENT_REPLY=reply,
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
    )
    _script_env(env)

    run = _run_bash(
        'bash -euo pipefail -c \'eval "$GATE_SOURCE_DECIDE_SCRIPT"; '
        'eval "$GATE_SOURCE_PREPARE_SCRIPT"; gate_source_prepare\'',
        env,
    )

    assert run.returncode == 0, f"{run.stderr}\n{run.stdout}"


def test_python_client_reader_ignores_nonprotocol_stderr(source_host, monkeypatch):
    env = _env(
        source_host, source_host["tmp_path"] / "workspace",
        GATE_FAKE_CLIENT_NOISE="1",
    )
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    payload = gate_source.run_client(GATE_REPOSITORY, source_host["gate_sha"], int(time.time()) + 60)

    assert payload["status"] == "ready"


def test_bootstrap_rejects_a_demand_ref_for_another_commit(source_host):
    env = _env(
        source_host, source_host["tmp_path"] / "workspace",
        GATE_FAKE_DEMAND_REF_TARGET="refs/heads/other",
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
    )
    _script_env(env)

    run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"', env)

    assert run.returncode != 0
    assert gate_source.PIN_MISMATCH in run.stderr
    assert not (source_host["runner_temp"] / "gate_source.py").exists()
    assert not (source_host["runner_temp"] / "gate_bounded_retry.py").exists()


def test_python_checkout_rejects_a_demand_ref_for_another_commit(source_host, monkeypatch):
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    env = _env(
        source_host, workspace,
        GATE_FAKE_DEMAND_REF_TARGET="refs/heads/sibling",
    )
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(gate_source.SourceError) as error:
        gate_source.checkout(REPOSITORY, source_host["head_sha"], workspace)

    assert error.value.code == gate_source.PIN_MISMATCH
    assert not any(
        f"fetch --no-tags --no-recurse-submodules {source_host['mirror_root']}/{REPOSITORY}.git" in line
        for line in _argv(source_host)
    )
    assert _network_argv(source_host) == []


def test_consumer_never_calls_the_client_under_the_read_lock(source_host):
    """The host writer takes consume.lock exclusively; a shared lock held across
    the client call would deadlock, so the client itself asserts it can write."""
    env = _env(
        source_host, source_host["tmp_path"] / "workspace",
        GATE_FAKE_CLIENT_PROBE_LOCK="1",
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
    )
    _script_env(env)

    for _ in range(2):
        run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"', env)

        assert run.returncode == 0, f"{run.stderr}\n{run.stdout}"


def test_python_client_reader_rejects_an_unready_status(source_host, monkeypatch):
    env = _env(source_host, source_host["tmp_path"] / "workspace", GATE_FAKE_CLIENT="unready")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(gate_source.SourceError) as error:
        gate_source.run_client(GATE_REPOSITORY, source_host["gate_sha"], int(time.time()) + 60)
    assert error.value.code == gate_source.CLIENT_CONTRACT


def test_unknown_commit_from_the_client_is_fatal(source_host):
    env = _env(source_host, source_host["tmp_path"] / "workspace",
               GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
               GATE_CHECKOUT_REF="a" * 40)
    _script_env(env)

    run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"', env)

    assert run.returncode != 0
    assert gate_source.CLIENT_FAILED in run.stderr
    assert "exit=4" in run.stderr
    assert "SOURCE-PREPARE-FAILED" in run.stderr
    assert gate_source.CLIENT_CONTRACT not in run.stderr


def test_client_crash_without_protocol_line_reports_exit_code(source_host):
    """rc!=0 with no protocol line at all still names the exit code."""
    env = _env(
        source_host, source_host["tmp_path"] / "workspace",
        GATE_FAKE_CLIENT="crash",
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
    )
    _script_env(env)

    run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"', env)

    assert run.returncode != 0
    assert gate_source.CLIENT_FAILED in run.stderr
    assert "exit=1" in run.stderr
    assert "no GIT-SOURCE-PREPARE-V1 line" in run.stderr
    assert gate_source.CLIENT_CONTRACT not in run.stderr


def test_client_deadline_exceeded_reaches_the_annotation(source_host):
    """The producer's real failure code (rc=8) must survive to the log."""
    env = _env(
        source_host, source_host["tmp_path"] / "workspace",
        GATE_FAKE_CLIENT="deadline",
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
    )
    _script_env(env)

    run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"', env)

    assert run.returncode != 0
    assert gate_source.CLIENT_FAILED in run.stderr
    assert "exit=8" in run.stderr
    assert "SOURCE-DEADLINE-EXCEEDED" in run.stderr
    assert gate_source.CLIENT_CONTRACT not in run.stderr


def test_bootstrap_truncates_long_failure_lines(source_host):
    """The shell fragment truncates the raw protocol line to 512 chars and
    never validates the failure reply's fields."""
    env = _env(
        source_host, source_host["tmp_path"] / "workspace",
        GATE_FAKE_CLIENT="long",
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
    )
    _script_env(env)

    run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"', env)

    assert run.returncode != 0
    assert gate_source.CLIENT_FAILED in run.stderr
    assert gate_source.CLIENT_CONTRACT not in run.stderr
    failed = next(line for line in run.stderr.splitlines() if gate_source.CLIENT_FAILED in line)
    line = failed.split("line=", 1)[1]
    assert len(line) == 512
    assert line.startswith("GIT-SOURCE-PREPARE-V1 {")


def test_python_client_failure_carries_the_exit_code_and_raw_line(source_host, monkeypatch):
    env = _env(source_host, source_host["tmp_path"] / "workspace", GATE_FAKE_CLIENT="fail")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(gate_source.SourceError) as error:
        gate_source.run_client(GATE_REPOSITORY, source_host["gate_sha"], int(time.time()) + 60)
    assert error.value.code == gate_source.CLIENT_FAILED
    assert "exit=3" in error.value.detail
    assert "SOURCE-SERVICE-UNAVAILABLE" in error.value.detail


def test_python_client_failure_truncates_long_protocol_lines(source_host, monkeypatch):
    """A >512-char protocol line is truncated in the failure detail; the extra
    unknown key is not validated, only printed."""
    env = _env(source_host, source_host["tmp_path"] / "workspace", GATE_FAKE_CLIENT="long")
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises(gate_source.SourceError) as error:
        gate_source.run_client(GATE_REPOSITORY, source_host["gate_sha"], int(time.time()) + 60)
    assert error.value.code == gate_source.CLIENT_FAILED
    line = error.value.detail.split("line=", 1)[1]
    assert len(line) == 512
    assert line.startswith("GIT-SOURCE-PREPARE-V1 {")


def _held_lock(source_host, repository: str) -> Path:
    """An exclusive hold on `repository`'s consume lock."""
    mirror_repo = source_host["mirror_root"] / f"{repository}.git"
    if not mirror_repo.exists():
        _git("init", "--bare", "--quiet", str(mirror_repo))
    lock = mirror_repo / "consume.lock"
    lock.touch()
    return lock


INVALID_DECLARATIONS = [
    b"service\n\n", b"service", b"service\r\n", b" service\n", b"service \n",
    b"Origin\n", b"service\norigin\n", b"",
]
INVALID_IDS = [
    "extra-blank-line", "no-final-newline", "crlf", "leading-space", "trailing-space",
    "wrong-case", "two-lines", "empty",
]


@pytest.mark.parametrize("payload", INVALID_DECLARATIONS, ids=INVALID_IDS)
def test_shell_declaration_is_byte_exact(payload, source_host):
    """`$(cat)` would swallow trailing newlines; the workflow's real bash must not."""
    mirror_root = source_host["mirror_root"]
    (mirror_root / "SOURCE-MODE").write_bytes(payload)
    env = _env(source_host, source_host["tmp_path"] / "workspace")
    _script_env(env)

    run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_DECIDE_SCRIPT"', env)

    assert run.returncode != 0, f"{payload!r} was accepted: {run.stdout}"
    assert gate_source.MODE_INVALID in run.stderr
    assert not (source_host["runner_temp"] / "gate-source-mode").exists()


@pytest.mark.parametrize("payload,mode", [(b"service\n", "service"), (b"origin\n", "origin")])
def test_shell_declaration_accepts_only_the_two_exact_files(payload, mode, source_host):
    mirror_root = source_host["mirror_root"]
    (mirror_root / "SOURCE-MODE").write_bytes(payload)
    env = _env(source_host, source_host["tmp_path"] / "workspace")
    _script_env(env)

    run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_DECIDE_SCRIPT"', env)

    assert run.returncode == 0, f"{run.stderr}\n{run.stdout}"
    assert (source_host["runner_temp"] / "gate-source-mode").read_bytes() == f"{mode}\n".encode("ascii")


@pytest.mark.parametrize("payload", INVALID_DECLARATIONS, ids=INVALID_IDS)
def test_python_declaration_matches_the_shell_verdict(payload, source_host, monkeypatch):
    mirror_root = source_host["mirror_root"]
    (mirror_root / "SOURCE-MODE").write_bytes(payload)
    monkeypatch.setenv("GATE_HUB_GIT_MIRROR_DIR", str(mirror_root))
    with pytest.raises(gate_source.SourceError) as error:
        gate_source.declared_mode()
    assert error.value.code == gate_source.MODE_INVALID


def test_shell_lock_waits_only_on_what_is_left_of_the_budget(source_host):
    """The client ate the budget: the lock must not be granted a fresh full one."""
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    env = _env(
        source_host, workspace,
        GATE_SOURCE_BUDGET_SECS="3",
        GATE_FAKE_CLIENT_SLEEP="2",
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
    )
    _script_env(env)
    lock = _held_lock(source_host, GATE_REPOSITORY)
    handle = os.open(lock, os.O_RDONLY)
    fcntl.flock(handle, fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"', env)
        elapsed = time.monotonic() - started
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        os.close(handle)

    assert run.returncode != 0
    # 2s client + 1s left: a fresh 3s budget would spend until ~5s.
    assert elapsed < 4.0, f"waited {elapsed:.2f}s"
    assert gate_source.LOCK_TIMEOUT in run.stderr or gate_source.DEADLINE_EXCEEDED in run.stderr


def test_python_lock_waits_only_on_what_is_left_of_the_budget(source_host, monkeypatch):
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    for name, value in _env(source_host, workspace).items():
        if name.startswith(("GATE_", "GITHUB_", "RUNNER_")):
            monkeypatch.setenv(name, value)
    monkeypatch.setenv("GATE_FAKE_CLIENT_SLEEP", "4.5")
    lock = _held_lock(source_host, REPOSITORY)
    handle = os.open(lock, os.O_RDONLY)
    fcntl.flock(handle, fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        with pytest.raises(gate_source.SourceError) as error:
            gate_source.checkout(
                REPOSITORY, source_host["merge_sha"], workspace, timeout=5,
            )
        elapsed = time.monotonic() - started
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        os.close(handle)

    # One 5s budget, a client that spends 4.5s of it, and a lock nobody releases:
    # every later step used to be handed the full budget or `max(1, remaining)`
    # seconds of its own, so this ran past 5s.
    # Either literal is fine; the wall clock is what pins the budget.
    # The lock loop polls at 50ms, so the deadline can be detected up to one
    # poll interval late; 5.5 leaves that slack while the pre-fix code (fresh
    # 1s wait after a 4.5s client, ~5.6s+) stays red.
    assert error.value.code in {gate_source.DEADLINE_EXCEEDED, gate_source.LOCK_TIMEOUT}
    assert elapsed < 5.5, f"waited {elapsed:.2f}s"


def test_python_lock_timeout_stays_inside_one_budget(source_host, monkeypatch):
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    for name, value in _env(source_host, workspace).items():
        if name.startswith(("GATE_", "GITHUB_", "RUNNER_")):
            monkeypatch.setenv(name, value)
    lock = _held_lock(source_host, REPOSITORY)
    handle = os.open(lock, os.O_RDONLY)
    fcntl.flock(handle, fcntl.LOCK_EX)
    try:
        started = time.monotonic()
        with pytest.raises(gate_source.SourceError) as error:
            gate_source.checkout(
                REPOSITORY, source_host["merge_sha"], workspace, timeout=3,
            )
        elapsed = time.monotonic() - started
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        os.close(handle)

    assert error.value.code == gate_source.LOCK_TIMEOUT
    # The wait runs to the 3s budget (the old code gave up in well under a second).
    assert 1.5 <= elapsed < 4.0, f"waited {elapsed:.2f}s"


def test_lock_timeout_is_a_bounded_failure(source_host):
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    env = _env(
        source_host, workspace,
        GATE_SOURCE_BUDGET_SECS="2",
        GATE_CHECKOUT_REPOSITORY=GATE_REPOSITORY,
        GATE_CHECKOUT_REF=source_host["gate_sha"],
    )
    _script_env(env)
    subprocess.run(["bash", "-euo", "pipefail", "-c", _script("GATE_SOURCE_BOOTSTRAP_SCRIPT")],
                   env=env, capture_output=True, text=True, timeout=120)
    lock = source_host["mirror_root"] / f"{GATE_REPOSITORY}.git" / "consume.lock"
    handle = os.open(lock, os.O_RDONLY)
    fcntl.flock(handle, fcntl.LOCK_EX)
    try:
        run = _run_bash('bash -euo pipefail -c "$GATE_SOURCE_BOOTSTRAP_SCRIPT"', env)
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        os.close(handle)
    assert run.returncode != 0
    assert gate_source.LOCK_TIMEOUT in run.stderr


def test_origin_declaration_keeps_the_pre_existing_git_bounded_retry_path(source_host):
    _source_mode(source_host, "origin\n")
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    env = _env(
        source_host, workspace,
        GATE_CHECKOUT_REPOSITORY=REPOSITORY,
        GATE_CHECKOUT_REF=source_host["head_sha"],
        GATE_CHECKOUT_ORIGIN_URL=str(source_host["caller_bare"]),
    )
    (source_host["runner_temp"] / "gate-source-mode").write_text("origin\n")

    run = subprocess.run(
        ["python3", str(BOUNDED_RETRY), "checkout"], env=env, cwd=workspace,
        capture_output=True, text=True, timeout=120,
    )

    assert run.returncode == 0, f"{run.stderr}\n{run.stdout}"
    assert _git("rev-parse", "HEAD", cwd=workspace) == source_host["head_sha"]
    assert (workspace / ".git/shallow").exists()
    assert any(
        line == f"git fetch --no-tags --no-recurse-submodules --depth 1 origin {source_host['head_sha']}"
        for line in _argv(source_host)
    ), _argv(source_host)


def test_missing_mode_marker_fails_closed_instead_of_origin(source_host):
    """On a host with GATE_HUB_GIT_MIRROR_DIR set, a missing decide-step marker
    must fail closed: the old silent `origin` fallback would download from
    GitHub exactly where the declaration said `service`."""
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    env = _env(
        source_host, workspace,
        GATE_CHECKOUT_REPOSITORY=REPOSITORY,
        GATE_CHECKOUT_REF=source_host["head_sha"],
        GATE_CHECKOUT_ORIGIN_URL=str(source_host["caller_bare"]),
    )
    assert not (source_host["runner_temp"] / "gate-source-mode").exists()

    run = subprocess.run(
        ["python3", str(BOUNDED_RETRY), "checkout"], env=env, cwd=workspace,
        capture_output=True, text=True, timeout=120,
    )

    assert run.returncode != 0
    assert gate_bounded_retry.SOURCE_MODE_MARKER_UNREADABLE in run.stderr
    assert "SOURCE-MODE" in run.stderr
    assert _argv(source_host) == []


INVALID_MARKERS = [
    b"", b"service", b"service\r\n", b"origin\norigin\n", b"service \n", b"Service\n",
]
INVALID_MARKER_IDS = ["empty", "no-final-newline", "crlf", "two-lines", "trailing-space", "wrong-case"]


@pytest.mark.parametrize("payload", INVALID_MARKERS, ids=INVALID_MARKER_IDS)
def test_invalid_mode_marker_fails_closed(source_host, payload):
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    env = _env(
        source_host, workspace,
        GATE_CHECKOUT_REPOSITORY=REPOSITORY,
        GATE_CHECKOUT_REF=source_host["head_sha"],
        GATE_CHECKOUT_ORIGIN_URL=str(source_host["caller_bare"]),
    )
    (source_host["runner_temp"] / "gate-source-mode").write_bytes(payload)

    run = subprocess.run(
        ["python3", str(BOUNDED_RETRY), "checkout"], env=env, cwd=workspace,
        capture_output=True, text=True, timeout=120,
    )

    assert run.returncode != 0
    assert gate_bounded_retry.SOURCE_MODE_MARKER_INVALID in run.stderr
    assert _argv(source_host) == []


def test_unset_mirror_dir_without_marker_keeps_the_origin_checkout(source_host):
    """No env, no marker: the pre-existing origin path is unchanged."""
    workspace = source_host["tmp_path"] / "workspace"
    workspace.mkdir()
    env = _env(
        source_host, workspace,
        GATE_CHECKOUT_REPOSITORY=REPOSITORY,
        GATE_CHECKOUT_REF=source_host["head_sha"],
        GATE_CHECKOUT_ORIGIN_URL=str(source_host["caller_bare"]),
    )
    del env["GATE_HUB_GIT_MIRROR_DIR"]
    assert not (source_host["runner_temp"] / "gate-source-mode").exists()

    run = subprocess.run(
        ["python3", str(BOUNDED_RETRY), "checkout"], env=env, cwd=workspace,
        capture_output=True, text=True, timeout=120,
    )

    assert run.returncode == 0, f"{run.stderr}\n{run.stdout}"
    assert _git("rev-parse", "HEAD", cwd=workspace) == source_host["head_sha"]


def test_unset_mirror_dir_declares_origin(monkeypatch):
    monkeypatch.delenv("GATE_HUB_GIT_MIRROR_DIR", raising=False)
    assert gate_source.declared_mode() == "origin"


def test_repositories_outside_the_fleet_are_rejected(source_host, monkeypatch):
    monkeypatch.setenv("GATE_HUB_GIT_MIRROR_DIR", str(source_host["mirror_root"]))
    with pytest.raises(gate_source.SourceError) as error:
        gate_source.check_repository("someone-else/repo")
    assert error.value.code == gate_source.REPOSITORY_REJECTED
    with pytest.raises(gate_source.SourceError) as commit_error:
        gate_source.check_commit("not-a-sha")
    assert commit_error.value.code == gate_source.COMMIT_INVALID


@pytest.mark.parametrize(
    "literal",
    (
        gate_source.MIRROR_DIR_MISSING, gate_source.MODE_UNREADABLE, gate_source.MODE_INVALID,
        gate_source.MODE_NOT_SERVICE, gate_source.REPOSITORY_REJECTED, gate_source.COMMIT_INVALID,
        gate_source.CLIENT_MISSING, gate_source.CLIENT_CONTRACT, gate_source.CLIENT_FAILED,
        gate_source.DEADLINE_EXCEEDED, gate_source.LOCK_UNREADABLE, gate_source.LOCK_TIMEOUT,
        gate_source.MIRROR_UNREADABLE, gate_source.DEMAND_REF_MISSING, gate_source.FETCH_FAILED,
        gate_source.CHECKOUT_FAILED, gate_source.PIN_MISMATCH, gate_source.PATH_MISSING,
    ),
)
def test_failure_literals_are_stable_and_unique(literal):
    assert literal.startswith("SOURCE-")
    assert literal not in {"SOURCE-", "SOURCE-X"}
    assert literal == literal.strip().upper()


def test_bounded_retry_marker_literals_match_gate_source():
    """gate_bounded_retry fails with the same SOURCE-MODE-* vocabulary; the
    marker is gate_source's verdict handed across the process boundary."""
    assert gate_bounded_retry.SOURCE_MODE_MARKER_UNREADABLE == gate_source.MODE_UNREADABLE
    assert gate_bounded_retry.SOURCE_MODE_MARKER_INVALID == gate_source.MODE_INVALID
    for literal in (
        gate_bounded_retry.SOURCE_MODE_MARKER_UNREADABLE,
        gate_bounded_retry.SOURCE_MODE_MARKER_INVALID,
    ):
        assert literal.startswith("SOURCE-")
        assert literal == literal.strip().upper()


def test_pin_mismatch_is_reported_not_swallowed(source_host, monkeypatch):
    monkeypatch.setenv("GATE_HUB_GIT_MIRROR_DIR", str(source_host["mirror_root"]))
    monkeypatch.setenv("GATE_FAKE_UPSTREAM", str(source_host["upstream"]))
    monkeypatch.setenv("GATE_SOURCE_BUDGET_SECS", "30")
    with pytest.raises(gate_source.SourceError) as error:
        gate_source.checkout(
            REPOSITORY,
            source_host["head_sha"],
            source_host["tmp_path"] / "workspace",
            ["nonexistent/path.py"],
        )
    assert error.value.code == gate_source.PATH_MISSING


def _client_call_block(script: str) -> list[str]:
    """The shell lines of the one client call, dedented so the workflow that
    wraps it in `gate_source_prepare()` and the workflow that inlines it
    compare equal.  Indentation is the only difference; the bytes are the same."""
    lines = script.splitlines()
    start = next(
        index for index, line in enumerate(lines)
        if line.strip().startswith("repository=${GATE_CHECKOUT_REPOSITORY")
    )
    end = next(
        index for index, line in enumerate(lines)
        if index > start and "SOURCE-CLIENT-FAILED" in line
    )
    return [line.strip() for line in lines[start:end + 1]]


def test_disposition_shares_the_gate_v2_declaration_scripts(source_host):
    gate = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["env"]
    disposition = yaml.safe_load(DISPOSITION_WORKFLOW.read_text(encoding="utf-8"))["env"]
    # gate-shadow-v2.yml is a retired zero-slot shell and no longer carries
    # these scripts. gate-v2-disposition.yml is outside W3c's scope, so its
    # bootstrap still inlines the client call while gate-v2 calls the shared
    # fragment.  The lock therefore moved from the whole bootstrap to the call
    # itself: same bytes, same reply verdict, no second implementation.
    assert disposition["GATE_SOURCE_DECIDE_SCRIPT"] == gate["GATE_SOURCE_DECIDE_SCRIPT"]
    assert "GATE_SOURCE_PREPARE_SCRIPT" not in disposition
    decide = gate["GATE_SOURCE_DECIDE_SCRIPT"]
    assert decide.count(gate_source.MODE_UNREADABLE) == 1
    assert decide.count(gate_source.MODE_INVALID) == 1
    assert decide.count("/SOURCE-MODE") == 1
    # One implementation of the client call, called from both places that need a
    # commit prepared.  gate-v2-disposition.yml (out of scope for W3c) still
    # inlines it, so its copy must stay byte-equal to the shared fragment's.
    prepare = gate["GATE_SOURCE_PREPARE_SCRIPT"]
    shared = _client_call_block(prepare)
    assert _client_call_block(disposition["GATE_SOURCE_BOOTSTRAP_SCRIPT"]) == shared
    assert prepare.count("git-source-prepare") == 1
    assert "gate_source_prepare" in gate["GATE_SOURCE_BOOTSTRAP_SCRIPT"]
    assert "git-source-prepare" not in gate["GATE_SOURCE_BOOTSTRAP_SCRIPT"]
    # The client must run before the consume lock or the host writer deadlocks —
    # in the bootstrap it reads the mirror only after the call returns, and the
    # caller-checkout prime (W3c) takes its lock in a later step of the script.
    mirror = gate["GATE_CHECKOUT_MIRROR_SCRIPT"]
    assert mirror.index("gate_source_prepare\n") < mirror.index('exec {mirror_lock_fd}<"$lock_file"')
    assert gate["GATE_SOURCE_BUDGET_SECS"] == "180"


def test_every_workflow_bootstrap_shares_the_one_script():
    # The quality and primary consumers each share one checkout on the happy path;
    # primary adds one conditional bookkeeping recovery checkout skipped when
    # the early checkout succeeds.
    for path, expected in ((WORKFLOW, 9), (DISPOSITION_WORKFLOW, 1)):
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        runs = [
            step["run"] for job in raw["jobs"].values()
            for step in job.get("steps", []) if "run" in step
        ]
        assert sum('"$GATE_SOURCE_BOOTSTRAP_SCRIPT"' in run for run in runs) == expected
        assert not any("api.github.com" in run for run in runs if "$GATE_SOURCE_BOOTSTRAP_SCRIPT" in run)

