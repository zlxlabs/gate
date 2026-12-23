import os
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/check_security_contract.py"


def run(repo, *args):
    return subprocess.run(args, cwd=repo, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def check(repo):
    return subprocess.run([sys.executable, str(SCRIPT)], cwd=repo, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    run(tmp_path, "git", "init", "-q")
    return tmp_path


def add(repo, path, content):
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    run(repo, "git", "add", "--", path)
    return target


def test_missing_contracts_are_valid(repo):
    assert check(repo).returncode == 0


def test_reads_index_not_worktree(repo):
    target = add(repo, ".gate/security-review-paths", b"src/**\n# comment\n")
    target.write_bytes(b"[invalid\n")
    assert check(repo).returncode == 0
    run(repo, "git", "add", "--", str(target))
    assert check(repo).returncode == 1


@pytest.mark.parametrize("content", [b"", b"# only comment\n", b"src/[abc\n", b"src/[]\n", b"src/\\\n", b"\xff"])
def test_invalid_rules(repo, content):
    add(repo, ".gate/security-review-paths", content)
    result = check(repo)
    assert result.returncode == 1
    assert result.stderr == "security_contract_invalid\n"


def test_invalid_threat_model_utf8(repo):
    add(repo, "THREAT-MODEL.md", b"\xff")
    assert check(repo).returncode == 1


def test_symlink_is_rejected_without_following(repo, tmp_path):
    target = repo / "THREAT-MODEL.md"
    os.symlink("/etc/passwd", target)
    run(repo, "git", "add", "THREAT-MODEL.md")
    assert check(repo).returncode == 1
