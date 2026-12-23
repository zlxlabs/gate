import importlib.util
import json
import subprocess
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / '.github/actions/preflight-secret-scan/scan_secrets.py'
spec = importlib.util.spec_from_file_location('preflight_scan', SCRIPT)
scanner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scanner)


def test_findings_counter_and_detector_flags(monkeypatch, tmp_path):
    seen = []
    def fake_run(command, cwd, timeout):
        seen.append(command)
        return json.dumps({'results': {'./x': [{'type': 'kind', 'hashed_secret': 'opaque'}, {'type': 'kind', 'hashed_secret': 'opaque'}]}}).encode()
    monkeypatch.setattr(scanner, 'run', fake_run)
    after = scanner.findings('detector', tmp_path)
    assert sum((after - scanner.Counter({('x', 'kind', 'opaque'): 1})).values()) == 1
    for name in ('HexHighEntropyString', 'Base64HighEntropyString', 'KeywordDetector'):
        assert ['--disable-plugin', name] == seen[0][seen[0].index(name)-1:seen[0].index(name)+1]
    assert '--no-verify' in seen[0] and '--all-files' in seen[0]
    assert ['--disable-filter', 'detect_secrets.filters.allowlist.is_line_allowlisted'] == seen[0][seen[0].index('--disable-filter'):seen[0].index('--disable-filter') + 2]


def test_delete_only_never_needs_detector(tmp_path):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path).decode().strip()
    git('init', '-q')
    git('config', 'user.email', 'test@example.invalid')
    git('config', 'user.name', 'test')
    (tmp_path / 'file').write_text('test')
    git('add', 'file')
    git('commit', '-qm', 'base')
    base = git('rev-parse', 'HEAD')
    git('rm', '-q', 'file')
    git('commit', '-qm', 'delete')
    head = git('rev-parse', 'HEAD')
    result = subprocess.run(['python3', str(SCRIPT), '--base-sha', base, '--head-sha', head], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 0
    assert result.stdout.strip() == 'PREFLIGHT-SECRET-SCAN result=success'
    assert not result.stderr


def test_invalid_sha_reason_is_safe(tmp_path):
    result = subprocess.run(['python3', str(SCRIPT), '--base-sha', 'bad', '--head-sha', 'a' * 40], cwd=tmp_path, capture_output=True, text=True)
    assert result.returncode == 2
    assert result.stderr.strip() == 'PREFLIGHT-SECRET-SCAN result=unavailable reason=invalid_sha'
    assert not result.stdout


def test_changed_blobs_baseline_pragma_and_duplicates(monkeypatch, tmp_path):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path).decode().strip()
    git('init', '-q')
    git('config', 'user.email', 'test@example.invalid')
    git('config', 'user.name', 'test')
    (tmp_path / 'file').write_text('sample\n')
    git('add', '.')
    git('commit', '-qm', 'base')
    base = git('rev-parse', 'HEAD')
    (tmp_path / 'file').write_text('sample\nsample # pragma: allowlist secret\n')
    (tmp_path / '.secrets.baseline').write_text('sample\n')
    (tmp_path / 'sub').mkdir()
    (tmp_path / 'sub/.secrets.baseline').write_text('sample\n')
    git('add', '.')
    git('commit', '-qm', 'head')
    head = git('rev-parse', 'HEAD')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(scanner, 'detector', lambda: 'fake')
    seen = []
    def fake_findings(binary, root):
        files = {str(p.relative_to(root)): p.read_text() for p in root.rglob('*') if p.is_file()}
        seen.append(files)
        return scanner.Counter({(path, 'kind', 'opaque'): text.count('sample') for path, text in files.items()})
    monkeypatch.setattr(scanner, 'findings', fake_findings)
    assert scanner.scan(base, head, None) == 2
    assert seen[1]['file'] == 'sample\nsample \n'
    assert '.secrets.baseline' not in seen[1]
    assert 'sub/.secrets.baseline' in seen[1]


def test_empty_before_is_not_scanned(monkeypatch, tmp_path):
    monkeypatch.setattr(scanner, 'git', lambda args, reason: b'A\0new\0' if 'diff' in args else b'')
    monkeypatch.setattr(scanner, 'tree', lambda rev, paths: {'new': 'abc'} if rev == 'b' * 40 else {})
    monkeypatch.setattr(scanner, 'blob', lambda oid: b'content')
    monkeypatch.setattr(scanner, 'detector', lambda: 'fake')
    seen = []
    monkeypatch.setattr(scanner, 'findings', lambda binary, root: seen.append(root.name) or scanner.Counter())
    assert scanner.scan('a' * 40, 'b' * 40, 'c' * 40) == 0
    assert seen == ['after']


def test_unsafe_paths_rejected(monkeypatch):
    import pytest
    for path in (b'/outside', b'../outside'):
        monkeypatch.setattr(scanner, 'git', lambda args, reason: b'A\0' + path + b'\0')
        with pytest.raises(scanner.ScanUnavailable, match='git_blob_failed'):
            scanner.scan('a' * 40, 'b' * 40, 'c' * 40)


def test_type_change_and_rename_compare_real_git_blobs(monkeypatch, tmp_path):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path).decode().strip()
    git('init', '-q')
    git('config', 'user.email', 'test@example.invalid')
    git('config', 'user.name', 'test')
    (tmp_path / 'link').symlink_to('target')
    (tmp_path / 'old').write_text('credential sample\n')
    git('add', '.')
    git('commit', '-qm', 'base')
    base = git('rev-parse', 'HEAD')
    (tmp_path / 'link').unlink()
    (tmp_path / 'link').write_text('credential sample\n')
    git('mv', 'old', 'new')
    git('add', '.')
    git('commit', '-qm', 'head')
    head = git('rev-parse', 'HEAD')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(scanner, 'detector', lambda: 'fake')
    seen = []
    def fake_findings(binary, root):
        files = {p.relative_to(root).as_posix(): p.read_text() for p in root.rglob('*') if p.is_file()}
        seen.append(files)
        return scanner.Counter({(path, 'kind', 'opaque'): text.count('credential') for path, text in files.items()})
    monkeypatch.setattr(scanner, 'findings', fake_findings)
    assert scanner.scan(base, head, None) == 1
    assert seen == [{'new': 'credential sample\n'}, {'link': 'credential sample\n', 'new': 'credential sample\n'}]


def test_all_unavailable_reasons_are_safe(monkeypatch, capsys):
    import sys
    monkeypatch.setattr(sys, 'argv', ['scan', '--base-sha', 'a' * 40, '--head-sha', 'b' * 40])
    for code in sorted(scanner.ScanUnavailable.CODES):
        def fail(*args):
            raise scanner.ScanUnavailable(code)
        monkeypatch.setattr(scanner, 'scan', fail)
        assert scanner.main() == 2
        output = capsys.readouterr()
        assert output.out == ''
        assert output.err == f'PREFLIGHT-SECRET-SCAN result=unavailable reason={code}\n'
    assert str(scanner.ScanUnavailable('secret hash exception')) == 'git_blob_failed'


def test_duplicate_credential_survives_detector_dedup(monkeypatch, tmp_path):
    def git(*args):
        return subprocess.check_output(['git', *args], cwd=tmp_path).decode().strip()
    git('init', '-q')
    git('config', 'user.email', 'test@example.invalid')
    git('config', 'user.name', 'test')
    marker = '-----BEGIN RSA PRIVATE KEY-----\n'
    (tmp_path / 'k').write_text(marker)
    git('add', 'k')
    git('commit', '-qm', 'base')
    base = git('rev-parse', 'HEAD')
    (tmp_path / 'k').write_text(marker + marker.rstrip('\n') + ' # pragma: allowlist secret\n')
    git('add', 'k')
    git('commit', '-qm', 'head')
    head = git('rev-parse', 'HEAD')
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(scanner, 'detector', lambda: 'fake')

    def deduping_run(command, cwd, timeout):
        results = {}
        for path in Path(cwd).rglob('*'):
            if path.is_file() and b'BEGIN RSA PRIVATE KEY' in path.read_bytes():
                results[path.relative_to(cwd).as_posix()] = [{'type': 'Private Key', 'hashed_secret': 'opaque'}]
        return json.dumps({'results': results}).encode()

    monkeypatch.setattr(scanner, 'run', deduping_run)
    assert scanner.scan(base, head, None) == 1


def test_action_script_passes_inputs_and_maps_exit(tmp_path):
    import os
    import yaml
    action = yaml.safe_load((SCRIPT.parent / 'action.yml').read_text())
    step = action['runs']['steps'][0]
    assert step['env'] == {'BASE_SHA': '${{ inputs.base-sha }}', 'HEAD_SHA': '${{ inputs.head-sha }}', 'MERGE_BASE_SHA': '${{ inputs.merge-base-sha }}'}
    fake = tmp_path / 'scan_secrets.py'
    fake.write_text('import os, sys\nopen(os.environ["ARGS"], "w").write("\\n".join(sys.argv[1:]))\nsys.exit(int(os.environ["RC"]))\n')
    for rc, expected in [(0, 'success'), (1, 'blocked'), (2, 'unavailable'), (42, 'unavailable')]:
        output, args = tmp_path / 'out', tmp_path / 'args'
        output.write_text('')
        env = dict(os.environ, BASE_SHA='base', HEAD_SHA='head', MERGE_BASE_SHA='merge', GITHUB_ACTION_PATH=str(tmp_path), GITHUB_OUTPUT=str(output), ARGS=str(args), RC=str(rc))
        result = subprocess.run(['bash', '-e', '-c', step['run']], env=env)
        assert result.returncode == (0 if rc == 0 else 1)
        assert output.read_text() == f'preflight-result={expected}\n'
        assert args.read_text().splitlines() == ['--base-sha', 'base', '--head-sha', 'head', '--merge-base-sha', 'merge']
