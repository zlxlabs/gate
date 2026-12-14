"""Downstream-agent author-replies/v1 channel for the enforce job (gate-hub#3034).

``reply_arbiter_enforce`` used to always pay for the simulated author leg
(``review-reply-author``). The PR author is itself an agent and can answer the
``must_respond`` findings in a PR comment; ``extract-agent-replies`` turns such a
comment into the same ``author-replies/v1`` artifact the arbiter leg consumes.

What is locked here (all through the real CLI, no in-process shortcuts except the
``gh`` stand-in):

* only ``OWNER`` / ``MEMBER`` / ``COLLABORATOR`` comments count, and a trusted
  comment must carry a ``gate-author-replies-v1`` fence whose payload names the
  current head, declares ``author-replies/v1`` and has a non-empty ``replies``
  list;
* the artifact is written atomically (tmp + ``os.replace``) and the status file
  says ``status=hit reason=ok``; the newest matching comment wins;
* everything else is a fail-open miss (``no_matching_comment`` / ``fetch_failed``)
  that leaves no artifact behind, so the job runs the arbiter in
  independent-verify mode (gate-hub#3110);
* ``record`` carries ``author_source`` (``agent_comment`` vs the
  ``independent_verify`` default) into the record and the step summary.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "reply_arbiter_enforce.py"
HEAD = "c" * 40
STALE_HEAD = "d" * 40
REPLY = {"finding_id": "f-1", "decision": "rebut", "reason": "已按建议补上断言"}


def _payload(head: str = HEAD, **overrides) -> dict:
    payload = {"schema": "author-replies/v1", "head": head, "replies": [dict(REPLY)]}
    payload.update(overrides)
    return payload


def _fenced(payload: dict, fence: str = "gate-author-replies-v1") -> str:
    return f"回答如下。\n\n```{fence}\n{json.dumps(payload, ensure_ascii=False)}\n```\n"


def _comment(body: str, association: str | None = "OWNER", comment_id: int = 1) -> dict:
    comment = {"id": comment_id, "body": body}
    if association is not None:
        comment["author_association"] = association
    return comment


def _write_comments(tmp_path: Path, comments: list[dict]) -> Path:
    path = tmp_path / "comments.json"
    path.write_text(json.dumps(comments, ensure_ascii=False), encoding="utf-8")
    return path


def _run_extract(
    tmp_path: Path, comments: list[dict] | None, head: str = HEAD, *,
    path_override: str | None = None, pr_author: str = "",
) -> tuple[subprocess.CompletedProcess, Path, Path]:
    """Run the real subcommand; ``comments`` None means "no --comments-file" (live gh)."""
    out = tmp_path / "out" / "author-replies.json"
    status = tmp_path / "status.env"
    argv = [
        sys.executable, str(SCRIPT), "extract-agent-replies",
        "--repo", "zlxlabs/gate", "--pr", "3034", "--head", head,
        "--out", str(out), "--status-out", str(status), "--pr-author", pr_author,
    ]
    if comments is not None:
        argv += ["--comments-file", str(_write_comments(tmp_path, comments))]
    env = dict(os.environ)
    if path_override is not None:
        env["PATH"] = path_override
    result = subprocess.run(argv, capture_output=True, text=True, timeout=60, env=env)
    return result, out, status


def _status_values(status: Path) -> dict[str, str]:
    return dict(line.split("=", 1) for line in status.read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize("login,expected,untrusted", [("alice", "hit", "0"), ("bob", "miss", "1")])
def test_pr_author_trust_and_untrusted_count(tmp_path, login, expected, untrusted):
    comment = _comment(_fenced(_payload()), association="NONE")
    comment["user"] = {"login": login}
    result, out, status = _run_extract(tmp_path, [comment], pr_author="alice")
    assert result.returncode == 0, result.stderr
    assert out.exists() == (expected == "hit")
    assert _status_values(status) == {"status": expected, "reason": "ok" if expected == "hit" else "no_matching_comment", "comments": "1", "untrusted": untrusted}
    assert f"comments=1 untrusted={untrusted}" in result.stdout
    assert f"comments=1\nuntrusted={untrusted}\n" in status.read_text(encoding="utf-8")


@pytest.mark.parametrize("association", ["OWNER", "MEMBER", "COLLABORATOR"])
def test_trusted_author_comment_publishes_the_payload(tmp_path, association):
    """A trusted comment for the current head is the artifact; status says hit/ok."""
    payload = _payload()
    result, out, status = _run_extract(
        tmp_path, [_comment(_fenced(payload), association=association)])
    assert result.returncode == 0, result.stderr
    assert json.loads(out.read_text(encoding="utf-8")) == payload
    assert _status_values(status) == {"status": "hit", "reason": "ok", "comments": "1", "untrusted": "0"}
    assert "REPLY-ARBITER-ENFORCE-AGENT-REPLIES status=hit reason=ok" in result.stdout
    # Atomic publication: the tmp sibling never survives, only the final path exists.
    assert sorted(path.name for path in out.parent.iterdir()) == [out.name]


@pytest.mark.parametrize("association", ["NONE", "CONTRIBUTOR", "FIRST_TIME_CONTRIBUTOR", None])
def test_untrusted_authors_never_reach_the_arbiter(tmp_path, association):
    """Fail-closed trust boundary: an outsider cannot mint an author reply."""
    result, out, status = _run_extract(
        tmp_path, [_comment(_fenced(_payload()), association=association)])
    assert result.returncode == 0, result.stderr
    assert not out.exists()
    assert _status_values(status) == {"status": "miss", "reason": "no_matching_comment", "comments": "1", "untrusted": "1"}


def _rejected_comments() -> dict[str, list[dict]]:
    """Every shape that must be ignored, keyed by what makes it invalid."""
    return {
        "stale head": [_comment(_fenced(_payload(head=STALE_HEAD)))],
        "corrupt json": [_comment("```gate-author-replies-v1\n{\"schema\": \n```\n")],
        "wrong schema": [_comment(_fenced(_payload(schema="author-replies/v2")))],
        "missing schema": [_comment(_fenced({
            "head": HEAD, "replies": [dict(REPLY)]}))],
        "empty replies": [_comment(_fenced(_payload(replies=[])))],
        "replies not a list": [_comment(_fenced(_payload(replies={"f-1": REPLY})))],
        "head missing": [_comment(_fenced({
            "schema": "author-replies/v1", "replies": [dict(REPLY)]}))],
        "wrong fence": [_comment(_fenced(_payload(), fence="author-replies-v1"))],
        "unfenced payload": [_comment(json.dumps(_payload()))],
        "trusted-but-invalid plus nothing else": [
            _comment(_fenced(_payload(head=STALE_HEAD))),
            _comment("no fence here at all"),
        ],
    }


@pytest.mark.parametrize("label", sorted(_rejected_comments()))
def test_invalid_payloads_are_misses_without_artifacts(tmp_path, label):
    result, out, status = _run_extract(tmp_path, _rejected_comments()[label])
    assert result.returncode == 0, result.stderr
    assert not out.exists(), label
    assert _status_values(status) == {"status": "miss", "reason": "no_matching_comment", "comments": str(len(_rejected_comments()[label])), "untrusted": "0"}


def test_miss_removes_a_leftover_artifact(tmp_path):
    """A stale file from an earlier attempt must never be joined into the record."""
    out = tmp_path / "out" / "author-replies.json"
    out.parent.mkdir(parents=True)
    out.write_text('{"schema":"author-replies/v1","head":"' + HEAD + '","replies":[1]}')
    result, out, status = _run_extract(tmp_path, [_comment("plain comment")])
    assert result.returncode == 0, result.stderr
    assert not out.exists()
    assert _status_values(status) == {"status": "miss", "reason": "no_matching_comment", "comments": "1", "untrusted": "0"}


def test_newest_matching_comment_wins(tmp_path):
    """Several valid comments for the same head: the last one in API order is used."""
    older = _payload(replies=[{"finding_id": "f-1", "decision": "concede", "reason": "旧"}])
    newer = _payload(replies=[{"finding_id": "f-1", "decision": "rebut", "reason": "新"}])
    result, out, status = _run_extract(tmp_path, [
        _comment(_fenced(older), comment_id=1),
        _comment("中间插一条无关评论", comment_id=2),
        _comment(_fenced(newer), comment_id=3),
    ])
    assert result.returncode == 0, result.stderr
    assert json.loads(out.read_text(encoding="utf-8"))["replies"][0]["reason"] == "新"
    assert _status_values(status) == {"status": "hit", "reason": "ok", "comments": "3", "untrusted": "0"}


def test_newest_comment_does_not_override_a_trusted_match_with_junk(tmp_path):
    """The newest *valid* trusted comment wins; later junk does not unseat it."""
    valid = _payload(replies=[dict(REPLY)])
    result, out, status = _run_extract(tmp_path, [
        _comment(_fenced(valid), comment_id=1),
        _comment(_fenced(_payload(head=STALE_HEAD)), comment_id=2),
        _comment(_fenced(_payload(replies=[])), comment_id=3),
    ])
    assert result.returncode == 0, result.stderr
    assert json.loads(out.read_text(encoding="utf-8")) == valid
    assert _status_values(status) == {"status": "hit", "reason": "ok", "comments": "3", "untrusted": "0"}


def test_matching_comment_on_a_later_gh_page_is_found(tmp_path):
    """Cross-boundary: ``gh api --paginate`` emits one JSON array per page."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    page_one = [_comment("普通评论", comment_id=1)]
    page_two = [_comment(_fenced(_payload()), comment_id=2)]
    gh = bin_dir / "gh"
    gh.write_text(
        "#!/bin/sh\n"
        + "".join(f"printf '%s\\n' '{json.dumps(page, ensure_ascii=False)}'\n"
                  for page in (page_one, page_two)),
        encoding="utf-8",
    )
    gh.chmod(0o755)
    result, out, status = _run_extract(
        tmp_path, None, path_override=f"{bin_dir}:{os.environ['PATH']}")
    assert result.returncode == 0, result.stderr
    assert json.loads(out.read_text(encoding="utf-8")) == _payload()
    assert _status_values(status) == {"status": "hit", "reason": "ok", "comments": "2", "untrusted": "0"}


def test_gh_failure_is_an_error_not_a_miss(tmp_path):
    """No gh on PATH: status=error reason=fetch_failed, exit 0. A fetch failure
    proves nothing (unlike a miss), so the job must not release on it."""
    empty_bin = tmp_path / "empty-bin"
    empty_bin.mkdir()
    result, out, status = _run_extract(tmp_path, None, path_override=str(empty_bin))
    assert result.returncode == 0, result.stderr
    assert not out.exists()
    assert _status_values(status) == {"status": "error", "reason": "fetch_failed", "comments": "0", "untrusted": "0"}


def test_unreadable_comments_file_is_a_fetch_failure(tmp_path):
    out = tmp_path / "out" / "author-replies.json"
    status = tmp_path / "status.env"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "extract-agent-replies",
         "--repo", "zlxlabs/gate", "--pr", "3034", "--head", HEAD,
         "--out", str(out), "--status-out", str(status),
         "--comments-file", str(tmp_path / "absent.json")],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert _status_values(status) == {"status": "error", "reason": "fetch_failed", "comments": "0", "untrusted": "0"}


def _run_record(tmp_path: Path, extra: list[str]) -> tuple[dict, str]:
    audit = tmp_path / "audit.json"
    audit.write_text(json.dumps({
        "head_sha": HEAD, "base_sha": "b" * 40, "merge_base_sha": "b" * 40,
        "repository": "zlxlabs/gate",
        "result": {"findings": [{"id": "f-1", "gate_action": "must_respond"}]},
    }), encoding="utf-8")
    record_path = tmp_path / "out" / "record.json"
    summary = tmp_path / "summary.md"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "record", "--out", str(record_path),
         "--audit", str(audit), "--audit-attempt", "1", "--head", HEAD,
         "--repository", "zlxlabs/gate", "--pr", "3034", "--run-id", "1",
         "--run-attempt", "1", "--status", "ok", "--summary-path", str(summary), *extra],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(record_path.read_text(encoding="utf-8")), summary.read_text(encoding="utf-8")


def test_record_marks_the_agent_comment_author_source(tmp_path):
    record, summary = _run_record(tmp_path, ["--author-source", "agent_comment"])
    assert record["schema"] == "reply-arbiter-enforce/v1"
    assert record["author_source"] == "agent_comment"
    assert "author_source=agent_comment" in summary


def test_record_marks_the_fetch_failed_author_source(tmp_path):
    record, summary = _run_record(tmp_path, ["--author-source", "fetch_failed"])
    assert record["author_source"] == "fetch_failed"
    assert "author_source=fetch_failed" in summary


def test_record_defaults_the_author_source_to_independent_verify(tmp_path):
    record, summary = _run_record(tmp_path, [])
    assert record["author_source"] == "independent_verify"
    assert "author_source=independent_verify" in summary


def test_record_marks_the_independent_verify_author_source(tmp_path):
    record, summary = _run_record(tmp_path, ["--author-source", "independent_verify"])
    assert record["author_source"] == "independent_verify"
    assert "author_source=independent_verify" in summary
    # No author leg ran, so no author entry failure is invented.
    assert record["entry_failures"] == {}


def test_record_refuses_an_unknown_author_source(tmp_path):
    """The observation vocabulary stays closed: no free-form provenance strings."""
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "record", "--out", str(tmp_path / "record.json"),
         "--audit", str(tmp_path / "audit.json"), "--head", HEAD,
         "--repository", "zlxlabs/gate", "--pr", "3034", "--run-id", "1",
         "--run-attempt", "1", "--status", "ok", "--author-source", "somewhere_else"],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode != 0
    assert "author-source" in result.stderr
