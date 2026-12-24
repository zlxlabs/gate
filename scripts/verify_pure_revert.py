#!/usr/bin/env python3
"""Cryptographic pure-`git revert` verifier for `classify_pr_paths` (gate#612).

A pull request is a pure revert ONLY when every deterministic invariant holds:

1. `head_sha` is a single-parent commit; its sole parent is `parent_sha`.
2. `parent_sha` is an ancestor of `base_sha` (`git merge-base --is-ancestor`).
3. Its commit message contains exactly 1 distinct `This reverts commit <40hex>`
   reference (an optional trailing period is accepted).
4. `culprit_sha` appears on `git rev-list --first-parent parent_sha` and
   `<culprit_sha>^1` exists (`culprit` is not a root commit).
5. `git merge-tree --write-tree --merge-base=<culprit_sha> <parent_sha> <culprit_parent_sha>`
   exits 0 and emits a tree SHA byte-for-byte equal to `head_sha`'s tree.

Branch name is NEVER a trust input here. Any missing object, timeout, network
failure, non-zero merge-tree (conflict), or unexpected error fails CLOSED to
`pure_revert=false` so the normal `primary` review still runs.

Subcommands:
- `verify --repo-dir <git_dir> --base-sha <40hex> --head-sha <40hex> [--github-output <path>]`
  (also the default when no subcommand is given)
- `fetch-and-verify --remote-url <url> --base-sha <40hex> --head-sha <40hex> ...`
  Shallow-fetches only base/head/culprit into a temporary repo, then runs the
  exact same local verification.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Mapping, Sequence
from urllib.parse import urlparse


FAILURE_MARKER = "PURE-REVERT-VERIFY-FAILED"
VERIFIED_MARKER = "PURE-REVERT-VERIFIED"

_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_REVERTS_RE = re.compile(r"This reverts commit ([0-9a-fA-F]{40})\.?")

DEFAULT_GIT_TIMEOUT = 10.0
DEFAULT_FETCH_TIMEOUT = 10.0
DEFAULT_FETCH_DEPTH = 200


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
) -> tuple[bool, str]:
    head_proc = _run_git(
        repo_dir, ["cat-file", "commit", head_sha], timeout=git_timeout, env=env
    )
    if head_proc.returncode != 0:
        return False, f"head commit {head_sha} unreadable: {_one_line(head_proc.stderr, 200)}"
    parents, head_tree, message = _commit_parts(head_proc.stdout)
    if len(parents) != 1:
        return False, f"head is not a single-parent commit (parents={len(parents)})"
    parent_sha = parents[0]

    ancestor = _run_git(
        repo_dir,
        ["merge-base", "--is-ancestor", parent_sha, base_sha],
        timeout=git_timeout,
        env=env,
    )
    if ancestor.returncode != 0:
        if ancestor.returncode == 1:
            return False, f"parent {parent_sha} is not an ancestor of base {base_sha}"
        return False, f"merge-base --is-ancestor failed rc={ancestor.returncode}"

    culprit_sha, culprit_err = _extract_culprit(message)
    if culprit_sha is None:
        return False, culprit_err

    culprit_proc = _run_git(
        repo_dir, ["cat-file", "commit", culprit_sha], timeout=git_timeout, env=env
    )
    if culprit_proc.returncode != 0:
        return False, f"culprit commit {culprit_sha} missing/unreadable"
    culprit_parents, _, _ = _commit_parts(culprit_proc.stdout)
    if not culprit_parents:
        return False, f"culprit {culprit_sha} is a root commit (no <culprit_sha>^1)"
    # Resolved from raw commit headers, this IS `<culprit_sha>^1` and stays exact
    # even if a shallow fetch grafted commit-parent links.
    culprit_first_parent = culprit_parents[0]

    first_parent_list = _run_git(
        repo_dir,
        ["rev-list", "--first-parent", parent_sha],
        timeout=git_timeout,
        env=env,
    )
    if first_parent_list.returncode != 0:
        return False, f"rev-list --first-parent failed rc={first_parent_list.returncode}"
    chain = {line.strip().lower() for line in first_parent_list.stdout.splitlines()}
    if culprit_sha not in chain:
        return False, f"culprit {culprit_sha} is not on first-parent chain of {parent_sha}"

    parent_exists = _run_git(
        repo_dir,
        ["cat-file", "-e", f"{culprit_first_parent}^{{commit}}"],
        timeout=git_timeout,
        env=env,
    )
    if parent_exists.returncode != 0:
        return False, f"culprit parent commit {culprit_first_parent} object missing"

    merged = _run_git(
        repo_dir,
        [
            "merge-tree",
            "--write-tree",
            f"--merge-base={culprit_sha}",
            parent_sha,
            culprit_first_parent,
        ],
        timeout=git_timeout,
        env=env,
    )
    if merged.returncode != 0:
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


def fetch_and_verify(
    remote_url: str,
    base_sha: str,
    head_sha: str,
    *,
    depth: int = DEFAULT_FETCH_DEPTH,
    fetch_timeout: float = DEFAULT_FETCH_TIMEOUT,
    git_timeout: float = 8.0,
) -> tuple[bool, str]:
    """Fetch minimal shallow closure into a temp repo, then verify purely."""
    if not _is_hex_sha(base_sha) or not _is_hex_sha(head_sha):
        return False, "invalid base_sha/head_sha format (expected 40 hex)"
    if depth < 2:
        return False, f"fetch depth must be >= 2 (got {depth})"
    if fetch_timeout <= 0 or git_timeout <= 0:
        return False, "fetch_timeout and git_timeout must be positive"
    base_sha = base_sha.lower()
    head_sha = head_sha.lower()
    try:
        with tempfile.TemporaryDirectory(prefix="verify-pure-revert-") as tmp:
            work_dir = Path(tmp)
            env = _build_fetch_env(work_dir, remote_url)
            init = _run_git(work_dir, ["init", "--quiet"], timeout=git_timeout, env=env)
            if init.returncode != 0:
                return False, f"git init failed rc={init.returncode}"
            added = _run_git(
                work_dir,
                ["remote", "add", "origin", remote_url],
                timeout=git_timeout,
                env=env,
            )
            if added.returncode != 0:
                return False, f"git remote add failed rc={added.returncode}"

            fetched = _run_git(
                work_dir,
                [
                    "fetch",
                    "--no-tags",
                    "--no-recurse-submodules",
                    f"--depth={depth}",
                    "origin",
                    base_sha,
                    head_sha,
                ],
                timeout=fetch_timeout,
                env=env,
            )
            if fetched.returncode != 0:
                return False, (
                    f"fetch base/head failed rc={fetched.returncode}: "
                    f"{_one_line(fetched.stderr, 200)}"
                )

            head_obj = _run_git(
                work_dir, ["cat-file", "commit", head_sha], timeout=git_timeout, env=env
            )
            if head_obj.returncode != 0:
                return False, "fetched head commit object unreadable"
            try:
                _, _, message = _commit_parts(head_obj.stdout)
                culprit_sha, _ = _extract_culprit(message)
            except ValueError:
                culprit_sha = None

            if culprit_sha is not None:
                cf = _run_git(
                    work_dir,
                    [
                        "fetch",
                        "--no-tags",
                        "--no-recurse-submodules",
                        f"--depth={depth}",
                        "origin",
                        culprit_sha,
                    ],
                    timeout=fetch_timeout,
                    env=env,
                )
                if cf.returncode != 0:
                    return False, (
                        f"fetch culprit {culprit_sha} failed rc={cf.returncode}: "
                        f"{_one_line(cf.stderr, 200)}"
                    )
                culprit_obj = _run_git(
                    work_dir,
                    ["cat-file", "commit", culprit_sha],
                    timeout=git_timeout,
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
                        timeout=git_timeout,
                        env=env,
                    ).returncode != 0:
                        # Depth-1 fetch of just the parent commit closure (its
                        # full tree/blobs included) without truncating history.
                        pf = _run_git(
                            work_dir,
                            [
                                "fetch",
                                "--no-tags",
                                "--no-recurse-submodules",
                                "--depth=1",
                                "origin",
                                c_parents[0],
                            ],
                            timeout=fetch_timeout,
                            env=env,
                        )
                        if pf.returncode != 0:
                            return False, (
                                f"fetch culprit parent {c_parents[0]} failed "
                                f"rc={pf.returncode}"
                            )

            return verify_pure_revert(
                work_dir,
                base_sha,
                head_sha,
                git_timeout=git_timeout,
                env=env,
            )
    except Exception as exc:  # timeout, network, OSError, etc. -> fail closed
        return False, f"{type(exc).__name__}: {_one_line(str(exc), 200)}"


def _emit_result(pure: bool, reason: str, github_output: Path | None) -> None:
    value = "true" if pure else "false"
    clean_reason = _one_line(reason)
    line = f"pure_revert={value}\n"
    sys.stdout.write(line)
    sys.stdout.flush()
    marker = VERIFIED_MARKER if pure else FAILURE_MARKER
    sys.stderr.write(f"::notice::{marker} pure_revert={value} reason={clean_reason}\n")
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
        "fetch-and-verify", help="Shallow-fetch base/head/culprit into a temp repo, then verify."
    )
    fetch_p.add_argument("--remote-url", required=True)
    fetch_p.add_argument("--base-sha", required=True)
    fetch_p.add_argument("--head-sha", required=True)
    fetch_p.add_argument("--github-output", default=default_output)
    fetch_p.add_argument("--depth", type=int, default=DEFAULT_FETCH_DEPTH)
    fetch_p.add_argument("--fetch-timeout", type=float, default=DEFAULT_FETCH_TIMEOUT)
    fetch_p.add_argument("--git-timeout", type=float, default=8.0)
    return parser.parse_args(args_list)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    github_output = Path(args.github_output) if args.github_output else None
    try:
        if args.command == "fetch-and-verify":
            pure, reason = fetch_and_verify(
                args.remote_url,
                args.base_sha,
                args.head_sha,
                depth=args.depth,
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
