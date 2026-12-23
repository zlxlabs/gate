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
    ({'README.md': 'docs/archive/old.md', 'docs/archive/old.md': 'x'}, {'docs/archive/old.md': None}, 1),
    ({'README.md': 'old'}, {'README.md': '++[bad](absent.md)'}, 1),
    ({'docs/README.md': 'old'}, {'docs/README.md': '[bad](absent.md)'}, 1),
    ({'component/README.md': 'old'}, {'component/README.md': '[bad](absent.md)'}, 1),
    ({'tests/fixtures/README.md': 'old'}, {'tests/fixtures/README.md': '[bad](absent.md)'}, 0),
    ({'README.md': 'old'}, {'README.md': '[bad](<space path.md>)'}, 1),
    ({'README.md': 'old'}, {'README.md': '[bad](absent.md "title")'}, 1),
    ({'README.md': 'old'}, {'README.md': '[id]: absent.md'}, 1),
    ({'README.md': 'docs/file.txt.backup', 'docs/file.txt': 'x'}, {'docs/file.txt': None}, 0),
    ({'README.md': 'old'}, {'README.md': '`[bad](absent.md)`\n```md\n[bad](missing.md)\n```\n~~~\n[bad](missing.md)\n~~~\n'}, 0),
    ({'docs/guides/old.md': '[old](missing.md)\n' * 10}, {'docs/guides/old.md': None, 'docs/guides/new.md': '[old](missing.md)\n' * 10}, 0),
    ({'docs/gate-quality-result.md': 'old'}, {'docs/gate-quality-result.md': '[x](missing.md)'}, 1),
    ({'component/AGENTS.md': 'old'}, {'component/AGENTS.md': '[x](missing.md)'}, 1),
    ({'retro/README.md': 'old'}, {'retro/README.md': '[x](missing.md)'}, 0),
    ({'README.md': 'old'}, {'README.md': r'[a\]b](missing.md)'}, 1),
    ({'README.md': 'old', 'img.png': 'x'}, {'README.md': '[![alt](img.png)](missing.md)'}, 1),
    ({'README.md': 'old'}, {'README.md': '[x](foo(1).md)'}, 1),
    ({'README.md': 'old'}, {'README.md': '[x](<a b.md> "title")'}, 1),
    ({'README.md': 'old'}, {'README.md': '[id]: <a b.md> "title"'}, 1),
    ({'README.md': 'old'}, {'README.md': '> ```md\n> [x](missing.md)\n> ```\n'}, 0),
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


def test_shallow_clone_fetches_missing_base(tmp_path):
    origin = tmp_path / 'origin'
    origin.mkdir()
    git(origin, 'init', '-q')
    git(origin, 'config', 'user.email', 'test@example.com')
    git(origin, 'config', 'user.name', 'Test')
    put(origin, 'README.md', 'old\n')
    git(origin, 'add', '.')
    git(origin, 'commit', '-qm', 'base')
    base = git(origin, 'rev-parse', 'HEAD')
    put(origin, 'README.md', 'old\n[bad](missing.md)\n')
    git(origin, 'commit', '-qam', 'head')
    head = git(origin, 'rev-parse', 'HEAD')
    clone = tmp_path / 'clone'
    subprocess.run(['git', 'clone', '-q', '--depth=1', origin.as_uri(), str(clone)], check=True)
    result = subprocess.run(['python3', str(GUARD), base, head], cwd=clone, capture_output=True, text=True)
    assert result.returncode == 1
    assert 'missing link target missing.md' in result.stdout


def test_missing_commit_fails(tmp_path):
    git(tmp_path, 'init', '-q')
    result = subprocess.run(['python3', str(GUARD), 'missing', 'also-missing'], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode != 0
    assert '::error::docs-ref-guard:' in result.stderr


def test_diverged_base_uses_merge_base(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "user.name", "Test")
    put(tmp_path, "README.md", "[old](new-on-base.md)\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "root")
    git(tmp_path, "checkout", "-qb", "feature")
    put(tmp_path, "README.md", "[old](new-on-base.md)\nfeature\n")
    git(tmp_path, "commit", "-qam", "feature")
    head = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "checkout", "-q", "--detach", "HEAD~1")
    put(tmp_path, "new-on-base.md", "base only\n")
    git(tmp_path, "add", "new-on-base.md")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD")
    git(tmp_path, "checkout", "-q", "feature")
    result = subprocess.run(["python3", str(GUARD), base, head], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr
