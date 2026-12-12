# Sibling module loaded by importlib spec (aggregate.py). A static import of
# its name would fail the entry-import allowlist, which only knows stdlib.
"""Read the changed lines between the previous eligible head and this one.

The git collector and unified=0 hunk parser live in ``neighbor_evidence``. This
module asks them for one whole-tree diff and turns any refusal or git failure
into a greppable ``GATE-LATE-DISCOVERY-SKIPPED:`` line plus ``(None, reason)``
so shadow classification marks itself skipped rather than guessing.

Paths are read with ``core.quotepath=false`` and NUL-separated name-status
output, and modified paths are diffed in a single batched ``git diff`` call
with top-level ``--literal-pathspecs`` together with ``--`` so filenames
containing glob characters (``*``, ``?``, ``[``) never match other files. A
changed file with no text hunk (binary, mode-only, pure rename, typechange,
empty add/delete) maps to ``None`` so the whole file counts as touched.
"""
from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional, Sequence

_CANONICAL_NEIGHBOR_NAME = "gate_neighbor_evidence_from_aggregate"
_WHOLE_FILE_STATUSES = frozenset({"A", "D", "R", "C", "T"})


def _neighbor() -> Any:
    """Reuse the host's neighbor-evidence module, else load the sibling."""
    target = Path(__file__).resolve().with_name("neighbor_evidence.py")
    canonical = sys.modules.get(_CANONICAL_NEIGHBOR_NAME)
    if canonical is not None:
        canonical_file = getattr(canonical, "__file__", None)
        if canonical_file and Path(canonical_file).resolve() == target:
            return canonical
    for module in list(sys.modules.values()):
        module_file = getattr(module, "__file__", None)
        if module_file and Path(module_file).resolve() == target:
            return module
    spec = importlib.util.spec_from_file_location(
        "gate_neighbor_evidence_for_fix_delta", target,
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _skip(reason: str) -> tuple[None, str]:
    print(f"GATE-LATE-DISCOVERY-SKIPPED: {reason}", file=sys.stderr)
    return None, reason


def _git(caller_dir: str, *args: str) -> list[str]:
    """Git command with verbatim paths and literal pathspec matching."""
    return [
        "git", "-C", caller_dir, "-c", "core.quotepath=false",
        "--literal-pathspecs", *args,
    ]


def _name_status_entries(payload: bytes) -> Optional[list[tuple[str, list[str]]]]:
    """Parse ``git diff --name-status -z`` into (status, paths) pairs.

    Renames and copies carry two paths. A truncated payload returns ``None``
    rather than an empty list: an unreadable change set must not look like an
    unchanged tree.
    """
    if not payload:
        return []
    if not payload.endswith(b"\0"):
        return None
    tokens = payload.split(b"\0")
    entries: list[tuple[str, list[str]]] = []
    index = 0
    while index < len(tokens):
        status = tokens[index].decode("utf-8", errors="surrogateescape").strip()
        index += 1
        if not status:
            continue
        width = 2 if status[:1] in {"R", "C"} else 1
        raw_paths = tokens[index:index + width]
        if len(raw_paths) != width or any(not raw for raw in raw_paths):
            return None
        index += width
        entries.append(
            (status, [path.decode("utf-8", errors="surrogateescape") for path in raw_paths]),
        )
    return entries


def _parse_batched_hunks(
    diff_text: str,
    modified_paths: Sequence[str],
    parse_hunks: Any,
) -> dict[str, list[tuple[int, int, int, int]]]:
    """Split one multi-file ``git diff --unified=0`` payload into per-path hunks.

    Because ``--no-renames --no-ext-diff --src-prefix=a/ --dst-prefix=b/`` is
    passed and only ``M`` paths are requested, every canonical unquoted section
    starts with ``diff --git a/<path> b/<path>``. Unrecognized headers reset
    ``current_path`` to ``None`` so hunks never bleed into another file.
    """
    header_to_path = {f"diff --git a/{path} b/{path}": path for path in modified_paths}
    hunk_lines_by_path: dict[str, list[str]] = {}
    current_path: Optional[str] = None
    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            current_path = header_to_path.get(line)
            if current_path is not None:
                hunk_lines_by_path.setdefault(current_path, [])
            continue
        if current_path is not None and line.startswith("@@ "):
            hunk_lines_by_path[current_path].append(line)
    return {
        path: parse_hunks("\n".join(lines))
        for path, lines in hunk_lines_by_path.items()
    }


def collect_fix_delta_hunks(
    *, repository: str, prev_head: str, head_sha: str, token: str,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """Return ``(hunks_by_path, skip_reason)`` for changes between two heads.

    On failure, prints ``GATE-LATE-DISCOVERY-SKIPPED: <reason>`` and returns
    ``(None, reason)``. A file with whole-file change or no text hunks maps to
    ``None`` so any finding on that path counts as touching the delta.
    """
    neighbor = _neighbor()
    if not re.fullmatch(r"[0-9a-f]{40}", prev_head) or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        return _skip("round_heads_invalid")
    if prev_head == head_sha:
        return _skip("same_head")
    if not repository or not token:
        return _skip("repository_or_token_missing")
    collector = neighbor._Collector(
        repository=repository, repository_id=0, pr_number=0,
        current_head_sha=head_sha, terminal_history_rows=(), token=token,
    )
    try:
        reason = collector._init_caller_repo()
        if reason:
            return _skip(reason)
        caller_dir = collector._caller_dir
        assert caller_dir is not None
        for sha in (prev_head, head_sha):
            reason = collector._fetch_commit_into(caller_dir, sha)
            if reason:
                return _skip(reason)
        diff = neighbor._run_git(
            _git(str(caller_dir), "diff", "--name-status", "-z", prev_head, head_sha),
            timeout_s=neighbor._GIT_DIFF_TIMEOUT_S,
        )
        if diff.returncode != 0:
            return _skip("git_diff_failed")
        entries = _name_status_entries(diff.stdout)
        if entries is None:
            return _skip("git_name_status_unparsable")
        hunks: dict[str, Any] = {}
        modified_paths: list[str] = []
        for status, paths in entries:
            canonical = [path for path in paths if neighbor.is_canonical_path(path)]
            if not canonical:
                continue
            if status[:1] in _WHOLE_FILE_STATUSES:
                for path in canonical:
                    hunks[path] = None
                continue
            path = canonical[-1]
            if path not in hunks:
                modified_paths.append(path)
        if modified_paths:
            file_diff = neighbor._run_git(
                _git(
                    str(caller_dir),
                    "diff", "--unified=0", "--no-renames", "--no-ext-diff",
                    "--src-prefix=a/", "--dst-prefix=b/",
                    prev_head, head_sha, "--", *modified_paths,
                ),
                timeout_s=neighbor._GIT_DIFF_TIMEOUT_S,
            )
            if file_diff.returncode != 0:
                return _skip("git_diff_failed")
            parsed_by_path = _parse_batched_hunks(
                file_diff.stdout.decode("utf-8", errors="replace"),
                modified_paths,
                neighbor.parse_unified_zero_hunks,
            )
            for path in modified_paths:
                # No text hunk (binary, mode-only, empty payload, or quoted
                # header) means there is no line to match: hold the whole file
                # as touched instead of missing it.
                hunks[path] = parsed_by_path.get(path) or None
        return hunks, None
    except subprocess.TimeoutExpired:
        return _skip("git_diff_timeout")
    except OSError:
        return _skip("git_diff_failed")
    finally:
        if collector._caller_dir is not None:
            shutil.rmtree(collector._caller_dir, ignore_errors=True)
