"""Contracts for keeping gate-owned tools outside the caller project context."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import yaml


REPO_ROOT = Path(__file__).resolve().parents[1]
GATE_WORKFLOW = REPO_ROOT / ".github/workflows/gate-v2.yml"
DISPOSITION_WORKFLOW = REPO_ROOT / ".github/workflows/gate-v2-disposition.yml"
DIFF_COVERAGE_ACTION = REPO_ROOT / ".github/actions/diff-coverage-advisory/action.yml"
SILO_EXEC = REPO_ROOT / "scripts/silo_exec.sh"


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _run_blocks(workflow: dict):
    for job in workflow["jobs"].values():
        yield from (step["run"] for step in job.get("steps", []) if "run" in step)


def test_v2_workflows_have_no_package_manager_silo_calls():
    gate_text = GATE_WORKFLOW.read_text(encoding="utf-8")
    assert "uv run" not in gate_text, "gate-v2 must leave caller pytest to legacy_python_pytest.py"
    # gate#404: only the credential-free disposition replay job may invoke
    # uv inline for caller pytest (--frozen under uv.lock, plus the bare
    # fallback). It cannot reach gate-owned tools.
    disposition = _load(DISPOSITION_WORKFLOW)
    for job_name, job in disposition["jobs"].items():
        runs = [step["run"] for step in job.get("steps", []) if "run" in step]
        uv_calls = sum(run.count("uv run") for run in runs)
        if job_name == "replay":
            assert uv_calls == 2, (
                "the only uv-run exception in gate-v2-disposition.yml is the "
                "credential-free replay job that runs the caller's tests, and "
                "it is pinned to --frozen and bare, one each; found "
                f"{uv_calls}"
            )
            assert sum(run.count("uv run --frozen pytest") for run in runs) == 1, (
                "replay must pin uv with --frozen exactly once"
            )
            assert sum(run.count("uv run pytest") for run in runs) == 1, (
                "replay must keep exactly one bare uv run pytest fallback"
            )
        else:
            assert uv_calls == 0, (
                f"disposition job {job_name} must not run uv: the uv-run "
                "exception covers only the credential-free replay job that "
                "runs the caller's tests"
            )
    for run in _run_blocks(disposition):
        assert 'python3 "$SILO_STORE"' not in run, "Silo commands must use SILO_EXEC"
    for run in _run_blocks(_load(GATE_WORKFLOW)):
        assert 'python3 "$SILO_STORE"' not in run, "Silo commands must use SILO_EXEC"


def test_every_silo_sparse_checkout_includes_wrapper():
    for path in (GATE_WORKFLOW, DISPOSITION_WORKFLOW):
        workflow = _load(path)
        for job in workflow["jobs"].values():
            for step in job.get("steps", []):
                sparse = (step.get("env") or {}).get("GATE_CHECKOUT_SPARSE", "")
                if "scripts/silo_store.py" in sparse:
                    assert "scripts/silo_exec.sh" in sparse, (
                        f"{path.name}: sparse checkout with silo_store.py omits silo_exec.sh"
                    )


def test_silo_store_jobs_have_absolute_store_and_wrapper_paths():
    for path in (GATE_WORKFLOW, DISPOSITION_WORKFLOW):
        workflow = _load(path)
        for job_name, job in workflow["jobs"].items():
            env = job.get("env") or {}
            if "SILO_STORE" not in env:
                continue
            assert env.get("SILO_EXEC"), f"{path.name}:{job_name} must define SILO_EXEC"
            assert env["SILO_STORE"].startswith("${{ github.workspace }}/"), (
                f"{path.name}:{job_name} SILO_STORE must be workspace-absolute"
            )
            assert env["SILO_EXEC"].startswith("${{ github.workspace }}/"), (
                f"{path.name}:{job_name} SILO_EXEC must be workspace-absolute"
            )


def test_diff_coverage_runs_on_plain_interpreter_without_runtime_install():
    action = _load(DIFF_COVERAGE_ACTION)
    runs = [step["run"] for step in action["runs"]["steps"] if "run" in step]
    advisory_run = next(run for run in runs if "advisory.py" in run)
    for token in ("uv run", "uvx", "uv tool", "pip install", "python -m pip", "npx"):
        assert token not in advisory_run, (
            f"diff-coverage advisory must not fetch packages at runtime: {token!r}"
        )
    assert 'python3 "$GITHUB_ACTION_PATH/advisory.py"' in advisory_run


def _run_with_python_stub(tmp_path: Path, exit_code: int = 0, *, clearance_dns: bool = False):
    poisoned = tmp_path / "poisoned"
    poisoned.mkdir()
    (poisoned / "pyproject.toml").write_text(
        '[project]\nname = "poisoned"\nversion = "0.1.0"\ndependencies = ["aiohttp==3.8.5"]\n',
        encoding="utf-8",
    )
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    stub_output = tmp_path / "python-call.txt"
    python_stub = stub_bin / "python3"
    python_stub.write_text(
        "#!/bin/sh\n"
        "set -eu\n"
        "printf 'PWD=%s\\n' \"$PWD\" > \"$STUB_OUTPUT\"\n"
        "for arg in \"$@\"; do printf 'ARG=%s\\n' \"$arg\" >> \"$STUB_OUTPUT\"; done\n"
        "if [ \"${2:-}\" = magicdns ]; then printf '127.0.0.1 localhost\\n'; fi\n"
        "exit \"${STUB_EXIT:-0}\"\n",
        encoding="utf-8",
    )
    python_stub.chmod(0o755)
    silo_store = tmp_path / "silo_store.py"
    silo_store.write_text("# The python stub records the invocation before this file is used.\n", encoding="utf-8")
    env = os.environ.copy()
    env.update(
        {
            "PATH": f"{stub_bin}:{env['PATH']}",
            "RUNNER_TEMP": str(runner_temp),
            "SILO_STORE": str(silo_store),
            "STUB_OUTPUT": str(stub_output),
            "STUB_EXIT": str(exit_code),
        }
    )
    command = [str(SILO_EXEC), "get", "--key", "example"]
    if clearance_dns:
        job = _load(GATE_WORKFLOW)["jobs"]["review_clearance"]
        step = next(s for s in job["steps"] if s.get("name") == "Resolve Silo hostname for review clearance")
        env.update(SILO_EXEC=str(SILO_EXEC), SILO_ENDPOINT="https://silo.example.test:9000")
        command = ["bash", "-euo", "pipefail", "-c", step["run"]]
    result = subprocess.run(
        command,
        cwd=poisoned,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, runner_temp, poisoned, silo_store, stub_output


def test_silo_wrapper_emits_isolated_cwd_and_argv(tmp_path):
    result, runner_temp, poisoned, silo_store, stub_output = _run_with_python_stub(tmp_path)
    assert result.returncode == 0, result.stderr
    records = stub_output.read_text(encoding="utf-8").splitlines()
    assert Path(records[0].removeprefix("PWD=")).resolve() == runner_temp.resolve()
    assert Path(records[0].removeprefix("PWD=")).resolve() != poisoned.resolve()
    argv = [line.removeprefix("ARG=") for line in records[1:]]
    # stdlib client: plain python3, no package manager in the argv.
    assert argv == [str(silo_store), "get", "--key", "example"]


def test_clearance_dns_step_runs_through_the_isolated_wrapper(tmp_path):
    result, runner_temp, _, silo_store, stub_output = _run_with_python_stub(tmp_path, clearance_dns=True)
    assert result.returncode == 0, result.stderr
    assert stub_output.read_text(encoding="utf-8").splitlines() == [
        f"PWD={runner_temp.resolve()}", f"ARG={silo_store}", "ARG=magicdns", "ARG=--endpoint",
        "ARG=https://silo.example.test:9000",
    ]


def test_silo_wrapper_transparent_exit_code(tmp_path):
    result, *_ = _run_with_python_stub(tmp_path, exit_code=2)
    assert result.returncode == 2


def test_silo_wrapper_needs_no_package_manager():
    text = SILO_EXEC.read_text(encoding="utf-8")
    for token in ("uv run", "uvx", "uv tool", "pip install", "python -m pip"):
        assert token not in text


def test_silo_wrapper_fails_loud_when_store_env_is_missing(tmp_path):
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir()
    env = os.environ.copy()
    env["RUNNER_TEMP"] = str(runner_temp)
    env.pop("SILO_STORE", None)
    result = subprocess.run(
        [str(SILO_EXEC), "get"],
        cwd=runner_temp,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "SILO_STORE 未传入" in result.stderr
