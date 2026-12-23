#!/usr/bin/env python3
"""Check only references introduced or invalidated by this PR."""
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from urllib.parse import unquote, urlsplit

REFERENCE = re.compile(r'^\s*\[[^\]]+\]:\s*(?:<([^>]+)>|([^\s]+))', re.MULTILINE)
INLINE_CODE = re.compile(r'(`+).*?\1')
EXCLUDED = tuple(f'docs/{name}/' for name in (
    'archive', 'sessions', 'designs', 'reports', 'research', 'ref', 'agent_CI'
))


def live(path):
    p = PurePosixPath(path)
    if path.startswith(EXCLUDED) or path.startswith(('tests/fixtures/', 'retro/')):
        return False
    if p.name == 'CHANGELOG.md':
        return False
    if p.suffix == '.md' and (p.name.startswith('README') or p.name in ('AGENTS.md', 'CLAUDE.md')):
        return True
    if len(p.parts) == 1 and p.name == 'CONTRIBUTING.md':
        return True
    return p.suffix == '.md' and (len(p.parts) == 2 and p.parts[0] == 'docs' or
        len(p.parts) >= 3 and p.parts[:2] in (('docs', 'guides'), ('docs', 'runbooks')))


def target(doc, raw):
    raw = raw.strip()
    if not raw or raw.startswith('#') or '<' in raw or '${' in raw:
        return None
    url = urlsplit(raw)
    if url.scheme or url.netloc or raw.startswith('/'):
        return None
    return os.path.normpath(os.path.join(os.path.dirname(doc), unquote(url.path)))


def links(text):
    result = [m.group(1) or m.group(2) for m in REFERENCE.finditer(text)]
    # Track nested link text and balanced destination parentheses, respecting escapes.
    for start, char in enumerate(text):
        if char != '[' or start and text[start - 1] == '\\':
            continue
        depth, i = 1, start + 1
        while i < len(text) and depth:
            if text[i] == '\\':
                i += 2
                continue
            depth += (text[i] == '[') - (text[i] == ']')
            i += 1
        if depth or i >= len(text) or text[i] != '(':
            continue
        i += 1
        while i < len(text) and text[i] in ' \t':
            i += 1
        if i < len(text) and text[i] == '<':
            end = text.find('>', i + 1)
            if end != -1 and re.match(r'''\s*(?:["'][^\n]*["']\s*)?\)''', text[end + 1:]):
                result.append(text[i + 1:end])
            continue
        begin, depth = i, 0
        while i < len(text):
            if text[i] == '\\' and i + 1 < len(text):
                i += 2
                continue
            if text[i] == '(':
                depth += 1
            elif text[i] == ')':
                if not depth:
                    break
                depth -= 1
            elif text[i].isspace() and not depth:
                break
            i += 1
        if i > begin and not depth and re.match(r'''\s*(?:["'][^\n]*["']\s*)?\)''', text[i:]):
            result.append(text[begin:i])
    return result


def git(*args):
    return subprocess.check_output(['git', *args], stderr=subprocess.PIPE)


def main(base, head):
    if not base or not head:
        raise ValueError('base-sha and head-sha are required')
    probe = subprocess.run(['git', 'merge-base', base, head], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if probe.returncode and 'origin' in git('remote').decode().splitlines():
        for ref in (base, head):
            git('fetch', '--no-tags', '--depth=50', 'origin', ref)
        probe = subprocess.run(['git', 'merge-base', base, head], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if probe.returncode and git('rev-parse', '--is-shallow-repository').strip() == b'true':
            git('fetch', '--no-tags', '--unshallow', 'origin')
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
            text = re.sub(r'^(?:\s{0,3}>[ \t]?)+', '', text)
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
