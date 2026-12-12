# Sibling module loaded by importlib spec (aggregate.py). A static import of
# its name would fail the entry-import allowlist, which only knows stdlib.
"""Read the changed lines between the previous canonical head and this one.

The collector and the hunk parser already live in ``neighbor_evidence``; this
only asks them for one whole-tree diff and turns a failure into a greppable
``GATE-LATE-DISCOVERY-SKIPPED:`` line plus ``None``, which means "do not
downgrade".

Paths are read with ``core.quotepath=false`` and NUL-separated name-status
output, so a path with spaces or non-ASCII bytes is compared verbatim instead
of git's quoted form. A changed file with no text hunk (binary, mode-only,
pure rename, empty add/delete) maps to ``None``: the whole file counts as
touched rather than the change going unseen.
"""
from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Optional


def _neighbor() -> Any:
    """Reuse the host's neighbor-evidence module, else load the sibling."""
    target = Path(__file__).resolve().with_name("neighbor_evidence.py")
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


def _skip(reason: str) -> None:
    print(f"GATE-LATE-DISCOVERY-SKIPPED: {reason}", file=sys.stderr)


_WHOLE_FILE_STATUSES = frozenset({"A", "D", "R", "C"})


def _git(caller_dir: str, *args: str) -> list[str]:
    """A git command that never re-quotes a path we then have to match."""
    return ["git", "-C", caller_dir, "-c", "core.quotepath=false", *args]


def _name_status_entries(payload: bytes) -> Optional[list[tuple[str, list[str]]]]:
    """Parse ``git diff --name-status -z`` into (status, paths) pairs.

    Renames and copies carry two paths. A truncated payload returns ``None``
    rather than an empty list: an unreadable change set must not look like an
    unchanged tree.
    """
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
        if len(raw_paths) != width:
            return None
        index += width
        entries.append(
            (status, [path.decode("utf-8", errors="surrogateescape") for path in raw_paths]),
        )
    return entries


def collect_fix_delta_hunks(
    *, repository: str, prev_head: str, head_sha: str, token: str,
) -> Optional[dict[str, Any]]:
    """Changed lines between two heads, keyed by path.

    ``None`` means the delta could not be read. A created or deleted file has
    no hunk headers and maps to ``None``, so the whole file counts as touched.
    """
    neighbor = _neighbor()
    if not re.fullmatch(r"[0-9a-f]{40}", prev_head) or not re.fullmatch(r"[0-9a-f]{40}", head_sha):
        _skip("round_heads_invalid")
        return None
    if prev_head == head_sha:
        _skip("same_head")
        return None
    if not repository or not token:
        _skip("repository_or_token_missing")
        return None
    collector = neighbor._Collector(
        repository=repository, repository_id=0, pr_number=0,
        current_head_sha=head_sha, terminal_history_rows=(), token=token,
    )
    try:
        reason = collector._init_caller_repo()
        if reason:
            _skip(reason)
            return None
        caller_dir = collector._caller_dir
        assert caller_dir is not None
        for sha in (prev_head, head_sha):
            reason = collector._fetch_commit_into(caller_dir, sha)
            if reason:
                _skip(reason)
                return None
        diff = neighbor._run_git(
            _git(str(caller_dir), "diff", "--name-status", "-z", prev_head, head_sha),
            timeout_s=neighbor._GIT_DIFF_TIMEOUT_S,
        )
        if diff.returncode != 0:
            _skip("git_diff_failed")
            return None
        entries = _name_status_entries(diff.stdout)
        if entries is None:
            _skip("git_name_status_unparsable")
            return None
        hunks: dict[str, Any] = {}
        for status, paths in entries:
            canonical = [path for path in paths if neighbor.is_canonical_path(path)]
            if not canonical:
                continue
            if status[:1] in _WHOLE_FILE_STATUSES:
                for path in canonical:
                    hunks[path] = None
                continue
            path = canonical[-1]
            file_diff = neighbor._run_git(
                _git(str(caller_dir), "diff", "--unified=0", prev_head, head_sha, "--", path),
                timeout_s=neighbor._GIT_DIFF_TIMEOUT_S,
            )
            if file_diff.returncode != 0:
                _skip("git_diff_failed")
                return None
            parsed = neighbor.parse_unified_zero_hunks(
                file_diff.stdout.decode("utf-8", errors="replace"),
            )
            # No text hunk (binary, mode-only, empty payload) means there is no
            # line to match: hold the whole file as touched instead of missing it.
            hunks[path] = parsed or None
        return hunks
    except subprocess.TimeoutExpired:
        _skip("git_diff_timeout")
        return None
    except OSError:
        _skip("git_diff_failed")
        return None
    finally:
        if collector._caller_dir is not None:
            shutil.rmtree(collector._caller_dir, ignore_errors=True)
