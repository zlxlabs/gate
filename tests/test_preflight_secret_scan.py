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
    assert result.stdout.strip() == 'PREFLIGHT-SECRET-SCAN result=unavailable reason=invalid_sha'
    assert not result.stderr
