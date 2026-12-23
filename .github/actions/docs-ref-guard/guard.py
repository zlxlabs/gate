#!/usr/bin/env python3
"""Check only references introduced or invalidated by this PR."""
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from urllib.parse import unquote, urlsplit

LINK = re.compile(r'\[[^\]]*\]\(\s*(?:<([^>]+)>|([^\s)]+))(?:\s+["\'][^)]*["\'])?\s*\)')
REFERENCE = re.compile(r'^\s*\[[^\]]+\]:\s*(?:<([^>]+)>|([^\s]+))', re.MULTILINE)
INLINE_CODE = re.compile(r'(`+).*?\1')
EXCLUDED = tuple(f'docs/{name}/' for name in (
    'archive', 'sessions', 'designs', 'reports', 'research', 'ref', 'agent_CI'
))


def live(path):
    p = PurePosixPath(path)
    if path.startswith(EXCLUDED) or path.startswith('tests/fixtures/'):
        return False
    return (p.name == 'README.md' or
            len(p.parts) == 1 and (p.name in ('AGENTS.md', 'CLAUDE.md') or
            p.name.startswith('README') and p.suffix == '.md')) or (
            len(p.parts) >= 3 and p.parts[:2] in (('docs', 'guides'), ('docs', 'runbooks'))
            and p.suffix == '.md')


def target(doc, raw):
    raw = raw.strip()
    if not raw or raw.startswith('#') or '<' in raw or '${' in raw:
        return None
    url = urlsplit(raw)
    if url.scheme or url.netloc or raw.startswith('/'):
        return None
    return os.path.normpath(os.path.join(os.path.dirname(doc), unquote(url.path)))


def links(text):
    return [m.group(1) or m.group(2) for pattern in (LINK, REFERENCE)
            for m in pattern.finditer(text)]


def git(*args):
    return subprocess.check_output(['git', *args], stderr=subprocess.PIPE)


def main(base, head):
    for ref in (base, head):
        if not ref:
            raise ValueError('base-sha and head-sha are required')
        git('cat-file', '-e', ref + '^{commit}')
    base = git('merge-base', base, head).decode().strip()
    fields = git('diff', '--name-status', '-z', '-M', base, head).decode().split('\0')
    deleted, changed = [], []
    i = 0
    while i < len(fields) - 1:
        status, path = fields[i:i + 2]
        i += 2
        old_path = path
        if status.startswith('R'):
            deleted.append(path)
            path = fields[i]
            i += 1
        elif status == 'D':
            deleted.append(path)
        if status[0] in 'AMR' and live(path):
            changed.append((old_path, path))
    errors = []
    if deleted:
        for name in git('ls-files', '-z').decode().split('\0'):
            if not name or not live(name) or not Path(name).is_file():
                continue
            text = Path(name).read_text(encoding='utf-8')
            resolved = {target(name, raw) for raw in links(text)}
            for path in deleted:
                boundary = r'(?<![A-Za-z0-9_./-])' + re.escape(path) + r'(?![A-Za-z0-9_./-])'
                if re.search(boundary, text) or path in resolved:
                    errors.append(f'{name}: references deleted or renamed {path}')
    for old_name, name in changed:
        # Build code-block state from the complete head document, not just the hunk.
        fence = None
        code_lines = set()
        for number, text in enumerate(Path(name).read_text(encoding='utf-8').splitlines(), 1):
            marker = re.match(r'^\s{0,3}(`{3,}|~{3,})', text)
            if fence:
                code_lines.add(number)
                if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                    fence = None
            elif marker:
                fence = marker.group(1)
                code_lines.add(number)
        diff = git('diff', '--no-ext-diff', '-M', '-U0', base, head, '--', old_name, name).decode('utf-8')
        line_number = None
        for line in diff.splitlines():
            hunk = re.match(r'^@@ -\d+(?:,\d+)? \+(\d+)', line)
            if line.startswith('diff --git '):
                line_number = None
            elif hunk:
                line_number = int(hunk.group(1))
            elif line_number is not None and line.startswith('+'):
                if line_number not in code_lines:
                    for raw in links(INLINE_CODE.sub('', line[1:])):
                        dest = target(name, raw)
                        if dest is not None and not Path(dest).exists():
                            errors.append(f'{name}: missing link target {dest}')
                line_number += 1
            elif line_number is not None and line.startswith(' '):
                line_number += 1
    for error in errors:
        print(f'::error::docs-ref-guard: {error}')
    return bool(errors)


if __name__ == '__main__':
    try:
        sys.exit(main(*sys.argv[1:]))
    except (subprocess.CalledProcessError, ValueError, TypeError) as exc:
        print(f'::error::docs-ref-guard: {exc}', file=sys.stderr)
        sys.exit(1)
