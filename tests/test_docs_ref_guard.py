import subprocess
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parents[1] / '.github/actions/docs-ref-guard/guard.py'


def git(repo, *args):
    return subprocess.check_output(['git', *args], cwd=repo, text=True).strip()


def put(repo, name, content):
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


@pytest.mark.parametrize('initial,changes,expected', [
    ({'README.md': 'docs/file.txt', 'docs/file.txt': 'x'}, {'docs/file.txt': None}, 1),
    ({'README.md': '[file](docs/file.txt)', 'docs/file.txt': 'x'}, {'docs/file.txt': None, 'docs/new.txt': 'x'}, 1),
    ({'docs/archive/old.md': 'docs/file.txt', 'docs/sessions/a.md': 'docs/file.txt', 'docs/file.txt': 'x'}, {'docs/file.txt': None}, 0),
    ({'README.md': 'old\n'}, {'README.md': 'old\n[bad](missing.md)\n'}, 1),
    ({'README.md': '[bad](missing.md)\n'}, {'README.md': '[bad](missing.md)\nnew\n'}, 0),
    ({'README.md': 'old\n'}, {'README.md': '[web](https://example.com) [anchor](#x)\n'}, 0),
    ({'README.md': 'old\n', 'ok.md': 'x'}, {'README.md': '[ok](ok.md#part)\n'}, 0),
    ({'docs/guides/a.md': '[file](../../docs/file.txt)', 'docs/file.txt': 'x'}, {'docs/file.txt': None}, 1),
])
def test_incremental_references(tmp_path, initial, changes, expected):
    git(tmp_path, 'init', '-q')
    git(tmp_path, 'config', 'user.email', 'test@example.com')
    git(tmp_path, 'config', 'user.name', 'Test')
    for name, content in initial.items():
        put(tmp_path, name, content)
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-qm', 'base')
    base = git(tmp_path, 'rev-parse', 'HEAD')
    for name, content in changes.items():
        if content is None:
            (tmp_path / name).unlink()
        else:
            put(tmp_path, name, content)
    git(tmp_path, 'add', '-A')
    git(tmp_path, 'commit', '-qm', 'head')
    head = git(tmp_path, 'rev-parse', 'HEAD')
    result = subprocess.run(['python3', str(GUARD), base, head], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == expected, result.stdout + result.stderr
    if expected:
        assert '::error::docs-ref-guard:' in result.stdout


def test_missing_commit_fails(tmp_path):
    git(tmp_path, 'init', '-q')
    result = subprocess.run(['python3', str(GUARD), 'missing', 'also-missing'], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode != 0
    assert '::error::docs-ref-guard:' in result.stderr
