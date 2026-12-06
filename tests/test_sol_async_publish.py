"""Behaviour of ``scripts/sol_async_publish.py`` against a stub ``gh``.

Design docs/designs/261206-sol-async-comment.md card 3. Cross-boundary discipline: the
input is the REAL ``sol-async-comment.md`` shape (rendered by gate-hub's own
``sol_async_render.render_comment`` over its real ``sol-async-record.json`` fixture),
and every assertion is on what the script actually sends to GitHub — the stub ``gh``
records each invocation's argv, HTTP method, path and stdin body.

Locked here: create when no marker comment exists, PATCH the single bot marker
comment, publish-time head re-check (old head / closed-unmerged PR publish nothing and
print ``SOL-ASYNC-PUBLISH-SKIPPED``), a merged PR may still be commented on the same
head, a human comment carrying the marker is never edited (fail loud), and a rejected
write is never reported as success.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "sol_async_publish.py"
COMMENT_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "sol_async" / "sol-async-comment.md"
MARKER = "<!-- sol-async-review -->"
REPOSITORY = "zlxlabs/gate"
PR = 513
HEAD = "c" * 40

_STUB_GH = '''#!/usr/bin/env python3
"""Stub gh: records every invocation and answers from a JSON state file."""
import json
import os
import sys
from pathlib import Path

state = json.loads(Path(os.environ["SOL_ASYNC_TEST_STATE"]).read_text(encoding="utf-8"))
log_path = Path(os.environ["SOL_ASYNC_TEST_LOG"])
argv = sys.argv[1:]
stdin = sys.stdin.read() if "--input" in argv else ""

args = list(argv)
method = "GET"
if args[:1] == ["api"]:
    args = args[1:]
if args[:1] == ["--method"]:
    method, args = args[1], args[2:]
args = [item for item in args if item != "--paginate"]
if "--jq" in args:
    index = args.index("--jq")
    del args[index:index + 2]
if "--input" in args:
    index = args.index("--input")
    del args[index:index + 2]
path = args[0]

with log_path.open("a", encoding="utf-8") as handle:
    handle.write(json.dumps({"argv": argv, "method": method, "path": path, "stdin": stdin},
                            ensure_ascii=False) + "\\n")

failure = state.get("failures", {}).get(method + " " + path)
if failure:
    print(failure, file=sys.stderr)
    raise SystemExit(1)

if method == "GET" and path.endswith("/pulls/" + str(state["pr"])):
    print(json.dumps(state["pull"]))
elif method == "GET" and path.endswith("/issues/" + str(state["pr"]) + "/comments"):
    for comment in state["comments"]:
        print(json.dumps(comment))
elif method in ("POST", "PATCH"):
    print(json.dumps(state.get("write_response", {})))
else:
    print("unsupported gh argv: " + repr(argv), file=sys.stderr)
    raise SystemExit(2)
'''


def _bot_comment(comment_id: int, body: str) -> dict:
    return {
        "id": comment_id,
        "body": body,
        "login": "github-actions[bot]",
        "type": "Bot",
        "url": f"https://github.com/{REPOSITORY}/pull/{PR}#issuecomment-{comment_id}",
    }


def _human_comment(comment_id: int, body: str) -> dict:
    return {
        "id": comment_id,
        "body": body,
        "login": "some-human",
        "type": "User",
        "url": f"https://github.com/{REPOSITORY}/pull/{PR}#issuecomment-{comment_id}",
    }


def _run(tmp_path: Path, *, pull=None, comments=(), failures=None, comment_file=None, head=HEAD):
    state_path = tmp_path / "state.json"
    state_path.write_text(
        json.dumps({
            "pr": PR,
            "pull": pull if pull is not None else {
                "head": {"sha": head}, "state": "open", "merged": False,
            },
            "comments": list(comments),
            "failures": failures or {},
            "write_response": {"id": 4242, "html_url": "https://example.invalid/c/4242"},
        }),
        encoding="utf-8",
    )
    log_path = tmp_path / "gh-log.jsonl"
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(exist_ok=True)
    stub = stub_dir / "gh"
    stub.write_text(_STUB_GH, encoding="utf-8")
    stub.chmod(0o755)
    env = {
        **os.environ,
        "PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}",
        "SOL_ASYNC_TEST_STATE": str(state_path),
        "SOL_ASYNC_TEST_LOG": str(log_path),
    }
    process = subprocess.run(
        [sys.executable, str(SCRIPT), "--repository", REPOSITORY, "--pr", str(PR),
         "--head", head, "--comment-file", str(comment_file or COMMENT_FIXTURE)],
        env=env, capture_output=True, text=True, timeout=60,
    )
    records = (
        [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if log_path.exists() else []
    )
    return process, records


def _writes(records: list[dict]) -> list[dict]:
    return [record for record in records if record["method"] in ("POST", "PATCH")]


def test_fixture_is_the_real_producer_comment_shape():
    body = COMMENT_FIXTURE.read_text(encoding="utf-8")
    assert body.splitlines()[0] == MARKER
    assert "非阻断" in body


def test_creates_the_comment_when_no_marker_comment_exists(tmp_path):
    process, records = _run(tmp_path, comments=[_human_comment(1, "unrelated review note")])
    assert process.returncode == 0, process.stderr
    writes = _writes(records)
    assert len(writes) == 1
    assert writes[0]["method"] == "POST"
    assert writes[0]["path"] == f"repos/{REPOSITORY}/issues/{PR}/comments"
    assert json.loads(writes[0]["stdin"]) == {
        "body": COMMENT_FIXTURE.read_text(encoding="utf-8"),
    }
    assert "SOL-ASYNC-PUBLISH-OK action=created comment_id=4242" in process.stdout


def test_updates_the_single_bot_marker_comment(tmp_path):
    existing = _bot_comment(7, MARKER + "\n\nold body\n")
    process, records = _run(
        tmp_path,
        comments=[_human_comment(1, "unrelated"), existing, _bot_comment(9, "no marker here")],
    )
    assert process.returncode == 0, process.stderr
    writes = _writes(records)
    assert len(writes) == 1
    assert writes[0]["method"] == "PATCH"
    assert writes[0]["path"] == f"repos/{REPOSITORY}/issues/comments/7"
    assert json.loads(writes[0]["stdin"]) == {
        "body": COMMENT_FIXTURE.read_text(encoding="utf-8"),
    }
    assert "SOL-ASYNC-PUBLISH-OK action=updated comment_id=4242" in process.stdout


def test_updates_the_oldest_and_reports_duplicate_marker_comments(tmp_path):
    process, records = _run(
        tmp_path,
        comments=[_bot_comment(7, MARKER + "\n\nfirst\n"), _bot_comment(8, MARKER + "\n\nsecond\n")],
    )
    assert process.returncode == 0, process.stderr
    assert "SOL-ASYNC-PUBLISH-DUPLICATE-MARKER count=2" in process.stdout
    writes = _writes(records)
    assert [record["path"] for record in writes] == [f"repos/{REPOSITORY}/issues/comments/7"]


def test_publishes_nothing_when_the_live_head_moved(tmp_path):
    process, records = _run(
        tmp_path,
        pull={"head": {"sha": "d" * 40}, "state": "open", "merged": False},
    )
    assert process.returncode == 0, process.stderr
    assert _writes(records) == []
    assert f"SOL-ASYNC-PUBLISH-SKIPPED reason=head_moved head={HEAD} live_head={'d' * 40}" in process.stdout


def test_publishes_nothing_when_the_pr_is_closed_and_unmerged(tmp_path):
    process, records = _run(
        tmp_path,
        pull={"head": {"sha": HEAD}, "state": "closed", "merged": False},
    )
    assert process.returncode == 0, process.stderr
    assert _writes(records) == []
    assert "SOL-ASYNC-PUBLISH-SKIPPED reason=pr_closed_unmerged" in process.stdout


def test_still_comments_on_a_merged_pr_with_the_same_head(tmp_path):
    process, records = _run(
        tmp_path,
        pull={"head": {"sha": HEAD}, "state": "closed", "merged": True},
    )
    assert process.returncode == 0, process.stderr
    assert [record["method"] for record in _writes(records)] == ["POST"]


def test_never_edits_a_human_comment_that_carries_the_marker(tmp_path):
    process, records = _run(tmp_path, comments=[_human_comment(7, MARKER + "\n\nmine\n")])
    assert process.returncode == 1
    assert _writes(records) == []
    assert "SOL-ASYNC-PUBLISH-FAILED reason=foreign_marker_comment" in process.stderr
    assert "SOL-ASYNC-PUBLISH-OK" not in process.stdout


def test_fails_loudly_when_github_rejects_the_write(tmp_path):
    process, records = _run(
        tmp_path,
        failures={
            f"POST repos/{REPOSITORY}/issues/{PR}/comments":
                "gh: Resource not accessible by integration (HTTP 403)",
        },
    )
    assert process.returncode == 1
    assert "SOL-ASYNC-PUBLISH-FAILED reason=gh_failed" in process.stderr
    assert "Resource not accessible by integration" in process.stderr
    assert "SOL-ASYNC-PUBLISH-OK" not in process.stdout


def test_rejects_a_comment_file_without_the_marker(tmp_path):
    forged = tmp_path / "forged.md"
    forged.write_text("## not our comment\n", encoding="utf-8")
    process, records = _run(tmp_path, comment_file=forged)
    assert process.returncode == 1
    assert records == []
    assert "SOL-ASYNC-PUBLISH-FAILED reason=comment_marker_missing" in process.stderr


def test_fails_loudly_when_the_comment_file_is_missing(tmp_path):
    process, records = _run(tmp_path, comment_file=tmp_path / "absent.md")
    assert process.returncode == 1
    assert records == []
    assert "SOL-ASYNC-PUBLISH-FAILED reason=comment_unreadable" in process.stderr
