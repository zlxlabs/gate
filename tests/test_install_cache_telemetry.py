"""Entry cache telemetry (gate-hub card C), driven by the real workflow steps."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "gate-v2.yml"
CACHE_DIR_ENV_VARS = ("UV_CACHE_DIR", "npm_config_cache", "pnpm_config_store_dir")
UNAVAILABLE = "INSTALL-CACHE-TELEMETRY-UNAVAILABLE"
RUNNER = "gatehub-a1b2c3d4e5f6-slot-3"
_PYPROJECT = (
    "[project]\nname = \"cache-telemetry-probe\"\nversion = \"0.0.1\"\n"
    "requires-python = \">=3.12\"\ndependencies = [\"packaging>=24\"]\n"
)


def _quality_steps():
    raw = yaml.safe_load(WORKFLOW.read_text())
    return {step["id"]: step for step in raw["jobs"]["quality"]["steps"] if "id" in step}


def _run_install_producer(tmp_path, *, lane, lockfile, command, stubs, env_extra,
                          runner_name=RUNNER, pre_run=None):
    repo = tmp_path / "repo"
    repo.mkdir()
    shutil.copy2(REPO_ROOT / "scripts" / "install_result_telemetry.py",
                 tmp_path / "install_result_telemetry.py")
    if lockfile:
        (repo / lockfile).touch()
    scripts = repo / "scripts"
    scripts.mkdir()
    entry = scripts / "gate-quality"
    entry.write_text(f"#!/bin/sh\n{command}\n")
    entry.chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(body)
        stub.chmod(0o755)
    result_path = tmp_path / "install-result.json"
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "INSTALL_RESULT_PATH": str(result_path), "GATE_RUNNER_LANE": lane,
           "RUNNER_TEMP": str(tmp_path), "GITHUB_OUTPUT": str(tmp_path / "github-output"),
           "GATE_ARTIFACT_DIR": str(tmp_path / "gate-quality"),
           "GATE_INSTALL_TELEMETRY_STATE": str(tmp_path / "telemetry-start.json"),
           "RUNNER_NAME": runner_name}
    for var in CACHE_DIR_ENV_VARS:
        env.pop(var, None)
    env.update(env_extra)
    if pre_run:
        pre_run(repo, env)
    steps = _quality_steps()

    def run(step_id, *, check=True):
        return subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", steps[step_id]["run"]],
            cwd=repo, env=env, capture_output=True, text=True, check=check,
        )

    run("install-termination-helper")
    start = run("entry-install-result-start")
    quality = run("run-quality", check=False)
    env["QUALITY_OUTCOME"] = "success" if quality.returncode == 0 else "failure"
    finish = run("entry-install-result-finish")
    raw_text = result_path.read_text()
    assert raw_text.count("\n") == 1 and raw_text.endswith("\n")
    return quality, json.loads(raw_text), start.stdout + finish.stdout + start.stderr + finish.stderr


def test_entry_steps_static_cache_telemetry_contract():
    steps = _quality_steps()
    start, finish = steps["entry-install-result-start"], steps["entry-install-result-finish"]
    ids = list(steps)
    assert ids.index(start["id"]) < ids.index("run-quality") < ids.index(finish["id"])
    assert start["env"]["GATE_RUNNER_LANE"] == finish["env"]["GATE_RUNNER_LANE"] == "${{ inputs.runner }}"
    assert "install_result_telemetry.py" in start["run"] and "install_result_telemetry.py" in finish["run"]
    assert finish["env"]["QUALITY_OUTCOME"] == "${{ steps.run-quality.outcome }}"
    helper = (REPO_ROOT / "scripts" / "install_result_telemetry.py").read_text()
    assert '"uv-per-slot"' in helper and '"host-shared"' in helper


def test_install_step_self_uv_hit_reports_zero_delta_and_scope(tmp_path):
    cache_dir = tmp_path / "uv-cache"
    cache_dir.mkdir()
    (cache_dir / "existing.bin").write_bytes(b"x" * 16)
    result, payload, log = _run_install_producer(
        tmp_path, lane="self", lockfile="uv.lock", command="exec uv sync --frozen",
        stubs={"uv": "#!/bin/sh\nexit 0\n"},
        env_extra={"UV_CACHE_DIR": str(cache_dir)},
    )
    assert result.returncode == 0, result.stderr
    assert payload == {
        "ecosystem": "uv", "status": "ok", "duration_s": payload["duration_s"],
        "cache_hit": True, "cache_scope": "uv-per-slot",
        "runner_name": RUNNER, "cache_new_bytes": 0,
    }
    assert UNAVAILABLE not in log


@pytest.mark.parametrize("ecosystem,lockfile,cache_var,write,expect_bytes", [
    ("npm", "package-lock.json", "npm_config_cache", True, 6),
    ("pnpm", "pnpm-lock.yaml", "pnpm_config_store_dir", True, 6),
    ("npm", "package-lock.json", "npm_config_cache", False, 0),
])
def test_install_step_self_shared_cache_records_bytes_hit_stays_null(
        tmp_path, ecosystem, lockfile, cache_var, write, expect_bytes):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    body = f'echo hello > "${cache_var}/new.bin"\n' if write else ""
    result, payload, log = _run_install_producer(
        tmp_path, lane="self", lockfile=lockfile, command=f"exec {ecosystem}",
        stubs={ecosystem: f"#!/bin/sh\n{body}exit 0\n"},
        env_extra={cache_var: str(cache_dir)},
    )
    assert result.returncode == 0, result.stderr
    assert payload["ecosystem"] == ecosystem and payload["status"] == "ok"
    assert payload["cache_hit"] is None and payload["cache_scope"] == "host-shared"
    assert payload["cache_new_bytes"] == expect_bytes
    assert UNAVAILABLE not in log


def test_install_step_du_failure_fails_open_with_null_fields(tmp_path):
    cache_dir = tmp_path / "uv-cache"
    cache_dir.mkdir()
    (cache_dir / "f.bin").write_bytes(b"x" * 8)
    result, payload, log = _run_install_producer(
        tmp_path, lane="self", lockfile="uv.lock", command="exit 0",
        stubs={"du": "#!/bin/sh\nexit 1\n"},
        env_extra={"UV_CACHE_DIR": str(cache_dir)},
    )
    assert result.returncode == 0, result.stderr
    assert payload["status"] == "ok"
    assert payload["cache_hit"] is None and payload["cache_new_bytes"] is None
    assert payload["cache_scope"] == "uv-per-slot"
    assert UNAVAILABLE in log
    assert "::warning::GATE-INSTALL-RESULT-DEGRADED" in log


@pytest.mark.parametrize("lane,lockfile,env_extra", [
    ("hosted", "uv.lock", {"UV_CACHE_HIT": "true"}),
    ("hosted", "package-lock.json", {}),
    ("self", None, {}),
])
def test_install_step_null_telemetry_paths_stay_silent(tmp_path, lane, lockfile, env_extra):
    result, payload, log = _run_install_producer(
        tmp_path, lane=lane, lockfile=lockfile, command="exit 0", stubs={}, env_extra=env_extra,
    )
    assert result.returncode == 0, result.stderr
    if lane == "hosted" and lockfile == "uv.lock":
        assert payload["cache_hit"] is True
    else:
        assert payload["cache_hit"] is None
    assert payload["cache_scope"] is None and payload["cache_new_bytes"] is None
    assert UNAVAILABLE not in log


def test_install_step_self_missing_cache_env_logs_unavailable(tmp_path):
    result, payload, log = _run_install_producer(
        tmp_path, lane="self", lockfile="uv.lock", command="exit 0", stubs={}, env_extra={},
    )
    assert result.returncode == 0, result.stderr
    assert payload["cache_hit"] is None and payload["cache_new_bytes"] is None
    assert f"{UNAVAILABLE} lane=self ecosystem=uv cache_dir=unset" in log


def test_install_step_negative_delta_reports_null_not_negative(tmp_path):
    cache_dir = tmp_path / "uv-cache"
    cache_dir.mkdir()
    (cache_dir / "f.bin").write_bytes(b"x" * 8)
    calls = tmp_path / "du-calls"
    du_stub = (
        "#!/bin/sh\n"
        f"n=$(cat {calls} 2>/dev/null || echo 0)\n"
        f"echo $((n + 1)) > {calls}\n"
        'if [ "$n" -eq 0 ]; then echo 100; else echo 40; fi\n'
    )
    result, payload, log = _run_install_producer(
        tmp_path, lane="self", lockfile="uv.lock", command="exit 0", stubs={"du": du_stub},
        env_extra={"UV_CACHE_DIR": str(cache_dir)},
    )
    assert result.returncode == 0, result.stderr
    assert payload["cache_hit"] is None and payload["cache_new_bytes"] is None
    assert UNAVAILABLE in log


def test_install_step_real_uv_second_sync_reports_zero_delta(tmp_path):
    if shutil.which("uv") is None:
        pytest.skip("本机无 uv，无法验证真实命中时字节差")
    cache_dir = tmp_path / "uv-cache"
    cache_dir.mkdir()

    def _warm(repo, env):
        (repo / "pyproject.toml").write_text(_PYPROJECT)
        for args, why in ((["uv", "lock"], "uv lock"),
                          (["uv", "sync", "--frozen"], "uv sync")):
            proc = subprocess.run(args, cwd=repo, env=env, capture_output=True, text=True)
            if proc.returncode != 0:
                pytest.skip(f"{why} 失败（无网络或索引不可达）: " + proc.stderr[:200])
        shutil.rmtree(repo / ".venv")

    result, payload, _log = _run_install_producer(
        tmp_path, lane="self", lockfile=None, command="exec uv sync --frozen", stubs={},
        env_extra={"UV_CACHE_DIR": str(cache_dir), "UV_PYTHON": sys.executable},
        pre_run=_warm,
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert payload["ecosystem"] == "uv" and payload["status"] == "ok"
    assert payload["cache_scope"] == "uv-per-slot"
    assert payload["cache_hit"] is True and payload["cache_new_bytes"] == 0
    assert UNAVAILABLE not in result.stdout + result.stderr
