import importlib.util
import json
import os
import subprocess
from collections import Counter
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).parents[1] / ".github/actions/preflight-secret-scan/scan_secrets.py"
SPEC = importlib.util.spec_from_file_location("preflight_secret_scan", MODULE_PATH)
scanner = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scanner)


def _git(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True).stdout


def _commit(repo, message):
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", message)
    return _git(repo, "rev-parse", "HEAD").decode().strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    path = tmp_path / "repo"
    path.mkdir()
    monkeypatch.chdir(path)
    _git(path, "init", "-q")
    _git(path, "config", "user.email", "gate@example.invalid")
    _git(path, "config", "user.name", "Gate Test")
    (path / "ordinary.txt").write_text("old line\n", encoding="utf-8")
    base = _commit(path, "base")
    return path, base


def test_export_uses_regular_git_blobs_and_disables_inline_allowlist(repo, tmp_path):
    path, base = repo
    baseline_body = json.dumps(
        {"results": {"ordinary.txt": [{"type": "Token", "hashed_" + "secret": "a" * 40}]}}
    ) + "\n"
    (path / ".secrets.baseline").write_text(baseline_body, encoding="utf-8")
    base = _commit(path, "add trusted baseline")
    (path / "ordinary.txt").write_text("token # pragma: allowlist secret\n", encoding="utf-8")
    os.symlink("/etc/passwd", path / "escape")
    (path / "directory").mkdir()
    (path / "directory" / "nested.txt").write_text("nested", encoding="utf-8")
    (path / "directory" / ".secrets.baseline").write_text("nested baseline must still be scanned", encoding="utf-8")
    _git(path, "add", "-A")
    exported, patterns = scanner.export_blobs(base, tmp_path / "out")
    assert patterns == ()
    assert set(exported) == {"ordinary.txt", "directory/nested.txt", "directory/.secrets.baseline"}
    assert not (tmp_path / "out/.secrets.baseline").exists()
    assert (tmp_path / "out/ordinary.txt").read_bytes() == b"token \n"
    assert not (tmp_path / "out/escape").exists()

    # Modifying the root baseline must still export non-hash fields so smuggled secrets are scanned.
    tampered = json.dumps(
        {"results": {"ordinary.txt": [{"type": "Token", "hashed_" + "secret": "a" * 40, "smuggled": "raw-token-value"}]}}
    ) + "\n"
    (path / ".secrets.baseline").write_text(tampered, encoding="utf-8")
    _git(path, "add", ".secrets.baseline")
    exported2, _ = scanner.export_blobs(base, tmp_path / "out2")
    assert ".secrets.baseline" in exported2
    exported_baseline = (tmp_path / "out2/.secrets.baseline").read_text(encoding="utf-8")
    assert "raw-token-value" in exported_baseline
    assert "a" * 40 not in exported_baseline


def test_export_supports_non_utf8_git_paths(repo, tmp_path):
    path, base = repo
    raw_name = b"nonutf8-\xff.txt"
    fd = os.open(os.fsencode(path) + b"/" + raw_name, os.O_WRONLY | os.O_CREAT, 0o600)
    os.write(fd, b"content")
    os.close(fd)
    _git(path, "add", "-A")
    exported, _ = scanner.export_blobs(base, tmp_path / "out")
    assert any(path_name.startswith("nonutf8-") for path_name in exported)


def test_counter_multiplicity_and_default_branch_baseline(repo, monkeypatch):
    path, base = repo
    trusted = {
        "results": {
            "ordinary.txt": [
                {"type": "Token", "hashed_secret": "trusted-hash"},
                {"type": "Token", "hashed_secret": "trusted-hash"},
            ]
        }
    }
    (path / ".secrets.baseline").write_text(json.dumps(trusted), encoding="utf-8")
    base = _commit(path, "trusted baseline")
    # A PR-controlled baseline must not suppress the additional occurrence.
    (path / ".secrets.baseline").write_text('{"results": {}}', encoding="utf-8")
    _git(path, "add", "-A")

    def results(_root):
        return {
            "ordinary.txt": [
                {"type": "Token", "hashed_secret": "trusted-hash"},
                {"type": "Token", "hashed_secret": "trusted-hash"},
                {"type": "Token", "hashed_secret": "new-hash"},
            ]
        }

    monkeypatch.setattr(scanner, "_run_detector", results)
    assert scanner.new_finding_count(base, path, ["ordinary.txt"], ()) == 1


def test_no_baseline_scans_only_added_lines(repo, monkeypatch, tmp_path):
    path, base = repo
    scan_root = tmp_path / "scan-root"
    scan_root.mkdir()
    (path / "ordinary.txt").write_text("old line\nnew secret # pragma: allowlist secret\n", encoding="utf-8")
    _git(path, "add", "-A")
    seen = {}

    def results(root):
        seen["payload"] = (root / "diff-added-lines.txt").read_bytes()
        return {}

    monkeypatch.setattr(scanner, "_run_detector", results)
    assert scanner.new_finding_count(base, scan_root, ["ordinary.txt"], ()) == 0
    assert seen["payload"] == b"new secret \n"


def test_default_branch_exclusions_are_trusted(repo, tmp_path):
    path, base = repo
    (path / ".gate").mkdir()
    (path / ".gate/secret-scan-exclude").write_text("generated/**\n", encoding="utf-8")
    base = _commit(path, "trusted exclusions")
    (path / ".gate/secret-scan-exclude").write_text("ordinary.txt\n", encoding="utf-8")
    (path / "generated").mkdir()
    (path / "generated/output.txt").write_text("generated", encoding="utf-8")
    _git(path, "add", "-A")
    exported, patterns = scanner.export_blobs(base, tmp_path / "out")
    assert patterns == ("generated/**",)
    assert "generated/output.txt" not in exported
    assert "ordinary.txt" in exported


def test_cli_neither_prints_plaintext_nor_hashes(repo, monkeypatch, capsys):
    _path, base = repo
    monkeypatch.setattr(scanner, "scan", lambda _base: 2)
    assert scanner.main(["--base-sha", base]) == 1
    captured = capsys.readouterr()
    assert "findings=2" in captured.err
    assert "plaintext-value" not in captured.out + captured.err
    assert "hashed_secret" not in captured.out + captured.err


def test_detector_failure_is_generic(repo, monkeypatch, capsys):
    _path, base = repo
    monkeypatch.setattr(scanner, "scan", lambda _base: (_ for _ in ()).throw(scanner.ScanUnavailable("secret-value")))
    assert scanner.main(["--base-sha", base]) == 2
    captured = capsys.readouterr()
    assert "secret-value" not in captured.out + captured.err
    assert "result=unavailable" in captured.err


def test_no_baseline_keeps_plus_prefixed_and_binary_added_lines(repo, monkeypatch, tmp_path):
    path, base = repo
    scan_root = tmp_path / "scan-root"
    scan_root.mkdir()
    (path / "ordinary.txt").write_text("old line\n++plus-prefixed-token\n", encoding="utf-8")
    (path / "secret[1].txt").write_text("pathspec-glob-secret\n", encoding="utf-8")
    (path / "blob.bin").write_bytes(b"\x00header\xff\rcr-hidden-secret\nbinary-secret-line\n")
    _git(path, "add", "-A")
    seen = {}

    def results(root):
        seen["payload"] = (root / "diff-added-lines.txt").read_bytes()
        return {}

    monkeypatch.setattr(scanner, "_run_detector", results)
    assert scanner.new_finding_count(base, scan_root, ["ordinary.txt", "secret[1].txt", "blob.bin"], ()) == 0
    assert b"\x00" not in seen["payload"]
    assert b"\r" not in seen["payload"]
    seen["payload"].decode("utf-8")
    assert b"++plus-prefixed-token\n" in seen["payload"]
    assert b"pathspec-glob-secret\n" in seen["payload"]
    assert b"cr-hidden-secret\n" in seen["payload"]
    assert b"binary-secret-line\n" in seen["payload"]


def test_action_exits_nonzero_on_blocked_so_preflight_classifies_blocked():
    action_text = (MODULE_PATH.parent / "action.yml").read_text(encoding="utf-8")
    assert '[ "$result" = success ]' in action_text


def test_detector_command_enforces_pinned_version(tmp_path, monkeypatch):
    fake_bin = tmp_path / "detect-secrets"
    fake_bin.write_text("#!/bin/sh\necho 1.4.0\n", encoding="utf-8")
    fake_bin.chmod(0o755)
    monkeypatch.setattr(scanner, "Path", lambda _p: tmp_path / "missing")
    monkeypatch.setattr(scanner.shutil, "which", lambda _name: str(fake_bin))
    with pytest.raises(scanner.ScanUnavailable, match="version mismatch"):
        scanner._detector_command()

    fake_bin.write_text("#!/bin/sh\necho 1.5.0\n", encoding="utf-8")
    assert scanner._detector_command() == [str(fake_bin)]
