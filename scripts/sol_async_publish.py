#!/usr/bin/env python3
"""Publish (create or update) the single sol-async review comment of one PR.

Design docs/designs/261206-sol-async-comment.md card 3 (gate repo side). The
gate-hub producer (``scripts/review/sol_async_entry.py``) renders
``sol-async-comment.md`` and deliberately never calls a GitHub write API; this
script is the only writer. It runs in its own workflow step so the caller's
``GITHUB_TOKEN`` never reaches the entry process or the model subprocess.

Contract:

* one comment per PR, identified by BOTH the frozen first-line marker
  ``<!-- sol-async-review -->`` and a bot author — a human comment that carries
  the marker is never edited, the run fails loudly instead (design: "异常重复必须
  可见而非任意改用户评论");
* publish-time head re-check, the second half of the owner-trimmed dedup (the
  job's per-PR concurrency group with ``cancel-in-progress`` is the first): a
  moved head or a closed-and-unmerged PR publishes nothing and prints
  ``SOL-ASYNC-PUBLISH-SKIPPED``; a merged PR may still be commented on the same
  head;
* every failure prints ``SOL-ASYNC-PUBLISH-FAILED`` and exits non-zero — a
  comment that could not be published (missing permission included) is never
  reported as success.

Standard library plus the ``gh`` CLI only: no runtime package fetch, and no
second credential beyond the step's ``GH_TOKEN``.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

COMMENT_MARKER = "<!-- sol-async-review -->"
SKIPPED_PREFIX = "SOL-ASYNC-PUBLISH-SKIPPED"
FAILED_PREFIX = "SOL-ASYNC-PUBLISH-FAILED"
OK_PREFIX = "SOL-ASYNC-PUBLISH-OK"
DUPLICATE_PREFIX = "SOL-ASYNC-PUBLISH-DUPLICATE-MARKER"
# One JSON object per line, so `--paginate` output stays parseable line by line.
_COMMENT_JQ = ".[] | {id: .id, body: .body, login: .user.login, type: .user.type, url: .html_url}"


class PublishError(RuntimeError):
    """A publish precondition or GitHub call failed; main turns it into a loud line."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason, detail)
        self.reason = reason
        self.detail = detail


def _flat(value: str) -> str:
    return " ".join(str(value).split())


def _first_line(body: str) -> str:
    return body.split("\n", 1)[0].rstrip("\r").strip()


def _gh(argv: list[str], *, stdin: str | None = None) -> str:
    try:
        completed = subprocess.run(  # noqa: S603 - fixed gh argv, no shell
            ["gh", *argv], input=stdin, capture_output=True, text=True, check=False,
        )
    except OSError as error:
        raise PublishError("gh_unavailable", str(error)) from None
    if completed.returncode != 0:
        raise PublishError(
            "gh_failed",
            f"argv={' '.join(argv)} rc={completed.returncode} "
            f"stderr={completed.stderr.strip()[:300]}",
        )
    return completed.stdout


def _pr_state(repository: str, pr: int) -> tuple[str, str, bool]:
    """(live head SHA, state, merged) of the PR as GitHub sees it right now."""
    payload = json.loads(_gh(["api", f"repos/{repository}/pulls/{pr}"]))
    head = (payload.get("head") or {}).get("sha")
    if not isinstance(head, str) or not head:
        raise PublishError("pr_facts_incomplete", f"repos/{repository}/pulls/{pr} has no head.sha")
    return head, str(payload.get("state") or ""), bool(payload.get("merged"))


def _marker_comments(repository: str, pr: int) -> list[dict]:
    out = _gh([
        "api", "--paginate", "--jq", _COMMENT_JQ,
        f"repos/{repository}/issues/{pr}/comments",
    ])
    comments = []
    for line in out.splitlines():
        if not line.strip():
            continue
        try:
            comments.append(json.loads(line))
        except ValueError:
            raise PublishError("comments_unparsable", f"line={line[:200]}") from None
    return [c for c in comments if _first_line(str(c.get("body") or "")) == COMMENT_MARKER]


def publish(repository: str, pr: int, head: str, comment_path: Path) -> int:
    try:
        body = comment_path.read_text(encoding="utf-8")
    except OSError as error:
        raise PublishError("comment_unreadable", f"{comment_path}: {error.strerror}") from None
    if _first_line(body) != COMMENT_MARKER:
        raise PublishError("comment_marker_missing", f"first line of {comment_path} is not {COMMENT_MARKER}")

    live_head, state, merged = _pr_state(repository, pr)
    if live_head != head:
        print(f"{SKIPPED_PREFIX} reason=head_moved head={head} live_head={live_head}", flush=True)
        return 0
    if state == "closed" and not merged:
        print(f"{SKIPPED_PREFIX} reason=pr_closed_unmerged head={head}", flush=True)
        return 0

    matches = _marker_comments(repository, pr)
    foreign = [c for c in matches if str(c.get("type") or "") != "Bot"]
    if foreign:
        raise PublishError(
            "foreign_marker_comment",
            f"id={foreign[0].get('id')} login={foreign[0].get('login')}",
        )
    payload = json.dumps({"body": body}, ensure_ascii=False)
    if matches:
        if len(matches) > 1:
            print(f"{DUPLICATE_PREFIX} count={len(matches)}", flush=True)
        target = matches[0]
        response = json.loads(_gh(
            ["api", "--method", "PATCH",
             f"repos/{repository}/issues/comments/{target['id']}", "--input", "-"],
            stdin=payload,
        ))
        action = "updated"
    else:
        response = json.loads(_gh(
            ["api", "--method", "POST",
             f"repos/{repository}/issues/{pr}/comments", "--input", "-"],
            stdin=payload,
        ))
        action = "created"
    print(
        f"{OK_PREFIX} action={action} comment_id={response.get('id')} "
        f"url={response.get('html_url')}",
        flush=True,
    )
    return 0


def _positive_int(raw: str) -> int:
    value = int(raw)
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {raw!r}")
    return value


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="sol-async-publish",
        description="Create or update the single <!-- sol-async-review --> PR comment.",
    )
    parser.add_argument("--repository", required=True, metavar="OWNER/NAME")
    parser.add_argument("--pr", required=True, type=_positive_int)
    parser.add_argument("--head", required=True, metavar="HEAD_SHA",
                        help="the head SHA this run reviewed; a different live head publishes nothing")
    parser.add_argument("--comment-file", required=True, metavar="PATH",
                        help="sol-async-comment.md written by the gate-hub entry")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    try:
        return publish(args.repository, args.pr, args.head, Path(args.comment_file))
    except PublishError as error:
        print(f"{FAILED_PREFIX} reason={error.reason} detail={_flat(error.detail)}",
              file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
