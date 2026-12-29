#!/usr/bin/env python3
"""Cryptographic pure-`git revert` verifier for `classify_pr_paths` (gate#612).

A pull request is a pure revert ONLY when every deterministic invariant holds:

1. `head_sha` is a single-parent commit; its sole parent is `parent_sha`.
2. Both `parent_sha` and `culprit_sha` lie on `git rev-list --first-parent base_sha`
   (with `culprit_sha` at or after `parent_sha` on that chain).
3. Its commit message contains exactly 1 distinct `This reverts commit <40hex>`
   reference (an optional trailing period is accepted).
4. `<culprit_sha>^1` exists (`culprit` is not a root commit).
5. `git merge-tree --write-tree --merge-base=<culprit_sha> <parent_sha> <culprit_parent_sha>`
   exits 0 and emits a tree SHA byte-for-byte equal to `head_sha`'s tree.
6. Neither `diff-tree` paths of `<culprit_parent_sha>..<culprit_sha>` nor
   `<parent_sha>..<head_sha>` touch the protected ledger (`retro` / `retro/`).

Branch name is NEVER a trust input here. Any missing object, timeout, network
failure, non-zero merge-tree (conflict), unsupported git merge-tree options, or
unexpected error fails CLOSED to `pure_revert=false` so the normal `primary`
review still runs.

Subcommands:
- `verify --repo-dir <git_dir> --base-sha <40hex> --head-sha <40hex> [--github-output <path>]`
  (also the default when no subcommand is given)
- `fetch-and-verify --remote-url <url> --base-sha <40hex> --head-sha <40hex> ...`
  Prepares a temporary repository for the same local verification.
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Mapping, Sequence
from urllib.parse import urlparse

_SOURCE_SPEC = importlib.util.spec_from_file_location("gate_source", Path(__file__).with_name("gate_source.py"))
assert _SOURCE_SPEC and _SOURCE_SPEC.loader
gate_source = importlib.util.module_from_spec(_SOURCE_SPEC)
_SOURCE_SPEC.loader.exec_module(gate_source)


FAILURE_MARKER = "PURE-REVERT-VERIFY-FAILED"
VERIFIED_MARKER = "PURE-REVERT-VERIFIED"

_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_REVERTS_RE = re.compile(r"This reverts commit ([0-9a-fA-F]{40})\.?")

DEFAULT_GIT_TIMEOUT = 10.0
DEFAULT_FETCH_TIMEOUT = 10.0
DEFAULT_FETCH_DEPTH = 200
DEFAULT_DEEPEN = 2000
MAX_FETCH_DEPTH = 10000
MAX_DEEPEN = 20000
FETCH_TOTAL_BUDGET_SECONDS = 35.0
PROTECTED_LEDGER_ROOT = "retro"

_ACTIVE_GIT_PROCS: set[subprocess.Popen[str]] = set()
_ACTIVE_TEMP_DIRS: set[Path] = set()


def _one_line(text: str, limit: int = 400) -> str:
    collapsed = " ".join(str(text).split())
    return collapsed[:limit]


def _is_hex_sha(value: str) -> bool:
    return isinstance(value, str) and _SHA_RE.fullmatch(value) is not None


def _run_git(
    cwd: Path,
    args: Sequence[str],
    *,
    timeout: float,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run git with a hard timeout that also reaps git's remote-helper children."""
    argv = ["git", "-c", "core.hooksPath=/dev/null", *args]
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=dict(env) if env is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    _ACTIVE_GIT_PROCS.add(proc)
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.communicate()
            raise TimeoutError(f"git {' '.join(args[:2])} timed out after {timeout}s") from exc
        return subprocess.CompletedProcess(argv, proc.returncode, stdout, stderr)
    finally:
        _ACTIVE_GIT_PROCS.discard(proc)


def _handle_termination_signal(signum: int, _frame: object) -> None:
    """Kill active git process groups and remove temp auth config before dying."""
    for proc in list(_ACTIVE_GIT_PROCS):
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    for path in list(_ACTIVE_TEMP_DIRS):
        shutil.rmtree(path, ignore_errors=True)
    _ACTIVE_TEMP_DIRS.clear()
    os.write(
        2,
        f"::notice::{FAILURE_MARKER} reason=signal_{signum}_terminated\n".encode("utf-8"),
    )
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def _budget_timeout(cap_seconds: float, deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError("fetch-and-verify total budget exhausted")
    return min(cap_seconds, remaining)


def _first_parent_chain(
    repo_dir: Path,
    rev: str,
    *,
    git_timeout: float,
    env: Mapping[str, str] | None,
) -> list[str] | None:
    proc = _run_git(
        repo_dir,
        ["rev-list", "--first-parent", rev],
        timeout=git_timeout,
        env=env,
    )
    if proc.returncode != 0:
        return None
    return [line.strip().lower() for line in proc.stdout.splitlines() if line.strip()]


def _chain_covers_revert(base_chain: Sequence[str] | None, parent_sha: str, culprit_sha: str) -> bool:
    if base_chain is None or parent_sha not in base_chain or culprit_sha not in base_chain:
        return False
    return base_chain.index(culprit_sha) >= base_chain.index(parent_sha)


def _is_protected_ledger_path(path: str) -> bool:
    return path == PROTECTED_LEDGER_ROOT or path.startswith(PROTECTED_LEDGER_ROOT + "/")


def _is_merge_tree_unsupported(stderr: str) -> bool:
    text = stderr.lower()
    return "unknown option" in text or "unknown switch" in text


def _commit_parts(raw: str) -> tuple[list[str], str, str]:
    """Return (parent_shas, tree_sha, message) from raw `git cat-file commit` bytes."""
    header_text, sep, message = raw.partition("\n\n")
    if not sep:
        raise ValueError("malformed commit object (no header/message separator)")
    parents: list[str] = []
    tree_sha = ""
    for line in header_text.splitlines():
        if line.startswith("parent "):
            sha = line[len("parent ") :].strip().lower()
            if not _is_hex_sha(sha):
                raise ValueError("commit object has a non-40hex parent header")
            parents.append(sha)
        elif line.startswith("tree "):
            sha = line[len("tree ") :].strip().lower()
            if not _is_hex_sha(sha):
                raise ValueError("commit object has a non-40hex tree header")
            tree_sha = sha
    if not tree_sha:
        raise ValueError("commit object is missing a tree header")
    return parents, tree_sha, message


def _extract_culprit(message: str) -> tuple[str | None, str]:
    found = {match.lower() for match in _REVERTS_RE.findall(message)}
    if len(found) != 1:
        return None, (
            "expected exactly 1 distinct 'This reverts commit <40hex>' reference, "
            f"found {len(found)}"
        )
    return next(iter(found)), ""


def _verify_pure_revert_inner(
    repo_dir: Path,
    base_sha: str,
    head_sha: str,
    *,
    git_timeout: float,
    env: Mapping[str, str] | None,
    deadline: float | None = None,
) -> tuple[bool, str]:
    def timeout() -> float:
        return git_timeout if deadline is None else _budget_timeout(git_timeout, deadline)

    head_proc = _run_git(
        repo_dir, ["cat-file", "commit", head_sha], timeout=timeout(), env=env
    )
    if head_proc.returncode != 0:
        return False, f"head commit {head_sha} unreadable: {_one_line(head_proc.stderr, 200)}"
    parents, head_tree, message = _commit_parts(head_proc.stdout)
    if len(parents) != 1:
        return False, f"head is not a single-parent commit (parents={len(parents)})"
    parent_sha = parents[0]

    culprit_sha, culprit_err = _extract_culprit(message)
    if culprit_sha is None:
        return False, culprit_err

    base_chain = _first_parent_chain(
        repo_dir, base_sha, git_timeout=timeout(), env=env
    )
    if base_chain is None:
        return False, f"rev-list --first-parent failed for base {base_sha}"
    if not _chain_covers_revert(base_chain, parent_sha, culprit_sha):
        return False, (
            f"parent {parent_sha} and culprit {culprit_sha} are not ordered on "
            f"first-parent chain of base {base_sha}"
        )

    culprit_proc = _run_git(
        repo_dir, ["cat-file", "commit", culprit_sha], timeout=timeout(), env=env
    )
    if culprit_proc.returncode != 0:
        return False, f"culprit commit {culprit_sha} missing/unreadable"
    culprit_parents, _, _ = _commit_parts(culprit_proc.stdout)
    if not culprit_parents:
        return False, f"culprit {culprit_sha} is a root commit (no <culprit_sha>^1)"
    # Resolved from raw commit headers, this IS `<culprit_sha>^1` and stays exact
    # even if a shallow fetch grafted commit-parent links.
    culprit_first_parent = culprit_parents[0]

    parent_exists = _run_git(
        repo_dir,
        ["cat-file", "-e", f"{culprit_first_parent}^{{commit}}"],
        timeout=timeout(),
        env=env,
    )
    if parent_exists.returncode != 0:
        return False, f"culprit parent commit {culprit_first_parent} object missing"

    for diff_from, diff_to in (
        (culprit_first_parent, culprit_sha),
        (parent_sha, head_sha),
    ):
        diff = _run_git(
            repo_dir,
            [
                "diff-tree",
                "--no-commit-id",
                "--name-only",
                "-r",
                "-z",
                diff_from,
                diff_to,
            ],
            timeout=timeout(),
            env=env,
        )
        if diff.returncode != 0:
            return False, f"diff-tree failed rc={diff.returncode} for {diff_from}..{diff_to}"
        for changed_path in diff.stdout.split("\0"):
            if changed_path and _is_protected_ledger_path(changed_path):
                return False, "protected_ledger_path"

    merged = _run_git(
        repo_dir,
        [
            "merge-tree",
            "--write-tree",
            f"--merge-base={culprit_sha}",
            parent_sha,
            culprit_first_parent,
        ],
        timeout=timeout(),
        env=env,
    )
    if merged.returncode != 0:
        if _is_merge_tree_unsupported(merged.stderr):
            return False, "git_merge_tree_unsupported"
        return False, f"merge-tree exited rc={merged.returncode} (conflict or error)"
    merged_lines = merged.stdout.splitlines()
    merged_tree = merged_lines[0].strip().lower() if merged_lines else ""
    if not _is_hex_sha(merged_tree):
        return False, "merge-tree did not emit a valid 40hex tree SHA"
    if merged_tree != head_tree:
        return False, (
            f"reconstructed tree {merged_tree} != head tree {head_tree} "
            "(extra modifications present)"
        )
    return True, f"pure revert of {culprit_sha} verified (tree {head_tree})"


def verify_pure_revert(
    repo_dir: Path | str,
    base_sha: str,
    head_sha: str,
    *,
    git_timeout: float = DEFAULT_GIT_TIMEOUT,
    env: Mapping[str, str] | None = None,
) -> tuple[bool, str]:
    """Fail-closed local verification: never raises for repo/input/git errors."""
    try:
        if not _is_hex_sha(base_sha) or not _is_hex_sha(head_sha):
            return False, "invalid base_sha/head_sha format (expected 40 hex)"
        if git_timeout <= 0:
            return False, "git_timeout must be positive"
        return _verify_pure_revert_inner(
            Path(repo_dir),
            base_sha.lower(),
            head_sha.lower(),
            git_timeout=git_timeout,
            env=env,
        )
    except Exception as exc:  # fail closed on every error (gate#612)
        return False, f"{type(exc).__name__}: {_one_line(str(exc), 200)}"


def _build_fetch_env(work_dir: Path, remote_url: str) -> dict[str, str]:
    env = os.environ.copy()
    for key in ("GIT_CONFIG_COUNT",):
        env.pop(key, None)
    for key in list(env):
        if key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            env.pop(key, None)
    parsed = urlparse(remote_url)
    if parsed.username or parsed.password:
        raise ValueError("remote_url must not embed credentials")
    cfg_lines = ["[safe]\n", "\tdirectory = *\n"]
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if token and parsed.scheme in {"http", "https"} and parsed.netloc:
        auth = base64.b64encode(f"x-access-token:{token}".encode("ascii")).decode("ascii")
        cfg_lines += [
            f'[http "{parsed.scheme}://{parsed.netloc}/"]\n',
            f"\textraheader = AUTHORIZATION: basic {auth}\n",
        ]
    cfg_path = work_dir / "git-http.conf"
    cfg_path.write_text("".join(cfg_lines), encoding="ascii")
    cfg_path.chmod(0o600)
    env["GIT_CONFIG_GLOBAL"] = str(cfg_path)
    env["GIT_CONFIG_SYSTEM"] = os.devnull
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _verify_from_mirror(
    remote_url: str, base_sha: str, head_sha: str, *, git_timeout: float, deadline: float,
) -> tuple[bool, str]:
    repository = urlparse(remote_url).path.strip("/").removesuffix(".git")
    deadline_epoch = int(time.time() + _budget_timeout(float("inf"), deadline))
    with gate_source.consume_mirror(repository, (base_sha, head_sha), deadline_epoch=deadline_epoch) as mirror:
        with tempfile.TemporaryDirectory(prefix="verify-pure-revert-") as tmp:
            work_dir = Path(tmp)
            _ACTIVE_TEMP_DIRS.add(work_dir)
            try:
                env = gate_source.mirror_git_env(mirror)
                init = _run_git(
                    work_dir, ["init", "--quiet"], timeout=_budget_timeout(git_timeout, deadline), env=env,
                )
                if init.returncode != 0:
                    return False, f"git init failed rc={init.returncode}"
                gate_source.borrow_mirror_objects(work_dir, mirror)
                return _verify_pure_revert_inner(
                    work_dir, base_sha, head_sha, git_timeout=git_timeout, env=env, deadline=deadline,
                )
            finally:
                _ACTIVE_TEMP_DIRS.discard(work_dir)


def fetch_and_verify(
    remote_url: str,
    base_sha: str,
    head_sha: str,
    *,
    depth: int = DEFAULT_FETCH_DEPTH,
    deepen: int = DEFAULT_DEEPEN,
    fetch_timeout: float = DEFAULT_FETCH_TIMEOUT,
    git_timeout: float = 8.0,
    total_budget: float = FETCH_TOTAL_BUDGET_SECONDS,
) -> tuple[bool, str]:
    """Set up local objects for pure-revert verification in a private repository."""
    if not _is_hex_sha(base_sha) or not _is_hex_sha(head_sha):
        return False, "invalid base_sha/head_sha format (expected 40 hex)"
    if depth < 2 or depth > MAX_FETCH_DEPTH:
        return False, f"fetch depth out of bounds [2, {MAX_FETCH_DEPTH}] (got {depth})"
    if deepen < 0 or deepen > MAX_DEEPEN:
        return False, f"deepen out of bounds [0, {MAX_DEEPEN}] (got {deepen})"
    if fetch_timeout <= 0 or git_timeout <= 0 or total_budget <= 0:
        return False, "fetch_timeout, git_timeout and total_budget must be positive"
    base_sha = base_sha.lower()
    head_sha = head_sha.lower()
    deadline = time.monotonic() + total_budget
    try:
        if gate_source.declared_mode() == gate_source.MODE_SERVICE:
            return _verify_from_mirror(remote_url, base_sha, head_sha, git_timeout=git_timeout, deadline=deadline)
        with tempfile.TemporaryDirectory(prefix="verify-pure-revert-") as tmp:
            work_dir = Path(tmp)
            _ACTIVE_TEMP_DIRS.add(work_dir)
            try:
                env = _build_fetch_env(work_dir, remote_url)

                def fetch_shas(shas: list[str], option: str) -> subprocess.CompletedProcess[str]:
                    return _run_git(
                        work_dir,
                        [
                            "fetch",
                            "--no-tags",
                            "--no-recurse-submodules",
                            option,
                            "origin",
                            *shas,
                        ],
                        timeout=_budget_timeout(fetch_timeout, deadline),
                        env=env,
                    )

                init = _run_git(
                    work_dir,
                    ["init", "--quiet"],
                    timeout=_budget_timeout(git_timeout, deadline),
                    env=env,
                )
                if init.returncode != 0:
                    return False, f"git init failed rc={init.returncode}"
                added = _run_git(
                    work_dir,
                    ["remote", "add", "origin", remote_url],
                    timeout=_budget_timeout(git_timeout, deadline),
                    env=env,
                )
                if added.returncode != 0:
                    return False, f"git remote add failed rc={added.returncode}"

                fetched = fetch_shas([base_sha, head_sha], f"--depth={depth}")
                if fetched.returncode != 0:
                    return False, (
                        f"fetch base/head failed rc={fetched.returncode}: "
                        f"{_one_line(fetched.stderr, 200)}"
                    )

                head_obj = _run_git(
                    work_dir,
                    ["cat-file", "commit", head_sha],
                    timeout=_budget_timeout(git_timeout, deadline),
                    env=env,
                )
                if head_obj.returncode != 0:
                    return False, "fetched head commit object unreadable"
                culprit_sha = None
                parent_sha = ""
                try:
                    head_parents, _, message = _commit_parts(head_obj.stdout)
                    if len(head_parents) == 1:
                        parent_sha = head_parents[0]
                    culprit_sha, _ = _extract_culprit(message)
                except ValueError:
                    culprit_sha = None

                if culprit_sha is not None and parent_sha:
                    cf = fetch_shas([culprit_sha], "--depth=2")
                    if cf.returncode != 0:
                        return False, (
                            f"fetch culprit {culprit_sha} failed rc={cf.returncode}: "
                            f"{_one_line(cf.stderr, 200)}"
                        )
                    base_chain = _first_parent_chain(
                        work_dir,
                        base_sha,
                        git_timeout=_budget_timeout(git_timeout, deadline),
                        env=env,
                    )
                    if not _chain_covers_revert(base_chain, parent_sha, culprit_sha) and deepen > 0:
                        # One bounded deepen pass reconnects base's first-parent
                        # chain down to parent/culprit after shallow graft cuts.
                        df = _run_git(
                            work_dir,
                            [
                                "fetch",
                                "--no-tags",
                                "--no-recurse-submodules",
                                f"--deepen={deepen}",
                                "origin",
                                base_sha,
                                head_sha,
                                culprit_sha,
                            ],
                            timeout=_budget_timeout(fetch_timeout, deadline),
                            env=env,
                        )
                        if df.returncode != 0:
                            return False, (
                                f"bounded deepen failed rc={df.returncode}: "
                                f"{_one_line(df.stderr, 200)}"
                            )

                    culprit_obj = _run_git(
                        work_dir,
                        ["cat-file", "commit", culprit_sha],
                        timeout=_budget_timeout(git_timeout, deadline),
                        env=env,
                    )
                    if culprit_obj.returncode == 0:
                        try:
                            c_parents, _, _ = _commit_parts(culprit_obj.stdout)
                        except ValueError:
                            c_parents = []
                        if c_parents and _run_git(
                            work_dir,
                            ["cat-file", "-e", f"{c_parents[0]}^{{commit}}"],
                            timeout=_budget_timeout(git_timeout, deadline),
                            env=env,
                        ).returncode != 0:
                            # Depth-1 fetch of just the parent commit closure (its
                            # full tree/blobs included) without truncating history.
                            pf = fetch_shas([c_parents[0]], "--depth=1")
                            if pf.returncode != 0:
                                return False, (
                                    f"fetch culprit parent {c_parents[0]} failed "
                                    f"rc={pf.returncode}"
                                )

                return verify_pure_revert(
                    work_dir,
                    base_sha,
                    head_sha,
                    git_timeout=_budget_timeout(git_timeout, deadline),
                    env=env,
                )
            finally:
                _ACTIVE_TEMP_DIRS.discard(work_dir)
    except Exception as exc:  # timeout, network, OSError, etc. -> fail closed
        return False, f"{type(exc).__name__}: {_one_line(str(exc), 200)}"


def _emit_result(pure: bool, reason: str, github_output: Path | None) -> None:
    value = "true" if pure else "false"
    clean_reason = _one_line(reason)
    line = f"pure_revert={value}\n"
    sys.stdout.write(line)
    sys.stdout.flush()
    marker = VERIFIED_MARKER if pure else FAILURE_MARKER
    sys.stderr.write(f"::notice::{marker} reason={clean_reason} pure_revert={value}\n")
    sys.stderr.flush()
    if github_output is not None:
        github_output.parent.mkdir(parents=True, exist_ok=True)
        with github_output.open("a", encoding="utf-8") as handle:
            handle.write(line)


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] not in ("verify", "fetch-and-verify", "-h", "--help"):
        args_list = ["verify", *args_list]
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    default_output = os.environ.get("GITHUB_OUTPUT") or None

    verify_p = sub.add_parser("verify", help="Verify commits already present in --repo-dir.")
    verify_p.add_argument("--repo-dir", required=True, help="Git repository directory.")
    verify_p.add_argument("--base-sha", required=True)
    verify_p.add_argument("--head-sha", required=True)
    verify_p.add_argument("--github-output", default=default_output)
    verify_p.add_argument("--git-timeout", type=float, default=DEFAULT_GIT_TIMEOUT)

    fetch_p = sub.add_parser(
        "fetch-and-verify", help="Prepare base/head from the declared Git source, then verify."
    )
    fetch_p.add_argument("--remote-url", required=True)
    fetch_p.add_argument("--base-sha", required=True)
    fetch_p.add_argument("--head-sha", required=True)
    fetch_p.add_argument("--github-output", default=default_output)
    fetch_p.add_argument("--depth", type=int, default=DEFAULT_FETCH_DEPTH)
    fetch_p.add_argument("--deepen", type=int, default=DEFAULT_DEEPEN)
    fetch_p.add_argument("--fetch-timeout", type=float, default=DEFAULT_FETCH_TIMEOUT)
    fetch_p.add_argument("--git-timeout", type=float, default=8.0)
    return parser.parse_args(args_list)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    signal.signal(signal.SIGTERM, _handle_termination_signal)
    signal.signal(signal.SIGINT, _handle_termination_signal)
    github_output = Path(args.github_output) if args.github_output else None
    try:
        if args.command == "fetch-and-verify":
            pure, reason = fetch_and_verify(
                args.remote_url,
                args.base_sha,
                args.head_sha,
                depth=args.depth,
                deepen=args.deepen,
                fetch_timeout=args.fetch_timeout,
                git_timeout=args.git_timeout,
            )
        else:
            pure, reason = verify_pure_revert(
                args.repo_dir,
                args.base_sha,
                args.head_sha,
                git_timeout=args.git_timeout,
            )
    except Exception as exc:  # last-resort fail closed
        pure, reason = False, f"{type(exc).__name__}: {_one_line(str(exc), 200)}"
    try:
        _emit_result(pure, reason, github_output)
    except OSError as exc:
        sys.stderr.write(f"::error::{FAILURE_MARKER} cannot write GITHUB_OUTPUT: {exc}\n")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
