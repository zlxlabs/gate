#!/usr/bin/env python3
"""Incremental high-confidence scan of committed Git blobs."""
import argparse
from collections import Counter
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import sys


class ScanUnavailable(Exception):
    CODES = frozenset({'invalid_sha', 'invalid_exclude_file', 'git_merge_base_failed',
                       'git_diff_failed', 'git_blob_failed', 'detector_missing',
                       'detector_version_mismatch', 'detector_timeout',
                       'detector_exec_failed', 'detector_output_invalid'})

    def __init__(self, code):
        super().__init__(code if code in self.CODES else 'git_blob_failed')


def git(args, reason):
    try:
        result = subprocess.run(['git', *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except OSError:
        raise ScanUnavailable(reason) from None
    if result.returncode:
        raise ScanUnavailable(reason)
    return result.stdout


def tree(revision, paths):
    data = git(['--literal-pathspecs', 'ls-tree', '-r', '-z', revision, '--', *paths], 'git_blob_failed')
    result = {}
    for record in data.split(b'\0'):
        if record:
            try:
                meta, path = record.split(b'\t', 1)
                mode, kind, oid = meta.split(b' ')
            except ValueError:
                raise ScanUnavailable('git_blob_failed') from None
            if mode in (b'100644', b'100755') and kind == b'blob':
                result[os.fsdecode(path)] = oid.decode('ascii')
    return result


def blob(oid):
    return git(['cat-file', 'blob', oid], 'git_blob_failed')


def detector():
    installed = '/opt/gate-hub/preflight-venv/bin/detect-secrets'
    binary = installed if os.path.isfile(installed) and os.access(installed, os.X_OK) else shutil.which('detect-secrets')
    if not binary:
        raise ScanUnavailable('detector_missing')
    version = run([binary, '--version'], None, 15)
    if version.strip() != b'1.5.0':
        raise ScanUnavailable('detector_version_mismatch')
    return binary


def run(command, cwd, timeout):
    try:
        result = subprocess.run(command, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        raise ScanUnavailable('detector_timeout') from None
    except OSError:
        raise ScanUnavailable('detector_exec_failed') from None
    if result.returncode:
        raise ScanUnavailable('detector_exec_failed')
    return result.stdout


def source_path(path):
    relative = path.removeprefix('./')
    line, slash, original = relative.partition('/')
    if slash and line.isdigit() and original:
        return original
    return relative


def line_tree(root, dest):
    # detect-secrets 1.5.0 drops later copies of the same secret in one file.
    # One line per file keeps basename filters and makes each copy countable.
    for path in Path(root).rglob('*'):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        data = path.read_bytes()
        try:
            lines = data.decode('utf-8').splitlines()
        except UnicodeDecodeError:
            target = Path(dest) / '0' / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            continue
        for number, line in enumerate(lines, 1):
            target = Path(dest) / str(number) / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(line + '\n', encoding='utf-8')


def findings(binary, root):
    command = [binary, 'scan', '--no-verify', '--all-files', '--disable-filter', 'detect_secrets.filters.allowlist.is_line_allowlisted', '--disable-plugin', 'HexHighEntropyString', '--disable-plugin', 'Base64HighEntropyString', '--disable-plugin', 'KeywordDetector', '.']
    with tempfile.TemporaryDirectory(prefix='gate-secret-lines-') as temp:
        line_tree(root, temp)
        payload = run(command, temp, 300)
    try:
        results = json.loads(payload)['results']
        if not isinstance(results, dict):
            raise ValueError()
        counter = Counter()
        for path, entries in results.items():
            if not isinstance(path, str) or not isinstance(entries, list):
                raise ValueError()
            for entry in entries:
                kind, secret = entry['type'], entry['hashed_secret']
                if not isinstance(kind, str) or not isinstance(secret, str) or not kind or not secret:
                    raise ValueError()
                counter[(source_path(path), kind, secret)] += 1
        return counter
    except (ValueError, TypeError, KeyError):
        raise ScanUnavailable('detector_output_invalid') from None


def scan(base, head, merge):
    if any(not re.fullmatch('[0-9a-fA-F]{40}', sha) for sha in (base, head, merge) if sha is not None):
        raise ScanUnavailable('invalid_sha')
    if merge is None:
        merge = git(['merge-base', base, head], 'git_merge_base_failed').decode('ascii').strip()
        if not re.fullmatch('[0-9a-fA-F]{40}', merge):
            raise ScanUnavailable('git_merge_base_failed')
    records = iter(git(['diff', '--name-status', '-z', '-M', '--diff-filter=ACMRT', merge, head], 'git_diff_failed').split(b'\0'))
    changes = {}
    try:
        for status in records:
            if not status:
                continue
            first = os.fsdecode(next(records))
            path = os.fsdecode(next(records)) if status[:1] in (b'R', b'C') else first
            if path != '.secrets.baseline':
                changes[path] = first
    except StopIteration:
        raise ScanUnavailable('git_diff_failed') from None
    paths = list(changes)
    if not paths:
        return 0
    for path in [*paths, *changes.values()]:
        if os.path.isabs(path) or '..' in path.split('/') or '\x00' in path:
            raise ScanUnavailable('git_blob_failed')
    base_tree = tree(base, ['.gate/secret-scan-exclude'])
    patterns = []
    if '.gate/secret-scan-exclude' in base_tree:
        try:
            text = blob(base_tree['.gate/secret-scan-exclude']).decode('utf-8')
            if '\x00' in text:
                raise ValueError()
            patterns = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith('#')]
        except (UnicodeDecodeError, ValueError):
            raise ScanUnavailable('invalid_exclude_file') from None
    after_tree = tree(head, paths)
    paths = [p for p in paths if p in after_tree and not any(fnmatch.fnmatchcase(p, pattern) for pattern in patterns)]
    if not paths:
        return 0
    old_tree = tree(merge, [changes[p] for p in paths])
    before_tree = {p: old_tree[changes[p]] for p in paths if changes[p] in old_tree}
    binary = detector()
    with tempfile.TemporaryDirectory(prefix='gate-secret-scan-') as temp:
        roots = [Path(temp) / 'before', Path(temp) / 'after']
        for root, objects in zip(roots, (before_tree, after_tree)):
            root.mkdir()
            for path in paths:
                if path in objects:
                    target = root / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(re.sub(rb'#\s*pragma:\s*allowlist\s*secret', b'', blob(objects[path])))
        before = findings(binary, roots[0]) if before_tree else Counter()
        after = findings(binary, roots[1])
        return sum((after - before).values())


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base-sha', required=True)
    parser.add_argument('--head-sha', required=True)
    parser.add_argument('--merge-base-sha')
    args = parser.parse_args()
    try:
        count = scan(args.base_sha, args.head_sha, args.merge_base_sha)
    except ScanUnavailable as exc:
        print(f'PREFLIGHT-SECRET-SCAN result=unavailable reason={exc}', file=sys.stderr)
        return 2
    except OSError:
        print('PREFLIGHT-SECRET-SCAN result=unavailable reason=git_blob_failed', file=sys.stderr)
        return 2
    if count:
        print(f'PREFLIGHT-SECRET-SCAN result=blocked findings={count}', file=sys.stderr)
        return 1
    print('PREFLIGHT-SECRET-SCAN result=success')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
