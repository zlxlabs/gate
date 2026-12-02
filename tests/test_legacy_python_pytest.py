import json
import os
import signal
import subprocess
import sys

import pytest

from test_gate_v2_contract import (
    REPO_ROOT,
    _checkout_shaped_workspace,
    _load_workflow,
    _quality_steps,
    _sparse_env_paths,
)


HELPER = REPO_ROOT / "scripts" / "legacy_python_pytest.py"
STDOUT = b"uv test output\n"
SPAWN_ERROR = b"error: Failed to spawn: `pytest`\n  Caused by: No such file or directory (os error 2)\n"
DEV_EXTRA = '[project.optional-dependencies]\ndev = ["PyTeSt[testing]>=7; python_version >= \'3.11\'"]\n'
HINT = (
    b"hint=declare pytest under [dependency-groups].dev or [project.optional-dependencies].dev, "
    b"or provide scripts/gate-quality\n"
)


@pytest.fixture
def uv_stub(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    uv = bin_dir / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "Path('uv-argv.json').write_text(json.dumps(sys.argv[1:]))\n"
        f"sys.stdout.buffer.write({STDOUT!r})\n"
        "sys.stdout.buffer.flush()\n"
        "sys.stderr.buffer.write(Path('uv-stderr').read_bytes())\n"
        "sys.stderr.buffer.flush()\n"
        "status = int(os.environ['UV_STUB_STATUS'])\n"
        "if status < 0:\n"
        "    os.kill(os.getpid(), -status)\n"
        "sys.exit(status)\n",
        encoding="utf-8",
    )
    uv.chmod(0o755)
    return {"PATH": bin_dir.as_posix() + os.pathsep + os.defpath}


@pytest.mark.parametrize(
    "pyproject,locked,status,stderr,extra,diagnosis",
    [
        pytest.param('[dependency-groups]\ndev = ["pytest>=8"]\n' + DEV_EXTRA,
                     False, 0, b"", False, None, id="dependency-group-dev"),
        pytest.param('[dependency-groups]\nqa = [{include-group = "base"}, "PYTEST>=8"]\nbase = []\n' + DEV_EXTRA,
                     False, 0, b"", False, None, id="dependency-group-non-dev"),
        pytest.param('[project]\ndependencies = ["PyTeSt[testing]>=8; python_version >= \'3.11\'"]\n' + DEV_EXTRA,
                     True, 0, b"", False, None, id="project-dependencies"),
        pytest.param(DEV_EXTRA, False, 0, b"", True, None, id="dev-extra-unlocked"),
        pytest.param(DEV_EXTRA, True, 0, b"", True, None, id="dev-extra-frozen"),
        pytest.param('[project.optional-dependencies]\ntest = ["pytest>=8"]\n',
                     False, 11, SPAWN_ERROR, False, b"optional-extra-only extras=test", id="unknown-extra"),
        pytest.param('[project.optional-dependencies]\nqa = ["pytest"]\nci = ["PyTest"]\n',
                     False, 11, SPAWN_ERROR, False, b"optional-extra-only extras=ci,qa", id="multiple-extras"),
        pytest.param('[project.optional-dependencies]\ndev = ["pytest_cov", "pytest-helper"]\n',
                     False, 2, b"error: Failed to spawn: pytest\n", False, b"not-declared extras=none", id="not-declared"),
        pytest.param('[project]\n', False, 3, b"uv: pytest: No such file or directory",
                     False, b"not-declared extras=none", id="enoent-no-trailing-newline"),
        pytest.param(DEV_EXTRA + '[project\n', True, 12, b"uv: invalid TOML\n",
                     False, None, id="invalid-toml"),
        pytest.param(None, False, 0, b"", False, None, id="missing-toml"),
        pytest.param(DEV_EXTRA, False, 1, b"test failed\xff\nFileNotFoundError: No such file or directory: /tmp/pytest-of-user/input\n",
                     True, None, id="real-test-failure-not-spawn-failure"),
    ],
)
def test_legacy_pytest_uv_command_and_diagnostic(tmp_path, uv_stub, pyproject, locked, status, stderr, extra, diagnosis):
    if pyproject is not None:
        (tmp_path / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    if locked:
        (tmp_path / "uv.lock").touch()
    (tmp_path / "uv-stderr").write_bytes(stderr)
    junit = tmp_path / "test results.xml"

    result = subprocess.run(
        [sys.executable, str(HELPER), "--junitxml", str(junit)],
        cwd=tmp_path, env={**uv_stub, "UV_STUB_STATUS": str(status)},
        capture_output=True, timeout=15,
    )

    assert result.returncode == status, result.stderr
    assert result.stdout == STDOUT
    expected = stderr
    if diagnosis is not None:
        if not stderr.endswith(b"\n"):
            expected += b"\n"
        expected += b"::error::GATE-LEGACY-PYTEST-MISSING reason=" + diagnosis + b" " + HINT
    assert result.stderr == expected
    flags = (["--frozen"] if locked else []) + (["--extra", "dev"] if extra else [])
    assert json.loads((tmp_path / "uv-argv.json").read_bytes()) == [
        "run", *flags, "pytest", "-q", f"--junitxml={junit}",
    ]


@pytest.mark.parametrize("uv_status,termination,signal_number,exit_code", [
    (23, "failed", 0, 23),
    (-signal.SIGTERM, "signal_terminated", signal.SIGTERM, 143),
])
def test_legacy_workflow_records_uv_exit_after_copy_and_cleanup(tmp_path, uv_stub, uv_status, termination, signal_number, exit_code):
    raw, _ = _load_workflow()
    steps = {step.get("name"): step for step in _quality_steps(raw)}
    checkout = steps["Checkout gate actions at this workflow's own commit"]
    # Stub network checkout with the files its real sparse declaration selects.
    workspace = _checkout_shaped_workspace(
        tmp_path, checkout["env"]["GATE_CHECKOUT_PATH"],
        [path for path in _sparse_env_paths(checkout) if (REPO_ROOT / path).is_file()],
    )
    (workspace / "pyproject.toml").write_text(DEV_EXTRA, encoding="utf-8")
    (workspace / "uv-stderr").write_bytes(b"uv test stderr\n")
    runner_temp = tmp_path / "runner temp"
    runner_temp.mkdir()
    (runner_temp / "gate_bounded_retry.py").touch()
    output = tmp_path / "github-output"
    env = {
        **uv_stub, "UV_STUB_STATUS": str(uv_status),
        "GATE_SOURCE_BOOTSTRAP_SCRIPT": ":", "GITHUB_WORKSPACE": str(workspace),
        "RUNNER_TEMP": str(runner_temp), "GITHUB_OUTPUT": str(output),
    }
    for step in (
        "Install test-termination helper",
        checkout["name"],
        "Remove gate action source before caller checks",
    ):
        subprocess.run(["bash", "-euo", "pipefail", "-c", steps[step]["run"]],
                       cwd=workspace, env=env, check=True, timeout=15)
    assert (runner_temp / HELPER.name).read_bytes() == HELPER.read_bytes()

    result = subprocess.run(["bash", "-euo", "pipefail", "-c", steps["Tests"]["run"]],
                            cwd=workspace, env=env, capture_output=True, timeout=15)

    assert result.returncode == exit_code, result.stderr
    assert result.stdout == STDOUT + b"uv test stderr\n"
    assert result.stderr == b""
    assert output.read_bytes() == f"termination={termination}\nsignal={signal_number}\nexit_code={exit_code}\n".encode()
    assert json.loads((workspace / "uv-argv.json").read_bytes()) == [
        "run", "--extra", "dev", "pytest", "-q", f"--junitxml={runner_temp}/gate-tested-evidence-junit/pytest.xml",
    ]
