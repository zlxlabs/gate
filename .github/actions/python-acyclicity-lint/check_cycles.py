#!/usr/bin/env python3
"""Stateless Python runtime import-cycle ratchet using local Git objects."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import time
from collections.abc import Callable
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
CAT_FILE_CHUNK_OIDS = 96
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
    unique = list(dict.fromkeys(oids))
    for oid in unique:
        if not OID_RE.fullmatch(oid):
            raise CheckFailure("unavailable", "git_tree_malformed")
    total, deadline = 0, time.monotonic() + timeout
    for start in range(0, len(unique), CAT_FILE_CHUNK_OIDS):
        chunk = unique[start : start + CAT_FILE_CHUNK_OIDS]
        if time.monotonic() >= deadline:
            raise CheckFailure("unavailable", "timeout")
        try:
            proc = subprocess.Popen(
                ["git", "--literal-pathspecs", "cat-file", "--batch"],
                cwd=repo, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise CheckFailure("unavailable", "git_cat_file_failed") from exc
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write("".join(f"{oid}\n" for oid in chunk).encode("ascii"))
            proc.stdin.close()
            for oid in chunk:
                if time.monotonic() >= deadline:
                    raise CheckFailure("unavailable", "timeout")
                header = proc.stdout.readline().rstrip(b"\n").decode("ascii", errors="replace").split(" ")
                if len(header) != 3 or header[1] != "blob":
                    raise CheckFailure("unavailable", "git_cat_file_malformed")
                size = int(header[2])
                if size < 0 or size > max_file_bytes:
                    raise CheckFailure("unavailable", "file_too_large")
                if max_total_bytes is not None:
                    total += size
                    if total > max_total_bytes:
                        raise CheckFailure("unavailable", "repo_too_large")
                data, remaining = bytearray(), size
                while remaining > 0:
                    if time.monotonic() >= deadline:
                        raise CheckFailure("unavailable", "timeout")
                    buf = proc.stdout.read(min(STREAM_CHUNK_BYTES, remaining))
                    if not buf:
                        raise CheckFailure("unavailable", "git_cat_file_malformed")
                    data.extend(buf)
                    remaining -= len(buf)
                if proc.stdout.read(1) != b"\n":
                    raise CheckFailure("unavailable", "git_cat_file_malformed")
                on_blob(oid, bytes(data))
            rem = deadline - time.monotonic()
            if rem <= 0 or proc.wait(timeout=rem) != 0:
                raise CheckFailure("unavailable", "timeout" if rem <= 0 else "git_cat_file_failed")
        except CheckFailure:
            proc.kill()
            proc.wait()
            raise
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            proc.kill()
            proc.wait()
            raise CheckFailure("unavailable", "timeout" if isinstance(exc, subprocess.TimeoutExpired) else "git_cat_file_failed") from exc
        finally:
            if proc.stdout is not None:
                proc.stdout.close()


def _ls_tree(repo: Path, commit_sha: str, *, path: str | None = None) -> list[tuple[bytes, bytes, str, bytes]]:
    args = ["ls-tree", "-r", "-z", "--end-of-options", commit_sha]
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
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw) or "\\" in raw:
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
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _bad(f"Invalid JSON in {CONFIG_PATH}") from exc
    if not isinstance(doc, dict):
        raise _bad(f"{CONFIG_PATH} must be a JSON object")
    extra = sorted(set(doc) - {"schema_version", "roots", "exclude_dirs"})
    if extra:
        raise _bad(f"Unknown keys in {CONFIG_PATH}: {', '.join(extra)}")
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


def _module_for_path(rel: str, root: RootSpec) -> tuple[str, bool, str] | None:
    if not rel.endswith(".py") or (root.scan_dir and not rel.startswith(root.scan_dir + "/")):
        return None
    sub = rel[len(root.package_root) + 1 :] if root.package_root else rel
    parts = sub[:-3].split("/")
    is_pkg = parts[-1] == "__init__"
    if is_pkg:
        parts = parts[:-1]
    if not parts or any(not p.isidentifier() for p in parts):
        return None
    name = ".".join(parts)
    return name, is_pkg, (name if is_pkg else ".".join(parts[:-1]))


def _bound_names(target: ast.AST) -> list[str]:
    if isinstance(target, ast.Name):
        return [target.id]
    if isinstance(target, (ast.Tuple, ast.List)):
        return [n for elt in target.elts for n in _bound_names(elt)]
    return _bound_names(target.value) if isinstance(target, ast.Starred) else []


def _stmt_bound_names(node: ast.AST, *, include_delete: bool = False) -> list[str]:
    if isinstance(node, ast.Assign):
        return [n for tgt in node.targets for n in _bound_names(tgt)]
    if include_delete and isinstance(node, ast.Delete):
        return [n for tgt in node.targets for n in _bound_names(tgt)]
    if isinstance(node, (ast.AugAssign, ast.NamedExpr, ast.For, ast.AsyncFor, ast.comprehension)):
        return _bound_names(node.target)
    if isinstance(node, ast.AnnAssign) and node.value is not None:
        return _bound_names(node.target)
    if isinstance(node, (ast.With, ast.AsyncWith)):
        return [n for item in node.items if item.optional_vars is not None for n in _bound_names(item.optional_vars)]
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        names = [node.name]
        if include_delete and isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            a = node.args
            names.extend(
                arg.arg for arg in (*a.posonlyargs, *a.args, *a.kwonlyargs, a.vararg, a.kwarg)
                if arg is not None
            )
        return names
    if isinstance(node, (ast.ExceptHandler, ast.MatchAs, ast.MatchStar)) and node.name:
        return [node.name]
    if isinstance(node, ast.MatchMapping) and node.rest:
        return [node.rest]
    return []


def _collect_verified_tc(tree: ast.Module) -> tuple[set[str], set[str]]:
    """Return module-wide untainted TYPE_CHECKING names and typing module aliases."""
    tc_cands: set[str] = set()
    mod_cands: set[str] = set()
    for stmt in tree.body:
        if isinstance(stmt, ast.ImportFrom) and stmt.level == 0 and stmt.module in TYPING_MODULES:
            tc_cands.update(a.asname or a.name for a in stmt.names if a.name == "TYPE_CHECKING")
        elif isinstance(stmt, ast.Import):
            mod_cands.update(a.asname or a.name for a in stmt.names if a.name in TYPING_MODULES)
    all_cands = tc_cands | mod_cands
    if not all_cands:
        return set(), set()

    def _canonical(node: ast.stmt) -> bool:
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in TYPING_MODULES:
            return all(a.name == "TYPE_CHECKING" for a in node.names if (a.asname or a.name) in all_cands)
        if isinstance(node, ast.Import):
            return all(a.name in TYPING_MODULES for a in node.names if (a.asname or a.name) in all_cands)
        return False

    tainted: set[str] = set()
    for node in ast.walk(tree):
        bound = _stmt_bound_names(node, include_delete=True)
        if bound:
            tainted.update(n for n in bound if n in all_cands)
        elif isinstance(node, (ast.Import, ast.ImportFrom)) and not _canonical(node):
            tainted.update(
                (a.asname or a.name.split(".")[0]) for a in node.names
                if (a.asname or a.name.split(".")[0]) in all_cands
            )
        elif isinstance(node, ast.Attribute) and node.attr == "TYPE_CHECKING" and isinstance(node.ctx, (ast.Store, ast.Del)):
            return set(), set()
        elif (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            and node.func.id in ("setattr", "delattr") and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant) and node.args[1].value == "TYPE_CHECKING"
        ):
            return set(), set()
    return tc_cands - tainted, mod_cands - tainted


def _is_tc_test(expr: ast.expr, tc_names: set[str], tc_mods: set[str]) -> bool:
    if isinstance(expr, ast.Name):
        return expr.id in tc_names
    return (
        isinstance(expr, ast.Attribute) and expr.attr == "TYPE_CHECKING"
        and isinstance(expr.value, ast.Name) and expr.value.id in tc_mods
    )


def _extract_module(tree: ast.Module, *, pkg_name: str | None = None) -> tuple[list[RawImport], set[str]]:
    collect_runtime_attrs = pkg_name is not None
    tc_names, tc_mods = _collect_verified_tc(tree)
    raw_imports: list[RawImport] = []
    runtime_attrs: set[str] = set()
    top_containers = (
        ast.Module, ast.Try, ast.ExceptHandler, ast.For, ast.AsyncFor,
        ast.While, ast.With, ast.AsyncWith, ast.Match, ast.match_case,
        *((ast.TryStar,) if hasattr(ast, "TryStar") else ()),
    )
    stack: list[tuple[ast.AST, bool]] = [(tree, True)]
    while stack:
        node, top = stack.pop()
        if isinstance(node, ast.If):
            children = node.orelse if _is_tc_test(node.test, tc_names, tc_mods) else [*node.body, *node.orelse]
            for stmt in reversed(children):
                stack.append((stmt, top))
            continue
        if isinstance(node, ast.Import):
            raw_imports.append(RawImport(node.lineno, node.col_offset, "import", 0, "", tuple(a.name for a in node.names)))
            if collect_runtime_attrs and top:
                runtime_attrs.update(a.asname or a.name.split(".")[0] for a in node.names)
            continue
        if isinstance(node, ast.ImportFrom):
            raw_imports.append(RawImport(node.lineno, node.col_offset, "from", node.level or 0, node.module or "", tuple(a.name for a in node.names)))
            if collect_runtime_attrs and top:
                is_self_pkg = (node.level == 1 and not node.module) or (node.level == 0 and node.module == pkg_name)
                for a in node.names:
                    if a.name != "*" and not (is_self_pkg and a.asname is None):
                        runtime_attrs.add(a.asname or a.name)
            continue
        if collect_runtime_attrs and top:
            runtime_attrs.update(_stmt_bound_names(node))
        child_top = top and isinstance(node, top_containers)
        for child in reversed(list(ast.iter_child_nodes(node))):
            stack.append((child, child_top))
    return raw_imports, runtime_attrs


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


def _build_graph(repo: Path, commit_sha: str, config: Config) -> TreeGraph:
    modules: dict[str, ModuleInfo] = {}
    by_oid: dict[str, list[ModuleInfo]] = {}
    for mode, obj_type, oid, raw_rel in _ls_tree(repo, commit_sha):
        if mode not in REGULAR_FILE_MODES or obj_type != b"blob" or not raw_rel.endswith(b".py"):
            continue
        rel = _display_path(raw_rel)
        if any(rel == excl or rel.startswith(excl + "/") for excl in config.exclude_dirs):
            continue
        for root in config.roots:
            parsed = _module_for_path(rel, root)
            if parsed is not None:
                name, is_pkg, package = parsed
                if name not in modules:
                    info = ModuleInfo(name, rel, oid, is_pkg, package)
                    modules[name] = info
                    by_oid.setdefault(oid, []).append(info)
                break

    raw_by_mod: dict[str, list[RawImport]] = {}
    runtime_attrs: dict[str, set[str]] = {}

    def _on_blob(oid: str, data: bytes) -> None:
        infos = by_oid[oid]
        try:
            tree = ast.parse(data, filename=infos[0].rel_path)
        except (SyntaxError, ValueError, RecursionError) as exc:
            line = getattr(exc, "lineno", 0) or 0
            raise CheckFailure(
                "failed", "syntax_error",
                [{"kind": "syntax_error", "file": infos[0].rel_path, "line": line, "message": f"Cannot parse {infos[0].rel_path}:{line}"}],
            ) from exc
        pkg_infos = [i for i in infos if i.is_pkg]
        if pkg_infos:
            for info in infos:
                raw_imports, attrs = _extract_module(tree, pkg_name=info.name if info.is_pkg else None)
                raw_by_mod[info.name] = raw_imports
                if info.is_pkg:
                    runtime_attrs[info.name] = attrs
        else:
            raw_imports, _ = _extract_module(tree)
            for info in infos:
                raw_by_mod[info.name] = raw_imports

    _stream_blobs(repo, [m.oid for m in modules.values()], _on_blob, max_file_bytes=MAX_PY_FILE_BYTES, max_total_bytes=MAX_TOTAL_PY_BYTES)

    adj: dict[str, set[str]] = {name: set() for name in modules}
    edges: dict[tuple[str, str], list[ImportSite]] = {}
    seen: set[tuple[str, str, int, int, str]] = set()

    def _add_edge(src: str, dst: str, imp: RawImport, kind: str) -> None:
        key = (src, dst, imp.lineno, imp.col_offset, kind)
        if dst == src or dst not in modules or key in seen:
            return
        seen.add(key)
        adj[src].add(dst)
        edges.setdefault((src, dst), []).append(ImportSite(modules[src].rel_path, imp.lineno, imp.col_offset, kind))

    for src, info in sorted(modules.items()):
        pkg_parts = info.package.split(".") if info.package else []
        own_pkgs = {".".join(pkg_parts[:i]) for i in range(1, len(pkg_parts) + 1)}
        for imp in raw_by_mod[src]:
            targets: list[str] = []
            if imp.kind == "import":
                targets.extend(m for m in imp.names if m in modules)
            else:
                if imp.level > 0:
                    up = imp.level - 1
                    if up > len(pkg_parts):
                        continue
                    base_parts = pkg_parts[: len(pkg_parts) - up] + (imp.module.split(".") if imp.module else [])
                    base_mod = ".".join(base_parts)
                else:
                    base_mod = imp.module
                for imported in imp.names:
                    cand = f"{base_mod}.{imported}" if base_mod else imported
                    if imported != "*" and cand in modules and imported not in runtime_attrs.get(base_mod, ()):
                        targets.append(cand)
                    elif base_mod in modules:
                        targets.append(base_mod)
            for tgt in targets:
                tparts = tgt.split(".")
                for i in range(1, len(tparts)):
                    anc = ".".join(tparts[:i])
                    if anc in modules and anc not in own_pkgs:
                        _add_edge(src, anc, imp, "parent_init")
                _add_edge(src, tgt, imp, "direct")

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
            violations.append({
                "kind": "new_or_expanded_scc", "modules": scc_mods[:MAX_MODULES_PER_SCC],
                "module_count": len(scc_mods), "sites": _site_dicts(sample),
                "message": f"New or expanded cycle SCC ({len(scc_mods)} modules): {' -> '.join(scc_mods[:8])}",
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
        head_entry = head_cfg[0]
        if head_entry[0] not in REGULAR_FILE_MODES or head_entry[1] != b"blob":
            return _result("failed", "config_invalid", mb_sha, hd_sha, violations=[{"kind": "config_invalid", "message": f"{CONFIG_PATH} must be a regular file"}])
        raw_cfg: list[bytes] = []
        _stream_blobs(repo, [head_entry[2]], lambda _oid, data: raw_cfg.append(data), max_file_bytes=MAX_CONFIG_BYTES)
        config = _parse_config(raw_cfg[0])
        base_graph = _build_graph(repo, mb_sha, config)
        head_graph = _build_graph(repo, hd_sha, config)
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
