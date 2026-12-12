# Sibling module loaded by importlib spec (aggregate.py). A static import of
# its name would fail the entry-import allowlist, which only knows stdlib.
"""Read the changed lines between the previous canonical head and this one.

The collector and the hunk parser already live in ``neighbor_evidence``; this
only asks them for one whole-tree diff and turns a failure into a greppable
``GATE-LATE-DISCOVERY-SKIPPED:`` line plus ``None``, which means "do not
downgrade".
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
            ["git", "-C", str(caller_dir), "diff", "--unified=0", "--name-status",
             prev_head, head_sha],
            timeout_s=neighbor._GIT_DIFF_TIMEOUT_S,
        )
        if diff.returncode != 0:
            _skip("git_diff_failed")
            return None
        hunks: dict[str, Any] = {}
        for line in diff.stdout.decode("utf-8", errors="replace").splitlines():
            status, _sep, paths = line.partition("\t")
            path = paths.split("\t")[-1]
            if not path or not neighbor.is_canonical_path(path):
                continue
            if status[:1] in {"A", "D"}:
                hunks[path] = None
                continue
            file_diff = neighbor._run_git(
                ["git", "-C", str(caller_dir), "diff", "--unified=0",
                 prev_head, head_sha, "--", path],
                timeout_s=neighbor._GIT_DIFF_TIMEOUT_S,
            )
            if file_diff.returncode != 0:
                _skip("git_diff_failed")
                return None
            hunks[path] = neighbor.parse_unified_zero_hunks(
                file_diff.stdout.decode("utf-8", errors="replace"),
            )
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
