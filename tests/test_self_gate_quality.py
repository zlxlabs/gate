"""Exercise the self-caller entry in a checkout shaped like the quality job."""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _git(cwd, *args):
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(cwd), *args], text=True,
    ).strip()


@pytest.mark.parametrize("shallow", [True, False], ids=["shallow", "stale-full"])
@pytest.mark.parametrize("with_artifacts", [False, True])
def test_self_entry_fetches_v2_and_runs_guarded_suite(tmp_path, with_artifacts, shallow):
    source = tmp_path / "origin"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    _git(source, "config", "user.name", "quality-fixture")
    _git(source, "config", "user.email", "quality@example.invalid")
    _git(source, "commit", "-qm", "released", "--allow-empty")
    _git(source, "tag", "v2")
    stale_tag = _git(source, "rev-parse", "refs/tags/v2")
    checkout = tmp_path / "checkout"
    if not shallow:
        _git(tmp_path, "clone", "-q", source.as_uri(), str(checkout))
    _git(source, "commit", "-qm", "new release", "--allow-empty")
    _git(source, "tag", "-f", "v2")
    tag = _git(source, "rev-parse", "refs/tags/v2")
    assert tag != stale_tag

    outer_env = {
        "GATE_HUB_GIT_MIRROR_DIR": str(tmp_path / "outer-mirror"),
        "GATE_SOURCE_DECIDE_SCRIPT": "outer-source-script",
        "GITHUB_REPOSITORY": "outer/repo",
        "RUNNER_TEMP": str(tmp_path / "outer-runner"),
        "SILO_ENDPOINT": "https://outer.invalid",
    }
    temp_dir = tmp_path / "local-temp"
    temp_dir.mkdir()
    passthrough = {
        "HOME": os.environ["HOME"],
        "TMPDIR": str(temp_dir),
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
    }
    (source / "scripts").mkdir()
    for name in ("gate-quality", "check_pinned_uses.py"):
        shutil.copy2(ROOT / "scripts" / name, source / "scripts" / name)
    (source / "test_caller.py").write_text(
        "import os, subprocess\n"
        "def test_guard_contract():\n"
        "    assert os.environ['GATE_CONTRACT_GUARD_REQUIRED'] == '1'\n"
        f"    assert not os.environ.keys() & {sorted([*outer_env, 'GATE_ARTIFACT_DIR'])!r}\n"
        f"    assert {{key: os.environ[key] for key in {list(passthrough)!r}}} == {passthrough!r}\n"
        f"    assert subprocess.check_output(['git', 'rev-parse', 'refs/tags/v2^{{commit}}'], text=True).strip() == {tag!r}\n",
        encoding="utf-8",
    )
    _git(source, "add", "scripts", "test_caller.py")
    _git(source, "commit", "-qm", "caller")
    if shallow:
        _git(tmp_path, "clone", "-q", "--depth=1", "--no-tags", source.as_uri(), str(checkout))
        assert _git(checkout, "tag", "--list", "v2") == ""
    else:
        # Updating the branch independently must leave the old local v2 in place.
        _git(checkout, "fetch", "--no-tags", "origin", "main")
        _git(checkout, "merge", "--ff-only", "FETCH_HEAD")
        assert _git(checkout, "rev-parse", "refs/tags/v2") == stale_tag
    assert _git(checkout, "rev-parse", "--is-shallow-repository") == str(shallow).lower()

    # Reuse CI's installed dependencies rather than downloading a second suite
    # environment. The real caller script, git, pytest and pin check still run.
    tools = tmp_path / "bin"
    tools.mkdir()
    uv = tools / "uv"
    uv.write_text(
        "#!/bin/sh\n[ \"$1 $2 $3 $4 $6\" = 'run --python 3.12 --with python' ] || exit 1\n"
        f'shift 6\nexec {shlex.quote(sys.executable)} "$@"\n', encoding="utf-8",
    )
    uv.chmod(0o755)
    env = {**os.environ, **outer_env, **passthrough, "PATH": f"{tools}:{os.environ['PATH']}"}
    # An outer pytest selection names files in this repo, not in the caller fixture.
    env.pop("PYTEST_ADDOPTS", None)
    env.pop("GATE_CONTRACT_GUARD_REQUIRED", None)
    env.pop("GATE_ARTIFACT_DIR", None)
    artifacts = tmp_path / "test artifacts"
    if with_artifacts:
        env["GATE_CONTRACT_GUARD_REQUIRED"] = "0"
        env["GATE_ARTIFACT_DIR"] = str(artifacts)
    result = subprocess.run(["./scripts/gate-quality"], cwd=checkout, env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _git(checkout, "rev-parse", "refs/tags/v2") == tag
    assert "1 passed" in result.stdout and "no disallowed independent internal uses" in result.stdout
    if with_artifacts:
        cases = ET.parse(artifacts / "junit/pytest.xml").findall(".//testcase")
        assert [case.attrib["name"] for case in cases] == ["test_guard_contract"]
    else:
        assert not artifacts.exists() and not list(checkout.rglob("*.xml"))
