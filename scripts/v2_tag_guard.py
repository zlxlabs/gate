#!/usr/bin/env python3
"""Decision gate for the guarded v2 tag promotion workflow."""

from __future__ import annotations

import argparse
import subprocess
from pathlib import Path


HOLD_MARKER = "[v2-tag-sync:hold]"
UNHOLD_MARKER = "[v2-tag-sync:unhold]"
HOLD_FILE = ".github/v2-tag-sync.hold"
QUERY_FAILED = "v2 tag guard query failed"


def commit_messages_from_log(raw: str | bytes) -> list[str]:
    """Split ``git log --reverse -z --format=%B`` output into commit bodies.

    ``-z`` terminates each record with NUL and does not add the extra newline
    that ``%x00`` inside ``--format`` inserts between records. A trailing
    empty field after the final NUL is not a commit.
    """

    if isinstance(raw, bytes):
        text = raw.decode("utf-8", "surrogateescape")
    else:
        text = raw
    if not text:
        return []
    if "\0" not in text:
        return [text]
    parts = text.split("\0")
    if parts and parts[-1] == "":
        parts = parts[:-1]
    return parts


def range_is_held(messages: list[str]) -> bool:
    """Walk ``current_v2..tip`` oldest-first. A later unhold clears an earlier hold.

    A commit that contains both markers stays held: unhold only counts when
    the hold marker is absent from that same message.
    """

    held = False
    for message in messages:
        if HOLD_MARKER in message:
            held = True
        elif UNHOLD_MARKER in message:
            held = False
    return held


def parse_git_log_entries(raw: str | bytes) -> list[tuple[str, str]]:
    """Parse ``git log -z --format=%H%x0a%B`` into (sha, body) records."""

    if isinstance(raw, bytes):
        text = raw.decode("utf-8", "surrogateescape")
    else:
        text = raw
    entries: list[tuple[str, str]] = []
    for record in commit_messages_from_log(text):
        sha, _, body = record.partition("\n")
        entries.append((sha.strip(), body))
    return entries


def _git(args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], capture_output=True)


def _git_failure(args: list[str], result: subprocess.CompletedProcess[bytes]) -> str:
    detail = result.stderr.decode("utf-8", "replace").strip()
    command = "git " + " ".join(args)
    return f"{QUERY_FAILED}: {command} exited {result.returncode}" + (
        f": {detail}" if detail else ""
    )


def git_range_hold_state(git_range: str) -> tuple[bool, str]:
    """Whether the range holds, plus a query error message ('' when it read).

    Order in ``git log`` output is not causality, so a hold is only cleared by
    an unhold commit that is its descendant: a side-branch hold merged into
    main after an earlier main unhold stays held.
    """

    log_args = ["log", "-z", "--format=%H%x0a%B", git_range]
    result = _git(log_args)
    if result.returncode != 0:
        return False, _git_failure(log_args, result)
    entries = parse_git_log_entries(result.stdout)
    hold_shas = [sha for sha, body in entries if HOLD_MARKER in body]
    unhold_shas = [
        sha
        for sha, body in entries
        if HOLD_MARKER not in body and UNHOLD_MARKER in body
    ]
    for hold_sha in hold_shas:
        cleared = False
        for unhold_sha in unhold_shas:
            ancestor_args = ["merge-base", "--is-ancestor", hold_sha, unhold_sha]
            ancestor = _git(ancestor_args)
            if ancestor.returncode == 0:
                cleared = True
                break
            if ancestor.returncode != 1:
                return False, _git_failure(ancestor_args, ancestor)
        if not cleared:
            return True, ""
    return False, ""


def _breaker_file_state(hold_file: str | Path) -> tuple[bool, str]:
    path = Path(hold_file)
    try:
        path.lstat()
    except FileNotFoundError:
        return True, "v2 tag sync enabled and no breaker signal found"
    except OSError as err:
        return (
            False,
            f"v2 tag sync held: breaker file query failed: {hold_file} ({type(err).__name__}: {err})",
        )
    return False, f"v2 tag sync held by breaker file: {hold_file}"


def evaluate_advance(
    enabled: str,
    commit_message: str,
    hold_file: str | Path = HOLD_FILE,
    commit_messages: list[str] | None = None,
) -> tuple[bool, str]:
    if enabled != "true":
        return False, "v2 tag sync disabled; set V2_TAG_SYNC_ENABLED=true after migration"
    messages = list(commit_messages) if commit_messages is not None else [commit_message]
    if range_is_held(messages):
        return False, f"v2 tag sync held by commit message marker: {HOLD_MARKER}"
    return _breaker_file_state(hold_file)


def evaluate_git_range(
    enabled: str, git_range: str, hold_file: str | Path = HOLD_FILE
) -> tuple[bool, str]:
    """Evaluate the breakers over ``git_range`` read from the real repository."""

    if enabled != "true":
        return False, "v2 tag sync disabled; set V2_TAG_SYNC_ENABLED=true after migration"
    held, error = git_range_hold_state(git_range)
    if error:
        return False, error
    if held:
        return False, f"v2 tag sync held by commit message marker: {HOLD_MARKER}"
    return _breaker_file_state(hold_file)


def should_advance(
    enabled: str,
    commit_message: str,
    hold_file: str | Path = HOLD_FILE,
    commit_messages: list[str] | None = None,
) -> bool:
    """Return whether this range is allowed to advance the moving tag."""

    allowed, _ = evaluate_advance(enabled, commit_message, hold_file, commit_messages)
    return allowed


def _breaker_active(commit_message: str, hold_file: str | Path) -> bool:
    allowed, _ = evaluate_advance("true", commit_message, hold_file)
    return not allowed


def _remote_tag_sha(remote_result: str) -> str | None:
    direct_shas = []
    for line in remote_result.splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[1] == "refs/tags/v2":
            direct_shas.append(fields[0])
    return direct_shas[0] if len(direct_shas) == 1 else None


def verify_remote_tag(
    intended_sha: str, push_exit_code: int, remote_result: str
) -> bool:
    """Verify the remote ref. A non-zero push is never success.

    ``remote_sha == intended_sha`` must not hide a rejected
    ``--force-with-lease`` or a concurrent push that happened to land on the
    same commit. The remote value is still read from ``ls-remote`` and
    compared, but only after the push itself exited 0.
    """

    if push_exit_code != 0:
        print(
            "remote v2 verification failed: push rejected "
            f"(push exit code {push_exit_code})"
        )
        return False
    remote_sha = _remote_tag_sha(remote_result)
    if remote_sha is None:
        print(
            "remote v2 verification failed: refs/tags/v2 was not returned "
            f"(push exit code {push_exit_code})"
        )
        return False
    if remote_sha != intended_sha:
        print(
            "remote v2 verification failed: "
            f"expected {intended_sha}, found {remote_sha} "
            f"(push exit code {push_exit_code})"
        )
        return False
    print(
        f"remote v2 tag verified at {remote_sha} "
        f"(push exit code {push_exit_code})"
    )
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--enabled", required=True)
    parser.add_argument("--commit-message", default="")
    parser.add_argument(
        "--messages-file",
        default="",
        help="NUL-separated git log --reverse -z --format=%%B of current_v2..tip",
    )
    parser.add_argument(
        "--git-range",
        default="",
        help="commit range, e.g. refs/tags/v2^{commit}..refs/remotes/origin/main",
    )
    parser.add_argument("--hold-file", default=HOLD_FILE)
    args = parser.parse_args(argv)
    if args.git_range:
        allowed, message = evaluate_git_range(
            args.enabled, args.git_range, args.hold_file
        )
        print(message)
        if message.startswith(QUERY_FAILED):
            return 2
        return 0 if allowed else 1
    commit_messages = None
    if args.messages_file:
        try:
            raw = Path(args.messages_file).read_bytes()
        except OSError as err:
            print(
                f"{QUERY_FAILED}: could not read messages file "
                f"{args.messages_file} ({type(err).__name__}: {err})"
            )
            return 2
        commit_messages = commit_messages_from_log(raw)
    allowed, message = evaluate_advance(
        args.enabled, args.commit_message, args.hold_file, commit_messages
    )
    print(message)
    return 0 if allowed else 1


if __name__ == "__main__":
    raise SystemExit(main())
