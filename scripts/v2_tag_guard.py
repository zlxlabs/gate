#!/usr/bin/env python3
"""Decision gate for the guarded v2 tag promotion workflow.

Two breakers, each with exactly one truth source: the
``V2_TAG_SYNC_ENABLED`` switch and the ``.github/v2-tag-sync.hold`` file in
the current tree of ``origin/main``. Both are judged identically for every
trigger event (``push``, ``repository_dispatch``, ``schedule``,
``workflow_dispatch``): committing the file freezes the tag and deleting it
from ``origin/main`` releases it. Commit messages carry no breaker meaning,
because history is immutable: a marker could only ever be cleared by
rewriting the DAG.
"""

from __future__ import annotations

import argparse
from pathlib import Path


HOLD_FILE = ".github/v2-tag-sync.hold"
# Token the workflow routes on: a status-1 guard whose output carries it is a
# query failure, not a hold, because the breaker state could not be read.
QUERY_FAILED = "query failed"


def _breaker_file_state(hold_file: str | Path) -> tuple[bool, str]:
    """Whether the breaker file is absent, plus the reason for the verdict."""

    path = Path(hold_file)
    try:
        path.lstat()
    except FileNotFoundError:
        return True, "v2 tag sync enabled and no breaker signal found"
    except OSError as err:
        return (
            False,
            f"v2 tag sync held: breaker file {QUERY_FAILED}: {hold_file} "
            f"({type(err).__name__}: {err})",
        )
    return False, f"v2 tag sync held by breaker file: {hold_file}"


def evaluate_advance(
    enabled: str, *, hold_file: str | Path = HOLD_FILE
) -> tuple[bool, str]:
    if enabled != "true":
        return False, "v2 tag sync disabled; set V2_TAG_SYNC_ENABLED=true after migration"
    return _breaker_file_state(hold_file)


def should_advance(enabled: str, *, hold_file: str | Path = HOLD_FILE) -> bool:
    """Return whether this run is allowed to advance the moving tag."""

    allowed, _ = evaluate_advance(enabled, hold_file=hold_file)
    return allowed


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
    parser.add_argument("--hold-file", default=HOLD_FILE)
    args = parser.parse_args(argv)
    allowed, message = evaluate_advance(args.enabled, hold_file=args.hold_file)
    print(message)
    return 0 if allowed else 1


if __name__ == "__main__":
    raise SystemExit(main())
