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
COLORED_SPAWN_ERROR = b"\x1b[1;31merror\x1b[0m: Failed to spawn: \x1b[1m`pytest`\x1b[0m\n"
JUNIT_XML = b"<testsuite/>\n"
DEV_EXTRA = '[project.optional-dependencies]\ndev = ["PyTeSt[testing]>=7; python_version >= \'3.11\'"]\n'
QA_GROUP_WITH_DEV_EXTRA = '[dependency-groups]\nqa = ["pytest"]\n' + DEV_EXTRA
INVALID_FIELDS = b"error: invalid pyproject.toml field\n"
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
        "if os.environ.get('UV_STUB_WRITE_JUNIT') == '1':\n"
        f"    Path(sys.argv[-1].removeprefix('--junitxml=')).write_bytes({JUNIT_XML!r})\n"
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
        pytest.param(QA_GROUP_WITH_DEV_EXTRA, False, 0, b"", True, None, id="group-qa-not-default"),
        pytest.param(QA_GROUP_WITH_DEV_EXTRA + '[tool.uv]\ndefault-groups = ["qa"]\n',
                     False, 0, b"", False, None, id="group-qa-default"),
        pytest.param(QA_GROUP_WITH_DEV_EXTRA + '[tool.uv]\ndefault-groups = "all"\n',
                     False, 0, b"", False, None, id="all-groups-default"),
        pytest.param('[dependency-groups]\ndev = ["pytest"]\n' + DEV_EXTRA + '[tool.uv]\ndefault-groups = []\n',
                     False, 0, b"", True, None, id="no-default-groups"),
        pytest.param(QA_GROUP_WITH_DEV_EXTRA + '[tool.uv]\ndefault-groups = ["qa", 42]\n',
                     False, 2, INVALID_FIELDS, False, None, id="invalid-default-groups-list"),
        pytest.param(DEV_EXTRA + '[tool.uv]\ndefault-groups = 42\n',
                     False, 2, INVALID_FIELDS, False, None, id="invalid-default-groups-scalar"),
        pytest.param('[dependency-groups]\ndev = [{include-group = "base"}]\n'
                     'base = [{include-group = "qa"}]\nqa = ["pytest"]\n' + DEV_EXTRA,
                     False, 0, b"", False, None, id="default-group-transitive-include"),
        pytest.param('[project]\ndependencies = ["PyTeSt[testing]>=8; python_version >= \'3.11\'"]\n' + DEV_EXTRA,
                     True, 0, b"", False, None, id="project-dependencies"),
        pytest.param(DEV_EXTRA, False, 0, b"", True, None, id="dev-extra-unlocked"),
        pytest.param(DEV_EXTRA, True, 0, b"", True, None, id="dev-extra-frozen"),
        pytest.param('[project.optional-dependencies]\nDev = ["pytest"]\n',
                     False, 0, b"", True, None, id="dev-extra-pep685"),
        pytest.param('[project.optional-dependencies]\ntest = ["pytest>=8"]\n',
                     False, 11, SPAWN_ERROR, False, b"optional-extra-only extras=test", id="unknown-extra"),
        pytest.param('[project.optional-dependencies]\nqa = ["pytest"]\nci = ["PyTest"]\n',
                     False, 11, SPAWN_ERROR, False, b"optional-extra-only extras=ci,qa", id="multiple-extras"),
        pytest.param('[project.optional-dependencies]\ndev = ["pytest_cov", "pytest-helper"]\n',
                     False, 2, b"error: Failed to spawn: pytest\n", False, b"not-declared extras=none", id="not-declared"),
        pytest.param('[project]\n', False, 3, b"error: Failed to spawn: `pytest`",
                     False, b"not-declared extras=none", id="spawn-no-trailing-newline"),
        pytest.param('[project]\n', False, 2, COLORED_SPAWN_ERROR,
                     False, b"not-declared extras=none", id="spawn-colored-stderr"),
        pytest.param('[project]\n', False, 0, SPAWN_ERROR, False, None, id="spawn-text-with-success"),
        pytest.param(DEV_EXTRA, False, 1, b"FileNotFoundError: [Errno 2] No such file or directory: 'pytest'\n",
                     True, None, id="pytest-child-file-not-found"),
        pytest.param(DEV_EXTRA, False, 2, b"error: Failed to spawn: foo (pytest)\n",
                     True, None, id="spawn-other-command"),
        pytest.param(DEV_EXTRA, False, 2, b"error: Failed to spawn: pytest --help\n",
                     True, None, id="spawn-rejects-suffix"),
        pytest.param(DEV_EXTRA, False, 1, b"Captured stderr: error: Failed to spawn: `pytest`\n",
                     True, None, id="spawn-rejects-prefix"),
        pytest.param('project = 42\n', False, 2, INVALID_FIELDS, False, None, id="invalid-project"),
        pytest.param('dependency-groups = "bad"\n' + DEV_EXTRA,
                     False, 2, INVALID_FIELDS, False, None, id="invalid-group-table"),
        pytest.param('[dependency-groups]\ndev = 123\n' + DEV_EXTRA,
                     False, 2, INVALID_FIELDS, False, None, id="invalid-group-list"),
        pytest.param('[dependency-groups]\ndev = [{include-group = 42}]\n' + DEV_EXTRA,
                     False, 2, INVALID_FIELDS, False, None, id="invalid-group-include"),
        pytest.param('[project]\ndependencies = "pytest"\n' + DEV_EXTRA,
                     True, 2, INVALID_FIELDS, False, None, id="invalid-project-dependencies"),
        pytest.param('[project]\noptional-dependencies = []\n',
                     False, 2, INVALID_FIELDS, False, None, id="invalid-extra-table"),
        pytest.param('[project.optional-dependencies]\ndev = 123\n',
                     False, 2, INVALID_FIELDS, False, None, id="invalid-extra-list"),
        pytest.param(DEV_EXTRA + 'test = [42]\n',
                     False, 2, INVALID_FIELDS, False, None, id="invalid-extra-item"),
        pytest.param('tool = 123\n' + DEV_EXTRA,
                     False, 2, INVALID_FIELDS, False, None, id="invalid-tool-table"),
        pytest.param('[tool]\nuv = []\n' + DEV_EXTRA,
                     False, 2, INVALID_FIELDS, False, None, id="invalid-uv-table"),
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


def test_legacy_pytest_without_tomllib_uses_default_uv_command(tmp_path, uv_stub):
    (tmp_path / "pyproject.toml").write_text(DEV_EXTRA, encoding="utf-8")
    (tmp_path / "uv.lock").touch()
    (tmp_path / "uv-stderr").write_bytes(b"")
    junit = tmp_path / "test results.xml"
    # Reproduce the import failure before the helper starts, even under Python 3.12.
    launch = 'import runpy, sys; sys.modules["tomllib"] = None; runpy.run_path(sys.argv.pop(1), run_name="__main__")'

    result = subprocess.run(
        [sys.executable, "-c", launch, str(HELPER), "--junitxml", str(junit)],
        cwd=tmp_path, env={**uv_stub, "UV_STUB_STATUS": "0"},
        capture_output=True, timeout=15,
    )

    assert result.returncode == 0, result.stderr
    assert result.stderr == b""
    assert json.loads((tmp_path / "uv-argv.json").read_bytes()) == [
        "run", "--frozen", "pytest", "-q", f"--junitxml={junit}",
    ]


def test_legacy_pytest_spawn_text_is_not_a_missing_pytest_if_junit_was_written(tmp_path, uv_stub):
    (tmp_path / "uv-stderr").write_bytes(SPAWN_ERROR)
    junit = tmp_path / "test results.xml"

    result = subprocess.run(
        [sys.executable, str(HELPER), "--junitxml", str(junit)],
        cwd=tmp_path, env={**uv_stub, "UV_STUB_STATUS": "1", "UV_STUB_WRITE_JUNIT": "1"},
        capture_output=True, timeout=15,
    )

    assert junit.read_bytes() == JUNIT_XML
    assert result.returncode == 1, result.stderr
    assert result.stderr == SPAWN_ERROR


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
        "RUNNER_TEMP": str(runner_temp), "GITHUB_OUTPUT": str(output), "QUALITY_ENTRY_MODE": "legacy",
    }
    for step in (
        "Install test-termination helper",
        checkout["name"],
        "Remove gate action source before caller checks",
    ):
        subprocess.run(["bash", "-euo", "pipefail", "-c", steps[step]["run"]],
                       cwd=workspace, env=env, check=True, timeout=15)
    assert (runner_temp / HELPER.name).read_bytes() == HELPER.read_bytes()
    assert not (runner_temp / "_gate-ledger-consumer-src").exists()
    assert not (workspace / "_gate-action-src").exists()

    result = subprocess.run(["bash", "-euo", "pipefail", "-c", steps["Tests"]["run"]],
                            cwd=workspace, env=env, capture_output=True, timeout=15)

    assert result.returncode == exit_code, result.stderr
    assert result.stdout == STDOUT + b"uv test stderr\n"
    assert result.stderr == b""
    assert output.read_bytes() == f"termination={termination}\nsignal={signal_number}\nexit_code={exit_code}\n".encode()
    assert json.loads((workspace / "uv-argv.json").read_bytes()) == [
        "run", "--extra", "dev", "pytest", "-q", f"--junitxml={runner_temp}/gate-tested-evidence-junit/pytest.xml",
    ]
