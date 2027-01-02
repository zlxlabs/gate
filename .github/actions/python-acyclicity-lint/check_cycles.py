#!/usr/bin/env python3
"""Stateless Python runtime import-cycle ratchet using local Git objects."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import selectors
import subprocess
import time
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any, NamedTuple

SCHEMA = "python-acyclicity/v1"
CONFIG_PATH = ".gate/python-acyclicity.json"
MAX_CONFIG_BYTES = 256 * 1024
MAX_PY_FILE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_PY_BYTES = 128 * 1024 * 1024
MAX_VIOLATIONS = 20
MAX_SITES_PER_VIOLATION = 5
MAX_MODULES_PER_SCC = 30
GIT_TIMEOUT_SECONDS = 30.0
STREAM_CHUNK_BYTES = 64 * 1024
REGULAR_FILE_MODES = frozenset({b"100644", b"100755"})
SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
OID_RE = re.compile(r"^[0-9a-f]{40}$")
TYPING_MODULES = frozenset({"typing", "typing_extensions"})


class CheckFailure(Exception):
    def __init__(self, status: str, reason: str, violations: list[dict[str, Any]] | None = None) -> None:
        super().__init__(reason)
        self.status, self.reason, self.violations = status, reason, violations or []


class RootSpec(NamedTuple):
    package_root: str
    scan_dir: str


class Config(NamedTuple):
    roots: tuple[RootSpec, ...]
    exclude_dirs: tuple[str, ...]


class ModuleInfo(NamedTuple):
    name: str
    rel_path: str
    oid: str
    is_pkg: bool
    package: str
    root_index: int


class RawImport(NamedTuple):
    lineno: int
    col_offset: int
    kind: str  # "import" | "from"
    level: int
    module: str
    names: tuple[str, ...]


class ImportSite(NamedTuple):
    file: str
    line: int
    col: int
    kind: str  # "direct" | "parent_init"


class TreeGraph(NamedTuple):
    sccs: tuple[frozenset[str], ...]
    edges: dict[tuple[str, str], list[ImportSite]]


def _display_path(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def _result(
    status: str, reason: str, merge_base_sha: str, head_sha: str, *,
    base_scc_count: int = 0, head_scc_count: int = 0,
    violations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    items = violations or []
    return {
        "schema": SCHEMA, "status": status, "reason": reason,
        "merge_base_sha": merge_base_sha, "head_sha": head_sha,
        "base_scc_count": base_scc_count, "head_scc_count": head_scc_count,
        "violation_count": len(items), "truncated": len(items) > MAX_VIOLATIONS,
        "violations": items[:MAX_VIOLATIONS],
    }


def _run_git(repo: Path, args: list[str], *, reason: str, timeout: float = GIT_TIMEOUT_SECONDS) -> bytes:
    try:
        proc = subprocess.run(
            ["git", "--literal-pathspecs", *args],
            cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise CheckFailure("unavailable", "timeout") from exc
    except OSError as exc:
        raise CheckFailure("unavailable", reason) from exc
    if proc.returncode != 0:
        raise CheckFailure("unavailable", reason)
    return proc.stdout


def _resolve_commit(repo: Path, rev: str, *, require_sha: bool) -> str:
    text = rev.strip()
    if not text or (require_sha and not SHA_RE.fullmatch(text)):
        raise CheckFailure("unavailable", "invalid_sha")
    out = _run_git(repo, ["rev-parse", "--verify", "--end-of-options", f"{text}^{{commit}}"], reason="commit_missing")
    sha = out.decode("ascii", errors="replace").strip().lower()
    if not OID_RE.fullmatch(sha):
        raise CheckFailure("unavailable", "commit_missing")
    return sha


def _stream_blobs(
    repo: Path, oids: list[str], on_blob: Callable[[str, bytes], None], *,
    max_file_bytes: int, max_total_bytes: int | None = None, timeout: float = GIT_TIMEOUT_SECONDS,
) -> None:
    """Stream validated 40-hex blob OIDs through `git cat-file --batch`."""
    unique = dict.fromkeys(oids)
    if not unique:
        return
    if any(not OID_RE.fullmatch(oid) for oid in unique):
        raise CheckFailure("unavailable", "git_tree_malformed")
    deadline = time.monotonic() + timeout

    def remaining() -> float:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise CheckFailure("unavailable", "timeout")
        return seconds

    try:
        with subprocess.Popen(
            ["git", "--literal-pathspecs", "cat-file", "--batch"], cwd=repo,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0,
        ) as proc, selectors.DefaultSelector() as selector:
            try:
                assert proc.stdin is not None and proc.stdout is not None
                fd = proc.stdout.fileno()
                os.set_blocking(fd, False)
                selector.register(fd, selectors.EVENT_READ)
                buf = bytearray()

                def fill() -> None:
                    if not selector.select(remaining()):
                        raise CheckFailure("unavailable", "timeout")
                    block = os.read(fd, STREAM_CHUNK_BYTES)
                    if not block:
                        raise CheckFailure("unavailable", "git_cat_file_malformed")
                    buf.extend(block)

                total = 0
                for oid in unique:
                    remaining()
                    # One short request at a time: the previous response proves stdin was drained.
                    proc.stdin.write(oid.encode("ascii") + b"\n")
                    while (end := buf.find(b"\n")) < 0 and len(buf) < 96:
                        fill()
                    if not 0 < end < 96:
                        raise CheckFailure("unavailable", "git_cat_file_malformed")
                    header = buf[:end].split(b" ")
                    if len(header) != 3 or header[:2] != [oid.encode("ascii"), b"blob"] or not header[2].isdigit():
                        raise CheckFailure("unavailable", "git_cat_file_malformed")
                    del buf[:end + 1]
                    size = int(header[2])
                    total += size
                    if size > max_file_bytes:
                        raise CheckFailure("unavailable", "file_too_large")
                    if max_total_bytes is not None and total > max_total_bytes:
                        raise CheckFailure("unavailable", "repo_too_large")
                    while len(buf) <= size:
                        fill()
                    if buf[size] != 10:
                        raise CheckFailure("unavailable", "git_cat_file_malformed")
                    on_blob(oid, bytes(memoryview(buf)[:size]))
                    del buf[:size + 1]
                proc.stdin.close()
                if proc.wait(timeout=remaining()):
                    raise CheckFailure("unavailable", "git_cat_file_failed")
            finally:
                if proc.poll() is None:
                    proc.kill()
    except subprocess.TimeoutExpired as exc:
        raise CheckFailure("unavailable", "timeout") from exc
    except OSError as exc:
        raise CheckFailure("unavailable", "git_cat_file_failed") from exc


def _ls_tree(repo: Path, commit_sha: str, *, path: str | None = None) -> list[tuple[bytes, bytes, str, bytes]]:
    args = ["ls-tree", "-r", "-z"]
    if path is not None:
        args.append("-t")  # Also detect a directory in place of the config file.
    args.extend(["--end-of-options", commit_sha])
    if path is not None:
        args.extend(["--", path])
    entries: list[tuple[bytes, bytes, str, bytes]] = []
    for item in _run_git(repo, args, reason="git_ls_tree_failed").split(b"\0"):
        if not item:
            continue
        meta, sep, rel = item.partition(b"\t")
        fields = meta.split(b" ")
        if not sep or len(fields) != 3:
            raise CheckFailure("unavailable", "git_tree_malformed")
        oid = fields[2].decode("ascii", errors="replace").lower()
        if not OID_RE.fullmatch(oid):
            raise CheckFailure("unavailable", "git_tree_malformed")
        entries.append((fields[0], fields[1], oid, rel))
    return entries


def _normalize_rel_path(raw: Any, *, allow_dot: bool = False) -> str:
    if not isinstance(raw, str):
        raise ValueError("path must be a string")
    if any(ord(ch) < 32 or ord(ch) == 127 or 0xD800 <= ord(ch) <= 0xDFFF for ch in raw) or "\\" in raw:
        raise ValueError("path contains forbidden characters")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        raise ValueError("absolute paths are forbidden")
    parts = [p for p in raw.split("/") if p and p != "."]
    if any(p == ".." for p in parts):
        raise ValueError("parent traversal '..' is forbidden")
    if not parts:
        if allow_dot and raw.strip() in (".", "./"):
            return ""
        raise ValueError("path must not be empty")
    return "/".join(parts)


def _parse_config(raw: bytes) -> Config:
    def _bad(msg: str) -> CheckFailure:
        return CheckFailure("failed", "config_invalid", [{"kind": "config_invalid", "message": msg}])

    try:
        doc = json.loads(raw.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise _bad(f"Invalid JSON in {CONFIG_PATH}") from exc
    if not isinstance(doc, dict):
        raise _bad(f"{CONFIG_PATH} must be a JSON object")
    if set(doc) - {"schema_version", "roots", "exclude_dirs"}:
        raise _bad(f"Unknown keys in {CONFIG_PATH}")
    sv = doc.get("schema_version")
    if type(sv) is not int or sv != 1:
        raise _bad(f"{CONFIG_PATH} schema_version must be integer 1")
    raw_roots = doc.get("roots")
    if not isinstance(raw_roots, list) or not raw_roots:
        raise _bad(f"{CONFIG_PATH} roots must be a non-empty list")
    roots: list[RootSpec] = []
    for idx, item in enumerate(raw_roots):
        if not isinstance(item, dict) or set(item) - {"package_root", "scan_dir"}:
            raise _bad(f"Invalid object in {CONFIG_PATH} roots[{idx}]")
        try:
            pkg_root = _normalize_rel_path(item.get("package_root"), allow_dot=True)
            scan_dir = _normalize_rel_path(item.get("scan_dir"), allow_dot=True)
        except ValueError as exc:
            raise _bad(f"Invalid path in {CONFIG_PATH} roots[{idx}]: {exc}") from exc
        if pkg_root and scan_dir != pkg_root and not scan_dir.startswith(pkg_root + "/"):
            raise _bad(f"{CONFIG_PATH} roots[{idx}] scan_dir must be inside package_root")
        roots.append(RootSpec(pkg_root, scan_dir))
    raw_excl = doc.get("exclude_dirs", [])
    if not isinstance(raw_excl, list):
        raise _bad(f"{CONFIG_PATH} exclude_dirs must be a list")
    try:
        excludes = tuple(_normalize_rel_path(item, allow_dot=False) for item in raw_excl)
    except ValueError as exc:
        raise _bad(f"Invalid path in {CONFIG_PATH} exclude_dirs: {exc}") from exc
    return Config(tuple(roots), excludes)


def _within(rel: str, directory: str) -> bool:
    return not directory or rel == directory or rel.startswith(directory + "/")


def _covering_roots(rel: str, config: Config) -> Iterator[tuple[int, RootSpec]]:
    if not any(_within(rel, d) for d in config.exclude_dirs):
        yield from ((i, root) for i, root in enumerate(config.roots) if _within(rel, root.scan_dir))


def _module_for_path(rel: str, root: RootSpec) -> tuple[str, bool, str] | None:
    sub = rel[len(root.package_root) + 1 :] if root.package_root else rel
    parts = sub[:-3].split("/")
    is_pkg = parts[-1] == "__init__"
    if is_pkg:
        parts = parts[:-1]
    if not parts or any(not p.isidentifier() for p in parts):
        return None
    name = ".".join(parts)
    return name, is_pkg, (name if is_pkg else ".".join(parts[:-1]))


SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
IMPORTS = (ast.Import, ast.ImportFrom)


def _scope_nodes(body: Iterable[ast.AST]) -> Iterator[ast.AST]:
    stack = list(reversed(list(body)))
    while stack:
        node = stack.pop()
        yield node
        for field, value in reversed(list(ast.iter_fields(node))):
            if (isinstance(node, SCOPES) and field == "body") or (isinstance(node, ast.comprehension) and field == "target"):
                continue
            if isinstance(value, ast.AST):
                stack.append(value)
            elif isinstance(value, list):
                stack.extend(child for child in reversed(value) if isinstance(child, ast.AST))


def _alias_name(alias: ast.alias) -> str:
    return alias.asname or alias.name.split(".", 1)[0]


def _bindings(node: ast.AST) -> Iterator[str]:
    if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
        yield node.id
    elif isinstance(node, IMPORTS):
        yield from map(_alias_name, node.names)
    elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
        yield node.name
    elif isinstance(node, ast.MatchMapping) and node.rest:
        yield node.rest


def _canonical_tc(node: ast.stmt, alias: ast.alias) -> str:
    if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in TYPING_MODULES and alias.name == "TYPE_CHECKING":
        return "name"
    if isinstance(node, ast.Import) and alias.name in TYPING_MODULES:
        return "module"
    return ""


def _collect_verified_tc(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Only unconditional imports can prove a guard; module rebinding loses the proof."""
    candidates: dict[str, set[str]] = {"name": set(), "module": set()}
    canonical: set[ast.alias] = set()
    for stmt in tree.body:
        if isinstance(stmt, IMPORTS):
            for alias in stmt.names:
                if kind := _canonical_tc(stmt, alias):
                    candidates[kind].add(_alias_name(alias))
                    canonical.add(alias)
    names, modules = candidates["name"], candidates["module"]
    if not (names or modules):
        return names, modules

    tainted = names & modules
    for node in _scope_nodes(tree.body):
        if isinstance(node, IMPORTS):
            for alias in node.names:
                if alias.name == "*":
                    return set(), set()
                if alias not in canonical:
                    tainted.add(_alias_name(alias))
        else:
            tainted.update(_bindings(node))
    for node in ast.walk(tree):
        if isinstance(node, ast.Global):
            tainted.update(node.names)
        elif isinstance(node, ast.Attribute) and node.attr == "TYPE_CHECKING" and isinstance(node.ctx, (ast.Store, ast.Del)):
            return set(), set()
        elif (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in ("setattr", "delattr") and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant) and node.args[1].value == "TYPE_CHECKING"
        ):
            return set(), set()
    return names - tainted, modules - tainted


def _local_bindings(scope: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef) -> set[str]:
    bound, declared = set(), set()
    if not isinstance(scope, ast.ClassDef):
        args = scope.args
        bound.update(a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg) if a)
    for node in _scope_nodes(scope.body):
        bound.update(_bindings(node))
        if isinstance(node, (ast.Global, ast.Nonlocal)):
            declared.update(node.names)
    return bound - declared


def _is_tc_test(expr: ast.expr, names: set[str], modules: set[str], shadowed: set[str]) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in names and expr.id not in shadowed
    return (
        isinstance(expr, ast.Attribute) and expr.attr == "TYPE_CHECKING" and isinstance(expr.value, ast.Name)
        and expr.value.id in modules and expr.value.id not in shadowed
    )


def _may_reenter_package(node: ast.AST) -> bool:
    if isinstance(node, ast.Import):
        return any(a.name not in TYPING_MODULES for a in node.names)
    if isinstance(node, ast.ImportFrom):
        return node.level != 0 or node.module not in TYPING_MODULES | {"__future__"}
    if isinstance(node, ast.ClassDef):
        return bool(node.bases or node.keywords or node.decorator_list) or any(
            _may_reenter_package(child) for child in _scope_nodes(node.body)
        )
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return bool(node.decorator_list)
    return isinstance(node, (ast.Call, ast.With, ast.AsyncWith))


def _package_attrs(tree: ast.Module, pkg: str) -> tuple[dict[str, int], int]:
    """Track direct bindings and the first point where another module could observe partial initialization."""
    first_line: dict[str, int] = {}
    barrier = 0
    deleted: set[str] = set()
    for stmt in tree.body:
        nodes = list(_scope_nodes([stmt]))
        if not barrier and any(map(_may_reenter_package, nodes)):
            barrier = stmt.lineno
        if isinstance(stmt, IMPORTS):
            self_import = isinstance(stmt, ast.ImportFrom) and (
                (stmt.level == 1 and not stmt.module) or (stmt.level == 0 and stmt.module == pkg)
            )
            for alias in stmt.names:
                name = _alias_name(alias)
                if name != "*" and not (self_import and name == alias.name):
                    first_line.setdefault(name, stmt.lineno)
        elif isinstance(stmt, (ast.Assign, ast.AnnAssign)):
            if not isinstance(stmt, ast.AnnAssign) or stmt.value is not None:
                targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                for node in (part for target in targets for part in ast.walk(target)):
                    if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                        first_line.setdefault(node.id, stmt.lineno)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            first_line.setdefault(stmt.name, stmt.lineno)
        deleted.update(n.id for n in nodes if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Del))
        deleted.update(n.name for n in nodes if isinstance(n, ast.ExceptHandler) and n.name)
    return {name: line for name, line in first_line.items() if name not in deleted}, barrier


def _extract_imports(tree: ast.Module) -> list[RawImport]:
    names, modules = _collect_verified_tc(tree)
    imports: list[RawImport] = []
    stack: list[tuple[ast.AST, set[str], set[str]]] = [(tree, set(), set())]
    while stack:
        node, closure, shadowed = stack.pop()
        if isinstance(node, ast.If):
            children = node.orelse if _is_tc_test(node.test, names, modules, shadowed) else [*node.body, *node.orelse]
        elif isinstance(node, IMPORTS):
            kind = "import" if isinstance(node, ast.Import) else "from"
            level, module = (node.level, node.module or "") if isinstance(node, ast.ImportFrom) else (0, "")
            imports.append(RawImport(node.lineno, node.col_offset, kind, level, module, tuple(a.name for a in node.names)))
            continue
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            children, shadowed = node.body, closure | _local_bindings(node)
            if not isinstance(node, ast.ClassDef):
                closure = shadowed  # Class namespaces are not enclosing lexical scopes.
        else:
            children = list(ast.iter_child_nodes(node))
        stack.extend((child, closure, shadowed) for child in reversed(children))
    return imports


def _tarjan_sccs(nodes: list[str], adj: dict[str, set[str]]) -> tuple[frozenset[str], ...]:
    counter, indices, lowlink, on_stack = 0, {}, {}, set()
    scc_stack: list[str] = []
    sccs: list[frozenset[str]] = []
    for start in sorted(nodes):
        if start in indices:
            continue
        indices[start] = lowlink[start] = counter
        counter += 1
        scc_stack.append(start)
        on_stack.add(start)
        call_stack: list[tuple[str, list[str], int]] = [(start, sorted(adj.get(start, ())), 0)]
        while call_stack:
            v, nbrs, pos = call_stack[-1]
            if pos < len(nbrs):
                call_stack[-1] = (v, nbrs, pos + 1)
                w = nbrs[pos]
                if w not in indices:
                    indices[w] = lowlink[w] = counter
                    counter += 1
                    scc_stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, sorted(adj.get(w, ())), 0))
                elif w in on_stack and indices[w] < lowlink[v]:
                    lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack and lowlink[v] < lowlink[call_stack[-1][0]]:
                    lowlink[call_stack[-1][0]] = lowlink[v]
                if lowlink[v] == indices[v]:
                    comp: list[str] = []
                    while True:
                        w = scc_stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == v:
                            break
                    if len(comp) >= 2:
                        sccs.append(frozenset(comp))
    sccs.sort(key=lambda c: tuple(sorted(c)))
    return tuple(sccs)


def _build_graph(
    repo: Path, entries: list[tuple[bytes, bytes, str, bytes]], config: Config, *, tolerate_syntax_error: bool,
) -> TreeGraph:
    modules: dict[str, ModuleInfo] = {}
    for mode, obj_type, oid, raw_rel in entries:
        rel = _display_path(raw_rel)
        for index, root in _covering_roots(rel, config):
            if mode == b"120000" and (rel.endswith(".py") or rel.rsplit("/", 1)[-1].isidentifier()):
                raise CheckFailure("failed", "symlink_module_unsupported", [{
                    "kind": "symlink_module_unsupported", "file": rel, "message": f"Cannot scan symlink {rel!r}",
                }])
            if mode not in REGULAR_FILE_MODES or obj_type != b"blob" or not rel.endswith(".py"):
                break
            parsed = _module_for_path(rel, root)
            if parsed is None:
                continue
            name, is_pkg, package = parsed
            previous = modules.get(name)
            if previous is None or (index, not is_pkg) < (previous.root_index, not previous.is_pkg):
                modules[name] = ModuleInfo(name, rel, oid, is_pkg, package, index)
            break

    by_oid: dict[str, list[ModuleInfo]] = {}
    for info in modules.values():
        by_oid.setdefault(info.oid, []).append(info)
    raw_by_mod: dict[str, list[RawImport]] = {}
    runtime_attrs: dict[str, tuple[dict[str, int], int]] = {}

    def _on_blob(oid: str, data: bytes) -> None:
        infos = by_oid[oid]
        try:
            tree = ast.parse(data, filename=infos[0].rel_path)
        except (SyntaxError, ValueError, RecursionError) as exc:
            if tolerate_syntax_error:
                return
            line = getattr(exc, "lineno", 0) or 0
            raise CheckFailure(
                "failed", "syntax_error",
                [{"kind": "syntax_error", "file": infos[0].rel_path, "line": line, "message": f"Cannot parse {infos[0].rel_path}:{line}"}],
            ) from exc
        imports = _extract_imports(tree)
        for info in infos:
            raw_by_mod[info.name] = imports
            if info.is_pkg:
                runtime_attrs[info.name] = _package_attrs(tree, info.name)

    _stream_blobs(repo, list(by_oid), _on_blob, max_file_bytes=MAX_PY_FILE_BYTES, max_total_bytes=MAX_TOTAL_PY_BYTES)

    adj: dict[str, set[str]] = {name: set() for name in modules}
    edges: dict[tuple[str, str], list[ImportSite]] = {}
    seen: set[tuple[str, str, int, int]] = set()

    def _add_edge(src: str, dst: str, imp: RawImport, kind: str) -> None:
        key = (src, dst, imp.lineno, imp.col_offset)
        if dst == src or dst not in modules or key in seen:
            return
        seen.add(key)
        adj[src].add(dst)
        edges.setdefault((src, dst), []).append(ImportSite(modules[src].rel_path, imp.lineno, imp.col_offset, kind))

    packages = {info.name for info in modules.values() if info.is_pkg}
    for src, info in sorted(modules.items()):
        pkg_parts = info.package.split(".") if info.package else []
        own_pkgs = {".".join(pkg_parts[:i]) for i in range(1, len(pkg_parts) + 1)}
        for imp in raw_by_mod.get(src, ()):
            targets: set[str] = set(imp.names) if imp.kind == "import" else set()
            if imp.kind == "from":
                up = imp.level - 1
                if imp.level and up >= len(pkg_parts):
                    continue
                base_mod = imp.module
                if imp.level:
                    base_mod = ".".join(filter(None, [*pkg_parts[:len(pkg_parts) - up], imp.module]))
                attrs, barrier = runtime_attrs.get(base_mod, ({}, 0))
                for imported in imp.names:
                    bound = attrs.get(imported)
                    is_attr = bound is not None and (
                        bound < imp.lineno if src == base_mod else not barrier or bound < barrier
                    )
                    candidate = f"{base_mod}.{imported}"
                    if imported == "*" or is_attr or (base_mod in modules and base_mod not in packages):
                        targets.add(base_mod)
                    else:
                        targets.add(candidate)
                        if base_mod in own_pkgs and candidate not in modules:
                            targets.add(base_mod)
            for tgt in sorted(targets):
                _add_edge(src, tgt, imp, "direct")
            for tgt in sorted(targets):
                parts = tgt.split(".")
                for i in range(1, len(parts)):
                    parent = ".".join(parts[:i])
                    if parent in packages and parent not in own_pkgs:
                        _add_edge(src, parent, imp, "parent_init")

    for site_list in edges.values():
        site_list.sort(key=lambda s: (s.file, s.line, s.col, s.kind))
    return TreeGraph(_tarjan_sccs(list(modules), adj), edges)


def _site_dicts(sites: list[ImportSite]) -> list[dict[str, Any]]:
    return [{"file": s.file, "line": s.line, "kind": s.kind} for s in sites[:MAX_SITES_PER_VIOLATION]]


def _compare_graphs(base: TreeGraph, head: TreeGraph) -> list[dict[str, Any]]:
    violations: list[dict[str, Any]] = []
    for scc in head.sccs:
        scc_mods = sorted(scc)
        if not any(scc <= bs for bs in base.sccs):
            edges_in_scc = sorted(e for e in head.edges if e[0] in scc and e[1] in scc)
            sample = [head.edges[e][0] for e in edges_in_scc][:MAX_SITES_PER_VIOLATION]
            locations = ", ".join(f"{site.file}:{site.line}" for site in sample)
            violations.append({
                "kind": "new_or_expanded_scc", "modules": scc_mods[:MAX_MODULES_PER_SCC],
                "module_count": len(scc_mods), "sites": _site_dicts(sample),
                "message": f"New or expanded cycle SCC ({len(scc_mods)} modules): {', '.join(scc_mods[:8])} ({locations})",
            })
            continue
        for u, v in sorted(e for e in head.edges if e[0] in scc and e[1] in scc):
            head_sites, base_sites = head.edges[(u, v)], base.edges.get((u, v), [])
            if not base_sites:
                violations.append({
                    "kind": "new_edge_in_scc", "from": u, "to": v, "base_count": 0, "head_count": len(head_sites),
                    "sites": _site_dicts(head_sites),
                    "message": f"New edge inside existing cycle SCC: {u} -> {v} ({head_sites[0].file}:{head_sites[0].line})",
                })
            elif len(head_sites) > len(base_sites):
                violations.append({
                    "kind": "increased_import_sites", "from": u, "to": v,
                    "base_count": len(base_sites), "head_count": len(head_sites), "sites": _site_dicts(head_sites),
                    "message": f"Import sites increased inside cycle SCC: {u} -> {v} ({len(base_sites)} -> {len(head_sites)})",
                })
    return violations


def _load_config(repo: Path, entry: tuple[bytes, bytes, str, bytes]) -> Config:
    mode, kind, oid, _ = entry
    if mode not in REGULAR_FILE_MODES or kind != b"blob":
        raise CheckFailure("failed", "config_invalid", [{
            "kind": "config_invalid", "message": f"{CONFIG_PATH} must be a regular file",
        }])
    configs: list[Config] = []
    _stream_blobs(repo, [oid], lambda _oid, data: configs.append(_parse_config(data)), max_file_bytes=MAX_CONFIG_BYTES)
    return configs[0]


def check_cycles(repo: Path, merge_base_rev: str, head_rev: str, *, require_sha: bool) -> dict[str, Any]:
    mb_sha, hd_sha = merge_base_rev.strip(), head_rev.strip()
    try:
        mb_sha = _resolve_commit(repo, merge_base_rev, require_sha=require_sha)
        hd_sha = _resolve_commit(repo, head_rev, require_sha=require_sha)
        cfg_bytes = CONFIG_PATH.encode("ascii")
        base_cfg = [e for e in _ls_tree(repo, mb_sha, path=CONFIG_PATH) if e[3] == cfg_bytes]
        head_cfg = [e for e in _ls_tree(repo, hd_sha, path=CONFIG_PATH) if e[3] == cfg_bytes]
        if not base_cfg and not head_cfg:
            return _result("skipped", "config_absent", mb_sha, hd_sha)
        if base_cfg and not head_cfg:
            return _result("failed", "config_deleted", mb_sha, hd_sha, violations=[{"kind": "config_deleted", "message": f"{CONFIG_PATH} was deleted relative to merge-base"}])
        head_config = _load_config(repo, head_cfg[0])
        base_config = _load_config(repo, base_cfg[0]) if base_cfg and base_cfg[0] != head_cfg[0] else head_config
        head_entries = _ls_tree(repo, hd_sha)
        if base_config != head_config:
            removed = []
            for _, _, _, raw_path in head_entries:
                if not raw_path.endswith(b".py"):
                    continue
                rel = _display_path(raw_path)
                if next(_covering_roots(rel, base_config), None) is not None and next(_covering_roots(rel, head_config), None) is None:
                    removed.append({"kind": "config_coverage_reduced", "file": rel, "message": f"Removed from scan: {rel!r}"})
            if removed:
                raise CheckFailure("failed", "config_coverage_reduced", removed)
        head_graph = _build_graph(repo, head_entries, head_config, tolerate_syntax_error=False)
        base_graph = _build_graph(repo, _ls_tree(repo, mb_sha), base_config, tolerate_syntax_error=True)
        violations = _compare_graphs(base_graph, head_graph)
        status, reason = ("failed", "cycle_regression") if violations else ("ok", "none")
        return _result(status, reason, mb_sha, hd_sha, base_scc_count=len(base_graph.sccs), head_scc_count=len(head_graph.sccs), violations=violations)
    except CheckFailure as exc:
        return _result(exc.status, exc.reason, mb_sha, hd_sha, violations=exc.violations)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stateless Python runtime import-cycle ratchet.")
    parser.add_argument("--repo", default=".", type=Path)
    parser.add_argument("--merge-base-sha", default="")
    parser.add_argument("--head-sha", default="")
    parser.add_argument("--base", default="")
    parser.add_argument("--head", default="")
    parser.add_argument("--output", default="", type=str)
    parser.add_argument("--summary-path", default="", type=str)
    args = parser.parse_args(argv)

    local_mode = bool(args.base)
    base_rev = args.base if local_mode else args.merge_base_sha
    head_rev = args.head or args.head_sha or ("HEAD" if local_mode else "")
    try:
        payload = check_cycles(args.repo, base_rev, head_rev, require_sha=not local_mode)
    except Exception:
        payload = _result("unavailable", "unexpected_error", base_rev.strip(), head_rev.strip())

    encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":")) + "\n"
    if args.output:
        out_path = Path(args.output)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(encoded, encoding="utf-8")

    summary_target = args.summary_path or os.environ.get("GITHUB_STEP_SUMMARY", "")
    if payload["status"] == "failed" and summary_target:
        lines = [
            f"### Python acyclicity lint ({payload['status']})",
            f"- Reason: `{payload['reason']}`",
            f"- SCC count: base={payload['base_scc_count']}, head={payload['head_scc_count']}",
            *[f"- [{item.get('kind', 'violation')}] {item.get('message', '')}" for item in payload["violations"]],
        ]
        with open(summary_target, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")

    print(
        f"PYTHON-ACYCLICITY status={payload['status']} reason={payload['reason']} "
        f"base_sccs={payload['base_scc_count']} head_sccs={payload['head_scc_count']} "
        f"violations={payload['violation_count']}"
    )
    if payload["status"] == "failed":
        print(f"PYTHON-ACYCLICITY-FAILED reason={payload['reason']} violations={payload['violation_count']}")
        for item in payload["violations"]:
            msg = str(item.get("message", "")).encode("ascii", "backslashreplace").decode("ascii")
            print(f"  - [{item.get('kind', 'violation')}] {msg}")
        return 1
    return 2 if payload["status"] == "unavailable" else 0


if __name__ == "__main__":
    raise SystemExit(main())
